"""Screen-reader announcements, dialog names, keyboard wiring and contrast in the real browser."""
from __future__ import annotations

import test_web_timeline

from browser_ui import key

page = test_web_timeline.page


def test_a_notice_is_a_live_region_and_reaches_the_announcer(page):
    assert page.eval("$('notice').getAttribute('role')") == "status"
    assert page.eval("$('notice').getAttribute('aria-live')") == "polite"
    page.eval("notice('The command could not be started.')")
    assert page.eval("$('notice').hidden") is False
    page.wait_for("$('announce').textContent.includes('could not be started')")


def test_dialogs_are_named_and_give_focus_back_to_their_opener(page):
    page.eval("(() => { const b = document.createElement('button'); b.id = 'opener-test';"
              " b.textContent = 'open'; document.body.append(b); b.focus();"
              " window.__opened = openDialog((box) => box.append(el('h2', '', 'A named dialog'))); })()")
    page.wait_for("dialog.open")
    assert page.eval("document.getElementById(dialog.getAttribute('aria-labelledby'))?.textContent") \
        == "A named dialog"
    key(page, "Escape")
    page.wait_for("!dialog.open")
    page.wait_for("document.activeElement.id === 'opener-test'")


def test_the_suggestion_list_is_wired_to_the_composer(page):
    page.eval("showPopup([{key: '/help', detail: 'list commands'}, {key: '/model', detail: 'switch'}],"
              " (item) => { window.picked = item.key; })")
    assert page.eval("$('input').getAttribute('aria-expanded')") == "true"
    assert page.eval("$('input').getAttribute('aria-activedescendant')") == "suggestion-0"
    assert page.eval("[...$('popup').children].every(b => b.tabIndex === -1 && b.getAttribute('role') === 'option')")
    page.eval("$('popup').children[1].click()")
    assert page.eval("window.picked") == "/model"
    page.eval("hidePopup()")
    assert page.eval("$('input').getAttribute('aria-expanded')") == "false"
    assert page.eval("$('input').getAttribute('aria-activedescendant')") is None


def test_secondary_text_has_aa_contrast_in_both_themes(page):
    script = """(() => {
      const rgb = (node, pseudo) => getComputedStyle(node, pseudo).color.match(/[0-9.]+/g).slice(0, 3).map(Number);
      const lum = (c) => { const [r, g, b] = c.map((v) => { v /= 255;
        return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
        return .2126 * r + .7152 * g + .0722 * b; };
      const ratio = (a, b) => { const x = lum(a), y = lum(b);
        return (Math.max(x, y) + .05) / (Math.min(x, y) + .05); };
      const parse = (hex) => { const n = parseInt(hex.trim().slice(1), 16);
        return [(n >> 16) & 255, (n >> 8) & 255, n & 255]; };
      const bg = parse(getComputedStyle(document.documentElement).getPropertyValue('--bg'));
      return { hint: ratio(rgb($('hint')), bg), placeholder: ratio(rgb($('input'), '::placeholder'), bg) };
    })()"""
    for theme in ("light", "dark"):
        page.eval(f"applyTheme('{theme}')")
        ratios = page.eval(script)
        assert min(ratios.values()) >= 4.5, (theme, ratios)


def test_opening_the_drawer_names_it_and_moves_focus_into_it(page):
    page.eval("openDrawer('files', 'File preview', [], [el('div', '', 'body')])")
    assert page.eval("document.activeElement.id") == "drawer-close"
    assert page.eval("$('drawer').getAttribute('aria-labelledby')") == "drawer-title"
    page.eval("closeDrawer()")