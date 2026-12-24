"""Studio Autopilot: upstream watch, self iteration, automatic approval, git tidy, caps and prefs."""
from __future__ import annotations

import json
import re
import subprocess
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


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


def init_repo(path, message="init"):
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-b", "main")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "T")
    (path / "file.txt").write_text("base\n", encoding="utf-8")
    git(path, "add", "file.txt")
    git(path, "commit", "-m", message)


def test_autopilot_upstream_goal_is_auto_approved_merged_and_rotates_iteration(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    monkeypatch.setattr(studio, "AUTOPILOT_POLL_S", 0.05)
    head = "b" * 40
    checks = []
    lead_seen = [0]
    review_seen = {}

    def route(body):
        text = request_text(body)
        instructions = str(body.get("instructions") or "")
        if "decide whether the task is done" in instructions:
            match = re.search(r"The task to review\s*- (T\d+)", text)
            tid = match.group(1) if match else "?"
            review_seen[tid] = review_seen.get(tid, 0) + 1
            if review_seen[tid] == 1:
                return [call("accept_task", 1, task_id=tid, summary="ported upstream fix"), say("accepted")]
            return [say("review finished")]
        if "The person tells you" in instructions:
            lead_seen[0] += 1
            if lead_seen[0] == 1:
                return [call("propose_tasks", 1, tasks=[{"title": "Port the fix", "detail": "port it"}],
                             note="auto plan"), say("我提议一个移植任务。")]
            return [say("计划已自动批准并开始执行。")]
        if re.findall(r"\[工作室任务 (T\d+)\]", text):
            return [say("T1 ported the upstream fix.")]
        return [say("unexpected request")]

    srv = FakeResponses([route] * 16)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        with sup.lock:
            old = sup._new_task_locked({"title": "Old done task"})
            old.update({"status": "done", "finished": time.time(), "worker": "worker-1-1"})
            sup._save()
            sup.rev += 1

        def fake_check():
            checks.append(1)
            return {"ok": True, "head": head, "baseline": "a" * 7,
                    "commits": ["bbbbbbb Port a useful upstream fix"], "new": True, "error": ""}

        monkeypatch.setattr(sup, "_check_upstream", fake_check)
        prefs = sup.act({"action": "prefs", "plan_approval": True, "concurrency": 1,
                         "groups": [{"name": "work-group-1", "workers": 1}],
                         "autopilot": {"enabled": True, "self_enabled": False, "upstream_enabled": True,
                                       "upstream_interval_min": 30, "auto_approve": True, "auto_merge": False,
                                       "auto_iteration": True, "goals_per_day": 4, "tasks_per_day": 16}})
        assert prefs["ok"] is True

        def done():
            state = state_of(client)
            current = [t for t in state["tasks"] if t.get("iteration") == state["iteration"]["id"]]
            return bool(current) and all(t["status"] == "done" for t in current)

        wait_until(done, what="the autopilot task done")
        wait_until(lambda: any(a["kind"] == "goal_done" for a in state_of(client)["activity"]),
                   what="the autopilot goal completion")
        wait_until(lambda: len(srv.requests) >= 5, what="all autopilot model turns")
        state = state_of(client)
        assert state["autopilot"]["active_goal"] == {}
        assert state["iteration"]["id"] == "iter-2" and state["iteration"]["name"] == "迭代 2"
        old_task = next(t for t in state["tasks"] if t["title"] == "Old done task")
        assert old_task["iteration"] == "iter-1"
        new_task = next(t for t in state["tasks"] if t["title"] == "Port the fix")
        assert new_task["iteration"] == "iter-2" and new_task["status"] == "done"
        assert new_task["worker"] == "worker-1-1" and state["approvals"] == []
        auto = state["autopilot"]
        assert auto["goals_today"] == 1 and auto["tasks_today"] == 1
        assert auto["upstream_seen"] == head and auto["upstream_new"] is False
        assert auto["upstream_head"] == head and auto["upstream_baseline"] == "a" * 7
        auto_msgs = [m for m in state["chat"] if m.get("role") == "autopilot"]
        assert auto_msgs and auto_msgs[-1]["source"] == "upstream"
        assert "Port a useful upstream fix" in auto_msgs[-1]["text"] and head[:12] in auto_msgs[-1]["text"]
        kinds = [a["kind"] for a in state["activity"] if a.get("actor") == "autopilot"]
        for kind in ("check", "goal", "iteration", "auto_approved", "goal_done"):
            assert kind in kinds, kinds
        first = json.dumps(srv.requests[0].get("input"), ensure_ascii=False)
        assert "Port a useful upstream fix" in first and head[:12] in first
        time.sleep(0.15)
        after = state_of(client)
        assert after["autopilot"]["goals_today"] == 1 and len(after["tasks"]) == 2
        assert len(checks) == 1
    finally:
        srv.close()


def test_autopilot_self_iteration_daily_cap_defers_to_approval_and_user_chat_still_waits(client, tmp_path,
                                                                                       monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    monkeypatch.setattr(studio, "AUTOPILOT_POLL_S", 0.05)
    srv = FakeResponses([
        [call("propose_tasks", 1, tasks=[{"title": "Improve A"}, {"title": "Improve B"}]),
         say("提议两个改进，等你审批。")],
        [say("计划超出自动上限，留给你审批。")],
        [call("propose_tasks", 1, tasks=[{"title": "User task"}]), say("我提议一个任务。")],
        [say("等你批准用户任务。")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio

        def no_upstream():
            raise AssertionError("upstream is disabled in this test")

        monkeypatch.setattr(sup, "_check_upstream", no_upstream)
        client.request("/api/studio/state")
        prefs = sup.act({"action": "prefs", "plan_approval": True, "concurrency": 1,
                         "groups": [{"name": "work-group-1", "workers": 1}],
                         "autopilot": {"enabled": True, "upstream_enabled": False, "self_enabled": True,
                                       "self_interval_min": 60, "auto_approve": True, "auto_merge": False,
                                       "auto_iteration": True, "goals_per_day": 3, "tasks_per_day": 1}})
        assert prefs["ok"] is True

        def deferred():
            state = state_of(client)
            return len(state["approvals"]) == 1 and len(srv.requests) >= 2

        wait_until(deferred, what="the autopilot plan deferred to approval")
        state = state_of(client)
        assert state["tasks"] == [] and state["approvals"][0]["status"] == "pending"
        assert state["autopilot"]["goals_today"] == 1 and state["autopilot"]["tasks_today"] == 0
        deferred_acts = [a for a in state["activity"] if a["kind"] == "auto_deferred"]
        assert deferred_acts and "上限" in deferred_acts[-1]["text"]
        auto_msgs = [m for m in state["chat"] if m.get("role") == "autopilot"]
        assert auto_msgs and auto_msgs[-1]["source"] == "self"
        assert "Autopilot · 自主迭代" in auto_msgs[-1]["text"] and "改进工作室插件" in auto_msgs[-1]["text"]
        tool_result = json.dumps(srv.requests[1].get("input"), ensure_ascii=False)
        assert "Autopilot did not auto-approve" in tool_result and "上限" in tool_result

        ap_id = state["approvals"][0]["id"]
        assert client.request("/api/studio/act", {"action": "deny", "id": ap_id})[0] == 200
        assert client.request("/api/studio/chat", {"text": "请做一个用户任务"})[0] == 200

        def user_plan():
            current = state_of(client)
            return len(current["approvals"]) == 1 and len(srv.requests) >= 4

        wait_until(user_plan, what="the user's plan waits for approval")
        state = state_of(client)
        assert state["tasks"] == []
        assert state["approvals"][0]["tasks"][0]["title"] == "User task"
        assert state["autopilot"]["goals_today"] == 1 and state["autopilot"]["tasks_today"] == 0
    finally:
        srv.close()


def test_autopilot_prefs_validation_and_auto_merge_queue(client, tmp_path):
    sup = client.hub.studio
    with pytest.raises(ValueError):
        sup.act({"action": "prefs", "autopilot": {"upstream_url": "-bad"}})
    with pytest.raises(ValueError):
        sup.act({"action": "prefs", "autopilot": {"upstream_proxy": "socks5://127.0.0.1:1080"}})
    with pytest.raises(ValueError):
        sup.act({"action": "prefs", "autopilot": {"upstream_branch": "-main"}})
    ok = sup.act({"action": "prefs", "autopilot": {
        "enabled": True, "auto_merge": True, "auto_approve": False, "upstream_proxy": "http://127.0.0.1:7897",
        "goals_per_day": 7, "tasks_per_day": 22, "self_prompt": "small fixes only"}})
    assert ok["ok"] is True
    auto = ok["settings"]["autopilot"]
    assert auto["enabled"] is True and auto["auto_approve"] is False and auto["auto_merge"] is True
    assert auto["upstream_proxy"] == "http://127.0.0.1:7897"
    assert auto["goals_per_day"] == 7 and auto["tasks_per_day"] == 22
    assert auto["self_prompt"] == "small fixes only"
    with sup.lock:
        created, reason = sup._autopilot_auto_approve_locked([{"title": "x"}])
    assert created is None and "自动批准已关闭" in reason

    worktree = tmp_path / "wt"
    worktree.mkdir()
    with sup.lock:
        sup.state["workers"]["worker-1-1"] = {"session": "sid", "workspace": str(tmp_path),
                                             "worktree": str(worktree), "branch": "studio/s/worker-1-1"}
        task = sup._new_task_locked({"title": "Polish"})
        task.update({"status": "review", "worker": "worker-1-1", "result": "done"})
        sup._save()
        sup.rev += 1
    result = json.loads(sup._tool_accept({"task_id": task["id"], "summary": "ok"}))
    assert result["ok"] is True
    pm_jobs = [job for job in sup.jobs if job[0] == "pm"]
    assert len(pm_jobs) == 1 and task["id"] in pm_jobs[0][1] and "studio/s/worker-1-1" in pm_jobs[0][1]
    assert any(a["kind"] == "auto_merge" and a["actor"] == "autopilot" for a in sup.state["activity"])
    again = json.loads(sup._tool("review", "accept_task", {"task_id": task["id"], "summary": "again"}))
    assert again["ok"] is False and len([j for j in sup.jobs if j[0] == "pm"]) == 1


def test_check_upstream_detects_new_commits_with_a_real_local_repository(client, tmp_path):
    upstream = tmp_path / "upstream"
    init_repo(upstream, "upstream base")
    base = git(upstream, "rev-parse", "--short=7", "HEAD").strip()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    git(workspace, "init", "-b", "main")
    git(workspace, "config", "user.email", "t@example.com")
    git(workspace, "config", "user.name", "T")
    (workspace / "local.txt").write_text("local\n", encoding="utf-8")
    git(workspace, "add", "local.txt")
    git(workspace, "commit", "-m", f"Sync Windows port with upstream FreeHand through {base}")
    sup = client.hub.studio
    result = sup.act({"action": "prefs", "workspace": str(workspace), "autopilot": {
        "upstream_url": upstream.resolve().as_uri(), "upstream_branch": "main", "upstream_proxy": ""}})
    assert result["ok"] is True
    first = sup._check_upstream()
    assert first["ok"] is True and first["new"] is False and first["baseline"] == base
    assert first["head"].startswith(base)
    (upstream / "new.txt").write_text("new\n", encoding="utf-8")
    git(upstream, "add", "new.txt")
    git(upstream, "commit", "-m", "Add an upstream feature")
    new_head = git(upstream, "rev-parse", "HEAD").strip()
    second = sup._check_upstream()
    assert second["ok"] is True and second["new"] is True
    assert second["baseline"] == base and second["head"] == new_head
    assert any("Add an upstream feature" in line for line in second["commits"]), second


def test_autopilot_follows_up_after_subagent_reports(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    monkeypatch.setattr(studio, "AUTOPILOT_POLL_S", 0.05)
    lead_calls, sub_calls, review_seen = [], [], {}

    def route(body):
        text = request_text(body)
        ins = str(body.get("instructions") or "")
        if "decide whether the task is done" in ins:
            match = re.search(r"The task to review\s*- (T\d+)", text)
            tid = match.group(1) if match else "?"
            review_seen[tid] = review_seen.get(tid, 0) + 1
            if review_seen[tid] == 1:
                return [call("accept_task", 1, task_id=tid, summary="improved automatically"), say("accepted")]
            return [say("review finished")]
        if "You are a subagent" in ins:
            sub_calls.append(text)
            if len(sub_calls) == 1:
                return [call("finish", 1, report="The Studio board is empty and tests live under tests/."),
                        say("done")]
            return [say("report delivered")]
        if "The person tells you" in ins:
            lead_calls.append(text)
            if len(lead_calls) == 1:
                # A failed propose_tasks in the same turn must not cancel the follow-up after the subagent reports.
                return [call("propose_tasks", 1), call("spawn_subagent", 1, goal="read the studio and tests"),
                        say("我先派子智能体读代码。")]
            if len(lead_calls) == 2:
                return [say("等报告回来后我再提计划。")]
            if len(lead_calls) == 3:
                return [call("propose_tasks", 1, tasks=[{"title": "Small Studio improvement", "detail": "do it"}],
                             note="based on the reports"), say("根据子智能体报告提议一个任务。")]
            return [say("计划已自动执行。")]
        if re.findall(r"\[工作室任务 (T\d+)\]", text):
            return [say("T1 improved.")]
        return [say("unexpected request")]

    srv = FakeResponses([route] * 20)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": True, "concurrency": 1,
                        "groups": [{"name": "work-group-1", "workers": 1}],
                        "autopilot": {"enabled": True, "upstream_enabled": False, "self_enabled": True,
                                      "self_interval_min": 60, "auto_approve": True, "auto_merge": False,
                                      "auto_iteration": False, "goals_per_day": 3, "tasks_per_day": 16}})["ok"] is True

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and all(t["status"] == "done" for t in tasks)

        wait_until(done, what="the followed-up autopilot task done")
        wait_until(lambda: len(srv.requests) >= 9, what="all model turns finished")
        state = state_of(client)
        auto = state["autopilot"]
        assert auto["goals_today"] == 1 and auto["tasks_today"] == 1
        assert auto["awaiting"] == "" and auto["awaiting_rounds"] == 0
        kinds = [a["kind"] for a in state["activity"] if a.get("actor") == "autopilot"]
        for kind in ("goal", "followup", "auto_approved"):
            assert kind in kinds, kinds
        msgs = [m for m in state["chat"] if m.get("role") == "autopilot"]
        assert any(m.get("followup") for m in msgs)
        assert any("子智能体报告" in m["text"] for m in msgs if m.get("followup"))
        assert len(sub_calls) == 2 and len(lead_calls) == 4
        assert "Subagent reports" in lead_calls[2] and "The Studio board is empty" in lead_calls[2]
        assert state["tasks"][0]["title"] == "Small Studio improvement"
        assert state["tasks"][0]["status"] == "done"
    finally:
        srv.close()


def test_recover_requeues_a_subagent_interrupted_by_a_restart(client):
    sup = client.hub.studio
    with sup.lock:
        sup.state["subagents"] = [{"id": "S1", "at": time.time(), "goal": "read the studio", "task_id": "",
                                   "status": "running", "report": "", "finished": 0.0, "started": time.time()}]
        sup._save()
    fresh = studio.Studio(client.hub)
    fresh._recover()
    restored = fresh.state["subagents"][0]
    assert restored["status"] == "queued" and restored["started"] == 0.0


def test_autopilot_empty_plan_and_goal_completion_are_recorded(client):
    sup = client.hub.studio
    with sup.lock:
        sup._autopilot_after_lead_turn_locked("self", [], planned=False)
    auto = sup.state["settings"]["autopilot"]
    assert auto["last_result_kind"] == "empty" and "没有提出计划" in auto["last_result"]
    empty = [a for a in sup.state["activity"] if a["actor"] == "autopilot" and a["kind"] == "empty"]
    assert empty and empty[-1]["source"] == "self"

    with sup.lock:
        task = sup._new_task_locked({"title": "Done by autopilot"})
        task.update({"status": "done", "finished": time.time()})
        auto.update({"enabled": True, "upstream_enabled": False, "self_enabled": False,
                     "active_goal": {"source": "self", "started": time.time(),
                                     "ids": [task["id"]], "created": 1}})
    sup._autopilot_step()
    auto = sup.state["settings"]["autopilot"]
    assert auto["active_goal"] == {}
    done = [a for a in sup.state["activity"] if a["actor"] == "autopilot" and a["kind"] == "goal_done"]
    assert len(done) == 1 and "1/1" in done[-1]["text"] and done[-1].get("source") == "self"
    sup._autopilot_step()
    assert len([a for a in sup.state["activity"] if a["kind"] == "goal_done"]) == 1
