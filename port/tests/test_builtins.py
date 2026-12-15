"""Built-in MCP presets and Agent Skills: the bundled catalog, one-click installs, and that nothing is enabled
until the person adds it."""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from freehand import builtins, cli, session, usercommands
from freehand.runtime import auth
from test_server import Client


def test_catalog_entries_are_well_formed_and_bundled_skills_are_complete():
    ids = [entry["id"] for entry in builtins.MCP_CATALOG]
    names = [entry["name"] for entry in builtins.MCP_CATALOG]
    assert len(ids) == len(set(ids)) and len(names) == len(set(names))
    assert {"fetch", "time", "memory", "sequential-thinking", "filesystem", "markitdown", "context7",
            "microsoft-learn", "playwright", "chrome-devtools", "computer-use", "github", "exa", "brave-search",
            "tavily", "firecrawl", "supabase", "sentry"} <= set(ids)
    for entry in builtins.MCP_CATALOG:
        assert entry["title"] and entry["description"] and entry["zh"]
        assert entry["category"] in ("core", "docs", "browser", "computer", "search", "platform")
        assert entry["repo"].startswith("https://github.com/")
        spec = builtins.mcp_spec(entry["id"])
        assert ("url" in spec) != ("command" in spec), entry["id"]
        if "command" in spec:
            assert isinstance(spec.get("args"), list)
            if spec["command"] not in ("npx", "uvx"):
                assert spec["command"] == sys.executable and "cua" in spec["args"] and "serve" in spec["args"]
        else:
            assert spec["url"].startswith("https://")
        for var in entry["env"]:
            assert re.fullmatch(r"[A-Z][A-Z0-9_]*", var), var
            assert any(f"${{{var}}}" in json.dumps(value) for value in spec.values()), (entry["id"], var)
        assert "spec" not in builtins.mcp_catalog_view({})[ids.index(entry["id"])]

    catalog = builtins.skill_catalog()
    assert [s["name"] for s in catalog] == sorted(builtins.SKILL_INFO)
    bundled = sorted(p.name for p in builtins.SKILLS_DIR.iterdir() if p.is_dir())
    assert bundled == sorted(builtins.SKILL_INFO)
    for entry in catalog:
        folder = builtins.SKILLS_DIR / entry["name"]
        text = (folder / "SKILL.md").read_text(encoding="utf-8")
        front = session.front_matter(text)
        assert front.get("name") == entry["name"]
        assert front.get("description") and entry["description"]
        assert entry["summary"] and entry["zh"] and entry["license"]
        assert (folder / "LICENSE.txt").is_file(), entry["name"]
        assert entry["installed"] is False


def test_presets_fill_home_placeholders_and_match_installed_servers(isolated_home):
    memory = builtins.mcp_spec("memory")
    assert Path(memory["env"]["MEMORY_FILE_PATH"]).resolve() == (auth.home() / "mcp-memory.json").resolve()
    filesystem = builtins.mcp_spec("filesystem")
    assert Path(filesystem["args"][-1]) == Path.home()
    assert builtins.mcp_spec("context7") == {"url": "https://mcp.context7.com/mcp"}
    github = builtins.mcp_spec("github")
    assert github["headers"]["Authorization"] == "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"

    configured = {"mine": builtins.mcp_spec("context7"), "other": {"command": "x"}}
    assert builtins.mcp_installed_name(configured, "context7") == "mine"
    view = builtins.mcp_catalog_view(configured)
    row = next(item for item in view if item["id"] == "context7")
    assert row["installed"] is True and row["installed_as"] == "mine"
    assert next(item for item in view if item["id"] == "fetch")["installed"] is False


