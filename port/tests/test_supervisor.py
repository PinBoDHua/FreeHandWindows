"""The supervisor panel's backend: live snapshot, chat with tools, automatic assessment, interventions."""
from __future__ import annotations

import json
import threading
import time

import pytest

from fakes import FakeResponses, call, say
from freehand import session, supervisor
from repl_driver import wait_until
import test_server


@pytest.fixture()
def client(tmp_path):
    c = test_server.Client(tmp_path)
    yield c
    c.close()


def make_session(client, tmp_path, srv, text="do the thing", wait=True):
    """A session created through the API against *srv*; its first message starts a turn."""
    session.save_setting("api_base", srv.url)
    session.set_trust(tmp_path, True)
    status, made = client.request("/api/sessions", {})
    assert status == 200
    sid = made["id"]
    assert client.request(f"/api/sessions/{sid}/message", {"text": text})[0] == 200
    if wait:
        wait_until(lambda: not client.hub.controller(sid).busy
                   and client.hub.controller(sid).agent.meta["model_calls"] >= 1, what="the session turn to end")
    return sid


def test_state_lists_sessions_without_calling_the_model(client, tmp_path):
    srv = FakeResponses([[say("Done.")]])
    try:
        sid = make_session(client, tmp_path, srv)
        made = len(srv.requests)
        status, state = client.request("/api/supervisor/state")
        assert status == 200 and state["rev"] >= 1 and not state.get("unchanged")
        assert state["prefs"]["auto"] is True and state["prefs"]["interval_s"] == 30.0
        assert state["prefs"]["mode"] == "confirm" and state["prefs"]["budget_usd"] == 0.0
        assert state["prefs"]["dnd"] is False and state["prefs"]["sound"] is True
        assert state["prefs"]["connection"] == "" and state["prefs"]["model"] == ""
        assert state["prefs"]["effort"] == "low"
        assert state["usage"]["turns"] == 0 and state["budget_blocked"] is False
        assert state["approvals"] == [] and state["session_modes"] == {}
        assert state["model"] == session.DEFAULT_MODEL
        row = next(s for s in state["sessions"] if s["id"] == sid)
        assert row["title"] == "do the thing" and row["busy"] is False
        assert row["status"] == "replied" and row["steps"] == 1
        assert row["watched"] is False and row["health"] == "" and row["questions"] == []
        assert state["alerts"] == [] and state["chat"] == [] and state["busy"] is None
        assert len(srv.requests) == made                       # reading the state never calls a model
        again = client.request(f"/api/supervisor/state?since={state['rev']}")[1]
        assert again == {"rev": state["rev"], "unchanged": True}
    finally:
        srv.close()


def test_chat_tool_loop_sets_a_watch_and_replies(client, tmp_path):
    srv = FakeResponses([[say("Done.")]])
    try:
        sid = make_session(client, tmp_path, srv, text="fix the login bug")
    finally:
        srv.close()
    sup_srv = FakeResponses([
        [call("watch_session", 1, session_id=sid, instruction="tell me when it finishes")],
        [say("好的，我盯着它，完成了告诉你。")],
    ])
    try:
        session.save_setting("api_base", sup_srv.url)
        client.request("/api/supervisor/state")            # the monitor starts
        status, sent = client.request("/api/supervisor/chat", {"text": "帮我盯着这个会话，完成了告诉我"})
        assert status == 200 and sent["ok"]

        def replied():
            chat = client.request("/api/supervisor/state")[1]["chat"]
            return any(m.get("role") == "assistant" for m in chat)
        wait_until(replied, what="the supervisor's reply")
        state = client.request("/api/supervisor/state")[1]
        assert state["chat"][0]["role"] == "user" and state["chat"][0]["text"] == "帮我盯着这个会话，完成了告诉我"
        assistant = next(m for m in state["chat"] if m["role"] == "assistant")
        assert assistant["text"] == "好的，我盯着它，完成了告诉你。"
        row = next(s for s in state["sessions"] if s["id"] == sid)
        assert row["watched"] is True and row["watch_instruction"] == "tell me when it finishes"
        assert state["busy"] is None

        assert len(sup_srv.requests) == 2
        first = sup_srv.requests[0]
        assert first["instructions"].startswith("You are the Supervisor")
        names = {t["name"] for t in first["tools"]}
        assert {"list_sessions", "read_session", "assess_session", "notify_user", "watch_session",
                "unwatch_session", "send_to_session", "interrupt_session", "answer_session_question"} <= names
        prompt = json.dumps(first["input"], ensure_ascii=False)
        assert "帮我盯着这个会话，完成了告诉我" in prompt and sid in prompt and "fix the login bug" in prompt
        second = json.dumps(sup_srv.requests[1]["input"], ensure_ascii=False)
        assert "watch_session" in second and "tell me when it finishes" in second
        saved = json.loads((session.sessions_dir().parent / "supervisor" / "state.json").read_text(encoding="utf-8"))
        assert saved["watches"][sid]["instruction"] == "tell me when it finishes"
        assert [m["role"] for m in saved["chat"]] == ["user", "assistant"]
    finally:
        sup_srv.close()


