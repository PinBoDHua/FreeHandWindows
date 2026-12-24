"""Plugin page scripts in a real browser: status bar, side panel, shared storage and Settings -> Plugins."""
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
    (folder / "action.py").write_text("""import json, sys
request = json.load(sys.stdin)
salutation = request['settings']['greeting']
who = request['args'].get('who', 'plugin')
print(json.dumps({'message': salutation + ', ' + who}))
""", encoding="utf-8")
    (folder / "ui.css").write_text(".greeter-panel { color: rgb(1, 2, 3); }", encoding="utf-8")
    (folder / "ui.js").write_text("""(() => {
  window.freehandPlugins.register({
    id: 'greeter',
    setup(ctx) {
      ctx.addStatusItem({
        id: 'chip', order: 5, title: 'Greeter',
        async mount(node) {
          const paint = async () => {
            const answer = await ctx.call('greet', { who: 'status' });
            node.textContent = answer.message;
          };
          ctx.on('settings', (detail) => { if (detail.id === 'greeter') void paint(); });
          await paint();
        },
      });
      ctx.addPanel({
        id: 'main', title: 'Greeter', titleZh: '问候',
        render(container, pctx) {
          const box = document.createElement('div');
          box.className = 'greeter-panel';
          const echo = document.createElement('p');
          echo.className = 'greeter-echo';
          echo.textContent = 'Greeting: ' + pctx.settings.greeting;
          pctx.on('settings', (detail) => {
            if (detail.id === 'greeter') echo.textContent = 'Greeting: ' + detail.values.greeting;
          });
          const count = document.createElement('p');
          count.className = 'greeter-count';
          const bump = document.createElement('button');
          bump.type = 'button';
          bump.className = 'btn greeter-bump';
          bump.textContent = 'Count';
          bump.addEventListener('click', async () => {
            const next = ((await pctx.storage.get('count')) || 0) + 1;
            await pctx.storage.set('count', next);
            count.textContent = String(next);
          });
          const reset = document.createElement('button');
          reset.type = 'button';
          reset.className = 'btn greeter-reset';
          reset.textContent = 'Reset';
          reset.addEventListener('click', async () => {
            await pctx.storage.delete('count');
            count.textContent = '0';
          });
          void (async () => { count.textContent = String((await pctx.storage.get('count')) || 0); })();
          box.append(echo, count, bump, reset);
          container.append(box);
        },
      });
    },
  });
})();
""", encoding="utf-8")
    return folder


def make_broken_ui_plugin(home: Path) -> Path:
    folder = home / "plugins" / "broken"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "plugin.json").write_text(json.dumps({
        "id": "broken", "name": "Broken", "ui": {"script": "ui.js"},
    }), encoding="utf-8")
    (folder / "ui.js").write_text("""window.freehandPlugins.register({
  id: 'broken',
  setup() { throw new Error('boom in setup'); },
});
""", encoding="utf-8")
    return folder


def test_plugin_status_item_side_panel_and_settings_page(client, chrome_page, isolated_home):
    make_ui_plugin(isolated_home)
    make_broken_ui_plugin(isolated_home)
    page = chrome_page
    url = server.address(client.httpd, client.hub)
    page.navigate(url)
    page.wait_for("Boolean(view.overview && view.overview.version)"
                  " && Boolean(window.freehandPlugins && window.freehandPlugins.state.loaded)")
    page.wait_for("document.querySelector('#plugin-status .plugin-status-item')?.textContent === 'Hello, status'")
    assert page.eval("Boolean(document.querySelector('link[data-plugin=greeter]'))")
    assert page.eval("window.freehandPlugins.state.uiErrors.broken[0]") == "boom in setup"

    page.eval("window.freehandPanels.openPanel('plugin:greeter:main')")
    page.wait_for("document.getElementById('drawer-title').textContent === 'Greeter'")
    page.wait_for("Boolean(document.querySelector('.plugin-panel .greeter-panel'))")
    assert page.eval("document.querySelector('.plugin-panel .greeter-echo').textContent") == "Greeting: Hello"
    assert page.eval("getComputedStyle(document.querySelector('.greeter-panel')).color") == "rgb(1, 2, 3)"
    page.wait_for("document.querySelector('.plugin-panel .greeter-count').textContent === '0'")
    page.eval("document.querySelector('.plugin-panel .greeter-bump').click()")
    page.wait_for("document.querySelector('.plugin-panel .greeter-count').textContent === '1'")
    page.wait_for("document.querySelector('.drawer-tabs button[data-panel=\"plugin:greeter:main\"]')"
                  "?.classList.contains('on')")

    page.eval("document.getElementById('settings').click()")
    page.wait_for("document.getElementById('dialog').open")
    page.eval("void openSettings('plugins')")
    page.wait_for("Boolean(document.querySelector('.plugin-card[data-plugin=greeter]'))")
    assert "1.2.0" in page.eval("document.querySelector('.plugin-card[data-plugin=greeter]').textContent")
    page.wait_for("Boolean(document.querySelector('.plugin-card[data-plugin=broken]'))")
    assert "Page script: boom in setup" in page.eval(
        "document.querySelector('.plugin-card[data-plugin=broken]').textContent")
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
    page.wait_for("document.querySelector('#plugin-status .plugin-status-item')?.textContent === 'Hi, status'")
    assert page.eval("document.querySelector('.plugin-panel .greeter-echo').textContent") == "Greeting: Hi"

    page.navigate(url)
    page.wait_for("Boolean(view.overview && view.overview.version)"
                  " && Boolean(window.freehandPlugins && window.freehandPlugins.state.loaded)")
    page.wait_for("document.querySelector('#plugin-status .plugin-status-item')?.textContent === 'Hi, status'")
    page.eval("window.freehandPanels.openPanel('plugin:greeter:main')")
    page.wait_for("document.querySelector('.plugin-panel .greeter-count')?.textContent === '1'")
    page.eval("document.querySelector('.plugin-panel .greeter-reset').click()")
    page.wait_for("document.querySelector('.plugin-panel .greeter-count').textContent === '0'")

    page.eval("document.getElementById('settings').click()")
    page.wait_for("document.getElementById('dialog').open")
    page.eval("void openSettings('plugins')")
    page.wait_for("Boolean(document.querySelector('.plugin-card[data-plugin=greeter]'))")
    assert page.eval("Boolean(document.querySelector('.plugin-install input[type=file]'))")
    page.eval("""(() => {
        const card = document.querySelector('.plugin-card[data-plugin=greeter]');
        [...card.querySelectorAll('button')].find((b) => b.textContent === 'Remove').click();
    })()""")
    page.wait_for("[...document.querySelectorAll('.plugin-card[data-plugin=greeter] button')]"
                  ".some((b) => b.textContent === 'Confirm remove')")
    page.eval("""(() => {
        const card = document.querySelector('.plugin-card[data-plugin=greeter]');
        [...card.querySelectorAll('button')].find((b) => b.textContent === 'Confirm remove').click();
    })()""")
    page.wait_for("!document.querySelector('.plugin-card[data-plugin=greeter]')")
    assert not (isolated_home / "plugins" / "greeter").exists()
    assert not page.exceptions, page.exceptions
    assert not page.console_errors, page.console_errors
