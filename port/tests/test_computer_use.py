"""Computer Use: the native Windows MCP preset, persistent server state and screenshots the model can view."""
from __future__ import annotations

import base64
import json
import re
import sys
from pathlib import Path

import pytest

from freehand import builtins, cli, mcp, session
from fakes import FakeResponses, call, load_runtime, make_session, meta, say, transcript

PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")
PNG = base64.b64decode(PNG_B64)

CUA_SERVER = r'''
import base64, json, sys, time
count = 0
for line in sys.stdin:
    m = json.loads(line)
    method = m.get("method")
    if method == "initialize":
        res = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
               "serverInfo": {"name": "freehand_cua", "version": "fake"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "cua_get_api_reference", "description": "Return the cua API reference"},
                         {"name": "cua_run_code", "description": "Run a TypeScript program with the global cua"}]}
    elif method == "tools/call":
        args = m["params"].get("arguments") or {}
        if m["params"]["name"] == "cua_get_api_reference":
            res = {"content": [{"type": "text", "text": "cua API reference"}]}
        elif args.get("code") == "slow":
            time.sleep(1.5)
            res = {"content": [{"type": "text", "text": "slow done"}]}
        else:
            count += 1
            text = f"run {count}: {args.get('code')}"
            res = {"content": [{"type": "text", "text": text},
                               {"type": "image", "data": "__PNG__", "mimeType": "image/png"}]}
    else:
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": res}) + chr(10))
    sys.stdout.flush()
'''.replace("__PNG__", PNG_B64)


def test_the_builtin_computer_use_preset_uses_native_freehand_cua_persistently():
    spec = builtins.mcp_spec("computer-use")
    assert spec["command"] == sys.executable
    assert spec["args"][-2:] == ["cua", "serve"]
    assert spec["args"][:-2] == ([] if getattr(sys, "frozen", False) else ["-m", "freehand"])
    assert spec["persistent"] is True and spec["timeout"] == 600 and spec["idle_s"] == 1800
    assert "env" not in spec
    entry = builtins.mcp_preset("computer-use")
    assert entry["name"] == "freehand_cua" and entry["category"] == "computer"
    assert any("Windows" in need for need in entry["requires"])
    assert any("DeepSeek-V4.1-Flash-1214" in need for need in entry["requires"])
    row = next(item for item in builtins.mcp_catalog_view({}) if item["id"] == "computer-use")
    assert row["name"] == "freehand_cua" and row["installed"] is False and "spec" not in row
    assert row["target"] == "freehand cua"


def test_computer_use_adds_through_the_catalog_cli_and_joins_new_sessions(tmp_path, capsys):
    assert cli.main(["mcp", "catalog"]) == 0
    out = capsys.readouterr().out
    assert "computer-use  Computer Use:" in out and "PinBoDHua/FreeHandWindows" in out
    assert "Windows 10/11 x64" in out
    assert cli.main(["mcp", "add", "--builtin", "computer-use"]) == 0
    out = capsys.readouterr().out
    assert "Added freehand_cua from built-in preset computer-use:" in out and "cua serve" in out
    assert session.load_settings()["mcp_servers"]["freehand_cua"] == builtins.mcp_spec("computer-use")
    assert cli.main(["mcp", "catalog"]) == 0
    assert "[added as freehand_cua]" in capsys.readouterr().out
    block = session.context_block(tmp_path)
    assert "<mcp_servers>" in block and "- freehand_cua" in block


def test_the_persistent_cua_server_keeps_state_and_uses_its_configured_timeout(tmp_path, capsys):
    script = tmp_path / "cua_server.py"
    script.write_text(CUA_SERVER, encoding="utf-8")
    spec = {**builtins.mcp_spec("computer-use"), "command": sys.executable, "args": [str(script)],
            "timeout": 5, "idle_s": 60}
    session.save_setting("mcp_servers", {"freehand_cua": spec})
    try:
        args = '{"description": "Inspect a counter", "code": "inspect(counter)"}'
        assert cli.main(["mcp", "call", "freehand_cua", "cua_run_code", args]) == 0
        first = capsys.readouterr().out
        assert "run 1: inspect(counter)" in first
        saved = Path(re.search(r"\[image \(image/png\) saved to (.+?)\]", first).group(1))
        assert saved.read_bytes() == PNG
        assert cli.main(["mcp", "call", "freehand_cua", "cua_run_code", args]) == 0
        assert "run 2: inspect(counter)" in capsys.readouterr().out      # same CUA session held open

        session.save_setting_entry("mcp_servers", "freehand_cua", {**spec, "timeout": 0.5})
        capsys.readouterr()
        slow = '{"description": "Wait briefly", "code": "slow"}'
        assert cli.main(["mcp", "call", "freehand_cua", "cua_run_code", slow]) == 1
        assert "no answer from the server in 0.5 seconds" in capsys.readouterr().err
        assert cli.main(["mcp", "call", "freehand_cua", "cua_run_code", slow, "--timeout", "5"]) == 0
        assert capsys.readouterr().out.strip() == "slow done"
        assert cli.main(["mcp", "stop", "freehand_cua"]) == 0
        assert "Stopped freehand_cua." in capsys.readouterr().out
    finally:
        mcp.stop_daemon("freehand_cua", spec)


