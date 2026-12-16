"""The footer's session statistics, token usage and context popovers in a real browser."""
from __future__ import annotations

import json

import browser_ui as ui
import test_web_e2e as e2e
import test_workbench as wb
from freehand import server

chrome_page = e2e.chrome_page
client = wb.client


def open_session(page, client, sid):
    page.navigate(server.address(client.httpd, client.hub) + "#" + sid)
    page.wait_for(f"view.session === {json.dumps(sid)} && Boolean(view.state) && Boolean(view.stream)"
                  " && !sessionReady && !view.reconnecting")


def fixture_session(client):
    sid = wb.create(client)
    controller = client.hub.controller(sid)
    controller.agent.meta.update(
        input_tokens=76_611_665, cached_tokens=76_337_280, cache_write_tokens=0, output_tokens=243_582,
        model_calls=237, model_latency_s=1271.0, tool_latency_s=882.0,
        first_token_s=459.0, ttft_calls=237, last_context_tokens=490_000)
    controller.agent.cfg["context_window"] = 1_000_000
    controller.agent.items = [{"role": "user", "content": [{"type": "input_text", "text": "word " * 80_000}]}]
    controller.save_messages([{"id": "m1", "text": "one", "time": 1, "items": 0},
                              {"id": "m2", "text": "two", "time": 2, "items": 1}])
    return sid


def test_metrics_bar_and_popovers_localize_and_stay_in_view(client, chrome_page):
    page = chrome_page
    sid = fixture_session(client)
    open_session(page, client, sid)
    page.eval("freehandLanguage('en')")
    page.wait_for("view.state.stats.steps === 237 && $('stat-session').textContent.includes('237 steps')")
    assert page.eval("$('stat-session').textContent") == "2 turns 237 steps · 300 tok/s"
    assert page.eval("$('stat-tokens').textContent") == "76.9M tok · cache hit 99.6%"
    assert page.eval("$('stat-context').textContent") == "49%"
    assert page.eval("$('metrics').checkVisibility() && $('stat-context').querySelector('svg.ring') !== null")

    ui.click(page, "#stat-session")
    page.wait_for("Boolean(document.querySelector('.stats-pop.session-pop'))")
    text = page.eval("document.querySelector('.stats-pop').textContent")
    assert all(s in text for s in ["Session stats", "2 turns 237 steps", "Model time", "21m 11s",
                                   "Tool call time", "14m 42s", "Average first token (TTFT)", "2s",
                                   "Output speed (TPS)", "300 tok/s"])
    ui.key(page, "Escape")
    assert page.eval("!document.querySelector('.stats-pop')")

    page.eval("freehandLanguage('zh')")
    page.wait_for("$('stat-session').textContent === '2 轮 237 步 · 300 tok/s'")
    assert page.eval("$('stat-tokens').textContent") == "76.9M tok · 缓存命中 99.6%"
    ui.click(page, "#stat-session")
    page.wait_for("document.querySelector('.stats-pop')?.textContent.includes('会话统计')")
    text = page.eval("document.querySelector('.stats-pop').textContent")
    assert all(s in text for s in ["2 轮 237 步", "模型用时", "21分11秒", "工具调用用时", "14分42秒",
                                   "首 token 平均（TTFT）", "2秒", "输出速度（TPS）", "300 tok/s"])
    ui.click(page, "#input")
    assert page.eval("!document.querySelector('.stats-pop')")

    ui.click(page, "#stat-tokens")
    page.wait_for("document.querySelector('.stats-pop')?.textContent.includes('缓存命中')")
    text = page.eval("document.querySelector('.stats-pop').textContent")
    assert all(s in text for s in ["Token 用量", "76,855,247 tok", "缓存命中", "99.6%", "未缓存输入", "274,385 tok",
                                   "缓存读取", "76,337,280 tok", "输出", "243,582 tok"])
    ui.key(page, "Escape")

    ui.click(page, "#stat-context")
    page.wait_for("document.querySelector('.stats-pop')?.textContent.includes('对话消息')")
    text = page.eval("document.querySelector('.stats-pop').textContent")
    assert all(s in text for s in ["上下文已用 49%", "~490K / 1M", "系统提示词", "工具定义", "对话消息", "~"])
    assert page.eval("document.querySelectorAll('.stats-pop .ctx-fill > i').length") == 3
    assert page.eval("document.querySelector('.stats-pop .ctx-fill').style.width") == "49%"
    ui.key(page, "Escape")

    page.set_viewport(320, 600)
    page.wait_for("[...document.querySelectorAll('#metrics .metric')].every(b => b.checkVisibility())")
    assert page.eval("""(() => {
      const boxes = [...document.querySelectorAll('#metrics .metric')].map(b => b.getBoundingClientRect());
      return boxes.every(b => b.left >= 0 && b.right <= innerWidth + 0.5)
        && document.documentElement.scrollWidth <= innerWidth;
    })()""")
    ui.click(page, "#stat-context")
    page.wait_for("Boolean(document.querySelector('.stats-pop'))")
    assert page.eval("""(() => {
      const r = document.querySelector('.stats-pop').getBoundingClientRect();
      return r.left >= 0 && r.right <= innerWidth + 0.5 && r.top >= 0 && r.bottom <= innerHeight + 0.5;
    })()""")
    assert not page.exceptions


def test_metrics_follow_live_events_and_refresh_an_open_popover(client, chrome_page):
    page = chrome_page
    sid = fixture_session(client)
    open_session(page, client, sid)
    page.eval("freehandLanguage('en')")
    page.wait_for("view.state.stats.steps === 237")
    stats = """{rounds: 3, steps: 4, model_time_s: 61, tool_time_s: 12, ttft_avg_s: 1.5, ttft_calls: 4,
      tps: 25, input_tokens: 10000, cached_tokens: 5000, output_tokens: 500, total_tokens: 10500,
      cache_hit: 0.5, context_tokens: 2000, context_window: 10000, context_share: 0.2}"""
    page.eval(f"applyStats({stats})")
    page.wait_for("$('stat-session').textContent === '3 turns 4 steps · 25 tok/s'")
    assert page.eval("$('stat-tokens').textContent") == "10.5K tok · cache hit 50.0%"
    assert page.eval("$('stat-context').textContent") == "20%"
    ui.click(page, "#stat-session")
    page.wait_for("document.querySelector('.stats-pop')?.textContent.includes('3 turns 4 steps')")
    page.eval("applyStats({...view.state.stats, steps: 5})")
    page.wait_for("document.querySelector('.stats-pop')?.textContent.includes('3 turns 5 steps')")
    assert page.eval("view.state.stats.steps === 5")
    ui.key(page, "Escape")
    assert page.eval("!document.querySelector('.stats-pop')")
    assert not page.exceptions
