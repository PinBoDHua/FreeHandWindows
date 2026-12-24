"""Supervisor merged into Studio: alerts, approvals and activity show up in the one workbench."""
from __future__ import annotations

import time

import test_web_e2e as e2e
from fakes import FakeResponses, say

chrome_page = e2e.chrome_page


def test_supervisor_alert_and_approval_flow_through_the_studio_panel(tmp_path, isolated_home, chrome_page):
    srv = FakeResponses([[say("Working on it.")], [say("Approved reply.")]])
    httpd = e2e._serve_page(tmp_path, srv, chrome_page)
    hub = httpd.RequestHandlerClass.hub
    page = chrome_page
    try:
        page.wait_for("Boolean(document.querySelector('#studio .i'))")
        e2e._type(page, "fix the login bug")
        e2e._press(page, "Enter", 13)
        page.wait_for("view.session && view.state && !view.state.busy"
                      " && document.body.innerText.includes('Working on it.')")
        sid = page.eval("view.session")

        page.eval("$('studio').click()")
        page.wait_for("!$('studio-view').hidden && document.querySelectorAll('.stu-team .stu-card').length >= 5")

        # the supervisor's alert arrives through the studio snapshot: badge, feed and the supervisor tab
        hub.supervisor._tool("notify_user", {"text": "会话有进展", "urgency": "attention", "session_id": sid})
        page.eval("window.freehandStudio.poll()")
        page.wait_for("document.querySelector('#studio .badge').hidden === false"
                      " && document.querySelector('#studio .badge').textContent === '1'")
        page.eval("document.querySelector('.stu-tab[data-tab=\"supervisor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-sv-alert').length === 1")
        assert "会话有进展" in page.eval("document.querySelector('.stu-sv-alert').innerText")
        page.wait_for("document.querySelectorAll('.stu-sv-session').length >= 1")
        assert "fix the login bug" in page.eval("document.querySelector('.stu-panel:not([hidden])').innerText")
        page.eval("document.querySelector('.stu-tab[data-tab=\"approvals\"]').click()")

        # an action the supervisor asks for (confirm mode) shows up in the studio's approvals list
        asked = hub.supervisor._tool("send_to_session", {"session_id": sid, "text": "continue please"})
        assert "pending_confirmation" in asked
        page.eval("window.freehandStudio.poll()")
        page.wait_for("Boolean(document.querySelector('.stu-approval.supervisor'))")
        text = page.eval("document.querySelector('.stu-approval.supervisor').innerText")
        assert "continue please" in text and "supervisor" in text
        page.wait_for("document.querySelector('#studio .badge').textContent === '2'")
        page.eval("document.querySelector('.stu-approval.supervisor .stu-allow').click()")
        deadline = time.time() + 8
        while time.time() < deadline and not (hub.supervisor.state["approvals"]
                                              and hub.supervisor.state["approvals"][-1].get("status") == "done"):
            time.sleep(0.05)
        assert hub.supervisor.state["approvals"][-1]["status"] == "done"
        page.wait_for("document.querySelector('.stu-approval.supervisor') === null")
        c = hub.controller(sid)
        deadline = time.time() + 8
        while time.time() < deadline and c.busy:
            time.sleep(0.05)
        from freehand.control import history
        assert any(e.get("text") == "Approved reply." for e in history(c.dir))

        # the unified feed carries both the alert and what the supervisor did
        page.eval("document.querySelector('.stu-tab[data-tab=\"feed\"]').click()")
        page.wait_for("document.querySelector('.stu-activity') !== null")
        deadline = time.time() + 5
        acts = ""
        while time.time() < deadline:
            acts = page.eval("document.querySelector('.stu-activity').innerText")
            if "会话有进展" in acts and "continue please" in acts:
                break
            page.eval("new Promise(r => setTimeout(r, 100))")
            page.eval("window.freehandStudio.poll()")
        assert "会话有进展" in acts and "continue please" in acts

        # dismiss the alert in the supervisor tab: the badge drops to zero
        page.eval("document.querySelector('.stu-tab[data-tab=\"supervisor\"]').click()")
        page.wait_for("document.querySelectorAll('.stu-sv-alert').length === 1")
        page.eval("""(() => {
            const b = [...document.querySelectorAll('.stu-sv-alert button')]
                .find(x => x.textContent === 'Dismiss' || x.textContent === '知道了');
            b.click();
        })()""")
        page.wait_for("document.querySelector('#studio .badge').hidden === true")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
