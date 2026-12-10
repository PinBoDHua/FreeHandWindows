"""Git's path quoting must not become part of a file-completion suggestion."""
from __future__ import annotations

import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from freehand import server
from freehand.inputs import FileIndex


@pytest.mark.parametrize("name", ['quoted"name.py', "back\\slash.py", "tab\tname.py", "line\nname.py", "中文.py"])
@pytest.mark.parametrize("tracked", [False, True])
def test_git_file_completion_preserves_the_actual_filename(tmp_path, name, tracked):
    if os.name == "nt" and (any(c in name for c in '"<>|?*\t\n') or chr(92) in name):
        pytest.skip("Windows cannot have this character in a filename")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / name).write_text("content")
    if tracked:
        subprocess.run(["git", "add", "--", name], cwd=tmp_path, check=True)
    index = FileIndex(tmp_path)
    assert index.list() == [name]
    assert index.matches(".py") == [name]


@pytest.mark.parametrize("name", ['quoted"name.py', "back\\slash.py", "tab\tname.py", "中文.py", "résumé.py"])
@pytest.mark.parametrize("tracked", [False, True])
def test_the_browser_lists_and_finds_files_by_their_actual_names(tmp_path, name, tracked):
    if os.name == "nt" and (any(c in name for c in '"<>|?*\t\n') or chr(92) in name):
        pytest.skip("Windows cannot have this character in a filename")
    # The page's @ menu (/api/files) reads git too; split on lines, Git's quoted form reached the message box.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / name).write_text("content")
    (tmp_path / "plain.py").write_text("content")
    if tracked:
        subprocess.run(["git", "add", "--", name, "plain.py"], cwd=tmp_path, check=True)
    hub = server.Hub(tmp_path)
    assert sorted(hub.files(tmp_path, ".py")) == sorted([name, "plain.py"])
    assert hub.files(tmp_path, name[:4]) == [name]


def test_browser_mention_refreshes_a_project_scan_after_typing(tmp_path, monkeypatch):
    hub = server.Hub(tmp_path)
    now = 100.0
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=lambda: now))
    docs = tmp_path / "notes"
    docs.mkdir()
    (docs / "Welcome.md").touch()
    (tmp_path / "notes.txt").touch()
    (tmp_path / "mynotes.txt").touch()
    assert hub.files(tmp_path, "NOTES") == ["notes.txt", "mynotes.txt", "notes/Welcome.md"]

    (docs / "Welcome.md").rename(docs / "Updated.md")
    assert hub.files(tmp_path, "notes/") == ["notes/Welcome.md"]
    now += server.FILES_TTL
    assert hub.files(tmp_path, "notes/") == ["notes/Updated.md"]


def test_browser_mentions_share_a_scan_without_blocking_another_folder(tmp_path, monkeypatch):
    first, other = tmp_path / "first", tmp_path / "other"
    entered, release = threading.Event(), threading.Event()
    scans = []

    def scan(index):
        scans.append(index.cwd)
        if index.cwd == first:
            entered.set()
            assert release.wait(5)
        return [f"{index.cwd.name}.txt"]

    monkeypatch.setattr(server._MentionIndex, "_scan", scan)
    hub = server.Hub(tmp_path)
    with ThreadPoolExecutor(max_workers=3) as pool:
        initial = pool.submit(hub.files, first, "f")
        try:
            assert entered.wait(5)
            overlap = pool.submit(hub.files, first, "fi")
            assert pool.submit(hub.files, other, "o").result(timeout=5) == ["other.txt"]
        finally:
            release.set()
        assert initial.result(timeout=5) == overlap.result(timeout=5) == ["first.txt"]
    assert scans == [first, other]