def test_signals_trigger_an_assessment_with_health_and_deduped_alerts(client, tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "DEBOUNCE_S", 0.05)
    monkeypatch.setattr(supervisor, "POLL_S", 0.05)
    sid_box = {}

    def slow_done(body):
        time.sleep(0.35)
        return [say("Second answer.")]

    def assess(body):
        sid = sid_box["sid"]
        return [call("assess_session", 1, session_id=sid, health="done", summary="已完成任务"),
                call("notify_user", 2, text="会话完成了", urgency="info", session_id=sid),
                call("notify_user", 3, text="会话完成了", urgency="info", session_id=sid)]

    srv = FakeResponses([[say("First answer.")], slow_done, assess, [say("会话已顺利完成。")]])
    try:
        sid = make_session(client, tmp_path, srv, text="first task")
        sid_box["sid"] = sid
        client.request("/api/supervisor/state")            # the monitor starts
        assert client.request("/api/supervisor/act", {"action": "prefs", "auto": False})[0] == 200
        assert client.request(f"/api/sessions/{sid}/message", {"text": "second task"}) == (200, {"result": "started"})
        wait_until(lambda: not client.hub.controller(sid).busy and len(srv.requests) == 2, what="the second turn")

        def saw_finish():
            signals = client.request("/api/supervisor/state")[1]["signals"]
            return any(s["kind"] == "turn_finished" and s["session_id"] == sid for s in signals)
        wait_until(saw_finish, what="the turn_finished signal")
        assert client.request("/api/supervisor/state")[1]["chat"] == []      # auto checks are off: nothing ran yet

        assert client.request("/api/supervisor/act", {"action": "prefs", "auto": True})[0] == 200

        def noted():
            return any(m.get("kind") == "assess" for m in client.request("/api/supervisor/state")[1]["chat"])
        wait_until(noted, what="the automatic assessment")
        state = client.request("/api/supervisor/state")[1]
        assert state["signals"] == []                                       # the assessment consumed them
        row = next(s for s in state["sessions"] if s["id"] == sid)
        assert row["health"] == "done" and row["health_summary"] == "已完成任务" and row["health_at"] > 0
        alerts = state["alerts"]
        assert len(alerts) == 1 and alerts[0]["text"] == "会话完成了" and alerts[0]["urgency"] == "info"
        assert alerts[0]["session_id"] == sid and alerts[0]["read"] is False and state["unread"] == 1
        assert state["chat"][-1]["kind"] == "assess" and state["chat"][-1]["text"] == "会话已顺利完成。"
        assert len(srv.requests) == 4
        assess_prompt = json.dumps(srv.requests[2]["input"], ensure_ascii=False)
        assert "turn_finished" in assess_prompt and "AUTOMATIC CHECK" in assess_prompt

        assert client.request("/api/supervisor/act", {"action": "ack", "all": True})[0] == 200
        state = client.request("/api/supervisor/state")[1]
        assert state["unread"] == 0 and state["alerts"][0]["read"] is True
    finally:
        srv.close()


