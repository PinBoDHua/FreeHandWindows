"""Studio phase 3: priorities and dependencies, task timeline, lead task tools, recovery and worker reset."""
from __future__ import annotations

import json
import re
import threading
import time

import pytest

from fakes import FakeResponses, call, say
from freehand import session, studio
from repl_driver import wait_until
import test_server


@pytest.fixture()
def client(tmp_path):
    c = test_server.Client(tmp_path)
    yield c
    c.close()


def state_of(client):
    return client.request("/api/studio/state")[1]


def request_text(body):
    parts = []
    for item in body.get("input") or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(part["text"])
        elif isinstance(item.get("text"), str):
            parts.append(item["text"])
    return "\n".join(parts)


def router(replies, review_summaries=None, on_worker=None):
    """A FakeResponses entry that answers by the kind of request, so concurrent tasks may arrive in any order."""
    worker_seen, review_seen = {}, {}

    def route(body):
        text = request_text(body)
        instructions = str(body.get("instructions") or "")
        if "decide whether the task is done" in instructions:
            match = re.search(r"The task to review\s*- (T\d+)", text)
            tid = match.group(1) if match else "?"
            review_seen[tid] = review_seen.get(tid, 0) + 1
            if review_seen[tid] == 1:
                summary = (review_summaries or {}).get(tid, f"{tid} ok")
                return [call("accept_task", 1, task_id=tid, summary=summary), say(f"{tid} accepted.")]
            return [say(f"{tid} review finished.")]
        found = re.findall(r"\[工作室任务 (T\d+)\]", text)
        if found:
            tid = found[-1]
            worker_seen[tid] = worker_seen.get(tid, 0) + 1
            if on_worker:
                on_worker(tid, text, worker_seen[tid])
            return [say(replies.get(tid, f"{tid} done."))]
        return [say("unexpected request")]

    return route, worker_seen, review_seen


def test_priority_dependencies_dependency_handoff_and_timeline(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    gate = threading.Event()
    bodies = {}

    def on_worker(tid, text, seen):
        bodies[tid] = text
        if tid == "T2" and seen == 1:
            gate.wait(20)

    route, _, _ = router({"T1": "Low task done.", "T2": "High task done.", "T3": "After-high task done."},
                         on_worker=on_worker)
    srv = FakeResponses([route] * 16)     # three worker turns and their two-step reviews
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": True, "concurrency": 1,
                        "groups": [{"name": "work-group-1", "workers": 1}]})["ok"] is True
        plan = json.loads(sup._tool_propose({
            "tasks": [
                {"title": "Low task", "priority": "low"},
                {"title": "High task", "priority": "high", "detail": "do the hard part"},
                {"title": "After high", "after": [1], "detail": "continue from the high task"},
            ],
            "note": "ordered plan",
        }))
        assert plan["ok"] is True and plan["pending_approval"]
        assert client.request("/api/studio/act", {"action": "approve", "id": plan["pending_approval"]})[0] == 200

        def blocked():
            tasks = {t["id"]: t for t in state_of(client)["tasks"]}
            return (tasks.get("T2", {}).get("status") == "doing"
                    and tasks.get("T3", {}).get("blocked_by") == ["T2"])

        wait_until(blocked, what="T3 blocked by T2 while T2 runs")
        state = state_of(client)
        tasks = {t["id"]: t for t in state["tasks"]}
        assert tasks["T1"]["priority"] == "low" and tasks["T2"]["priority"] == "high"
        assert tasks["T3"]["priority"] == "normal" and tasks["T3"]["depends_on"] == ["T2"]
        assert tasks["T3"]["blocked_by"] == ["T2"] and tasks["T1"]["blocked_by"] == []
        assert state["iteration"]["blocked"] == 1
        gate.set()

        def done():
            current = state_of(client)["tasks"]
            return len(current) == 3 and all(t["status"] == "done" for t in current)

        wait_until(done, what="all three tasks done")
        state = state_of(client)
        tasks = {t["id"]: t for t in state["tasks"]}
        assert tasks["T2"]["started"] < tasks["T3"]["started"] < tasks["T1"]["started"]
        assert tasks["T2"]["worker"] == tasks["T3"]["worker"] == tasks["T1"]["worker"] == "worker-1-1"
        dispatches = [a["task_id"] for a in state["activity"] if a["kind"] == "dispatched"]
        assert dispatches == ["T2", "T3", "T1"], dispatches
        # the dependent task's prompt carries the finished dependency's summary and detail
        assert "前置任务" in bodies["T3"] and "T2 ok" in bodies["T3"]
        assert "continue from the high task" in bodies["T3"]
        kinds = [e["kind"] for e in tasks["T2"]["events"]]
        for kind in ("created", "dispatched", "turn_finished", "accepted"):
            assert kind in kinds, kinds
        assert [e["kind"] for e in tasks["T3"]["events"]][-1] == "accepted"
        assert tasks["T2"]["review_pending"] is False and tasks["T3"]["review_pending"] is False
        wait_until(lambda: len(srv.requests) == 9, what="all model turns finished")
        assert len(srv.requests) == 9
    finally:
        gate.set()
        srv.close()


