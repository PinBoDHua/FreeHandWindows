"""Studio phase 2: subagents, group chat and secretary modes, worktrees with PM commits/merges, edit and retry."""
from __future__ import annotations

import json
import subprocess
import threading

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


def git_setup(path):
    def run(*args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)
    run("init", "-b", "main")
    run("config", "user.email", "t@example.com")
    run("config", "user.name", "T")
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    (path / "notes.txt").write_text("alpha\nbeta needle\ngamma\n", encoding="utf-8")
    run("add", "base.txt", "notes.txt")
    run("commit", "-m", "init")


def test_subagent_reads_the_workspace_and_reports_to_the_lead(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    git_setup(tmp_path)
    srv = FakeResponses([
        [call("search", 1, query="needle"), call("read_file", 2, path="notes.txt", start=1, lines=2)],
        [call("finish", 3, report="notes.txt line 2 has 'beta needle'.")],
        [say("done")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        spawned = json.loads(sup._tool("chat", "spawn_subagent", {"goal": "where is the needle?"}))
        assert spawned["ok"] is True and spawned["id"] == "S1"
        wait_until(lambda: state_of(client)["subagents"][0]["status"] == "done", what="the subagent report")
        state = state_of(client)
        sub = state["subagents"][0]
        assert "beta needle" in sub["report"] and sub["goal"] == "where is the needle?"
        assert sub.get("step", 0) >= 2 and "search" in (sub.get("tools") or [])
        assert any(a["actor"] == "subagent" and a["kind"] == "report" and "needle" in a["text"]
                   for a in state["activity"])
        # what the subagent read really came from the workspace tools
        body = json.dumps(srv.requests[1]["input"], ensure_ascii=False)
        assert "notes.txt:2" in body and "beta needle" in body
        assert "Subagent reports" in sup._board_content() and "beta needle" in sup._board_content()
        # a second one queues behind the limit when one is already running, then runs
        assert sup.act({"action": "prefs", "subagent_limit": 1})["ok"] is True
    finally:
        srv.close()


def test_subagent_can_finish_after_more_than_lead_step_budget(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    git_setup(tmp_path)
    responses = [[call("list_files", i, pattern="*.txt")] for i in range(1, 9)]
    responses.append([call("finish", 9, report="finished after nine steps"), say("done")])
    srv = FakeResponses(responses)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        spawned = json.loads(sup._tool("chat", "spawn_subagent", {"goal": "look around thoroughly"}))
        assert spawned["ok"] is True
        wait_until(lambda: state_of(client)["subagents"][0]["status"] == "done", what="the long subagent report")
        sub = state_of(client)["subagents"][0]
        assert sub["report"] == "finished after nine steps", sub["report"]
    finally:
        srv.close()


def test_subagent_tools_skip_ignored_and_heavy_folders(client, tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    git_setup(ws)
    nl = chr(10)
    (ws / ".gitignore").write_text("dist/" + nl + ".tools/" + nl, encoding="utf-8")
    (ws / "dist").mkdir()
    (ws / "dist" / "bundle.txt").write_text("needle in dist" + nl, encoding="utf-8")
    (ws / ".tools").mkdir()
    (ws / ".tools" / "cache.txt").write_text("needle in tools" + nl, encoding="utf-8")
    sup = client.hub.studio
    listing = json.loads(sup._subagent_tool(str(ws), {}, "list_files", {"pattern": "*.txt"}))
    assert "notes.txt" in listing["files"]
    assert not any(f.startswith(("dist/", ".tools/")) for f in listing["files"])
    found = json.loads(sup._subagent_tool(str(ws), {}, "search", {"query": "needle"}))
    assert any(h.startswith("notes.txt:2:") for h in found["hits"])
    assert not any(h.startswith(("dist/", ".tools/")) for h in found["hits"])
    plain = tmp_path / "plain"
    (plain / "dist").mkdir(parents=True)
    (plain / "keep.txt").write_text("needle keep" + nl, encoding="utf-8")
    (plain / "dist" / "bundle.txt").write_text("needle dist" + nl, encoding="utf-8")
    assert [rel for rel, _ in studio._workspace_entries(plain)] == ["keep.txt"]


def test_group_chat_routes_mentions_and_the_secretary_modes(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [say("简报：目前一切空闲。")],                                   # @secretary in chat mode
        [say("我来安排。")],                                             # no mention -> lead
        [say("git 正常。")],                                             # @pm
        [say("收到，你好。")],                                           # @worker-2-1 (the worker's session)
        [call("notify_user", 1, text="秘书提醒"), say("已提醒。")],        # @secretary in agent mode
        [say("好了。")],
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "secretary_mode": "chat"})["ok"] is True

        def group():
            return state_of(client)["group"]

        assert client.request("/api/studio/act", {"action": "group_post", "text": "@secretary 简报"})[0] == 200
        wait_until(lambda: any(m["from"] == "secretary" for m in group()), what="the secretary's group reply")
        assert "一切空闲" in [m for m in group() if m["from"] == "secretary"][-1]["text"]

        assert client.request("/api/studio/act", {"action": "group_post", "text": "大家检查一下"})[0] == 200
        wait_until(lambda: any(m["from"] == "lead" for m in group()), what="the lead's group reply")
        assert any(m.get("role") == "lead" and m.get("kind") == "group" for m in state_of(client)["chat"])

        assert client.request("/api/studio/act", {"action": "group_post", "text": "@pm 看看 git"})[0] == 200
        wait_until(lambda: any(m["from"] == "pm" for m in group()), what="the project manager's reply")
        assert "git 正常" in [m for m in group() if m["from"] == "pm"][-1]["text"]

        assert client.request("/api/studio/act", {"action": "group_post",
                                                  "text": "@worker-2-1 打个招呼"})[0] == 200
        wait_until(lambda: any(m["from"] == "worker:worker-2-1" for m in group()), what="the worker's note")
        wait_until(lambda: len(srv.requests) == 4, what="the worker's session model call")

        before = len(srv.requests)
        assert sup.act({"action": "prefs", "secretary_mode": "minimal"})["ok"] is True
        assert client.request("/api/studio/act", {"action": "group_post", "text": "@secretary 在吗"})[0] == 200
        wait_until(lambda: any("minimal" in m["text"] for m in group()), what="the minimal-mode note")
        assert len(srv.requests) == before                                  # minimal: no model call at all

        assert sup.act({"action": "prefs", "secretary_mode": "agent"})["ok"] is True
        assert client.request("/api/studio/act", {"action": "group_post", "text": "@secretary 提醒我一下"})[0] == 200
        wait_until(lambda: len(srv.requests) == 6 and any("好了" in m["text"] for m in group()),
                   what="the agent-mode secretary turn")
        said = "".join(m["text"] for m in group() if m["from"] == "secretary")
        assert "好了" in said
        assert any(a["kind"] == "notify" and a["text"] == "秘书提醒" for a in state_of(client)["activity"])
        assert [t["name"] for t in srv.requests[4]["tools"]] == ["add_task", "notify_user"]
    finally:
        srv.close()


def test_worktrees_pm_commits_merges_and_the_git_views(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    git_setup(tmp_path)
    srv = FakeResponses([
        [call("bash", 1, command="echo hi > work.txt")],               # worker, in its own worktree
        [say("wrote work.txt")],
        [call("accept_task", 1, task_id="T1", summary="wrote work.txt"), say("done")],
        [say("ok")],
        [say("已提交并合并 T1。")],                                      # the project manager
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        (tmp_path / "local-notes.md").write_text("untracked notes" + chr(10), encoding="utf-8")
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1})["ok"] is True
        client.request("/api/studio/act", {"action": "add_task", "title": "Add work.txt"})

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"
        wait_until(done, what="T1 done")
        task = state_of(client)["tasks"][0]
        c = client.hub.controller(task["session"])
        assert str(c.cwd) != str(tmp_path.resolve())                  # the worker ran in its own worktree
        wt = str(c.cwd)
        branch = subprocess.run(["git", "-C", wt, "branch", "--show-current"], capture_output=True, text=True,
                                check=True).stdout.strip()
        assert branch == f"studio/{sup.state['name']}/worker-1-1"
        assert (tmp_path / "work.txt").exists() is False             # not in the main folder yet

        git = state_of(client)["git"]
        assert git["repo"] is True and git["branch"] == "main" and len(git["worktrees"]) >= 2
        main_wt = next(w for w in git["worktrees"] if w["main"])
        assert main_wt["dirty"] == 0 and main_wt["untracked"] >= 1
        mine = next(w for w in git["worktrees"] if w["worker"] == "worker-1-1")
        assert mine["task_id"] == "T1" and mine["dirty"] == 0 and mine["untracked"] >= 1
        assert mine["main"] is False
        assert any(branch in g["refs"] for g in git["graph"]) and git["graph"][0]["short"]

        committed = json.loads(sup._tool("pm", "commit_worktree", {"task_id": "T1", "message": "Add work.txt"}))
        assert committed["ok"] is True and committed["committed"] is True
        git = state_of(client)["git"]
        mine = next(w for w in git["worktrees"] if w["worker"] == "worker-1-1")
        assert mine["dirty"] == 0 and mine["untracked"] == 0

        merged = json.loads(sup._tool("pm", "merge_task", {"task_id": "T1"}))
        assert merged["ok"] is True and merged["into"] == "main"
        assert (tmp_path / "work.txt").read_text().strip() == "hi"    # now in the main folder
        git = state_of(client)["git"]
        assert any(g["subject"].startswith("Merge") or "Merge" in g["subject"] for g in git["graph"][:4])

        assert client.request("/api/studio/act", {"action": "pm_run"})[0] == 200
        wait_until(lambda: any(a["actor"] == "pm" and a["kind"] == "report" for a in state_of(client)["activity"]),
                   what="the project manager's report")
        assert len(srv.requests) == 5
    finally:
        srv.close()


def test_edit_task_and_automatic_review_retry(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    srv = FakeResponses([
        [say("first try")],                                                # worker
        [say("hmm")],                                                      # review #1: no verdict
        [call("accept_task", 1, task_id="T1", summary="ok"), say("完成")],    # review #2 (automatic retry)
        [say("done")],                                                     # review #2 closing note
    ])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert sup.act({"action": "prefs", "plan_approval": False, "concurrency": 1, "review_retries": 1})["ok"] is True
        t1 = client.request("/api/studio/act", {"action": "add_task", "title": "Old title", "detail": "old",
                                                "assignee": ""})[1]["id"]

        def done():
            tasks = state_of(client)["tasks"]
            return bool(tasks) and tasks[0]["status"] == "done"
        wait_until(done, what="T1 done after the automatic retry")
        kinds = [a["kind"] for a in state_of(client)["activity"]]
        assert "review_retry" in kinds
        assert state_of(client)["tasks"][0]["review_tries"] == 1
        assert len(srv.requests) == 4

        assert client.request("/api/studio/act", {"action": "edit_task", "task_id": t1, "title": "New title",
                                                  "detail": "new detail"})[0] == 200
        task = state_of(client)["tasks"][0]
        assert task["title"] == "New title" and task["detail"] == "new detail"
        assert client.request("/api/studio/act", {"action": "edit_task", "task_id": t1, "title": "  "})[0] == 400
        assert "edited" in [a["kind"] for a in state_of(client)["activity"]]
    finally:
        srv.close()


def test_subagent_does_not_overwrite_the_main_turn_progress_or_stop_target(client, tmp_path, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 0.05)
    gate = threading.Event()
    counts = {"lead": 0, "sub": 0}

    def route(body):
        ins = str(body.get("instructions") or "")
        if "You are a subagent" in ins:
            counts["sub"] += 1
            if counts["sub"] == 1:
                return [call("list_files", 1, pattern="*.py")]
            if counts["sub"] == 2:
                return [call("finish", 2, report="found things")]
            return [say("sub done")]
        if "The person tells you" in ins:
            counts["lead"] += 1
            if counts["lead"] == 1:
                return [call("spawn_subagent", 1, goal="look around"), say("spawned")]
            gate.wait(20)
            return [say("lead done")]
        return [say("unexpected")]

    srv = FakeResponses([route] * 20)
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(tmp_path, True)
        sup = client.hub.studio
        client.request("/api/studio/state")
        assert client.request("/api/studio/chat", {"text": "investigate"})[0] == 200
        wait_until(lambda: any(s["status"] == "done" for s in state_of(client)["subagents"]),
                   what="the subagent report while the lead is still mid-turn")
        with sup.lock:
            current = dict(sup.current or {})
            tracked = sup._current_agent
        assert current.get("kind") == "chat" and current.get("role") == "lead", current
        assert current.get("step") == 2 and current.get("tools") == ["spawn_subagent"], current
        assert tracked is not None, "stop_current() would cancel nothing while the lead is mid-turn"
        gate.set()
        wait_until(lambda: any(m.get("role") == "lead" and m.get("text") == "lead done"
                               for m in state_of(client)["chat"]), what="the lead's reply")
    finally:
        gate.set()
        srv.close()


def test_notify_user_keeps_the_role_that_called_it(client):
    sup = client.hub.studio
    for job, text in (("chat", "lead note"), ("review", "review note"),
                      ("secretary", "secretary note"), ("pm", "pm note")):
        result = json.loads(sup._tool(job, "notify_user", {"text": text}))
        assert result["ok"] is True
    found = {(a["actor"], a["text"]) for a in sup.state["activity"] if a["kind"] == "notify"}
    expected = {("lead", "lead note"), ("lead", "review note"),
                ("secretary", "secretary note"), ("pm", "pm note")}
    assert expected <= found, found
