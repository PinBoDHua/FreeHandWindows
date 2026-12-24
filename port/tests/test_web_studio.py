"""The Studio panel in a real browser: sidebar entry, lead chat, plan approval, board, worker session, settings."""
from __future__ import annotations

import browser_ui as ui
from fakes import FakeResponses, call, say
import test_web_e2e as e2e

chrome_page = e2e.chrome_page


def test_studio_panel_plan_approval_worker_and_board(tmp_path, isolated_home, chrome_page):
    srv = FakeResponses([
        [call("propose_tasks", 1, tasks=[{"title": "Create hello.txt", "detail": "Write hi into hello.txt"}],
              note="one small task")],
        [say("我提议一个任务：创建 hello.txt，等你批准。")],
        [call("bash", 1, command="echo hi > hello.txt")],
        [say("Created hello.txt with hi.")],
        [call("accept_task", 1, task_id="T1", summary="已创建 hello.txt"), say("任务完成。")],
        [say("T1 已完成。")],
    ])
    httpd = e2e._serve_page(tmp_path, srv, chrome_page)
    hub = httpd.RequestHandlerClass.hub
    page = chrome_page
    try:
        page.wait_for("Boolean(document.querySelector('#studio .i'))")
        assert page.eval("document.querySelector('#supervisor') === null")
        page.eval("$('studio').click()")
        page.wait_for("!$('studio-view').hidden && document.querySelector('main').classList.contains('stu-open')"
                      " && document.querySelectorAll('.stu-team .stu-card').length >= 5")
        assert page.eval("$('studio').getAttribute('aria-current')") == "page"
        team = page.eval("document.querySelector('.stu-team').innerText")
        assert "Supervisor" in team and "Lead" in team and "Secretary" in team
        assert "Project management" in team
        assert "work-group-1" in team and "worker-1-1" in team and "worker-2-1" in team
        # the empty board shows its hint; the composer is pinned to the side panel on the default tab
        assert page.eval("Boolean(document.querySelector('.stu-hint')) && !document.querySelector('.stu-hint').hidden")
        assert page.eval("document.querySelectorAll('.stu-composer').length === 1")
        assert page.eval("document.querySelector('.stu-chat-input') !== null")
        assert page.eval("document.querySelector('.stu-tab[data-tab=\"feed\"]').getAttribute('aria-selected')"
                         " === 'true'")

        page.eval("document.querySelector('.stu-chat-input').focus()")
        page.call("Input.insertText", {"text": "创建一个 hello.txt，内容是 hi"})
        e2e._press(page, "Enter", 13)
        page.wait_for("document.querySelector('.stu-msg.lead') !== null"
                      " && document.querySelector('.stu-msg.lead').innerText.includes('等你批准')")
        page.wait_for("document.querySelector('#studio .badge').hidden === false")
        assert page.eval("document.querySelector('#studio .badge').textContent") == "1"
        assert page.eval("document.querySelectorAll('.stu-task').length") == 0

        page.eval("document.querySelector('.stu-tab[data-tab=\"approvals\"]').click()")
        page.wait_for("Boolean(document.querySelector('.stu-approval'))")
        text = page.eval("document.querySelector('.stu-approval').innerText")
        assert "Create hello.txt" in text and "1 task" in text
        ui.review_screenshots(page, "studio-board")
        page.eval("document.querySelector('.stu-allow').click()")

        page.wait_for("document.querySelectorAll('.stu-col[data-col=\"done\"] .stu-task').length === 1", 20000)
        page.wait_for("document.querySelector('#studio .badge').hidden === true")
        card = page.eval("document.querySelector('.stu-col[data-col=\"done\"] .stu-task').innerText")
        assert "T1" in card and "已创建 hello.txt" in card
        assert page.eval("document.querySelector('.stu-col[data-col=\"done\"] .stu-task-events summary') !== null")
        assert (tmp_path / "hello.txt").read_text().strip() == "hi"
        task = hub.studio.state["tasks"][0]
        assert task["status"] == "done" and task["worker"] == "worker-1-1"
        assert page.eval("document.querySelector('.stu-hint').hidden") is True
        assert page.eval("document.querySelector('.stu-new-iter') !== null")
        # phase 2 UI: the board's other views, the project manager card and the group chat toggle
        assert page.eval("document.querySelectorAll('.stu-board-tabs .stu-board-tab').length") == 3
        assert page.eval("document.querySelector('.stu-pm-run') !== null")
        page.eval("document.querySelector('.stu-board-tab[data-board=\"worktrees\"]').click()")
        page.wait_for("!document.querySelector('.stu-gitview').hidden")
        assert "git" in page.eval("document.querySelector('.stu-gitview').innerText").lower()
        page.eval("document.querySelector('.stu-board-tab[data-board=\"board\"]').click()")
        page.wait_for("document.querySelector('.stu-gitview').hidden")
        page.eval("document.querySelector('.stu-tab[data-chat=\"group\"]').click()")
        page.wait_for("!document.querySelector('.stu-group-chat').hidden")
        page.eval("document.querySelector('.stu-tab[data-chat=\"lead\"]').click()")

        # the roster folds away to give the board the height, and the task menu keeps a card to one line of controls
        page.eval("document.querySelector('.stu-team-toggle').click()")
        page.wait_for("document.querySelector('.stu-team').hidden")
        assert page.eval("document.querySelector('.stu-team-toggle').getAttribute('aria-expanded')") == "false"
        page.eval("document.querySelector('.stu-team-toggle').click()")
        page.wait_for("!document.querySelector('.stu-team').hidden")
        page.eval("document.querySelector('.stu-task .stu-more-sum').click()")
        page.wait_for("document.querySelector('.stu-task .stu-more[open]') !== null")
        assert page.eval("document.querySelectorAll('.stu-task .stu-more-menu button').length >= 2")
        e2e._press(page, "Escape", 27)                       # closes the menu, not the Studio
        page.wait_for("document.querySelector('.stu-task .stu-more[open]') === null")
        assert page.eval("!$('studio-view').hidden")

        # a task added by hand through the inline form lands on the board
        page.eval("document.querySelector('.stu-add-task').click()")
        page.wait_for("!document.querySelector('.stu-add-form').hidden")
        assert page.eval("document.querySelector('.stu-add-form .stu-add-priority').options.length") == 3
        page.eval("(() => { const i = document.querySelector('.stu-add-form .stu-input');"
                  " i.value = 'Manual task'; i.dispatchEvent(new Event('input', {bubbles: true}));"
                  " const p = document.querySelector('.stu-add-form .stu-add-priority');"
                  " p.value = 'high'; p.dispatchEvent(new Event('change', {bubbles: true})); })()")
        page.eval("document.querySelector('.stu-add-form .btn.ink').click()")
        page.wait_for("document.querySelector('.stu-add-form').hidden")
        deadline = 0
        while deadline < 100 and not (len(hub.studio.state["tasks"]) >= 2
                                      and hub.studio.state["tasks"][1].get("priority") == "high"):
            page.eval("new Promise(r => setTimeout(r, 50))")
            deadline += 1
        assert len(hub.studio.state["tasks"]) == 2
        assert hub.studio.state["tasks"][1]["title"] == "Manual task"
        assert hub.studio.state["tasks"][1]["priority"] == "high"
        page.wait_for("document.querySelector('.stu-pill.prio-high') !== null")

        # monitor tab: live work cards for every role, both workers and subagents, with standby reasons
        assert page.eval("document.querySelector('.stu-work-panel') !== null")
        page.eval("document.querySelector('.stu-tab[data-tab=\"monitor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-mon-card').length >= 4")
        page.wait_for("document.querySelectorAll('.stu-reset-worker').length >= 1")
        page.wait_for("document.querySelector('.stu-mon-summary') !== null")
        mon_text = page.eval("document.querySelector('.stu-mon-summary').parentElement.innerText")
        assert "实时干活面板" in mon_text or "Live work panel" in mon_text
        assert "监工" in mon_text or "Supervisor" in mon_text
        assert "项目管理" in mon_text or "Project management" in mon_text
        assert "待命" in mon_text or "standby" in mon_text

        # settings tab: roomy form cards, the workspace field has the path (not an element), selects filled
        assert "object HTMLInputElement" not in page.eval("document.body.innerText")
        # the supervisor tab lives inside the studio now
        page.eval("document.querySelector('.stu-tab[data-tab=\"supervisor\"]').click()")
        page.wait_for("Boolean(document.querySelector('.stu-sv'))")
        sv_text = page.eval("document.querySelector('.stu-tab[data-tab=\"supervisor\"]') !== null"
                            " ? document.querySelector('.stu-sv-head').innerText : ''")
        assert "Supervisor" in sv_text
        assert page.eval("document.querySelectorAll('.stu-sv-controls .stu-seg button').length") == 3
        assert "object HTMLInputElement" not in page.eval("document.body.innerText")

        page.eval("document.querySelector('.stu-tab[data-tab=\"settings\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-role-row').length === 7")
        assert page.eval("document.querySelector('.stu-role-row select[data-role=\"supervisor\"]') !== null")
        assert page.eval("document.querySelector('.stu-role-row select.stu-effort[data-role=\"lead\"]').value"
                         " === 'max'")
        assert page.eval("[...document.querySelector('.stu-role-row select.stu-effort[data-role=\"lead\"]')"
                         ".options].some(o => o.value === 'max')")
        assert page.eval("document.querySelector('.stu-seg[aria-label=\"Supervisor permission mode\"]') !== null")
        page.wait_for("document.querySelector('.stu-role-row select[data-role=\"lead\"]').options.length >= 2")
        assert page.eval("document.querySelector('.stu-role-row select[data-role=\"lead\"]').value") == ""
        ws_val = page.eval("(() => { const i = [...document.querySelectorAll('.stu-input')].find("
                           "x => x.getAttribute('aria-label') === 'Workspace folder'); return i ? i.value : null; })()")
        assert ws_val == str(tmp_path.resolve())
        page.wait_for("document.querySelector('.stu-seg[aria-label=\"Concurrency limit\"]') !== null")
        page.eval("document.querySelector('.stu-seg[aria-label=\"Concurrency limit\"] [data-value=\"3\"]').click()")
        deadline = 0
        while deadline < 100 and hub.studio.state["settings"]["concurrency"] != 3:
            page.eval("new Promise(r => setTimeout(r, 50))")
            deadline += 1
        assert hub.studio.state["settings"]["concurrency"] == 3
        # the conversation panel folds to its icons on the management views, and unfolds on the board
        width = page.eval("document.querySelector('.stu-side').getBoundingClientRect().width")
        assert 30 <= width <= 60, width
        assert page.eval("document.querySelector('.stu-side').classList.contains('folded')")
        page.eval("document.querySelector('.stu-tab[data-tab=\"board\"]').click()")
        page.wait_for("!document.querySelector('.stu-side').classList.contains('folded')")
        width = page.eval("document.querySelector('.stu-side').getBoundingClientRect().width")
        assert 360 <= width <= 460, width
        page.eval("document.querySelector('.stu-tab[data-tab=\"settings\"]').click()")
        page.wait_for("document.querySelector('.stu-side').classList.contains('folded')")

        page.eval("document.querySelector('.stu-tab[data-tab=\"history\"]').click()")
        page.wait_for("Boolean(document.querySelector('.stu-hist'))")
        assert "T1" in page.eval("document.querySelector('.stu-hist').innerText")
        page.eval("document.querySelector('.stu-tab[data-tab=\"feed\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-act').length >= 3")
        acts = page.eval("document.querySelector('.stu-activity').innerText")
        assert "已创建 hello.txt" in acts or "验收" in acts

        page.eval("document.querySelector('.stu-close').click()")
        page.wait_for("$('studio-view').hidden && !document.querySelector('main').classList.contains('stu-open')")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()


