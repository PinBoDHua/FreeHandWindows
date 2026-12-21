"""The Windows port: shell discovery, path translation, locks, installer and desktop packaging."""
from __future__ import annotations

import ctypes
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows port tests")

from freehand.runtime import host
from repl_driver import wait_until


def test_the_shell_is_posix_bash_when_git_is_installed():
    kind, executable = host.shell()
    assert kind in ("bash", "sh") and Path(executable).is_file()
    argv = host.shell_command("echo hi")
    assert argv[-2:] == ["-lc", "echo hi"]
    assert "bash" in host.shell_label().lower()


def test_git_bash_login_uses_the_current_path_even_when_started_from_another_bash(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    current = tmp_path / "current CLI"
    old = tmp_path / "old CLI"
    for folder in (current, old):
        folder.mkdir()
        (folder / "freehand-path-test").write_text("#!/bin/sh\n", encoding="utf-8", newline="\n")
    monkeypatch.setenv("PATH", str(current) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("ORIGINAL_PATH", host.to_posix_path(str(old)))
    monkeypatch.setenv("MSYS2_PATH_TYPE", "inherit")
    command = 'cygpath -aw "$(command -v freehand-path-test)"'
    result = subprocess.run(host.shell_command(command), env=host.shell_env(dict(os.environ)),
                            capture_output=True, text=True, check=True, timeout=10)
    assert Path(result.stdout.strip()) == current / "freehand-path-test"


def test_find_git_bash_next_to_git_on_path(tmp_path, monkeypatch):
    import winreg

    # Exercise portable discovery even on runners that also have a registered Git for Windows.
    def unregistered(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(winreg, "OpenKey", unregistered)
    root = tmp_path / "Git with spaces"
    (root / "cmd").mkdir(parents=True)
    (root / "bin").mkdir()
    (root / "cmd" / "git.exe").touch()
    bash = root / "bin" / "bash.exe"
    bash.touch()
    monkeypatch.delenv("FREEHAND_BASH", raising=False)
    monkeypatch.setenv("PATH", str(root / "cmd"))
    assert Path(host.bash_path()) == bash


def test_explicit_bash_does_not_switch_to_powershell(monkeypatch):
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    monkeypatch.setattr(host, "bash_path", lambda cwd=None: None)
    assert host.shell() == ("bash", "")
    with pytest.raises(FileNotFoundError, match="Bash was selected"):
        host.shell_command("echo hello")


def test_windows_first_snapshot_packs_ordinary_files_and_leaves_ignored_content_out(tmp_path):
    from freehand.snapshots import Snapshots

    project, state = tmp_path / "project", tmp_path / "session"
    project.mkdir()
    state.mkdir()
    for n in range(130):
        (project / f"{n}.txt").write_bytes(f"entry {n}\r\n".encode())
    (project / ".gitignore").write_text("ignored.txt\n")
    (project / "ignored.txt").write_text("ignore me")
    snapshots = Snapshots(state, project)
    first = snapshots.checkpoint("first")
    assert first and list((snapshots.git_dir / "objects" / "pack").glob("*.pack"))
    assert "ignored.txt" not in snapshots._git("ls-tree", "-r", "--name-only", first).splitlines()
    assert snapshots._git("cat-file", "-s", first + ":0.txt").strip() == "9"
    (project / "0.txt").write_bytes(b"changed\r\n")
    assert snapshots.checkpoint("second")


def test_isolated_command_creates_and_removes_a_local_container(tmp_path, monkeypatch):
    docker = tmp_path / "docker.exe"
    docker.touch()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FREEHAND_SANDBOX_IMAGE", "freehand-tools:local")
    monkeypatch.setenv("PATH", str(tmp_path))
    commands = []
    monkeypatch.setattr(host.subprocess, "run", lambda argv, **kwargs: commands.append(argv))
    with host.command_runner("echo hello", project, (tmp_path / "private",)) as argv:
        assert argv[-3:-1] == ["start", "--attach"]
    assert {"--network=none", "--cap-drop=ALL", "--user=65534:65534", "--read-only"} <= set(commands[0])
    assert next(x for x in commands[0] if x.startswith("type=bind,")) == (
        f"type=bind,source={project},target={host.to_posix_path(project)}"
    )
    assert commands[-1][-3:] == ["rm", "-f", argv[-1]]
    with pytest.raises(host.IsolationError, match="outside Freehand's state"):
        with host.command_runner("echo hello", tmp_path, (tmp_path / "private",)):
            pytest.fail("A parent of the credential directory must never be mounted")


def test_windows_paths_are_translated_for_bash():
    native = str(Path.home() / "My Files")
    posix = host.to_posix_path(native)
    assert posix.startswith("/") and "\\" not in posix
    assert host.to_posix_path("C:/Users/me/x") == "/c/Users/me/x"
    assert host.to_posix_path(r"\\server\share\Freehand") == "//server/share/Freehand"
    translated = host.shell_env({"FREEHAND_HOME": r"\\server\share\Freehand",
                                 "FREEHAND_SESSION": r"\\server\share\Sessions\current"})
    assert translated == {"FREEHAND_HOME": "//server/share/Freehand",
                          "FREEHAND_SESSION": "//server/share/Sessions/current"}
    assert host.quote_path(native).startswith("'")
    assert host.quote_path(native).endswith("'")


def test_command_lines_keep_windows_quoting_rules():
    assert host.split_command(r'"C:\Program Files\Code\Code.exe" --wait') == [
        r"C:\Program Files\Code\Code.exe", "--wait"]
    assert host.split_command('HOME="a b" ARG="a=b"') == ["HOME=a b", "ARG=a=b"]
    assert host.split_command('"one two" ""') == ["one two", ""]


def test_a_held_session_lock_is_seen_in_this_process(tmp_path):
    path = tmp_path / "x.lock"
    lock = host.FileLock(path, blocking=False)
    assert lock.acquire()
    try:
        assert path.stat().st_size == 0
        assert host.is_locked(path)
        assert not host.FileLock(path, blocking=False).acquire()
    finally:
        lock.release()
    assert not host.is_locked(path)


def test_the_session_lock_is_outside_the_session_and_stable(tmp_path):
    first = host.session_lock_path(tmp_path / "abc")
    second = host.session_lock_path(tmp_path / "abc")
    assert first == second and tmp_path not in first.parents
    assert "freehand-locks" in first.parts


@pytest.mark.parametrize("sid", [r"nested\session", "D:session", "session:stream", "session.", "session "])
def test_web_session_ids_must_be_single_windows_directory_names(tmp_path, monkeypatch, sid):
    from freehand import server, session

    hub = server.Hub(tmp_path)
    monkeypatch.setattr(session, "sessions_dir", lambda: pytest.fail("Invalid ID reached the filesystem"))
    with pytest.raises(server.ApiError, match="No such session"):
        hub.controller(sid)
    assert not hub.controllers


def test_conpty_is_reported_on_supported_windows():
    assert isinstance(host.conpty_supported(), bool)


def test_the_conpty_child_starts_with_the_pseudo_console_handles():
    """Without STARTF_USESTDHANDLES a child under redirected stdio keeps the parent's pipe and the terminal stays empty."""
    if not host.conpty_supported():
        pytest.skip("ConPTY APIs require Windows 10 1809")
    from freehand import winpty

    startup = winpty.ConPty._startup_info(ctypes.create_string_buffer(8))
    assert startup.StartupInfo.dwFlags & winpty.STARTF_USESTDHANDLES
    assert startup.StartupInfo.hStdInput is None and startup.StartupInfo.hStdOutput is None
    assert startup.StartupInfo.hStdError is None and startup.StartupInfo.cb == ctypes.sizeof(winpty.STARTUPINFOEXW)


def test_failed_conpty_spawn_closes_both_descriptors(tmp_path, monkeypatch):
    if not host.conpty_supported():
        pytest.skip("ConPTY APIs require Windows 10 1809")
    from freehand import winpty

    fds = []

    def fail(self, cwd, env):
        fds.extend((self._input_fd, self._output_fd))
        raise OSError("did not start")

    monkeypatch.setattr(winpty.ConPty, "_spawn", fail)
    with pytest.raises(OSError, match="did not start"):
        winpty.ConPty([os.environ["COMSPEC"]], str(tmp_path), dict(os.environ))
    assert len(fds) == 2
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.parametrize(("shell", "command", "expected"), [
    ("bash", "printf 'line-%s\\n' 涓枃", "line-涓枃"),
    ("powershell", "[Console]::WriteLine('line-' + 'ready')", "line-ready"),
    ("cmd", "echo line-ready", "line-ready"),
])
def test_line_terminal_runs_commands_terminated_by_browser_enter(tmp_path, monkeypatch, shell, command, expected):
    from freehand.terminals import Terminal

    monkeypatch.setenv("FREEHAND_SHELL", shell)
    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    terminal = Terminal(tmp_path, "owner")
    try:
        assert terminal.read()["mode"] == "line"
        terminal.write(command + "\r")
        wait_until(lambda: expected + "\r\n" in terminal.read()["output"], what="line terminal output")
        terminal.write("exit\n")
        assert terminal.process.wait(timeout=10) == 0
        wait_until(lambda: terminal.process.stdin.closed and terminal.process.stdout.closed,
                   what="the line terminal pipes to close")
    finally:
        terminal.close()


@pytest.mark.parametrize("profile", ["powershell", "pwsh"])
def test_line_powershell_round_trips_the_hidden_consoles_code_page(tmp_path, monkeypatch, profile):
    from freehand.terminals import Terminal, windows_terminal_profiles

    selected = windows_terminal_profiles(tmp_path).get(profile)
    if not selected:
        pytest.skip(f"{profile} unavailable")
    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    sample = "中文éあ".encode("oem", "replace").decode("oem")
    terminal = Terminal(tmp_path, "owner", selected)
    try:
        terminal.write(f"[Console]::WriteLine('roundtrip-{sample}')\r")
        terminal.write("exit\r")
        assert terminal.process.wait(timeout=15) == 0
        wait_until(lambda: terminal.process.stdout.closed, what="PowerShell output to drain")
        assert f"roundtrip-{sample}\r\n" in terminal.read()["output"]
    finally:
        terminal.close()


def test_selected_git_bash_starts_in_the_workspace_with_its_own_environment(tmp_path, monkeypatch):
    from freehand.terminals import Terminal, windows_terminal_profiles

    cwd = tmp_path / "工作 文件夹"
    cwd.mkdir()
    monkeypatch.setenv("FREEHAND_SHELL", "cmd")
    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    terminal = Terminal(cwd, "owner", windows_terminal_profiles()["bash"])
    try:
        terminal.write('printf "from=%s home=%s\n" "$(cygpath -aw "$PWD")" "$FREEHAND_HOME"\r')
        expected = f"from={cwd} home={host.to_posix_path(os.environ['FREEHAND_HOME'])}"
        wait_until(lambda: expected in terminal.read()["output"], what="the workspace and translated home")
    finally:
        terminal.close()


def test_install_ps1_parses_and_mentions_the_windows_installer():
    root = Path(__file__).resolve().parents[1]
    script = root / "install.ps1"
    assert script.is_file() and "uv tool install" in script.read_text(encoding="utf-8")
    command = ('$e=$null; $t=$null; [System.Management.Automation.Language.Parser]::ParseFile('
               f'"{script}", [ref]$t, [ref]$e) | Out-Null; if ($e) {{ exit 1 }}')
    result = subprocess.run(["powershell", "-NoProfile", "-Command", command], capture_output=True, text=True,
                            timeout=30)
    assert result.returncode == 0, result.stderr


def test_the_desktop_build_targets_windows():
    root = Path(__file__).resolve().parents[1] / "desktop"
    data = json.loads((root / "package.json").read_text(encoding="utf-8"))
    win = data["build"]["win"]
    assert win["icon"].endswith("icon.ico") and (root / win["icon"]).is_file()
    assert {t["target"] for t in win["target"]} == {"nsis", "portable"}
    assert data["build"]["nsis"]["artifactName"] != data["build"]["portable"]["artifactName"]
    assert data["scripts"]["bundle:cli"].startswith("node ")


def test_doctor_reports_a_native_windows_installation(tmp_path):
    env = {**os.environ, "FREEHAND_HOME": str(tmp_path / "home")}
    result = subprocess.run([sys.executable, "-m", "freehand", "doctor"], capture_output=True, text=True,
                            env=env, timeout=60)
    assert "win32" in result.stdout
    assert "long paths" in result.stdout
    assert "shell" in result.stdout
    assert "ConPTY output verified" in result.stdout or "integrated terminals use line mode" in result.stdout


@pytest.mark.parametrize(("extra", "expected"), [(None, True), ("*S-1-5-32-545:(OI)(CI)(R)", False)])
def test_doctor_acl_recognizes_owner_rights_without_allowing_other_users(tmp_path, extra, expected):
    from freehand import cli

    folder = tmp_path / "acl"
    folder.mkdir()
    argv = ["icacls", str(folder), "/inheritance:r", "/grant:r", "*S-1-3-4:(OI)(CI)(F)"]
    if extra:
        argv.append(extra)
    result = subprocess.run(argv, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert cli._private_windows_acl(folder) is expected


def test_windows_update_identifies_the_published_version_and_pins_the_install_source(monkeypatch, capsys):
    from freehand import cli

    monkeypatch.setattr(cli, "__version__", "0.1.5")
    monkeypatch.setattr(cli.auth, "get_json", lambda url, timeout: [
        {"tag_name": "v9.0.0", "draft": True}, {"tag_name": "vbad", "draft": False},
        {"tag_name": "v0.2.1", "draft": False, "prerelease": True}, {"tag_name": "v0.2.0", "draft": False},
    ] if url == cli.WINDOWS_RELEASES_API else [])
    assert cli.main(["update"]) == 0
    output = capsys.readouterr().out
    assert "0.1.5 → 0.2.1" in output
    assert 'uv tool install --python 3.12 --upgrade "git+https://github.com/PinBoDHua/' in output
    assert 'FreeHandWindows@v0.2.1#subdirectory=port"' in output


def test_windows_update_handles_an_empty_feed_or_network_failure(monkeypatch, capsys, isolated_home):
    from freehand import cli

    installed = isolated_home / "installation-marker"
    isolated_home.mkdir()
    installed.write_bytes(b"existing version")

    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(cli.auth, "get_json", lambda *args, **kwargs: [])
    assert cli.main(["update"]) == 0
    assert "no newer Windows release" in capsys.readouterr().out
    monkeypatch.setattr(cli.auth, "get_json", offline)
    assert cli.main(["update"]) == 1
    assert "Could not check Windows releases" in capsys.readouterr().err
    assert installed.read_bytes() == b"existing version"


def test_doctor_repairs_private_state_permissions(tmp_path, monkeypatch, capsys):
    from freehand import cli

    folder = tmp_path.resolve() / "custom state"
    folder.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(folder))
    draft = folder / "workbench.sqlite3"
    draft.write_bytes(b"fixture draft")
    # Elevated Windows runners may assign new files to the Administrators group by default.
    account = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], timeout=10)
    sid = account.strip().rsplit(b",", 1)[1].strip(b'"').decode("ascii")
    for path, rule in [(folder, "*S-1-5-32-545:(OI)(CI)(IO)(R)"), (draft, "*S-1-5-32-545:(R)")]:
        subprocess.run(["icacls", str(path), "/setowner", "*" + sid], check=True, capture_output=True, timeout=10)
        subprocess.run(["icacls", str(path), "/grant", rule], check=True, capture_output=True, timeout=10)
        assert cli._private_windows_acl(path) is False
    cli.main(["doctor", "--fix-permissions"])
    assert "workbench.sqlite3" in capsys.readouterr().out
    assert cli._private_windows_acl(folder) is True
    assert cli._private_windows_acl(draft) is True
    assert draft.read_bytes() == b"fixture draft"



def test_devnull_streams_are_not_a_terminal(monkeypatch):
    with open(os.devnull, "r") as stdin, open(os.devnull, "w") as stdout:
        assert stdin.isatty() and stdout.isatty()      # the NUL device is a character device, not a terminal
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.delenv("FREEHAND_WINPTY", raising=False)
        assert host.needs_winpty() is False


def test_a_cli_with_devnull_streams_does_not_restart_itself_under_winpty(tmp_path):
    env = {**os.environ, "FREEHAND_HOME": str(tmp_path / "home")}
    result = subprocess.run([sys.executable, "-m", "freehand", "mcp", "list"], stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, timeout=60)
    assert result.returncode == 0 and b"tty" not in result.stderr.lower()


@pytest.mark.parametrize(("name", "expected"), [
    (r"\msys-0123456789abcdef-pty0-from-master", True),
    (r"\cygwin-0123456789abcdef-pty3-to-master", True),
    (r"\Device\NamedPipe\msys-0123456789abcdef-pty1-to-master", True),
    (r"\msys-0123456789abcdef-pty0-from-master-nat", True),
    (r"\msys-", False),
    (r"\msys-0123-pty0-from-master-", False),
    (r"\msys-0123-console-from-master", False),
    (r"\.\pipe\something", False),
    ("", False),
])
def test_only_msys_and_cygwin_pty_pipes_are_mintty_terminals(name, expected):
    assert host.is_cygwin_pty_name(name) is expected


def test_a_plain_pipe_is_not_a_mintty_terminal():
    read, write = os.pipe()
    try:
        with os.fdopen(read, "rb", 0) as reader:
            assert host.cygwin_terminal(reader) is False
    finally:
        os.close(write)
    assert host.cygwin_terminal(None) is False


def test_the_persistent_mcp_daemon_publishes_a_private_loopback_state(tmp_path, capsys):
    from freehand import cli, mcp, session
    from freehand.runtime import auth

    server = tmp_path / "stateful.py"
    server.write_text(
        "import json, sys\n"
        "count = 0\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    method = m.get('method')\n"
        "    if method == 'initialize':\n"
        "        res = {'protocolVersion': m['params']['protocolVersion'], 'capabilities': {}}\n"
        "    elif method == 'tools/list':\n"
        "        res = {'tools': [{'name': 'inc'}]}\n"
        "    elif method == 'tools/call':\n"
        "        count += 1\n"
        "        res = {'content': [{'type': 'text', 'text': f'n={count}'}]}\n"
        "    else:\n"
        "        continue\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8")
    assert cli.main(["mcp", "add", "counter", "--persistent", "--", sys.executable, str(server)]) == 0
    capsys.readouterr()
    spec = session.load_settings()["mcp_servers"]["counter"]
    assert isinstance(mcp.open_client("counter", spec), mcp.PersistentClient)
    state_path = mcp._daemon_state_path("counter", spec)
    try:
        assert cli.main(["mcp", "call", "counter", "inc"]) == 0
        assert capsys.readouterr().out.strip() == "n=1"
        assert cli.main(["mcp", "call", "counter", "inc"]) == 0
        assert capsys.readouterr().out.strip() == "n=2"       # one server lived across both calls
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state["url"].startswith("tcp://127.0.0.1:") and state["pid"] > 0
        assert len(state["token"]) >= 32
        assert state["token"] not in (auth.home() / "config.json").read_text(encoding="utf-8")
        with pytest.raises(mcp.McpError):
            mcp._sock_call(state["url"], {"op": "ping"}, 2.0, token="wrong")
    finally:
        assert mcp.stop_daemon("counter", spec)
    wait_until(lambda: not state_path.exists(), what="the persistent daemon's state file")


def test_an_atomic_write_waits_for_a_reader_that_holds_the_file_open(tmp_path):
    path = tmp_path / "meta.json"
    path.write_text("old")
    replacement = tmp_path / "replacement.tmp"
    replacement.write_text("new")
    reader = open(path, encoding="utf-8")
    closer = threading.Timer(0.15, reader.close)
    closer.start()
    try:
        host.replace_file(replacement, path)      # Windows says WinError 5 until the reader lets go
    finally:
        closer.cancel()
        reader.close()
    assert path.read_text(encoding="utf-8") == "new"


def test_concurrent_saves_of_one_session_file_all_succeed(tmp_path):
    from freehand.runtime import agent as runtime_agent

    path = tmp_path / "meta.json"
    errors = []

    def write(number):
        try:
            for step in range(25):
                runtime_agent.write_json(path, {"writer": number, "step": step, "padding": "x" * 200})
        except Exception as exc:                   # noqa: BLE001 - the assertion reports what went wrong
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(number,)) for number in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not errors, errors[:3]
    assert not [thread for thread in threads if thread.is_alive()]
    assert json.loads(path.read_text(encoding="utf-8"))["padding"] == "x" * 200


