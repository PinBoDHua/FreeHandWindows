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


@pytest.mark.parametrize("name", ['quoted"name.py', "back\\slash.py", "tab\tname.py", "line\nname.py",
                                  "line\rname.py", "中文.py"])
@pytest.mark.parametrize("tracked", [False, True])
def test_git_file_completion_preserves_the_actual_filename(tmp_path, name, tracked):
    if os.name == "nt" and (any(c in name for c in '"<>|?*\t\n\r') or chr(92) in name):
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


def test_project_relative_file_queries_use_native_separators(tmp_path):
    folder = tmp_path / "项目" / "src"
    folder.mkdir(parents=True)
    (folder / "Test File.py").touch()
    query = os.path.join(".", "项目", "SRC", "te")
    assert FileIndex(tmp_path).matches(query) == ["项目/src/Test File.py"]
    assert server.Hub(tmp_path).files(tmp_path, query) == ["项目/src/Test File.py"]


def test_ranked_mentions_keep_the_best_matches_and_preserve_ties(tmp_path, monkeypatch):
    names = [f"file-{i:02}-needle.md" for i in range(70)] + ["a/needle-b.py", "a/needle-a.py", "needle.py"]
    terminal = FileIndex(tmp_path)
    web = server._MentionIndex(tmp_path)
    for index in (terminal, web):
        monkeypatch.setattr(index, "_scan", names.copy)
        found = index.matches("needle")
        assert len(found) == 30 and found[0] == "needle.py"
        assert found[3:] == names[:27]
    assert terminal.matches("needle", 2) == ["needle.py", "a/needle-a.py"]
    assert terminal.matches("ndlb") == ["a/needle-b.py"]
    assert web.matches("needle")[1:3] == ["a/needle-b.py", "a/needle-a.py"]


def test_git_index_stops_at_the_limit_and_keeps_split_utf8_names():
    from freehand import file_index

    first = "a" * (65536 - 2)
    output = (first + "\0项目.txt\0extra.txt\0").encode()
    chunks = iter([output[:65536], output[65536:]])

    def read(size):
        assert size <= 65536
        return next(chunks)

    assert list(file_index.git_names(SimpleNamespace(read1=read), 2)) == [first, "项目.txt"]


def test_git_limit_counts_only_eligible_files_and_keeps_git_ignores(tmp_path, monkeypatch):
    from freehand import inputs

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".git" / "info" / "exclude").write_text("a-ignored.txt\n")
    for name in ("a-ignored.txt", "b.pyc", "c.py", "d.py", "e.py"):
        (tmp_path / name).touch()
    subprocess.run(["git", "add", "-f", "--", "b.pyc", "c.py", "d.py", "e.py"], cwd=tmp_path, check=True)
    monkeypatch.setattr(inputs, "MAX_FILES", 2)
    monkeypatch.setattr(server, "FILES_MAX", 2)
    assert FileIndex(tmp_path).list() == ["c.py", "d.py"]
    assert server.Hub(tmp_path).files(tmp_path, "") == ["c.py", "b.pyc"]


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
