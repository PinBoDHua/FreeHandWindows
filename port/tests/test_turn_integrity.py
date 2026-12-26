"""Check the files and model inputs left by interrupted or rejected turns."""
import base64
import json
import threading

import pytest

from fakes import FakeResponses, say
from freehand import control, export, session
from freehand.runtime.agent import Agent, Cancelled, ModelError, image_part
from test_anthropic_images import PNG                  # a complete image: captured snapshots are validated


@pytest.fixture
def replies(tmp_path):
    srv = FakeResponses([[say("ok")]] * 4)
    try:
        session.save_setting("api_base", srv.url)
        yield srv
    finally:
        srv.close()


@pytest.mark.parametrize("reason", ["busy", "cancelled"])
def test_unaccepted_picture_cannot_displace_the_next_picture(tmp_path, replies, reason):
    d = session.create(tmp_path, interactive=True)
    c = control.Controller(d, tmp_path)
    if reason == "busy":
        with Agent(d)._session_lock():
            c.work("first", [("a.png", PNG + b"first")])
    else:
        c.agent.cancel()
        c.work("first", [("a.png", PNG + b"first")])
    c._wait_snapshot()
    assert not c.messages() and not c.snaps.entries()
    assert not export.stored_images(d)
    assert c.fresh
    c.work("second", [("b.png", PNG + b"second")])
    reopened = control.Controller(d, tmp_path)
    assert len(reopened.messages()) == 1
    user, = [e for e in export.journal(d) if e["kind"] == "user"]
    record, = reopened.messages()
    assert user["message_id"] == record["id"]
    assert user["pictures"] == record["pictures"]
    picture, = [e for e in control.history(d) if e["type"] == "user"][0]["pictures"]
    assert (d / "images" / picture).read_bytes() == PNG + b"second"
    assert len(replies.requests) == 1
    assert base64.b64encode(PNG + b"second").decode() in json.dumps(replies.requests[0])


def test_removed_picture_does_not_shift_other_history(tmp_path, replies):
    d = session.create(tmp_path, interactive=True)
    c = control.Controller(d, tmp_path)
    for text in ("one", "two"):
        c.work(text, [("x.png", PNG + text.encode())])
    export.stored_images(d)[0].unlink()
    first, second = [e for e in export.timeline(d, with_pictures=True) if e["kind"] == "user"]
    assert not first["pictures"]
    assert second["pictures"][0].read_bytes() == PNG + b"two"


@pytest.mark.parametrize("mode", ["steer", "queue"])
def test_failed_turn_returns_text_and_image_once_before_idle(tmp_path, monkeypatch, replies, mode):
    d = session.create(tmp_path, interactive=True)
    c = control.Controller(d, tmp_path)
    events = []
    c.listeners.append(events.append)
    call = c.agent.call_model

    def failed():
        assert c.send("later", [("file.png", PNG + b"pending")], mode=mode) == "queued"
        raise ModelError(400, "invalid request")

    monkeypatch.setattr(c.agent, "call_model", failed)
    c.busy = True
    c.work("start", [])
    assert not c.agent.take_pending()
    returned, = [e for e in events if e["type"] == "returned"]
    assert returned["texts"] == ["later"]
    assert base64.b64decode(returned["images"][0]["data"]) == PNG + b"pending"
    assert events[-1]["type"] == "idle" and not c.waiting
    monkeypatch.setattr(c.agent, "call_model", call)
    c.work("another task", [])
    assert "later" not in [part.get("text") for item in replies.requests[-1]["input"]
                           for part in item.get("content", [])]
    assert "later" not in [e.get("text") for e in export.journal(d)]


def test_rejected_history_edit_keeps_current_input_and_steering(tmp_path, monkeypatch, replies):
    d = session.create(tmp_path, interactive=True)
    agent = Agent(d)
    agent.start()
    assert agent.submit("previous") == ("replied", "ok")
    (d / "transcript.json").write_text(json.dumps({"items": [{"role": "bad"}]}))
    call = agent.call_model
    seen = []

    def reject_edit():
        seen.append(json.dumps(agent.items))
        if len(seen) == 1:
            raise ModelError(400, "bad role")
        return call()

    monkeypatch.setattr(agent, "call_model", reject_edit)
    agent.queue_message("follow-up", [image_part(PNG + b"follow")])
    assert agent.submit("new task", [image_part(PNG + b"task")]) == ("replied", "ok")
    assert len(seen) == 2
    accepted = json.dumps(replies.requests[-1]["input"])
    for value in ("new task", "follow-up", *(base64.b64encode(PNG + b).decode() for b in (b"task", b"follow"))):
        assert accepted.count(value) == 1
    assert '"bad"' not in accepted and "previous" in accepted


