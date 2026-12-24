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

        # a task added by hand through the inline form lands on the board
        page.eval("document.querySelector('.stu-add-task').click()")
        page.wait_for("!document.querySelector('.stu-add-form').hidden")
        page.eval("(() => { const i = document.querySelector('.stu-add-form .stu-input');"
                  " i.value = 'Manual task'; i.dispatchEvent(new Event('input', {bubbles: true})); })()")
        page.eval("document.querySelector('.stu-add-form .btn.ink').click()")
        page.wait_for("document.querySelector('.stu-add-form').hidden")
        deadline = 0
        while deadline < 100 and len(hub.studio.state["tasks"]) < 2:
            page.eval("new Promise(r => setTimeout(r, 50))")
            deadline += 1
        assert len(hub.studio.state["tasks"]) == 2
        assert hub.studio.state["tasks"][1]["title"] == "Manual task"

        # monitor tab: live cards for the lead, the secretary and both workers
        page.eval("document.querySelector('.stu-tab[data-tab=\"monitor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-mon-card').length >= 4")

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
        # the side panel has a fixed comfortable width on a wide window
        width = page.eval("document.querySelector('.stu-side').getBoundingClientRect().width")
        assert 360 <= width <= 460, width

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
