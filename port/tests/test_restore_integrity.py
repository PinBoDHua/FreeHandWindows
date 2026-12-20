"""Exercise confirmations through the HTTP service and check the files it actually changed."""
import io
import threading
from pathlib import Path

import pytest
from rich.console import Console

from freehand import cli, session, ui
from freehand.runtime import calltrace, host
from freehand.runtime.agent import Agent, SessionBusy
from test_rewind_preview import conversation, finish, message, preview
from test_server import project as project_fixture
from test_snapshot_repositories import contents

project = project_fixture


@pytest.mark.parametrize("field", ["pinned", "archived"])
def test_session_flags_serialize_with_title_and_binding(project, monkeypatch, field):
    c = conversation(project)
    session.update_session_json(c.dir, title="before", pinned=True)
    original = session._atomic_write_json
    entering, release, completed = threading.Event(), threading.Event(), threading.Event()

    def write(path, data):
        if path == c.dir / "session.json" and data.get("title") == "after":
            entering.set()
            assert release.wait(5)
        original(path, data)

    def flag():
        project.hub.flag(c.dir.name, field, field == "archived")
        completed.set()

    monkeypatch.setattr(session, "_atomic_write_json", write)
    writer = threading.Thread(target=session.update_session_json, args=(c.dir,),
                              kwargs={"title": "after", "acp_mcp_names": ["local"]})
    flagger = threading.Thread(target=flag)
    writer.start()
    assert entering.wait(5)
    flagger.start()
    try:
        assert not completed.wait(.2)
    finally:
        release.set()
        writer.join(5)
        flagger.join(5)
    data = session.info(c.dir)
    assert completed.is_set() and "pinned" not in data
    assert data["title"] == "after" and data["acp_mcp_names"] == ["local"]
    assert bool(data.get("archived")) == (field == "archived")


def change(c, value):
    commit = message(c, value)
    for name in ("a.txt", "b.txt"):
        (c.cwd / name).write_text(value)
    finish(c, commit)
    return commit


@pytest.mark.parametrize("action", ["undo", "revert-files"])
@pytest.mark.parametrize("new", ["checkpoint", "file", "missing-confirmation"])
def test_stale_file_confirmation_cannot_restore_a_new_version(project, action, new):
    c = conversation(project)
    change(c, "one")
    base = f"/api/sessions/{c.dir.name}"
    data = project.request(base + "/changes")[1]
    request = {"paths": ["a.txt"]}
    if new != "missing-confirmation":
        request.update(commit=data["commit"], to=data["to"])
    if new == "checkpoint":
        change(c, "two")
    elif new == "file":
        (c.cwd / "a.txt").write_text("my later changes")
    before, entries = contents(c.cwd), c.snaps.entries()
    status, response = project.request(base + "/" + action, request)
    assert (contents(c.cwd), c.snaps.entries()) == (before, entries)
    assert status == 409 and response["code"] == "stale_preview"


@pytest.mark.parametrize("later", ["a.txt", "b.txt"])
def test_force_is_bound_to_the_reviewed_conflicts_and_contents(project, later):
    c = conversation(project)
    change(c, "one")
    (c.cwd / "a.txt").write_text("manual")
    data = preview(project, c)
    assert [f["path"] for f in data["files"] if f["conflict"]] == ["a.txt"]
    (c.cwd / later).write_text("unreviewed changes")
    before, entries, messages = contents(c.cwd), c.snaps.entries(), c.messages()
    path = f"/api/sessions/{c.dir.name}/rewind"
    status, response = project.request(path, {"n": 0, "what": "both", "force": True,
                                              "review": data.get("review"), "version": data.get("version")})
    assert (contents(c.cwd), c.snaps.entries(), c.messages()) == (before, entries, messages)
    assert status == 409 and response["code"] == "stale_preview"


def test_conversation_rewind_requires_the_session_lock_and_current_message_version(project):
    c = conversation(project)
    change(c, "one")
    data = preview(project, c)
    request = {"n": 0, "what": "conversation", "version": data.get("version")}
    path = f"/api/sessions/{c.dir.name}/rewind"
    with Agent(c.dir)._session_lock():
        before = contents(c.dir)
        assert project.request(path, request)[0] == 409
        assert contents(c.dir) == before
    change(c, "two")
    before = contents(c.dir)
    assert project.request(path, request)[0] == 409
    assert contents(c.dir) == before


