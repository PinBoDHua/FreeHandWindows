"""Host-platform helpers shared by the CLI, the web server and the stdlib-only runtime.

Standard library only, Python 3.9+, and safe to copy into a task container: the runtime imports it when it starts
a command, and the desktop app uses the same rules. The two things that are not portable are the shell Freehand's
one tool runs (POSIX `bash -lc` everywhere except native Windows) and process-group termination (`killpg` against
`taskkill /T`); both are decided here rather than in a dozen call sites.
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from functools import lru_cache
from itertools import chain
from pathlib import Path
from typing import Any, Iterable, Iterator

IS_WINDOWS = os.name == "nt"
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
_WSL_BASH = re.compile(r"[\\/](?:System32|WindowsApps)[\\/]bash\.exe$", re.IGNORECASE)
_DRIVE_PATH = re.compile(r"^([A-Za-z]):(?:[\\/](.*))?$")
# CreateProcessW caps a command line at 32767 UTF-16 code units including the terminating NUL; cmd.exe
# truncates its /c line below that. Longer commands run from a temporary script instead.
_WINDOWS_COMMAND_LIMIT = 32767
_WINDOWS_CMD_COMMAND_LIMIT = 8191


# ---- shells -------------------------------------------------------------------------------------------------------- #
def _git_bash_candidates() -> Iterator[Path]:
    """Git for Windows installations registered on the machine or discoverable from PATH."""
    roots: list[Path] = []
    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            with contextlib.suppress(OSError):
                with winreg.OpenKey(hive, r"SOFTWARE\GitForWindows", access=winreg.KEY_READ | view) as key:
                    roots.append(Path(winreg.QueryValueEx(key, "InstallPath")[0]))
    for directory in _windows_path():
        if (directory / "git.exe").is_file():
            roots.append(directory.parent if directory.name.lower() in ("cmd", "bin") else directory)
    for name in ("ProgramFiles", "ProgramFiles(x86)"):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]) / "Git")
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Git")
    if os.environ.get("USERPROFILE"):
        roots.append(Path(os.environ["USERPROFILE"]) / "scoop" / "apps" / "git" / "current")
    if os.environ.get("ProgramData"):
        roots.append(Path(os.environ["ProgramData"]) / "chocolatey" / "lib" / "git" / "tools" / "Git")
    for root in dict.fromkeys(roots):
        if not root.is_absolute():
            continue
        for relative in (Path("bin") / "bash.exe", Path("usr") / "bin" / "bash.exe"):
            candidate = root / relative
            if candidate.is_file():
                yield candidate
    # Portable installs commonly live at Git on a secondary fixed drive without a registry entry.
    import ctypes

    kernel = ctypes.WinDLL("kernel32")
    kernel.GetDriveTypeW.argtypes = [ctypes.c_wchar_p]
    drives = kernel.GetLogicalDrives()
    for i in range(26):
        drive = chr(ord("A") + i) + ":\\"
        if drives & (1 << i) and kernel.GetDriveTypeW(drive) == 3:
            for relative in ("Git/bin/bash.exe", "Git/usr/bin/bash.exe"):
                candidate = Path(drive) / relative
                if candidate.is_file():
                    yield candidate


def _windows_path() -> Iterator[Path]:
    for entry in os.get_exec_path():
        path = Path(entry.strip('"'))
        if path.is_absolute() and not str(path).startswith("\\\\"):
            yield path


def _windows_executable(candidates: Iterable[Path], cwd: Path | None = None) -> str | None:
    """Exclude both the launch folder and the requested workspace, including aliases of either."""
    excluded = {Path.cwd().resolve()}
    if cwd is not None:
        excluded.add(cwd.resolve())
    for candidate in candidates:
        if not candidate.is_absolute() or str(candidate).startswith("\\\\"):
            continue
        try:
            if candidate.is_file() and candidate.parent.resolve() not in excluded:
                resolved = candidate.resolve(strict=True)
                if resolved.parent not in excluded and not str(resolved).startswith("\\\\"):
                    return str(resolved)
        except (OSError, RuntimeError):
            continue
    return None


def path_executable(name: str, cwd: Path | None = None) -> str | None:
    """System tools such as Git and PowerShell must be native executables on Windows."""
    if not IS_WINDOWS:
        return shutil.which(name)
    return _windows_executable((directory / (name + ".exe") for directory in _windows_path()), cwd)


def find_program(name: str, cwd: Path | None = None, *, extra_dirs: Iterable[Path] = ()) -> str | None:
    """Search for a command, including Windows batch shims, in PATH order."""
    if not IS_WINDOWS:
        return shutil.which(name)
    if not name:
        return None
    if os.path.dirname(name):
        # A path supplied by the person is explicit, even when relative (e.g. .\tools\editor.cmd).
        path = os.path.abspath(name)
        return shutil.which(path) or (path if Path(path).is_file() else None)
    extensions = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").lower().split(os.pathsep)
    supported = (".com", ".exe", ".bat", ".cmd")
    names = [name] if name.lower().endswith(supported) else [name + ext for ext in extensions if ext in supported]
    directories = chain(_windows_path(), extra_dirs)
    return _windows_executable((folder / file for folder in directories for file in names), cwd)


def git_command(*args: str, cwd: Path | None = None) -> list[str]:
    executable = path_executable("git", cwd) if IS_WINDOWS else "git"
    if not executable:
        raise FileNotFoundError("git is not installed")
    # A project's fsmonitor can run when Git lists files, before the project is trusted.
    return [executable, "-c", "core.fsmonitor=false", *args]


def bash_path(cwd: Path | None = None) -> str | None:
    """The POSIX bash the tool should use, or None. WSL's launcher is not one: its paths are the VM's, not these."""
    explicit = os.environ.get("FREEHAND_BASH")
    if explicit:
        if IS_WINDOWS:
            found = find_program(explicit, cwd)
        else:
            found = explicit if Path(explicit).is_file() else shutil.which(explicit)
        return found if found and not _WSL_BASH.search(found) else None
    if IS_WINDOWS:
        candidates = chain((directory / "bash.exe" for directory in _windows_path()), _git_bash_candidates())
        return _windows_executable((p for p in candidates if not _WSL_BASH.search(str(p))), cwd)
    # A POSIX host with no bash still has sh, whose -l and -c flags suffice for the tool.
    return shutil.which("bash") or shutil.which("sh") or "/bin/sh"


def winpty_path() -> str | None:
    """Git for Windows' winpty, which gives a console program a real Win32 console under an MSYS pseudo terminal
    (mintty/Git Bash), where prompt_toolkit's Windows backend cannot draw by itself."""
    if not IS_WINDOWS:
        return None
    return path_executable("winpty") or _windows_executable(p.with_name("winpty.exe") for p in _git_bash_candidates())