def test_an_mcp_server_started_through_a_batch_shim_works(tmp_path, monkeypatch):
    """`npx` is a .cmd shim on Windows: CreateProcess cannot start the bare name, though PATH offers it."""
    from freehand import mcp
    from test_mcp import STDIO_SERVER

    server = tmp_path / "server.py"
    server.write_text(STDIO_SERVER)
    shim = tmp_path / "my-mcp.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{server}" %*\r\n')
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + (os.environ.get("PATH") or ""))
    with mcp.Client("shim", {"command": "my-mcp"}) as client:
        assert [tool["name"] for tool in client.tools()] == ["echo", "fail"]


def test_the_sign_in_callback_does_not_share_an_occupied_port():
    """Windows SO_REUSEADDR would let a second listener take the port the browser is about to call back on."""
    from freehand.runtime import auth

    first = auth._Callback("state-a", 0)
    try:
        second = auth._Callback("state-b", first.port)
        try:
            assert second.port != first.port
        finally:
            second.close()
    finally:
        first.close()


def test_a_core_command_environment_keeps_what_windows_needs():
    from freehand.runtime import shellenv

    env = {"Path": r"C:\Windows", "SystemRoot": r"C:\Windows", "ComSpec": r"C:\Windows\system32\cmd.exe",
           "PATHEXT": ".EXE;.CMD", "TEMP": r"C:\Temp", "TMP": r"C:\Temp", "USERPROFILE": r"C:\Users\me",
           "HOMEDRIVE": "C:", "HOMEPATH": r"\Users\me", "APPDATA": r"C:\Users\me\AppData\Roaming",
           "LOCALAPPDATA": r"C:\Users\me\AppData\Local", "SECRET_TOKEN": "x"}
    kept = shellenv.filter_env(env, {"inherit": "core", "ignore_default_excludes": False})
    for key in ("Path", "SystemRoot", "ComSpec", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        assert key in kept
    assert "SECRET_TOKEN" not in kept


def test_a_bare_program_name_resolves_to_its_windows_batch_shim(tmp_path, monkeypatch):
    shim = tmp_path / "myeditor.cmd"
    shim.write_text("@echo off\r\n")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + (os.environ.get("PATH") or ""))
    assert os.path.normcase(host.resolve_program("myeditor")) == os.path.normcase(str(shim))