def test_conversation_version_survives_a_checkpoint_commit_being_recorded(project):
    c = conversation(project)
    c.save_messages([{"items": 0, "commit": None, "text": "hello", "time": 1.0}])
    before = session.conversation_version(c.dir)
    c.save_messages([{"items": 0, "commit": "abc1234", "text": "hello", "time": 1.0}])
    assert session.conversation_version(c.dir) == before
    c.save_messages([{"items": 0, "commit": "abc1234", "text": "changed", "time": 1.0}])
    assert session.conversation_version(c.dir) != before


def test_edit_waits_for_a_checkpoint_that_starts_while_it_waits(project, monkeypatch):
    c = conversation(project)
    first, second = threading.Event(), threading.Event()
    first.set()
    c._last_snap = first
    original = c._wait_snapshot

    def starts_new_checkpoint() -> None:
        original()
        c._last_snap = second

    monkeypatch.setattr(c, "_wait_snapshot", starts_new_checkpoint)
    entered = threading.Event()

    def edit() -> None:
        with c._edit():
            entered.set()

    worker = threading.Thread(target=edit, daemon=True)
    worker.start()
    try:
        assert not entered.wait(0.2)
    finally:
        second.set()
        worker.join(5)
    assert entered.is_set()


def test_same_workspace_blocks_selective_restore_and_new_turns_during_restore(project, monkeypatch):
    c, other = conversation(project), conversation(project)
    change(c, "one")
    base = f"/api/sessions/{c.dir.name}"
    data = project.request(base + "/changes")[1]
    request = {"paths": ["a.txt"], "commit": data["commit"], "to": data["to"]}
    other.busy = True
    try:
        assert project.request(base + "/revert-files", request)[0] == 409
        assert (c.cwd / "a.txt").read_text() == "one"
    finally:
        other.busy = False
    with other.agent._session_lock():
        assert project.request(base + "/revert-files", request)[0] == 409
    separate = Agent(session.create(None, interactive=True))
    original = c.snaps._remove

    def guarded(path):
        with pytest.raises(SessionBusy), other.agent._session_lock():
            pytest.fail("A turn started in the middle of a restore")
        with separate._session_lock():
            original(path)

    monkeypatch.setattr(c.snaps, "_remove", guarded)
    assert project.request(base + "/revert-files", request)[0] == 200
    assert not (c.cwd / "a.txt").exists() and (c.cwd / "b.txt").read_text() == "one"


def test_an_abandoned_checkpoint_does_not_claim_future_turns_in_another_session(project):
    old, current = conversation(project), conversation(project)
    with old.agent._session_lock():
        assert old.snaps.checkpoint("lost process")
        (old.cwd / "a.txt").write_text("unsaved work")
    change(current, "next")
    data = current.changes()
    result = project.request(f"/api/sessions/{current.dir.name}/undo",
                             {"commit": data["commit"], "to": data["to"]})
    assert result[0] == 200
    assert (current.cwd / "a.txt").read_text() == "unsaved work" and not (current.cwd / "b.txt").exists()
    assert old.snaps.entries() and not current.snaps.entries()


def test_a_writer_lost_during_a_concurrent_turn_still_prevents_ambiguous_undo(project):
    other, current = conversation(project), conversation(project)
    with other.agent._session_lock():
        assert other.snaps.checkpoint("running")
        change(current, "overlap")
    before = contents(current.cwd)
    data = current.changes()
    status, response = project.request(f"/api/sessions/{current.dir.name}/undo",
                                       {"commit": data["commit"], "to": data["to"]})
    assert status == 409 and "overlapped" in response["error"]
    assert contents(current.cwd) == before


