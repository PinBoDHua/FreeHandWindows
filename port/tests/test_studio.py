"""The Studio: lead plans, approval, scheduler, real worker sessions, review, concurrency, settings."""
from __future__ import annotations

import json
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


def state_of(client, since=None):
    path = "/api/studio/state" + (f"?since={since}" if since else "")
    return client.request(path)[1]


def test_lead_plan_approval_dispatches_a_real_worker_session_and_review_finishes_it(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [call("propose_tasks", 1, tasks=[{"title": "Create hello.txt", "detail": "Write hi into hello.txt"}],
              note="one small task")],                                    # lead chat: proposes the plan
        [say("我提议一个任务：创建 hello.txt，等你批准。")],                 # lead chat: reply
        [call("bash", 1, command="echo hi > hello.txt")],             # worker turn: tool call
        [say("Created hello.txt with hi.")],                          # worker turn: final reply
        [call("accept_task", 1, task_id="T1", summary="已创建 hello.txt"), say("任务完成。")],  # review
        [say("T1 已完成。")],                                          # review: closing note
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        client.request("/api/studio/state")                            # the studio starts
        assert client.request("/api/studio/chat", {"text": "创建一个 hello.txt，内容是 hi"})[0] == 200

        def replied():
            return any(m.get("role") == "lead" for m in state_of(client)["chat"])
        wait_until(replied, what="the lead's reply")
        state = state_of(client)
        assert state["tasks"] == [] and len(state["approvals"]) == 1
        plan = state["approvals"][0]
        assert plan["kind"] == "plan" and plan["tasks"][0]["title"] == "Create hello.txt"
        assert state["chat"][0]["role"] == "user" and "hello.txt" in state["chat"][0]["text"]
        assert len(srv.requests) == 2

        decided = client.request("/api/studio/act", {"action": "approve", "id": plan["id"]})[1]
        assert decided["ok"] is True and decided["created"] == ["T1"]

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"
        wait_until(done, what="T1 done")
        state = state_of(client)
        task = state["tasks"][0]
        assert task["worker"] == "worker-1-1" and task["session"]
        assert task["review_note"] == "已创建 hello.txt"
        assert (session.sessions_dir() / task["session"] / "session.json").is_file()
        assert (tmp_path / "hello.txt").read_text().strip() == "hi"
        kinds = [a["kind"] for a in state["activity"]]
        for k in ("proposed", "approved", "dispatched", "turn_finished", "accepted"):
            assert k in kinds, kinds
        assert state["iteration"]["done"] == 1 and state["iteration"]["percent"] == 100
        assert state["concurrency"]["running"] == 0 and state["concurrency"]["queue"] == 0
        assert state["usage"]["turns"] >= 1 and state["usage"]["input_tokens"] > 0
        wait_until(lambda: state_of(client)["team"]["workers"][0]["state"] == "idle", what="worker idle")
        worker = state_of(client)["team"]["workers"][0]
        assert worker["id"] == "worker-1-1" and worker["session"] == task["session"] and worker["task"] is None
        wait_until(lambda: state_of(client)["team"]["lead"]["state"] == "idle", what="the lead idle")
        state = state_of(client)
        assert state["team"]["secretary"]["mode"] == "minimal"
        assert len(srv.requests) == 6
        assert "Create hello.txt" in json.dumps(srv.requests[2]["input"], ensure_ascii=False)
    finally:
        srv.close()


def test_concurrency_queue_and_manual_task_actions(client, tmp_path, monkeypatch):
    import threading
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    gate = threading.Event()

    def slow_first(body):
        gate.wait(20)
        return [say("T1 finished by the worker.")]

    srv = FakeResponses([
        [call("propose_tasks", 1, tasks=[{"title": "Task one"}, {"title": "Task two"}])],   # lead: plan, no approval
        [say("已创建两个任务。")],
        slow_first,                                                                       # worker: T1
        [call("accept_task", 1, task_id="T1", summary="T1 ok"), say("T1 完成。")],          # review T1
        [say("T1 验收完成。")],
        [say("T2 finished by the worker.")],                                               # worker: T2
        [call("accept_task", 1, task_id="T2", summary="T2 ok"), say("T2 完成。")],          # review T2
        [say("T2 验收完成。")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        client.request("/api/studio/state")
        assert client.request("/api/studio/act", {"action": "prefs", "plan_approval": False, "concurrency": 1})[0] == 200
        assert client.request("/api/studio/chat", {"text": "做两件事"})[0] == 200

        def two_tasks():
            tasks = state_of(client)["tasks"]
            return len(tasks) == 2 and tasks[0]["status"] == "doing"
        wait_until(two_tasks, what="T1 dispatched")
        wait_until(lambda: state_of(client)["team"]["workers"][0]["state"] == "running", what="worker running")
        state = state_of(client)
        assert state["approvals"] == []                                   # plan approval was off
        assert state["tasks"][1]["status"] == "todo"                     # concurrency 1: T2 waits
        assert state["concurrency"] == {"limit": 1, "running": 1, "queue": 1, "review": 0}
        assert state["team"]["workers"][0]["state"] == "running"

        assert client.request("/api/studio/act", {"action": "done_task", "task_id": "T2"})[0] == 200
        assert state_of(client)["tasks"][1]["status"] == "done"
        assert client.request("/api/studio/act", {"action": "retry_task", "task_id": "T2"})[0] == 200
        assert state_of(client)["tasks"][1]["status"] == "todo"

        gate.set()

        def both_done():
            tasks = state_of(client)["tasks"]
            return all(t["status"] == "done" for t in tasks)
        wait_until(both_done, what="both tasks done")
        tasks = state_of(client)["tasks"]
        assert tasks[0]["review_note"] == "T1 ok" and tasks[1]["review_note"] == "T2 ok"
        assert tasks[1]["started"] >= tasks[0]["finished_turn"]            # T2 ran only after T1's turn ended
        kinds = [a["kind"] for a in state_of(client)["activity"]]
        assert kinds.count("dispatched") == 2 and "retry" in kinds
    finally:
        srv.close()


def test_stop_task_interrupts_the_worker_then_retry_finishes_it(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [call("bash", 1, command="echo begun; sleep 30")],                 # worker: a long command
        [say("被停止了，任务留在待验收。")],                                   # review after the stop
        [say("重试后完成。")],                                             # worker after retry
        [call("accept_task", 1, task_id="T1", summary="重试后完成"), say("ok")],
        [say("完成。")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "concurrency": 1, "review_retries": 0,
                        "groups": [{"name": "work-group-1", "workers": 1}]})["ok"] is True
        plan = json.loads(sup._tool_propose({"tasks": [{"title": "Run a long command"}]}))
        assert plan["ok"] is True and plan["pending_approval"]
        assert client.request("/api/studio/act", {"action": "approve", "id": plan["pending_approval"]})[0] == 200

        def working():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "doing" and state_of(client)["team"]["workers"][0]["state"] == "running"
        wait_until(working, what="the worker running")
        wait_until(lambda: any(a["kind"] == "dispatched" for a in state_of(client)["activity"]), what="dispatch")
        assert client.request("/api/studio/act", {"action": "stop_task", "task_id": "T1"})[0] == 200

        def review():
            tasks = state_of(client)["tasks"]
            return tasks and tasks[0]["status"] == "review"
        wait_until(review, what="the stopped task in review")
        wait_until(lambda: any(a["kind"] == "review_note" and "被停止了" in a["text"]
                               for a in state_of(client)["activity"]),
                   what="the review of the stopped task")
        assert state_of(client)["tasks"][0]["turn_status"] == "interrupted"
        assert "stopped" in [a["kind"] for a in state_of(client)["activity"]]

        assert client.request("/api/studio/act", {"action": "retry_task", "task_id": "T1"})[0] == 200

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"
        wait_until(done, what="T1 done after retry")
        assert state_of(client)["tasks"][0]["review_note"] == "重试后完成"
    finally:
        srv.close()


def test_role_model_strategies_are_configured_per_role(client, tmp_path):
    with session.edit_settings() as settings:
        settings["connections"] = {"other": {"name": "Other", "config": {
            "provider": "openai-chat", "model": "m-other", "api_base": "http://127.0.0.1:9/v1", "auth": "api_key",
            "api_key_env": "OTHER_KEY"}}}
    sup = client.hub.studio
    assert sup._role_config("lead", "/tmp/x")["model"] == session.DEFAULT_MODEL
    defaults = sup._worker_overrides(str(tmp_path))
    assert defaults["model"] == session.DEFAULT_MODEL and defaults["reasoning_effort"] == "high"
    assert sup.act({"action": "prefs", "models": {
        "lead": {"connection": "other", "model": "m-other", "effort": "high"},
        "worker": {"connection": "other", "model": "m-worker"}}})["ok"] is True
    lead = sup._role_config("lead", "/tmp/x")
    assert lead["model"] == "m-other" and lead["api_base"] == "http://127.0.0.1:9/v1"
    assert lead["api_key_env"] == "OTHER_KEY"
    assert lead["reasoning_effort"] == "high"
    overrides = sup._worker_overrides(str(tmp_path))
    assert overrides["model"] == "m-worker" and overrides["api_base"] == "http://127.0.0.1:9/v1"
    state = client.request("/api/studio/state")[1]
    assert state["models"]["lead"]["model"] == "m-other" and state["models"]["secretary"]["model"] == ""
    assert state["team"]["lead"]["model"] == "m-other"
    # clearing a role follows the active connection again
    assert sup.act({"action": "prefs", "models": {
        "lead": {"connection": "", "model": "", "effort": "low"},
        "worker": {"connection": "", "model": ""}}})["ok"] is True
    lead = sup._role_config("lead", "/tmp/x")
    assert lead["model"] == session.DEFAULT_MODEL and lead["reasoning_effort"] == "low"
    overrides = sup._worker_overrides(str(tmp_path))
    assert overrides["model"] == session.DEFAULT_MODEL and overrides["reasoning_effort"] == "high"


def test_secretary_brief_and_studio_settings(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([[say("简报：当前没有任务，一切空闲。")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        client.request("/api/studio/state")
        status, _ = client.request("/api/studio/act", {
            "action": "prefs", "concurrency": 4, "secretary_mode": "minimal", "pm_count": 2,
            "groups": [{"name": "work-group-1", "workers": 2}, {"name": "work-group-2", "workers": 1}],
            "plan_approval": False})
        assert status == 200
        state = state_of(client)
        assert state["settings"]["concurrency"] == 4 and state["settings"]["plan_approval"] is False
        assert state["settings"]["pm_count"] == 2 and state["settings"]["secretary_mode"] == "minimal"
        ids = [w["id"] for w in state["team"]["workers"]]
        assert ids == ["worker-1-1", "worker-1-2", "worker-2-1"] and len(state["team"]["groups"]) == 2
        assert state["team"]["groups"][0]["workers"][0]["group_name"] == "work-group-1"
        assert state["workspace"] == str(tmp_path.resolve())
        assert client.request("/api/studio/act", {"action": "brief"})[1]["queued"] is True
        wait_until(lambda: any(m.get("role") == "secretary" for m in state_of(client)["chat"]),
                   what="the secretary's brief")
        brief = [m for m in state_of(client)["chat"] if m.get("role") == "secretary"][-1]
        assert brief["kind"] == "brief" and "简报" in brief["text"]
        assert len(srv.requests) == 1 and srv.requests[0]["tools"] == []
        assert client.request("/api/studio/act", {"action": "prefs", "workspace": str(tmp_path / "nope")})[0] == 400
        assert client.request("/api/studio/act", {"action": "prefs", "workspace": str(tmp_path)})[0] == 200
        assert state_of(client)["settings"]["models"]["lead"]["effort"] == "max"
        assert state_of(client)["settings"]["models"]["worker"]["effort"] == "high"
    finally:
        srv.close()


def test_supervisor_sees_the_task_and_the_review_hears_it(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [call("bash", 1, command="echo begun; sleep 30")],           # the worker: a long command
        [say("ok")],                                                 # review after the stop (no tool -> stays in review)
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup_sup = client.hub.supervisor
        sup = client.hub.studio
        client.request("/api/studio/state")
        client.request("/api/studio/act", {"action": "prefs", "plan_approval": False, "concurrency": 1})
        assert json.loads(sup._tool_propose({"tasks": [{"title": "Long task"}]}))["ok"] is True

        def doing():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "doing" and bool(tasks[0].get("session"))
        wait_until(doing, what="the task dispatched")
        sid = state_of(client)["tasks"][0]["session"]

        wait_until(lambda: any(b["id"] == sid and b.get("task") for b in sup_sup.snapshot()["sessions"]),
                   what="the supervisor to see the task")
        brief = sup_sup.brief_for(sid)
        assert brief["task"] == {"id": "T1", "title": "Long task", "worker": "worker-1-1", "status": "doing"}

        judged = json.loads(sup_sup._tool("assess_session", {"session_id": sid, "health": "stuck",
                                                             "summary": "看起来卡住了"}))
        assert judged["ok"] is True
        state = state_of(client)
        task = state["tasks"][0]
        assert task["supervisor"]["health"] == "stuck" and task["supervisor"]["summary"] == "看起来卡住了"
        assert state["team"]["supervisor"]["state"] in ("idle", "working")

        content = sup._review_content(task)
        assert "The supervisor's notes on this session" in content and "看起来卡住了" in content
        assert client.request("/api/studio/act", {"action": "stop_task", "task_id": "T1"})[0] == 200
    finally:
        srv.close()


def test_studio_merges_supervisor_approvals_activity_and_model_strategy(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([[say("Done.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sid = client.request("/api/sessions", {})[1]["id"]
        assert client.request(f"/api/sessions/{sid}/message", {"text": "do the thing"})[0] == 200
        c = client.hub.controller(sid)
        wait_until(lambda: not c.busy and c.agent.meta["model_calls"] >= 1, what="the session turn")
        sup_sup = client.hub.supervisor
        sup = client.hub.studio
        state = state_of(client)
        assert "." in str(state["rev"])                                # combined studio.supervisor rev
        deadline = time.time() + 3
        while time.time() < deadline and not state_of(client, since=state["rev"]).get("unchanged"):
            time.sleep(0.1)
        state = state_of(client)
        deadline = time.time() + 3
        stable = False
        while time.time() < deadline:
            if state_of(client, since=state["rev"]).get("unchanged"):
                stable = True
                break
            time.sleep(0.1)
            state = state_of(client)
        assert stable

        asked = json.loads(sup_sup._tool("send_to_session", {"session_id": sid, "text": "hello"}))
        assert asked["pending_confirmation"] is True                  # the supervisor stays in confirm mode
        state = state_of(client)
        merged = state["approvals"]
        assert len(merged) == 1 and merged[0]["source"] == "supervisor" and merged[0]["kind"] == "send"
        assert "hello" in merged[0]["summary"]

        assert sup_sup.act({"action": "deny", "id": merged[0]["id"]}) == {"ok": True, "status": "denied"}
        state = state_of(client)
        assert state["approvals"] == []
        assert state["decided_approvals"][-1]["source"] == "supervisor"
        assert state["decided_approvals"][-1]["status"] == "denied"

        sup_sup._tool("notify_user", {"text": "monitor note", "urgency": "attention", "session_id": sid})
        state = state_of(client)
        assert any(a["actor"] == "supervisor" and a["kind"] == "alert" and a["text"] == "monitor note"
                   for a in state["activity"])
        assert state["team"]["supervisor"]["unread"] == 1 and state["supervisor"]["unread"] == 1

        # the studio settings own the supervisor's model strategy
        assert sup.act({"action": "prefs", "models": {"supervisor": {
            "connection": "", "model": "sv-model", "effort": "medium"}}})["ok"] is True
        assert sup_sup.state["prefs"]["model"] == "sv-model" and sup_sup.state["prefs"]["effort"] == "medium"
        assert sup_sup._config("/tmp/x")["model"] == "sv-model"
        state = state_of(client)
        assert state["models"]["supervisor"]["model"] == "sv-model"
        assert state["team"]["supervisor"]["model"] == "sv-model"
        assert sup.act({"action": "prefs", "models": {"supervisor": {
            "connection": "", "model": "", "effort": "low"}}})["ok"] is True
        assert sup_sup._config("/tmp/x")["model"] == session.DEFAULT_MODEL
    finally:
        srv.close()


def test_manual_task_actions_review_retry_and_new_iteration(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [say("did it.")],                                                   # worker T1
        [say("再看看")],                                                     # review #1: no tool -> stays in review
        [call("accept_task", 1, task_id="T1", summary="ok"), say("完成")],     # review #2 (asked again)
        [say("done.")],                                                     # review #2 closing note
        [say("T5 step")],                                                   # worker T5
        [say("T5 review")],                                                 # review T5: no tool -> stays review
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        client.request("/api/studio/state")
        assert client.request("/api/studio/act", {"action": "prefs", "plan_approval": False,
                                                  "concurrency": 1, "review_retries": 0})[0] == 200
        added = client.request("/api/studio/act", {"action": "add_task", "title": "T1 manual", "detail": "do it",
                                                   "assignee": "worker-2-1"})[1]
        assert added["ok"] is True and added["id"] == "T1"
        assert state_of(client)["tasks"][0]["assignee"] == "worker-2-1"

        def first_review_over():
            state = state_of(client)
            return state["tasks"][0]["status"] == "review" and any(
                a["kind"] == "review_note" for a in state["activity"])
        wait_until(first_review_over, what="the first review")
        state = state_of(client)
        assert state["tasks"][0]["worker"] == "worker-2-1"                   # the pinned worker ran it
        assert state["tasks"][0]["status"] == "review"                       # no verdict: still waiting
        assert client.request("/api/studio/act", {"action": "review_task", "task_id": "T1"})[0] == 200

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"
        wait_until(done, what="T1 done after asking the lead again")
        assert state_of(client)["tasks"][0]["review_note"] == "ok"

        # a new iteration archives what is done
        assert client.request("/api/studio/act", {"action": "new_iteration", "name": "迭代 2"})[0] == 200
        state = state_of(client)
        assert state["iteration"]["name"] == "迭代 2" and state["iteration"]["id"] == "iter-2"
        assert state["iteration"]["total"] == 0 and state["iteration"]["done"] == 0
        assert state["tasks"][0]["iteration"] == "iter-1" and state["tasks"][0]["iteration_name"] == "迭代 1"

        # while a task runs a new iteration is refused; with the slot full a new task stays in 待办: pin it, delete it
        t5 = client.request("/api/studio/act", {"action": "add_task", "title": "T5 running"})[1]["id"]
        wait_until(lambda: any(t["id"] == t5 and t["status"] == "doing" for t in state_of(client)["tasks"]),
                   what="T5 dispatched")
        assert client.request("/api/studio/act", {"action": "new_iteration"})[0] == 400
        t2 = client.request("/api/studio/act", {"action": "add_task", "title": "T2 queued"})[1]["id"]
        assert state_of(client)["tasks"][-1]["status"] == "todo"
        assert client.request("/api/studio/act", {"action": "assign", "task_id": t2,
                                                  "worker_id": "worker-2-1"})[0] == 200
        assert state_of(client)["tasks"][-1]["assignee"] == "worker-2-1"
        assert client.request("/api/studio/act", {"action": "delete_task", "task_id": t2})[0] == 200
        assert all(t["id"] != t2 for t in state_of(client)["tasks"])
        assert client.request("/api/studio/act", {"action": "add_task", "title": "  "})[0] == 400

        assert client.request("/api/studio/act", {"action": "stop_task", "task_id": t5})[0] == 200
        wait_until(lambda: any(t["id"] == t5 and t["status"] == "review" for t in state_of(client)["tasks"]),
                   what="T5 in review")
        assert client.request("/api/studio/act", {"action": "new_iteration"})[0] == 400
        assert client.request("/api/studio/act", {"action": "done_task", "task_id": t5})[0] == 200
        assert client.request("/api/studio/act", {"action": "new_iteration"})[0] == 200
        assert state_of(client)["iteration"]["id"] == "iter-3"
    finally:
        srv.close()