def test_mcp_catalog_and_builtin_add_through_cli(isolated_home, capsys):
    assert cli.main(["mcp", "catalog"]) == 0
    out = capsys.readouterr().out
    assert "context7" in out and "microsoft-learn" in out and "github" in out and "[added" not in out
    assert "https://github.com/microsoft/playwright-mcp" in out

    assert cli.main(["mcp", "add", "--builtin", "context7"]) == 0
    out = capsys.readouterr().out
    assert "Added context7 from built-in preset context7" in out
    assert session.load_settings()["mcp_servers"]["context7"] == {"url": "https://mcp.context7.com/mcp"}

    assert cli.main(["mcp", "add", "docs", "--builtin", "microsoft-learn"]) == 0
    capsys.readouterr()
    assert session.load_settings()["mcp_servers"]["docs"] == {"url": "https://learn.microsoft.com/api/mcp"}

    assert cli.main(["mcp", "add", "--builtin", "github"]) == 0
    out = capsys.readouterr().out
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" in out
    assert session.load_settings()["mcp_servers"]["github"]["headers"] == {
        "Authorization": "Bearer ${GITHUB_PERSONAL_ACCESS_TOKEN}"}

    assert cli.main(["mcp", "catalog"]) == 0
    out = capsys.readouterr().out
    assert "context7" in out and "[added as context7]" in out

    assert cli.main(["mcp", "add", "--builtin", "no-such-server"]) == 2
    assert "No built-in MCP server" in capsys.readouterr().err
    assert cli.main(["mcp", "add", "mix", "--builtin", "fetch", "--url", "https://example.test/mcp"]) == 2
    assert cli.main(["mcp", "add", "bad name", "--builtin", "fetch"]) == 2
    assert cli.main(["mcp", "remove", "context7"]) == 0
    capsys.readouterr()
    assert "context7" not in session.load_settings()["mcp_servers"]


def test_builtin_skills_install_through_cli_and_join_sessions_only_when_installed(isolated_home, tmp_path, capsys):
    work = tmp_path / "work"
    work.mkdir()
    assert "<skills>" not in session.context_block(work)
    assert builtins.skill_catalog()[0]["installed"] is False

    assert cli.main(["skills", "builtin"]) == 0
    out = capsys.readouterr().out
    assert "systematic-debugging" in out and "anthropics/skills" in out and "(installed)" not in out

    assert cli.main(["skills", "add", "systematic-debugging"]) == 0
    out = capsys.readouterr().out
    assert "Installed systematic-debugging at" in out
    folder = auth.home() / "skills" / "systematic-debugging"
    assert (folder / "SKILL.md").is_file() and (folder / "LICENSE.txt").is_file()
    assert (folder / "root-cause-tracing.md").is_file()

    found = session.skills(work)
    assert [s["name"] for s in found] == ["systematic-debugging"]
    block = session.context_block(work)
    assert "- systematic-debugging:" in block and str(folder / "SKILL.md") in block
    assert any(c["name"] == "systematic-debugging" and c["kind"] == "skill"
               for c in usercommands.available(work))
    assert next(s for s in builtins.skill_catalog() if s["name"] == "systematic-debugging")["installed"]

    assert cli.main(["skills", "add", "systematic-debugging"]) == 1
    assert "already installed" in capsys.readouterr().err
    (folder / "SKILL.md").write_text("changed", encoding="utf-8")
    assert cli.main(["skills", "add", "systematic-debugging", "--replace"]) == 0
    capsys.readouterr()
    assert "name: systematic-debugging" in (folder / "SKILL.md").read_text(encoding="utf-8")

    assert cli.main(["skills", "add", "pdf", "frontend-design"]) == 0
    capsys.readouterr()
    assert {"pdf", "frontend-design", "systematic-debugging"} <= {s["name"] for s in session.skills(work)}
    assert cli.main(["skills", "add", "not-a-skill"]) == 2 and "No built-in skill" in capsys.readouterr().err
    assert cli.main(["skills", "add"]) == 2 and "Name a built-in skill" in capsys.readouterr().err


