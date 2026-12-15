"""Computer Use: the bundled DSH CUA MCP preset, persistent CUA state and screenshots the model can view."""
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
import base64, json, os, sys, time
count = 0
for line in sys.stdin:
    m = json.loads(line)
    method = m.get("method")
    if method == "initialize":
        res = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
               "serverInfo": {"name": "dsh_cua", "version": "fake"}}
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
            text = f"run {count}: {args.get('code')} consent={os.environ.get('DSH_CUA_CONSENT')}"
            res = {"content": [{"type": "text", "text": text},
                               {"type": "image", "data": "__PNG__", "mimeType": "image/png"}]}
    else:
        continue
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": res}) + "\n")
    sys.stdout.flush()
'''.replace("__PNG__", PNG_B64)


def test_the_builtin_computer_use_preset_uses_dsh_cua_persistently():
    spec = builtins.mcp_spec("computer-use")
    assert spec == {"command": "dsh", "args": ["--profile", "cua-mcp"],
                    "env": {"DSH_CUA_CONSENT": "allow"}, "persistent": True, "timeout": 600, "idle_s": 1800}
    entry = builtins.mcp_preset("computer-use")
    assert entry["name"] == "dsh_cua" and entry["category"] == "computer"
    assert any("DeepSeek Harness" in need for need in entry["requires"])
    assert any("DeepSeek-V4.1-Flash-1214" in need for need in entry["requires"])
    row = next(item for item in builtins.mcp_catalog_view({}) if item["id"] == "computer-use")
    assert row["name"] == "dsh_cua" and row["installed"] is False and "spec" not in row
    assert row["target"] == "dsh"


def test_computer_use_adds_through_the_catalog_cli_and_joins_new_sessions(tmp_path, capsys):
    assert cli.main(["mcp", "catalog"]) == 0
    out = capsys.readouterr().out
    assert "computer-use  Computer Use:" in out and "deepseek-harness" in out
    assert "DeepSeek Harness (dsh 0.3.0-rc2+)" in out
    assert cli.main(["mcp", "add", "--builtin", "computer-use"]) == 0
    out = capsys.readouterr().out
    assert "Added dsh_cua from built-in preset computer-use: dsh --profile cua-mcp" in out
    assert session.load_settings()["mcp_servers"]["dsh_cua"] == builtins.mcp_spec("computer-use")
    assert cli.main(["mcp", "catalog"]) == 0
    assert "[added as dsh_cua]" in capsys.readouterr().out
    block = session.context_block(tmp_path)
    assert "<mcp_servers>" in block and "\n- dsh_cua\n" in block


def test_the_persistent_cua_server_keeps_state_and_uses_its_configured_timeout(tmp_path, capsys):
    script = tmp_path / "cua_server.py"
    script.write_text(CUA_SERVER, encoding="utf-8")
    spec = {**builtins.mcp_spec("computer-use"), "command": sys.executable, "args": [str(script)],
            "timeout": 5, "idle_s": 60}
    session.save_setting("mcp_servers", {"dsh_cua": spec})
    try:
        args = '{"description": "Inspect a counter", "code": "inspect(counter)"}'
        assert cli.main(["mcp", "call", "dsh_cua", "cua_run_code", args]) == 0
        first = capsys.readouterr().out
        assert "run 1: inspect(counter) consent=allow" in first
        saved = Path(re.search(r"\[image \(image/png\) saved to (.+?)\]", first).group(1))
        assert saved.read_bytes() == PNG
        assert cli.main(["mcp", "call", "dsh_cua", "cua_run_code", args]) == 0
        assert "run 2: inspect(counter) consent=allow" in capsys.readouterr().out      # same CUA session held open

        session.save_setting_entry("mcp_servers", "dsh_cua", {**spec, "timeout": 0.5})
        capsys.readouterr()
        slow = '{"description": "Wait briefly", "code": "slow"}'
        assert cli.main(["mcp", "call", "dsh_cua", "cua_run_code", slow]) == 1
        assert "no answer from the server in 0.5 seconds" in capsys.readouterr().err
        assert cli.main(["mcp", "call", "dsh_cua", "cua_run_code", slow, "--timeout", "5"]) == 0
        assert capsys.readouterr().out.strip() == "slow done"
        assert cli.main(["mcp", "stop", "dsh_cua"]) == 0
        assert "Stopped dsh_cua." in capsys.readouterr().out
    finally:
        mcp.stop_daemon("dsh_cua", spec)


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


def test_doctor_reports_dsh_and_whether_the_computer_use_preset_is_added(capsys, monkeypatch):
    import types
    real_find, real_run = cli.host.find_program, cli.subprocess.run
    monkeypatch.setattr(cli.host, "find_program",
                        lambda name, *a, **k: "C:/fake/dsh.cmd" if name == "dsh" else real_find(name, *a, **k))
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, *a, **k: (
        types.SimpleNamespace(stdout="0.3.0-rc.2" + chr(10), stderr="", returncode=0)
        if isinstance(argv, list) and argv and str(argv[0]).endswith(("dsh", "dsh.cmd")) else real_run(argv, *a, **k)))
    cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "computer use" in out and "dsh 0.3.0-rc.2" in out
    assert "freehand mcp add --builtin computer-use" in out
    session.save_setting("mcp_servers", {"dsh_cua": builtins.mcp_spec("computer-use")})
    cli.main(["doctor"])
    assert "dsh 0.3.0-rc.2 (configured as dsh_cua)" in capsys.readouterr().out