def test_windows_program_lookup_respects_pathext_and_skips_working_folders(tmp_path, monkeypatch):
    launch, project, tools = (tmp_path / name for name in ("launch", "项目", "installed tools"))
    for folder in (launch, project, tools, launch / "relative"):
        folder.mkdir()
        (folder / "helper.cmd").touch()
        (folder / "helper.exe").touch()
    monkeypatch.chdir(launch)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", "relative", str(launch), str(project), f'"{tools}"')))
    monkeypatch.setenv("PATHEXT", ".CMD;.EXE")
    assert Path(host.resolve_program("helper", project)) == tools / "helper.cmd"
    assert Path(host.resolve_program("helper.exe", project)) == tools / "helper.exe"
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    assert Path(host.resolve_program("helper", project)) == tools / "helper.exe"
    assert Path(host.resolve_program(r".\helper.cmd")) == launch / "helper.cmd"
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(launch), str(project))))
    with pytest.raises(FileNotFoundError):
        host.resolve_program("helper", project)


def test_windows_shells_and_helpers_ignore_local_names(tmp_path, monkeypatch):
    from freehand import limits, terminals

    project = tmp_path / "project"
    tools = tmp_path / "installed tools"
    for folder in (project, tools):
        folder.mkdir()
        for name in ("pwsh.exe", "powershell.exe", "winpty.exe", "codex.cmd", "npm.cmd", "bash.exe"):
            (folder / name).touch()
    monkeypatch.chdir(project)
    monkeypatch.setenv("PATH", os.pathsep.join((str(project), str(tools))))
    monkeypatch.delenv("FREEHAND_BASH", raising=False)
    monkeypatch.delenv("COMSPEC", raising=False)
    assert Path(host.winpty_path()) == tools / "winpty.exe"
    assert Path(host.powershell_path()) == tools / "pwsh.exe"
    profiles = terminals.windows_terminal_profiles()
    for profile, file in (("pwsh", "pwsh.exe"), ("powershell", "powershell.exe"), ("bash", "bash.exe")):
        assert Path(profiles[profile][1]) == tools / file
    assert Path(profiles["cmd"][1]).is_absolute()
    assert Path(limits.find_codex()) == tools / "codex.cmd"
    assert Path(limits.find_npm()) == tools / "npm.cmd"