_FILE_TYPE_PIPE = 3
_FILE_NAME_INFO = 2


def _pipe_name(handle: int) -> str:
    """The name of a named pipe handle (GetFileInformationByHandleEx with FileNameInfo)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFileInformationByHandleEx.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                      wintypes.DWORD]
    kernel32.GetFileInformationByHandleEx.restype = wintypes.BOOL
    size = 2 + 2 * 1024
    buffer = ctypes.create_string_buffer(size)
    if not kernel32.GetFileInformationByHandleEx(handle, _FILE_NAME_INFO, buffer, size):
        return ""
    length = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value
    if not 0 < length < size:
        return ""
    return ctypes.wstring_at(ctypes.addressof(buffer) + ctypes.sizeof(wintypes.DWORD), length // 2)


def is_cygwin_pty_name(name: str) -> bool:
    """Cygwin's and MSYS2's pseudo terminals are named pipes called `\\msys-<id>-ptyN-from|to-master`."""
    parts = name.split("-")
    roots = (r"\msys", r"\cygwin", r"\Device\NamedPipe\msys", r"\Device\NamedPipe\cygwin")
    if len(parts) < 5 or parts[0] not in roots or not parts[1] or not parts[2].startswith("pty"):
        return False
    return parts[3] in ("from", "to") and parts[4] == "master" and all(parts[5:])


def cygwin_terminal(stream: Any) -> bool:
    """Whether *stream* is a mintty pseudo terminal: a terminal a native Windows program cannot use as a console."""
    if not IS_WINDOWS or stream is None:
        return False
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        handle = msvcrt.get_osfhandle(stream.fileno())
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetFileType.argtypes = [wintypes.HANDLE]
        kernel32.GetFileType.restype = wintypes.DWORD
        if kernel32.GetFileType(handle) != _FILE_TYPE_PIPE:
            return False
        return is_cygwin_pty_name(_pipe_name(handle))
    except (AttributeError, OSError, ValueError):
        return False


def needs_winpty() -> bool:
    """A terminal session started from mintty: stdin and stdout are a pseudo terminal, not a Win32 console that
    prompt_toolkit can draw on. `isatty()` is not the test: it is true for the NUL device too, and false under
    mintty, where a native program only sees the pseudo terminal's pipes."""
    if not IS_WINDOWS or os.environ.get("FREEHAND_WINPTY"):
        return False
    return cygwin_terminal(sys.stdin) and cygwin_terminal(sys.stdout)


def reexec_under_winpty(argv: list[str]) -> int | None:
    """Run this CLI under winpty once, so the interactive UI has a console. Returns its exit code, or None when the
    process is already where it should be. `FREEHAND_NO_WINPTY=1` opts out."""
    if not needs_winpty() or os.environ.get("FREEHAND_NO_WINPTY"):
        return None
    winpty = winpty_path()
    if winpty is None:
        print("Freehand's interactive UI needs a Windows console. Run it in Windows Terminal, PowerShell or cmd.exe, "
              "or install Git for Windows (which provides winpty) and run it from Git Bash again.", file=sys.stderr)
        return 2
    executable = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "freehand"]
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    return subprocess.call([winpty, *executable, *argv], env={**os.environ, "FREEHAND_WINPTY": "1"})


def powershell_path(cwd: Path | None = None, *, windows_only: bool = False) -> str | None:
    """PowerShell 7 when installed, else Windows PowerShell."""
    for name in (("powershell",) if windows_only else ("pwsh", "powershell")):
        found = path_executable(name, cwd)
        if found:
            return found
    if IS_WINDOWS:
        root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
        for candidate in (root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
                          root / "SysWOW64" / "WindowsPowerShell" / "v1.0" / "powershell.exe"):
            if candidate.is_file():
                return str(candidate)
    return None


def cmd_path() -> str:
    configured = os.environ.get("COMSPEC")
    if configured and Path(configured).is_absolute():
        return configured
    return str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "cmd.exe")


