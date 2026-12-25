"""Workbench actions are offline, user-triggered, scoped and recoverable."""
from __future__ import annotations

import os

import csv
import json
from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF8
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import subprocess
import threading
import time
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from freehand import server, session, workbench, workbench_state
from freehand.runtime import auth
from freehand.snapshots import SnapshotError
from repl_driver import wait_until
from test_server import Client


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path / "project")
    session.set_trust(c.hub.cwd, True)
    yield c
    c.close()


def create(client, no_project=False):
    status, data = client.request("/api/sessions", {"project": None} if no_project else {})
    assert status == 200, data
    return data["id"]


def get(client, action, sid=None, **data):
    args = {**({"session": sid} if sid else {}), **data}
    query = "&".join(f"{key}={quote(str(value))}" for key, value in args.items())
    return client.request(f"/api/workbench/{action}?{query}")


def post(client, route, sid=None, **data):
    return client.request(f"/api/workbench/{route}", {"session": sid, **data})


@pytest.mark.skipif(os.name != "nt", reason="Windows external console")
def test_the_external_console_starts_in_its_own_sessions_workspace(client, monkeypatch):
    from freehand.runtime import host

    sid = create(client)
    calls = []
    monkeypatch.setattr(host, "shell", lambda cwd=None: ("cmd", "cmd.exe"))
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **options: calls.append((argv, options)))
    status, body = post(client, "terminal-external", sid)
    assert status == 200 and body["ok"]
    assert len(calls) == 1
    argv, options = calls[0]
    assert argv == ["cmd.exe"] and options["cwd"] == client.hub.cwd
    assert options["creationflags"] == subprocess.CREATE_NEW_CONSOLE


@pytest.mark.skipif(os.name != "nt", reason="Windows terminal profiles")
def test_terminal_profile_is_validated_and_external_console_uses_the_tabs_shell(client, monkeypatch):
    from freehand.runtime import host

    sid = create(client)
    other_sid = create(client, True)
    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    profiles = get(client, "terminal-profiles")[1]["items"]
    assert "cmd" in profiles and "bash" in profiles
    assert post(client, "terminal", sid, action="start", profile="missing")[0] == 400
    assert post(client, "terminal", sid, action="start", profile={})[0] == 400
    status, started = post(client, "terminal", sid, action="start", profile="cmd")
    assert status == 200 and started["profile"] == "cmd" and started["mode"] == "line"
    tid = started["id"]
    assert get(client, "terminals", sid, summary=1)[1]["items"][0]["profile"] == "cmd"
    calls = []
    with monkeypatch.context() as mock:
        mock.setattr(subprocess, "Popen", lambda command, **options: calls.append((command, options)))
        assert post(client, "terminal-external", other_sid, id=tid)[0] == 404
        assert post(client, "terminal-external", sid, id=tid)[0] == 200
    assert len(calls) == 1
    command, options = calls[0]
    assert Path(command[0]).name.lower() == "cmd.exe"
    assert options["cwd"] == client.hub.cwd
    assert options["creationflags"] == subprocess.CREATE_NEW_CONSOLE
    assert host.shell()[0] == "bash"


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, capture_output=True,
                          text=True, check=True).stdout


def directory_link(alias, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(target, target_is_directory=True)


def test_replay_refuses_another_data_directory(client, monkeypatch, tmp_path):
    scope = get(client, "state-scope")[1]["scope"]
    changes = {"freehand.drafts": {"s1": "original"}}
    with monkeypatch.context() as changed:
        changed.setenv("FREEHAND_HOME", str(tmp_path / "other home"))
        assert get(client, "state-scope")[1]["scope"] != scope
        assert post(client, "state", changes=changes, scope=scope)[0] == 409
        assert "freehand.drafts" not in workbench_state.read()
    assert post(client, "state", changes=changes, scope=scope)[0] == 200
    assert json.loads(workbench_state.read()["freehand.drafts"]) == changes["freehand.drafts"]


def test_state_survives_server_ports_and_merges_separate_drafts(client, tmp_path):
    assert post(client, "state", changes={"freehand.drafts": {"a": "first"}, "freehand.sideWidth": "333"})[0] == 200
    assert post(client, "state", changes={"freehand.drafts": {"b": "second"}})[0] == 200
    assert post(client, "state", changes={"freehand.drafts": {"a": "new"}})[0] == 200
    other = Client(tmp_path / "another")
    try:
        data = get(other, "state")[1]
        assert json.loads(data["freehand.drafts"]) == {"a": "new", "b": "second"}
        assert data["freehand.sideWidth"] == "333" and client.base != other.base
        assert other.request("/api/workbench/state", token=False)[0] == 403
        assert other.request("/api/workbench/state", {"changes": {}}, headers={"Origin": "https://bad.test"})[0] == 403
        assert post(other, "state", changes={"not-a-preference": "x"})[0] == 400
        if os.name != "nt":                    # Windows has ACLs, not POSIX permission bits
            assert (auth.home() / "workbench.sqlite3").stat().st_mode & 0o777 == 0o600
    finally:
        other.close()
    assert post(client, "state", changes={"freehand.drafts": {"a": None}})[0] == 200
    assert json.loads(get(client, "state")[1]["freehand.drafts"]) == {"b": "second"}


@pytest.mark.parametrize("seen", ['{"example": 42}', "invalid JSON", "null"])
def test_activity_reads_seen_state_without_loading_saved_attachments(client, monkeypatch, seen):
    saved = {"freehand.drafts": {"draft": {"files": ["attachment"]}}, "freehand.seen": seen}
    assert post(client, "state", changes=saved)[0] == 200

    def read_all():
        pytest.fail("Activity does not need to read drafts and attachments")

    monkeypatch.setattr(workbench_state, "read", read_all)
    assert workbench_state.read_value("freehand.seen") == seen
    assert get(client, "tasks") == (200, {"items": [],
                                          "note": "Local session estimates, not a provider bill or remaining "
                                                  "subscription quota."})


@pytest.mark.parametrize("link", ["symlink", pytest.param("junction", marks=pytest.mark.skipif(
    os.name != "nt", reason="junctions are Windows directory links"))])
def test_explorer_independent_of_replies_and_symlink_boundaries(client, tmp_path, link):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    notes = cwd / "notes"
    notes.mkdir()
    (notes / "report.csv").write_text('name,value\n"A,B","<script>"\n', encoding="utf-8")
    (cwd / ".git").mkdir()
    (cwd / "a.txt").write_bytes(b"12345")
    outside = tmp_path / "external"
    outside.mkdir()
    for alias, target in [(cwd / "inside", notes), (cwd / "outside", outside)]:
        if link == "junction":
            subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                           check=True, capture_output=True)
        else:
            try:
                alias.symlink_to(target, target_is_directory=True)
            except OSError:
                pytest.skip("creating a symlink needs Developer Mode or SeCreateSymbolicLinkPrivilege on Windows")
    status, data = get(client, "files", sid)
    assert status == 200 and [f["name"] for f in data["items"]] == ["inside", "notes", "a.txt"]
    inside, directory, file = data["items"]
    assert inside["directory"] and inside["symlink"] == (link == "symlink")
    assert (inside["bytes"], inside["modified"]) == (directory["bytes"], directory["modified"])
    assert not file["directory"] and file["bytes"] == 5 and file["modified"] == (cwd / "a.txt").stat().st_mtime
    assert [f["name"] for f in get(client, "files", sid, path="inside")[1]["items"]] == ["report.csv"]
    assert get(client, "files", sid, path="outside")[0] == 403
    assert get(client, "files", sid, path="../")[0] == 403
    info = client.request(f"/api/sessions/{sid}/file-preview?path=notes/report.csv")[1]
    assert info["kind"] == "csv" and info["rows"][1] == ["A,B", "<script>"]
    assert not (client.hub.cwd / "notes").exists()
    assert get(client, "files", sid, root="session")[1]["root"].endswith(sid)


