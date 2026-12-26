"""The desktop app's background server: reused while it runs, replaced when idle and out of date, ended when idle."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from unittest.mock import Mock

import pytest

from freehand import daemon, session
from freehand.runtime import host
from test_server import Client


def test_windows_bundle_stamp_identifies_both_installed_and_portable_copies(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEHAND_WEB_BUILD", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    build = "2efdfcb2-32a9-42e9-83cd-9a19be9e0b8b"
    for folder in ("installed", "staged"):
        runtime = tmp_path / folder
        runtime.mkdir()
        monkeypatch.setattr(sys, "executable", str(runtime / "freehand.exe"))
        (runtime / "build-id").write_text(build, encoding="ascii")
        # There is no executable to hash in the fixture, so this must take the stamp path.
        assert daemon.build_id() == build


def stop(state):
    try:
        os.kill(state["pid"], 15)
    except (ProcessLookupError, TypeError, KeyError):
        pass


@pytest.mark.parametrize("truncated_shutdown", [False, True])
def test_a_background_server_is_started_reused_and_replaced_by_a_newer_build(
    tmp_path, monkeypatch, truncated_shutdown
):
    original_call = daemon._call

    def call(state, path, *args, **kwargs):
        result = original_call(state, path, *args, **kwargs)
        if path == "/api/shutdown" and truncated_shutdown:
            raise http.client.IncompleteRead(b"", 12)
        return result

    monkeypatch.setattr(daemon, "_call", call)
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-a")
    first = daemon.ensure(tmp_path)
    state = daemon.read_state()
    try:
        assert first["reused"] is False and state["build"] == "build-a"
        if os.name != "nt":                    # Windows uses ACLs, not POSIX permission bits
            assert oct(daemon.state_path().stat().st_mode)[-3:] == "600"       # it holds the token
        assert daemon.ensure(tmp_path) == {**first, "reused": True}             # the app opened again: same server
        assert daemon.ping(state)["busy"] is False
        monkeypatch.setenv("FREEHAND_WEB_BUILD", "build-b")                     # an update, while it is idle
        second = daemon.ensure(tmp_path)
        assert second["reused"] is False and second["url"] != first["url"]
        assert daemon.ping(state) is None and daemon.read_state()["build"] == "build-b"
    finally:
        stop(daemon.read_state() or {})


def test_an_out_of_date_server_that_is_working_is_kept(monkeypatch):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": True, "version": "0.1"})
    monkeypatch.setattr(daemon, "_call", lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked to stop")))
    assert daemon.ensure(__import__("pathlib").Path(".")) == {"url": state["url"], "version": "0.1", "reused": True,
                                                              "stale": True}


def test_an_idle_background_server_ends_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_IDLE_S", "1")
    daemon.ensure(tmp_path)
    state = daemon.read_state()
    end = time.time() + 10
    # Opening the file repeatedly while waiting for its removal can itself prevent a Windows rename.
    while time.time() < end and daemon.state_path().exists():
        time.sleep(0.2)
    assert daemon.read_state() is None and daemon.ping(state) is None
    assert json.loads(json.dumps(state))["pid"]


def test_concurrent_cli_launches_share_one_background_process(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "concurrent-test")
    daemon.state_path().write_bytes(b"{")
    command = [sys.executable, "-m", "freehand", "web", "--background"]
    options = {"cwd": tmp_path, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "encoding": "utf-8"}
    with subprocess.Popen(command, **options) as first, subprocess.Popen(command, **options) as second:
        try:
            results = []
            for proc in (first, second):
                out, err = proc.communicate(timeout=daemon.START_TIMEOUT_S + 5)
                assert proc.returncode == 0, err
                results.append(json.loads(out))
            state = daemon.read_state()
            assert results[0]["url"] == results[1]["url"] == state["url"]
            assert sorted(result["reused"] for result in results) == [False, True]
            assert daemon.ping(state)["pid"] == state["pid"]
            direct = subprocess.run([*command[:-1], "--daemon"], cwd=tmp_path, timeout=5, capture_output=True)
            assert direct.returncode == 0 and daemon.read_state() == state
        finally:
            for proc in (first, second):
                if proc.poll() is None:
                    proc.kill()
            stop(daemon.read_state() or {})


def test_failed_child_reports_its_exit_and_its_own_log_promptly(tmp_path, monkeypatch):
    monkeypatch.setenv("FREEHAND_WEB_BUILD", "failed-test")
    log_path = daemon.state_path().with_name("web.log")
    log_path.write_text("Previous startup diagnostic\n", encoding="utf-8")
    popen = subprocess.Popen

    def failed_child(_command, **kwargs):
        script = "import sys; print('This startup failed', file=sys.stderr); sys.exit(17)"
        return popen([sys.executable, "-c", script], **kwargs)

    monkeypatch.setattr(daemon.subprocess, "Popen", failed_child)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="exit status 17.*This startup failed") as exc:
        daemon.ensure(tmp_path)
    assert "Previous startup diagnostic" not in str(exc.value)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("url", ["http://remote.invalid:1234/?token=stub", "http://127.0.0.1:0/?token=stub",
                                 "http://127.0.0.1:1234/?token=different", "http://127.0.0.1:1234/other?token=stub"])
def test_invalid_service_state_is_ignored_without_opening_a_connection(monkeypatch, url):
    state = {"url": url, "token": "stub"}
    daemon.state_path().write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *_a, **_k: pytest.fail("unexpected connection"))
    assert daemon.read_state() is None
    assert daemon.ping(state) is None


def test_state_reader_caps_the_size_of_an_otherwise_valid_file():
    state = {"url": "http://127.0.0.1:1234/?token=stub", "token": "stub"}
    daemon.state_path().write_text(json.dumps(state) + " " * daemon.STATE_MAX, encoding="utf-8")
    assert daemon.read_state() is None


def test_local_http_bypasses_proxies_and_never_follows_redirects(monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            if len(seen) == 1:
                body = b'{"busy":false}'
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(302)
                self.send_header("Location", "/redirected")
                self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("NO_PROXY", "")
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            state = {"url": f"http://127.0.0.1:{httpd.server_port}/?token=stub", "token": "stub"}
            assert daemon.ping(state) == {"busy": False}
            assert daemon.ping(state) is None
            assert seen == ["/api/ping", "/api/ping"]
        finally:
            httpd.shutdown()
            worker.join(5)


def test_shutdown_rechecks_for_open_terminals_before_replacing_service(tmp_path, monkeypatch):
    client = Client(tmp_path)
    shutdown = []
    client.hub.on_shutdown = lambda: shutdown.append(True)
    try:
        monkeypatch.setattr(client.hub.workbench, "terminals_running", lambda: True)
        assert client.request("/api/ping")[1]["busy"]
        assert client.request("/api/shutdown", {})[0] == 409
        assert not shutdown
        monkeypatch.setattr(client.hub.workbench, "terminals_running", lambda: False)
        assert client.request("/api/shutdown", {})[0] == 200 and shutdown == [True]
    finally:
        client.close()


def test_pending_text_checkpoint_counts_as_active_work_and_is_waited_for(tmp_path):
    client = Client(tmp_path)
    shutdown = []
    client.hub.on_shutdown = lambda: shutdown.append(True)
    try:
        sid = session.create(tmp_path, interactive=True, web=True).name
        c = client.hub.controller(sid)
        pending = threading.Event()
        c._last_snap = pending
        assert client.request("/api/ping")[1]["busy"]
        assert client.request("/api/shutdown", {})[0] == 409
        assert not shutdown and client.hub.idle_for() == 0
        waited = threading.Event()
        waiter = threading.Thread(target=lambda: (client.hub.wait_snapshots(5), waited.set()), daemon=True)
        waiter.start()
        assert not waited.wait(0.2)
        pending.set()
        assert waited.wait(5)
        assert not client.request("/api/ping")[1]["busy"]
        assert client.request("/api/shutdown", {})[0] == 200 and shutdown == [True]
    finally:
        client.close()


def test_ping_treats_an_incomplete_response_as_unavailable(monkeypatch):
    def incomplete(*args, **kwargs):
        raise http.client.IncompleteRead(b"", 12)

    monkeypatch.setattr(daemon, "_call", incomplete)
    assert daemon.ping({}) is None


@pytest.mark.parametrize("status", [409, 403, 500])
def test_a_refused_shutdown_never_starts_a_second_server(tmp_path, monkeypatch, status):
    state = {"url": "http://127.0.0.1:1/?token=t", "token": "t"}
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda s: {"build": "old", "busy": False, "version": "0.1"})

    def refuse(state, path, body):
        assert path == "/api/shutdown"
        raise urllib.error.HTTPError(state["url"], status, "Refused", {}, None)

    def no_start(*args, **kwargs):
        pytest.fail("must not start a second server when the old one refused to stop")

    monkeypatch.setattr(daemon, "_call", refuse)
    monkeypatch.setattr(daemon.subprocess, "Popen", no_start)
    if status == 409:
        assert daemon.ensure(tmp_path) == {"url": state["url"], "version": "0.1", "reused": True, "stale": True}
    else:
        with pytest.raises(urllib.error.HTTPError) as error:
            daemon.ensure(tmp_path)
        assert error.value.code == status


def test_an_acknowledged_shutdown_that_never_finishes_keeps_the_existing_service(tmp_path, monkeypatch):
    state = {"url": "http://127.0.0.1:1/?token=stub", "token": "stub"}
    monkeypatch.setattr(daemon, "STOP_TIMEOUT_S", 0)
    monkeypatch.setattr(daemon, "read_state", lambda: state)
    monkeypatch.setattr(daemon, "ping", lambda _: {"build": "old", "busy": False, "version": "0.1"})
    monkeypatch.setattr(daemon, "_call", lambda *_: {"ok": True})
    monkeypatch.setattr(daemon.subprocess, "Popen", lambda *_a, **_k: pytest.fail("duplicate service"))
    assert daemon.ensure(tmp_path) == {"url": state["url"], "version": "0.1", "reused": True, "stale": True}



def test_windows_state_is_unpublished_before_its_delete_pending_window(tmp_path, monkeypatch):
    from pathlib import Path

    path = tmp_path / 'web.json'
    retired = tmp_path / 'retired.json'
    path.write_text('{}')
    monkeypatch.setattr(daemon.host, 'IS_WINDOWS', True)
    monkeypatch.setattr(daemon, 'read_state', lambda: {'pid': os.getpid()})
    unlink = Path.unlink
    observed = []

    def observe(target, **kwargs):
        observed.append(path.exists())
        return unlink(target, **kwargs)

    monkeypatch.setattr(Path, 'unlink', observe)
    daemon._remove_own_state(path, retired)
    assert observed == [False] and not retired.exists()



def test_busy_windows_state_is_rechecked_before_removal(tmp_path, monkeypatch):
    from pathlib import Path

    path = tmp_path / 'web.json'
    retired = tmp_path / 'retired.json'
    path.write_text('{}')
    monkeypatch.setattr(daemon.host, 'IS_WINDOWS', True)
    owner = os.getpid()
    monkeypatch.setattr(daemon, 'read_state', lambda: {'pid': owner})
    replace = Path.replace

    def busy(target, destination):
        nonlocal owner
        if owner == os.getpid():
            owner += 1
            raise PermissionError('file in use')
        return replace(target, destination)

    monkeypatch.setattr(Path, 'replace', busy)
    daemon._remove_own_state(path, retired)
    assert path.exists() and not retired.exists()


@pytest.mark.skipif(not host.IS_WINDOWS, reason="Windows state-file locks")
def test_windows_startup_waits_for_readable_state_without_launching_twice(tmp_path, monkeypatch):
    monkeypatch.setenv('FREEHAND_WEB_BUILD', 'new')
    state = {'url': 'http://127.0.0.1/', 'build': 'new'}
    read = Mock(side_effect=[None, PermissionError(13, 'in use'), state])
    launch = Mock(return_value=Mock(poll=Mock(return_value=None)))
    monkeypatch.setattr(daemon, 'read_state', read)
    monkeypatch.setattr(daemon.subprocess, 'Popen', launch)
    monkeypatch.setattr(daemon, 'ping', lambda state: {'build': 'new'})
    assert daemon.ensure(tmp_path)['url'] == state['url']
    launch.assert_called_once()


@pytest.mark.skipif(not host.IS_WINDOWS, reason="Windows state-file locks")
def test_access_denied_on_initial_state_check_never_launches_a_second_server(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, 'read_state', Mock(side_effect=PermissionError(13, 'in use')))
    launch = Mock()
    monkeypatch.setattr(daemon.subprocess, 'Popen', launch)
    with pytest.raises(PermissionError):
        daemon.ensure(tmp_path)
    launch.assert_not_called()


def test_persistent_startup_denial_is_reported_not_treated_as_missing(tmp_path, monkeypatch):
    monkeypatch.setenv('FREEHAND_WEB_BUILD', 'new')
    monkeypatch.setattr(daemon, 'START_TIMEOUT_S', 0.25)
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0, 0, 0.2, 0.2, 0.2, 0.2]
    monkeypatch.setattr(daemon, 'time', clock)
    read = Mock(side_effect=[None, PermissionError(13, 'in use'), PermissionError(13, 'in use')])
    monkeypatch.setattr(daemon, 'read_state', read)
    launch = Mock(return_value=Mock(poll=Mock(return_value=None)))
    monkeypatch.setattr(daemon.subprocess, 'Popen', launch)
    with pytest.raises(PermissionError):
        daemon.ensure(tmp_path)
    assert read.call_count == (3 if host.IS_WINDOWS else 2)
    launch.assert_called_once()