@pytest.mark.parametrize("slow", [False, True])
def test_stop_before_tools_leaves_no_open_checkpoint(tmp_path, replies, monkeypatch, slow):
    c = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
    release = threading.Event()
    checkpoint = c.snaps.checkpoint

    def capture(label):
        if slow:
            assert release.wait(5)
        return checkpoint(label)

    def stop():
        if not slow:
            assert c._last_snap.wait(5)
        raise Cancelled()

    monkeypatch.setattr(c.snaps, "checkpoint", capture)
    monkeypatch.setattr(c.agent, "call_model", stop)
    worker = threading.Thread(target=c.work, args=("accepted", []))
    worker.start()
    try:
        worker.join(2)
        assert not worker.is_alive()
    finally:
        release.set()
    assert c._last_snap.wait(5)
    assert len(c.messages()) == 1 and not c.messages()[0]["commit"]
    assert not c.snaps.entries()
    other = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
    other.work("next", [])
    other._wait_snapshot()
    assert other.snaps.preview_restore_to(other.messages()[0]["commit"]) == []


def test_a_finished_text_reply_records_its_checkpoint_under_the_session_lock(tmp_path, replies, monkeypatch):
    c = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
    started, release = threading.Event(), threading.Event()
    checkpoint = c.snaps.checkpoint

    def slow(label):
        started.set()
        assert release.wait(5)
        return checkpoint(label)

    monkeypatch.setattr(c.snaps, "checkpoint", slow)
    c.send("First question")
    assert started.wait(5)
    c.worker.join(5)
    assert not c.busy and not c._last_snap.is_set()
    other = Agent(c.dir)
    with other._session_lock():
        release.set()
        assert not c._last_snap.wait(0.3)
        assert c.messages()[0]["commit"] is None
    assert c._last_snap.wait(5)
    entry, = c.snaps.entries()
    assert c.messages()[0]["commit"] == entry["commit"] and entry["end"] == entry["commit"]


def test_reopening_during_an_unconfirmed_edit_keeps_the_task_and_delivered_steering(tmp_path, replies, monkeypatch):
    d = session.create(tmp_path, interactive=True)
    old = Agent(d)
    old.start()
    old.submit("original")
    (d / "transcript.json").write_text(json.dumps({"items": [{"role": "bad"}]}))

    def offline():
        raise ModelError(503, "offline")

    monkeypatch.setattr(old, "call_model", offline)
    old.queue_message("remember this", [image_part(PNG + b"late")])
    assert old.submit("still needed")[0] == "error"
    agent = Agent(d)
    agent.start()
    call = agent.call_model

    def reject():
        monkeypatch.setattr(agent, "call_model", call)
        raise ModelError(400, "bad role")

    monkeypatch.setattr(agent, "call_model", reject)
    assert agent.submit("retry now") == ("replied", "ok")
    accepted = json.dumps(replies.requests[-1]["input"])
    for part in ("original", "still needed", "remember this", base64.b64encode(PNG + b"late").decode(), "retry now"):
        assert accepted.count(part) == 1
    assert '"bad"' not in accepted


def test_real_time_journal_and_checkpoint_share_the_submission_id(tmp_path, replies):
    c = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
    events = []
    c.listeners.append(events.append)
    c.send("look", [("x.png", PNG + b"photo")], message_id="window-a")
    c.worker.join(5)
    live, = [event for event in events if event["type"] == "user"]
    row, = c.messages()
    assert live["message_id"] == row["id"] == "window-a"
    assert live["pictures"] == row["pictures"] and live["pictures"]
    saved, = [event for event in control.history(c.dir) if event["type"] == "user"]
    assert saved["message_id"] == live["message_id"]


def test_missing_last_attachment_does_not_alias_a_future_message(tmp_path, replies):
    d = session.create(tmp_path, interactive=True)
    c = control.Controller(d, tmp_path)
    c.work("first", [("x.png", PNG + b"one")])
    export.stored_images(d)[0].unlink()
    control.Controller(d, tmp_path).work("second", [("y.png", PNG + b"two")])
    first, second = [e for e in export.timeline(d, with_pictures=True) if e["kind"] == "user"]
    assert not first["pictures"]
    assert second["pictures"][0].read_bytes() == PNG + b"two"


@pytest.mark.parametrize("mode", ["queue", "steer"])
def test_cancel_between_turns_returns_followup_instead_of_echoing_it(tmp_path, replies, monkeypatch, mode):
    c = control.Controller(session.create(tmp_path, interactive=True), tmp_path)
    events = []
    c.listeners.append(events.append)
    c.busy = True

    def cancel_after_reply(interactive):
        c.send("later", [("a.png", PNG + b"later")], mode=mode)
        c.agent.cancel()
        return "replied", "ok"

    monkeypatch.setattr(c.agent, "run_turn", cancel_after_reply)
    c.work("start", [])
    assert [e["text"] for e in events if e["type"] == "user"] == ["start"]
    stopped, = [e for e in events if e.get("status") == "interrupted"]
    assert stopped["give_back"] == ["later"]
    assert base64.b64decode(stopped["returned_images"][0]["data"]) == PNG + b"later"
    assert not c.agent.take_pending() and not c.waiting and not c.busy
