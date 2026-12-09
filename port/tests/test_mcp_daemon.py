"""A persistent MCP daemon publishes where it listens, answers there, and ends when it is idle or told to stop."""
from __future__ import annotations

import socket
import sys
import threading
import time

from freehand import cli, mcp, session
from test_mcp import STDIO_SERVER


def ping(name, spec):
    try:
        if hasattr(socket, "AF_UNIX"):
            mcp._sock_call(mcp._socket_path(name, spec), {"op": "ping"}, 1.0)
        else:
            state = mcp._read_daemon_state(name, spec)
            if not state:
                return False
            mcp._sock_call(state["url"], {"op": "ping"}, 1.0, token=state["token"])
        return True
    except (OSError, ValueError, mcp.McpError):
        return False


def wait_for(condition, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if condition():
            return True
        time.sleep(0.05)
    return False


def marker(name, spec):
    """The socket or state file whose removal proves the daemon has gone."""
    if hasattr(socket, "AF_UNIX"):
        return mcp._socket_path(name, spec)
    return mcp._daemon_state_path(name, spec)


def start_daemon(tmp_path, name, idle_s):
    script = tmp_path / "server.py"
    script.write_text(STDIO_SERVER)
    spec = {"command": sys.executable, "args": [str(script)]}
    outcome = {}
    thread = threading.Thread(target=lambda: outcome.setdefault("code", mcp.serve_daemon(name, spec, idle_s=idle_s)),
                              daemon=True)
    thread.start()
    return spec, outcome, thread


def test_the_daemon_answers_and_ends_after_its_idle_timeout(tmp_path):
    spec, outcome, thread = start_daemon(tmp_path, "idle", 0.6)
    try:
        assert wait_for(lambda: ping("idle", spec)), "the daemon never answered"
        # Asking it again would count as activity, so watch for the file it removes on the way out.
        assert wait_for(lambda: not marker("idle", spec).exists()), "the idle daemon never ended"
        thread.join(10)
        assert not thread.is_alive() and outcome.get("code") == 0
    finally:
        if thread.is_alive():
            mcp.stop_daemon("idle", spec)
            thread.join(10)
    assert mcp._read_daemon_state("idle", spec) is None
    assert not ping("idle", spec)


def test_stop_asks_a_running_daemon_to_exit(tmp_path):
    spec, outcome, thread = start_daemon(tmp_path, "stopped", 60.0)
    try:
        assert wait_for(lambda: ping("stopped", spec)), "the daemon never answered"
        assert mcp.stop_daemon("stopped", spec) is True
        assert wait_for(lambda: not marker("stopped", spec).exists()), "the daemon ignored stop"
        thread.join(10)
        assert not thread.is_alive() and outcome.get("code") == 0
    finally:
        mcp.stop_daemon("stopped", spec)
        thread.join(10)
    assert mcp._read_daemon_state("stopped", spec) is None


def test_the_mcp_stop_command_stops_a_running_persistent_server(tmp_path, capsys):
    script = tmp_path / "server.py"
    script.write_text(STDIO_SERVER)
    spec = {"command": sys.executable, "args": [str(script)], "persistent": True}
    session.save_setting("mcp_servers", {"counter": spec})
    outcome = {}
    thread = threading.Thread(target=lambda: outcome.setdefault(
        "code", mcp.serve_daemon("counter", spec, idle_s=60.0)), daemon=True)
    thread.start()
    try:
        assert wait_for(lambda: ping("counter", spec)), "the daemon never answered"
        assert cli.main(["mcp", "stop", "counter"]) == 0
        assert capsys.readouterr().out.strip() == "Stopped counter."
        assert wait_for(lambda: not marker("counter", spec).exists()), "stop did not stop it"
        thread.join(10)
        assert not thread.is_alive() and outcome.get("code") == 0
        assert cli.main(["mcp", "stop", "counter"]) == 1
        assert "is not running in the background" in capsys.readouterr().err
    finally:
        mcp.stop_daemon("counter", spec)
        thread.join(10)
