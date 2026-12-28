"""Real browser workbench and cross-port draft recovery; no model APIs."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from freehand import server, session
from freehand.runtime import auth
from test_server import Client
import test_web_e2e as e2e
import test_workbench as wb
from test_workbench import create, git
from repl_driver import wait_until

chrome_page = e2e.chrome_page
client = wb.client


def start(page, client, sid):
    page.navigate(server.address(client.httpd, client.hub) + "#" + sid)
    # The initial snapshot can render before the event stream is ready to accept a message.
    page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state) && Boolean(window.freehandWorkbench)"
                  " && Boolean(view.stream) && !sessionReady && !view.reconnecting")


def test_long_session_loads_recent_history_then_earlier_turns(client, chrome_page):
    sid = create(client)
    controller = client.hub.controller(sid)
    for n in range(40):
        controller.agent.journal("user", text=f"fixture message {n:03d}")
        controller.agent.journal("assistant", text=f"fixture response {n:03d}")
    start(chrome_page, client, sid)
    assert chrome_page.eval("log.textContent.includes('fixture message 039')")
    assert not chrome_page.eval("log.textContent.includes('fixture message 000')")
    chrome_page.eval("log.querySelector('.earlier').click()")
    chrome_page.wait_for("log.textContent.includes('fixture message 000')")
    assert not chrome_page.eval("Boolean(log.querySelector('.earlier'))")


def test_sidebar_updates_skip_translated_history(client, chrome_page):
    page = chrome_page
    start(page, client, create(client))
    page.eval("""freehandLanguage('zh');
        const turn = el('details', 'turn'), summary = el('summary', '', 'Worked');
        turn.append(summary);
        log.replaceChildren(turn, el('div', 'foot', 'Copy'));
        const badge = el('span', '', 'Search');
        $('side').append(badge);
        new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))""")
    page.wait_for("summary.textContent === '已完成' && log.lastChild.textContent === '复制' && badge.textContent === '搜索'")

    # Count walks instead of timing a long chat. The translated badge confirms the observer actually ran.
    page.eval("""window.historyWalks = 0;
        const walk = document.createTreeWalker.bind(document);
        document.createTreeWalker = (root, ...args) => {
            if (log.contains(root)) window.historyWalks++;
            return walk(root, ...args);
        };
        badge.firstChild.data = 'Settings';""")
    page.wait_for("badge.textContent === '设置'")
    assert page.eval("window.historyWalks") == 0

    page.eval("badge.title = 'Copy'")
    page.wait_for("badge.title === '复制'")
    page.eval("badge.title = 'Close'")
    page.wait_for("badge.title === '关闭'")
    assert page.eval("window.historyWalks") == 0
    page.eval("freehandLanguage('en')")
    assert page.eval("[summary.textContent, log.lastChild.textContent, badge.title]") == ["Worked", "Copy", "Close"]


def test_closed_csv_preview_skips_localization_until_reopened(client, chrome_page):
    page = chrome_page
    sid = create(client)
    (client.hub.cwd / 'data.csv').write_text('name,value\nsample,42\n')
    start(page, client, sid)
    page.eval("previewFile(view.session, 'data.csv')")
    page.wait_for("Boolean(document.querySelector('#drawer .data-table'))")
    page.eval("$('drawer-close').click()")
    assert page.eval("$('drawer').hidden && Boolean(document.querySelector('#drawer .data-table'))")

    frozen = page.eval("""JSON.stringify({
        title: $('drawer-title').textContent,
        lede: document.querySelector('#drawer .lede').textContent,
        tabs: document.querySelector('#drawer .file-tabs').getAttribute('aria-label'),
        table: document.querySelector('#drawer .data-table td').textContent,
    })""")
    assert "File preview" in frozen and "Read only" in frozen and "Previewed files" in frozen
    # Count walks rather than timing them: even a tiny table exposes the extra work on every UI update.
    page.eval("""window.drawerWalks = 0;
        const walk = document.createTreeWalker.bind(document);
        document.createTreeWalker = (root, ...args) => {
            if (root === $('drawer')) window.drawerWalks++;
            return walk(root, ...args);
        };
        freehandLanguage('zh')""")
    assert page.eval('window.drawerWalks') == 0
    # Observable behavior: the mounted preview DOM is untouched while the drawer is hidden.
    assert page.eval("""JSON.stringify({
        title: $('drawer-title').textContent,
        lede: document.querySelector('#drawer .lede').textContent,
        tabs: document.querySelector('#drawer .file-tabs').getAttribute('aria-label'),
        table: document.querySelector('#drawer .data-table td').textContent,
    })""") == frozen
    assert page.eval("$('drawer-title').textContent") == "File preview"
    assert page.eval("document.querySelector('#drawer .lede').textContent") ==         "Read only · first 1,000 rows / 100 columns"
    assert page.eval("document.querySelector('#drawer .file-tabs').getAttribute('aria-label')") == "Previewed files"
    page.eval("previewFile(view.session, 'data.csv')")
    page.wait_for("$('drawer-title').textContent === '文件预览' && "
                  "document.querySelector('#drawer .lede').textContent === '只读预览 · 最多显示 1,000 行、100 列' && "
                  "document.querySelector('#drawer .file-tabs').getAttribute('aria-label') === '已打开的文件'")
    assert page.eval("document.querySelector('#drawer .data-table td').textContent") == 'sample'


def test_open_csv_preview_follows_localization(client, chrome_page):
    page = chrome_page
    sid = create(client)
    (client.hub.cwd / 'data.csv').write_text('name,value\nsample,42\n')
    start(page, client, sid)
    page.eval("previewFile(view.session, 'data.csv')")
    page.wait_for("Boolean(document.querySelector('#drawer .data-table'))")
    page.eval("freehandLanguage('zh')")
    page.wait_for("$('drawer-title').textContent === '文件预览' && "
                  "document.querySelector('#drawer .lede').textContent === '只读预览 · 最多显示 1,000 行、100 列' && "
                  "document.querySelector('#drawer .file-tabs').getAttribute('aria-label') === '已打开的文件'")
    assert page.eval("document.querySelector('#drawer .data-table td').textContent") == 'sample'
    page.eval("freehandLanguage('en')")
    page.wait_for("$('drawer-title').textContent === 'File preview' && "
                  "document.querySelector('#drawer .lede').textContent === 'Read only · first 1,000 rows / 100 columns' && "
                  "document.querySelector('#drawer .file-tabs').getAttribute('aria-label') === 'Previewed files'")


def test_workbench_panels_file_csv_git_and_safe_review(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    (cwd / "data.csv").write_text('name,value\n"A,B","<img src=x onerror=alert(1)>"\n')
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    (cwd / "data.csv").write_text('name,value\n"A,B","new"\n')
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('files')")
    chrome_page.wait_for("Boolean(document.querySelector('.file-row'))")
    assert "data.csv" in chrome_page.eval("document.querySelector('.file-tree').textContent")
    chrome_page.eval("document.querySelector('.file-name').click()")
    chrome_page.wait_for("Boolean(document.querySelector('.data-table'))")
    assert "A,B" in chrome_page.eval("document.querySelector('.data-table').textContent")
    for key in ("git", "tasks", "workspaces", "usage", "trash", "skills", "appearance", "health",
      "preview"):
        chrome_page.eval(f"freehandWorkbench.open({json.dumps(key)})")
        chrome_page.wait_for("[...document.querySelectorAll('.workbench')].some((w) => w.isConnected "
                             f"&& w.dataset.section === {json.dumps(key)})")
        assert not chrome_page.eval("Boolean(document.querySelector('.wb-error'))"), key
    chrome_page.eval("document.querySelector('#dialog').close()")                    # the settings window
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.eval("[...document.querySelectorAll('.git-files button')][0].click()")
    chrome_page.wait_for("document.querySelector('.git-patch')?.textContent.includes('+')")
    chrome_page.eval("void freehandWorkbench.feedback('data.csv', '2')")
    chrome_page.wait_for("document.querySelector('#dialog').open")
    chrome_page.eval("document.querySelector('#dialog input').value = 'Please keep the original header'; "
                     "document.querySelector('#dialog form').requestSubmit()")
    chrome_page.wait_for("input.value.includes('Please keep the original header')")
    assert "data.csv:2" in chrome_page.eval("input.value")
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


def test_git_change_filter_batches_rows_and_keeps_the_latest_preview(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    for index in range(175):
        (cwd / f"{index:03}.txt").write_bytes(f"file-{index:03}".encode())
    (cwd / "中文.txt").write_bytes("<em data-preview-marker>新文件</em>".encode("utf-16"))
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const realFetch = window.fetch;
      window.fetch = (url, options) => {
        const target = new URL(url, location.href);
        if (target.pathname !== '/api/workbench/git-diff' || target.searchParams.get('path') !== '000.txt')
          return realFetch(url, options);
        window.firstDiffSignal = options.signal;
        return new Promise(resolve => { window.releaseFirstDiff = resolve; })
          .then(() => realFetch(url, { ...options, signal: undefined }))
          .then(response => {
            const read = response.json.bind(response);
            response.json = () => read().then(data => { window.lateDiffRead = true; return data; });
            return response;
          });
      };
      void freehandWorkbench.open('git');
    })()""")
    chrome_page.wait_for("Boolean(window.releaseFirstDiff)")
    assert chrome_page.eval("document.querySelectorAll('.git-files .wb-row').length") == 150
    chrome_page.eval("document.querySelector('.git-files input').click()")
    chrome_page.eval("[...document.querySelectorAll('.git-content > button')]"
                     ".find(b => b.textContent === 'Show more files').click()")
    assert chrome_page.eval("document.querySelectorAll('.git-files .wb-row').length") == 176
    chrome_page.eval("""(() => {
      const filter = document.querySelector('.git-content input[type=search]');
      filter.value = '中文.TXT';
      filter.dispatchEvent(new Event('input'));
    })()""")
    assert chrome_page.eval("document.querySelectorAll('.git-files .wb-row').length") == 1
    assert chrome_page.eval("document.querySelector('.git-selection').textContent.includes('1 selected')")
    chrome_page.eval("document.querySelector('.git-files .file-name').click()")
    chrome_page.wait_for("document.querySelector('.git-patch')?.textContent.includes('+<em data-preview-marker>')")
    assert chrome_page.eval("window.firstDiffSignal.aborted")
    assert not chrome_page.eval("Boolean(document.querySelector('.git-patch em'))")
    chrome_page.eval("window.releaseFirstDiff()")
    chrome_page.wait_for("window.lateDiffRead")
    assert "新文件" in chrome_page.eval("document.querySelector('.git-patch').textContent")
    assert chrome_page.eval("document.querySelector('.git-files .on').dataset.path") == "中文.txt"
    assert not chrome_page.exceptions


