"""How much of a plan is left, for the services that can say.

One reader per service, keyed by the row ID of `Hub.credentials()`; a reader returns the same shape whatever is behind
it, so the page draws every service the same way and a new one is added here only:

    {"state": "ok", "plan": "plus", "source": "Codex CLI",
     "windows": [{"id": "primary", "minutes": 300, "used_percent": 4.0, "resets_at": 1796487151}]}

or a state that says why there is nothing: "missing" (the program that knows is not installed), "signed_out" or
"error", each with a `detail` the page can show. Nothing is estimated: a service without a reader has no row.

ChatGPT: the sign-in's own token cannot read the plan's limits (api.openai.com reports none, checked 2026-12-05), but
the Codex CLI can, through its app server (`account/rateLimits/read`). So that is asked, when it is installed and
signed in; its numbers are those of the account Codex is signed in to.
"""
from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import threading
import time
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from typing import Any, Callable

from freehand import __version__
from freehand.runtime import auth, host

CODEX_TIMEOUT_S = 15
INSTALL_TIMEOUT_S = 300
CACHE_S = 60                    # the page may be opened often; the service is asked at most this often
CODEX_INSTALL = "npm install -g @openai/codex"
CODEX_LOGIN = "codex login"

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


def find_codex() -> str | None:
    """The Codex CLI: on PATH, or where npm puts global programs, which a server started from the desktop (with the
    short PATH of a graphical session) would not find by PATH alone."""
    if host.IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        return host.find_program("codex", extra_dirs=[Path(appdata) / "npm"] if appdata else [])
    found = host.find_program("codex")
    if found:
        return found
    places = [Path.home() / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    node = host.path_executable("node")
    if node:
        places.insert(0, Path(os.path.realpath(node)).parent)
    for place in places:
        if os.access(place / "codex", os.X_OK):
            return str(place / "codex")
    return None


def find_npm() -> str | None:
    found = host.find_program("npm")
    if found or host.IS_WINDOWS:
        return found
    node = host.path_executable("node")
    beside = Path(os.path.realpath(node)).parent / "npm" if node else None
    return str(beside) if beside and os.access(beside, os.X_OK) else None


def install_codex() -> dict[str, Any]:
    """Install the Codex CLI with npm, as the person asked with the page's button. The command is fixed: nothing the
    page sends becomes part of it."""
    npm = find_npm()
    if not npm:
        return {"ok": False, "detail": "npm was not found. Install Node.js first, then try again."}
    job = host.ProcessJob()
    try:
        proc = subprocess.Popen([npm, *CODEX_INSTALL.split()[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                **host.group_kwargs())
    except BaseException as exc:
        job.close()
        if isinstance(exc, OSError):
            return {"ok": False, "detail": str(exc)[:300]}
        raise
    job.assign(proc)
    try:
        stdout, stderr = proc.communicate(timeout=INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        host.kill_tree(proc)
        job.close()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=5)
        return {"ok": False, "detail": "The installation did not finish in time."}
    except OSError as exc:
        host.kill_tree(proc)
        return {"ok": False, "detail": str(exc)[:300]}
    finally:
        job.close()
    tail = "\n".join((stderr or stdout or "").strip().splitlines()[-6:])[:600]
    return {"ok": proc.returncode == 0 and find_codex() is not None, "detail": tail}


def _rpc(command: list[str], calls: list[tuple[str, dict[str, Any] | None]], timeout: float) -> list[dict[str, Any]]:
    """Run an app server over standard input and output (a JSON object a line) and return the reply to each call."""
    deadline = time.monotonic() + timeout
    job = host.ProcessJob()
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", **host.group_kwargs())
    except BaseException:
        job.close()
        raise
    assigned = job.assign(proc)
    result: Future[list[dict[str, Any]]] = Future()

    def exchange() -> list[dict[str, Any]]:
        def send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def reply(want: int) -> dict[str, Any]:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("id") == want:
                    return data
            raise OSError("the app server closed before it answered")

        send({"id": 0, "method": "initialize", "params": {"clientInfo": {
            "name": "freehand", "title": "Freehand", "version": __version__}}})
        reply(0)
        send({"method": "initialized"})
        out = []
        for n, (method, params) in enumerate(calls, 1):
            send({"id": n, "method": method, **({"params": params} if params is not None else {})})
            out.append(reply(n))
        return out

    def run() -> None:
        # Only the reader closes the pipes. Closing a buffered stream from another thread can wait on its lock.
        try:
            assert proc.stdin is not None and proc.stdout is not None
            with proc.stdin, proc.stdout:
                result.set_result(exchange())
        except Exception as exc:
            if not result.done():
                result.set_exception(exc)

    try:
        threading.Thread(target=run, daemon=True).start()
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        raise OSError("the app server timed out") from None
    finally:
        job.close()
        if not host.IS_WINDOWS:
            # The group can outlive the launcher and keep its stdout open.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        elif not assigned:
            threading.Thread(target=host.kill_tree, args=(proc,), daemon=True).start()
        try:
            proc.wait(timeout=max(0, min(.1, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, daemon=True).start()


def _codex_windows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    windows = []
    for key in ("primary", "secondary"):
        w = snapshot.get(key)
        if not isinstance(w, dict) or not isinstance(w.get("usedPercent"), (int, float)):
            continue
        resets, minutes = w.get("resetsAt"), w.get("windowDurationMins")
        windows.append({"id": key, "used_percent": max(0.0, min(100.0, float(w["usedPercent"]))),
                        "minutes": int(minutes) if isinstance(minutes, (int, float)) and minutes > 0 else None,
                        "resets_at": float(resets) if isinstance(resets, (int, float)) and resets > 0 else None})
    return windows


def chatgpt() -> dict[str, Any]:
    """The ChatGPT plan's limits as the Codex CLI reports them."""
    # "service" is the name ui.service_text gives a session on this plan: how the page pairs the two
    base = {"source": "Codex CLI", "manage": auth.USAGE_URL, "service": "ChatGPT plan"}
    codex = find_codex()
    if not codex:
        return {**base, "state": "missing", "install": CODEX_INSTALL, "login": CODEX_LOGIN,
                "can_install": find_npm() is not None}
    try:
        # account/read first: it refreshes a token that has expired since Codex was last used
        _, limits = _rpc([codex, "app-server"], [("account/read", {"refreshToken": True}),
                                                 ("account/rateLimits/read", None)], CODEX_TIMEOUT_S)
    except (OSError, ValueError) as exc:
        return {**base, "state": "error", "detail": str(exc)[:200]}
    if "error" in limits:
        message = str((limits["error"] or {}).get("message") or "")
        signed_out = any(word in message.lower() for word in ("401", "unauthorized", "not logged in", "auth"))
        return {**base, "state": "signed_out" if signed_out else "error", "login": CODEX_LOGIN,
                "detail": message.splitlines()[0][:200] if message else ""}
    result = limits.get("result") or {}
    snapshot = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    windows = _codex_windows(snapshot)
    if not windows:
        return {**base, "state": "error", "detail": "Codex returned no limits for this account."}
    return {**base, "state": "ok", "plan": str(snapshot.get("planType") or ""), "windows": windows}


READERS: dict[str, Callable[[], dict[str, Any]]] = {"chatgpt": chatgpt}


INSTALLERS: dict[str, Callable[[], dict[str, Any]]] = {"chatgpt": install_codex}


def install(service: str) -> dict[str, Any]:
    """Install the program that reports *service*'s limits, then forget what was read before it was there."""
    installer = INSTALLERS.get(service)
    if installer is None:
        return {"ok": False, "detail": "Nothing to install for this service."}
    result = installer()
    with _lock:
        _cache.pop(service, None)
    return result


def read(service: str, fresh: bool = False) -> dict[str, Any] | None:
    """The limits of one service, or None when nothing can report them. Cached for a minute unless *fresh*."""
    reader = READERS.get(service)
    if reader is None:
        return None
    now = time.time()
    with _lock:
        hit = _cache.get(service)
        if hit and not fresh and now - hit[0] < CACHE_S:
            return hit[1]
    value = {**reader(), "checked": now}
    with _lock:
        _cache[service] = (now, value)
    return value
