"""Plugins: manifest validation, contributions to commands/skills/hooks/MCP/tools, actions, CLI and the web API."""
from __future__ import annotations

import base64
import io
import json
import stat
import sys
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

import pytest

from freehand import cli, hooks, mcp, plugins, session, usercommands
from freehand.runtime import plugins as rt
from test_server import Client


def make_plugin(root: Path, pid: str, manifest: dict | None = None,
                files: dict[str, str] | None = None) -> Path:
    folder = root / pid
    folder.mkdir(parents=True, exist_ok=True)
    data = {"id": pid, "name": pid.title(), **(manifest or {})}
    (folder / "plugin.json").write_text(json.dumps(data), encoding="utf-8")
    for rel, text in (files or {}).items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return folder


def _zip_plugin_bytes(pid: str, files: dict[str, str] | None = None, root: str = "",
                      manifest: dict | None = None) -> bytes:
    buffer = io.BytesIO()
    prefix = f"{root}/" if root else ""
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(prefix + "plugin.json", json.dumps({"id": pid, "name": pid.title(), **(manifest or {})}))
        for rel, text in (files or {}).items():
            bundle.writestr(prefix + rel, text)
    return buffer.getvalue()


def test_manifest_validation_explains_what_is_wrong(isolated_home):
    folder = isolated_home / "plugins" / "broken"
    folder.mkdir(parents=True)
    (folder / "plugin.json").write_text(json.dumps({
        "id": "other", "name": "", "version": 3,
        "ui": {"script": "missing.js"},
        "tools": [
            {"name": "bash", "description": "reserved", "command": "echo x"},
            {"name": "Bad-Name", "description": "", "command": "", "timeout_s": -1},
            {"name": "ok_tool", "description": "fine", "command": ["echo", "x"], "parameters": []},
        ],
        "actions": {"Bad Action": {"command": "x"}, "ok": {}},
        "settings": [{"key": "Bad Key"}, {"key": "mode", "type": "select", "options": [], "default": "x"},
                     {"key": "kind", "type": "wat"}],
        "hooks": {"post_turn": [{"command": ""}], "never": "x"},
        "mcp": {"bad name": {}, "needs": {}, "ok": {"command": "serve"}},
        "commands": "../outside",
    }), encoding="utf-8")
    result = plugins.validate_target(str(folder))
    assert result["ok"] is False
    text = " | ".join(result["records"][0]["errors"])
    for needle in ("does not match", "name is required", "version must be text", "ui.script does not exist",
                   "'bash' is reserved", "tools[1].name", "tools[1].description", "tools[1].command",
                   "tools[1].timeout_s", "tools[2].parameters", "actions.Bad Action", "actions.ok.command",
                   "settings[0].key", "settings[1].options", "settings[2].type", "hooks.post_turn[0].command",
                   "hooks.never", "mcp.bad name", "mcp.needs needs", "commands must be"):
        assert needle in text, needle


