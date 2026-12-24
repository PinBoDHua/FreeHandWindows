"""Plugin page scripts in a real browser: a status-bar item, a side-panel tab and Settings -> Plugins."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import test_web_e2e as e2e
import test_workbench as wb
from freehand import server

chrome_page = e2e.chrome_page
client = wb.client


def make_ui_plugin(home: Path) -> Path:
    folder = home / "plugins" / "greeter"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.json").write_text(json.dumps({
        "id": "greeter", "name": "Greeter", "version": "1.2.0",
        "description": "Greets from the status bar.",
        "ui": {"script": "ui.js", "style": "ui.css"},
        "settings": [{"key": "greeting", "type": "string", "default": "Hello"}],
        "actions": {"greet": {"command": [sys.executable, "action.py"]}},
    }), encoding="utf-8")
    (folder / "action.py").write_text(
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "salutation = request['settings']['greeting']\n"
        "who = request['args'].get('who', 'plugin')\n"
        "print(json.dumps({'message': salutation + ', ' + who}))\n", encoding="utf-8")
    (folder / "ui.css").write_text(".greeter-panel { color: rgb(1, 2, 3); }\n", encoding="utf-8")
    (folder / "ui.js").write_text(
        "(() => {\n"
        "  window.freehandPlugins.register({\n"
        "    id: 'greeter',\n"
        "    setup(ctx) {\n"
        "      ctx.addStatusItem({\n"
        "        id: 'chip', order: 5, title: 'Greeter',\n"
        "        async mount(node) {\n"
        "          const answer = await ctx.call('greet', { who: 'status' });\n"
        "          node.textContent = answer.message;\n"
        "        },\n"
        "      });\n"
        "      ctx.addPanel({\n"
        "        id: 'main', title: 'Greeter', titleZh: '问候',\n"
        "        render(container, pctx) {\n"
        "          const box = document.createElement('div');\n"
        "          box.className = 'greeter-panel';\n"
        "          const echo = document.createElement('p');\n"
        "          echo.textContent = 'Greeting: ' + pctx.settings.greeting;\n"
        "          box.append(echo);\n"
        "          container.append(box);\n"
        "        },\n"
        "      });\n"
        "    },\n"
        "  });\n"
        "})();\n", encoding="utf-8")
    return folder


def test_plugin_status_item_side_panel_and_settings_page(client, chrome_page, isolated_home):
    make_ui_plugin(isolated_home)
    page = chrome_page
    url = server.address(client.httpd, client.hub)
    page.navigate(url)
    page.wait_for("Boolean(view.overview && view.overview.version)"
                  " && Boolean(window.freehandPlugins && window.freehandPlugins.state.loaded)")
    page.wait_for("document.querySelector('#plugin-status .plugin-status-item')?.textContent === 'Hello, status'")
    assert page.eval("Boolean(document.querySelector('link[data-plugin=greeter]'))")

    page.eval("window.freehandPanels.openPanel('plugin:greeter:main')")
    page.wait_for("document.getElementById('drawer-title').textContent === 'Greeter'")
    page.wait_for("Boolean(document.querySelector('.plugin-panel .greeter-panel'))")
    assert page.eval("document.querySelector('.plugin-panel .greeter-panel').textContent") == "Greeting: Hello"
    assert page.eval("getComputedStyle(document.querySelector('.greeter-panel')).color") == "rgb(1, 2, 3)"
    page.wait_for("document.querySelector('.drawer-tabs button[data-panel=\"plugin:greeter:main\"]')"
                  "?.classList.contains('on')")

    page.eval("document.getElementById('settings').click()")
    page.wait_for("document.getElementById('dialog').open")
    page.eval("void openSettings('plugins')")
    page.wait_for("Boolean(document.querySelector('.plugin-card[data-plugin=greeter]'))")
    assert "1.2.0" in page.eval("document.querySelector('.plugin-card[data-plugin=greeter]').textContent")
    page.eval("""(() => {
        const card = document.querySelector('.plugin-card[data-plugin=greeter]');
        const input = card.querySelector('input[data-key=greeting]');
        input.value = 'Hi';
        input.dispatchEvent(new Event('input', { bubbles: true }));
        [...card.querySelectorAll('button')].find((b) => b.textContent === 'Save settings').click();
    })()""")
    page.wait_for("document.querySelector('.plugin-card[data-plugin=greeter] input[data-key=greeting]').value === 'Hi'"
                  " && window.freehandPlugins.state.plugins.find((p) => p.id === 'greeter')"
                  ".settings.values.greeting === 'Hi'")
    page.navigate(url)
    page.wait_for("Boolean(view.overview && view.overview.version)"
                  " && Boolean(window.freehandPlugins && window.freehandPlugins.state.loaded)")
    page.wait_for("document.querySelector('#plugin-status .plugin-status-item')?.textContent === 'Hi, status'")
    assert not page.exceptions, page.exceptions
    assert not page.console_errors, page.console_errors