def test_server_timeout_and_idle_helpers_ignore_invalid_values():
    assert mcp.server_timeout({"timeout": 600}) == 600.0
    assert mcp.server_timeout({}) == mcp.TIMEOUT_S
    assert mcp.server_timeout({"timeout": 0}) == mcp.TIMEOUT_S
    assert mcp.server_timeout({"timeout": True}) == mcp.TIMEOUT_S
    assert mcp.idle_timeout({"idle_s": 1800}) == 1800.0
    assert mcp.idle_timeout({}) == mcp.DAEMON_IDLE_S
    assert mcp.idle_timeout({"idle_s": "soon"}) == mcp.DAEMON_IDLE_S


def _session_with_provider(tmp_path, provider: str) -> Path:
    root = tmp_path / "session"
    root.mkdir()
    (root / "config.json").write_text(json.dumps({"provider": provider}), encoding="utf-8")
    (root / "transcript.json").write_text(json.dumps({"items": [{"role": "user", "content": "hello"}]}),
                                          encoding="utf-8")
    return root


def _expected_user_message(provider: str, images: list[bytes]) -> dict:
    if provider == "openai-chat" or provider == "copilot":
        return {"role": "user", "content": [{"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(raw).decode()}} for raw in images]}
    if provider == "openai-responses":
        return {"type": "message", "role": "user", "content": [{
            "type": "input_image", "image_url": "data:image/png;base64," + base64.b64encode(raw).decode(),
            "detail": "auto"} for raw in images]}
    return {"role": "user", "content": [{"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": base64.b64encode(raw).decode()}} for raw in images]}


@pytest.mark.parametrize("provider", ["openai-chat", "openai-responses", "anthropic", "copilot"])
def test_image_adds_screenshots_in_the_sessions_provider_format(tmp_path, capsys, monkeypatch, provider):
    root = _session_with_provider(tmp_path, provider)
    shot = tmp_path / "shot.png"
    shot.write_bytes(PNG)
    monkeypatch.setenv("FREEHAND_SESSION", str(root))
    assert cli.main(["image", str(shot)]) == 0
    assert "Added 1 image" in capsys.readouterr().out
    data = json.loads((root / "transcript.json").read_text(encoding="utf-8"))
    assert data["items"] == [{"role": "user", "content": "hello"}, _expected_user_message(provider, [PNG])]
    second = tmp_path / "second.png"
    second.write_bytes(PNG + b"\x00")
    assert cli.main(["image", str(shot), str(second)]) == 0
    data = json.loads((root / "transcript.json").read_text(encoding="utf-8"))
    assert data["items"][-1] == _expected_user_message(provider, [PNG, PNG + b"\x00"])


def test_image_accepts_a_session_argument_and_rejects_bad_files(tmp_path, capsys, monkeypatch):
    root = _session_with_provider(tmp_path, "openai-chat")
    monkeypatch.delenv("FREEHAND_SESSION", raising=False)
    shot = tmp_path / "shot.png"
    shot.write_bytes(PNG)
    assert cli.main(["image", str(shot)]) == 2
    assert "No session" in capsys.readouterr().err
    assert cli.main(["image", str(shot), "--session", str(root)]) == 0
    capsys.readouterr()
    note = tmp_path / "note.txt"
    note.write_text("this is not an image", encoding="utf-8")
    before = (root / "transcript.json").read_text(encoding="utf-8")
    assert cli.main(["image", str(note), "--session", str(root)]) == 1
    assert "not a PNG, JPEG, GIF or WebP image" in capsys.readouterr().err
    assert cli.main(["image", str(tmp_path / "missing.png"), "--session", str(root)]) == 1
    assert (root / "transcript.json").read_text(encoding="utf-8") == before
    (root / "config.json").write_text(json.dumps({"provider": "nope"}), encoding="utf-8")
    assert cli.main(["image", str(shot), "--session", str(root)]) == 1
    assert "unknown provider" in capsys.readouterr().err


def test_a_model_views_a_cua_screenshot_with_the_image_command(tmp_path):
    srv = FakeResponses([[call("bash", 1, command="true")], [say("seen")]])
    try:
        h = make_session(tmp_path, srv.url)
        (tmp_path / "work" / "shot.png").write_bytes(PNG)
        command = session.own_command() + " image shot.png"
        srv.script[0] = [call("bash", 1, command=command, description="View the screenshot")]
        assert load_runtime(h).Agent(h).run() == 0
    finally:
        srv.close()
    parts = [c for i in srv.requests[1]["input"] if isinstance(i.get("content"), list) for c in i["content"]]
    assert any(c.get("type") == "input_image" and c["image_url"].startswith("data:image/png;base64,")
               for c in parts)
    assert meta(h)["transcript_edits"] == 1 and meta(h)["status"] == "done"
    assert any(item.get("role") == "user" and isinstance(item.get("content"), list)
               and any(part.get("type") == "input_image" for part in item["content"] if isinstance(part, dict))
               for item in transcript(h))


@pytest.mark.skipif(sys.platform != "win32", reason="native Computer Use backend is Windows only")
def test_doctor_reports_native_computer_use_and_whether_the_preset_is_added(capsys, monkeypatch):
    from freehand.cua import server as cua_server
    monkeypatch.setattr(cua_server, "find_node",
                        lambda: ("C:/Program Files/nodejs/node.exe", {"NODE_NO_WARNINGS": "1"}))
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "computer use" in out and "native Windows backend" in out and "node.exe" in out
    assert "freehand mcp add --builtin computer-use" in out
    session.save_setting("mcp_servers", {"freehand_cua": builtins.mcp_spec("computer-use")})
    cli.main(["doctor"])
    assert "configured as freehand_cua" in capsys.readouterr().out


def test_native_cua_png_encoder_and_geometry_helpers():
    from freehand.cua import winapi
    raw = bytes([10, 20, 30, 255]) * 4
    png = winapi.encode_png_bgra(raw, 2, 2)
    assert png[:8] == bytes([0x89]) + b"PNG" + bytes([13, 10, 26, 10])
    assert int.from_bytes(png[16:20], "big") == 2 and int.from_bytes(png[20:24], "big") == 2
    assert winapi.relative_point(100, 50, 999, 999) == (99, 49)
    with pytest.raises(winapi.InputError):
        winapi.relative_point(100, 50, 1000, 0)
    if sys.platform == "win32":
        assert winapi.parse_key("Enter")[0] == 0x0D
        assert winapi.parse_key("f12")[0] == 0x7B
        assert winapi.parse_key("a")[0] == ord("A")


def test_native_cua_mcp_protocol_and_persistent_runner():
    from freehand.cua import server as cua_server
    from freehand.cua.backend import Backend
    backend = Backend()
    runner = cua_server.ProgramRunner(backend)
    try:
        init = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                  "params": {"protocolVersion": "2025-06-18"}})
        assert init["result"]["serverInfo"]["name"] == "freehand_cua"
        assert "cua_get_api_reference" in init["result"]["instructions"]
        tools = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 2, "method": "tools/list",
                                                   "params": {}})
        assert [t["name"] for t in tools["result"]["tools"]] == [
            "cua_get_api_reference", "cua_run_code", "cua_reset"]
        ref = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "cua_get_api_reference", "arguments": {}}})
        text = ref["result"]["content"][0]["text"]
        assert "cua.getCapabilities" in text and "getAccessibilityTree" in text and "inspect(...values)" in text
        bad = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "cua_run_code", "arguments": {}}})
        assert bad["result"]["isError"] is True
        unknown = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
            "name": "nope", "arguments": {}}})
        assert unknown["result"]["isError"] is True
        if not cua_server.find_node():
            pytest.skip("Node.js is not installed for the cua_run_code runner")
        first = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {
            "name": "cua_run_code", "arguments": {
                "description": "Declare retained state",
                "code": "const answer: number = 40; function twice(n: number) { return n * 2; }"}}})
        assert first["result"]["isError"] is False
        second = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {
            "name": "cua_run_code", "arguments": {"description": "Use retained state",
                                                  "code": "inspect(twice(answer) + 2)"}}})
        assert second["result"]["isError"] is False
        assert second["result"]["content"][0]["text"].strip() == "82"
        reset = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {
            "name": "cua_reset", "arguments": {}}})
        assert reset["result"]["isError"] is False
        third = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {
            "name": "cua_run_code", "arguments": {"description": "Check reset state",
                                                  "code": "inspect(typeof answer)"}}})
        assert third["result"]["content"][0]["text"].strip() == "undefined"
        failed = cua_server.handle_message(runner, {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {
            "name": "cua_run_code", "arguments": {"description": "Throw an error", "code": "throw new Error('boom')"}}})
        assert failed["result"]["isError"] is True and "boom" in failed["result"]["content"][0]["text"]
    finally:
        runner.close()


