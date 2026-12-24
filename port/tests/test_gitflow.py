"""The header's Git action, worktree conversations, project scripts and putting single files back: all started by
the person, offline, with no model call."""
from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from freehand import gitflow, session, workbench
from repl_driver import wait_until
from test_server import Client
from test_workbench import create, get, git, post


@pytest.fixture()
def client(tmp_path):
    c = Client(tmp_path / "project")
    session.set_trust(c.hub.cwd, True)
    yield c
    c.close()


def repo(cwd: Path, remote: Path | None = None) -> None:
    git(cwd, "init", "-b", "main")
    git(cwd, "config", "user.name", "Test")
    git(cwd, "config", "user.email", "test@example.invalid")
    git(cwd, "config", "commit.gpgsign", "false")
    (cwd / "a.txt").write_text("one\n")
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    if remote:
        remote.mkdir()
        git(remote, "init", "--bare", "-b", "main")
        git(cwd, "remote", "add", "origin", str(remote))
        git(cwd, "push", "-u", "origin", "main")


def many_branches(cwd: Path, count: int = 205) -> list[str]:
    repo(cwd)
    head = git(cwd, "rev-parse", "HEAD").strip()
    branches = [f"feature/{i:03d}" for i in range(count)]
    subprocess.run(["git", "update-ref", "--stdin"], cwd=cwd,
                   input="".join(f"create refs/heads/{branch} {head}\n" for branch in branches).encode(),
                   capture_output=True, check=True)
    git(cwd, "switch", branches[0])
    return [*branches, "main"]


def test_summary_lists_every_local_branch_even_beyond_two_hundred(client):
    branches = many_branches(client.hub.cwd)
    status, summary = get(client, "git-summary", folder=str(client.hub.cwd), pr="0")
    assert status == 200
    assert summary["branch"] == "feature/000"
    assert summary["branches"] == branches


def test_summary_counts_tracking_history_and_reads_rename_destinations(client, tmp_path):
    cwd = client.hub.cwd
    repo(cwd, tmp_path / "remote.git")
    git(cwd, "config", "status.aheadBehind", "false")
    git(cwd, "commit", "--allow-empty", "-m", "local change")
    renamed = "renamed file 中文.txt"
    git(cwd, "mv", "a.txt", renamed)
    (cwd / renamed).write_text("changed after staging the rename\n")
    (cwd / "new file.txt").write_text("untracked\n")

    status, summary = get(client, "git-summary", folder=str(cwd), pr="0")
    assert status == 200
    assert [summary[k] for k in ("branch", "upstream", "ahead", "behind")] == ["main", "origin/main", 1, 0]
    assert summary["changes"] == 2
    assert summary["changed"] == [renamed, "new file.txt"]

    status, panel = get(client, "git", create(client))
    assert status == 200, panel
    keys = ("branch", "upstream", "ahead", "behind")
    assert [panel[k] for k in keys] == [summary[k] for k in keys]
    assert panel["files"] == [
        {"index": "R", "worktree": "M", "path": renamed, "from": "a.txt"},
        {"index": "?", "worktree": "?", "path": "new file.txt", "from": None},
    ]


def test_git_panel_history_follows_head_even_without_a_branch(client):
    cwd = client.hub.cwd
    repo(cwd)
    sid = create(client)
    git(cwd, "switch", "--orphan", "empty")
    status, panel = get(client, "git", sid)
    assert status == 200 and panel["branch"] == "empty" and not panel["log"]

    git(cwd, "switch", "--detach", "main")
    git(cwd, "branch", "-D", "main")
    status, panel = get(client, "git", sid)
    assert status == 200 and not panel["branch"] and not panel["branches"]
    assert panel["log"].endswith("\tinitial\n")


def test_git_panel_worktree_paths_keep_spaces_and_unicode(client, tmp_path):
    cwd = client.hub.cwd
    repo(cwd)
    linked = tmp_path / "分支 worktree"
    git(cwd, "-c", "core.quotePath=true", "worktree", "add", "-b", "linked", str(linked))
    sid = create(client)
    status, panel = get(client, "git", sid)
    assert status == 200
    assert [Path(row["worktree"]) for row in panel["worktrees"]] == [cwd, linked]
    assert post(client, "git", sid, action="worktree-remove", path=str(linked), confirm=True)[0] == 200


def test_git_status_drops_incomplete_rename_without_losing_prior_rows(client, monkeypatch):
    raw = ("# branch.head main\0? first.txt\0"
           "2 R. N... 100644 100644 100644 oid oid R100 new file.txt\0truncated")
    monkeypatch.setattr(workbench, "git", lambda *args, **kwargs: raw)
    headers, rows = workbench.git_porcelain_status(client.hub.cwd)
    assert headers == {"branch.head": "main"}
    assert rows == [("??", "first.txt", None)]