def shell(cwd: Path | None = None) -> tuple[str, str]:
    """(kind, executable) of the shell the bash tool runs. `FREEHAND_SHELL` overrides the choice: bash, powershell,
    pwsh or cmd. On native Windows bash means Git for Windows' POSIX shell, never WSL: the workdir and the files the
    model edits stay the ones on this side of the VM boundary."""
    choice = (os.environ.get("FREEHAND_SHELL") or "").strip().lower()
    if choice in ("bash", "sh", "git-bash", "gitbash"):
        found = bash_path(cwd)
        if found:
            return ("bash" if not _is_plain_sh(found) else "sh"), found
        return "bash", ""
    elif choice in ("powershell", "pwsh"):
        found = powershell_path(cwd)
        if found:
            return "powershell", found
    elif choice in ("cmd", "cmd.exe"):
        return "cmd", cmd_path() if IS_WINDOWS else os.environ.get("COMSPEC") or "cmd.exe"
    if not IS_WINDOWS:
        found = bash_path() or "/bin/sh"
        return ("sh" if _is_plain_sh(found) else "bash"), found
    found = bash_path(cwd)
    if found:
        return ("sh" if _is_plain_sh(found) else "bash"), found
    found = powershell_path(cwd)
    if found:
        return "powershell", found
    return "cmd", cmd_path()


def _is_plain_sh(path: str) -> bool:
    return Path(path).name.lower() in ("sh", "sh.exe", "dash", "dash.exe")


def _shell_argv(kind: str, executable: str, command: str, *, login: bool = True) -> list[str]:
    if kind in ("bash", "sh"):
        return [executable, "-lc" if login else "-c", command]
    if kind == "powershell":
        return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command",
                command]
    return [executable, "/d", "/s", "/c", command]


def shell_command(command: str, *, login: bool = True) -> list[str]:
    """argv that runs *command* in the host's shell. bash gets `-lc` (the login profile supplies the user's PATH);
    PowerShell gets its non-interactive flags and the command as one argument."""
    kind, executable = _required_shell()
    return _shell_argv(kind, executable, command, login=login)


def _windows_command_line_units(argv: list[str]) -> int:
    """UTF-16 units of the Windows command line subprocess passes to CreateProcessW, including its trailing NUL."""
    line = subprocess.list2cmdline(argv)
    return len(line.encode("utf-16-le", "surrogatepass")) // 2 + 1


def _command_too_long(argv: list[str], kind: str | None = None) -> bool:
    if not IS_WINDOWS or not argv:
        return False
    if kind is None:
        kind, _ = shell()
    limit = _WINDOWS_CMD_COMMAND_LIMIT if kind == "cmd" else _WINDOWS_COMMAND_LIMIT
    return _windows_command_line_units(argv) >= limit


def _write_command_script(command: str, kind: str) -> Path:
    nl, cr = "\n", "\r"
    text = command if command.endswith(nl) else command + nl
    if kind == "powershell":
        data = text.encode("utf-8-sig")             # Windows PowerShell 5.1 needs the BOM for non-ASCII scripts
    elif kind == "cmd":
        data = text.replace(cr + nl, nl).replace(nl, cr + nl).encode("oem", "replace")
    else:
        data = text.encode("utf-8")
    suffix = {"powershell": ".ps1", "cmd": ".cmd"}.get(kind, ".sh")
    fd, name = tempfile.mkstemp(prefix="freehand-command-", suffix=suffix)
    path = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        with contextlib.suppress(OSError):
            path.unlink()
        raise
    return path


def _script_argv(kind: str, executable: str, script: Path, *, login: bool = True) -> list[str]:
    if kind in ("bash", "sh"):
        flags = "-lc" if login else "-c"
        return [executable, flags, f". {shlex.quote(to_posix_path(script))}"]
    if kind == "powershell":
        return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(script)]
    return [executable, "/d", "/s", "/c", str(script)]


@contextlib.contextmanager
def shell_runner(command: str, *, login: bool = True) -> Iterator[list[str]]:
    """argv that runs *command*, staging it to a temporary script when Windows cannot carry it on one command line.

    The command text is kept verbatim, so a long heredoc that writes a report file succeeds in one call instead of
    failing with WinError 206 or needing manual appends. Keep the context open until the process stops reading it."""
    kind, executable = _required_shell()
    argv = _shell_argv(kind, executable, command, login=login)
    if not _command_too_long(argv, kind):
        yield argv
        return
    script = _write_command_script(command, kind)
    try:
        yield _script_argv(kind, executable, script, login=login)
    finally:
        with contextlib.suppress(OSError):
            script.unlink()


def interactive_shell_command(selected: tuple[str, str] | None = None) -> list[str]:
    """The argv of an interactive shell for the web terminal: a login bash (its profile supplies PATH and the
    prompt), PowerShell with the user's profile, or cmd.exe."""
    kind, executable = _required_shell(selected)
    if kind in ("bash", "sh"):
        return [executable, "-li"]
    if kind == "powershell":
        return [executable, "-NoLogo"]
    return [executable]


def _required_shell(selected: tuple[str, str] | None = None) -> tuple[str, str]:
    kind, executable = selected or shell()
    if not executable:
        raise FileNotFoundError("Bash was selected but could not be found. Set FREEHAND_BASH to Git Bash's bash.exe.")
    return kind, executable


def shell_label() -> str:
    """A short name for the runtime description and `freehand doctor`."""
    if sandbox_image():
        return "isolated Linux bash"
    kind, executable = shell()
    if kind in ("bash", "sh"):
        if IS_WINDOWS:
            return "bash (Git for Windows)" if "git" in executable.lower() else "bash"
        return "bash" if kind == "bash" else "sh"
    if kind == "powershell":
        return "PowerShell 7" if Path(executable).name.lower().startswith("pwsh") else "Windows PowerShell"
    return "cmd.exe"


