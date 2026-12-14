"""Human-side lifecycle hooks, configured only in ~/.freehand/config.json (never from a repository).

Hooks let the person wire notifications, audit logs or policy checks without changing the model's tools or prompt:

    {"hooks": {
        "pre_bash":  [{"command": "~/.freehand/hooks/check.sh", "timeout_s": 10}],
        "post_bash": ["~/.freehand/hooks/log.sh"],
        "post_turn": ["~/.freehand/hooks/notify.sh"]
    }}

Each hook receives a JSON event object on stdin. A non-zero exit from `pre_bash` blocks the command and returns its
stderr (or stdout) to the model as the refusal reason; other hooks are observational and never fail a turn.
Observational hooks run in the background so a slow notifier cannot hold up a session, a turn ending or the idle state.
Freehand waits for the hook command itself; processes it starts in the background keep running after it exits.
"""
from __future__ import annotations

import contextlib
import json
import os
import queue
import re
import shlex
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any

from freehand import session
from freehand.runtime import host

EVENTS = ("on_session_start", "pre_bash", "post_bash", "post_turn")
DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 120.0
_SCRIPT_SUFFIXES = (".sh", ".bash")
_SHELL_META = set("|&;<>()")
_WIN_QUOTED = re.compile('(["\'])([A-Za-z]:[\\\\/][^"\']*)\\1')
_WIN_BARE = re.compile('(?<![\\w:/\\\\])([A-Za-z]:[\\\\/][^\\s"\'|&;<>()]*)')
_TILDE = re.compile('(?<![\\w./\\-])(~[\\\\/][^\\s"\'|&;<>()]*)')

_jobs: queue.Queue[tuple[str, bytes, list[dict[str, Any]], Path | None]] = queue.Queue()
_worker_lock = threading.Lock()
_worker_started = False


def configured(event: str) -> list[dict[str, Any]]:
    """Hook specs for *event* from user config.json: [{"command": str, "timeout_s": float}, ...]."""
    raw = session.load_settings().get("hooks")
    if not isinstance(raw, dict):
        return []
    entries = raw.get(event)
    if isinstance(entries, (str, dict)):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in entries:
        if isinstance(item, str) and item.strip():
            out.append({"command": item.strip(), "timeout_s": DEFAULT_TIMEOUT_S})
        elif isinstance(item, dict) and isinstance(item.get("command"), str) and item["command"].strip():
            raw_t = item.get("timeout_s", DEFAULT_TIMEOUT_S)
            try:
                t = max(1.0, min(float(raw_t), MAX_TIMEOUT_S))
            except (TypeError, ValueError):
                t = DEFAULT_TIMEOUT_S
            out.append({"command": item["command"].strip(), "timeout_s": t})
    return out


def _hook_reason(stderr: Any, stdout: Any) -> str:
    """The refusal reason from a non-zero hook: stderr if it has anything, else stdout (at most 64 KiB each)."""
    for stream in (stderr, stdout):
        try:
            stream.seek(0)
            text = stream.read(64 * 1024).decode("utf-8", "replace").strip()
        except OSError:
            text = ""
        if text:
            return text[:1000]
    return ""


def _home() -> str:
    return os.environ.get("HOME") or os.environ.get("USERPROFILE") or str(Path.home())


def _expand_home(token: str) -> str:
    if token == "~":
        return _home()
    if token.startswith(("~/", "~\\")):
        return _home().rstrip("/\\") + os.sep + token[2:]
    return token


def _native_hook_path(raw: str) -> Path:
    if host.IS_WINDOWS and re.match(r"^/[A-Za-z]/", raw):
        raw = raw[1].upper() + ":" + raw[2:]
    return Path(_expand_home(raw))


def _script_invocation(command: str, cwd: Path | None) -> tuple[Path, list[str]] | None:
    """A POSIX script named directly by the hook, with any arguments, or None for a shell command."""
    try:
        argv = host.split_command(command)
    except ValueError:
        return None
    if not argv:
        return None
    if any(any(ch in _SHELL_META for ch in arg) for arg in argv[1:]):
        return None
    path = _native_hook_path(argv[0])
    if not path.is_absolute():
        base = cwd if cwd and cwd.is_dir() else Path.cwd()
        path = base / path
    try:
        is_file = path.is_file()
    except OSError:
        return None
    if is_file and path.suffix.lower() in _SCRIPT_SUFFIXES:
        return path, argv[1:]
    return None


def _bash_for_script() -> str | None:
    kind, executable = host.shell()
    if not host.IS_WINDOWS:
        return None
    if kind in ("bash", "sh") and executable:
        return executable
    return host.bash_path()


def _replace_windows_path(match: re.Match[str]) -> str:
    raw = match.group(2) if match.re is _WIN_QUOTED else match.group(1)
    try:
        if Path(raw).exists():
            return shlex.quote(host.to_posix_path(raw))
    except OSError:
        pass
    return match.group(0)


def _bash_command(command: str) -> str:
    """Turn existing Windows paths in a hook command into quoted POSIX paths for Git Bash."""
    command = _WIN_QUOTED.sub(_replace_windows_path, command)
    return _WIN_BARE.sub(_replace_windows_path, command)