@pytest.mark.parametrize("state, expected", [
    ({"repo": False}, None),
    ({"branch": "", "changes": 1}, None),
    ({"changes": 2, "remote": ""}, "commit"),
    ({"changes": 2, "behind": 1}, "commit"),
    ({"changes": 2, "branch": "main"}, "commit-push"),
    ({"changes": 2, "branch": "feature"}, "commit-push-pr"),
    ({"changes": 2, "branch": "feature", "pr": {"state": "OPEN"}}, "commit-push"),
    ({"behind": 3}, "pull"),
    ({"behind": 3, "ahead": 1}, None),
    ({"ahead": 1, "branch": "main"}, "push"),
    ({"ahead": 1, "branch": "feature"}, "push-pr"),
    ({"branch": "feature", "pr": {"state": "OPEN"}}, "view-pr"),
    ({"branch": "feature"}, "pr"),
    ({"branch": "main"}, None),
])
def test_the_quick_action_follows_the_branch(state, expected):
    base = {"repo": True, "branch": "feature", "changes": 0, "remote": "origin", "upstream": "origin/x",
            "ahead": 0, "behind": 0, "default": "main", "pr": None}
    found = gitflow.quick_action({**base, **state})
    assert found["action"] == expected and found["label"]
    assert expected or found["hint"]


def test_web_addresses_of_remotes():
    assert gitflow.web_url("git@github.com:me/proj.git") == "https://github.com/me/proj"
    assert gitflow.web_url("https://github.com/me/proj.git") == "https://github.com/me/proj"
    assert gitflow.web_url("ssh://git@gitlab.example.com:22/team/proj.git") == "https://gitlab.example.com/team/proj"
    assert gitflow.web_url("/some/local/path") is None


def test_commit_and_push_from_the_header_and_the_pr_page_without_gh(client, tmp_path, monkeypatch):
    path_executable = gitflow.host.path_executable
    monkeypatch.setattr(gitflow.host, "path_executable",
                        lambda name, cwd=None: None if name == "gh" else path_executable(name, cwd))
    cwd = client.hub.cwd
    repo(cwd, tmp_path / "remote.git")
    git(cwd, "remote", "set-url", "--push", "origin", str(tmp_path / "remote.git"))
    sid = create(client)
    (cwd / "b.txt").write_text("two\n")
    status, s = get(client, "git-summary", sid)
    assert status == 200 and s["branch"] == "main" and s["changes"] == 1 and s["changed"] == ["b.txt"]
    assert s["quick"]["action"] == "commit-push"
    assert post(client, "git", sid, action="commit-push", message="add b")[0] == 400      # a push is confirmed
    status, done = post(client, "git", sid, action="commit-push", message="add b", confirm=True)
    assert status == 200, done
    assert "add b" in git(tmp_path / "remote.git", "log", "--format=%s", "-1")
    git(cwd, "switch", "-c", "feature")
    (cwd / "c.txt").write_text("three\n")
    s = get(client, "git-summary", sid)[1]
    assert s["quick"]["action"] == "commit-push-pr"
    git(cwd, "remote", "set-url", "origin", "git@github.com:me/proj.git")
    git(cwd, "remote", "set-url", "--push", "origin", str(tmp_path / "remote.git"))
    status, pr = post(client, "git", sid, action="create-pr", message="add c", confirm=True)
    assert status == 200, pr
    assert pr["url"] == "https://github.com/me/proj/compare/main...feature?expand=1" and not pr["created"]
    assert "feature" in git(tmp_path / "remote.git", "branch")


def test_a_conversation_in_a_new_worktree_is_listed_under_its_project_and_merges_back(client):
    cwd = client.hub.cwd
    repo(cwd)
    status, data = client.request("/api/sessions", {"cwd": str(cwd), "worktree": {"branch": "fh/task"}})
    assert status == 200, data
    sid = data["id"]
    info = session.info(session.sessions_dir() / sid)
    work = Path(info["cwd"])
    assert info["project"] == str(cwd) and info["worktree"]["branch"] == "fh/task" and work != cwd
    assert git(work, "branch", "--show-current").strip() == "fh/task"
    assert client.hub.controller(sid).agent.cfg.get("project_instructions") is True     # the project is trusted
    status, again = client.request("/api/sessions", {"cwd": str(cwd), "worktree": {"branch": "fh/task"}})
    assert status == 409 and "already exists" in again["error"]
    (work / "a.txt").write_text("from the worktree\n")
    s = get(client, "git-summary", sid)[1]
    assert s["worktree"] and s["main"] == str(cwd.resolve())
    status, refused = post(client, "git", sid, action="merge-back", confirm=True)
    assert status == 409 and "Commit the worktree" in refused["error"]
    git(work, "commit", "-am", "work")
    status, merged = post(client, "git", sid, action="merge-back", confirm=True)
    assert status == 200 and merged["into"] == "main", merged
    assert (cwd / "a.txt").read_text() == "from the worktree\n"
    listed = {**session.info(session.sessions_dir() / sid), "has_messages": True}
    projects = client.hub.projects(None, found=[listed])
    assert [(p["path"], [r["branch"] for r in p["sessions"]]) for p in projects] == [(str(cwd), ["fh/task"])]