def settle(c, timeout=5.0):
    """Wait until a finished turn's background checkpoint has let go of the session lock."""
    from freehand.runtime import host
    snap = c._last_snap
    if snap is not None:
        snap.wait(timeout)
    wait_until(lambda: not host.is_locked(host.session_lock_path(c.dir)), what="the session lock to be free")


def test_intervention_tools_answer_send_and_interrupt(client, tmp_path):
    from freehand.control import history
    gate = threading.Event()
    srv = FakeResponses([
        [call("request_user_input", 1, questions=[{"title": "Ship it?", "options": ["Yes", "No"]}], wait=True)],
        [say("Shipped.")],
        lambda body: (gate.wait(15), [say("first done")])[1],
        [say("second done")],
        [call("bash", 1, command="echo begun; sleep 30")],
    ])
    try:
        sid = make_session(client, tmp_path, srv, text="ship the feature", wait=False)
        c = client.hub.controller(sid)
        sup = client.hub.supervisor
        assert sup.act({"action": "modes", "mode": "auto"}) == {"ok": True}
        wait_until(lambda: c.state().get("questions"), what="the question")
        qid = c.state()["questions"][0]["id"]
        bad = json.loads(sup._tool("answer_session_question",
                                   {"session_id": sid, "question_id": qid, "answers": ["Yes", "No"]}))
        assert bad["ok"] is False and "1 part" in bad["error"]
        good = json.loads(sup._tool("answer_session_question", {"session_id": sid, "question_id": qid,
                                                                "answers": ["Yes"]}))
        assert good == {"ok": True, "executed": True}
        wait_until(lambda: not c.busy and any(e.get("text") == "Shipped." for e in history(c.dir)),
                   what="the turn after the answer")
        assert "Yes" in json.dumps(srv.requests[1]["input"], ensure_ascii=False)
        assert sup.state["actions"][-1]["kind"] == "answer" and c.state()["questions"] == []
        settle(c)

        assert client.request(f"/api/sessions/{sid}/message", {"text": "start a long task"})[0] == 200
        wait_until(lambda: c.busy, what="the long turn")
        sent = json.loads(sup._tool("send_to_session", {"session_id": sid, "text": "also do X", "mode": "queue"}))
        assert sent == {"ok": True, "executed": True, "result": "queued"}
        gate.set()
        wait_until(lambda: not c.busy and any(e.get("text") == "second done" for e in history(c.dir)),
                   what="both turns with the queued message")
        assert sup.state["actions"][-1]["kind"] == "send"
        assert any(e.get("type") == "user" and e.get("text") == "also do X" for e in history(c.dir))
        settle(c)

        settle(c)
        assert client.request(f"/api/sessions/{sid}/message", {"text": "sleep now"})[0] == 200
        wait_until(lambda: c.busy and (c.doing or {}).get("kind") == "command", what="the sleeping command")
        assert json.loads(sup._tool("interrupt_session", {"session_id": sid})) == {"ok": True, "executed": True}
        wait_until(lambda: not c.busy, what="the interrupted turn")
        assert sup.state["actions"][-1]["kind"] == "interrupt" and sup.state["actions"][-1]["result"] == "ok"
        missing = json.loads(sup._tool("send_to_session", {"session_id": "no-such-session", "text": "hi"}))
        assert missing["ok"] is False and "No such session" in missing["error"]
    finally:
        srv.close()