def test_workbench_skill_catalog_installs_replaces_and_removes(tmp_path, isolated_home):
    client = Client(tmp_path / "project")
    try:
        status, data = client.request("/api/workbench/skills")
        assert status == 200
        assert data["items"] == []
        catalog = {item["name"]: item for item in data["builtin"]}
        assert set(catalog) == set(builtins.SKILL_INFO)
        assert catalog["pdf"]["installed"] is False and catalog["pdf"]["license"] == "Apache-2.0"
        assert catalog["pdf"]["source"] == "anthropics/skills" and catalog["pdf"]["summary"]

        status, done = client.request("/api/workbench/skill-install", {"name": "pdf"})
        assert status == 200 and done == {"ok": True, "name": "pdf"}
        status, data = client.request("/api/workbench/skills")
        assert [item["name"] for item in data["items"]] == ["pdf"]
        assert next(item for item in data["builtin"] if item["name"] == "pdf")["installed"] is True
        installed = auth.home() / "skills" / "pdf" / "SKILL.md"
        original = installed.read_text(encoding="utf-8")

        status, _ = client.request("/api/workbench/skill-install", {"name": "pdf"})
        assert status == 409
        status, _ = client.request("/api/workbench/skill-install", {"name": "pdf", "replace": True})
        assert status == 409
        installed.write_text("edited locally", encoding="utf-8")
        status, _ = client.request("/api/workbench/skill-install",
                                   {"name": "pdf", "replace": True, "confirm": True})
        assert status == 200 and installed.read_text(encoding="utf-8") == original

        status, _ = client.request("/api/workbench/skill-install", {"name": "nope"})
        assert status == 400
        status, _ = client.request("/api/workbench/skill-install", {"name": "../escape"})
        assert status == 400

        version = client.request("/api/workbench/skills")[1]["items"][0]["version"]
        status, _ = client.request("/api/workbench/skill",
                                   {"name": "pdf", "version": version, "remove": True, "confirm": True})
        assert status == 200
        status, data = client.request("/api/workbench/skills")
        assert data["items"] == []
        assert next(item for item in data["builtin"] if item["name"] == "pdf")["installed"] is False
    finally:
        client.close()


def test_settings_api_lists_and_installs_builtin_mcp_presets(tmp_path, isolated_home):
    client = Client(tmp_path / "project")
    try:
        status, data = client.request("/api/settings")
        assert status == 200 and data["mcp"] == []
        catalog = {item["id"]: item for item in data["mcp_builtin"]}
        assert set(catalog) == {entry["id"] for entry in builtins.MCP_CATALOG}
        assert catalog["microsoft-learn"]["installed"] is False
        assert "spec" not in catalog["microsoft-learn"]

        status, data = client.request("/api/mcp", {"builtin": "microsoft-learn"})
        assert status == 200
        assert data["mcp"] == [{"name": "microsoft-learn", "target": "https://learn.microsoft.com",
                                "kind": "url"}]
        assert session.load_settings()["mcp_servers"]["microsoft-learn"] == {
            "url": "https://learn.microsoft.com/api/mcp"}
        assert next(item for item in data["mcp_builtin"] if item["id"] == "microsoft-learn")["installed"]

        status, data = client.request("/api/mcp", {"name": "remember", "builtin": "memory"})
        assert status == 200
        spec = session.load_settings()["mcp_servers"]["remember"]
        assert Path(spec["env"]["MEMORY_FILE_PATH"]).resolve() == (auth.home() / "mcp-memory.json").resolve()
        memory_row = next(item for item in data["mcp_builtin"] if item["id"] == "memory")
        assert memory_row["installed"] is True and memory_row["installed_as"] == "remember"

        status, data = client.request("/api/mcp", {"builtin": "computer-use"})
        assert status == 200
        assert {"name": "freehand_cua", "target": "freehand cua", "kind": "command"} in data["mcp"]
        spec = session.load_settings()["mcp_servers"]["freehand_cua"]
        assert spec["command"] == sys.executable and spec["args"][-2:] == ["cua", "serve"]
        assert spec.get("persistent") is True and spec["timeout"] == 600 and spec["idle_s"] == 1800
        assert next(item for item in data["mcp_builtin"] if item["id"] == "computer-use")["installed"]

        status, _ = client.request("/api/mcp", {"builtin": "not-a-preset"})
        assert status == 400
        status, _ = client.request("/api/mcp", {"name": "bad name", "builtin": "fetch"})
        assert status == 400

        status, data = client.request("/api/mcp", {"name": "microsoft-learn", "remove": True})
        assert status == 200
        assert "microsoft-learn" not in session.load_settings()["mcp_servers"]
        assert next(item for item in data["mcp_builtin"] if item["id"] == "microsoft-learn")["installed"] is False
    finally:
        client.close()