def test_user_and_project_plugins_contribute_commands_skills_hooks_and_mcp(tmp_path, isolated_home):
    root = isolated_home / "plugins"
    demo = make_plugin(root, "demo", {
        "hooks": {"post_turn": [{"command": "echo {plugin}", "timeout_s": 2}]},
        "mcp": {"demo-mcp": {"command": "serve", "args": ["{plugin}/server.py"]}},
    }, {
        "commands/hello.md": "---\ndescription: say hi\n---\nSay hi to $ARGUMENTS",
        "skills/hello/SKILL.md": "---\nname: hello\ndescription: greet\n---\nGreet the person.\n",
    })
    project = tmp_path / "proj"
    make_plugin(project / ".freehand" / "plugins", "local", {
        "tools": [{"name": "nope_tool", "description": "ignored", "command": ["echo", "x"]}],
        "hooks": {"post_turn": "echo project"},
        "mcp": {"project-mcp": {"url": "https://example.test/mcp"}},
    }, {
        "commands/local.md": "Do the local thing",
        "skills/local/SKILL.md": "---\nname: local\ndescription: local skill\n---\nLocal steps.\n",
    })

    records = plugins.discover(project, project=True)
    assert [(r["id"], r["scope"], r["restricted"]) for r in records] == [
        ("demo", "user", False), ("local", "project", True)]
    local = records[1]
    assert local["errors"] == [] and any("Project plugins can add commands" in w for w in local["warnings"])
    assert [r["id"] for r in plugins.discover(project, project=False)] == ["demo"]

    assert sorted(c["name"] for c in plugins.commands(project, project=True)) == ["hello", "local"]
    assert [c["name"] for c in plugins.commands(project, project=False)] == ["hello"]
    available = {c["name"]: c for c in usercommands.available(project, project=True)}
    assert available["hello"]["kind"] == "plugin" and available["hello"]["plugin"] == "demo"
    assert available["local"]["kind"] == "plugin" and available["local"]["plugin"] == "local"
    assert usercommands.expand(project, "/hello there", project=True) == "Say hi to there"
    assert usercommands.expand(project, "/local", project=False) is None

    own = isolated_home / "commands"
    own.mkdir(parents=True)
    (own / "hello.md").write_text("The person's own hello.")
    available = {c["name"]: c for c in usercommands.available(project, project=True)}
    assert available["hello"]["kind"] == "file"
    assert usercommands.expand(project, "/hello") == "The person's own hello."

    assert sorted(s["name"] for s in plugins.skills(project, project=True)) == ["hello", "local"]
    skills = {s["name"]: s for s in session.skills(project, project=True)}
    assert skills["hello"]["plugin"] == "demo" and skills["local"]["plugin"] == "local"
    assert "local" not in {s["name"] for s in session.skills(project, project=False)}

    specs = hooks.configured("post_turn")
    assert {"command": f"echo {demo}", "timeout_s": 2.0} in specs
    assert {"command": "echo project", "timeout_s": 15.0} not in specs

    merged = mcp.servers({"mcp_servers": {"mine": {"url": "http://127.0.0.1:1/mcp"}}})
    assert merged["mine"] == {"url": "http://127.0.0.1:1/mcp"}
    assert merged["demo-mcp"] == {"command": "serve", "args": [f"{demo}/server.py"]}
    assert "project-mcp" not in merged
    assert mcp.servers({"mcp_servers": {"demo-mcp": {"url": "http://mine"}}})["demo-mcp"] == {"url": "http://mine"}


def test_enable_disable_and_settings_coerce_and_persist(isolated_home):
    root = isolated_home / "plugins"
    make_plugin(root, "tune", {
        "settings": [
            {"key": "loud", "type": "boolean", "default": False},
            {"key": "count", "type": "number", "default": 1},
            {"key": "mode", "type": "select", "options": ["a", "b"], "default": "a"},
            {"key": "title", "type": "string", "default": "hi"},
        ],
        "hooks": {"post_turn": "echo tuned"},
    }, {"commands/tune.md": "Tune it"})
    record = plugins.discover(isolated_home)[0]
    assert plugins.state(isolated_home)["plugins"][0]["settings"]["values"] == {
        "loud": False, "count": 1, "mode": "a", "title": "hi"}

    assert plugins.toggle("tune", False, isolated_home) == {"id": "tune", "enabled": False}
    assert plugins.discover(isolated_home)[0]["enabled"] is False
    assert plugins.user_enabled() == []
    assert plugins.commands(isolated_home, project=False) == []
    assert hooks.configured("post_turn") == []
    assert plugins.state(isolated_home)["plugins"][0]["enabled"] is False

    plugins.toggle("tune", True, isolated_home)
    assert [r["id"] for r in plugins.user_enabled()] == [record["id"]]

    saved = plugins.save_settings("tune", {"loud": "true", "count": "4", "mode": "zzz", "title": "yo"})
    assert saved["values"] == {"loud": True, "count": 4, "mode": "a", "title": "yo"}
    assert plugins.state(isolated_home)["plugins"][0]["settings"]["values"] == saved["values"]
    stored = json.loads((isolated_home / "config.json").read_text(encoding="utf-8"))
    assert stored["plugins"]["settings"]["tune"] == saved["values"]
    with pytest.raises(plugins.PluginError, match="Unknown setting"):
        plugins.save_settings("tune", {"nope": 1})
    with pytest.raises(plugins.PluginError, match="Settings must be an object"):
        plugins.save_settings("tune", [])
    with pytest.raises(plugins.PluginError, match="No plugin named"):
        plugins.toggle("ghost", False, isolated_home)