def test_git_large_diff_remains_readable_without_a_dom_node_for_each_line(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    path = cwd / "notes.txt"
    path.write_bytes(b"header\n")
    git(cwd, "add", path.name)
    git(cwd, "commit", "-m", "initial")
    path.write_bytes(b"header\n" + b"new line\n" * 3000)
    start(chrome_page, client, sid)
    chrome_page.eval("void freehandWorkbench.open('git')")
    chrome_page.wait_for("document.querySelector('.git-patch')?.textContent.includes('+new line')")
    assert chrome_page.eval("document.querySelector('.git-patch').childElementCount") == 0
    assert chrome_page.eval("document.querySelector('.git-patch').textContent.split('+new line').length") == 3001
    assert not chrome_page.exceptions


@pytest.mark.skipif(os.name != "nt", reason="Windows workspace copy with junctions")
def test_windows_workbench_saves_and_copies_without_following_junctions(client, chrome_page, tmp_path):
    sid = create(client, True)
    cwd = client.hub.controller(sid).cwd
    (cwd / "note.txt").write_bytes(b"workspace contents")
    outside = tmp_path / "outside"
    outside.mkdir()
    wb.directory_link(cwd / "linked", outside)
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('files')")
    chrome_page.wait_for("Boolean(document.querySelector('[aria-label=\"More for note.txt\"]'))")
    chrome_page.eval("document.querySelector('[aria-label=\"More for note.txt\"]').click()")
    save_action = "[...document.querySelectorAll('.pop button')].find(b => b.textContent === 'Save as…')"
    chrome_page.wait_for(f"Boolean({save_action})")
    chrome_page.eval(f"({save_action}).click()")
    chrome_page.wait_for("document.querySelector('#dialog[open] form input') !== null")
    saved = tmp_path / "保存副本.txt"
    chrome_page.eval(f"document.querySelector('#dialog input').value = {json.dumps(str(saved))}; "
                     "document.querySelector('#dialog form').requestSubmit()")
    chrome_page.wait_for("document.querySelector('#toasts').textContent.includes('Copy saved')")
    assert saved.read_bytes() == b"workspace contents"

    chrome_page.eval("document.querySelector('[aria-label=\"Folder actions\"]').click()")
    chrome_page.eval("[...document.querySelectorAll('.pop button')]"
                     ".find(b => b.textContent === 'Move to project…').click()")
    chrome_page.wait_for("document.querySelector('#dialog[open] form input') !== null")
    project = tmp_path / "项目副本"
    chrome_page.eval(f"document.querySelector('#dialog input').value = {json.dumps(str(project))}; "
                     "document.querySelector('#dialog form').requestSubmit()")
    chrome_page.wait_for("document.querySelector('#dialog[open]')?.textContent.includes('Copy (keep original)')")
    chrome_page.eval("[...document.querySelectorAll('#dialog button')]"
                     ".find(b => b.textContent === 'Copy (keep original)').click()")
    chrome_page.wait_for("document.querySelector('#toasts').textContent.includes('Skipped Windows junctions (1)')")
    assert (project / "note.txt").read_bytes() == b"workspace contents"
    assert not (project / "linked").exists() and (cwd / "linked").is_dir()
    assert not chrome_page.exceptions


def test_files_panel_pages_and_filters_before_loading_more(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    for n in range(124):
        (cwd / f"file-{n:03}.txt").touch()
    (cwd / "最新资料.txt").touch()
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('files')")
    chrome_page.wait_for("document.querySelectorAll('.file-row').length === 120")
    chrome_page.eval("[...document.querySelectorAll('#drawer button')].find(b => b.textContent === 'Show more files')"
                     ".click()")
    chrome_page.wait_for("document.querySelectorAll('.file-row').length === 125")
    assert chrome_page.eval("document.activeElement.textContent === 'file-120.txt'")
    chrome_page.eval("(() => { const box = document.querySelector('#drawer input[type=search]'); "
                     "box.focus(); box.value = '最新'; box.dispatchEvent(new Event('input')); })()")
    chrome_page.wait_for("document.querySelectorAll('.file-row').length === 1")
    assert chrome_page.eval("document.querySelector('.file-row .file-name').textContent === '最新资料.txt'")
    assert chrome_page.eval("document.activeElement.type === 'search'")
    assert not chrome_page.exceptions


def test_port_change_restores_text_attachments_preferences_and_session(client, chrome_page, tmp_path):
    sid = create(client, True)
    start(chrome_page, client, sid)
    chrome_page.eval("setInput('draft across a new port'); keepDraft(); "
                     "attach([new File(['attachment contents'], 'notes.txt', {type:'text/plain'})]); "
                     "keep('freehand.sideWidth', 333)")
    chrome_page.wait_for("view.files.length === 1")
    chrome_page.eval("saveDrafts(); freehandStorage.flush()")
    assert not chrome_page.eval("freehandStorage.error")
    second = Client(tmp_path / "second-server")
    try:
        chrome_page.navigate(server.address(second.httpd, second.hub))
        chrome_page.wait_for(f"view.session === {json.dumps(sid)} && input.value === 'draft across a new port'")
        assert chrome_page.eval("view.files[0].text") == "attachment contents"
        assert chrome_page.eval("recall('freehand.sideWidth', 0)") == 333
        assert not chrome_page.exceptions
    finally:
        second.close()


def test_more_terminals_than_fit_keep_the_one_in_use_in_sight_and_show_no_scrollbar(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.set_viewport(390, 844)
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("Boolean(document.querySelector('.term-tab')) && !document.querySelector('.termdock').hidden")
    for count in range(2, 7):
        chrome_page.eval("document.querySelector('.termdock [title=\"New terminal\"]').click()")
        chrome_page.wait_for(f"document.querySelectorAll('.term-tab').length === {count}")
    chrome_page.wait_for("document.querySelector('.term-tab:last-child').classList.contains('on')")
    tabs = chrome_page.eval("""(() => { const tabs = document.querySelector('.term-tabs');
      const bar = tabs.getBoundingClientRect(), on = tabs.querySelector('.on').getBoundingClientRect();
      return {scrolls: tabs.scrollWidth > tabs.clientWidth, scrollbar: tabs.offsetHeight - tabs.clientHeight,
              seen: on.left >= bar.left - 1 && on.right <= bar.right + 1,
              whole: [...tabs.children].every(tab => tab.getBoundingClientRect().width >= 60)}; })()""")
    assert tabs == {"scrolls": True, "scrollbar": 0, "seen": True, "whole": True}
    # choosing the first brings it back into sight
    chrome_page.eval("document.querySelector('.term-tab > button').click()")
    chrome_page.wait_for("document.querySelector('.term-tab').classList.contains('on') && "
                         "document.querySelector('.term-tabs').scrollLeft === 0")
    # a folder too long for the line under the screen is whole in its hint, and a short one has none
    hint = ("(() => { const s = document.querySelector('.term-status'); s.textContent = TEXT; "
            "s.dispatchEvent(new MouseEvent('mouseenter')); return s.title; })()")
    assert chrome_page.eval(hint.replace("TEXT", "'/a/very/long/folder'.repeat(12)")) == "/a/very/long/folder" * 12
    assert chrome_page.eval(hint.replace("TEXT", "'~/shop'")) == ""
    assert not chrome_page.exceptions


def test_terminal_does_not_send_model_messages_and_appearance_survives_reload(client, chrome_page, monkeypatch):
    sid = create(client)
    start(chrome_page, client, sid)
    # the terminal drawer under the conversation opens with a shell running in it
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("Boolean(document.querySelector('.term-tab')) && !document.querySelector('.termdock').hidden")
    # Exercise the actual terminal input API and the browser's output renderer.
    wait_until(lambda: client.hub.workbench.terminals, what="a terminal")
    term = next(iter(client.hub.workbench.terminals.values()))
    if not term._pipe_mode:
        written, write = [], term.write

        def capture(text):
            write(text)
            written.append(text)

        monkeypatch.setattr(term, "write", capture)
        chrome_page.eval("""document.querySelector('[aria-label="Clear the screen"]').click()""")
        wait_until(lambda: written, what="Ctrl-L to the pseudo-terminal")
        assert written == ["\x0c"]
    chrome_page.eval("document.querySelector('.term-input').dispatchEvent(new ClipboardEvent('paste', "
                     "{clipboardData: new DataTransfer(), bubbles:true}))")
    term.write("printf 'browser-%s\\n' terminal\n")
    chrome_page.wait_for("document.querySelector('.terminal-screen').textContent.includes('browser-terminal')")
    # appearance is a page of the one settings window
    chrome_page.eval("freehandWorkbench.open('appearance')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings select[aria-label=Language]'))")
    chrome_page.eval("(() => { const s = document.querySelector('dialog.settings select[aria-label=Language]'); "
                     "s.value='zh'; "
                     "s.dispatchEvent(new Event('change')); })()")
    assert chrome_page.eval("document.documentElement.lang") == "zh-CN"
    chrome_page.wait_for("$('settings').textContent === '设置'")
    chrome_page.eval("freehandStorage.flush()")
    chrome_page.navigate(server.address(client.httpd, client.hub))
    chrome_page.wait_for("document.documentElement.lang === 'zh-CN'")
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


@pytest.mark.skipif(os.name != "nt", reason="Windows line terminal")
def test_line_terminal_edits_locally_and_submits_with_enter(client, chrome_page, monkeypatch):
    from freehand.runtime import host

    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("document.querySelector('.term-input.line')?.getBoundingClientRect().width > 100")
    chrome_page.eval("(() => { const schedule = window.setTimeout; window.setTimeout = (fn, delay, ...args) => {"
                     "if (delay === 250 && ['poll', 'tick'].includes(fn.name)) { window.idlePoll = true; delay = 60000; }"
                     "return schedule(fn, delay, ...args); }; })()")
    chrome_page.wait_for("window.idlePoll")  # Hold the idle tick so the input has to wake the poll itself.
    chrome_page.eval("""document.querySelector('[aria-label="Clear the screen"]').click()""")
    chrome_page.eval("(() => { const field = document.querySelector('.term-input.line'); "
                     "field.value = `printf 'browser-%s\\\\n' 中文`; "
                     "field.dispatchEvent(new InputEvent('input', {bubbles: true})); })()")
    assert chrome_page.eval("document.querySelector('.term-input.line').value.includes('中文')")
    chrome_page.eval("document.querySelector('.term-input.line').dispatchEvent(new KeyboardEvent('keydown', "
                     "{key:'Enter', bubbles:true, cancelable:true}))")
    chrome_page.wait_for("document.querySelector('.terminal-screen').textContent.includes('browser-中文')")
    assert chrome_page.eval("document.querySelector('.term-input.line').value") == ""
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


@pytest.mark.skipif(os.name != "nt", reason="Windows line terminal")
def test_line_terminal_keeps_each_unsent_command_when_switching_tabs(client, chrome_page, monkeypatch):
    from freehand.runtime import host

    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    start(chrome_page, client, create(client))
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("Boolean(document.querySelector('.term-input.line'))")

    def enter_draft(value):
        chrome_page.eval("(() => { const box = document.querySelector('.term-input'); "
                         f"box.value = {json.dumps(value)}; "
                         "box.dispatchEvent(new InputEvent('input', {bubbles:true})); })()")

    enter_draft("printf '第一个命令'")
    chrome_page.eval("document.querySelector('button[aria-label=\"New terminal\"]').click()")
    chrome_page.wait_for("document.querySelectorAll('.term-tab').length === 2")
    assert chrome_page.eval("document.querySelector('.term-input').value") == ""
    enter_draft("printf '第二个命令'")
    chrome_page.eval("document.querySelector('.term-tab:first-child button').click()")
    assert chrome_page.eval("document.querySelector('.term-input').value") == "printf '第一个命令'"
    chrome_page.eval("document.querySelector('.term-tab:last-child button').click()")
    assert chrome_page.eval("document.querySelector('.term-input').value") == "printf '第二个命令'"
    assert not chrome_page.exceptions


@pytest.mark.skipif(os.name != "nt", reason="Windows terminal profiles")
def test_terminal_shell_menu_starts_a_cmd_tab_alongside_git_bash(client, chrome_page, monkeypatch):
    from freehand.runtime import host

    monkeypatch.setattr(host, "conpty_supported", lambda: False)
    monkeypatch.setenv("FREEHAND_SHELL", "bash")
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("document.querySelector('.term-tab')?.textContent.includes('Git Bash')")
    chrome_page.eval('document.querySelector(\'[aria-label="Choose terminal shell"]\').click()')
    cmd = "[...document.querySelectorAll('.pop [role=menuitem]')].find(b => b.textContent === 'Command Prompt')"
    chrome_page.wait_for(f"Boolean({cmd})")
    chrome_page.eval(f"({cmd}).click()")
    chrome_page.wait_for("document.querySelector('.term-tab.on')?.textContent.includes('Command Prompt')")
    chrome_page.eval("(() => { const input = document.querySelector('.term-input.line'); "
                     "input.value = 'echo ready-%COMSPEC%'; "
                     "input.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true})); })()")
    chrome_page.wait_for(r"/ready-.*cmd\.exe/i.test(document.querySelector('.terminal-screen').textContent)")
    assert chrome_page.eval("document.querySelectorAll('.term-tab').length") == 2
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


def test_terminal_input_order_and_quiet_polling_in_the_browser(client, chrome_page):
    start(chrome_page, client, create(client))
    chrome_page.eval("""(() => {
      const realApi = api, schedule = setTimeout, now = Date.now;
      window.terminalPolls = 0; window.inputsSent = 0; window.terminalHidden = false; window.terminalOffset = 0;
      Object.defineProperty(document, 'hidden', { get: () => window.terminalHidden });
      Date.now = () => now() + window.terminalOffset;
      window.setTimeout = (fn, delay, ...args) => {
        if (fn.name === 'poll') window.lastTerminalDelay = delay;
        return schedule(fn, delay, ...args);
      };
      api = (path, body, signal) => {
        if (path.startsWith('/api/workbench/terminals?')) {
          window.terminalPolls += 1;
          // A late shell prompt would update lastActivity after the test advances its clock.
          return realApi(path, body, signal).then(data => {
            for (const term of data.items) term.output = '';
            return data;
          });
        }
        if (path === '/api/workbench/terminal' && body?.action === 'input') {
          if (++window.inputsSent === 1) return new Promise(resolve => { window.finishInput = resolve; });
          return Promise.resolve({ok:true});
        }
        return realApi(path, body, signal);
      };
    })()""")
    chrome_page.eval("freehandWorkbench.open('terminal')")
    chrome_page.wait_for("Boolean(document.querySelector('.term-tab'))")
    chrome_page.eval("""(() => {
      const control = document.querySelector('[aria-label="Send Ctrl-C"]');
      control.click(); control.click();
    })()""")
    assert chrome_page.eval("inputsSent") == 1
    chrome_page.eval("finishInput({ok:true})")
    chrome_page.wait_for("inputsSent === 2")
    chrome_page.eval("window.terminalOffset = 20000; document.dispatchEvent(new Event('visibilitychange'))")
    chrome_page.wait_for("lastTerminalDelay === 1000")
    chrome_page.eval("window.terminalHidden = true; window.beforeHide = terminalPolls; "
                     "document.dispatchEvent(new Event('visibilitychange'))")
    assert chrome_page.eval("new Promise(resolve => setTimeout(() => resolve(terminalPolls === beforeHide), 1150))")
    chrome_page.eval("window.terminalHidden = false; document.dispatchEvent(new Event('visibilitychange'))")
    chrome_page.wait_for("terminalPolls > beforeHide")
    assert not chrome_page.exceptions


def test_terminal_keeps_retained_rows_when_scrollback_rolls_over(client, chrome_page):
    start(chrome_page, client, create(client))
    assert chrome_page.eval(r"""(() => {
      const { Screen, render } = FreehandTerminal;
      const screen = new Screen(2, 14);
      const node = document.createElement('div');
      screen.scrollbackMax = 3;
      screen.write('first\r\nsecond\r\nthird\r\nfourth\r\nfifth');
      render(screen, node);
      const second = node.children[1].firstChild;
      screen.write('\r\nsixth');
      render(screen, node);
      const retained = node.firstChild.firstChild === second;
      const cursor = node.querySelectorAll('.cursor').length === 1;
      screen.resize(2, 10);
      render(screen, node);
      const resized = node.firstChild.textContent === 'second    ';
      screen.write('\x1b[?1049h');
      render(screen, node);
      const alternate = node.childElementCount === 2;
      screen.write('\x1b[?1049l');
      render(screen, node);
      return [retained, cursor, resized, alternate, node.childElementCount === 5];
    })()""") == [True] * 5


def test_preview_uses_different_cookie_host_and_blocks_service_origin(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('preview')")
    # nothing opened yet: the panel says how to get a page, instead of an empty frame
    chrome_page.wait_for("Boolean(document.querySelector('.preview-stage .panel-empty'))")
    chrome_page.eval("document.querySelector('.preview-address').value='http://127.0.0.1:49199'; "
                     "document.querySelector('.preview-bar').requestSubmit()")
    assert chrome_page.eval("new URL(document.querySelector('.dev-preview').src).hostname") == "localhost"
    chrome_page.eval("document.querySelector('.preview-address').value=location.origin; "
                     "document.querySelector('.preview-bar [aria-label=\"Load again\"]').click()")
    chrome_page.wait_for("document.querySelector('.preview-problem').textContent.includes('different local')")
    assert "49199" in chrome_page.eval("document.querySelector('.dev-preview').src")
    sandbox = chrome_page.eval("document.querySelector('.dev-preview').getAttribute('sandbox')")
    assert "allow-top-navigation" not in sandbox


def test_native_and_page_search_use_the_same_switcher():
    source = (Path(server.__file__).parent / "web" / "app.js").read_text()
    native = source[source.index('desktop.onCommand((name, value)'):]
    assert 'else if (name === "find") commandPalette();' in native


def test_remapped_shortcut_replaces_default_and_handles_document_events(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("keep('freehand.keybindings',{switcher:'Alt+9'}); "
                     "document.dispatchEvent(new KeyboardEvent('keydown',"
                     "{key:'k',code:'KeyK',metaKey:true,bubbles:true}))")
    assert not chrome_page.eval("dialog.open")
    chrome_page.eval("document.dispatchEvent(new KeyboardEvent('keydown',"
                     "{key:'9',code:'Digit9',altKey:true,bubbles:true}))")
    chrome_page.wait_for("dialog.open && Boolean(dialog.querySelector('.palette-search'))")
    assert not chrome_page.exceptions


def test_sidebar_refresh_keeps_keyboard_focus(client, chrome_page):
    from test_no_project import record
    sid = create(client)
    record(client.hub.controller(sid).dir, "Keyboard navigation", 1)
    start(chrome_page, client, sid)
    chrome_page.eval("document.querySelector('#sessions .row').focus(); drawSessions()")
    assert chrome_page.eval("document.activeElement.matches('#sessions .row')")


@pytest.mark.parametrize("resumed", [False, True])
def test_delayed_stream_greeting_does_not_steal_workbench_focus(client, chrome_page, resumed):
    first, second = create(client), create(client)
    start(chrome_page, client, first)
    chrome_page.eval("window.originalEvents = EventSource; window.delayedStreams = []; "
                     "window.EventSource = class {constructor() {delayedStreams.push(this)} close() {}}; "
                     f"window.opening = openSession({json.dumps(second)}); void 0")
    chrome_page.wait_for("delayedStreams.length === 1")
    chrome_page.eval("document.querySelector('#inbox').focus(); "
                     "window.greet = (stream, resumed) => stream.onmessage({ "
                     "data: JSON.stringify(resumed ? {type:'hello', state:view.state, resumed:true, seq:1} "
                     ": {type:'hello', state:view.state, resumed:false, seq:1, "
                     "snapshot:{history:[], said:'', seq:1}}) }); "
                     f"greet(delayedStreams[0], {json.dumps(resumed)})")
    chrome_page.eval("opening")
    assert chrome_page.eval("delayedStreams.length") == 1
    assert chrome_page.eval("document.activeElement.matches('#inbox')")
    chrome_page.eval("window.EventSource = originalEvents")


def test_overview_commits_shows_the_branch_and_settings_is_one_window(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"), ("commit.gpgsign", "false")):
        git(cwd, "config", key, value)
    (cwd / "a.txt").write_text("1\n")
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    (cwd / "a.txt").write_text("2\n")
    start(chrome_page, client, sid)
    # No remote: overview offers a commit with a message started from the files it touches.
    chrome_page.eval("freehandPanels.refresh({pr:false});")
    chrome_page.eval("document.querySelector('.workspace-menu').click()")
    chrome_page.wait_for("document.querySelector('.git-action')?.textContent.trim() === 'Commit'")
    assert "main" in chrome_page.eval("document.querySelector('#composer .chip.branch').textContent")
    chrome_page.eval("void document.querySelector('.git-action').click()")
    chrome_page.wait_for("document.querySelector('#dialog').open "
                         "&& document.querySelector('#dialog input')?.value === 'Update a.txt'")
    chrome_page.eval("document.querySelector('#dialog form').requestSubmit()")
    # Polling the assertion must not refresh/lock the index while the app is committing.
    wait_until(lambda: git(cwd, "--no-optional-locks", "status", "--porcelain") == "", what="the commit")
    assert git(cwd, "log", "-1", "--format=%s").strip() == "Update a.txt"
    # the side panel's tabs
    chrome_page.eval("freehandPanels.openPanel('git')")
    chrome_page.wait_for("[...document.querySelectorAll('.drawer-tabs button')].map((b) => b.textContent).join() "
                         "=== 'Changes,Files,Git,Preview,Studio'")
    # the workbench's pages are in the settings window, and a question it asks opens over it
    chrome_page.eval("void openSettings('trash')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .workbench[data-section=trash]'))")
    tabs = chrome_page.eval("[...document.querySelectorAll('dialog.settings nav button')].map((b) => b.textContent)")
    assert {"Appearance", "Shortcuts", "Usage", "Workspaces", "Trash", "About"} <= set(tabs)
    assert "Advanced" not in tabs                     # each connection has its own Advanced settings instead
    chrome_page.eval("void confirmDialog('Sure?', 'Nothing happens.', 'Yes')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.stacked[open]')) && $('dialog').open")
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


def test_skill_settings_keep_shared_skills_read_only_and_separate_from_project(default_profile, client, chrome_page):
    for root, name in [(default_profile, "managed-notes"), (default_profile.parent / ".agents", "shared-notes"),
                       (client.hub.cwd / ".agents", "project-notes")]:
        skill = root / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(f"---\nname: {name}\ndescription: Example skill\n---\n", encoding="utf-8")
    start(chrome_page, client, create(client))
    chrome_page.eval("void openSettings('skills')")
    chrome_page.wait_for("document.body.innerText.includes('shared-notes')")
    groups = chrome_page.eval("""Array.from(document.querySelectorAll('.pane > h3'), h => {
        const card = h.nextElementSibling;
        return [h.innerText, card.innerText.split('\\n')[0], card.querySelectorAll('button').length];
    })""")
    assert ["Shared personal skills (read-only)", "shared-notes", 0] in groups
    assert ["From this project", "project-notes", 0] in groups
    # The workbench fetches managed skills separately after Settings renders the other groups.
    chrome_page.wait_for("document.querySelector('.pane .settings-more')?.innerText.includes('managed-notes')")
    assert chrome_page.eval("document.body.innerText.split('managed-notes').length === 2")


def test_context_settings_are_opt_in_and_save_current_or_new_defaults(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("void openSettings('context')")
    chrome_page.wait_for("Boolean(document.querySelector('.workbench[data-section=compaction] input'))")
    # a switch, off until the person turns it on; the thresholds show with it
    enabled = "document.querySelector('.workbench[data-section=compaction] .switch')"
    assert chrome_page.eval(enabled + ".getAttribute('aria-checked')") == "false"
    assert not chrome_page.eval("document.querySelector('[aria-label=\"Start at (tokens)\"]').checkVisibility()")
    chrome_page.eval(enabled + ".click(); "
                     "document.querySelector('[aria-label=\"Start at (tokens)\"]').value = '100000'; "
                     "[...document.querySelectorAll('.workbench button')].find(b => "
                     "b.textContent === 'Save').click()")
    chrome_page.wait_for("view.state.compaction?.enabled === true")
    assert client.hub.controller(sid).agent.cfg["compaction"]["threshold_tokens"] == 100000
    chrome_page.eval("const target = document.querySelector('.workbench[data-section=compaction] select'); "
                     "target.value = 'defaults'; target.dispatchEvent(new Event('change'))")
    # the new conversations' defaults are still off: saved as they are
    chrome_page.wait_for(enabled + ".getAttribute('aria-checked') === 'false'")
    chrome_page.eval("[...document.querySelectorAll('.workbench button')].find(b => "
                     "b.textContent === 'Save').click()")
    wait_until(lambda: session.read_settings().get("compaction", {}).get("enabled") is False,
               what="compaction defaults saved")
    assert client.hub.controller(sid).agent.cfg["compaction"]["enabled"]
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


def test_a_commit_message_being_written_survives_staging_and_goes_once_committed(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    git(cwd, "config", "user.email", "a@b.c")
    git(cwd, "config", "user.name", "A")
    (cwd / "notes.md").write_text("one\n")
    git(cwd, "add", ".")
    git(cwd, "commit", "-m", "initial")
    (cwd / "notes.md").write_text("two\n")
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for("Boolean(document.querySelector('.git-files input[type=checkbox]'))")
    field = "[...document.querySelectorAll('.wb-field')].find(f => f.textContent.includes('Commit message'))"
    chrome_page.eval(f"(() => {{ const i = {field}.querySelector('input, textarea'); i.value = 'Say two'; "
                     "i.dispatchEvent(new Event('input')); })()")
    chrome_page.eval("document.querySelector('.git-files input[type=checkbox]').click()")
    chrome_page.eval("[...document.querySelectorAll('.workbench button')].find(b => b.textContent === 'Stage selected')"
                     ".click()")
    wait_until(lambda: git(cwd, "diff", "--cached", "--name-only").strip() == "notes.md", what="staged")
    # the panel is drawn again around the staged file, and what was written is still there
    chrome_page.wait_for("[...document.querySelectorAll('.git-files button')].some(b => b.textContent === 'Staged')")
    assert chrome_page.eval(f"{field}.querySelector('input, textarea').value") == "Say two"
    chrome_page.eval("[...document.querySelectorAll('.workbench button')].find(b => b.textContent === 'Commit staged')"
                     ".click()")
    chrome_page.wait_for("dialog.open")
    chrome_page.eval("[...document.querySelectorAll('#dialog button')].find(b => b.textContent === 'Commit').click()")
    wait_until(lambda: git(cwd, "log", "-1", "--format=%s").strip() == "Say two", what="the commit")
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for("document.querySelector('.git-content')?.textContent.includes('Working tree clean')")
    (cwd / "notes.md").write_text("three\n")
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for(f"Boolean({field})")
    assert chrome_page.eval(f"{field}.querySelector('input, textarea').value") == ""      # committed: let go
    assert not chrome_page.exceptions


def test_files_shows_its_folder_as_steps_and_keeps_it_when_a_file_is_opened_and_closed(client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    (cwd / "src").mkdir()
    (cwd / "src" / "app.js").write_text("export const one = 1;\n")
    start(chrome_page, client, sid)
    chrome_page.eval("freehandPanels.openPanel('files')")
    chrome_page.wait_for("Boolean(document.querySelector('#drawer .file-row'))")
    folder = "[...document.querySelectorAll('#drawer .file-row .file-name')].find(b => b.textContent.trim() === %s)"
    chrome_page.eval(f"{folder % json.dumps('src')}.click()")
    # a file has the mark of its type here too, as where a reply names it
    chrome_page.wait_for(f"Boolean({folder % json.dumps('app.js')}?.querySelector('.file-type.fi-javascript'))")
    crumbs = "[...document.querySelectorAll('#drawer .crumb')].map(c => c.textContent).join('/')"
    chrome_page.wait_for(f"{crumbs}.endsWith('/src')")
    # the list's options are in its menu, not three pop-up menus above it
    assert chrome_page.eval("document.querySelectorAll('#drawer .workbench select').length") == 0
    chrome_page.eval(f"{folder % json.dumps('app.js')}.click()")
    chrome_page.wait_for("view.drawer === 'files' && !document.querySelector('.drawer-back').hidden")
    assert chrome_page.eval("document.querySelector('.drawer-tabs').hidden")
    chrome_page.eval("document.querySelector('.drawer-back').click()")
    # back in the folder the file was opened from
    chrome_page.wait_for(f"view.drawer === 'workbench' && {crumbs}.endsWith('/src')")
    chrome_page.eval("document.querySelector('#drawer .crumb').click()")
    chrome_page.wait_for("document.querySelectorAll('#drawer .crumb').length === 1")
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions


def test_activity_shows_what_runs_and_reviewing_folds_cards_away_with_undo(client, chrome_page):
    import time
    from test_no_project import record

    run, bad, done = (create(client, True) for _ in range(3))
    for sid, title in ((run, "Builds the site"), (bad, "Hit a limit"), (done, "Wrote the notes")):
        record(client.hub.controller(sid).dir, title, 1)
    client.hub.controller(bad).emit({"type": "turn_end", "status": "error", "summary": "Rate limit reached"})
    client.hub.controller(done).emit({"type": "turn_end", "status": "replied", "summary": ""})
    c = client.hub.controller(run)
    c.busy, c.asked_at = True, time.time() - 75
    c.emit({"type": "tool_start", "name": "bash", "args": {"command": "\nnpm test -- --watch=false\necho done"}})
    page = chrome_page
    start(page, client, run)                           # the open one counts as seen: not one of those
    page.eval(f"unmarkSeen({bad!r}, 0); unmarkSeen({done!r}, 0); drawSessions()")
    badges = "[...document.querySelectorAll('#inbox .badge:not([hidden])')].map(b => [b.textContent, b.title])"
    try:
        assert page.eval(badges) == [["1", "Running: 1"], ["2", "Needs review: 2"]]
        assert page.eval("new Set([...document.querySelectorAll('#inbox .badge')].map(b => b.offsetTop)).size") == 1
        page.eval("freehandWorkbench.open('tasks')")
        page.wait_for("Boolean(document.querySelector('.act-card'))")
        # running: what it is doing now, and for how long
        assert page.eval("[...document.querySelectorAll('.act-card')].map(c => c.dataset.id)") == [run]
        assert page.eval("document.querySelector('.act-now.cmd code').textContent") == "npm test -- --watch=false"
        assert page.eval("/^1:1\\d$/.test(document.querySelector('.act-clock').textContent)")
        assert page.eval("document.querySelector('.act-dot').classList.contains('working')")
        # stopping is a small square button named for a screen reader, there while the row is pointed at
        assert page.eval("document.querySelector('.act-stop').getAttribute('aria-label')") == "Stop"
        page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1})
        page.wait_for("getComputedStyle(document.querySelector('.act-stop')).opacity === '0'")
        # a described step says what the conversation says, and keeps saying it while the model thinks after it
        c.emit({"type": "tool_start", "name": "bash", "args": {"command": "ls", "description": "List the brand icons"}})
        c.emit({"type": "tool_end", "name": "bash", "ok": True})
        c.emit({"type": "model_call"})
        page.wait_for("document.querySelector('.act-now').textContent === 'List the brand icons'")
        assert not page.eval("document.querySelector('.act-now').classList.contains('cmd')")
        counts = "Object.fromEntries([...document.querySelectorAll('.act-tabs button')].map(b => " \
                 "[b.dataset.filter, b.querySelector('.count').textContent]))"
        assert page.eval(counts) == {"running": "1", "failed": "1", "unread": "2", "all": ""}
        # failed: reviewed, the card folds away; Undo brings it back
        page.eval("document.querySelector('.act-tabs [data-filter=failed]').click()")
        page.wait_for(f"document.querySelector('.act-card')?.dataset.id === {bad!r}")
        assert page.eval("document.querySelector('.act-now.bad').textContent") == "Failed: Rate limit reached"
        page.eval("document.querySelector('.act-review').click()")
        assert page.eval("document.querySelector('.act-card').classList.contains('leaving')")
        page.wait_for("!document.querySelector('.act-card') && Boolean(document.querySelector('.act-empty'))")
        assert page.eval(counts)["failed"] == ""
        assert "Marked as reviewed" in page.eval("$('toasts').textContent")
        page.eval("[...document.querySelectorAll('#toasts button')].find(b => b.textContent === 'Undo').click()")
        page.wait_for(f"document.querySelector('.act-card:not(.leaving)')?.dataset.id === {bad!r}")
        # needs review: all at once
        page.eval("document.querySelector('.act-tabs [data-filter=unread]').click()")
        page.wait_for("document.querySelectorAll('.act-card').length === 2 && !document.querySelector('.act-all').hidden")
        page.eval("document.querySelector('.act-all').click()")
        page.wait_for("!document.querySelector('.act-card') && "
                      "document.querySelector('.act-empty h3')?.textContent === 'All caught up'")
        assert page.eval(badges) == [["1", "Running: 1"]]
        assert not page.exceptions
    finally:
        c.busy = False


def test_a_turn_says_what_it_is_doing():
    from freehand.control import doing

    now = doing({"type": "model_call"}, None)
    assert now == {"kind": "thinking"}
    now = doing({"type": "tool_start", "name": "bash", "args": {"command": "\n  make all\nmake test"}}, now)
    assert now == {"kind": "command", "text": "make all"}
    assert doing({"type": "tool_output"}, now) is now
    now = doing({"type": "text", "delta": "Done"}, doing({"type": "tool_end"}, now))
    assert doing({"type": "text", "delta": "."}, now) is now and now["kind"] == "writing"
    assert doing({"type": "tool_start", "name": "read_image", "args": {}}, now) == {"kind": "tool", "text": "read_image"}
    assert doing({"type": "turn_end", "status": "replied"}, now) is None
    # a described step: its description is what Activity says, and it stays while the model thinks after it,
    # as the conversation's own live line does
    step = {"type": "tool_start", "name": "bash", "args": {"command": "make", "description": "Build the site"}}
    now = doing(step, None)
    assert now == {"kind": "command", "text": "Build the site", "label": "Build the site"}
    now = doing({"type": "model_call"}, doing({"type": "tool_end"}, now))
    assert now == {"kind": "thinking", "label": "Build the site"}
    assert doing({"type": "turn_end"}, now) is None

def test_builtin_mcp_and_skill_catalogs_install_from_settings(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    pane = "document.querySelector('dialog.settings .pane')"
    chrome_page.eval("void openSettings('mcp')")
    chrome_page.wait_for(f"Boolean({pane}) && {pane}.textContent.includes('Built-in catalog')")
    assert "Context7" in chrome_page.eval(f"{pane}.textContent")
    chrome_page.eval(f"[...{pane}.querySelectorAll('.card')].find(c => c.querySelector('b')?.textContent === 'Context7')"
                     ".querySelector('button').click()")
    wait_until(lambda: session.read_settings().get("mcp_servers", {}).get("context7")
               == {"url": "https://mcp.context7.com/mcp"}, what="the built-in MCP preset to be added")
    chrome_page.wait_for(f"{pane}.textContent.includes('Added')")
    assert "Computer Use" in chrome_page.eval(f"{pane}.textContent")
    assert "Windows 10/11 x64" in chrome_page.eval(f"{pane}.textContent")

    chrome_page.eval("[...document.querySelectorAll('#dialog nav button')].find(b => b.dataset.tab === 'skills')"
                     ".click()")
    chrome_page.wait_for(f"Boolean({pane}) && {pane}.textContent.includes('Built-in skills')"
                         " && " + pane + ".textContent.includes('systematic-debugging')")
    chrome_page.eval(f"[...{pane}.querySelectorAll('.card')].find(c => c.querySelector('b')?.textContent === 'pdf')"
                     ".querySelector('button').click()")
    wait_until(lambda: (auth.home() / "skills" / "pdf" / "SKILL.md").is_file(), what="the pdf skill to install")
    chrome_page.wait_for(f"{pane}.textContent.includes('Installed')")
    assert "pdf" in [s["name"] for s in session.skills(client.hub.cwd, project=False)]
    assert client.hub.controller(sid).agent.meta["model_calls"] == 0
    assert not chrome_page.exceptions




def _rgba_png(width, height, rgb):
    import struct
    import zlib
    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


CUA_PREVIEW_GEOMETRY = """(() => {
  const stage = document.querySelector('#cua-preview .cua-preview-stage');
  const pointer = document.querySelector('#cua-preview .cua-preview-pointer');
  const arrow = document.querySelector('#cua-preview .cua-preview-arrow');
  const shown = document.querySelector('#cua-preview .cua-preview-frame.shown');
  const s = stage.getBoundingClientRect(), p = pointer.getBoundingClientRect();
  const a = arrow.getBoundingClientRect();
  return {stageW: s.width, stageH: s.height, x: p.x - s.x, y: p.y - s.y,
          arrowX: a.x - s.x, arrowY: a.y - s.y, frameW: shown?.naturalWidth || 0,
          frames: document.querySelectorAll('#cua-preview .cua-preview-frame.shown').length,
          src: shown?.getAttribute('src') || ''};
})()"""


def test_computer_use_live_preview_moves_the_pointer_without_frame_flashes(client, chrome_page):
    import time as _time
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("view.state = Object.assign({}, view.state, {busy: true});")
    cdir = client.hub.controller(sid).dir / "cua"
    cdir.mkdir(exist_ok=True)
    first, second = _rgba_png(2, 1, (255, 0, 0)), _rgba_png(3, 1, (0, 0, 255))
    (cdir / "preview.png").write_bytes(first)
    meta = {"active": True, "enabled": True, "app": "notepad", "title": "Demo", "windowId": "42",
            "width": 800, "height": 400, "frame": 1, "updated": _time.time(), "animations": False,
            "pointer": {"x": 100, "y": 100, "gesture": "click", "seq": 1, "count": 1, "button": "left"}}
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for("Boolean(document.querySelector('#cua-preview .cua-preview-frame.shown')?.naturalWidth)")
    g = chrome_page.eval(CUA_PREVIEW_GEOMETRY)
    assert g["frames"] == 1 and g["frameW"] == 2
    assert abs(g["x"] - g["stageW"] * 0.125) < 1.5 and abs(g["y"] - g["stageH"] * 0.25) < 1.5
    assert abs(g["arrowX"] - (g["x"] - 2)) < 0.7 and abs(g["arrowY"] - (g["y"] - 2)) < 0.7
    height = g["stageH"]

    # Moving the pointer only moves the overlay: the frame is not fetched again.
    meta.update({"pointer": {"x": 600, "y": 300, "gesture": "move", "seq": 2}, "updated": _time.time()})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for(f"Math.abs(parseFloat(document.querySelector('#cua-preview .cua-preview-pointer')"
                         f".style.left) - {g['stageW'] * 0.75}) < 1.5")
    g2 = chrome_page.eval(CUA_PREVIEW_GEOMETRY)
    assert abs(g2["x"] - g2["stageW"] * 0.75) < 1.5 and abs(g2["y"] - g2["stageH"] * 0.75) < 1.5
    assert g2["frameW"] == 2 and g2["src"] == g["src"]
    status = chrome_page.eval("document.querySelector('#cua-preview .cua-preview-status').textContent")
    assert "Moving pointer" in status

    # A frame that is not written yet leaves the last good picture on screen instead of blanking the stage.
    (cdir / "preview.png").unlink()
    meta.update({"frame": 2, "updated": _time.time()})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.eval("new Promise(resolve => setTimeout(resolve, 700))")
    g3 = chrome_page.eval(CUA_PREVIEW_GEOMETRY)
    assert g3["frameW"] == 2 and g3["frames"] == 1 and abs(g3["stageH"] - height) < 0.5
    assert not chrome_page.eval("document.querySelector('#cua-preview').hidden")

    # The next good frame replaces it, still with one shown layer and the same panel height.
    (cdir / "preview.png").write_bytes(second)
    meta.update({"frame": 3, "updated": _time.time()})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for("(() => { const f = document.querySelector('#cua-preview .cua-preview-frame.shown');"
                         " return f?.naturalWidth === 3 && f.src.includes('v=3'); })()")
    g4 = chrome_page.eval(CUA_PREVIEW_GEOMETRY)
    assert g4["frames"] == 1 and abs(g4["stageH"] - height) < 0.5
    assert not chrome_page.exceptions


def test_computer_use_settings_and_live_preview_panel(client, chrome_page):
    import time as _time
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("view.state = Object.assign({}, view.state, {busy: true});")
    png = _rgba_png(1, 1, (255, 0, 0))
    cdir = client.hub.controller(sid).dir / "cua"
    cdir.mkdir(exist_ok=True)
    (cdir / "preview.png").write_bytes(png)
    meta = {"active": True, "enabled": True, "app": "notepad", "title": "Demo Doc", "windowId": "42",
            "width": 1000, "height": 500, "frame": 1, "updated": _time.time(), "animations": True,
            "pointer": {"x": 250, "y": 100, "gesture": "click", "seq": 1, "count": 1, "button": "left"}}
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for("Boolean(document.querySelector('#cua-preview'))"
                         " && !document.querySelector('#cua-preview').hidden"
                         " && Boolean(document.querySelector('#cua-preview .cua-preview-frame.shown')?.naturalWidth)")
    title = chrome_page.eval("document.querySelector('#cua-preview .cua-preview-title').textContent")
    assert title.startswith("notepad")
    assert chrome_page.eval("document.querySelector('#cua-preview').classList.contains('animations')")
    assert "Clicking" in chrome_page.eval("document.querySelector('#cua-preview .cua-preview-status').textContent")
    geom = chrome_page.eval(CUA_PREVIEW_GEOMETRY)
    assert abs(geom["x"] - geom["stageW"] * 0.25) < 1.5 and abs(geom["y"] - geom["stageH"] * 0.20) < 1.5

    # While the model works, a preview that briefly stops refreshing (it is thinking between steps) keeps the panel
    # on screen without blinking out; it hides once the turn is over.
    chrome_page.eval("window.__cuaHidden = [];"
                     "const box = document.querySelector('#cua-preview');"
                     "new MutationObserver(() => window.__cuaHidden.push(box.hidden))"
                     ".observe(box, {attributes: true, attributeFilter: ['hidden']});")
    meta.update({"active": False, "updated": 1.0})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.eval("new Promise(resolve => setTimeout(resolve, 900))")
    assert not chrome_page.eval("document.querySelector('#cua-preview').hidden")
    assert chrome_page.eval("window.__cuaHidden") == []
    assert chrome_page.eval("document.querySelector('#cua-preview .cua-preview-frame.shown')?.naturalWidth") == 1

    meta.update({"active": True, "updated": _time.time(), "animations": False})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for("!document.querySelector('#cua-preview').classList.contains('animations')")
    chrome_page.eval("view.state = Object.assign({}, view.state, {busy: false});")
    chrome_page.wait_for("document.querySelector('#cua-preview').hidden", timeout=8)

    # Settings → Computer Use exposes the three switches and saves the global preference.
    chrome_page.eval("view.state = Object.assign({}, view.state, {busy: true});")
    meta.update({"updated": _time.time(), "frame": 2})
    (cdir / "preview.json").write_text(json.dumps(meta), encoding="utf-8")
    chrome_page.wait_for("!document.querySelector('#cua-preview').hidden")
    chrome_page.eval("void openSettings('computer')")
    pane = "document.querySelector('dialog.settings .pane')"
    chrome_page.wait_for(f"Boolean({pane}) && {pane}.textContent.includes('Operation animations')")
    text = chrome_page.eval(f"{pane}.textContent")
    assert "Live preview" in text and "Allow system mouse and keyboard" in text
    chrome_page.eval("[...document.querySelectorAll('dialog.settings .pane .card')]"
                     ".find(c => c.querySelector('b')?.textContent === 'Operation animations')"
                     ".querySelector('.switch').click()")
    wait_until(lambda: session.load_settings().get("computer_animations") is False,
               what="the Computer Use animation switch to be saved")
    chrome_page.eval("[...document.querySelectorAll('dialog.settings .pane .card')]"
                     ".find(c => c.querySelector('b')?.textContent === 'Allow system mouse and keyboard')"
                     ".querySelector('.switch').click()")
    wait_until(lambda: session.load_settings().get("computer_allow_system_input") is False,
               what="the system input switch to be saved")

    # Turning live preview off hides the panel and the endpoint reports it disabled.
    session.save_setting("computer_preview", False)
    chrome_page.wait_for("document.querySelector('#cua-preview').hidden")
    assert client.request(f"/api/sessions/{sid}/cua-preview")[1]["active"] is False
    assert not chrome_page.exceptions


def test_drive_paths_are_navigable_and_match_git_in_changed_files(client, chrome_page, monkeypatch):
    sid = create(client)
    start(chrome_page, client, sid)
    root = 'C:/Work/Sample Project'
    folder = root + '/src/组件'
    real_get = client.hub.workbench.get
    visited = []

    def files(action, data):
        if action != 'files':
            return real_get(action, data)
        visited.append(data.get('path'))
        names = ('app.py',) if data.get('mode') == 'changed' else ('app.py', 'unchanged.py')
        return {'folder': folder, 'root': root, 'items': [
            {'path': folder + '/' + name, 'name': name, 'bytes': 1024, 'modified': 0, 'directory': False}
            for name in names]}
    monkeypatch.setattr(client.hub.workbench, 'get', files)
    changes = {'files': [{'path': 'src/组件/app.py'}]}
    monkeypatch.setattr(client.hub.controller(sid), 'changes', lambda commit, to: changes)
    page = chrome_page
    page.eval("freehandWorkbench.open('files')")
    page.wait_for("document.querySelectorAll('.file-row').length === 2")
    assert page.eval("[...document.querySelectorAll('.files-bar .crumb')].map(e=>e.textContent)") == [
        'Sample Project', 'src', '组件']
    assert page.eval('baseName(' + json.dumps(folder + r'\app.py') + ')') == 'app.py'
    assert page.eval('baseName(' + json.dumps(r'/src/a\b.py') + ')') == r'a\b.py'
    page.eval('document.querySelector(\'[aria-label="Folder actions"]\').click()')
    page.eval("[...document.querySelectorAll('.pop button')].find(e=>e.textContent.includes('Changed files')).click()")
    page.wait_for("document.querySelectorAll('.file-row').length === 1")
    assert page.eval("document.querySelector('.file-row .file-name').textContent") == 'app.py'
    page.eval("document.querySelectorAll('.files-bar .crumb')[1].click()")
    wait_until(lambda: visited[-1] == root + '/src', what='native parent path')
    assert not page.exceptions and not client.hub.controller(sid).agent.meta['model_calls']


def test_the_git_panel_of_a_folder_outside_a_repository_explains_and_offers_nothing_to_retry(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for("Boolean(document.querySelector('#drawer-body .panel-empty'))")
    said = chrome_page.eval("document.querySelector('#drawer-body .workbench').textContent")
    assert said.startswith("Not a Git repository") and "fatal" not in said
    assert not chrome_page.eval("Boolean(document.querySelector('#drawer-body .workbench :is(button, .wb-error)'))")
    assert not chrome_page.exceptions


def test_cua_preview_polls_slowly_while_the_conversation_is_idle(client, chrome_page):
    sid = create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      window.__cuaPolls = 0;
      const real = window.fetch;
      window.fetch = function(input, ...rest) {
        if (String(input).includes('/cua-preview')) __cuaPolls++;
        return real.call(this, input, ...rest);
      };
      view.state = Object.assign({}, view.state, {busy: false, elsewhere: false});
      return true;
    })()""")
    chrome_page.eval("new Promise((resolve) => setTimeout(resolve, 700))")
    before = chrome_page.eval("__cuaPolls")
    chrome_page.eval("new Promise((resolve) => setTimeout(resolve, 700))")
    assert chrome_page.eval("__cuaPolls") - before <= 1     # not four requests a second while nothing runs
    chrome_page.eval("view.state = Object.assign({}, view.state, {busy: true}); true")
    before = chrome_page.eval("__cuaPolls")
    chrome_page.eval("new Promise((resolve) => setTimeout(resolve, 800))")
    assert chrome_page.eval("__cuaPolls") - before >= 2     # working turns go back to the quick preview poll


def test_git_names_an_untracked_file_as_a_person_would_and_offers_the_commit_once_something_is_staged(
        client, chrome_page):
    sid = create(client)
    cwd = client.hub.cwd
    git(cwd, "init", "-b", "main")
    (cwd / "new.md").write_text("one\n")
    start(chrome_page, client, sid)
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for("Boolean(document.querySelector('.git-files .git-st'))")
    assert chrome_page.eval("(s => [s.textContent, s.title])(document.querySelector('.git-files .git-st'))") == [
        "U", "Untracked"]
    commit = "[...document.querySelectorAll('.git-commit .btn')].find(b => b.textContent === 'Commit staged')"
    assert not chrome_page.eval(f"{commit}.classList.contains('ink')")
    assert chrome_page.eval("document.querySelector('.git-message input').placeholder") == "Commit message"
    git(cwd, "add", ".")
    chrome_page.eval("freehandWorkbench.open('git')")
    chrome_page.wait_for(f"{commit}?.classList.contains('ink')")
    assert chrome_page.eval("document.querySelector('.git-files .git-st').textContent") == "A"
    assert not chrome_page.exceptions
