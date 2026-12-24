"""The Studio's ambient side panel in the conversation: header pill, compact monitor, expand and persistence."""
from __future__ import annotations

import json
import time

from fakes import FakeResponses
from freehand import studio
import test_web_e2e as e2e
import test_workbench as wb
from test_workbench import create
import test_web_workbench as webw

chrome_page = e2e.chrome_page
client = wb.client


def task(tid, status, title, worker="", **extra):
    now = time.time()
    item = {"id": tid, "seq": int(tid[1:]), "title": title, "detail": "", "status": status, "assignee": "",
            "worker": worker, "session": "", "created": now - 200, "started": 0.0, "finished": 0.0,
            "turn_open": False, "dispatched_at": 0.0, "result": "", "review_note": "", "turn_status": "",
            "iteration": "iter-1", "iteration_name": "迭代 1", "priority": "normal", "depends_on": [],
            "review_pending": False, "events": []}
    item.update(extra)
    return item


def test_studio_header_pill_compact_panel_and_expand(tmp_path, isolated_home, chrome_page, monkeypatch):
    monkeypatch.setattr(studio, "POLL_S", 60.0)          # keep the background tick from overwriting the fixture
    srv = FakeResponses([])                             # nothing in this view may call a model
    httpd = e2e._serve_page(tmp_path, srv, chrome_page)
    hub = httpd.RequestHandlerClass.hub
    page = chrome_page
    try:
        page.wait_for("Boolean(document.querySelector('.head-tools .stu-head-pill'))")
        page.wait_for("document.querySelector('.stu-head-count').textContent === '0/2'")
        assert page.eval("document.querySelector('.stu-head-label').textContent") == "Studio"
        assert page.eval("$('drawer').hidden && document.querySelector('.stu-head-pill').getAttribute"
                         "('aria-pressed') === 'false'")

        now = time.time()
        with hub.studio.lock:
            hub.studio.state["name"] = "studio-demo"
            hub.studio.state["tasks"] = [
                task("T1", "doing", "Fix the login flow", worker="worker-1-1", started=now - 40),
                task("T2", "review", "Write the docs", worker="worker-2-1", result="docs ready",
                     started=now - 100, finished_turn=now - 10),
                task("T3", "todo", "Ship it", depends_on=["T2"]),
            ]
            hub.studio.state["approvals"] = [{"id": "ap-1", "at": now, "kind": "plan",
                                             "tasks": [{"title": "Plan A"}], "note": "", "status": "pending"}]
            hub.studio.state["group"] = [{"id": "g1", "at": now - 5, "from": "lead",
                                          "text": "Group update: hello"}]
            hub.studio.state["subagents"] = [
                {"id": "S1", "at": now - 60, "goal": "find the tests", "task_id": "", "status": "running",
                 "report": "", "finished": 0.0, "started": now - 30, "step": 2, "tools": ["list_files", "search"]},
                {"id": "S2", "at": now - 120, "goal": "read the board", "task_id": "T1", "status": "done",
                 "report": "Board has three tasks.", "finished": now - 90, "started": now - 110, "step": 1,
                 "tools": ["read_file"]},
            ]
            hub.studio.state["settings"]["autopilot"].update({"enabled": True, "upstream_enabled": False,
                                                               "self_enabled": False})
            hub.studio.worker_live = {
                "worker-1-1": {"id": "worker-1-1", "state": "running", "task_id": "T1", "steps": 3,
                               "cost": 0.12, "doing": "running command: pytest", "session": ""},
                "worker-2-1": {"id": "worker-2-1", "state": "review", "task_id": "T2", "steps": 1,
                               "cost": 0.0, "doing": "", "session": ""},
            }
            hub.studio.rev += 1
        page.eval("window.freehandStudio.poll()")
        page.wait_for("document.querySelector('.stu-head-count').textContent === '1/2'"
                      " && document.querySelector('.stu-head-badge').textContent === '2'")
        assert page.eval("document.querySelector('.stu-head-pill .stu-dot').classList.contains('running')")

        page.eval("document.querySelector('.stu-head-pill').click()")
        page.wait_for("!$('drawer').hidden && document.querySelector('.stu-head-pill').getAttribute"
                      "('aria-pressed') === 'true'")
        assert page.eval("document.querySelector('.drawer-tabs button.on').textContent") == "Studio"
        page.wait_for("Boolean(document.querySelector('.stu-rail'))"
                      " && Boolean(document.querySelector('.stu-rail-title'))")
        assert "studio-demo" in page.eval("document.querySelector('.stu-rail-title').innerText")
        rail = page.eval("document.querySelector('.stu-rail').innerText")
        for text in ("1/2 running", "1 queued", "1 approvals", "1 to review", "autopilot working",
                     "Lead", "Secretary", "Project manager", "Supervisor", "work-group-1", "worker-1-1",
                     "T1 · Fix the login flow", "Group update: hello", "Subagents", "1 active · 2"):
            assert text in rail, (text, rail)
        assert page.eval("document.querySelector('.stu-rail-subagents').open === false"
                         " && !document.querySelector('.stu-rail-sub').checkVisibility()")
        page.eval("document.querySelector('.stu-rail-sub-sum').click()")
        page.wait_for("document.querySelector('.stu-rail-subagents').open === true"
                      " && document.querySelector('.stu-rail-sub').checkVisibility()")
        assert page.eval("document.querySelectorAll('.stu-rail-sub').length") == 2
        subs = page.eval("document.querySelector('.stu-rail-sub-list').innerText")
        assert "find the tests" in subs and "list_files → search" in subs
        assert "Board has three tasks." in subs

        page.eval("document.querySelector('.stu-rail-expand').click()")
        page.wait_for("!$('studio-view').hidden && $('drawer').hidden"
                      " && document.querySelector('main').classList.contains('stu-open')")
        assert page.eval("document.querySelector('.stu-head-pill').getAttribute('aria-pressed')") == "false"
        assert "T1" in page.eval("document.querySelector('.stu-col[data-col=\"doing\"]').innerText")
        page.eval("document.querySelector('.stu-close').click()")
        page.wait_for("$('studio-view').hidden && !document.querySelector('main').classList.contains('stu-open')")

        # the header pill reopens the rail; an attention chip jumps to the full Studio's approvals panel
        page.eval("document.querySelector('.stu-head-pill').click()")
        page.wait_for("!$('drawer').hidden && Boolean(document.querySelector('.stu-rail'))")
        page.eval("(() => { const b = [...document.querySelectorAll('.stu-rail-chip')]"
                  ".find(x => x.textContent.includes('approvals')); b.click(); })()")
        page.wait_for("!$('studio-view').hidden && $('drawer').hidden")
        page.wait_for("Boolean(document.querySelector('.stu-approval'))")
        assert "Plan A" in page.eval("document.querySelector('.stu-approval').innerText")
        page.eval("document.querySelector('.stu-close').click()")
        page.wait_for("$('studio-view').hidden")

        # narrow windows keep the pill reachable and never overflow; the label folds away
        page.set_viewport(390, 700)
        assert page.eval("document.querySelectorAll('.head-tools button').length === 4")
        assert page.eval("document.querySelector('.stu-head-pill').checkVisibility()")
        assert page.eval("getComputedStyle(document.querySelector('.stu-head-label')).display") == "none"
        assert page.eval("document.documentElement.scrollWidth <= innerWidth")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_studio_side_panel_survives_session_switches(client, chrome_page):
    sid1 = create(client)
    sid2 = create(client, True)
    webw.start(chrome_page, client, sid1)
    page = chrome_page
    page.wait_for("Boolean(document.querySelector('.stu-head-pill'))")
    page.eval("document.querySelector('.stu-head-pill').click()")
    page.wait_for("!$('drawer').hidden && Boolean(document.querySelector('.stu-rail'))"
                  " && document.querySelector('.drawer-tabs button.on')?.textContent === 'Studio'")

    page.eval(f"openSession({json.dumps(sid2)})")
    page.wait_for(f"view.session === {json.dumps(sid2)} && !view.reconnecting")
    assert page.eval("!$('drawer').hidden && document.querySelector('.drawer-tabs button.on').textContent"
                     " === 'Studio'")

    # the other side-panel tabs still belong to the conversation and close when it changes
    page.eval("freehandPanels.openPanel('files')")
    page.wait_for("document.querySelector('.drawer-tabs button.on')?.textContent === 'Files'"
                  " && Boolean(document.querySelector('.workbench[data-section=files]'))")
    page.eval(f"openSession({json.dumps(sid1)})")
    page.wait_for(f"view.session === {json.dumps(sid1)} && $('drawer').hidden")

    # a new conversation keeps the Studio panel, and the panel toggle remembers the Studio tab
    page.eval("document.querySelector('.stu-head-pill').click()")
    page.wait_for("!$('drawer').hidden && Boolean(document.querySelector('.stu-rail'))")
    page.eval("clearSession()")
    page.wait_for("view.session === null && !$('drawer').hidden && Boolean(document.querySelector('.stu-rail'))")
    page.eval("closeDrawer(); keep('freehand.panelTab', 'studio'); document.querySelector('.panel-toggle').click()")
    page.wait_for("!$('drawer').hidden && Boolean(document.querySelector('.stu-rail'))"
                  " && document.querySelector('.drawer-tabs button.on')?.textContent === 'Studio'")
    page.eval("freehandPanels.openPanel('files')")
    page.wait_for("Boolean(document.querySelector('.workbench[data-section=files]'))")
    page.eval("clearSession()")
    page.wait_for("$('drawer').hidden")
    assert not page.exceptions, page.exceptions