def test_mcp_missing_program_never_retries_by_name(tmp_path, monkeypatch):
    from freehand import mcp

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "my-server.cmd").touch()
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected launch"))
    with pytest.raises(mcp.McpError, match="could not start") as error:
        mcp.Stdio({"command": "my-server", "args": ["--private-option"]})
    assert "private-option" not in str(error.value)


def test_git_output_is_decoded_as_utf8_on_a_python_with_a_legacy_locale(tmp_path):
    """The installed 3.12 CLI and CI run with the ANSI code page; git writes UTF-8 paths."""
    work = tmp_path / "椤圭洰璇存槑"
    work.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=work, check=True)
    code = ("import sys; from pathlib import Path; from freehand import session; "
            "print('ok' if session.git_root(Path(sys.argv[1])) == Path(sys.argv[1]).resolve() else 'bad')")
    result = subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, str(work)], capture_output=True,
                            text=True, encoding="utf-8", timeout=60)
    assert "ok" in result.stdout, result.stdout + result.stderr



def _read_windows_clipboard() -> str:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
    if not user32.OpenClipboard(None):
        pytest.skip("this session has no clipboard")
    try:
        handle = user32.GetClipboardData(13)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def test_the_tui_copy_uses_the_windows_clipboard():
    from freehand import tui
    from freehand.runtime import host

    previous = _read_windows_clipboard()
    text = "freehand clipboard 涓枃"
    if not host.set_clipboard_text(text):
        pytest.skip("this session has no clipboard")
    try:
        assert _read_windows_clipboard() == text

        class Output:
            def write_raw(self, _data):
                raise AssertionError("the OSC 52 fallback was used")

            def flush(self):
                pass

        tui.copy_to_clipboard("freehand-by-tui", Output())
        assert _read_windows_clipboard() == "freehand-by-tui"
    finally:
        host.set_clipboard_text(previous)