def test_scan_turns_changes_into_signals(client):
    sup = client.hub.supervisor
    sup.monitor_since = 1500.0

    def row(**fields):
        base = {"id": "s1", "title": "One", "busy": True, "status": "running", "since": 100.0, "steps": 1,
                "updated": 2000.0}
        base.update(fields)
        return supervisor._brief_from_row(base)

    sup._apply_scan({"s1": row()}, 1000.0)
    assert sup.signals == []                                   # the first look is the baseline
    sup._apply_scan({"s1": row(steps=2)}, 1005.0)
    assert sup.signals == []
    sup._apply_scan({"s1": row(steps=2)}, 1005.0 + supervisor.STALL_S + 1)
    assert [s["kind"] for s in sup.signals] == ["stalled"] and "no progress" in sup.signals[-1]["text"]

    waiting = row(steps=2)
    waiting["questions"] = [{"id": "q1", "wait": True,
                             "questions": [{"title": "Ship it?", "options": ["Yes", "No"]}]}]
    sup._apply_scan({"s1": waiting}, 2000.0)
    last = sup.signals[-1]
    assert last["kind"] == "needs_input" and "Ship it?" in last["text"] and "Yes / No" in last["text"]

    sup._apply_scan({"s1": row(busy=False, status="replied", summary="All done")}, 2005.0)
    last = sup.signals[-1]
    assert last["kind"] == "turn_finished" and "replied" in last["text"] and "All done" in last["text"]
    sup._apply_scan({"s1": row(busy=False, status="error", summary="boom")}, 2010.0)
    assert sup.signals[-1]["kind"] == "turn_error" and "boom" in sup.signals[-1]["text"]
    sup._apply_scan({}, 2015.0)                               # a deleted session is forgotten
    assert "s1" not in sup.prev and sup.live == {}

    # A turn shorter than a poll: the busy flag was never seen; meta.json's mtime and the outcome tell instead.
    sup.signals.clear()
    sup._apply_scan({"s2": row(id="s2", busy=False, status="interrupted", updated=10.0)}, 3000.0)
    assert sup.signals == []
    sup._apply_scan({"s2": row(id="s2", busy=False, status="replied", updated=1600.0, summary="Quick")}, 3001.5)
    last = sup.signals[-1]
    assert last["session_id"] == "s2" and last["kind"] == "turn_finished"
    assert "Quick" in last["text"] and "replied" in last["text"]
    sup._apply_scan({"s2": row(id="s2", busy=False, status="replied", updated=1600.0, summary="Quick")}, 3003.0)
    assert len(sup.signals) == 1                              # nothing moved: no repeat


def test_the_page_ships_the_supervisor_panel(client):
    headers, body = client.raw("/")
    page = body.decode("utf-8")
    assert 'id="supervisor"' in page and 'id="supervisor-view"' in page
    assert "/supervisor.js" in page and "/supervisor.css" in page
    headers, js = client.raw("/supervisor.js")
    assert "/api/supervisor/state" in js.decode("utf-8") and "/api/supervisor/chat" in js.decode("utf-8")
    headers, css = client.raw("/supervisor.css")
    assert "#supervisor-view" in css.decode("utf-8")


def test_permission_modes_gate_actions(client, tmp_path):
    from freehand.control import history
    srv = FakeResponses([[say("First answer.")], [say("Second answer.")], [say("Third answer.")]])
    try:
        sid = make_session(client, tmp_path, srv, text="start")
        c = client.hub.controller(sid)
        sup = client.hub.supervisor
        assert sup.mode_for(sid) == "confirm"                       # the default mode asks the person first

        asked = json.loads(sup._tool("send_to_session", {"session_id": sid, "text": "hello"}))
        assert asked["ok"] is True and asked["executed"] is False and asked["pending_confirmation"] is True
        pending = client.request("/api/supervisor/state")[1]["approvals"]
        assert len(pending) == 1 and pending[0]["kind"] == "send" and "hello" in pending[0]["summary"]
        assert not c.busy and len(srv.requests) == 1               # nothing ran while it waited
        assert sup.act({"action": "deny", "id": pending[0]["id"]}) == {"ok": True, "status": "denied"}
        assert client.request("/api/supervisor/state")[1]["approvals"] == [] and not c.busy

        again = json.loads(sup._tool("send_to_session", {"session_id": sid, "text": "run now"}))
        assert again["pending_confirmation"] is True
        ap_id = client.request("/api/supervisor/state")[1]["approvals"][0]["id"]
        decided = sup.act({"action": "approve", "id": ap_id})
        assert decided["ok"] is True and decided["status"] == "done" and decided["result"] == "ok"
        wait_until(lambda: not c.busy and any(e.get("text") == "Second answer." for e in history(c.dir)),
                   what="the approved message's turn")
        assert sup.state["approvals"][-1]["status"] == "done"

        assert sup.act({"action": "modes", "mode": "readonly"}) == {"ok": True}
        refused = json.loads(sup._tool("send_to_session", {"session_id": sid, "text": "nope"}))
        assert refused["ok"] is False and refused["blocked"] == "read-only"
        assert client.request("/api/supervisor/state")[1]["approvals"] == []

        # a per-session override wins over the global mode
        assert sup.act({"action": "modes", "session_id": sid, "session_mode": "auto"}) == {"ok": True}
        assert sup.mode_for(sid) == "auto"
        ran = json.loads(sup._tool("send_to_session", {"session_id": sid, "text": "auto run"}))
        assert ran == {"ok": True, "executed": True, "result": "started"}
        wait_until(lambda: not c.busy and any(e.get("text") == "Third answer." for e in history(c.dir)),
                   what="the automatic message's turn")
        assert client.request("/api/supervisor/state")[1]["session_modes"] == {sid: "auto"}
        assert sup.act({"action": "modes", "session_id": sid, "session_mode": ""}) == {"ok": True}
        assert sup.mode_for(sid) == "readonly"
    finally:
        srv.close()