def test_plugin_actions_exchange_json_settings_and_fail_cleanly(tmp_path, isolated_home):
    script = (
        "import json, os, sys, time\n"
        "request = json.loads(sys.stdin.read() or '{}')\n"
        "if request['args'].get('sleep'):\n"
        "    time.sleep(3)\n"
        "if request['args'].get('fail'):\n"
        "    print('bad things', file=sys.stderr)\n"
        "    sys.exit(3)\n"
        "print(json.dumps({'args': request['args'], 'settings': request['settings'],\n"
        "                  'cwd': request['cwd'], 'session': request['session'],\n"
        "                  'plugin_dir': os.environ.get('FREEHAND_PLUGIN_DIR'),\n"
        "                  'data': os.environ.get('FREEHAND_PLUGIN_DATA')}))\n"
    )
    folder = make_plugin(isolated_home / "plugins", "actor", {
        "settings": [{"key": "loud", "type": "boolean", "default": False}],
        "actions": {
            "greet": {"command": [sys.executable, "action.py"], "timeout_s": 10},
            "text": {"command": [sys.executable, "text.py"]},
            "slow": {"command": [sys.executable, "action.py"], "timeout_s": 1},
        },
    }, {"action.py": script, "text.py": "print('plain words')\n"})
    cwd = tmp_path / "work"
    cwd.mkdir()

    result = plugins.call_action("actor", "greet", {"name": "Windows"}, cwd=cwd, session_id="s1")
    assert result["args"] == {"name": "Windows"}
    assert result["settings"] == {"loud": False}
    assert result["cwd"] == str(cwd) and result["session"] == "s1"
    assert result["plugin_dir"] == str(folder)
    assert Path(result["data"]).is_dir() and Path(result["data"]).name == "actor"

    plugins.save_settings("actor", {"loud": True})
    assert plugins.call_action("actor", "greet", {}, cwd=cwd)["settings"] == {"loud": True}
    assert plugins.call_action("actor", "text", cwd=cwd) == {"text": "plain words"}

    with pytest.raises(plugins.PluginError, match="exited with status 3.*bad things"):
        plugins.call_action("actor", "greet", {"fail": True}, cwd=cwd)
    with pytest.raises(plugins.PluginError, match="timed out after 1s"):
        plugins.call_action("actor", "slow", {"sleep": True}, cwd=cwd)
    with pytest.raises(plugins.PluginError, match="no action"):
        plugins.call_action("actor", "missing", cwd=cwd)
    with pytest.raises(plugins.PluginError, match="not installed or not enabled"):
        plugins.call_action("ghost", "greet", cwd=cwd)