def test_the_editor_command_resolves_a_windows_batch_shim(tmp_path, monkeypatch):
    from freehand import tui

    shim = tmp_path / "myeditor.cmd"
    shim.write_text("@echo off\r\n")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + (os.environ.get("PATH") or ""))
    monkeypatch.setenv("VISUAL", "myeditor")
    argv = tui.editor_command("notes.md", "text")
    assert os.path.normcase(argv[0]) == os.path.normcase(str(shim))



def test_the_powershell_installer_refuses_to_replace_a_running_freehand():
    script = (Path(__file__).resolve().parents[1] / "install.ps1").read_text(encoding="utf-8")
    assert "Get-Process -Name freehand" in script
    assert "then run this installer again" in script



@pytest.mark.parametrize("same_directory", [True, False], ids=["target", "similar-directory"])
def test_installer_guard_matches_only_the_executable_being_replaced(tmp_path, same_directory):
    """Windows cannot replace a running image; the installer says so before uv fails halfway through."""
    tools_dir, bin_dir = tmp_path / "tools", tmp_path / "bin"
    tools_dir.mkdir(), bin_dir.mkdir()
    (tools_dir / "uv.cmd").write_text(
        '@echo off\r\nif "%1 %2"=="tool dir" (\r\n  echo ' + str(bin_dir) + '\r\n  exit /b 0\r\n)\r\nexit /b 1\r\n',
        encoding="ascii")
    run_dir = bin_dir if same_directory else tmp_path / "bin-portable"
    run_dir.mkdir(exist_ok=True)
    exe = run_dir / "freehand.exe"
    shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "ping.exe", exe)
    running = subprocess.Popen([str(exe), "-n", "30", "127.0.0.1"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.6)
        env = {**os.environ, "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
               "UV_TOOL_DIR": str(tmp_path / "toolenv")}
        result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                 str(Path(__file__).resolve().parents[1] / "install.ps1"), "-NoGit"],
                                capture_output=True, text=True, encoding="utf-8", errors="replace",
                                env=env, timeout=120)
        assert result.returncode == 1
        if same_directory:
            assert "Freehand is running from" in result.stdout
            assert "then run this installer again" in result.stdout
        else:
            assert "Installing Freehand" in result.stdout
            assert "uv tool install failed" in result.stderr
    finally:
        running.kill()
        running.wait(10)


def test_the_installer_handles_a_chatty_uv_and_still_finds_the_installed_cli(tmp_path):
    """`uv tool dir --bin` may print extra lines; the installer must trim and not fail on a nonzero pipeline status."""
    tools_dir, bin_dir = tmp_path / "tools", tmp_path / "bin"
    tools_dir.mkdir(), bin_dir.mkdir()
    stub = Path(os.environ["SystemRoot"]) / "System32" / "curl.exe"      # exits 0 for --version, like the CLI
    (tools_dir / "uv.cmd").write_text(
        "@echo off\r\n"
        'if "%1 %2"=="tool dir" (\r\n'
        "  echo   " + str(bin_dir) + "  \r\n"
        "  echo a chatty second line\r\n"
        "  exit /b 0\r\n"
        ")\r\n"
        'if "%1 %2"=="tool install" (\r\n'
        '  copy /y "' + str(stub) + '" "' + str(bin_dir / "freehand.exe") + '" >nul\r\n'
        "  exit /b 0\r\n"
        ")\r\n"
        "exit /b 1\r\n", encoding="ascii")
    env = {**os.environ, "PATH": str(tools_dir) + os.pathsep + os.environ["PATH"],
           "UV_TOOL_DIR": str(tmp_path / "toolenv"), "UV_TOOL_BIN_DIR": str(bin_dir)}
    result = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                             str(Path(__file__).resolve().parents[1] / "install.ps1"),
                             "-NoGit", "-InstallSpec", str(tmp_path)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            env=env, timeout=120)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Freehand is installed" in result.stdout
    assert (bin_dir / "freehand.exe").is_file()



def test_interrupting_a_command_in_a_line_terminal_keeps_the_shell(tmp_path, monkeypatch):
    """Ctrl-C in the line-mode terminal must stop the command, not the shell (Git Bash wraps itself twice)."""
    from freehand.runtime import host
    from freehand.terminals import Terminal

    if host.shell()[0] not in ("bash", "sh"):
        pytest.skip("needs Git Bash as the shell")
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    terminal = Terminal(tmp_path, "owner")
    try:
        assert terminal.read()["mode"] == "line"
        terminal.write("sleep 30\r")
        # Git Bash fork-reparents a command, so the terminal's job, not the process tree, lists it.
        running = lambda: any(host.process_name(pid).lower() == "sleep.exe" for pid in terminal.job.pids())
        wait_until(running, what="the sleep command")
        terminal.write("\x03")
        wait_until(lambda: not running(), what="the command to stop")
        assert terminal.process.poll() is None, "the shell itself must stay alive"
    finally:
        terminal.close()


def test_the_tool_decodes_cmd_output_in_the_console_code_page(monkeypatch):
    from freehand.runtime import host

    monkeypatch.setenv("FREEHAND_SHELL", "cmd")
    assert host.shell_output_encoding() == "oem"
    # Select a non-ASCII sample representable by the host OEM code page (e.g. 437 or 936).
    sample = "中文éüΩあ".encode("oem", "ignore").decode("oem")
    assert sample
    result = subprocess.run(host.shell_command(f"echo {sample}"), capture_output=True, stdin=subprocess.DEVNULL,
                            **host.group_kwargs(), timeout=60)
    assert result.returncode == 0 and result.stdout.decode(host.shell_output_encoding()).strip() == sample


def test_the_tool_decodes_powershell_output_in_its_own_encoding(monkeypatch):
    from freehand.runtime import host

    monkeypatch.setenv("FREEHAND_SHELL", "powershell")
    assert host.shell()[0] == "powershell" and host.shell_output_encoding() == "oem"
    result = subprocess.run(host.shell_command("Write-Output ([string][char]0x4E2D + [char]0x6587)"),
                            capture_output=True, stdin=subprocess.DEVNULL, **host.group_kwargs(), timeout=60)
    sample = "中文".encode("oem", "replace").decode("oem")
    assert result.returncode == 0 and result.stdout.decode(host.shell_output_encoding()).strip() == sample


def test_an_mcp_server_that_ignores_stdin_eof_is_killed_with_its_shim(tmp_path, monkeypatch):
    """A .cmd shim leaves the real MCP server as its grandchild; closing must not orphan it."""
    from freehand import mcp

    pidfile = tmp_path / "server.pid"
    script = tmp_path / "stubborn.py"
    script.write_text(
        "import json, os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m:\n"
        "        continue\n"
        "    result = ({'protocolVersion': m['params']['protocolVersion'], 'capabilities': {}}\n"
        "              if m.get('method') == 'initialize' else {'tools': []})\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': result}), flush=True)\n"
        "time.sleep(60)\n")
    shim = tmp_path / "stubborn-mcp.cmd"
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{script}" "{pidfile}" %*\r\n')
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + (os.environ.get("PATH") or ""))
    started = time.monotonic()
    with mcp.Client("stubborn", {"command": "stubborn-mcp"}) as client:
        assert client.tools() == []
    elapsed = time.monotonic() - started
    worker = int(pidfile.read_text())
    wait_until(lambda: not host.pid_alive(worker), what="the real MCP server behind the .cmd shim to stop")
    assert elapsed < 15