@pytest.mark.parametrize("scenario", ["pending", "conflict", "failed", "busy"])
def test_merge_back_only_aborts_its_own_conflicts(client, monkeypatch, scenario):
    main = client.hub.cwd
    repo(main)
    work = gitflow.new_worktree(main, "topic")
    (work / "a.txt").write_text("topic\n")
    git(work, "commit", "-am", "topic")
    (main / "a.txt").write_text("main\n")
    git(main, "commit", "-am", "main")
    head = main / ".git" / "MERGE_HEAD"
    if scenario == "pending":
        git(main, "merge", "--no-commit", "-s", "ours", "topic")
        assert head.exists()
    before = head.read_bytes() if head.exists() else None
    merging = []
    original = gitflow.git

    def watch(root, *args, **kwargs):
        if args[0] == "merge":
            merging.append(args)
            if scenario == "failed" and "--abort" not in args:
                raise workbench.WorkbenchError("could not start", 409)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(gitflow, "git", watch)
    if scenario == "busy":
        main_session = client.hub.controller(create(client))
        main_session.busy = True
        try:
            d = session.create(work, interactive=True)
            assert post(client, "git", d.name, action="merge-back", confirm=True)[0] == 409
        finally:
            main_session.busy = False
    else:
        with pytest.raises(workbench.WorkbenchError):
            gitflow.merge_back(work)
    assert (head.read_bytes() if head.exists() else None) == before
    assert (main / "a.txt").read_text() == "main\n"
    assert not git(main, "status", "--porcelain").strip()
    if scenario in ("busy", "pending"):
        assert not merging
    else:
        assert sum("--abort" in args for args in merging) == (scenario == "conflict")


def test_project_scripts_are_the_persons_and_run_in_a_terminal(client):
    cwd = client.hub.cwd
    status, saved = post(client, "scripts", None, folder=str(cwd),
                         items=[{"name": "Say hi", "command": "printf 'hi-%s\\n' there", "setup": True}])
    assert status == 200 and saved["items"][0]["setup"] is True
    assert post(client, "scripts", None, folder="/")[0] == 404                  # only a project of the sidebar
    assert post(client, "scripts", None, folder=str(cwd), items=[{"name": "x", "command": "a\nb"}])[0] == 400
    sid = create(client)
    assert get(client, "scripts", sid)[1]["items"][0]["name"] == "Say hi"
    assert session.load_settings()["project_scripts"][str(cwd)][0]["command"] == "printf 'hi-%s\\n' there"
    status, term = post(client, "terminal", sid, action="start", command="printf 'hi-%s\\n' there", name="Say hi")
    assert status == 200 and term["name"] == "Say hi"

    def output():
        return get(client, "terminals", sid, id=term["id"])[1]["items"][0]["output"]
    wait_until(lambda: "hi-there" in output(), what="the script's output")
    post(client, "terminal", sid, action="close", id=term["id"])


def test_one_file_is_put_back_and_the_rest_stay(client):
    sid = create(client)
    c = client.hub.controller(sid)
    (c.cwd / "keep.txt").write_text("before")
    (c.cwd / "back.txt").write_text("before")
    commit = c.snaps.checkpoint("turn A")
    (c.cwd / "keep.txt").write_text("after")
    (c.cwd / "back.txt").write_text("after")
    (c.cwd / "new.txt").write_text("made")
    c.report_changes(commit)
    request = {"paths": ["back.txt", "new.txt"], "commit": commit, "to": c.changes()["to"]}
    status, done = client.request(f"/api/sessions/{sid}/revert-files", request)
    assert status == 200, done
    assert sorted(f["path"] for f in done["files"]) == ["back.txt", "new.txt"]
    assert (c.cwd / "back.txt").read_text() == "before" and not (c.cwd / "new.txt").exists()
    assert (c.cwd / "keep.txt").read_text() == "after"
    assert any("back.txt" in n for n in c.agent.notes)
    assert [f["path"] for f in client.request(f"/api/sessions/{sid}/changes")[1]["files"]] == ["keep.txt"]


def test_an_unreadable_checkpoint_is_explained_not_dumped(client, monkeypatch):
    from freehand.snapshots import SnapshotError, Snapshots
    sid = create(client)
    c = client.hub.controller(sid)
    c.snaps.checkpoint("turn")

    def broken(*args, **kwargs):
        raise SnapshotError("fatal: bad object 1234")
    monkeypatch.setattr(Snapshots, "diff", broken)
    status, data = client.request(f"/api/sessions/{sid}/changes")
    assert status == 409 and "ControlError" not in data["error"] and "Git panel" in data["error"]
    assert "bad object" in data["detail"]