def test_native_cua_preview_publisher_follows_settings(tmp_path, monkeypatch):
    from freehand.cua import preview, winapi
    session_dir = tmp_path / "sess"
    session_dir.mkdir()
    (session_dir / "transcript.json").write_text('{"items": []}', encoding="utf-8")
    monkeypatch.setenv("FREEHAND_SESSION", str(session_dir))
    session.save_setting("computer_animations", False)
    session.save_setting("computer_allow_system_input", False)
    info = lambda _data: {"rect": (100, 200, 800, 600), "title": "Demo Window", "hwnd": 77}
    publisher = preview.PreviewPublisher(info)
    monkeypatch.setattr(winapi, "capture_window", lambda hwnd: {"png": PNG, "width": 800, "height": 600})
    data = {"hwnd": 77, "exe": "C:/apps/demo.exe"}
    try:
        publisher.update(data, (300, 400), "click", extra={"count": 2}, capture=True)
        meta = json.loads((session_dir / "cua" / "preview.json").read_text(encoding="utf-8"))
        assert meta["active"] is True and meta["title"] == "Demo Window" and meta["app"] == "demo"
        assert meta["width"] == 800 and meta["height"] == 600 and meta["animations"] is False
        assert meta["pointer"]["x"] == 200 and meta["pointer"]["y"] == 200
        assert meta["pointer"]["gesture"] == "click" and meta["pointer"]["count"] == 2 and meta["frame"] == 1
        assert (session_dir / "cua" / "preview.png").read_bytes() == PNG

        session.save_setting("computer_animations", True)
        publisher._settings_at = 0.0
        publisher.update(data, (350, 450), "move", capture=False)
        meta2 = json.loads((session_dir / "cua" / "preview.json").read_text(encoding="utf-8"))
        assert meta2["animations"] is True and meta2["pointer"]["gesture"] == "move"
        assert meta2["pointer"]["x"] == 250 and meta2["pointer"]["y"] == 250

        session.save_setting("computer_preview", False)
        publisher._settings_at = 0.0
        publisher.update(data, (10, 10), "click", capture=True)
        meta3 = json.loads((session_dir / "cua" / "preview.json").read_text(encoding="utf-8"))
        assert meta3["pointer"]["x"] == 250 and meta3["pointer"]["gesture"] == "move"
    finally:
        publisher.close()
    meta4 = json.loads((session_dir / "cua" / "preview.json").read_text(encoding="utf-8"))
    assert meta4["active"] is False