def shell_output_encoding() -> str:
    """Git Bash writes UTF-8. Native PowerShell and cmd use the OEM code page in our hidden console."""
    kind, _ = shell()
    if not IS_WINDOWS or kind in ("bash", "sh"):
        return "utf-8"
    return "oem"


def shell_invocation() -> str:
    """How commands are run, for the line the model reads in its environment description."""
    kind, _ = shell()
    if sandbox_image():
        return "isolated Linux bash -c"
    return {"bash": "bash -lc", "sh": "sh -lc", "powershell": "PowerShell -Command",
            "cmd": "cmd.exe /c"}[kind]


def shell_executable() -> str | None:
    """The executable to give `subprocess(..., shell=True)`: bash on Windows when it is there, so a hook written as
    a POSIX script behaves like the tool's own commands; None keeps the platform's default shell."""
    if not IS_WINDOWS:
        return None
    kind, executable = _required_shell()
    return executable if kind in ("bash", "sh") else None


# ---- paths and environment ----------------------------------------------------------------------------------------- #
def to_posix_path(value: str | os.PathLike[str]) -> str:
    r"""C:\Users\me\x -> /c/Users/me/x (and \\server\share -> //server/share) for Git Bash. Anything else is
    returned unchanged, including paths already in POSIX form and relative paths."""
    text = str(value)
    match = _DRIVE_PATH.match(text)
    if match:
        drive, rest = match.group(1).lower(), (match.group(2) or "").replace("\\", "/")
        return f"/{drive}/{rest}".rstrip("/") or f"/{drive}"
    if text.startswith("\\\\"):
        return "//" + text[2:].replace("\\", "/")
    return text


def shell_env(env: dict[str, str], *, kind: str | None = None) -> dict[str, str]:
    """The environment handed to a bash command: Freehand's own absolute paths are translated to the form MSYS
    understands, so `cd "$FREEHAND_SESSION"` and `cat "$FREEHAND_HOME/auth.json"` work in the model's commands."""
    out = dict(env)
    if IS_WINDOWS and (kind or shell()[0]) in ("bash", "sh"):
        # Git Bash rebuilds PATH from this value on login. Use the current PATH, which may
        # have changed since the parent Git Bash started (for example, after `uv run`).
        out.pop("ORIGINAL_PATH", None)
        for key in ("FREEHAND_SESSION", "FREEHAND_HOME", "HOME", "TMPDIR"):
            value = out.get(key)
            if value and (_DRIVE_PATH.match(value) or value.startswith("\\\\")):
                out[key] = to_posix_path(value)
    return out




def quote_path(path: str | os.PathLike[str]) -> str:
    """A path as one shell word, in the shell's own quoting: a Windows path becomes /c/... for Git Bash."""
    text = str(path)
    kind, _ = shell()
    if IS_WINDOWS and (kind in ("bash", "sh") or sandbox_image()):
        return shlex.quote(to_posix_path(text))
    if kind == "powershell":
        return "'" + text.replace("'", "''") + "'"
    if kind == "cmd":
        return '"' + text.replace('"', '""') + '"'
    return shlex.quote(text)


class IsolationError(OSError):
    pass


def sandbox_image() -> str:
    return os.environ.get("FREEHAND_SANDBOX_IMAGE", "").strip() if IS_WINDOWS else ""


@contextlib.contextmanager
def command_runner(command: str, cwd: Path, private: tuple[Path, ...]) -> Iterator[list[str]]:
    """Keep Docker credentials, host networking and host profile files outside isolated model commands."""
    image = sandbox_image()
    if not image:
        with shell_runner(command) as argv:
            yield argv
        return
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/@-]*", image):
        raise IsolationError("FREEHAND_SANDBOX_IMAGE must name a local Linux image containing Bash.")
    project = cwd.resolve()
    source = str(project)
    if project == project.parent or "," in source or source.startswith("\\\\") or any(
        project == path or project in path.parents or path in project.parents for path in private
    ):
        raise IsolationError("Select a local workspace outside Freehand's state directory for isolated commands.")
    docker = path_executable("docker", project)
    if docker is None:
        raise IsolationError("Isolated commands require Docker Desktop's Linux engine and docker.exe on PATH.")
    target = to_posix_path(project)
    name = "freehand-command-" + secrets.token_hex(16)
    with tempfile.TemporaryDirectory(prefix="freehand-docker-") as config, contextlib.ExitStack() as stack:
        base = [str(docker), "--config", config, "--host", "npipe:////./pipe/dockerDesktopLinuxEngine"]
        options = [*base, "create", "--name", name, "--pull=never", "--network=none", "--read-only",
                   "--cap-drop=ALL", "--security-opt=no-new-privileges", "--pids-limit=256",
                   "--user=65534:65534", "--tmpfs", "/tmp:rw,nosuid,nodev", "--env", "HOME=/tmp",
                   "--workdir", target, "--mount", f"type=bind,source={source},target={target}"]
        create = [*options, "--entrypoint=/bin/bash", image, "-c", command]
        if _command_too_long(create, "bash"):
            scripts = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="freehand-docker-command-")))
            script = scripts / "command.sh"
            nl = "\n"
            script.write_bytes((command if command.endswith(nl) else command + nl).encode("utf-8"))
            create = [*options, "--mount", f"type=bind,source={scripts},target=/freehand-command,readonly",
                      "--entrypoint=/bin/bash", image, "-c", ". /freehand-command/command.sh"]
        try:
            try:
                subprocess.run(create, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, **group_kwargs())
            except (OSError, subprocess.SubprocessError) as exc:
                raise IsolationError("Could not create the isolated command. Check Docker Desktop and its local "
                                     "image.") from exc
            yield [*base, "start", "--attach", name]
        finally:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run([*base, "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=15, **group_kwargs())


def split_command(line: str) -> list[str]:
    """Split a person's command line (`$EDITOR`, a terminal command) without eating Windows backslashes."""
    if not IS_WINDOWS:
        return shlex.split(line)
    text = line.strip()
    if not text:
        return []
    if Path(text).exists():                    # an unquoted path with spaces is one argument, not several
        return [text]
    # Windows quoting: a double quote groups anywhere in a word (HOME="a b"), backslashes are kept, and "" is an
    # empty argument. shlex(posix=False) only groups a token that starts with a quote.
    args, current, started, quoted, i = [], [], False, False, 0
    while i < len(text):
        char = text[i]
        if char == '"':
            started = True
            if quoted and i + 1 < len(text) and text[i + 1] == '"':
                current.append('"')
                i += 2
                continue
            quoted = not quoted
            i += 1
            continue
        if char in " 	" and not quoted:
            if started:
                args.append("".join(current))
                current, started = [], False
            i += 1
            continue
        current.append(char)
        started = True
        i += 1
    if quoted:
        raise ValueError("unterminated quote")
    if started:
        args.append("".join(current))
    return args


def default_session_dir() -> Path:
    """Where the runtime keeps a session when FREEHAND_SESSION is not set: the container's /freehand on POSIX, and
    a private folder under the user's Freehand home on Windows (there is no /freehand there)."""
    if IS_WINDOWS:
        home = Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))
        return home / "session"
    return Path("/freehand")