def test_branches_keep_only_referenced_checkpoints_and_do_not_undo_parent_edits(project):
    c = conversation(project)
    project_root = c.cwd.parent
    tree = {"base": "main", "branch": "topic"}
    session.update_session_json(c.dir, project=str(project_root), worktree=tree)
    first, second = change(c, "one"), change(c, "two")
    for folder in (c.branch(0), session.fork(c.dir, messages=c.messages()[:1], rewind_users=1)):
        child = project.hub.controller(folder.name)
        assert [e["commit"] for e in child.snaps.entries()] == [first]
        assert [e["commit"] for e in child.messages()] == [first]
        assert [e["text"] for e in child.asked()] == ["one"]
        info = session.info(folder)
        assert info["project"] == str(project_root) and info["worktree"] == tree
        data = child.changes()
        request = {"commit": first, "to": data["to"]}
        assert project.request(f"/api/sessions/{folder.name}/undo", request)[0] == 409
        assert (c.cwd / "a.txt").read_text() == "two"
    assert [e["commit"] for e in c.snaps.entries()] == [first, second]


@pytest.mark.parametrize("lease", [host.session_lock_path, host.acp_lock_path])
def test_all_delete_routes_refuse_active_sessions(project, lease):
    c = conversation(project)
    trace = calltrace.trace_dir(c.dir)
    trace.mkdir(parents=True, exist_ok=True)
    (trace / "record").write_text("keep")
    notifications = []
    c.listeners.append(notifications.append)
    before = contents(c.dir)
    with host.FileLock(lease(c.dir)):
        assert project.request(f"/api/sessions/{c.dir.name}/delete", {})[0] == 409
        with pytest.raises(RuntimeError):
            session.trash(c.dir)
        assert cli.main(["sessions", "rm", c.dir.name, "-y"]) == 1
    assert contents(c.dir) == before and (trace / "record").read_text() == "keep"
    assert project.hub.controller(c.dir.name) is c and not c.closed
    assert not any(event["type"] == "deleted" for event in notifications)


def test_failed_session_move_keeps_controller_and_all_files(project, monkeypatch, isolated_home):
    c = conversation(project)
    change(c, "one")
    events = []
    c.listeners.append(events.append)
    before = contents(c.dir)
    rename = Path.rename

    def refuse(source, target):
        if source == c.dir:
            raise PermissionError("open file")
        return rename(source, target)

    monkeypatch.setattr(Path, "rename", refuse)
    assert project.request(f"/api/sessions/{c.dir.name}/delete", {})[0] == 409
    assert contents(c.dir) == before and not (isolated_home / "trash" / c.dir.name).exists()
    assert project.hub.controller(c.dir.name) is c and not c.closed
    assert not any(event["type"] == "deleted" for event in events)


def test_tui_force_rechecks_reviewed_content_and_never_rewinds_an_unfinished_turn(project, monkeypatch):
    c = conversation(project)
    change(c, "one")
    target = c.cwd / "a.txt"
    target.write_text("edited")
    output = io.StringIO()
    app = ui.Interactive(c.dir, c.cwd, console=Console(file=output, width=160))

    def answer(label, *_args, **_kwargs):
        if label.startswith("Overwrite"):
            target.write_text("edited again")
        return 1

    monkeypatch.setattr(app, "select", answer)
    app.undo()
    assert target.read_text() == "edited again" and "out of date" in output.getvalue()
    c.snaps.checkpoint("unfinished")
    target.write_text("another session")
    app.undo()
    assert target.read_text() == "another session" and len(c.snaps.entries()) == 2


def test_report_failure_does_not_lose_the_end_or_message_checkpoint(project, monkeypatch):
    from freehand.snapshots import SnapshotError
    from freehand.turns import Turn

    c = conversation(project)

    def broken(*args):
        raise SnapshotError("cannot generate diff")

    monkeypatch.setattr(c, "report_changes", broken)
    with Turn(c, "edit")(0, {"message_id": "one"}):
        c.agent.tools_gate.wait()
        c.agent.meta["tool_calls"] += 1
        (c.cwd / "edit.txt").write_text("edit")
    entry, = c.snaps.entries()
    assert entry["end"] and entry["commit"] == c.messages()[0]["commit"]
    (c.cwd / "later.txt").write_text("keep")
    assert c.snaps.undo(require_end=True)[1] == [("A", "edit.txt")]
    assert (c.cwd / "later.txt").read_text() == "keep"