def test_file_pages_search_and_sort_the_whole_directory(client):
    sid = create(client)
    cwd = client.hub.cwd
    (cwd / "folder").mkdir()
    for n in range(2000):
        path = cwd / f"file-{n:04}.txt"
        path.touch()
        os.utime(path, (100, 100))
    target = cwd / "最新 Report.txt"
    target.touch()
    os.utime(target, (200, 200))

    first = get(client, "files", sid, limit=2)[1]
    assert [item["name"] for item in first["items"]] == ["folder", "file-0000.txt"]
    # Removing an earlier entry does not move the boundary past the next file.
    (cwd / "file-0000.txt").unlink()
    second = get(client, "files", sid, limit=2, after=first["next"])[1]
    assert [item["name"] for item in second["items"]] == ["file-0001.txt", "file-0002.txt"]
    found = get(client, "files", sid, limit=2, q="最新 report")[1]
    assert [item["name"] for item in found["items"]] == [target.name] and found["next"] is None
    recent = get(client, "files", sid, limit=2, order="modified")[1]
    assert [item["name"] for item in recent["items"]] == ["folder", target.name]
    assert get(client, "files", sid, limit=2001)[0] == 400
    assert get(client, "files", sid, after="invalid")[0] == 400


def test_changed_file_filter_applies_before_paging(client, monkeypatch):
    sid = create(client)
    cwd = client.hub.cwd
    for name in ("a.txt", "z.txt"):
        (cwd / name).touch()
    c = client.hub.controller(sid)
    monkeypatch.setattr(c, "changes", lambda: {"files": [{"path": "z.txt"}]})
    data = get(client, "files", sid, mode="changed", limit=1)[1]
    assert [item["name"] for item in data["items"]] == ["z.txt"] and data["next"] is None


def test_pdf_is_data_only_with_size_and_magic_checks(client):
    sid = create(client)
    path = client.hub.cwd / "report.pdf"
    path.write_bytes(b"%PDF-1.4\n%%EOF")
    assert client.request(f"/api/sessions/{sid}/file-preview?path=report.pdf")[1]["kind"] == "pdf"
    headers, data = client.raw(f"/api/sessions/{sid}/pdf?path=report.pdf")
    assert data == path.read_bytes() and headers["Content-Type"] == "application/pdf"
    assert "sandbox" in headers["Content-Security-Policy"]
    path.write_text("<script>evil()</script>")
    assert client.request(f"/api/sessions/{sid}/pdf?path=report.pdf")[0] == 415
    path.write_bytes(b"%PDF-" + b"x" * 30_000_000)
    assert client.request(f"/api/sessions/{sid}/file-preview?path=report.pdf")[0] == 413


@pytest.mark.parametrize("encoding,bom", [("utf-8", BOM_UTF8), ("utf-16-le", BOM_UTF16_LE),
                                          ("utf-16-be", BOM_UTF16_BE)])
def test_preview_decodes_bom_marked_text_and_tables(client, encoding, bom):
    sid = create(client)
    preview = f"/api/sessions/{sid}/file-preview?path="
    raw = "你好，工作区\r\n"
    (client.hub.cwd / "notes.txt").write_bytes(bom + raw.encode(encoding))
    status, data = client.request(preview + "notes.txt")
    assert status == 200 and data["text"] == raw

    raw = '名称\t值\r\n"第一行\r\n第二行"\t测试\r\n'
    (client.hub.cwd / "report.tsv").write_bytes(bom + raw.encode(encoding))
    expected = [["名称", "值"], ["第一行\r\n第二行", "测试"]]
    for status, data in (client.request(preview + "report.tsv"), get(client, "csv", sid, path="report.tsv")):
        assert status == 200 and data["rows"] == expected and not data["cut"]


@pytest.mark.parametrize("raw", [b"\xff\xfe\x00", b"a\x00b", "name,value".encode("utf-16-be")])
def test_preview_still_rejects_malformed_or_unmarked_binary_data(client, raw):
    sid = create(client)
    (client.hub.cwd / "invalid.csv").write_bytes(raw)
    assert client.request(f"/api/sessions/{sid}/file-preview?path=invalid.csv")[0] == 415
    assert get(client, "csv", sid, path="invalid.csv")[0] == 400


@pytest.mark.parametrize("action,name", [("file-preview", "notes.txt"), ("file-preview", "report.csv"),
                                         ("csv", "report.csv"), ("file-preview", "page.html")])
