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
        page.eval("$('studio').click()")
        page.wait_for("!$('studio-view').hidden && document.querySelector('main').classList.contains('stu-open')"
                      " && document.querySelectorAll('.stu-team .stu-card').length >= 4")
        assert page.eval("$('studio').getAttribute('aria-current')") == "page"
        assert page.eval("document.querySelectorAll('.stu-input, .stu-chat-input').length >= 1")
        assert "*" not in page.eval("document.querySelector('.stu-team').innerText")
        team = page.eval("document.querySelector('.stu-team').innerText")
        assert "Lead" in team and "Secretary" in team and "Project management" in team
        assert "work-group-1" in team
        assert "worker-1-1" in team and "worker-2-1" in team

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
        page.wait_for("document.querySelector('.stu-team').innerText.includes('work-group-1')")

        page.eval("document.querySelector('.stu-tab[data-tab=\"monitor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-role-row').length === 6")
        page.eval("""(() => {
            const row = [...document.querySelectorAll('.stu-set-row')].find(
                r => r.querySelector('.stu-set-label').textContent.includes('Concurrency limit'));
            row.querySelector('.stu-seg [data-value="3"]').click();
        })()""")
        page.wait_for("document.querySelector('.stu-tab[data-tab=\"monitor\"]') !== null")
        deadline = 0
        while deadline < 100 and hub.studio.state["settings"]["concurrency"] != 3:
            page.eval("new Promise(r => setTimeout(r, 50))")
            deadline += 1
        assert hub.studio.state["settings"]["concurrency"] == 3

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
