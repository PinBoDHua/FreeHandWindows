"""Desktop language, menu and service-update UI in the real page, without a model call."""
import json
from pathlib import Path

import pytest

from browser_ui import click, key, review_screenshots
from test_no_project import record
import test_web_e2e as e2e
from test_web_workbench import start
import test_workbench as wb

chrome_page = e2e.chrome_page
client = wb.client


def test_windows_application_menu_opens_from_the_header(client, chrome_page):
    chrome_page.call("Page.addScriptToEvaluateOnNewDocument", {
        "source": "window.freehandDesktop = { platform: 'win32', "
                  "async setMenuLanguage(value) { window.nativeLanguage = value; }, showAppMenu(x, y) {"
                  "window.menuPoint = [x, y]; return new Promise(resolve => { window.closeAppMenu = resolve; }); } };",
    })
    start(chrome_page, client, wb.create(client, True))
    assert chrome_page.eval("window.nativeLanguage") == "zh"
    assert chrome_page.eval("input.placeholder") == "问个问题，或描述你想完成的任务"
    assert chrome_page.eval("input.getAttribute('aria-label')") == "发给模型的消息"
    chrome_page.eval("$('app-menu').focus()")
    button = "$('app-menu')"
    assert chrome_page.eval(f"{button}.getAttribute('aria-label')") == "应用菜单"
    assert chrome_page.eval(f"{button}.closest('.head-tools') !== null")
    for activate in (lambda: key(chrome_page, "Enter"), lambda: click(chrome_page, "#app-menu")):
        activate()
        chrome_page.wait_for(f"{button}.getAttribute('aria-expanded') === 'true' && Boolean(window.menuPoint)")
        assert chrome_page.eval(f"menuPoint[1] > {button}.getBoundingClientRect().bottom")
        chrome_page.eval("closeAppMenu()")
        chrome_page.wait_for(f"{button}.getAttribute('aria-expanded') === 'false'")
    chrome_page.eval("void openSettings('appearance')")
    language = "document.querySelector('[data-language-choice]')"
    chrome_page.wait_for(f"{language}?.value === 'zh'")
    chrome_page.eval(f"{language}.value = 'en'; {language}.dispatchEvent(new Event('change'))")
    chrome_page.wait_for(f"{language}?.value === 'en' && document.activeElement === {language}")
    assert chrome_page.eval("window.nativeLanguage") == "en"
    assert chrome_page.eval(f"{button}.getAttribute('aria-label')") == "Application menu"
    assert chrome_page.eval("input.placeholder") == "Ask anything, or describe a task"
    assert chrome_page.eval("window.freehandStorage.flush()")
    chrome_page.call("Page.reload")
    chrome_page.wait_for("!document.querySelector('dialog[open]') && window.nativeLanguage === 'en'")


@pytest.mark.parametrize("language", ["en", "zh"])
def test_pending_desktop_update_notice_in_the_real_page(client, chrome_page, language):
    sid = wb.create(client, True)
    controller = client.hub.controller(sid)
    record(controller.dir, "后台服务更新演示" if language == "zh" else "Background service update demo")
    controller.busy = True
    try:
        start(chrome_page, client, sid)
        chrome_page.set_viewport(1280, 860)
        chrome_page.eval(f"freehandLanguage({json.dumps(language)})")
        chrome_page.eval("show({type:'user',text:'请检查桌面应用更新后的后台服务。',n:0}); "
                         "show({type:'assistant',text:'正在检查后台服务。更新会等待当前任务完成，不会中断执行。'}); "
                         "setInput('任务完成后，请继续检查更新结果。'); keepDraft()")
        source = (Path(__file__).resolve().parents[1] / "desktop" / "main.js").read_text()
        notice = source.split("function showServiceUpdate() {", 1)[1].split("\n}", 1)[0]
        # Evaluate the launcher's exact renderer script: a mock translation helper could hide a missing page API.
        chrome_page.eval("(() => { const serviceStale = true; const win = {webContents: {"
                         "executeJavaScript: script => Promise.resolve((0, eval)(script))}}; " + notice + " })()")
        expected = ("应用已更新，本地服务将在当前任务结束后自动切换到新版。" if language == "zh" else
                    "The app was updated. The local service will switch to the new version when running tasks finish.")
        assert chrome_page.eval("document.getElementById('notice').firstChild.textContent") == expected
        assert chrome_page.eval("!document.getElementById('notice').hidden && !document.body.inert && view.state.busy")
        assert chrome_page.eval("input.value") == "任务完成后，请继续检查更新结果。"
        review_screenshots(chrome_page, "desktop-pending-update-" + language)
        assert controller.agent.meta["model_calls"] == 0
        assert not chrome_page.exceptions
    finally:
        controller.busy = False