def test_lead_task_tools_edit_dependencies_cycle_delete_and_stop_guard(client):
    sup = client.hub.studio
    assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1,
                    "groups": [{"name": "work-group-1", "workers": 1}]})["ok"] is True
    plan = json.loads(sup._tool_propose({"tasks": [{"title": "Base"}, {"title": "Follow"}]}))
    assert plan["ok"] is True and plan["created"] == ["T1", "T2"]
    t1, t2 = plan["created"]

    updated = json.loads(sup._tool("chat", "update_task", {
        "task_id": t2, "title": "Follow v2", "priority": "high", "depends_on": [t1]}))
    assert updated["ok"] is True
    task2 = next(t for t in sup.state["tasks"] if t["id"] == t2)
    assert task2["title"] == "Follow v2" and task2["priority"] == "high"
    assert task2["depends_on"] == [t1] and task2["events"][-1]["kind"] == "edited"
    assert any(a["actor"] == "lead" and a["kind"] == "edited" for a in sup.state["activity"])

    cycle = json.loads(sup._tool("chat", "update_task", {"task_id": t1, "depends_on": [t2]}))
    assert cycle["ok"] is False and "cycle" in cycle["error"]
    itself = json.loads(sup._tool("chat", "update_task", {"task_id": t1, "depends_on": [t1]}))
    assert itself["ok"] is False and "itself" in itself["error"]
    missing = json.loads(sup._tool("chat", "update_task", {"task_id": t1, "depends_on": ["T99"]}))
    assert missing["ok"] is False and "no such task" in missing["error"]
    assert next(t for t in sup.state["tasks"] if t["id"] == t1)["depends_on"] == []

    deleted = json.loads(sup._tool("chat", "delete_task", {"task_id": t1}))
    assert deleted["ok"] is True
    task2 = next(t for t in sup.state["tasks"] if t["id"] == t2)
    assert task2["depends_on"] == []
    assert any(e["kind"] == "unblocked" for e in task2["events"])
    assert any(a["kind"] == "deleted" and "解除" in a["text"] for a in sup.state["activity"])

    stop = json.loads(sup._tool("chat", "stop_task", {"task_id": t2}))
    assert stop["ok"] is False and "not running" in stop["error"]
    assert sup.done_task(t2)["ok"] is True
    retried = json.loads(sup._tool("chat", "retry_task", {"task_id": t2}))
    assert retried["ok"] is True
    task2 = next(t for t in sup.state["tasks"] if t["id"] == t2)
    assert task2["status"] == "todo" and task2["events"][-1]["kind"] == "retry"