def test_preview_refuses_a_file_that_fails_open_validation(client, monkeypatch, action, name):
    from freehand import server

    sid = create(client)
    path = client.hub.cwd / name
    path.write_bytes(b"preview fixture")

    def changed(candidate):
        assert candidate == path.resolve()
        raise OSError("File changed while opening it.")

    if action == "csv":
        monkeypatch.setattr(workbench, "open_regular_file", changed)
        status, data = get(client, action, sid, path=name)
    else:
        monkeypatch.setattr(server, "open_regular_file", changed)
        status, data = client.request(f"/api/sessions/{sid}/{action}?path={name}")
    assert status == 404 and data["error"] == "This file could not be found or read."


def test_csv_preview_reports_oversized_fields_in_both_routes(client):
    sid = create(client)
    name = "long-field.csv"
    (client.hub.cwd / name).write_bytes(b"x" * (csv.field_size_limit() + 1))
    for status, data, expected in [
        (*client.request(f"/api/sessions/{sid}/file-preview?path={name}"), 415),
        (*get(client, "csv", sid, path=name), 400),
    ]:
        assert status == expected and data["error"] == "The CSV could not be parsed."


def test_export_and_project_promotion_preserve_old_context(client, tmp_path):
    sid = create(client, True)
    c = client.hub.controller(sid)
    (c.cwd / "a.txt").write_text("hello")
    old_cfg = (c.dir / "config.json").read_bytes()
    c.agent.save_transcript()
    old_transcript = (c.dir / "transcript.json").read_bytes()
    target = tmp_path / "copy.txt"
    assert post(client, "save-as", sid, path="a.txt", destination=str(target))[0] == 200
    assert target.read_text() == "hello"
    assert post(client, "save-as", sid, path="a.txt", destination=str(target))[0] == 409
    assert post(client, "save-as", sid, path="a.txt", destination=str(target), replace=True)[0] == 200
    project = tmp_path / "promoted"
    assert post(client, "promote", sid, destination=str(project))[0] == 200
    assert (project / "a.txt").read_text() == "hello" and (c.cwd / "a.txt").exists()
    assert (c.dir / "config.json").read_bytes() == old_cfg
    assert (c.dir / "transcript.json").read_bytes() == old_transcript
    assert session.trust(project) is None


def test_failed_save_as_preserves_the_original_destination(client, tmp_path, monkeypatch):
    sid = create(client)
    source = client.hub.cwd / "原件.txt"
    target = tmp_path / "测试副本.txt"
    source.write_bytes(b"a complete replacement")
    target.write_bytes(b"original document")

    def fail_during_copy(reader, writer):
        writer.write(reader.read(4))
        raise OSError("simulated volume write failure")

    monkeypatch.setattr(workbench.shutil, "copyfileobj", fail_during_copy)
    assert post(client, "save-as", sid, path=source.name, destination=str(target), replace=True)[0] == 409
    assert target.read_bytes() == b"original document"
    absent = tmp_path / "新副本.txt"
    assert post(client, "save-as", sid, path=source.name, destination=str(absent))[0] == 409
    assert not absent.exists() and not list(tmp_path.glob(".freehand-copy-*"))


def test_save_as_replaces_the_hardlink_entry_without_modifying_the_linked_file(client, tmp_path):
    sid = create(client)
    source = client.hub.cwd / "note.txt"
    source.write_bytes(b"new content")
    existing = tmp_path / "existing.txt"
    existing.write_bytes(b"existing content")
    target = tmp_path / "destination.txt"
    try:
        os.link(existing, target)
    except OSError:
        pytest.skip("the test volume does not support hard links")
    assert post(client, "save-as", sid, path=source.name, destination=str(target), replace=True)[0] == 200
    assert target.read_bytes() == b"new content" and existing.read_bytes() == b"existing content"