def default_workdir() -> str:
    """The runtime's default workdir in container mode; on Windows it is the folder it was started in."""
    return str(Path.cwd()) if IS_WINDOWS else "/app"


# ---- processes ----------------------------------------------------------------------------------------------------- #
def group_kwargs(*, new_group: bool = True, no_window: bool = True) -> dict[str, Any]:
    """Popen keyword arguments that give a command a group of its own (so a timeout kills everything it started)
    and, on Windows, keep a console window from flashing when the web server or desktop app starts it."""
    if not new_group:
        return {"creationflags": CREATE_NO_WINDOW} if IS_WINDOWS and no_window else {}
    if IS_WINDOWS:
        flags = CREATE_NEW_PROCESS_GROUP | (CREATE_NO_WINDOW if no_window else 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _taskkill(pid: int, force: bool) -> None:
    executable = Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32" / "taskkill.exe"
    argv = [str(executable), "/PID", str(pid), "/T"]
    if force:
        argv.append("/F")
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=15, creationflags=CREATE_NO_WINDOW)


def kill_pid(pid: int, *, force: bool = True) -> None:
    """Stop a process and its descendants by PID (used for a ConPTY shell, which is not a Popen object)."""
    if IS_WINDOWS:
        _taskkill(pid, force)
        return
    import signal
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(pid), signal.SIGKILL if force else signal.SIGTERM)


def kill_tree(proc: Any, *, force: bool = True) -> None:
    """Stop *proc* and everything it started. On Windows `taskkill /T` walks the process tree; a bare
    `proc.kill()` would leave a command's children running."""
    if proc is None or proc.poll() is not None:
        return
    if IS_WINDOWS:
        _taskkill(proc.pid, force)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError):
            proc.wait(timeout=5)
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
    else:
        import signal
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
        if not force:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def wait(proc: Any, timeout: float | None = None) -> int:
    """proc.wait(timeout). Windows cannot interrupt a wait in the kernel, so Ctrl-C would only arrive once the command
    had ended; there the wait is taken in short pieces."""
    if not IS_WINDOWS:
        return proc.wait(timeout=timeout)
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        left = None if deadline is None else deadline - time.monotonic()
        if left is not None and left <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        try:
            return proc.wait(timeout=0.1 if left is None else min(0.1, left))
        except subprocess.TimeoutExpired:
            continue


def abort_socket(sock: Any) -> None:
    """Wake a thread that waits on sock in connect, a handshake or a read, without waiting for its timeout.

    shutdown() does that on POSIX. Winsock leaves a read that is already waiting where it is, and only closing the
    handle ends it; close() does not close while a file made from the socket is open, so the handle is taken from
    the socket and closed."""
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        if not IS_WINDOWS:
            try:
                sock.close()
            except OSError:
                pass
            return
    if IS_WINDOWS:
        detach = getattr(sock, "detach", None)
        if detach is not None:
            try:
                socket.close(detach())
            except (OSError, ValueError):
                pass


def terminate_tree(proc: Any) -> None:
    """Ask a command to stop (SIGTERM / taskkill without /F), then kill it if it has not."""
    if proc is None or proc.poll() is not None:
        return
    if IS_WINDOWS:
        _taskkill(proc.pid, force=False)
        try:
            proc.wait(timeout=2)
            return
        except subprocess.TimeoutExpired:
            pass
        kill_tree(proc)
        return
    import signal
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        kill_tree(proc)


# ---- locks --------------------------------------------------------------------------------------------------------- #
_HELD: dict[str, int] = {}
_HELD_LOCK = threading.Lock()