def test_an_mcp_shim_that_exits_and_leaves_the_server_behind_is_still_cleaned_up(tmp_path, monkeypatch):
    """`start /b` lets cmd.exe exit at once; the job object still owns (and ends) the real server."""
    from freehand import mcp

    pidfile = tmp_path / "detached.pid"
    script = tmp_path / "detached.py"
    script.write_text(
        "import json, os, sys, time\n"
        "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
        "for line in sys.stdin:\n"
        "    m = json.loads(line)\n"
        "    if 'id' not in m:\n"
        "        continue\n"
        "    result = ({'protocolVersion': m['params']['protocolVersion'], 'capabilities': {}}\n"
        "              if m.get('method') == 'initialize' else {'tools': []})\n"
        "    print(json.dumps({'jsonrpc': '2.0', 'id': m['id'], 'result': result}), flush=True)\n"
        "time.sleep(60)\n")
    shim = tmp_path / "detached-mcp.cmd"
    shim.write_text(f'@echo off\r\nstart "" /b "{sys.executable}" "{script}" "{pidfile}"\r\n')
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + (os.environ.get("PATH") or ""))
    with mcp.Client("detached", {"command": "detached-mcp"}) as client:
        assert client.tools() == []
    worker = int(pidfile.read_text())
    wait_until(lambda: not host.pid_alive(worker), what="the detached MCP server to stop")


def test_windows_line_terminal_bounds_input_when_the_child_is_not_reading(tmp_path, monkeypatch):
    import time
    from types import SimpleNamespace

    from freehand import terminals

    popen = subprocess.Popen

    def start_child(_args, **kwargs):
        return popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)

    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    monkeypatch.setattr(host, "shell", lambda cwd=None: ("bash", sys.executable))
    monkeypatch.setattr(terminals, "subprocess", SimpleNamespace(Popen=start_child, PIPE=subprocess.PIPE,
                        STDOUT=subprocess.STDOUT, TimeoutExpired=subprocess.TimeoutExpired))
    terminal = terminals.Terminal(tmp_path, "owner")
    try:
        started = time.monotonic()
        with pytest.raises(ValueError, match="Terminal input is busy"):
            for _ in range(64):
                terminal.write("x" * terminals.INPUT_LIMIT)
        assert time.monotonic() - started < 2
        with pytest.raises(ValueError, match="limited to 64 KB"):
            terminal.write("\n" * terminals.INPUT_LIMIT)  # CRLF expansion must also fit the limit
        terminal.write("\x03")
        assert terminal._line_input.empty()
    finally:
        terminal.close()
    assert terminal.process.poll() is not None and not terminal._line_writer.is_alive()
    assert terminal.process.stdin.closed


def test_project_git_lookup_uses_the_absolute_install_path(tmp_path, monkeypatch):
    from freehand import session

    launch, workspace, installed = (tmp_path / name for name in ("launch", "working folder", "Git install"))
    for folder in (launch, workspace, installed, launch / "relative"):
        folder.mkdir()
        (folder / "git.exe").touch()
    monkeypatch.chdir(launch)
    monkeypatch.setenv("PATH", os.pathsep.join(("", ".", "relative", str(launch), str(workspace), f'"{installed}"')))

    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["cwd"] == workspace
        return subprocess.CompletedProcess(command, 0, stdout=str(workspace))

    monkeypatch.setattr(session.subprocess, "run", run)
    assert session.git_root(workspace) == workspace
    assert calls == [[str((installed / "git.exe").resolve()), "-c", "core.fsmonitor=false",
                      "rev-parse", "--show-toplevel"]]
    monkeypatch.setenv("PATH", os.pathsep.join(("", "relative", str(launch), str(workspace))))
    assert session.git_root(workspace) is None
    assert len(calls) == 1


def test_doctor_does_not_repair_a_different_owners_acl(tmp_path, monkeypatch, capsys):
    from freehand import cli

    folder = tmp_path / "other owner"
    folder.mkdir()
    monkeypatch.setenv("FREEHAND_HOME", str(folder))
    run = subprocess.run

    def simulate_other_owner(argv, *args, **kwargs):
        if kwargs.get("env", {}).get("FREEHAND_ACL_TARGET") == str(folder):
            # Exercise the Windows script without taking ownership or requiring an elevated test runner.
            script = argv[-1].replace("$owner = $acl.GetOwner($type).Value", "$owner = 'S-1-5-32-545'")
            argv = [*argv[:-1], script]
        return run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", simulate_other_owner)
    assert cli.main(["doctor", "--fix-permissions"]) == 1
    output = capsys.readouterr().out
    assert "Owned by another account" in output and "Sign in as the owner" in output


# ---- Audit fixes: hooks, shells, process lifetime, and live output ------------------------------------------------ #
def test_a_posix_hook_script_blocks_a_command_on_windows(tmp_path, isolated_home, monkeypatch):
    from freehand import hooks, session

    script = tmp_path / "check.sh"
    script.write_text("""#!/bin/sh
echo POSIX_HOOK_OK >&2
exit 1
""", encoding="utf-8", newline=chr(10))
    session.save_setting("hooks", {"pre_bash": [{"command": str(script), "timeout_s": 10}]})
    assert hooks.run_event("pre_bash", {"command": "echo forbidden"}, blocking=True) == "POSIX_HOOK_OK"

    home = tmp_path / "hook-home"
    hookdir = home / ".freehand" / "hooks"
    hookdir.mkdir(parents=True)
    (hookdir / "tilde.sh").write_text("""#!/bin/sh
echo TILDE_BLOCK >&2
exit 2
""", encoding="utf-8", newline=chr(10))
    monkeypatch.setenv("HOME", str(home))
    session.save_setting("hooks", {"pre_bash": [{"command": "~/.freehand/hooks/tilde.sh", "timeout_s": 10}]})
    assert hooks.run_event("pre_bash", {"command": "echo forbidden"}, blocking=True) == "TILDE_BLOCK"


def test_a_posix_hook_is_not_silently_allowed_without_bash(tmp_path, isolated_home, monkeypatch):
    from freehand import hooks, session

    script = tmp_path / "check.sh"
    script.write_text("""#!/bin/sh
exit 1
""", encoding="utf-8", newline=chr(10))
    session.save_setting("hooks", {"pre_bash": [{"command": str(script), "timeout_s": 10}]})
    monkeypatch.setenv("FREEHAND_SHELL", "cmd")
    monkeypatch.setattr(host, "bash_path", lambda cwd=None: None)
    reason = hooks.run_event("pre_bash", {"command": "echo hi"}, blocking=True)
    assert reason and "Git Bash" in reason