def stored_task(tid, status, **extra):
    now = time.time()
    task = {
        "id": tid, "seq": int(tid[1:]), "title": f"Task {tid}", "detail": "", "status": status,
        "assignee": "", "worker": "", "session": "", "created": now, "started": 0.0, "finished": 0.0,
        "turn_open": False, "dispatched_at": 0.0, "result": "", "review_note": "", "turn_status": "",
        "iteration": "iter-1", "iteration_name": "迭代 1", "priority": "normal", "depends_on": [],
        "review_pending": False, "events": [],
    }
    task.update(extra)
    return task


def close_studio(client):
    try:
        client.hub.studio.close()
    except Exception:  # noqa: BLE001
        pass


def test_restart_recovers_pending_review_and_expires_stale_approvals(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [call("accept_task", 1, task_id="T1", summary="recovered ok"), say("完成")],
        [say("T1 完成。")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        now = time.time()
        with sup.lock:
            sup.state["tasks"] = [stored_task("T1", "review", worker="worker-1-1", result="worker says hi",
                                              review_pending=True, started=now, finished_turn=now)]
            sup.state["approvals"] = [
                {"id": "ap-1", "at": now - studio.APPROVAL_TTL_S - 10, "kind": "plan",
                 "tasks": [{"title": "stale"}], "note": "", "status": "pending"},
                {"id": "ap-2", "at": now, "kind": "plan", "tasks": [{"title": "fresh"}],
                 "note": "", "status": "pending"},
            ]
            sup._save()
        sup.close()
        fresh = studio.Studio(client.hub)
        client.hub.studio = fresh
        fresh.ensure_started()
        wait_until(lambda: state_of(client)["tasks"][0]["status"] == "done", what="recovered review accepted")
        state = state_of(client)
        assert state["tasks"][0]["review_note"] == "recovered ok"
        assert "accepted" in [e["kind"] for e in state["tasks"][0]["events"]]
        wait_until(lambda: len(srv.requests) == 2, what="the review's closing turn")
        assert len(srv.requests) == 2
        assert [a["id"] for a in state["approvals"]] == ["ap-2"]
        expired = [a for a in state["decided_approvals"] if a["id"] == "ap-1"]
        assert expired and expired[0]["status"] == "expired"
        kinds = [a["kind"] for a in state["activity"]]
        assert "expired" in kinds and "accepted" in kinds
        assert client.request("/api/studio/act", {"action": "approve", "id": "ap-1"})[1]["status"] == "expired"
    finally:
        close_studio(client)
        srv.close()


def test_restart_requeues_a_task_whose_worker_session_is_gone(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [say("T1 finished after recovery.")],
        [call("accept_task", 1, task_id="T1", summary="done after recovery"), say("完成")],
        [say("ok")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        now = time.time()
        with sup.lock:
            sup.state["settings"].update({"plan_approval": False, "concurrency": 1,
                                          "groups": [{"name": "work-group-1", "workers": 1}]})
            sup.state["tasks"] = [stored_task("T1", "doing", worker="worker-1-1", session="missing-session",
                                              turn_open=True, started=now - 100, dispatched_at=now - 100)]
            sup.state["workers"] = {"worker-1-1": {"session": "missing-session", "workspace": str(tmp_path)}}
            sup._save()
        sup.close()
        fresh = studio.Studio(client.hub)
        client.hub.studio = fresh
        fresh.ensure_started()
        wait_until(lambda: state_of(client)["tasks"][0]["status"] == "done", what="T1 redone after recovery")
        state = state_of(client)
        task = state["tasks"][0]
        assert task["session"] and task["session"] != "missing-session"
        assert task["worker"] == "worker-1-1" and task["review_note"] == "done after recovery"
        kinds = [a["kind"] for a in state["activity"]]
        assert "recovered" in kinds and "dispatched" in kinds
        assert "recovered" in [e["kind"] for e in task["events"]]
        wait_until(lambda: len(srv.requests) == 3, what="the recovered task's closing turn")
        assert len(srv.requests) == 3
    finally:
        close_studio(client)
        srv.close()


def test_reset_worker_starts_a_fresh_session_on_the_next_task(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    route, _, _ = router({"T1": "First task done.", "T2": "Second task done."},
                         review_summaries={"T1": "first ok", "T2": "second ok"})
    srv = FakeResponses([route] * 12)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1,
                        "groups": [{"name": "work-group-1", "workers": 1}]})["ok"] is True
        assert client.request("/api/studio/act", {"action": "add_task", "title": "First"})[0] == 200
        wait_until(lambda: state_of(client)["tasks"][0]["status"] == "done", what="T1 done")
        sid1 = state_of(client)["tasks"][0]["session"]
        assert sid1
        reset = client.request("/api/studio/act", {"action": "reset_worker", "worker_id": "worker-1-1"})[1]
        assert reset["ok"] is True and reset["session"] == sid1
        wait_until(lambda: state_of(client)["team"]["workers"][0]["session"] == "", what="worker session cleared")
        assert client.request("/api/studio/act", {"action": "add_task", "title": "Second"})[0] == 200

        def done():
            tasks = state_of(client)["tasks"]
            return len(tasks) == 2 and all(t["status"] == "done" for t in tasks)

        wait_until(done, what="T2 done")
        state = state_of(client)
        second = next(t for t in state["tasks"] if t["id"] == "T2")
        assert second["worker"] == "worker-1-1" and second["session"] and second["session"] != sid1
        wait_until(lambda: state_of(client)["team"]["workers"][0]["session"] == second["session"],
                   what="the fresh worker session goes live")
        assert any(a["kind"] == "reset_worker" for a in state["activity"])
        wait_until(lambda: len(srv.requests) == 6, what="all model turns finished")
        assert len(srv.requests) == 6
    finally:
        close_studio(client)
        srv.close()


def test_propose_rejects_non_integer_after_index(client):
    sup = client.hub.studio
    for bad in (True, 1.9, "1"):
        with pytest.raises(ValueError, match="after contains a non-integer"):
            sup._tool_propose({"tasks": [{"title": "A"}, {"title": "B", "after": [bad]}]})
    assert sup.act({"action": "prefs", "plan_approval": False})["ok"] is True
    ok = json.loads(sup._tool_propose({"tasks": [{"title": "A"}, {"title": "B", "after": [0]}]}))
    assert ok["ok"] is True and ok["created"] == ["T1", "T2"]


def test_pinned_worker_is_not_bypassed_while_busy(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    gate = threading.Event()

    def on_worker(tid, text, seen):
        if tid == "T1":
            gate.wait(20)

    route, _, _ = router({"T1": "T1 done.", "T2": "T2 done."}, on_worker=on_worker)
    srv = FakeResponses([route] * 16)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 2,
                        "groups": [{"name": "work-group-1", "workers": 1},
                                   {"name": "work-group-2", "workers": 1}]})["ok"] is True
        first = client.request("/api/studio/act", {"action": "add_task", "title": "Pinned one",
                                                   "assignee": "worker-1-1"})[1]["id"]
        wait_until(lambda: any(t["id"] == first and t["status"] == "doing" and t["worker"] == "worker-1-1"
                               for t in state_of(client)["tasks"]), what="T1 running on the pinned worker")
        second = client.request("/api/studio/act", {"action": "add_task", "title": "Pinned two",
                                                    "assignee": "worker-1-1"})[1]["id"]
        time.sleep(0.3)
        waiting = next(t for t in state_of(client)["tasks"] if t["id"] == second)
        assert waiting["assignee"] == "worker-1-1"
        assert waiting["status"] == "todo" and not waiting["worker"], waiting
        gate.set()
        wait_until(lambda: len(state_of(client)["tasks"]) == 2
                   and all(t["status"] == "done" for t in state_of(client)["tasks"]),
                   what="both pinned tasks done")
        tasks = {t["id"]: t for t in state_of(client)["tasks"]}
        assert tasks[first]["worker"] == "worker-1-1" and tasks[second]["worker"] == "worker-1-1"
        dispatched = [a["task_id"] for a in state_of(client)["activity"] if a["kind"] == "dispatched"]
        assert dispatched == [first, second], dispatched
    finally:
        gate.set()
        srv.close()


def test_return_task_reason_reaches_the_next_worker_prompt(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    worker_prompts, reviews = [], []

    def route(body):
        raw = json.dumps(body, ensure_ascii=False)
        ins = str(body.get("instructions") or "")
        if "decide whether the task is done" in ins:
            if "function_call_output" in raw:
                return [say("已回复。")]
            reviews.append(raw)
            if len(reviews) == 1:
                return [call("return_task", 1, task_id="T1", reason="请补充边界测试"), say("退回修改。")]
            return [call("accept_task", 1, task_id="T1", summary="补上了测试"), say("通过。")]
        text = request_text(body)
        match = re.search(r"\[工作室任务 (T\d+)\]", text)
        assert match and match.group(1) == "T1", text
        worker_prompts.append(text)
        return [say(f"worker reply {len(worker_prompts)}")]

    srv = FakeResponses([route] * 16)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1,
                        "groups": [{"name": "work-group-1", "workers": 1}], "review_retries": 0})["ok"] is True
        added = client.request("/api/studio/act", {"action": "add_task", "title": "Fix the edge"})[1]
        assert added["id"] == "T1"

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"

        wait_until(done, what="T1 returned, redone and accepted")
        state = state_of(client)
        task = state["tasks"][0]
        assert task["review_note"] == "补上了测试"
        assert len(worker_prompts) == 2
        assert "请补充边界测试" in worker_prompts[1]
        kinds = [e["kind"] for e in task["events"]]
        for kind in ("returned", "dispatched", "turn_finished", "accepted"):
            assert kind in kinds, kinds
        assert any(a["kind"] == "returned" and a["actor"] == "lead" for a in state["activity"])
        wait_until(lambda: state_of(client)["busy"] is None, what="all model turns finished")
    finally:
        srv.close()


def test_review_without_a_verdict_records_review_stalled(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([[say("did the work")], [say("再看看，没结论")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1,
                        "groups": [{"name": "work-group-1", "workers": 1}],
                        "review_retries": 0})["ok"] is True
        added = client.request("/api/studio/act", {"action": "add_task", "title": "No verdict"})[1]

        def stalled():
            state = state_of(client)
            return state["tasks"][0]["status"] == "review" and any(
                a["kind"] == "review_stalled" for a in state["activity"])

        wait_until(stalled, what="the review stalled activity")
        state = state_of(client)
        task = state["tasks"][0]
        assert task["review_pending"] is False and task["review_tries"] == 0
        act = [a for a in state["activity"] if a["kind"] == "review_stalled"][-1]
        assert act["task_id"] == added["id"] and "再看看" in act["text"]
        assert "review_stalled" in [e["kind"] for e in task["events"]]
    finally:
        srv.close()


def test_returning_a_doing_task_interrupts_its_worker(client, tmp_path, monkeypatch):
    session.set_trust(tmp_path, True)
    sid = client.request("/api/sessions", {})[1]["id"]
    c = client.hub.controller(sid)
    stopped = []
    monkeypatch.setattr(c, "interrupt", lambda: stopped.append(True))
    sup = client.hub.studio
    now = time.time()
    with sup.lock:
        task = sup._new_task_locked({"title": "Running"})
        task.update({"status": "doing", "worker": "worker-1-1", "session": sid, "turn_open": True,
                     "started": now, "dispatched_at": now})
        sup._save()
    result = json.loads(sup._tool_return({"task_id": task["id"], "reason": "wrong direction"}))
    assert (result["ok"], result["status"]) == (True, "todo")
    assert stopped == [True]
    assert task["status"] == "todo" and task["worker"] == ""