@pytest.mark.skipif(sys.platform != "win32", reason="native Computer Use backend is Windows only")
def test_native_cua_capabilities_reflect_system_input_setting():
    from freehand.cua.backend import Backend
    session.save_setting("computer_allow_system_input", False)
    backend = Backend()
    try:
        assert backend.capabilities()["systemInput"] is False
        session.save_setting("computer_allow_system_input", True)
        backend.preview._settings_at = 0.0
        assert backend.capabilities()["systemInput"] is True
    finally:
        backend.close()


def test_cua_preview_endpoint_and_settings_round_trip(tmp_path):
    import time as _time
    from test_server import Client
    client = Client(tmp_path / "project")
    try:
        status, data = client.request("/api/settings")
        assert status == 200
        assert {"computer_preview", "computer_animations", "computer_allow_system_input"} <= set(data["values"])
        assert client.request("/api/settings", {"key": "computer_preview", "value": False})[0] == 200
        assert session.load_settings()["computer_preview"] is False
        assert client.request("/api/settings", {"key": "computer_preview", "value": "yes"})[0] == 400

        root = session.sessions_dir() / "s1" / "cua"
        root.mkdir(parents=True)
        (root / "preview.png").write_bytes(PNG)
        meta = {"active": True, "updated": _time.time(), "app": "notepad", "title": "Doc", "windowId": "1",
                "width": 100, "height": 50, "frame": 1, "animations": True,
                "pointer": {"x": 10, "y": 20, "gesture": "click", "seq": 1}}
        (root / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
        status, data = client.request("/api/sessions/s1/cua-preview")
        assert status == 200 and data["active"] is False and data["enabled"] is False

        assert client.request("/api/settings", {"key": "computer_preview", "value": True})[0] == 200
        status, data = client.request("/api/sessions/s1/cua-preview")
        assert status == 200 and data["active"] is True and data["enabled"] is True
        assert data["title"] == "Doc" and data["has_frame"] is True and data["pointer"]["x"] == 10
        headers, raw = client.raw("/api/sessions/s1/cua-preview/frame")
        assert raw == PNG and headers.get("Content-Type") == "image/png"

        meta["updated"] = 1.0
        (root / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
        assert client.request("/api/sessions/s1/cua-preview")[1]["active"] is False
        assert client.request("/api/sessions/../escape/cua-preview")[0] in (400, 404)
    finally:
        client.close()