def test_hooks_hide_console_use_a_group_and_kill_the_tree_on_timeout(tmp_path, isolated_home, monkeypatch):
    from freehand import hooks

    script = tmp_path / "slow.py"
    script.write_text("""import time
time.sleep(30)
""", encoding="utf-8")
    monkeypatch.setattr(hooks, "configured",
                        lambda event: [{"command": f"{sys.executable} {script}", "timeout_s": 1.0}])
    real_popen = subprocess.Popen
    calls = []

    def start(*args, **kwargs):
        calls.append((args, kwargs))
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(hooks.subprocess, "Popen", start)
    started = time.monotonic()
    reason = hooks.run_event("pre_bash", {"command": "echo hi"}, blocking=True)
    assert reason and "timed out" in reason and time.monotonic() - started < 8
    hook_calls = [kwargs for _args, kwargs in calls if hasattr(kwargs.get("stdin"), "write")]
    assert hook_calls
    flags = hook_calls[0]["creationflags"]
    assert flags & host.CREATE_NO_WINDOW and flags & host.CREATE_NEW_PROCESS_GROUP
    assert any("taskkill" in str(args).lower() for args, _kwargs in calls)


def test_run_shell_returns_when_a_background_child_holds_output_open(tmp_path, monkeypatch):
    from freehand import inputs

    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    started = time.monotonic()
    code, output = inputs.run_shell("sleep 5 & echo background-started", tmp_path, 1000)
    assert code == 0 and "background-started" in output
    assert time.monotonic() - started < 4


