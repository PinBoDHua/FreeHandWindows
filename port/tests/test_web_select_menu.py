"""Select controls open the app's own list, with pointer and keyboard, rather than the system popup."""
from __future__ import annotations

import browser_ui as ui
import test_web_timeline as timeline

page = timeline.page
FONT_SIZE = 'dialog.settings select[aria-label="Font size"]'
SELECT = f"document.querySelector({FONT_SIZE!r})"
MENU = "document.querySelector('.pop.select-menu')"


def appearance(page):
    page.eval("void openSettings('appearance')")
    page.wait_for(f"Boolean({SELECT})")


def test_a_settings_select_opens_the_apps_list_and_picks_an_option(page):
    appearance(page)
    assert page.eval(f"{SELECT}.value") == "14"
    ui.click(page, FONT_SIZE)
    page.wait_for(f"Boolean({MENU})")
    assert page.eval(f"{MENU}.parentElement === dialog")
    assert page.eval(f"{MENU}.getAttribute('role') === 'listbox' && "
                     f"{MENU}.getAttribute('aria-label') === 'Font size'")
    assert page.eval(f"{SELECT}.getAttribute('aria-expanded') === 'true'")
    assert page.eval(f"{MENU}.querySelector('[role=option][aria-selected=true]').textContent") == "14 px"
    assert page.eval(f"Boolean({MENU}.querySelector('[role=option][aria-selected=true] .i'))")
    # the list lines up with its control: same width and text start, right edges level
    geometry = page.eval(f"""(() => {{
      const box = {SELECT}.getBoundingClientRect(), pop = {MENU}.getBoundingClientRect();
      const label = {MENU}.querySelector('.select-option-label').getBoundingClientRect();
      const pad = parseFloat(getComputedStyle({SELECT}).paddingLeft);
      return [Math.abs(pop.width - box.width), Math.abs(pop.right - box.right),
              Math.abs(label.left - (box.left + pad))];
    }})()""")
    assert max(geometry) < 1, geometry
    ui.review_screenshots(page, "select-menu-settings")
    # clicking a row updates the native select, runs its change listeners and hands focus back
    ui.click(page, '.pop.select-menu [data-value="16"]')
    page.wait_for(f"{SELECT}.value === '16'")
    assert page.eval("document.documentElement.style.getPropertyValue('--user-font-size')") == "16px"
    assert page.eval(f"!{MENU} && {SELECT}.getAttribute('aria-expanded') === 'false'")
    assert page.eval(f"document.activeElement === {SELECT}")


def test_keyboard_opens_moves_and_cancels_the_select_list(page):
    appearance(page)
    page.eval(f"{SELECT}.focus()")
    ui.key(page, "ArrowDown")
    page.wait_for(f"Boolean({MENU})")
    assert page.eval("document.activeElement.textContent") == "14 px"
    ui.key(page, "ArrowDown")
    assert page.eval("document.activeElement.textContent") == "15 px"
    ui.key(page, "End")
    assert page.eval("document.activeElement.textContent") == "22 px"
    ui.key(page, "Escape")
    page.wait_for(f"!{MENU}")
    assert page.eval("dialog.open")
    assert page.eval(f"document.activeElement === {SELECT} && {SELECT}.value === '14' && "
                     f"!{SELECT}.classList.contains('open')")
    # reopening from the keyboard starts at the current value, and Enter picks the focused row
    ui.key(page, "Enter")
    page.wait_for(f"Boolean({MENU})")
    assert page.eval("document.activeElement.textContent") == "14 px"
    ui.key(page, "ArrowDown")
    ui.key(page, "Enter")
    page.wait_for(f"{SELECT}.value === '15'")
    assert page.eval("document.documentElement.style.getPropertyValue('--user-font-size')") == "15px"
    assert page.eval(f"!{MENU}")


def test_clicking_the_select_again_or_outside_closes_its_list(page):
    appearance(page)
    ui.click(page, FONT_SIZE)
    page.wait_for(f"Boolean({MENU})")
    ui.click(page, FONT_SIZE)
    page.wait_for(f"!{MENU}")
    assert page.eval(f"{SELECT}.value === '14' && document.activeElement === {SELECT}")
    ui.click(page, FONT_SIZE)
    page.wait_for(f"Boolean({MENU})")
    ui.click(page, "dialog.settings .page-head h2")
    page.wait_for(f"!{MENU}")
    assert page.eval("dialog.open")
    assert not page.exceptions