def test_look_snooze_usage_budget_and_prefs(client, tmp_path):
    sid_box = {}

    def look_reply(body):
        sid = sid_box["sid"]
        return [call("assess_session", 1, session_id=sid, health="working", summary="正在处理任务"),
                call("notify_user", 2, text="会话需要你看一眼", urgency="attention", session_id=sid)]

    srv = FakeResponses([[say("First answer.")], look_reply, [say("看过了，正在正常处理。")]])
    try:
        sid = make_session(client, tmp_path, srv, text="do it")
        sid_box["sid"] = sid
        sup = client.hub.supervisor
        client.request("/api/supervisor/state")                   # the monitor starts
        assert client.request("/api/supervisor/act", {"action": "look", "session_id": sid})[0] == 200

        def looked():
            chat = client.request("/api/supervisor/state")[1]["chat"]
            return any(m.get("kind") == "assess" and m.get("reason") == "look" for m in chat)
        wait_until(looked, what="the look check")
        state = client.request("/api/supervisor/state")[1]
        row = next(s for s in state["sessions"] if s["id"] == sid)
        assert row["health"] == "working" and row["health_summary"] == "正在处理任务"
        assert state["chat"][-1]["reason"] == "look" and state["chat"][-1]["session_id"] == sid
        assert len(state["alerts"]) == 1 and state["unread"] == 1
        assert state["usage"]["turns"] == 1 and state["usage"]["input_tokens"] > 0
        assert state["budget_blocked"] is False
        alert = state["alerts"][0]
        assert sup.act({"action": "snooze", "id": alert["id"], "minutes": 5})["ok"] is True
        state = client.request("/api/supervisor/state")[1]
        assert state["unread"] == 0 and state["alerts"][0]["snoozed_until"] > time.time() + 60

        # A spent daily budget pauses the automatic checks (manual checks still run).
        today = time.strftime("%Y-%m-%d")
        with sup.lock:
            sup.state["usage"]["by_day"].setdefault(today, {})["cost_usd"] = 5.0
        sup.act({"action": "prefs", "budget_usd": 1.0})
        state = client.request("/api/supervisor/state")[1]
        assert state["budget_blocked"] is True and state["prefs"]["budget_usd"] == 1.0
        made = len(srv.requests)
        sup._run_assess("periodic")
        assert len(srv.requests) == made                            # no model call while over budget
        sup.act({"action": "prefs", "budget_usd": 0})
        assert client.request("/api/supervisor/state")[1]["budget_blocked"] is False

        sup.act({"action": "prefs", "effort": "high", "dnd": True, "sound": False, "model": "x-model"})
        state = client.request("/api/supervisor/state")[1]
        assert state["prefs"]["effort"] == "high" and state["prefs"]["dnd"] is True
        assert state["prefs"]["sound"] is False and state["model"] == "x-model"
        sup.act({"action": "prefs", "effort": "low", "dnd": False, "sound": True, "model": ""})
        assert client.request("/api/supervisor/state")[1]["model"] == session.DEFAULT_MODEL
    finally:
        srv.close()