@pytest.mark.parametrize("invalid", ["branch", "remote"])
def test_push_rejects_leading_dash_names(client, invalid):
    cwd = client.hub.cwd
    repo(cwd)
    remote = "origin" if invalid == "branch" else "--remote"
    git(cwd, "config", f"remote.{remote}.url", ".")
    if invalid == "branch":
        git(cwd, "update-ref", "refs/heads/--branch", "HEAD")
        git(cwd, "symbolic-ref", "HEAD", "refs/heads/--branch")
        assert gitflow.pull_request(cwd, "--branch") is None

    with pytest.raises(workbench.WorkbenchError, match=f"Invalid {invalid} name"):
        gitflow.push(cwd)

    sid = create(client)
    status, data = post(client, "git", sid, action="push", upstream=remote, confirm=True)
    expected = "Invalid branch name" if invalid == "branch" else "Invalid remote name"
    assert status == 400 and expected in data["error"]


def test_file_revert_refuses_a_directory_before_touching_any_selected_file(client):
    sid = create(client)
    c = client.hub.controller(sid)
    notes = c.cwd / "notes"
    notes.write_text("original")
    commit = c.snaps.checkpoint("remove notes")
    notes.unlink()
    c.report_changes(commit)
    notes.mkdir()
    (notes / "mine.txt").write_text("mine")
    other = c.cwd / "a.txt"
    other.write_text("keep")
    preview = client.request(f"/api/sessions/{sid}/changes")[1]
    status, data = client.request(f"/api/sessions/{sid}/revert-files",
                                  {"paths": ["a.txt", "notes"], "commit": preview["commit"], "to": preview["to"]})
    assert status == 409 and "notes" in data["error"]
    assert other.read_text() == "keep" and (notes / "mine.txt").read_text() == "mine"
    assert not c.agent.notes


def test_file_revert_recovery_is_bound_to_the_selection_and_preserves_new_edits(client):
    sid = create(client)
    c = client.hub.controller(sid)
    base = f"/api/sessions/{sid}"
    a, b = c.cwd / "a.txt", c.cwd / "b.txt"
    a.write_text("original")
    commit = c.snaps.checkpoint("edit files")
    a.write_text("agent")
    c.report_changes(commit)
    a.write_text("manual")
    b.write_text("personal")
    preview = client.request(base + "/changes")[1]
    first = client.request(base + "/revert-files",
                           {"paths": [a.name], "commit": preview["commit"], "to": preview["to"]})[1]["recovery"]
    preview = client.request(base + "/changes")[1]
    second = client.request(base + "/revert-files",
                            {"paths": [b.name], "commit": preview["commit"], "to": preview["to"]})[1]["recovery"]
    assert a.read_text() == "original" and not b.exists()
    assert client.request(base + "/put-back", {"recovery": first})[0] == 200
    assert a.read_text() == "manual" and not b.exists()
    assert client.request(base + "/put-back", {"recovery": first})[0] == 409
    b.write_text("newer")
    assert client.request(base + "/put-back", {"recovery": second})[0] == 409
    assert b.read_text() == "newer"


def test_file_revert_refuses_a_stale_confirmation(client):
    sid = create(client)
    c = client.hub.controller(sid)
    base = f"/api/sessions/{sid}"
    path = c.cwd / "notes.txt"
    commit = c.snaps.checkpoint("add notes")
    path.write_text("shown")
    c.report_changes(commit)
    preview = client.request(base + "/changes")[1]
    body = {"paths": [path.name], "commit": preview["commit"], "to": preview["to"]}
    path.write_text("newer")
    assert client.request(base + "/revert-files", body)[0] == 409
    assert path.read_text() == "newer"
    path.write_text("shown")
    c.snaps.checkpoint("new turn")
    assert client.request(base + "/revert-files", body)[0] == 409
    assert path.read_text() == "shown"


def test_file_recovery_never_replaces_a_new_directory(client):
    sid = create(client)
    c = client.hub.controller(sid)
    base = f"/api/sessions/{sid}"
    path = c.cwd / "notes"
    commit = c.snaps.checkpoint("add notes")
    path.write_text("new")
    c.report_changes(commit)
    preview = client.request(base + "/changes")[1]
    recovery = client.request(base + "/revert-files",
                              {"paths": [path.name], "commit": preview["commit"], "to": preview["to"]})[1]["recovery"]
    path.mkdir()
    (path / "mine.txt").write_text("keep")
    assert client.request(base + "/put-back", {"recovery": recovery})[0] == 409
    assert (path / "mine.txt").read_text() == "keep"
