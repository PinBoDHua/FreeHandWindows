"""A broken browser should fail before an entire shard, without leaving child processes behind."""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

import test_web_e2e as e2e


@pytest.mark.skipif(sys.platform != "win32", reason="Windows install locations")
def test_find_chrome_checks_the_windows_install_locations(monkeypatch, tmp_path):
    exe = tmp_path / "Google" / "Chrome" / "Application" / "chrome.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    monkeypatch.delenv("FREEHAND_CHROME", raising=False)
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert e2e._find_chrome() == str(exe)


def test_browser_connects(chrome_binary):
    page = e2e.CDPPage(chrome_binary)
    try:
        assert page.eval('1 + 1') == 2
    finally:
        page.close()


def test_devtools_port_reader_retries_until_the_browser_releases_the_file(tmp_path, monkeypatch):
    port_file = tmp_path / 'DevToolsActivePort'
    port_file.write_text('9222\n', encoding='utf-8')
    read_text = Path.read_text
    locked = True

    def read(path, *args, **kwargs):
        nonlocal locked
        if path == port_file and locked:
            locked = False
            raise PermissionError(path)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read)
    target = 'ws://127.0.0.1:9222/devtools/page/test'
    payload = json.dumps([{"type": "page", "webSocketDebuggerUrl": target}]).encode()
    monkeypatch.setattr(e2e.urllib.request, 'urlopen', Mock(return_value=io.BytesIO(payload)))
    page = object.__new__(e2e.CDPPage)
    page.user_dir = str(tmp_path)
    page.proc = SimpleNamespace(poll=lambda: None)
    assert page._wait_ws_url() == target
    assert not locked


def test_navigation_retries_the_target_after_a_failed_load(monkeypatch):
    monkeypatch.setattr(e2e.time, 'sleep', Mock())
    page = object.__new__(e2e.CDPPage)
    page.call = Mock(side_effect=[{'errorText': 'net::ERR_CONNECTION_RESET'}, {}, {}])
    page.wait_for = Mock(side_effect=[AssertionError('the page stayed blank'), None])
    url = 'http://127.0.0.1:8000/'

    page.navigate(url)

    assert page.call.call_args_list == [call('Page.navigate', {'url': url})] * 3
    assert [args.kwargs['timeout'] for args in page.wait_for.call_args_list] == [20, 20]


@pytest.mark.parametrize('failed', ['connect', 'Runtime.enable', 'Page.enable', 'Log.enable', 'Emulation.setEmulatedMedia'])
def test_initialization_failures_close_browser_and_remove_profile(tmp_path, monkeypatch, failed):
    profile = tmp_path / 'profile'
    profile.mkdir()
    proc, ws = Mock(), Mock()
    monkeypatch.setattr(e2e.tempfile, 'mkdtemp', lambda **kwargs: str(profile))
    monkeypatch.setattr(e2e.subprocess, 'Popen', lambda *args, **kwargs: proc)
    monkeypatch.setattr(e2e.CDPPage, '_wait_ws_url', lambda self: 'ws://fake')

    def connect(*args, **kwargs):
        if failed == 'connect':
            raise TimeoutError('connection failed')
        return ws

    def call(self, method, params=None):
        if method == failed:
            raise TimeoutError('initialization failed')

    monkeypatch.setattr(e2e, 'wsclient', SimpleNamespace(WebSocket=connect))
    monkeypatch.setattr(e2e.CDPPage, 'call', call)
    page = object.__new__(e2e.CDPPage)
    with pytest.raises(TimeoutError):
        page.__init__('/fake/chrome')
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=5)
    if failed != 'connect':
        ws.close.assert_called_once()
    assert not profile.exists() and page not in e2e.CDPPage.live