@lru_cache(maxsize=8192)
def _resolved_path_text(path: str) -> str:
    # Path.resolve() is a system call (GetFinalPathNameByHandle on Windows). The same session and workspace paths
    # are resolved on every poll and every lock probe, so keep the answer per spelling.
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(Path(path).absolute())


def _lock_key(path: Path) -> str:
    return _resolved_path_text(os.fspath(path))


def _lock_shared_windows(fd: int) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    # The CRT's read lock is also exclusive. LockFileEx without LOCKFILE_EXCLUSIVE_LOCK allows concurrent turns.
    lock = ctypes.WinDLL("kernel32", use_last_error=True).LockFileEx
    lock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
    lock.restype = wintypes.BOOL
    overlapped = (ctypes.c_void_p * 5)()  # zero offset, synchronous handle
    if not lock(msvcrt.get_osfhandle(fd), 1, 0, 1, 0, overlapped):  # LOCKFILE_FAIL_IMMEDIATELY
        raise ctypes.WinError(ctypes.get_last_error())


def _unlock_shared_windows(fd: int) -> None:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    unlock = ctypes.WinDLL("kernel32", use_last_error=True).UnlockFileEx
    unlock.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID]
    unlock.restype = wintypes.BOOL
    overlapped = (ctypes.c_void_p * 5)()
    if not unlock(msvcrt.get_osfhandle(fd), 0, 1, 0, overlapped):
        raise ctypes.WinError(ctypes.get_last_error())


def _windows_lock_busy(exc: OSError) -> bool:
    """Whether a Windows lock failed because another holder has the range, not because it cannot be locked."""
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in (32, 33)            # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
    return exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK)


class FileLock:
    """An advisory lock on a file that works the same on POSIX and Windows."""

    def __init__(self, path: Path | str, *, blocking: bool = True, shared: bool = False) -> None:
        self.path, self.blocking, self.shared = Path(path), blocking, shared
        self._fd: int | None = None
        self._locked = False

    def acquire(self) -> bool:
        if self._locked:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if IS_WINDOWS:
                import msvcrt
                # The first byte can be locked past EOF, without a write racing another process's lock.
                while True:
                    try:
                        if self.shared:
                            _lock_shared_windows(self._fd)
                        else:
                            msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as exc:
                        if not _windows_lock_busy(exc):
                            raise
                        if not self.blocking:
                            raise BlockingIOError("the file is locked") from None
                        time.sleep(0.05)
            else:
                import fcntl
                mode = fcntl.LOCK_EX if not self.shared else fcntl.LOCK_SH
                if not self.blocking:
                    mode |= fcntl.LOCK_NB
                fcntl.flock(self._fd, mode)
            self._locked = True
            key = _lock_key(self.path)
            with _HELD_LOCK:
                _HELD[key] = _HELD.get(key, 0) + 1
            return True
        except BlockingIOError:
            self.release()
            return False
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                if self._locked:
                    if IS_WINDOWS:
                        if self.shared:
                            _unlock_shared_windows(self._fd)
                        else:
                            import msvcrt
                            os.lseek(self._fd, 0, os.SEEK_SET)
                            msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(self._fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(self._fd)
        if self._locked:
            key = _lock_key(self.path)
            with _HELD_LOCK:
                _HELD[key] = max(0, _HELD.get(key, 0) - 1)
                if not _HELD[key]:
                    _HELD.pop(key, None)
        self._fd = None
        self._locked = False

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise BlockingIOError(f"{self.path} is locked")
        return self

    def close(self) -> None:
        self.release()

    def __exit__(self, *_exc: Any) -> None:
        self.release()


def is_locked(path: Path | str) -> bool:
    """Whether a turn holds the lock at *path*, in this process or another (a missing file means nobody does)."""
    path = Path(path)
    with _HELD_LOCK:
        if _HELD.get(_lock_key(path), 0):
            return True
    if not path.exists():
        return False
    lock = FileLock(path, blocking=False)
    try:
        if not lock.acquire():
            return True
    except OSError:
        return False
    finally:
        lock.release()
    return False


def is_link(path: Path) -> bool:
    """Whether *path* itself is a symbolic link or a Windows junction/reparse point (not what it points to)."""
    if not IS_WINDOWS:
        return path.is_symlink()
    try:
        return bool(getattr(path.lstat(), "st_reparse_tag", 0)) or path.is_symlink()
    except (FileNotFoundError, NotADirectoryError, OSError):
        return False


def replace_file(tmp: Path | str, path: Path | str, *, timeout: float = 1.0) -> None:
    """`os.replace`, retried while Windows reports the destination in use.

    A reader that holds the file open for a few milliseconds is enough for Windows to refuse the rename (WinError 5
    or 32), where POSIX replaces it at once; an atomic write waits for the reader rather than failing.
    """
    tmp, path = Path(tmp), Path(path)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def open_text(path: Path | str, encoding: str = "utf-8", *, timeout: float = 1.0) -> Any:
    """Open a text file for reading, waiting while Windows refuses because the file is being replaced atomically.

    The writer retries its rename while a reader has the file open (replace_file); the reader must likewise wait for a
    rename in flight, or a session saved in a background thread makes a page's next read fail with a sharing error."""
    path = Path(path)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return path.open(encoding=encoding)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def read_bytes_retry(path: Path | str, *, timeout: float = 1.0) -> bytes:
    """`Path.read_bytes` with the same wait as `open_text` for a file another process is replacing atomically."""
    path = Path(path)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return path.read_bytes()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def read_text_retry(path: Path | str, encoding: str = "utf-8", *, timeout: float = 1.0) -> str:
    """`Path.read_text` with the same wait as `open_text` for a file another thread is atomically replacing."""
    path = Path(path)
    deadline = time.monotonic() + timeout
    while True:
        try:
            return path.read_text(encoding=encoding)
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def resolve_program(command: str, cwd: Path | None = None) -> str:
    """Never pass an unresolved name back to CreateProcess, which would search the launch folder again."""
    if IS_WINDOWS and command.lower() in ("bash", "bash.exe"):
        found = bash_path(cwd)
    else:
        found = find_program(command, cwd)
    if found or not IS_WINDOWS:
        return found or command
    if command.lower() in ("sh", "sh.exe"):
        bash = bash_path(cwd)
        if bash:
            alternate = _windows_executable([Path(bash).with_name("sh.exe")], cwd)
            if alternate:
                return alternate
    raise FileNotFoundError("Program not found. Check PATH or specify the path to the executable.")


def set_clipboard_text(text: str) -> bool:
    """Put text on the Windows clipboard (CF_UNICODETEXT); False when this session has no clipboard to open."""
    if not IS_WINDOWS:
        return False
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.restype = wintypes.BOOL
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalFree.argtypes = [wintypes.HANDLE]
    data = (text + "\x00").encode("utf-16-le")
    # Any program may hold the clipboard for a moment; it is a machine-wide resource, so wait briefly instead of
    # silently falling back to a terminal escape a classic Windows console ignores.
    for _ in range(20):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.01)
    else:
        return False
    try:
        if not user32.EmptyClipboard():
            return False
        handle = kernel32.GlobalAlloc(0x0002, len(data))          # GMEM_MOVEABLE
        if not handle:
            return False
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            return False
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(13, handle):                # CF_UNICODETEXT: the system owns the memory now
            kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        user32.CloseClipboard()