def test_save_as_refuses_to_replace_a_linked_destination(client, tmp_path):
    sid = create(client)
    source = client.hub.cwd / "note.txt"
    source.write_bytes(b"new content")
    external = tmp_path / "external"
    external.mkdir()
    alias = tmp_path / "shortcut"
    directory_link(alias, external)
    assert post(client, "save-as", sid, path=source.name, destination=str(alias), replace=True)[0] == 409
    assert not list(external.iterdir()) and alias.resolve() == external.resolve()


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_windows_workspace_copy_skips_junctions_and_publishes_a_complete_tree(client, tmp_path):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    nested = cwd / "项目资料"
    nested.mkdir()
    (nested / "notes.txt").write_bytes(b"workspace file")
    (cwd / ".GIT").mkdir()
    external = tmp_path / "outside"
    external.mkdir()
    (external / "private.txt").write_bytes(b"external file")
    directory_link(nested / "外部", external)
    target = tmp_path / "项目副本"
    status, data = post(client, "promote", sid, destination=str(target))
    assert status == 200 and data["original_kept"] and data["skipped_links"] == 1
    assert (target / "项目资料" / "notes.txt").read_bytes() == b"workspace file"
    assert not (target / "项目资料" / "外部").exists() and not (target / ".GIT").exists()
    assert (nested / "外部").resolve() == external.resolve()
    assert not list(tmp_path.glob(".freehand-copy-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows staged directory copies")
def test_windows_failed_workspace_copy_discards_the_partial_tree(client, tmp_path, monkeypatch):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    for name in ("first.txt", "second.txt"):
        (cwd / name).write_text("workspace file", encoding="utf-8")
    target = tmp_path / "copy"
    copy = workbench.copy_regular_file
    copied = []

    def fail_after_first(source, destination):
        if copied:
            raise OSError("simulated volume write failure")
        copy(source, destination)
        copied.append(source)

    monkeypatch.setattr(workbench, "copy_regular_file", fail_after_first)
    assert post(client, "promote", sid, destination=str(target))[0] == 409
    assert copied and not target.exists() and not list(tmp_path.glob(".freehand-copy-*"))
    assert sorted(path.name for path in cwd.iterdir()) == ["first.txt", "second.txt"]


@pytest.mark.skipif(os.name != "nt", reason="Windows destination rename semantics")
def test_windows_new_copy_preserves_a_destination_created_during_publish(client, tmp_path, monkeypatch):
    sid = create(client)
    (client.hub.cwd / "note.txt").write_bytes(b"new content")
    target = tmp_path / "copy.txt"
    rename = Path.rename

    def race(staged, destination):
        if destination == target:
            target.write_bytes(b"another program's data")
        return rename(staged, destination)

    monkeypatch.setattr(Path, "rename", race)
    assert post(client, "save-as", sid, path="note.txt", destination=str(target))[0] == 409
    assert target.read_bytes() == b"another program's data" and not list(tmp_path.glob(".freehand-copy-*"))


@pytest.mark.skipif(os.name != "nt", reason="Windows alternate data streams")
def test_windows_save_as_rejects_stream_paths(client, tmp_path):
    sid = create(client)
    (client.hub.cwd / "note.txt").write_bytes(b"source data")
    assert post(client, "save-as", sid, path="note.txt:alternate", destination=str(tmp_path / "copy.txt"))[0] == 400
    target = tmp_path / "copy.txt:alternate"
    assert post(client, "save-as", sid, path="note.txt", destination=str(target))[0] == 400


def test_empty_and_trashed_sessions_keep_workspace_ownership(client):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    (cwd / "asset").write_bytes(b"12345")
    row = get(client, "workspaces")[1]["items"][0]
    assert row["owners"][0]["id"] == sid and row["bytes"] == 5
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 409
    client.request(f"/api/sessions/{sid}/delete", {})
    row = get(client, "workspaces")[1]["items"][0]
    assert row["owners"][0]["trash"]
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 409
    assert post(client, "restore", id=sid)[1]["id"] == sid
    assert (session.sessions_dir() / sid).is_dir() and (cwd / "asset").read_bytes() == b"12345"
    client.request(f"/api/sessions/{sid}/delete", {})
    assert post(client, "purge", id=sid, confirm="wrong")[0] == 400
    assert post(client, "purge", id=sid, confirm=sid)[0] == 200
    assert post(client, "cleanup", id=cwd.name, confirm=cwd.name)[0] == 200
    assert not cwd.exists()


def test_workspace_inventory_and_management_skip_directory_links(client):
    workspaces, trash = auth.home() / "workspaces", auth.home() / "trash"
    workspace, trashed = workspaces / "saved", trash / "saved"
    workspace.mkdir(parents=True)
    trashed.mkdir(parents=True)
    (workspace / "note.txt").write_bytes(b"hello")
    (trashed / "session.json").write_text("{}", encoding="utf-8")
    directory_link(workspaces / "linked", workspace)
    directory_link(workspace / "nested-link", trashed)
    directory_link(trash / "linked", trashed)

    assert [(r["id"], r["files"], r["bytes"]) for r in get(client, "workspaces")[1]["items"]] == [("saved", 1, 5)]
    assert [r["id"] for r in get(client, "trash")[1]["items"]] == ["saved"]
    assert post(client, "cleanup", id="linked", confirm="linked")[0] == 404
    assert post(client, "restore", id="linked")[0] == 404
    assert post(client, "purge", id="linked", confirm="linked")[0] == 404
    assert (workspace / "note.txt").is_file() and (trashed / "session.json").is_file()


def test_mcp_quotes_advanced_settings_and_skill_management(client):
    assert client.request("/api/mcp", {"name": "space", "command_line": '"/path with spaces/server" "one two" ""',
                                       "pairs_line": 'HOME="a b" ARG="a=b"'})[0] == 200
    spec = session.read_settings()["mcp_servers"]["space"]
    assert spec == {"command": "/path with spaces/server", "args": ["one two", ""], "env": {"HOME": "a b",
      "ARG": "a=b"}}
    assert client.request("/api/mcp", {"name": "bad", "command_line": '"unterminated'})[0] == 400
    config = {"provider": "openai-chat", "api_base": "https://gateway.example/v1", "api_key_env": "CUSTOM_API_KEY",
              "request_extra": {"temperature": 0.1}, "bash_timeout_s": 30}
    assert post(client, "advanced", values=config)[0] == 200
    assert get(client, "advanced")[1]["values"]["request_extra"] == {"temperature": 0.1}
    for value in ("http://remote.example/v1", "https://user:password@example.com", "file:///tmp/api"):
        assert post(client, "advanced", values={"api_base": value})[0] == 400
    assert post(client, "advanced", values={"unknown": True})[0] == 400
    assert post(client, "skill", name="writer", text="# Writer\nUseful skill")[0] == 200
    assert post(client, "skill", name="writer", text="replacement")[0] == 409
    original = get(client, "skills")[1]["items"][0]["version"]
    assert post(client, "skill", name="writer", text="replacement", replace=True, version=original)[0] == 200
    assert post(client, "skill", name="writer", text="late", replace=True, version=original)[0] == 409
    assert post(client, "skill", name="writer", text="late", replace=True)[0] == 409
    saved = get(client, "skills")[1]["items"][0]
    assert saved["text"] == "replacement"
    assert post(client, "skill", name="../escape", text="bad")[0] == 400
    assert post(client, "skill", name="writer", remove=True, confirm=True, version=saved["version"])[0] == 200
    assert not get(client, "skills")[1]["items"]


def test_git_untracked_previews_distinguish_windows_text_binary_and_directories(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    (cwd / "草稿.txt").write_bytes("标题\r\n第二行".encode("utf-16"))
    (cwd / "bom.txt").write_bytes(BOM_UTF8 + b"hello\r\n")
    (cwd / "binary.dat").write_bytes(b"data\x00hidden")
    (cwd / "folder").mkdir()
    (cwd / "long.txt").write_bytes(b"a" * workbench.DIFF_PREVIEW_MAX)

    for name, patch in [("草稿.txt", "+标题\n+第二行"), ("bom.txt", "+hello")]:
        assert get(client, "git-diff", sid, path=name, untracked="1") == (200, {
            "path": name, "patch": patch, "cut": False, "kind": "untracked",
        })
    for name, kind in [("binary.dat", "binary"), ("folder/", "directory")]:
        status, preview = get(client, "git-diff", sid, path=name, untracked="1")
        assert status == 200 and preview["kind"] == kind and preview["patch"] == ""
    status, preview = get(client, "git-diff", sid, path="long.txt", untracked="1")
    assert status == 200 and preview["cut"] and len(preview["patch"]) == workbench.DIFF_PREVIEW_MAX
    assert get(client, "git-diff", sid, path="../outside.txt", untracked="1")[0] == 403


def test_git_untracked_preview_bounds_file_reads_after_stat(client, monkeypatch):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    file = cwd / "growing.txt"
    file.write_bytes(b"ab" * workbench.UNTRACKED_DIFF_MAX)
    assert get(client, "git-diff", sid, path=file.name, untracked="1")[0] == 400

    requests = []

    @contextmanager
    def grown(path):
        with path.open("rb") as stream:
            def read(size):
                requests.append(size)
                return stream.read(size)
            yield SimpleNamespace(read=read), 1

    monkeypatch.setattr(workbench, "open_regular_file", grown)
    status, error = get(client, "git-diff", sid, path=file.name, untracked="1")
    assert status == 400 and "too large" in error["error"]
    assert requests == [workbench.UNTRACKED_DIFF_MAX + 1]


def test_git_panel_only_changes_the_literal_filename(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    a, b = cwd / "file[1].txt", cwd / "file1.txt"
    for f in (a, b):
        f.write_bytes(b"before\n")
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    a.write_bytes(b"selected\n")
    b.write_bytes(b"unselected\n")
    diff = get(client, "git-diff", sid, path=a.name)[1]["patch"]
    assert "+selected" in diff and "unselected" not in diff
    for action in ("stage", "unstage", "discard"):
        assert post(client, "git", sid, action=action, paths=[a.name], confirm=True)[0] == 200
        assert get(client, "git-diff", sid, path=b.name, staged="1")[1]["patch"] == ""
    assert a.read_bytes().splitlines() == [b"before"] and b.read_bytes() == b"unselected\n"


def test_git_operations_and_isolated_worktree(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    (cwd / "a space.txt").write_text("first\n")
    assert post(client, "git", sid, action="stage", paths=["a space.txt"])[0] == 200
    assert get(client, "git", sid)[1]["files"][0]["index"] == "A"
    assert post(client, "git", sid, action="unstage", paths=["a space.txt"])[0] == 200
    assert get(client, "git", sid)[1]["files"][0]["index"] == "?"
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    (cwd / "a space.txt").write_text("second\n")
    diff = get(client, "git-diff", sid, path="a space.txt")[1]
    assert "+second" in diff["patch"] and "-first" in diff["patch"]
    assert post(client, "git", sid, action="discard", paths=["a space.txt"])[0] == 400
    assert post(client, "git", sid, action="discard", paths=["a space.txt"], confirm=True)[0] == 200
    assert (cwd / "a space.txt").read_text() == "first\n"
    assert post(client, "git", sid, action="stage", paths=["../outside"])[0] == 403
    status, new = post(client, "git", sid, action="worktree-add", branch="task-isolated")
    assert status == 200, new
    path = Path(new["path"])
    assert path.is_dir() and path != cwd
    (path / "a space.txt").write_text("isolated\n")
    assert (cwd / "a space.txt").read_text() == "first\n"
    assert post(client, "git", sid, action="worktree-remove", path=str(path), confirm=True)[0] == 409
    git(path, "restore", "a space.txt")
    assert post(client, "git", sid, action="worktree-remove", path=str(path), confirm=True)[0] == 200
    assert not path.exists()


def test_terminal_interaction_interrupt_and_owner_isolation(client):
    if os.name == "nt":
        from freehand import winpty
        if not winpty.conpty_works():
            pytest.skip("this Windows session does not deliver ConPTY output; integrated terminals use the line fallback")
    sid, other = create(client), create(client, True)
    status, terminal = post(client, "terminal", sid, action="start")
    assert status == 200, terminal
    tid = terminal["id"]
    assert post(client, "terminal", other, action="input", id=tid, text="echo wrong\n")[0] == 404
    assert post(client, "terminal", sid, action="input", id=tid, text="printf 'term-%s\\n' ready\n")[0] == 200
    def output():
        return get(client, "terminals", sid, id=tid)[1]["items"][0]["output"]
    wait_until(lambda: "term-ready" in output(), what="interactive terminal output")
    assert post(client, "terminal", sid, action="resize", id=tid, rows=40, cols=110)[0] == 200
    post(client, "terminal", sid, action="input", id=tid, text="sleep 30\n")
    time.sleep(0.2)
    assert post(client, "terminal", sid, action="input", id=tid, text="\x03")[0] == 200
    deadline = time.time() + 10
    while "after-interrupt" not in output() and time.time() < deadline:
        # Git Bash's readline drops typeahead that arrives in the same burst as Ctrl-C; keep sending until the prompt
        # is back, as a person pressing Enter again would.
        post(client, "terminal", sid, action="input", id=tid, text="printf 'after-%s\n' interrupt\n")
        time.sleep(0.3)
    assert post(client, "terminal", sid, action="close", id=tid)[0] == 200
    assert not get(client, "terminals", sid)[1]["items"]
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0


def test_terminal_reads_return_only_retained_output_after_the_cursor(client, monkeypatch):
    from freehand import terminals

    def start(term, cwd):
        term.process = SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(terminals.Terminal, "_start_windows", start)
    monkeypatch.setattr(terminals.Terminal, "_start_posix", start)
    monkeypatch.setattr(terminals.Terminal, "_read", lambda term: None)
    sid, other = create(client), create(client, True)
    term = terminals.Terminal(client.hub.cwd, sid)
    client.hub.workbench.terminals[term.id] = term
    old = "旧" * terminals.OUTPUT_LIMIT
    term._append_output(old)
    before = term.read()["cursor"]
    term._append_output("新🪴")
    term._append_output("了")

    status, entries = get(client, "terminals", sid, summary=1)
    assert status == 200
    entry, = entries["items"]
    assert entry["output"] == "" and entry["cursor"] == before + 3
    status, entries = get(client, "terminals", sid, id=term.id, after=before)
    assert status == 200 and entries["items"][0]["output"] == "新🪴了"
    assert not entries["items"][0]["reset"]
    retained = term.read(after=1)
    assert retained["reset"] and retained["output"] == old[3:] + "新🪴了"
    assert term.read(after=retained["cursor"] + 1)["output"] == ""
    assert not get(client, "terminals", other, id=term.id)[1]["items"]


def test_blocked_terminal_input_does_not_hold_up_other_workbench_operations(client):
    sid, other = create(client), create(client, True)
    entered, release = threading.Event(), threading.Event()

    def wait_for_input(_):
        entered.set()
        assert release.wait(10)

    terminals = client.hub.workbench.terminals
    terminals["busy"] = SimpleNamespace(id="busy", owner=sid, write=wait_for_input, close=lambda: None)
    terminals["other"] = SimpleNamespace(id="other", owner=other, close=lambda: None)
    with ThreadPoolExecutor(3) as pool:
        pending = pool.submit(post, client, "terminal", sid, action="input", id="busy", text="fixture")
        try:
            assert entered.wait(5)
            assert post(client, "terminal", sid, action="close", id="other")[0] == 404
            close = pool.submit(post, client, "terminal", other, action="close", id="other")
            settings = pool.submit(post, client, "skill", name="fixture", text="# Test")
            assert close.result(timeout=3)[0] == 200 and settings.result(timeout=3)[0] == 200
        finally:
            release.set()
        assert pending.result(timeout=5)[0] == 200


def test_terminal_can_be_read_and_closed_after_the_working_folder_disappears(client, tmp_path):
    sid = create(client)
    c = client.hub.controller(sid)
    closed = []
    term = SimpleNamespace(id="term", owner=sid, read=lambda *_a, **_k: {"output": "retained"},
                           close=lambda: closed.append(True))
    client.hub.workbench.terminals[term.id] = term
    c.agent.cfg["workdir"] = str(tmp_path / "missing")
    assert get(client, "files", sid)[0] == 409
    assert get(client, "terminals", sid, id=term.id) == (200, {"items": [{"output": "retained"}]})
    assert post(client, "terminal", sid, action="resize", id=term.id, rows=[])[0] == 400
    assert post(client, "terminal", sid, action="close", id=term.id)[0] == 200 and closed == [True]


def test_rejected_startup_input_closes_the_new_terminal_and_releases_its_slot(client, monkeypatch):
    sid = create(client)
    closed = []

    def cannot_write(_):
        raise ValueError("The shell cannot accept the startup command.")

    term = SimpleNamespace(id="term", write=cannot_write, close=lambda: closed.append(True))
    monkeypatch.setattr(workbench, "Terminal", lambda *_: term)
    assert post(client, "terminal", sid, action="start", command="test script")[0] == 400
    assert closed == [True] and not client.hub.workbench.terminals


def test_safe_undo_preserves_other_files_and_refuses_same_file_edit(client):
    sid = create(client)
    c = client.hub.controller(sid)
    file = c.cwd / "mine.txt"
    file.write_text("before")
    commit = c.snaps.checkpoint("turn A")
    file.write_text("after A")
    c.report_changes(commit)
    (c.cwd / "external.txt").write_text("not the model")
    assert client.request(f"/api/sessions/{sid}/undo", c.changes())[0] == 200
    assert file.read_text() == "before" and (c.cwd / "external.txt").read_text() == "not the model"
    commit = c.snaps.checkpoint("another A")
    file.write_text("A")
    c.report_changes(commit)
    file.write_text("later editor")
    status, data = client.request(f"/api/sessions/{sid}/undo", c.changes())
    assert status == 409 and "changed after" in data["error"]
    assert file.read_text() == "later editor"


def test_safe_undo_refuses_ambiguous_overlapping_turns(client):
    a, b = [client.hub.controller(create(client)) for _ in range(2)]
    ca = a.snaps.checkpoint("A start")
    cb = b.snaps.checkpoint("B start")
    (a.cwd / "shared.txt").write_text("overlap")
    b.report_changes(cb)
    a.report_changes(ca)
    with pytest.raises(SnapshotError, match="overlapped"):
        a.snaps.undo()
    assert (a.cwd / "shared.txt").read_text() == "overlap"


def test_health_invalid_config_backup_and_no_model_calls(client):
    session.settings_path().write_text("{broken")
    data = get(client, "health")[1]
    assert not data["config_ok"] and data["git"]
    assert client.request("/api/sessions", {"project": None})[0] == 409
    status, done = post(client, "repair-config", confirm=True)
    assert status == 200 and Path(done["backup"]).read_text() == "{broken"
    assert session.read_settings() == {} and get(client, "health")[1]["config_ok"]
    assert get(client, "usage")[1]["items"] == []
    assert get(client, "tasks")[1]["items"] == []
    assert get(client, "not-a-route")[0] == 409


def test_state_bad_values_are_transactional():
    workbench_state.patch({"freehand.drafts": {"A": "kept"}})
    with pytest.raises(ValueError):
        workbench_state.patch({"freehand.drafts": {"A": "bad"}, "freehand.large": 123})
    assert json.loads(workbench_state.read()["freehand.drafts"])["A"] == "kept"
    with pytest.raises(workbench.WorkbenchError):
        workbench.parse_mcp("test", "missing-equals")


def test_out_of_order_unload_writes_cannot_replace_newer_draft():
    workbench_state.patch({"freehand.drafts": {"A": "new"}}, "tab", 2)
    workbench_state.patch({"freehand.drafts": {"A": "old", "B": "other"}}, "tab", 1)
    assert json.loads(workbench_state.read()["freehand.drafts"]) == {"A": "new", "B": "other"}
    workbench_state.patch({"freehand.drafts": {"A": None}}, "tab", 3)
    workbench_state.patch({"freehand.drafts": {"A": "new"}}, "tab", 2)
    assert json.loads(workbench_state.read()["freehand.drafts"]) == {"B": "other"}


def test_explicit_project_move_leaves_original_context_and_empty_folder(client, tmp_path):
    sid = create(client, True)
    c = client.hub.controller(sid)
    (c.cwd / "a.txt").write_text("move me")
    destination = tmp_path / "moved-project"
    assert post(client, "promote", sid, destination=str(destination), move=True)[0] == 400
    status, data = post(client, "promote", sid, destination=str(destination), move=True, confirm=True)
    assert status == 200 and not data["original_kept"]
    assert (destination / "a.txt").read_text() == "move me" and c.cwd.is_dir() and not list(c.cwd.iterdir())
    assert session.info(c.dir)["cwd"] == str(c.cwd)


def test_legacy_or_unfinished_undo_is_not_assumed_to_be_this_sessions_work(client):
    sid = create(client)
    c = client.hub.controller(sid)
    c.snaps.checkpoint("no recorded turn end")
    (c.cwd / "external.txt").write_text("unknown authorship")
    status, data = client.request(f"/api/sessions/{sid}/undo", c.changes())
    assert status == 409 and "authorship" in data["error"]
    assert (c.cwd / "external.txt").read_text() == "unknown authorship"


def test_git_commit_branch_remote_configuration_and_history(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    git(cwd, "config", "user.name", "Workbench test")
    git(cwd, "config", "user.email", "workbench@example.invalid")
    git(cwd, "config", "commit.gpgsign", "false")
    git(cwd, "config", "core.hooksPath", str(cwd / "no-hooks"))
    (cwd / "note.txt").write_text("hello\n")
    assert post(client, "git", sid, action="stage", paths=["note.txt"])[0] == 200
    assert post(client, "git", sid, action="commit", message="Workbench commit")[0] == 200
    state = get(client, "git", sid)[1]
    sha = state["log"].split("\t")[0]
    assert "+hello" in get(client, "git-commit", sid, commit=sha)[1]["patch"]
    assert get(client, "git-commit", sid, commit="--help")[0] == 400
    assert post(client, "git", sid, action="branch", branch="review")[0] == 200
    assert post(client, "git", sid, action="switch", branch="main")[0] == 200
    assert post(client, "git", sid, action="branch-delete", branch="review", confirm=True)[0] == 200
    assert post(client, "git", sid, action="remote-add", name="origin", url="https://example.invalid/repo.git",
                confirm=True)[0] == 200
    assert get(client, "git", sid)[1]["remotes"] == ["origin"]
    assert post(client, "git", sid, action="remote-remove", name="origin", confirm=True)[0] == 200
    assert not get(client, "git", sid)[1]["remotes"]
    assert post(client, "git", sid, action="remote-add", name="bad", url="ext::echo bad", confirm=True)[0] == 400
    assert post(client, "git", sid, action="push")[0] == 400  # no network operation without an explicit user action


def test_editor_argv_and_busy_folder_writes(client, monkeypatch):
    sid = create(client)
    c = client.hub.controller(sid)
    (c.cwd / "a space.py").write_text("pass\n")
    calls = []
    monkeypatch.setattr(workbench.host, "resolve_program", lambda name, cwd: "installed/" + name)
    monkeypatch.setattr(workbench, "run", lambda cwd, args, timeout=20: calls.append(args) or "")
    assert post(client, "editor", sid, editor="code", path="a space.py", line=7)[0] == 200
    assert calls == [["installed/code", "--goto", str(c.cwd / "a space.py") + ":7"]]
    assert post(client, "editor", sid, editor="zed", path="a space.py", line=7)[0] == 200
    assert calls[-1] == ["installed/zed", str(c.cwd / "a space.py")]
    assert post(client, "editor", sid, editor="arbitrary-executable")[0] == 400
    c.busy = True
    try:
        assert post(client, "save-as", sid, path="a space.py", destination=str(c.cwd.parent / "out"))[0] == 409
    finally:
        c.busy = False


def test_editor_lookup_failure_is_actionable_on_both_routes(client, monkeypatch):
    sid = create(client)
    cwd = client.hub.controller(sid).cwd
    (cwd / "sample.py").touch()

    def missing(name, folder):
        assert name == "code" and folder == cwd
        raise FileNotFoundError

    monkeypatch.setattr(workbench.host, "resolve_program", missing)
    monkeypatch.setattr(server, "sys", SimpleNamespace(platform="win32"))
    for status, data in (post(client, "editor", sid, editor="code", path="sample.py"),
                         client.request(f"/api/sessions/{sid}/file-action", {"action": "editor", "path": "sample.py"})):
        assert status == 409 and "PATH" in data["error"]


def test_a_branch_adds_only_its_own_calls_and_usage_follows_call_dates(client):
    from freehand import stats
    from freehand.runtime.agent import Agent

    def add_usage(agent, amount, timestamp):
        agent.meta["turn"] += 1
        agent.account({"usage": {"input_tokens": amount, "output_tokens": 1}})
        agent.save_transcript()
        agent.save_meta()
        path = agent.log_dir / "journal.jsonl"
        events = path.read_text(encoding="utf-8").splitlines()
        events[-1] = json.dumps({**json.loads(events[-1]), "ts": timestamp})
        path.write_text("\n".join(events) + "\n", encoding="utf-8")

    def summary(since):
        by = {}
        stats.freehand(since, by)
        return sum(t.calls for t in by.values()), sum(t.input for t in by.values())

    now = time.time()
    parent = client.hub.controller(create(client))
    add_usage(parent.agent, 500, now - 10 * 86400)
    add_usage(parent.agent, 30, now)
    child = Agent(session.fork(parent.dir))
    child.start()
    assert summary(0) == (2, 530)
    assert summary(now - 86400) == (1, 30)
    rows = get(client, "usage")[1]["items"]
    assert sum(r["input"] for r in rows) == 530
    add_usage(child, 20, now)
    assert summary(0) == (3, 550)
    assert summary(now - 86400) == (2, 50)
    rows = get(client, "usage")[1]["items"]
    assert sum(r["input"] for r in rows) == 550
    assert sum(item["input"] for row in rows for item in row["usage"] if item["updated"] == now) == 50


def test_usage_estimates_calls_recorded_before_their_model_had_a_price(client):
    sid = create(client)
    c = client.hub.controller(sid)
    cfg = json.loads((c.dir / "config.json").read_text(encoding="utf-8"))
    cfg["model"] = "deepseek-flash"
    (c.dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    c.agent.meta.update(turn=1, model_calls=1, input_tokens=1_000_000, output_tokens=1_000_000,
                        cost_usd=0, cost_known=False)
    c.agent.journal("model_call", request_model="deepseek-flash", input_tokens=1_000_000, cached_tokens=0,
                    cache_write_tokens=0, output_tokens=1_000_000, cost_usd=None)
    c.agent.save_meta()
    status, data = get(client, "usage")
    assert status == 200
    row = next(r for r in data["items"] if r["id"] == sid)
    assert row["cost_known"] is True and row["cost"] == pytest.approx(0.75)
    assert row["usage"][0]["cost"] == pytest.approx(0.75)


def test_app_inbox_keeps_outcomes_and_usage_is_local(client):
    from test_no_project import record
    sid = create(client, True)
    c = client.hub.controller(sid)
    record(c.dir, "Failed task", 1)
    c.emit({"type": "turn_end", "status": "error"})
    client.hub.controllers.pop(sid)
    rows = get(client, "tasks")[1]["items"]
    assert rows[0]["id"] == sid and rows[0]["status"] == "error"
    assert get(client, "usage")[1]["items"][0]["id"] == sid


def test_active_terminal_keeps_its_session_and_workspace(client, tmp_path):
    sid = create(client, True)
    t = post(client, "terminal", sid, action="start")[1]["id"]
    try:
        assert client.request(f"/api/sessions/{sid}/delete", {})[0] == 409
        assert post(client, "promote", sid, destination=str(tmp_path / "move"), move=True, confirm=True)[0] == 409
        assert client.hub.idle_for() == 0
        assert client.request("/api/ping")[1]["busy"]
    finally:
        post(client, "terminal", sid, action="close", id=t)
    assert client.request(f"/api/sessions/{sid}/delete", {})[0] == 200


def test_compaction_settings_defaults_validation_and_current_session(client):
    sid = create(client)
    config = {"enabled": True, "threshold_tokens": 100000, "reserve_tokens": 16384, "keep_recent_tokens": 20000,
              "model_overrides": {"anthropic/claude-opus-5-5": {"threshold_tokens": 150000}}}
    assert not client.hub.controller(sid).agent.cfg["compaction"]["enabled"]
    assert post(client, "advanced", values={"compaction": config})[0] == 200
    assert get(client, "advanced")[1]["values"]["compaction"] == config
    assert session.new_config(client.hub.cwd, interactive=True)["compaction"] == config
    assert not client.hub.controller(sid).agent.cfg["compaction"]["enabled"]
    for value in (True, {"enabled": "true"}, {"threshold_tokens": -1}, {"model_overrides": {"x": {}}}):
        assert post(client, "advanced", values={"compaction": value})[0] == 400
        assert client.request(f"/api/sessions/{sid}/config", {"key": "compaction", "value": value})[0] == 409
    status, data = client.request(f"/api/sessions/{sid}/config", {"key": "compaction", "value": config})
    assert status == 200 and data["state"]["compaction"] == config
    controller = client.hub.controller(sid)
    assert json.loads((controller.dir / "config.json").read_text())["compaction"] == config
    controller.busy = True
    try:
        controller.configure("compaction", {"enabled": False})
        assert controller.agent.cfg["compaction"]["enabled"]
        assert controller.pending["compaction"] == {"enabled": False}
    finally:
        controller.busy = False
    assert controller.agent.meta["model_calls"] == 0


def test_git_panel_operates_on_the_selected_symbolic_link(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    target = cwd / "target.md"
    target.write_text("original\n")
    git(cwd, "add", "target.md")
    git(cwd, "commit", "-m", "initial")
    target.write_text("separate edit\n")
    link = cwd / "link.md"
    try:
        link.symlink_to("target.md")
    except OSError:
        pytest.skip("creating a symlink needs Developer Mode or SeCreateSymbolicLinkPrivilege on Windows")

    status, preview = get(client, "git-diff", sid, path=link.name, untracked="1")
    assert status == 200 and preview["patch"] == "+target.md"
    assert post(client, "git", sid, action="stage", paths=[link.name])[0] == 200
    assert git(cwd, "diff", "--cached", "--name-only").splitlines() == [link.name]
    assert "target.md" in get(client, "git-diff", sid, path=link.name, staged="1")[1]["patch"]
    assert post(client, "git", sid, action="unstage", paths=[link.name])[0] == 200
    assert git(cwd, "diff", "--cached", "--name-only") == ""
    git(cwd, "add", link.name)
    link.unlink()
    link.symlink_to("missing.md")
    assert post(client, "git", sid, action="discard", paths=[link.name], confirm=True)[0] == 200
    assert link.readlink() == Path("target.md")
    assert target.read_text() == "separate edit\n"
    (cwd / "directory-link").symlink_to(cwd.parent, target_is_directory=True)
    assert get(client, "git-diff", sid, path="directory-link/file", untracked="1")[0] == 403


def test_discard_retargeted_link_preserves_edit_to_its_new_target(client):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    target = cwd / "second.txt"
    target.write_text("original\n")
    (cwd / "first.txt").write_text("first\n")
    link = cwd / "current"
    try:
        link.symlink_to("first.txt")
    except OSError:
        pytest.skip("creating a symlink needs Developer Mode or SeCreateSymbolicLinkPrivilege on Windows")
    git(cwd, "add", "first.txt", target.name, link.name)
    git(cwd, "commit", "-m", "initial")
    link.unlink()
    link.symlink_to(target.name)
    target.write_text("independent edit\n")

    assert post(client, "git", sid, action="discard", paths=[link.name], confirm=True)[0] == 200
    assert target.read_text() == "independent edit\n"
    assert link.readlink() == Path("first.txt")


def test_failed_background_turn_restores_only_undelivered_followups_until_draft_saves(client, monkeypatch):
    sid = create(client)
    c = client.hub.controller(sid)
    path = f"/api/sessions/{sid}?history=recent"
    c.busy = True
    for text in ("delivered", "first", "second"):
        assert c.send(text, mode="queue") == "queued"
    turns = []
    monkeypatch.setattr(c, "turn", lambda text, images: turns.append(text) or len(turns) < 2)
    c.work("initial request", [])
    assert turns == ["initial request", "delivered"]
    opened = client.request(path)[1]
    returned, = opened["returned"]
    assert returned["texts"] == ["first", "second"]
    assert returned["return_id"]
    assert "delivered" not in returned["texts"]
    assert c.state()["queued_messages"] == []
    receipt = {returned["return_id"]: sid}
    # The snapshot is not a destructive read, even after the SSE replay window expires.
    for _ in range(c.buffer.maxlen):
        c.emit({"type": "text", "delta": "x"})
    assert post(client, "state", changes={"invalid": "value"}, returns=receipt)[0] == 400
    assert client.request(path)[1]["returned"] == [returned]
    c.emit({"type": "returned", "texts": ["third"]})
    assert post(client, "state", changes={"freehand.drafts": {sid: "first\n\nsecond"}}, returns=receipt)[0] == 200
    remaining, = client.request(path)[1]["returned"]
    assert remaining["texts"] == ["third"]
    assert post(client, "state", changes={"freehand.drafts": {sid: "first\n\nsecond\n\nthird"}},
                returns={remaining["return_id"]: sid})[0] == 200
    assert client.request(path)[1]["returned"] == []


def test_a_folder_outside_any_repository_is_said_to_be_one_rather_than_a_failure(client):
    sid = create(client)
    assert get(client, "git", sid) == (200, {"repo": False})
    git(client.hub.cwd, "init", "-b", "main")
    assert get(client, "git", sid)[1]["branch"] == "main"