def _windows_tilde_command(command: str, kind: str) -> str:
    def replace(match: re.Match[str]) -> str:
        expanded = _expand_home(match.group(1))
        if expanded == match.group(1):
            return match.group(0)
        if kind == "powershell":
            quoted = "'" + expanded.replace("'", "''") + "'"
            before = command[:match.start()].rstrip()
            if not before or (before[-1] in ";|&" and before[-1] != "&"):
                quoted = "& " + quoted
            return quoted
        if any(ch in expanded for ch in " \t&|<>()^"):
            return '"' + expanded.replace('"', '""') + '"'
        return expanded

    return _TILDE.sub(replace, command)


def _hook_command(command: str, cwd: Path | None) -> tuple[Any, bool, dict[str, str] | None]:
    """(args, shell, env) for one hook command under the selected host shell."""
    if not host.IS_WINDOWS:
        return command, True, None
    script = _script_invocation(command, cwd)
    if script is not None:
        path, args = script
        bash = _bash_for_script()
        if not bash:
            raise FileNotFoundError("Git Bash is needed to run POSIX hook scripts")
        return [bash, host.to_posix_path(path), *args], False, None
    kind, executable = host.shell()
    if kind in ("bash", "sh"):
        if not executable:
            raise FileNotFoundError("Bash was selected but could not be found")
        env = dict(os.environ)
        if not env.get("HOME"):
            env["HOME"] = str(Path.home())
        env = host.shell_env(env, kind=kind)
        return [executable, "-lc" if kind == "bash" else "-c", _bash_command(command)], False, env
    if kind == "powershell":
        return host.shell_command(_windows_tilde_command(command, kind)), False, None
    return host.shell_command(_windows_tilde_command(command, kind)), False, None


def _run_specs(event: str, body: bytes, specs: list[dict[str, Any]], cwd: Path | None, *,
               blocking: bool) -> str | None:
    for spec in specs:
        try:
            command, use_shell, env = _hook_command(spec["command"], cwd)
        except OSError as exc:
            if blocking:
                return f"hook could not run ({exc})"
            continue
        try:
            # Files, not pipes: wait() waits for EOF on captured pipes, which a background process the hook started
            # keeps open long after the hook itself exited, so the hook would be waited on until its timeout.
            with tempfile.TemporaryFile() as stdin, \
                    tempfile.TemporaryFile() as stdout, \
                    tempfile.TemporaryFile() as stderr:
                stdin.write(body)
                stdin.seek(0)
                proc = subprocess.Popen(
                    command, shell=use_shell, stdin=stdin, stdout=stdout, stderr=stderr,
                    cwd=str(cwd) if cwd and cwd.is_dir() else None, env=env, **host.group_kwargs(),
                )
                try:
                    returncode = proc.wait(timeout=spec["timeout_s"])
                except subprocess.TimeoutExpired:
                    host.kill_tree(proc)
                    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                        proc.wait(timeout=5)
                    raise
                except BaseException:
                    host.kill_tree(proc)
                    raise
                reason = _hook_reason(stderr, stdout) if blocking and returncode != 0 else ""
        except subprocess.TimeoutExpired:
            if blocking:
                return f"hook timed out after {spec['timeout_s']:g}s"
            continue
        except OSError as exc:
            if blocking:
                return f"hook could not run ({exc})"
            continue
        if blocking and returncode != 0:
            return reason or f"hook exited with status {returncode}"
    return None


def _worker() -> None:
    while True:
        event, body, specs, cwd = _jobs.get()
        try:
            _run_specs(event, body, specs, cwd, blocking=False)
        except Exception:  # noqa: BLE001  -- an observational hook must never take the worker down
            pass
        finally:
            _jobs.task_done()


def _ensure_worker() -> None:
    global _worker_started
    with _worker_lock:
        if _worker_started:
            return
        _worker_started = True
        threading.Thread(target=_worker, name="freehand-hooks", daemon=True).start()


def run_event(event: str, payload: dict[str, Any], cwd: Path | None = None, *, blocking: bool = False) -> str | None:
    """Run all configured hooks for *event*. When *blocking* is True, the first non-zero exit returns its reason.
    Observational hooks are queued to a background worker and return at once."""
    specs = configured(event)
    if not specs:
        return None
    body = (json.dumps({"event": event, **payload}, ensure_ascii=False) + chr(10)).encode("utf-8")
    if not blocking:
        _ensure_worker()
        _jobs.put((event, body, specs, cwd))
        return None
    return _run_specs(event, body, specs, cwd, blocking=True)


def attach(agent: Any, session_dir: Path, cwd: Path) -> None:
    """Wire user hooks onto *agent* without making runtime/ depend on hooks.py."""
    sid = session_dir.name

    def pre_bash(command: str) -> str | None:
        return run_event("pre_bash", {"session": sid, "cwd": str(cwd), "command": command}, cwd=cwd, blocking=True)

    def post_bash(command: str, exit_code: int, duration_s: float) -> None:
        run_event("post_bash", {"session": sid, "cwd": str(cwd), "command": command, "exit_code": exit_code,
                                "duration_s": round(duration_s, 3)}, cwd=cwd, blocking=False)

    agent.pre_bash_hook = pre_bash
    agent.post_bash_hook = post_bash
    run_event("on_session_start", {"session": sid, "cwd": str(cwd)}, cwd=cwd, blocking=False)