def test_studio_board_shows_priority_blocked_dependency_history_and_reset(tmp_path, isolated_home, chrome_page):
    import time
    srv = FakeResponses([])                                  # nothing in this view may call a model
    httpd = e2e._serve_page(tmp_path, srv, chrome_page)
    hub = httpd.RequestHandlerClass.hub
    page = chrome_page
    try:
        now = time.time()
        with hub.studio.lock:
            hub.studio.state["tasks"] = [
                {"id": "T1", "seq": 1, "title": "Finish the API", "detail": "", "status": "review",
                 "assignee": "", "worker": "worker-1-1", "session": "", "created": now - 60,
                 "started": now - 50, "finished": 0.0, "turn_open": False, "dispatched_at": 0.0,
                 "result": "done", "review_note": "", "turn_status": "replied", "iteration": "iter-1",
                 "iteration_name": "迭代 1", "priority": "normal", "depends_on": [], "review_pending": False,
                 "events": [{"at": now - 50, "kind": "created", "text": "created T1"}]},
                {"id": "T2", "seq": 2, "title": "Write docs for it", "detail": "", "status": "todo",
                 "assignee": "", "worker": "", "session": "", "created": now - 30, "started": 0.0,
                 "finished": 0.0, "turn_open": False, "dispatched_at": 0.0, "result": "", "review_note": "",
                 "turn_status": "", "iteration": "iter-1", "iteration_name": "迭代 1", "priority": "high",
                 "depends_on": ["T1"], "review_pending": False,
                 "events": [{"at": now - 30, "kind": "created", "text": "created T2"}]},
            ]
            hub.studio.state["settings"]["autopilot"].update({"upstream_enabled": False,
                                                              "self_enabled": False})
            hub.studio.rev += 1
        page.wait_for("Boolean(document.querySelector('#studio .i'))")
        page.eval("$('studio').click()")
        page.wait_for("document.querySelectorAll('.stu-task').length === 2")
        blocked = page.eval("document.querySelector('.stu-task-blocked').innerText")
        assert "T1" in blocked
        assert page.eval("document.querySelector('.stu-task .stu-pill.prio-high') !== null")
        counts = page.eval("document.querySelector('.stu-counts').innerText")
        assert "blocked" in counts.lower() or "等待依赖" in counts
        assert page.eval("document.querySelectorAll('.stu-task-events summary').length") >= 2
        page.eval("document.querySelector('.stu-task-events summary').click()")
        page.wait_for("document.querySelector('.stu-task-event') !== null")
        page.eval("document.querySelector('.stu-tab[data-tab=\"monitor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-reset-worker').length >= 1")
        page.eval("document.querySelector('.stu-tab[data-tab=\"auto\"]').click()")
        page.wait_for("document.querySelector('.stu-auto-check') !== null"
                      " && document.querySelector('.stu-auto-iterate') !== null")
        auto_head = page.eval("document.querySelector('.stu-auto-head').innerText")
        assert "Autopilot" in auto_head or "自动运行" in auto_head
        assert page.eval("document.querySelectorAll('.stu-auto-num').length") == 2
        page.eval("document.querySelector('.stu-auto-on input').click()")
        deadline = 0
        while deadline < 100 and not hub.studio.state["settings"]["autopilot"].get("enabled"):
            page.eval("new Promise(r => setTimeout(r, 50))")
            deadline += 1
        assert hub.studio.state["settings"]["autopilot"]["enabled"] is True
        page.wait_for("!document.querySelector('.stu-chip.auto').hidden")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
