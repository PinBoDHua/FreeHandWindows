"""The Supervisor panel in a real browser: sidebar entry, live cards, approvals, alerts, settings, chat."""
from __future__ import annotations

import time

import browser_ui as ui
from fakes import FakeResponses, call, say
import test_web_e2e as e2e

chrome_page = e2e.chrome_page


def set_value(page, selector, value):
    page.eval(f"(() => {{ const n = document.querySelector({selector!r}); n.value = {value!r};"
              " n.dispatchEvent(new Event('input', {bubbles: true})); n.dispatchEvent(new Event('change', "
              "{bubbles: true})); })()")


def test_supervisor_panel_shows_live_sessions_alerts_and_chats_with_its_model(
        tmp_path, isolated_home, chrome_page):
    sid_box = {}

    def sup_reply(body):
        sid = sid_box["sid"]
        return [call("assess_session", 1, session_id=sid, health="working", summary="正在处理任务"),
                call("notify_user", 2, text="会话有进展", urgency="info", session_id=sid)]

    srv = FakeResponses([[say("Working on it.")], sup_reply, [say("它正在正常工作。")], [say("Approved reply.")]])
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
        assert page.eval("document.querySelector('.sup-seg [data-mode=\"confirm\"]').getAttribute('aria-pressed')"
                         " === 'true'")                                        # the default mode asks first
        page.eval("document.querySelector('.sup-auto input').click()")       # auto checks off
        page.wait_for("document.querySelector('.sup-auto input').checked === false")
        deadline = time.time() + 5
        while time.time() < deadline and hub.supervisor.state["prefs"]["auto"] is not False:
            time.sleep(0.05)
        assert hub.supervisor.state["prefs"]["auto"] is False

        # settings: the supervisor's own model select is filled from the connections
        page.eval("document.querySelector('.sup-gear').click()")
        page.wait_for("!document.querySelector('.sup-settings').hidden")
        page.wait_for("document.querySelector('.sup-select').options.length >= 2")
        page.wait_for("!document.querySelector('.sup-settings').hidden")
        page.eval("document.querySelector('.sup-gear').click()")
        page.wait_for("document.querySelector('.sup-settings').hidden")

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

        ui.review_screenshots(page, "supervisor-panel-v2")

        page.eval("document.querySelector('.sup-alert [data-act=\"dismiss\"]').click()")
        page.wait_for("document.querySelector('#supervisor .badge').hidden")
        page.wait_for("document.querySelector('.sup-alert').classList.contains('read')")

        # an action requested in the confirm mode waits for the person's OK, then runs when allowed
        asked = hub.supervisor._tool("send_to_session", {"session_id": sid, "text": "continue please"})
        assert "pending_confirmation" in asked
        page.eval("window.freehandSupervisor.poll()")
        page.wait_for("Boolean(document.querySelector('.sup-approval'))"
                      " && document.querySelectorAll('.sup-allow').length === 1")
        assert not hub.controller(sid).busy
        page.eval("document.querySelector('.sup-allow').click()")
        page.wait_for("$('supervisor-view').hidden === false && document.querySelector('.sup-approval') === null")
        deadline = time.time() + 5
        while time.time() < deadline and not (hub.supervisor.state["approvals"]
                                              and hub.supervisor.state["approvals"][-1].get("status") == "done"):
            time.sleep(0.05)
        assert hub.supervisor.state["approvals"][-1]["status"] == "done"
        page.wait_for("document.querySelector('.sup-feed-row').innerText.includes('continue please')")

        # the session search narrows the cards
        set_value(page, ".sup-search", "zzz-no-such-session")
        page.wait_for("document.querySelector('.sup-card') === null")
        set_value(page, ".sup-search", "")
        page.wait_for("Boolean(document.querySelector('.sup-card'))")

        page.eval("document.querySelector('.sup-card-title').click()")
        page.wait_for(f"$('supervisor-view').hidden && view.session === {sid!r}")
        assert not page.exceptions, page.exceptions
    finally:
        httpd.shutdown()
        httpd.server_close()
        srv.close()