def test_live_events_dedupe_turn_ends_and_overlaps(client):
    sup = client.hub.supervisor
    sup.started = True
    sup.monitor_since = 500.0

    def row(**fields):
        base = {"id": "s1", "title": "A", "busy": True, "status": "running", "since": 100.0, "steps": 1,
                "updated": 2000.0}
        base.update(fields)
        return supervisor._brief_from_row(base)

    sup._apply_scan({"s1": row()}, 1000.0)
    assert sup.signals == []
    sup._on_event("s1", {"type": "tool_start", "name": "bash", "args": {"command": "npm test"}})
    sup._on_event("s1", {"type": "tool_end", "name": "bash", "ok": True, "output": "ok\nexit 0"})
    assert [a["type"] for a in sup.activity["s1"]] == ["tool_start", "tool_end"]
    assert "npm test" in sup.activity["s1"][0]["text"]
    sup._on_event("s1", {"type": "changes", "files": [{"path": "a.py"}, {"path": "sub/b.py"}]})
    assert sup.last_changes["s1"]["files"] == ["a.py", "sub/b.py"]
    sup._on_event("s1", {"type": "turn_end", "status": "replied", "summary": "all done"})
    ends = [s for s in sup.signals if s["kind"] == "turn_finished"]
    assert len(ends) == 1 and "all done" in ends[0]["text"]
    sup._apply_scan({"s1": row(busy=False, status="replied", updated=3000.0)}, 1005.0)
    assert len([s for s in sup.signals if s["kind"] in ("turn_finished", "turn_error")]) == 1   # no repeat
    brief = next(b for b in sup._briefs(include_archived=True) if b["id"] == "s1")
    assert brief["files"] == ["a.py", "sub/b.py"] and brief["activity"][-1]["type"] == "turn_end"

    # two busy sessions in the same folder raise one overlap signal, not one per scan
    a, b = row(id="a", title="A", steps=2), row(id="b", title="B", steps=3)
    a["project_path"] = b["project_path"] = "D:/Work/Proj"
    sup.signals.clear()
    sup._apply_scan({"a": a, "b": b}, 1010.0)
    overlaps = [s for s in sup.signals if s["kind"] == "overlap"]
    assert len(overlaps) == 1 and "same folder" in overlaps[0]["text"] and "A (a, step 2)" in overlaps[0]["text"]
    sup._apply_scan({"a": a, "b": b}, 1012.0)
    assert len([s for s in sup.signals if s["kind"] == "overlap"]) == 1
    # both changed the same file (different folders): another overlap signal
    x, y = row(id="x", title="X"), row(id="y", title="Y")
    x["project_path"], y["project_path"] = "D:/One", "D:/Two"
    x["files"], y["files"] = ["src/app.py", "README.md"], ["src/App.py"]
    sup._apply_scan({"x": x, "y": y}, 1014.0)
    overlaps = [s for s in sup.signals if s["kind"] == "overlap"]
    assert len(overlaps) == 2 and "both changed: src/app.py" in overlaps[-1]["text"]


def test_supervisor_config_follows_prefs_connection_and_model(client, tmp_path):
    srv = FakeResponses([[say("Done.")]])
    try:
        session.save_setting("api_base", srv.url)
        sup = client.hub.supervisor
        active = sup._config("/tmp/x")
        assert active["model"] == session.DEFAULT_MODEL and active["api_base"] == srv.url
        with session.edit_settings() as settings:
            settings["connections"] = {
                "other": {"name": "Other", "config": {"provider": "openai-chat", "model": "m-other",
                                                      "api_base": "http://127.0.0.1:9/v1", "auth": "api_key",
                                                      "api_key_env": "OTHER_KEY"}}}
        sup.act({"action": "prefs", "connection": "other", "model": "m-other", "effort": "high"})
        chosen = sup._config("/tmp/x")
        assert chosen["model"] == "m-other" and chosen["api_base"] == "http://127.0.0.1:9/v1"
        assert chosen["provider"] == "openai-chat" and chosen["api_key_env"] == "OTHER_KEY"
        assert chosen["reasoning_effort"] in ("low", "medium", "high")
        sup.act({"action": "prefs", "connection": "", "model": ""})
        back = sup._config("/tmp/x")
        assert back["model"] == session.DEFAULT_MODEL and back["api_base"] == srv.url
    finally:
        srv.close()