def test_own_command_is_executable_in_powershell_fallback(monkeypatch):
    from freehand import session

    monkeypatch.setenv("FREEHAND_SHELL", "powershell")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    command = session.own_command()
    assert command.startswith("& '") and command.endswith(" -m freehand")
    done = subprocess.run(host.shell_command(command + " --version"), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and "freehand" in (done.stdout + done.stderr).lower()


def test_tool_bash_exposes_freehand_session_as_a_posix_path_in_git_bash(tmp_path, isolated_home, monkeypatch):
    from freehand import session
    from freehand.runtime.agent import Agent

    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    work = tmp_path / "work"
    work.mkdir()
    directory = session.create(work, interactive=True, project=False)
    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()
    output = agent.tool_bash({"command": 'printf "SESSION=%s" "$FREEHAND_SESSION"'}, 1)
    assert f"SESSION={host.to_posix_path(directory)}" in output


def test_an_overlong_command_writes_its_report_file_through_a_script(tmp_path, isolated_home, monkeypatch):
    from freehand import session
    from freehand.runtime.agent import Agent

    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    created = []
    write_script = host._write_command_script

    def record_script(command, kind):
        path = write_script(command, kind)
        created.append(path)
        return path

    monkeypatch.setattr(host, "_write_command_script", record_script)
    work = tmp_path / "work"
    work.mkdir()
    nl = chr(10)
    body = nl.join(f"line {i:05d}: " + ("report content " * 6) for i in range(1000))
    command = "cat > report.md <<'EOF'" + nl + body + nl + "EOF"
    assert len(command) > host._WINDOWS_COMMAND_LIMIT
    directory = session.create(work, interactive=True, project=False)
    agent = Agent(directory)
    agent.log_to_stderr = False
    agent.start()
    output = agent.tool_bash({"command": command}, 1)
    assert "exit 0" in output
    assert (work / "report.md").read_text(encoding="utf-8") == body + nl
    assert created and not any(path.exists() for path in created)


def test_an_overlong_powershell_command_is_staged_and_cleaned_up(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_SHELL", "powershell")
    if host.shell()[0] != "powershell":
        pytest.skip("needs Windows PowerShell")
    payload = "中文-" + ("x" * (host._WINDOWS_COMMAND_LIMIT + 2000))
    command = "Set-Content -Path report.txt -Value '" + payload + "' -Encoding UTF8"
    work = tmp_path / "work"
    work.mkdir()
    with host.command_runner(command, work, ()) as argv:
        assert argv[-2] == "-File"
        script = Path(argv[-1])
        assert script.is_file() and script.read_text(encoding="utf-8-sig").strip() == command
        done = subprocess.run(argv, cwd=work, capture_output=True, timeout=60, **host.group_kwargs(),
                              env=host.shell_env(dict(os.environ)))
        assert done.returncode == 0, done.stderr
    assert not script.exists()
    assert (work / "report.txt").read_text(encoding="utf-8-sig").strip() == payload


def test_an_overlong_cmd_command_is_staged_as_a_batch_script(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_SHELL", "cmd")
    if host.shell()[0] != "cmd":
        pytest.skip("needs cmd.exe")
    rows = [f"echo line-{i:04d}>>report.txt" for i in range(500)]
    command = chr(10).join(rows)
    work = tmp_path / "work"
    work.mkdir()
    with host.command_runner(command, work, ()) as argv:
        assert argv[1:4] == ["/d", "/s", "/c"] and argv[-1].lower().endswith(".cmd")
        assert Path(argv[-1]).read_bytes().count(bytes([13, 10])) == len(rows)
        done = subprocess.run(argv, cwd=work, capture_output=True, timeout=60, **host.group_kwargs(),
                              env=host.shell_env(dict(os.environ)))
        assert done.returncode == 0, done.stderr
    assert not Path(argv[-1]).exists()
    written = (work / "report.txt").read_text(encoding="oem").splitlines()
    assert written == [f"line-{i:04d}" for i in range(len(rows))]


def test_short_commands_stay_on_the_command_line(monkeypatch):
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    command = "printf 'short command'"
    with host.shell_runner(command) as argv:
        assert argv == host.shell_command(command)


def test_an_overlong_isolated_command_mounts_a_script(tmp_path, monkeypatch):
    docker = tmp_path / "docker.exe"
    docker.touch()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("FREEHAND_SANDBOX_IMAGE", "freehand-tools:local")
    monkeypatch.setenv("PATH", str(tmp_path))
    commands = []
    monkeypatch.setattr(host.subprocess, "run", lambda argv, **kwargs: commands.append(argv))
    command = "echo " + "x" * 40000
    with host.command_runner(command, project, (tmp_path / "private",)) as argv:
        assert argv[-3:-1] == ["start", "--attach"]
        create = commands[0]
        mount = next(str(x) for x in create if "target=/freehand-command" in str(x))
        source = Path(mount.split("source=", 1)[1].split(",", 1)[0])
        assert (source / "command.sh").read_text(encoding="utf-8") == command + chr(10)
        assert create[-1] == ". /freehand-command/command.sh"
        assert source.is_dir()
    assert not source.exists()


def test_install_codex_uses_hidden_group_and_kills_tree_on_timeout(monkeypatch):
    from freehand import limits

    seen, killed = {}, []

    class FakeProc:
        pid = 4242
        returncode = None

        def communicate(self, timeout=None):
            if timeout == limits.INSTALL_TIMEOUT_S:
                raise subprocess.TimeoutExpired("npm", timeout)
            return "", ""

    def popen(argv, **kwargs):
        seen.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(limits, "find_npm", lambda: "npm.cmd")
    monkeypatch.setattr(limits, "find_codex", lambda: None)
    monkeypatch.setattr(limits.subprocess, "Popen", popen)
    monkeypatch.setattr(limits.host, "kill_tree", lambda proc: killed.append(proc))
    result = limits.install_codex()
    assert result["ok"] is False and "did not finish" in result["detail"]
    flags = seen["creationflags"]
    assert flags & host.CREATE_NO_WINDOW and flags & host.CREATE_NEW_PROCESS_GROUP
    assert len(killed) == 1


def test_copilot_bridge_starts_hidden_and_stops_its_process_tree(monkeypatch):
    from freehand.runtime import copilot

    seen = []
    real = subprocess.Popen
    script = ('import sys,json; print(json.dumps({"result": {"authenticated": True}}), flush=True); '
              'sys.stdin.read()')

    def start(args, **kwargs):
        seen.append(kwargs)
        return real([sys.executable, "-u", "-c", script], **kwargs)

    monkeypatch.setattr(copilot, "available", lambda: True)
    monkeypatch.setattr(copilot.subprocess, "Popen", start)
    bridge = copilot.Bridge()
    try:
        assert bridge.request("status", timeout=10)["authenticated"] is True
    finally:
        bridge.close()
    assert seen and seen[0]["creationflags"] & host.CREATE_NO_WINDOW
    assert seen[0]["creationflags"] & host.CREATE_NEW_PROCESS_GROUP


def test_blocking_file_lock_does_not_retry_non_contention_errors(tmp_path, monkeypatch):
    def denied(fd):
        error = PermissionError(13, "access denied")
        error.winerror = 5
        raise error

    monkeypatch.setattr(host, "_lock_shared_windows", denied)
    started = time.monotonic()
    with pytest.raises(PermissionError):
        host.FileLock(tmp_path / "x.lock", shared=True).acquire()
    assert time.monotonic() - started < 2


def test_cancelable_iterator_uses_a_bounded_queue_and_stops_on_cancel():
    from freehand.runtime import providers

    class Agent:
        def __init__(self):
            self._cancel = threading.Event()

    class Watch:
        fired = False

        def ended(self):
            pass

        def error(self):
            return TimeoutError("stalled")

    agent = Agent()
    iterator = providers._CancelableIterator(agent, iter(range(10000)), Watch())
    assert iterator.queue.maxsize > 0
    stream = iter(iterator)
    assert next(stream) == 0
    agent._cancel.set()
    with pytest.raises(OSError, match="cancelled"):
        next(stream)
    assert iterator.aborted.is_set()


def test_socket_tracker_aborts_sockets_without_thread_id_cancellation():
    from freehand.runtime import providers

    class Sock:
        def __init__(self):
            self.closed = False

        def shutdown(self, how):
            self.closed = True

    class Agent:
        pass

    sock = Sock()
    tracker = providers._SocketTracker(Agent())
    tracker.track(sock)
    tracker.abort(cancel_io=True)
    assert sock.closed


def test_controller_live_output_uses_the_commands_encoding(tmp_path):
    from types import SimpleNamespace

    from freehand import control

    sample = "中文é".encode("oem", "ignore").decode("oem")
    assert sample
    ctl = object.__new__(control.Controller)
    ctl.agent = SimpleNamespace(out_dir=tmp_path)
    ctl.tail = None
    events = []
    ctl.emit = events.append
    ctl.follow_output("oem")
    try:
        nl = chr(10)
        (tmp_path / "t001_c1.txt").write_bytes(("$ echo" + nl + sample + nl).encode("oem"))
        wait_until(lambda: any(e.get("type") == "tool_output" and sample in e["delta"] for e in events),
                   timeout=5, what="the decoded live command output")
    finally:
        ctl.tail.set()


def test_tui_live_output_uses_the_commands_encoding(tmp_path):
    from rich.console import Console

    from freehand import ui

    sample = "中文é".encode("oem", "ignore").decode("oem")
    assert sample
    nl = chr(10)
    path = tmp_path / "out.txt"
    path.write_bytes(("$ echo " + sample + nl + sample + chr(13) + nl).encode("oem"))
    renderer = ui.Renderer(Console(file=io.StringIO(), force_terminal=False, width=100), live=True,
                           draw_spinner=False)
    renderer("tool_start", {"name": "bash", "args": {"command": f"echo {sample}"}, "output": str(path),
                            "encoding": "oem"})
    assert renderer.live_tail(4) == [sample]
    assert renderer.output_so_far() == sample + nl


def test_context_command_uses_notepad_by_default_on_windows(tmp_path, isolated_home, monkeypatch):
    from fakes import FakeResponses, say
    from freehand import session, ui

    from repl_driver import Driver

    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    called = []
    monkeypatch.setattr(ui.subprocess, "call", lambda argv: called.append(argv) or 0)
    srv = FakeResponses([[say("hi")]])
    try:
        session.save_setting("api_base", srv.url)
        drv = Driver(session.create(tmp_path, interactive=True), tmp_path)
        try:
            drv.send("/context" + chr(13))
            wait_until(lambda: called, what="the editor call")
            assert Path(called[0][0]).name.lower() in ("notepad", "notepad.exe")
            assert Path(called[0][-1]).name == "transcript.json"
        finally:
            drv.quit()
    finally:
        srv.close()


def test_gc_removes_read_only_files_and_reports_failures_honestly(tmp_path, isolated_home, monkeypatch, capsys):
    from freehand import cli

    old = time.time() - 45 * 86400
    entry = isolated_home / "trash" / "old-session"
    entry.mkdir(parents=True)
    read_only = entry / "pack.bin"
    read_only.write_bytes(b"x" * 100)
    os.chmod(read_only, stat.S_IREAD)
    os.utime(entry, (old, old))
    os.utime(read_only, (old, old))
    assert cli.main(["gc"]) == 0
    assert not entry.exists()
    assert "removed trash/old-session (100 B)" in capsys.readouterr().out

    second = isolated_home / "trash" / "stuck-session"
    second.mkdir()
    (second / "data.bin").write_bytes(b"y" * 40)
    os.utime(second, (old, old))
    monkeypatch.setattr(cli.shutil, "rmtree", lambda *a, **k: (_ for _ in ()).throw(PermissionError("busy")))
    assert cli.main(["gc"]) == 0
    out = capsys.readouterr().out
    assert second.exists() and "could not remove trash/stuck-session" in out and "Freed 0 B." in out
