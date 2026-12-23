"""The Supervisor panel in a real browser: the sidebar entry, the view over the main area, cards, alerts and chat."""
from __future__ import annotations

import time

import browser_ui as ui
from fakes import FakeResponses, call, say
import test_web_e2e as e2e

chrome_page = e2e.chrome_page


def test_supervisor_panel_shows_live_sessions_alerts_and_chats_with_its_model(
        tmp_path, isolated_home, chrome_page):
    sid_box = {}

    def sup_reply(body):
        sid = sid_box["sid"]
        return [call("assess_session", 1, session_id=sid, health="working", summary="正在处理任务"),
                call("notify_user", 2, text="会话有进展", urgency="info", session_id=sid)]

    srv = FakeResponses([[say("Working on it.")], sup_reply, [say("它正在正常工作。")]])
    httpd = e2e._serve_page(tmp_path, srv, chrome_page)
    hub = httpd.RequestHandlerClass.hub
    try:
        page = chrome_page
        page.wait_for("Boolean(document.querySelector('#supervisor .i'))")
        assert not page.exceptions, page.exceptions
        page.eval("$('supervisor').click()")
        page.wait_for("!$('supervisor-view').hidden && document.querySelector('main').classList.contains('sup-open')"
                      " && Boolean(document.querySelector('.sup-empty'))")
        assert page.eval("$('supervisor').getAttribute('aria-current')") == "page"
        assert page.eval("!document.querySelector('.sup-auto input').checked") is False
        page.eval("document.querySelector('.sup-auto input').click()")           # auto checks off
        page.wait_for("Boolean(window.freehandSupervisor) && document.querySelector('.sup-auto input')"
                      ".checked === false")
        deadline = time.time() + 5
        while time.time() < deadline and hub.supervisor.state["prefs"]["auto"] is not False:
            time.sleep(0.05)
        assert hub.supervisor.state["prefs"]["auto"] is False
        page.eval("document.querySelector('.sup-close').click()")
        page.wait_for("$('supervisor-view').hidden && !document.querySelector('main').classList.contains('sup-open')")
        assert not page.eval("$('log').hidden") and page.eval("getComputedStyle($('log')).display") != "none"

        e2e._type(page, "fix the login bug")
        e2e._press(page, "Enter", 13)
        page.wait_for("view.session && view.state && !view.state.busy"
                      " && document.body.innerText.includes('Working on it.')")
        sid = page.eval("view.session")
        sid_box["sid"] = sid

        page.eval("$('supervisor').click()")
        page.wait_for("!$('supervisor-view').hidden && Boolean(document.querySelector('.sup-card'))")
        card = page.eval("document.querySelector('.sup-card').innerText")
        assert "fix the login bug" in card and "replied" in card
        assert page.eval("document.querySelector('.sup-card .sup-pill')") is None

        page.eval("document.querySelector('.sup-input').focus()")
        page.call("Input.insertText", {"text": "帮我看一下这个会话"})
        e2e._press(page, "Enter", 13)
        page.wait_for("document.querySelectorAll('.sup-msg.assistant').length === 1"
                      " && document.querySelector('.sup-msg.assistant').innerText.includes('它正在正常工作。')")
        assert page.eval("document.querySelector('.sup-msg.user').innerText") == "帮我看一下这个会话"
        page.wait_for("document.querySelector('.sup-card').innerText.includes('正在处理任务')")
        card = page.eval("document.querySelector('.sup-card').innerText")
        assert "working" in card and "Supervisor: 正在处理任务" in card
        alert = page.eval("document.querySelector('.sup-alert') && document.querySelector('.sup-alert').innerText")
        assert "会话有进展" in alert and "attention" not in alert
        assert page.eval("document.querySelector('#supervisor .badge').hidden") is False
        assert page.eval("document.querySelector('#supervisor .badge').textContent") == "1"
        assert page.eval("document.querySelector('.sup-input').value") == ""

        ui.review_screenshots(page, "supervisor-panel")

        page.eval("document.querySelector('.sup-ack').click()")
        page.wait_for("document.querySelector('#supervisor .badge').hidden")
        assert "已读" not in page.eval("document.querySelector('.sup-alert').className")
        page.wait_for("document.querySelector('.sup-alert').classList.contains('read')")

        page.eval("document.querySelector('.sup-card-title').click()")
        page.wait_for(f"$('supervisor-view').hidden && view.session === {sid!r}")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
