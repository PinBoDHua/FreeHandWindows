"""Studio notifications in the conversation: notify_user, worker errors, stalled reviews and Autopilot outcomes."""
from __future__ import annotations

import time

from fakes import FakeResponses
from freehand import studio
import test_web_e2e as e2e
from test_web_e2e_more import serve, stop

chrome_page = e2e.chrome_page

BEFORE = """window.__desk = []; window.__attention = 0; window.__toasts = [];
window.freehandDesktop = { platform: 'linux',
  attention() { window.__attention += 1; },
  notify: (title, body, id, look) => window.__desk.push([title, body, id || "", Boolean(look && look.ok)]) };
addEventListener('DOMContentLoaded', () => {
  const host = document.getElementById('toasts');
  if (!host) return;
  new MutationObserver((ms) => {
    for (const m of ms) for (const n of m.addedNodes) if (n.nodeType === 1) window.__toasts.push(n.innerText);
  }).observe(host, { childList: true });
});
"""


def task(tid, status, title, worker="", **extra):
    now = time.time()
    item = {"id": tid, "seq": int(tid[1:]), "title": title, "detail": "", "status": status, "assignee": "",
            "worker": worker, "session": "", "created": now - 200, "started": 0.0, "finished": 0.0,
            "turn_open": False, "dispatched_at": 0.0, "result": "", "review_note": "", "turn_status": "",
            "iteration": "iter-1", "iteration_name": "迭代 1", "priority": "normal", "depends_on": [],
            "review_pending": False, "events": []}
    item.update(extra)
    return item


def test_studio_notifies_notices_worker_errors_reviews_and_autopilot(tmp_path, isolated_home, chrome_page,
                                                                      monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 60.0)
    srv = FakeResponses([])
    page = chrome_page
    httpd, hub = serve(tmp_path, srv.url, page, before=BEFORE)
    try:
        page.wait_for("document.querySelector('.stu-head-count')?.textContent === '0/2'")
        now = time.time()
        with hub.studio.lock:
            hub.studio.state["tasks"] = [task("T1", "review", "Fix the login flow", worker="worker-1-1",
                                              turn_status="error", result="boom: tests failed", finished_turn=now)]
            hub.studio.state["activity"] = [
                {"at": now + 1, "actor": "secretary", "kind": "notify", "text": "Please review the deploy"},
                {"at": now + 2, "actor": "lead", "kind": "review_stalled",
                 "text": "T1 验收需要你处理：再看看", "task_id": "T1"},
                {"at": now + 3, "actor": "autopilot", "kind": "goal_done",
                 "text": "自动运行目标完成（自主迭代）：1/1 个任务已完成", "source": "self"},
                {"at": now + 4, "actor": "autopilot", "kind": "error", "text": "检查上游失败：network down"},
            ]
            hub.studio.state["settings"]["autopilot"].update({"enabled": True, "upstream_enabled": False,
                                                               "self_enabled": False})
            hub.studio.rev += 1
        page.eval("window.freehandStudio.poll()")
        page.wait_for("__toasts.length === 5 && __desk.length === 5")
        toasts = "\n".join(page.eval("__toasts"))
        for text in ("Worker error: T1", "boom: tests failed", "Secretary: Please review the deploy",
                     "Review needs you: T1", "Autopilot goal done:", "Autopilot failed: 检查上游失败"):
            assert text in toasts, (text, toasts)
        titles = page.eval("__desk.map(n => n[0])")
        for text in ("Secretary · Studio notice", "Studio: worker error", "Studio: review needs you",
                     "Studio: Autopilot goal done", "Studio: Autopilot failed"):
            assert text in titles, (text, titles)
        assert page.eval("__attention") == 5
        bodies = page.eval("__desk.map(n => n[1])")
        assert any("Please review the deploy" in b for b in bodies)
        assert any("boom: tests failed" in b for b in bodies)
        assert any("1/1 个任务已完成" in b for b in bodies)

        # polling the same state again does not repeat the notifications
        with hub.studio.lock:
            hub.studio.rev += 1
        page.eval("window.freehandStudio.poll()")
        page.eval("new Promise(r => setTimeout(r, 250))")
        assert page.eval("__toasts.length === 5 && __desk.length === 5")

        # do-not-disturb silences new notifications
        hub.supervisor.state["prefs"]["dnd"] = True
        with hub.studio.lock:
            hub.studio.state["activity"].append(
                {"at": now + 5, "actor": "lead", "kind": "notify", "text": "Quiet notice"})
            hub.studio.rev += 1
        page.eval("window.freehandStudio.poll()")
        page.eval("new Promise(r => setTimeout(r, 250))")
        assert page.eval("__toasts.length === 5 && __desk.length === 5")
        assert not page.exceptions, page.exceptions
    finally:
        stop(httpd, srv)