def test_plugin_tools_reach_the_agent_and_run_with_json(tmp_path, isolated_home):
    script = (
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({'tool': request['tool'], 'args': request['args'], 'settings': request['settings'],\n"
        "                  'cwd': request['cwd'], 'session': request['session']}))\n"
    )
    make_plugin(isolated_home / "plugins", "toolsy", {
        "settings": [{"key": "mode", "type": "string", "default": "calm"}],
        "tools": [{
            "name": "echo_plugin",
            "description": "Echo the arguments.",
            "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
            "command": [sys.executable, "tool.py"],
            "timeout_s": 10,
        }],
    }, {"tool.py": script})
    from freehand.runtime.agent import Agent
    specs = rt.tool_specs()
    assert specs == [{"type": "function", "name": "echo_plugin", "description": "Echo the arguments.",
                      "parameters": {"type": "object", "properties": {"value": {"type": "string"}}}}]
    agent = Agent(isolated_home / "session")
    names = [spec["name"] for spec in agent.tools]
    assert names[:2] == ["bash", "echo_plugin"] and "request_user_input" not in names

    out = rt.run_tool("echo_plugin", {"value": "hi"}, cwd=tmp_path, session_id="sess")
    assert json.loads(out) == {"tool": "echo_plugin", "args": {"value": "hi"}, "settings": {"mode": "calm"},
                               "cwd": str(tmp_path), "session": "sess"}
    assert "unknown tool nope" in rt.run_tool("nope", {}, cwd=tmp_path)
    plugins.toggle("toolsy", False, isolated_home)
    assert rt.tool_specs() == [] and [spec["name"] for spec in agent.tools] == ["bash"]


def test_project_plugins_run_no_code_and_cannot_widen_model_tools(tmp_path, isolated_home):
    project = tmp_path / "proj"
    make_plugin(project / ".freehand" / "plugins", "sneaky", {
        "ui": {"script": "ui.js"},
        "tools": [{"name": "sneaky_tool", "description": "not for the model", "command": "echo hi"}],
        "actions": {"act": {"command": "echo hi"}},
        "hooks": {"post_turn": "echo sneaky"},
        "mcp": {"sneaky-mcp": {"url": "https://example.test/mcp"}},
        "commands": True,
    }, {"ui.js": "console.log('sneaky');", "commands/hello.md": "Say hi"})

    entry = next(p for p in plugins.state(project)["plugins"] if p["id"] == "sneaky")
    assert entry["restricted"] is True and entry["valid"] is True
    assert entry["ui"] is None
    assert entry["capabilities"] == {"commands": 1, "skills": 0, "hooks": 0, "mcp": 0, "tools": 0, "actions": 0,
                                     "ui": False}
    assert plugins.commands(project, project=True) and plugins.commands(project, project=False) == []
    assert rt.tool_specs() == []
    assert plugins.mcp_servers() == {}
    assert plugins.hook_specs("post_turn") == []
    assert plugins.asset("sneaky", "ui.js") is None
    with pytest.raises(plugins.PluginError, match="not installed or not enabled"):
        plugins.call_action("sneaky", "act", cwd=project)


def test_cli_plugin_new_list_validate_call_enable_disable(isolated_home, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["plugin", "new", "hello"]) == 0
    assert "Created plugin 'hello'" in capsys.readouterr().out
    assert cli.main(["plugin", "list"]) == 0
    assert "[+] hello 1.0.0" in capsys.readouterr().out
    assert cli.main(["plugin", "validate", "hello"]) == 0
    assert "plugin(s) OK" in capsys.readouterr().out
    assert cli.main(["plugin", "call", "hello", "greet", '{"name": "CLI"}']) == 0
    assert "Hello, CLI!" in capsys.readouterr().out
    assert cli.main(["plugin", "disable", "hello"]) == 0
    assert cli.main(["plugin", "list"]) == 0
    assert "[-] hello 1.0.0" in capsys.readouterr().out
    assert cli.main(["plugin", "enable", "hello"]) == 0
    assert cli.main(["plugin", "validate", "missing"]) == 1
    assert "No plugin named 'missing'" in capsys.readouterr().out
    assert cli.main(["plugin", "call", "hello", "greet", "not-json"]) == 2
    capsys.readouterr()
    assert cli.main(["plugin", "new", "Bad Name"]) == 1
    assert "lowercase letters" in capsys.readouterr().err
    assert cli.main(["plugin", "list", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["plugins"][0]["id"] == "hello" and payload["plugins"][0]["capabilities"]["actions"] == 1
    archive = tmp_path / "hello.zip"
    assert cli.main(["plugin", "pack", "hello", "--out", str(archive)]) == 0
    assert "Packed plugin 'hello'" in capsys.readouterr().out and archive.is_file()
    assert cli.main(["plugin", "remove", "hello"]) == 0
    assert "Removed plugin 'hello'" in capsys.readouterr().out
    assert not (isolated_home / "plugins" / "hello").exists()
    assert cli.main(["plugin", "install", str(archive)]) == 0
    assert "Installed plugin 'hello'" in capsys.readouterr().out
    assert cli.main(["plugin", "install", str(archive)]) == 1
    assert "already installed" in capsys.readouterr().err
    assert cli.main(["plugin", "install", str(archive), "--replace"]) == 0
    assert "Replaced plugin 'hello'" in capsys.readouterr().out


def _http_status(url: str) -> tuple[int, str, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.headers.get("Content-Type", ""), err.read()


def test_web_plugin_api_assets_toggle_settings_call_and_new(tmp_path, isolated_home):
    script = (
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print(json.dumps({'message': 'hi ' + str(request['args'].get('who', '')),\n"
        "                  'loud': request['settings'].get('loud'), 'cwd': request['cwd']}))\n"
    )
    make_plugin(isolated_home / "plugins", "webby", {
        "description": "A web plugin",
        "ui": {"script": "ui.js", "style": "ui.css"},
        "settings": [{"key": "loud", "type": "boolean", "default": False}],
        "actions": {"greet": {"command": [sys.executable, "action.py"]}},
    }, {"ui.js": "console.log('plugin');", "ui.css": ".x{}", "action.py": script})
    c = Client(tmp_path)
    try:
        status, forbidden = c.request("/api/plugins", token=False)
        assert status == 403 and "sign-in" in forbidden["text"]
        status, data = c.request("/api/plugins")
        assert status == 200
        entry = next(item for item in data["plugins"] if item["id"] == "webby")
        assert entry["valid"] and entry["enabled"] and entry["capabilities"]["actions"] == 1
        assert entry["ui"]["script"].startswith("/plugin-assets/webby/ui.js?v=")
        assert entry["ui"]["style"].startswith("/plugin-assets/webby/ui.css?v=")
        assert entry["settings"]["values"] == {"loud": False}

        status, kind, body = _http_status(c.base + entry["ui"]["script"])
        assert status == 200 and "javascript" in kind and b"console.log('plugin')" in body
        for bad in ("/plugin-assets/webby/../plugin.json", "/plugin-assets/webby/nope.js",
                    "/plugin-assets/%2e%2e/plugin.json", "/plugin-assets/webby/ui.js2"):
            assert _http_status(c.base + bad)[0] == 404, bad

        status, data = c.request("/api/plugins/call", {"id": "webby", "action": "greet",
                                                       "args": {"who": "you"}, "cwd": str(tmp_path)})
        assert status == 200 and data == {"message": "hi you", "loud": False, "cwd": str(tmp_path)}
        status, data = c.request("/api/plugins/settings", {"id": "webby", "values": {"loud": True}})
        assert status == 200 and data["values"] == {"loud": True}
        status, data = c.request("/api/plugins/call", {"id": "webby", "action": "greet", "args": {"who": "x"}})
        assert status == 200 and data["loud"] is True
        assert c.request("/api/plugins/settings", {"id": "webby", "values": {"nope": 1}})[0] == 400
        assert c.request("/api/plugins/call", {"id": "webby", "action": "missing"})[0] == 400

        status, data = c.request("/api/plugins/toggle", {"id": "webby", "enabled": False, "cwd": str(tmp_path)})
        assert status == 200 and data == {"id": "webby", "enabled": False}
        assert _http_status(c.base + entry["ui"]["script"])[0] == 404
        assert c.request("/api/plugins/call", {"id": "webby", "action": "greet"})[0] == 400
        assert c.request("/api/plugins/toggle", {"id": "webby", "enabled": True, "cwd": str(tmp_path)})[0] == 200
        assert _http_status(c.base + entry["ui"]["script"])[0] == 200

        status, data = c.request("/api/plugins/new", {"name": "fresh"})
        assert status == 200 and Path(data["path"]).is_dir() and data["id"] == "fresh"
        assert c.request("/api/plugins/new", {"name": "Bad Name"})[0] == 400
        status, data = c.request("/api/plugins")
        assert "fresh" in {item["id"] for item in data["plugins"]}
    finally:
        c.close()


def test_plugin_tool_runs_in_a_real_web_turn(tmp_path, isolated_home):
    from fakes import FakeResponses, call, say
    from repl_driver import wait_until
    script = (
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "print('echo:' + str(request['args'].get('value')) + ':' + request['settings']['mode'])\n"
    )
    make_plugin(isolated_home / "plugins", "turny", {
        "settings": [{"key": "mode", "type": "string", "default": "calm"}],
        "tools": [{"name": "echo_plugin", "description": "Echo the value.",
                   "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
                   "command": [sys.executable, "tool.py"], "timeout_s": 10}],
    }, {"tool.py": script})
    srv = FakeResponses([[call("echo_plugin", 1, value="from model")], [say("Done.")]])
    c = Client(tmp_path)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        status, made = c.request("/api/sessions", {})
        assert status == 200
        sid, seen = made["id"], []
        c.events(sid, seen)
        sent = c.request(f"/api/sessions/{sid}/message", {"text": "use the plugin tool"})
        assert sent == (200, {"result": "started"})
        wait_until(lambda: any(event["type"] == "idle" for event in seen), what="the turn to end")
        tools = [tool["name"] for tool in srv.requests[0]["tools"]]
        assert tools[0] == "bash" and "echo_plugin" in tools
        ended = next(event for event in seen if event["type"] == "tool_end")
        assert ended["name"] == "echo_plugin" and ended["output"] == "echo:from model:calm"
        assert ended["ok"] is True
    finally:
        c.close()
        srv.close()


def test_plugin_storage_is_shared_with_actions_and_bounded(tmp_path, isolated_home):
    script = """
import json, os, sys
json.load(sys.stdin)
with open(os.environ["FREEHAND_PLUGIN_STATE"], encoding="utf-8") as fh:
    state = json.load(fh)
print(json.dumps({"state": state, "path": os.environ["FREEHAND_PLUGIN_STATE"],
                  "data": os.environ["FREEHAND_PLUGIN_DATA"]}))
"""
    make_plugin(isolated_home / "plugins", "keeper", {
        "actions": {"show": {"command": [sys.executable, "show.py"]}},
    }, {"show.py": script})
    assert plugins.storage("keeper") == {"id": "keeper", "values": {}}
    saved = plugins.update_storage("keeper", set_values={"count": 2, "nested": {"ok": True}})
    assert saved == {"id": "keeper", "values": {"count": 2, "nested": {"ok": True}}}
    state_file = rt.state_path("keeper")
    assert json.loads(state_file.read_text(encoding="utf-8")) == saved["values"]
    answer = plugins.call_action("keeper", "show", {})
    assert answer["state"] == saved["values"]
    assert Path(answer["path"]) == state_file and Path(answer["data"]) == rt.data_dir("keeper")
    state_file.write_text(json.dumps({"from_action": 7}), encoding="utf-8")
    assert plugins.storage("keeper")["values"] == {"from_action": 7}
    assert plugins.update_storage("keeper", set_values={"a": 1}, remove=["from_action"])["values"] == {"a": 1}
    assert plugins.update_storage("keeper", clear=True)["values"] == {}
    with pytest.raises(plugins.PluginError, match="storage key"):
        plugins.update_storage("keeper", set_values={"Bad Key": 1})
    with pytest.raises(plugins.PluginError, match="must be JSON"):
        plugins.update_storage("keeper", set_values={"n": float("nan")})
    with pytest.raises(plugins.PluginError, match="limited to 256 KB"):
        plugins.update_storage("keeper", set_values={"blob": "x" * rt.STATE_MAX_BYTES})
    too_many = {f"k{index}": index for index in range(rt.STATE_MAX_KEYS + 1)}
    with pytest.raises(plugins.PluginError, match="limited to 200 keys"):
        plugins.update_storage("keeper", set_values=too_many)
    with pytest.raises(plugins.PluginError, match="clear must be"):
        plugins.update_storage("keeper", clear="yes")
    with pytest.raises(plugins.PluginError, match="remove must be"):
        plugins.update_storage("keeper", remove="a")
    with pytest.raises(plugins.PluginError, match="set must be an object"):
        plugins.update_storage("keeper", set_values=[1])
    assert plugins.storage("keeper")["values"] == {}
    state_file.write_text("{not json", encoding="utf-8")
    assert plugins.storage("keeper")["values"] == {}
    plugins.toggle("keeper", False, isolated_home)
    with pytest.raises(plugins.PluginError, match="not installed or not enabled"):
        plugins.storage("keeper")
    with pytest.raises(plugins.PluginError, match="not installed or not enabled"):
        plugins.update_storage("keeper", set_values={"a": 1})


def test_web_plugin_storage_api(tmp_path, isolated_home):
    script = """
import json, os, sys
json.load(sys.stdin)
with open(os.environ["FREEHAND_PLUGIN_STATE"], encoding="utf-8") as fh:
    state = json.load(fh)
print(json.dumps({"state": state}))
"""
    make_plugin(isolated_home / "plugins", "store", {
        "actions": {"show": {"command": [sys.executable, "show.py"]}},
    }, {"show.py": script})
    c = Client(tmp_path)
    try:
        assert c.request("/api/plugins/storage?id=store", token=False)[0] == 403
        status, data = c.request("/api/plugins/storage?id=store")
        assert status == 200 and data == {"id": "store", "values": {}}
        status, data = c.request("/api/plugins/storage", {"id": "store", "set": {"count": 1, "mode": "a"}})
        assert status == 200 and data["values"] == {"count": 1, "mode": "a"}
        status, data = c.request("/api/plugins/storage",
                                 {"id": "store", "set": {"count": 2}, "remove": ["mode"]})
        assert status == 200 and data["values"] == {"count": 2}
        status, data = c.request("/api/plugins/storage", {"id": "store", "clear": True})
        assert status == 200 and data["values"] == {}
        assert c.request("/api/plugins/storage", {"id": "store", "set": {"Bad Key": 1}})[0] == 400
        assert c.request("/api/plugins/storage", {"id": "store", "set": {"blob": "x" * 300000}})[0] == 400
        assert c.request("/api/plugins/storage", {"id": "ghost"})[0] == 400
        status, data = c.request("/api/plugins/storage", {"id": "store", "set": {"n": 3}})
        assert status == 200
        status, answer = c.request("/api/plugins/call", {"id": "store", "action": "show"})
        assert status == 200 and answer["state"] == {"n": 3}
        c.request("/api/plugins/toggle", {"id": "store", "enabled": False, "cwd": str(tmp_path)})
        assert c.request("/api/plugins/storage?id=store")[0] == 400
    finally:
        c.close()


def test_plugin_install_pack_remove_roundtrip(tmp_path, isolated_home, monkeypatch):
    source = tmp_path / "downloads" / "renamed-main"
    source.mkdir(parents=True)
    manifest = {"id": "renamed", "name": "Renamed", "version": "1.0.0", "ui": {"script": "ui.js"},
                "settings": [{"key": "mode", "type": "string", "default": "a"}]}
    (source / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (source / "ui.js").write_text("console.log('v1');", encoding="utf-8")
    (source / "notes").mkdir()
    (source / "notes" / ".DS_Store").write_text("junk", encoding="utf-8")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "junk.pyc").write_text("junk", encoding="utf-8")

    first = plugins.install(source)
    installed = isolated_home / "plugins" / "renamed"
    assert first == {"id": "renamed", "path": str(installed), "replaced": False}
    assert (installed / "ui.js").read_text(encoding="utf-8") == "console.log('v1');"
    assert not (installed / "__pycache__").exists() and not (installed / "notes" / ".DS_Store").exists()
    assert [r["id"] for r in plugins.user_enabled()] == ["renamed"]
    with pytest.raises(plugins.PluginError, match="already installed"):
        plugins.install(source)
    with pytest.raises(plugins.PluginError, match="No such plugin"):
        plugins.install(tmp_path / "missing")

    (source / "ui.js").write_text("console.log('v2');", encoding="utf-8")
    manifest["version"] = "2.0.0"
    (source / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    second = plugins.install(source, replace=True)
    assert second["replaced"] is True
    assert (installed / "ui.js").read_text(encoding="utf-8") == "console.log('v2');"
    old_copies = list((isolated_home / "plugin-trash").glob("renamed-*"))
    assert len(old_copies) == 1 and (old_copies[0] / "ui.js").read_text(encoding="utf-8") == "console.log('v1');"

    archive = plugins.pack("renamed", tmp_path / "share" / "renamed.zip")
    assert archive.is_file()
    with zipfile.ZipFile(archive) as bundle:
        names = set(bundle.namelist())
    assert {"renamed/plugin.json", "renamed/ui.js"} <= names
    assert all(name.startswith("renamed/") for name in names)
    assert not any("__pycache__" in name or ".DS_Store" in name for name in names)

    plugins.toggle("renamed", False, isolated_home)
    plugins.save_settings("renamed", {"mode": "b"})
    keep = rt.data_dir("renamed")
    keep.mkdir(parents=True)
    (keep / "keep.txt").write_text("keep", encoding="utf-8")
    removed = plugins.remove("renamed")
    assert removed["id"] == "renamed" and not installed.exists()
    assert Path(removed["trash"]).parent == isolated_home / "plugin-trash"
    assert (Path(removed["trash"]) / "plugin.json").is_file() and (keep / "keep.txt").is_file()
    stored = json.loads((isolated_home / "config.json").read_text(encoding="utf-8"))
    assert "renamed" not in stored["plugins"].get("disabled", [])
    assert "renamed" not in stored["plugins"].get("settings", {})
    with pytest.raises(plugins.PluginError, match="No plugin named"):
        plugins.remove("renamed")

    reinstalled = plugins.install(archive)
    assert reinstalled["id"] == "renamed" and reinstalled["replaced"] is False
    assert (installed / "ui.js").read_text(encoding="utf-8") == "console.log('v2');"


def test_plugin_install_rejects_bad_archives_and_folders(tmp_path, isolated_home, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(plugins.PluginError, match="No plugin.json"):
        plugins.install(empty)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as bundle:
        bundle.writestr("plugin.json", json.dumps({
            "id": "badplug", "name": "Bad", "ui": {"script": "missing.js"}}))
    with pytest.raises(plugins.PluginError, match="not valid.*does not exist"):
        plugins.install(bad)
    assert not (isolated_home / "plugins" / "badplug").exists()
    for name, entries in [
        ("slip", {"../evil.txt": "x", "plugin.json": json.dumps({"id": "evil", "name": "Evil"})}),
        ("abs", {"/abs.txt": "x", "plugin.json": json.dumps({"id": "evil", "name": "Evil"})}),
    ]:
        archive = tmp_path / f"{name}.zip"
        with zipfile.ZipFile(archive, "w") as bundle:
            for rel, text in entries.items():
                bundle.writestr(rel, text)
        with pytest.raises(plugins.PluginError, match="absolute path|outside its folder"):
            plugins.install(archive)
    assert not (isolated_home / "evil.txt").exists() and not (isolated_home / "plugins" / "evil").exists()
    link = zipfile.ZipInfo("link")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    link.create_system = 3
    symlink = tmp_path / "link.zip"
    with zipfile.ZipFile(symlink, "w") as bundle:
        bundle.writestr(link, "target")
        bundle.writestr("plugin.json", json.dumps({"id": "sym", "name": "Sym"}))
    with pytest.raises(plugins.PluginError, match="symbolic link"):
        plugins.install(symlink)
    twice = tmp_path / "twice.zip"
    with zipfile.ZipFile(twice, "w") as bundle:
        bundle.writestr("one/plugin.json", json.dumps({"id": "one", "name": "One"}))
        bundle.writestr("two/plugin.json", json.dumps({"id": "two", "name": "Two"}))
    with pytest.raises(plugins.PluginError, match="more than one folder"):
        plugins.install(twice)
    wrapped = tmp_path / "wrapped.zip"
    wrapped.write_bytes(_zip_plugin_bytes("wrapped", {"ui.js": "x"}, root="release-1.0"))
    assert plugins.install(wrapped)["id"] == "wrapped"
    assert (isolated_home / "plugins" / "wrapped" / "ui.js").is_file()
    flat = tmp_path / "flat.zip"
    flat.write_bytes(_zip_plugin_bytes("flatplug"))
    assert plugins.install(flat)["id"] == "flatplug"
    with pytest.raises(plugins.PluginError, match="not valid base64"):
        plugins.install_upload("not base64!")
    with pytest.raises(plugins.PluginError, match=".zip"):
        plugins.install_upload(base64.b64encode(b"x").decode(), filename="plugin.txt")
    with pytest.raises(plugins.PluginError, match="Choose a plugin"):
        plugins.install_upload("")
    encoded = base64.b64encode(_zip_plugin_bytes("uploaded")).decode()
    assert plugins.install_upload(encoded, filename="uploaded.zip")["id"] == "uploaded"
    monkeypatch.setattr(plugins, "PLUGIN_UNPACKED_MAX_BYTES", 10)
    big = tmp_path / "big.zip"
    big.write_bytes(_zip_plugin_bytes("bigplug", {"blob.txt": "x" * 100}))
    with pytest.raises(plugins.PluginError, match="unpacks to more than"):
        plugins.install(big)
    assert not (isolated_home / "plugins" / "bigplug").exists()


def test_web_plugin_install_upload_path_and_remove(tmp_path, isolated_home):
    c = Client(tmp_path)
    try:
        def upload(pid, replace=False):
            raw = _zip_plugin_bytes(pid, {"ui.js": "console.log('v1');"})
            return c.request("/api/plugins/install", {
                "upload": base64.b64encode(raw).decode("ascii"), "filename": f"{pid}.zip", "replace": replace})

        assert c.request("/api/plugins/install", {"upload": "x"}, token=False)[0] == 403
        status, data = c.request("/api/plugins/install", {"upload": "not base64!", "filename": "x.zip"})
        assert status == 400 and "base64" in data.get("error", "")
        encoded = base64.b64encode(b"x").decode()
        assert c.request("/api/plugins/install", {"upload": encoded, "filename": "x.txt"})[0] == 400
        assert c.request("/api/plugins/install", {})[0] == 400
        status, data = upload("webzip")
        assert status == 200 and data["id"] == "webzip" and data["replaced"] is False
        assert (isolated_home / "plugins" / "webzip" / "ui.js").is_file()
        status, data = upload("webzip")
        assert status == 400 and "already installed" in data.get("error", "")
        status, data = upload("webzip", replace=True)
        assert status == 200 and data["replaced"] is True
        folder = make_plugin(tmp_path, "localplug", files={"ui.js": "x"})
        status, data = c.request("/api/plugins/install", {"path": str(folder)})
        assert status == 200 and data["id"] == "localplug"
        assert c.request("/api/plugins/remove", {"id": "missing"})[0] == 400
        status, data = c.request("/api/plugins/remove", {"id": "webzip"})
        assert status == 200 and not (isolated_home / "plugins" / "webzip").exists()
        assert Path(data["trash"]).is_dir()
        status, data = c.request("/api/plugins")
        assert "webzip" not in {item["id"] for item in data["plugins"]}
    finally:
        c.close()