# ---- Windows console ------------------------------------------------------------------------------------------- #
def conpty_supported() -> bool:
    """Windows 10 1809 (build 17763) added the pseudo console the web terminal uses."""
    if not IS_WINDOWS:
        return False
    try:
        return sys.getwindowsversion().build >= 17763
    except AttributeError:                     # pragma: no cover
        return False


def has_console(stream: Any) -> bool:
    """Whether *stream* is a real Win32 console (cmd.exe, Windows Terminal, ConPTY), not a pipe, a file or an MSYS
    pseudo terminal: prompt_toolkit's Windows backend can only draw on the former."""
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(mode)))
    except Exception:                           # noqa: BLE001
        return False


def configure_stdio() -> None:
    """Make a Windows console and redirected output UTF-8 and ANSI-capable, so the palette, box drawing and every
    non-ASCII language the UI speaks survive a code page that is not 65001."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleOutputCP(65001)
        kernel32.SetConsoleCP(65001)
        for handle in (-11, -12):               # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(kernel32.GetStdHandle(handle), ctypes.byref(mode)):
                kernel32.SetConsoleMode(kernel32.GetStdHandle(handle), mode.value | 0x0004)  # ENABLE_VT
    except Exception:                           # noqa: BLE001  (no console, or an old Windows: keep going)
        pass
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("_", "-")
        if encoding in ("utf-8", "utf8"):
            continue
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]


@lru_cache(maxsize=8192)
def _lock_digest(path: str) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(_resolved_path_text(path)))).hexdigest()[:20]


def _directory_lock(path: Path, name: str) -> Path:
    # A locked file must not prevent moving the session or become part of a project's snapshot.
    digest = _lock_digest(os.fspath(path))
    return Path(tempfile.gettempdir()) / "freehand-locks" / f"{name}-{digest}.lock"


def session_lock_path(session_dir: Path) -> Path:
    return _directory_lock(Path(session_dir), Path(session_dir).name)


def workspace_lock_path(cwd: Path) -> Path:
    return _directory_lock(cwd, "workspace")


def acp_lock_path(session_dir: Path) -> Path:
    return _directory_lock(session_dir, "acp")


def metadata_lock_path(session_dir: Path) -> Path:
    return _directory_lock(session_dir, "metadata")


def checkpoint_lock_path(session_dir: Path) -> Path:
    return _directory_lock(session_dir, "checkpoint")


def _process_table() -> dict[int, tuple[int, str]]:
    """pid -> (parent pid, executable name) for every process, from one Toolhelp snapshot (no wmic, no PowerShell)."""
    if not IS_WINDOWS:
        return {}
    import ctypes
    from ctypes import wintypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    rows: dict[int, tuple[int, str]] = {}
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)      # TH32CS_SNAPPROCESS
    if snapshot in (0, -1):
        return rows
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            rows[int(entry.th32ProcessID)] = (int(entry.th32ParentProcessID), str(entry.szExeFile))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return rows


def child_pids(pid: int) -> list[int]:
    """The direct children of *pid* (a Toolhelp snapshot: no wmic, no PowerShell, fast)."""
    return [child for child, (parent, _) in _process_table().items() if parent == pid]


def descendant_pids(pid: int) -> list[int]:
    """Every process *pid* started, through shell launchers and the like (one Toolhelp snapshot)."""
    table = _process_table()
    by_parent: dict[int, list[int]] = {}
    for child, (parent, _) in table.items():
        by_parent.setdefault(parent, []).append(child)
    found: list[int] = []
    pending = [pid]
    while pending:
        for child in by_parent.get(pending.pop(), []):
            if child not in found:
                found.append(child)
                pending.append(child)
    return found


def process_name(pid: int) -> str:
    """The executable name of *pid*, or "" when it is gone."""
    return _process_table().get(pid, (0, ""))[1]


def pid_alive(pid: int) -> bool:
    """Whether a process with *pid* still exists."""
    if pid <= 0:
        return False
    if not IS_WINDOWS:
        try:
            os.kill(pid, 0)
        except (OSError, ProcessLookupError):
            return False
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    handle = kernel32.OpenProcess(0x1000, False, pid)       # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        # A terminated process object stays open while any handle to it exists; its exit code says it is gone.
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == 259                            # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def long_paths_enabled() -> bool:
    """Whether Windows long-path support is on: without it a path over 260 characters fails in tools and Python."""
    if not IS_WINDOWS:
        return True
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return bool(winreg.QueryValueEx(key, "LongPathsEnabled")[0])
    except OSError:
        return False


class ProcessJob:
    """A Windows job object for the processes one terminal starts.

    Git Bash's fork emulation can reparent a running command (a `sleep` under `bash` has a dead parent pid), so a walk
    of the process tree cannot find it. The job keeps a real list: Ctrl-C can stop just the commands, and closing the
    job ends whatever was left behind. `close()` kills every process still in the job."""

    def __init__(self) -> None:
        self._ctypes: Any = None
        self._kernel32: Any = None
        self.handle: Any = None
        if not IS_WINDOWS:
            return
        import ctypes
        from ctypes import wintypes

        class BASIC_LIMIT(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong), ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t), ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [("ReadOperationCount", ctypes.c_ulonglong), ("WriteOperationCount", ctypes.c_ulonglong),
                        ("OtherOperationCount", ctypes.c_ulonglong), ("ReadTransferCount", ctypes.c_ulonglong),
                        ("WriteTransferCount", ctypes.c_ulonglong), ("OtherTransferCount", ctypes.c_ulonglong)]

        class EXTENDED_LIMIT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC_LIMIT), ("IoInfo", IO_COUNTERS),
                        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        kernel32.QueryInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                       wintypes.DWORD, ctypes.c_void_p]
        kernel32.QueryInformationJobObject.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.CreateJobObjectW(None, None)
        if not handle:
            return
        limits = EXTENDED_LIMIT()
        limits.BasicLimitInformation.LimitFlags = 0x00002000     # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        kernel32.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
        self._ctypes, self._kernel32, self.handle = ctypes, kernel32, handle

    def assign(self, proc: Any) -> bool:
        """Put a just-started process (and everything it starts) in the job."""
        if not self.handle:
            return False
        raw = getattr(proc, "_handle", None)
        if not raw:
            return False
        return bool(self._kernel32.AssignProcessToJobObject(self.handle, int(raw)))

    def pids(self) -> list[int]:
        """Every process still in the job."""
        ctypes, handle = self._ctypes, self.handle
        if not handle:
            return []
        size = 8 + 8 * 512
        buffer = ctypes.create_string_buffer(size)
        if not self._kernel32.QueryInformationJobObject(handle, 3, buffer, size, None):
            return []
        count = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[1]
        base = ctypes.addressof(buffer) + 8
        return [int(ctypes.c_size_t.from_address(base + index * ctypes.sizeof(ctypes.c_size_t)).value)
                for index in range(min(count, 512))]

    def close(self) -> None:
        """Close the job: Windows terminates every process still in it."""
        if self.handle:
            with contextlib.suppress(Exception):
                self._kernel32.CloseHandle(self.handle)
            self.handle = None


_SHELL_EXES = {"bash.exe", "sh.exe", "dash", "zsh", "cmd.exe", "powershell.exe", "pwsh.exe"}
_CONSOLE_EXES = {"conhost.exe", "openconsole.exe", "winpty.exe", "winpty-agent.exe"}


def interrupt_children(pid: int, job: Any = None) -> list[int]:
    """Ctrl-C for a shell whose stdin is a pipe: stop what it is running, leave the shell at its prompt.

    The process started for a shell may be a launcher (Git's bin/bash.exe starts usr/bin/bash.exe) and its console
    host is a child as well, so walk past both to the commands; taskkill /T then ends a command with its children."""
    if not IS_WINDOWS:
        return []
    if job is not None:
        table = _process_table()
        shells = {pid}
        changed = True
        while changed:                        # the launcher chain (bin/bash -> usr/bin/bash) belongs to the shell
            changed = False
            for child, (parent, name) in table.items():
                if parent in shells and name.lower() in _SHELL_EXES and child not in shells:
                    shells.add(child)
                    changed = True
        victims = [p for p in job.pids()
                   if p not in shells and table.get(p, (0, ""))[1].lower() not in _CONSOLE_EXES]
        for child in victims:
            kill_pid(child)
        return victims
    by_parent: dict[int, list[tuple[int, str]]] = {}
    for child, (parent, name) in _process_table().items():
        by_parent.setdefault(parent, []).append((child, name))
    victims: list[int] = []

    def walk(parent: int, depth: int) -> None:
        for child, name in by_parent.get(parent, []):
            lower = name.lower()
            if lower in _CONSOLE_EXES:
                continue
            if lower in _SHELL_EXES and depth < 8:
                walk(child, depth + 1)
            else:
                victims.append(child)          # a command: taskkill /T ends it with anything it started

    walk(pid, 0)
    for child in victims:
        kill_pid(child)
    return victims
