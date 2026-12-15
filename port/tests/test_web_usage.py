"""The Usage page in Settings: the total first, the days as a chart, each model's share; no model APIs."""
from __future__ import annotations

import test_web_e2e as e2e
import test_workbench as wb
from browser_ui import click, review_screenshots
from test_web_workbench import start

chrome_page = e2e.chrome_page
client = wb.client

# sessions over the last weeks and two on the first of last month, three models, one with no known price
FAKE_USAGE = """(() => {
  const now = Date.now() / 1000, day = 86400, items = [];
  const plan = [[0, 'acme-gpt-6-astra', 60], [1, 'claude-opus-5-5', 12], [3, 'acme-gpt-6-astra', 80],
                [5, 'gpt-6.1-sol', 9], [9, 'claude-opus-5-5', 40], [10, 'local-model', 0], [12, 'gpt-6.1-sol', 3]];
  for (const [ago, model, cost] of plan) items.push({ id: `s${items.length}`, updated: now - ago * day, cost,
    cost_known: cost > 0, model, input: cost * 400000, output: cost * 2500 });
  // the first moment of last month: inside "the same days last month" whatever today is
  const d = new Date(), last = new Date(d.getFullYear(), d.getMonth() - 1, 1) / 1000 + 1;
  items.push({ id: 'old1', updated: last, cost: 50, cost_known: true, model: 'acme-gpt-6-astra',
               input: 1, output: 1 },
             { id: 'old2', updated: last, cost: 30, cost_known: true, model: 'claude-opus-5-5', input: 1, output: 1 });
  const real = window.fetch;
  window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage')
    ? Promise.resolve(new Response(JSON.stringify({ items, note: 'Local session estimates.' })))
    : real(path, options);
})()"""


def test_the_first_and_last_days_of_the_week_agree_with_the_chart(client, chrome_page):
    start(chrome_page, client, wb.create(client))
    chrome_page.eval("""(() => {
      const real = fetch;
      const items = [7, 6, 0].map(ago => {
        const d = new Date();
        d.setDate(d.getDate() - ago); d.setHours(0, 0, 0, 0);
        return {id:"same", cost:ago + 1, updated:d / 1000, model:"example"};
      });
      window.fetch = (path, options) => String(path).startsWith("/api/workbench/usage")
        ? Promise.resolve(Response.json({ items })) : real(path, options);
    })()""")
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("document.querySelectorAll('.usage-chart .hits > div').length === 7")
    assert chrome_page.eval("document.querySelector('.usage-total b').textContent") == "$8.00"
    assert chrome_page.eval("document.querySelector('.usage-stat b').textContent") == "1"


def test_usage_page_leads_with_the_total_and_shows_each_models_share(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.set_viewport(1280, 1150)
    chrome_page.eval(FAKE_USAGE)
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-model'))")
    # the last 7 days first, then this month and this year
    assert chrome_page.eval("[...document.querySelectorAll('.usage-head .seg button')].map(b => b.textContent)") \
        == ["7 days", "This month", "This year"]
    assert chrome_page.eval("document.querySelector('.usage-head .seg button.on').textContent") == "7 days"
    assert chrome_page.eval("document.querySelector('.usage-total .change').textContent").endswith("the 7 days before")
    # each model's share is an arc of one ring, and its row in the legend says the same
    rows = chrome_page.eval("[...document.querySelectorAll('.usage-model')].map(r => "
                            "[r.querySelector('.share').textContent, r.querySelector('.amount').textContent])")
    assert rows == [["87%", "$140.00"], ["7%", "$12.00"], ["6%", "$9.00"]]
    ring = "getComputedStyle(document.querySelector('.usage-ring .paint')).backgroundImage"
    assert chrome_page.eval(ring).startswith("conic-gradient(") and "color-mix" not in chrome_page.eval(ring)
    assert chrome_page.eval("document.querySelector('.usage-ring .middle b').textContent") == "$161.00"
    chrome_page.eval("document.querySelectorAll('.usage-model')[1].dispatchEvent(new MouseEvent('mouseenter'))")
    assert chrome_page.eval("document.querySelector('.usage-ring .middle').textContent").startswith("7%")
    assert chrome_page.eval("document.querySelectorAll('.usage-model')[1].classList.contains('on')")
    # this month against the same days of the last one
    click(chrome_page, "dialog.settings .usage-head .seg button:nth-child(2)")
    chrome_page.wait_for("document.querySelector('.usage-total .label').textContent === 'Spent this month'")
    assert chrome_page.eval("document.querySelector('.usage-total .change').textContent").endswith("last month")
    review_screenshots(chrome_page, "usage-month")
    click(chrome_page, "dialog.settings .usage-head .seg button:nth-child(3)")
    chrome_page.wait_for("document.querySelectorAll('.usage-chart .hits > div').length === 12")
    # a bar a month, January to December, as tall as what was spent then, each painted as the README's benchmark
    # bars are; no amount is shown until the pointer asks
    paints = chrome_page.eval("[...document.querySelectorAll('.usage-chart .bar')]"
                              ".map(b => getComputedStyle(b).backgroundImage)")
    assert len(set(paints)) == 1 and paints[0].count("radial-gradient(") == 2
    assert chrome_page.eval("getComputedStyle(document.querySelector('.usage-tip')).opacity") == "0"
    # the pointer on this month reads it: what was spent then, and by then all the year's spending
    x, y = chrome_page.eval("(() => {const r = document.querySelectorAll('.usage-chart .hits > div')"
                            "[new Date().getMonth()].getBoundingClientRect();"
                            " return [r.x + r.width / 2, r.bottom - 4]})()")
    chrome_page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    chrome_page.wait_for("document.querySelector('.usage-chart').classList.contains('reading')")
    year = chrome_page.eval("document.querySelector('.usage-total b').textContent")
    assert chrome_page.eval("document.querySelector('.usage-tip').textContent").endswith(f"{year} to date")
    review_screenshots(chrome_page, "usage-year")
    chrome_page.set_viewport(390, 760)
    assert chrome_page.eval("$('dialog').scrollWidth <= $('dialog').clientWidth")
    review_screenshots(chrome_page, "usage-narrow")
    assert not chrome_page.exceptions


def test_usage_page_opens_on_the_service_in_use_and_keeps_a_plan_apart_from_money_spent(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    mine = chrome_page.eval("view.state.service")
    assert mine
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000, row = (id, service, plan, cost) => ({ id, updated: now - 60, cost, plan, service,
        cost_known: true, model: 'gpt-6.1-sol', input: 1000, output: 10 });
      const items = [row('a', %r, false, 5), row('b', 'ChatGPT plan', true, 2),
                     row('c', 'gateway.example', false, 40)];
      const limits = [{ id: 'chatgpt', name: 'ChatGPT', service: 'ChatGPT plan', state: 'ok', plan: 'plus',
        source: 'Codex CLI', windows: [
          { id: 'primary', minutes: 300, used_percent: 4, resets_at: now + 9000 },
          { id: 'secondary', minutes: 10080, used_percent: 41, resets_at: now + 500000 }] }];
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage') ? answer({ items, note: '' })
        : String(path).startsWith('/api/workbench/limits') ? answer({ items: limits }) : real(path, options);
    })()""" % mine)
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-filter select'))")
    picked = "document.querySelector('dialog.settings .usage-filter select')"
    assert chrome_page.eval(f"[{picked}.value, [...{picked}.options].map(o => o.textContent)]") \
        == [mine, ["All services", mine, "ChatGPT plan", "gateway.example"]]
    total = "document.querySelector('.usage-total b').textContent"
    assert chrome_page.eval(total) == "$5.00"
    assert not chrome_page.eval("Boolean(document.querySelector('.usage-limits'))")     # not this service's limits
    choose = picked + ".value = %r; " + picked + ".dispatchEvent(new Event('change'))"
    chrome_page.eval(choose % "ChatGPT plan")
    chrome_page.wait_for(f"{total} === '$2.00'")
    assert chrome_page.eval("document.querySelector('.usage-total .label').textContent") \
        == "Covered by your plan in the last 7 days, at API prices"
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit')].map(r => "
                            "[r.querySelector('.what b').textContent, r.querySelector('.left').textContent, "
                            "r.querySelector('.ring').style.getPropertyValue('--left')])") \
        == [["5h limit", "96% left", "96"], ["Weekly limit", "59% left", "59"]]
    chrome_page.eval(choose % "")
    chrome_page.wait_for(f"{total} === '$47.00'")
    assert chrome_page.eval("document.querySelector('.usage-total .label').textContent") == "Spent in the last 7 days"


def test_usage_page_shows_a_deepseek_api_balance(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000, items = [{ id: 's1', updated: now - 60, cost: 0.2, plan: false,
        service: 'DeepSeek API', cost_known: true, model: 'deepseek-flash', input: 1000, output: 100 }];
      const limits = [{ id: 'deepseek', name: 'DeepSeek', service: 'DeepSeek API', state: 'ok',
        source: 'DeepSeek API', manage: 'https://platform.deepseek.com/top_up', available: true,
        balances: [{ currency: 'CNY', total: '5.95', granted: '0.00', topped_up: '5.95' }] }];
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage') ? answer({ items, note: '' })
        : String(path).startsWith('/api/workbench/limits') ? answer({ items: limits }) : real(path, options);
    })()""")
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-filter select'))")
    picked = "document.querySelector('dialog.settings .usage-filter select')"
    chrome_page.eval(f"{picked}.value = 'DeepSeek API'; {picked}.dispatchEvent(new Event('change'))")
    chrome_page.wait_for("Boolean(document.querySelector('.usage-limit.balance'))")
    assert chrome_page.eval("document.querySelector('.usage-limits-slot h3').textContent") == "Quota & balance"
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit.balance .what b')]"
                            ".map(n => n.textContent)") == ["Available balance"]
    assert chrome_page.eval("document.querySelector('.usage-limit.balance .what span').textContent") \
        == "CNY · Topped up ¥5.95 · Granted ¥0.00"
    assert chrome_page.eval("document.querySelector('.usage-limit.balance .left').textContent") == "¥5.95"
    link = "document.querySelector('.usage-limit-group .fine-print a')"
    assert chrome_page.eval(f"[{link}.textContent, {link}.href]") == [
        "Top up ↗", "https://platform.deepseek.com/top_up"]
    review_screenshots(chrome_page, "usage-balance")
    assert not chrome_page.exceptions


def test_models_connections_and_the_sidebar_show_the_deepseek_balance(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const connections = { active: 'ds1', presets: [
          { id: 'chatgpt', name: 'ChatGPT', config: { provider: 'openai-responses', auth: 'chatgpt' } },
          { id: 'deepseek', name: 'DeepSeek', config: { provider: 'openai-chat',
            api_base: 'https://api.deepseek.com/v1', auth: 'api_key', api_key_env: 'DEEPSEEK_API_KEY',
            model: 'deepseek-v4-pro' } }],
        items: [{ id: 'ds1', name: 'DeepSeek', default_model: null, models: ['deepseek-flash'],
          config: { provider: 'openai-chat', model: 'deepseek-flash', api_base: 'https://api.deepseek.com/v1',
            auth: 'api_key', api_key_env: 'DEEPSEEK_API_KEY' },
          credential: { ready: true, source: 'saved' } }] };
      const limits = [{ id: 'deepseek', name: 'DeepSeek', service: 'DeepSeek API', state: 'ok',
        source: 'DeepSeek API', manage: 'https://platform.deepseek.com/top_up', available: true,
        balances: [{ currency: 'CNY', total: '5.95', granted: '0.00', topped_up: '5.95' }] }];
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => {
        const p = String(path);
        if (p.startsWith('/api/workbench/connection-models')) {
          return answer({ models: ['deepseek-flash'], current: 'deepseek-flash', metadata: {} });
        }
        if (p.startsWith('/api/workbench/connections')) return answer(connections);
        if (p.startsWith('/api/workbench/limits')) return answer({ items: limits });
        return real(path, options);
      };
    })()""")
    chrome_page.eval("void openSettings('account')")
    chrome_page.wait_for("Boolean(document.querySelector('#dialog .model-conn .svc-quota'))")
    assert chrome_page.eval("document.querySelector('#dialog .model-conn .svc-quota').textContent") \
        == "Balance ¥5.95"
    assert chrome_page.eval("document.querySelector('#dialog .model-conn .svc-quota').title") \
        == "DeepSeek API · CNY · Topped up ¥5.95 · Granted ¥0.00"
    # the sidebar indicator shows the same balance and its breakdown on hover/focus; zero or unavailable turns red
    chrome_page.eval("drawService('DeepSeek API')")
    chrome_page.wait_for("document.querySelector('#service .quota-amount')?.textContent === '¥5.95'")
    assert not chrome_page.eval("$('service-wrap').hidden || $('service-card').hidden")
    card = "document.querySelector('#service-card').textContent"
    assert chrome_page.eval("[...document.querySelectorAll('#service-card .balance-total .what')]"
                            ".map(n => n.textContent)") == ["Balance"]
    assert chrome_page.eval(f"{card}.includes('Topped up ¥5.95') && {card}.includes('Granted ¥0.00')")
    link = "document.querySelector('#service-card a')"
    assert chrome_page.eval(f"[{link}.textContent, {link}.href]") == [
        "Top up ↗", "https://platform.deepseek.com/top_up"]
    chrome_page.eval("serviceLimits.item.available = false; paintService()")
    assert chrome_page.eval("document.querySelector('#service .quota-amount').classList.contains('low')")
    assert "Unavailable" in chrome_page.eval("document.querySelector('#service-card').textContent")
    chrome_page.eval("serviceLimits.item.available = true; paintService()")
    review_screenshots(chrome_page, "models-quota")
    chrome_page.eval("freehandLanguage('zh'); paintService()")
    chrome_page.wait_for("document.querySelector('#service-card').textContent.includes('余额')")
    assert "已充值" in chrome_page.eval("document.querySelector('#service-card').textContent")
    assert not chrome_page.exceptions


def test_service_balance_card_reaches_the_top_up_link_with_the_pointer(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const limits = [{ id: 'deepseek', name: 'DeepSeek', service: 'DeepSeek API', state: 'ok',
        source: 'DeepSeek API', manage: 'https://platform.deepseek.com/top_up', available: true,
        balances: [{ currency: 'CNY', total: '12.17', granted: '0.00', topped_up: '12.17' }] }];
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/limits')
        ? answer({ items: limits }) : real(path, options);
    })()""")
    chrome_page.eval("drawService('DeepSeek API')")
    chrome_page.wait_for("document.querySelector('#service .quota-amount')?.textContent === '¥12.17'")
    chrome_page.eval("document.addEventListener('click', e => { if (e.target.closest('#service-card a')) {"
                     " e.preventDefault(); window.__topped = true; } }, true)")
    pill = chrome_page.eval("""(() => {
      const r = document.querySelector('#service').getBoundingClientRect();
      return [r.x + r.width / 2, r.y + r.height / 2];
    })()""")
    chrome_page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": pill[0], "y": pill[1]})
    chrome_page.wait_for("getComputedStyle(document.querySelector('#service-card')).display === 'grid'")
    geometry = chrome_page.eval("""(() => {
      const card = document.querySelector('#service-card').getBoundingClientRect();
      const button = document.querySelector('#service').getBoundingClientRect();
      const link = document.querySelector('#service-card a').getBoundingClientRect();
      return [[link.x + link.width / 2, (card.bottom + button.top) / 2],
              [link.x + link.width / 2, link.y + link.height / 2]];
    })()""")
    chrome_page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": geometry[0][0], "y": geometry[0][1]})
    assert chrome_page.eval("getComputedStyle(document.querySelector('#service-card')).display") == "grid"
    chrome_page.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": geometry[1][0], "y": geometry[1][1]})
    assert chrome_page.eval("getComputedStyle(document.querySelector('#service-card')).display") == "grid"
    click(chrome_page, "#service-card a")
    assert chrome_page.eval("window.__topped") is True
    assert not chrome_page.exceptions


def test_usage_page_offers_codex_signin_for_chatgpt_limits(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000;
      const missing = [{ id: 'chatgpt', name: 'ChatGPT', service: 'ChatGPT plan', state: 'missing',
        source: 'Codex CLI', install: 'npm install -g @openai/codex', login: 'codex login',
        can_install: false, signin: 'codex' }];
      const items = [{ id: 's1', updated: now - 60, cost: 1, plan: true, service: 'ChatGPT plan',
        cost_known: true, model: 'gpt-6.3-astra', input: 100, output: 10 }];
      let signed = false, logins = 0;
      const real = window.fetch, answer = (data) => Promise.resolve(new Response(JSON.stringify(data)));
      window.fetch = (path, options) => {
        const p = String(path);
        if (p.startsWith('/api/workbench/usage')) return answer({ items, note: '' });
        if (p.startsWith('/api/workbench/limits')) return answer({ items: signed ? [{
          ...missing[0], state: 'ok', source: 'ChatGPT', signin: undefined, signout: 'codex', plan: 'plus',
          windows: [{ id: 'primary', minutes: 300, used_percent: 4, resets_at: now + 9000 },
                    { id: 'secondary', minutes: 10080, used_percent: 41, resets_at: now + 500000 }] }] : missing });
        if (p.startsWith('/api/login')) { logins++; signed = true;
          return answer({ signin: { done: true, service: 'codex' } }); }
        return real(path, options);
      };
      window.__codexLogins = () => logins;
    })()""")
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-filter select'))")
    picked = "document.querySelector('dialog.settings .usage-filter select')"
    chrome_page.eval(f"{picked}.value = 'ChatGPT plan'; {picked}.dispatchEvent(new Event('change'))")
    chrome_page.wait_for("Boolean(document.querySelector('.usage-limit-hint .btn.ink'))")
    button = "[...document.querySelectorAll('.usage-limit-hint .btn')].find(b => b.textContent === 'Sign in with ChatGPT')"
    assert chrome_page.eval(f"Boolean({button})")
    chrome_page.eval(f"{button}.click()")
    chrome_page.wait_for("document.querySelectorAll('.usage-limit').length === 2")
    assert chrome_page.eval("window.__codexLogins()") == 1
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit .left')].map(n => n.textContent)") \
        == ["96% left", "59% left"]
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit .what b')].map(n => n.textContent)") \
        == ["5h limit", "Weekly limit"]
    assert "Reported by ChatGPT" in chrome_page.eval("document.querySelector('.usage-limit-group .fine-print').textContent")
    assert chrome_page.eval("[...document.querySelectorAll('.usage-limit-group .fine-print button')]"
                            ".some(b => b.textContent === 'Sign out')")
    assert not chrome_page.exceptions


def test_usage_counts_each_conversation_once_per_model_even_with_many_calls(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000, items = [];
      for (let s = 0; s < 4; s++) for (let i = 0; i < 3; i++)
        items.push({ id: `s${s}`, updated: now - 60, model: 'deepseek-flash', input: 1000, output: 10,
                     cost: 0.25, cost_known: true });
      const real = window.fetch;
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage')
        ? Promise.resolve(Response.json({ items, note: '' })) : real(path, options);
    })()""")
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-model'))")
    assert chrome_page.eval("document.querySelector('.usage-total b').textContent") == "$3.00"
    stats = "[...document.querySelectorAll('.usage-stat b')].map(n => n.textContent)"
    assert chrome_page.eval(stats) == ["4", "$0.75", "12K", "120"]
    legend = "document.querySelector('.usage-model .what span').textContent"
    assert chrome_page.eval(legend) == "4 conversations"
    assert not chrome_page.exceptions


def test_usage_does_not_show_zero_when_only_unpriced_models_were_used(client, chrome_page):
    sid = wb.create(client)
    start(chrome_page, client, sid)
    chrome_page.eval("""(() => {
      const now = Date.now() / 1000;
      const items = [0, 1].map(i => ({ id: `s${i}`, updated: now - 60, model: 'local-model',
        input: 1000, output: 10, cost: 0, cost_known: false }));
      const real = window.fetch;
      window.fetch = (path, options) => String(path).startsWith('/api/workbench/usage')
        ? Promise.resolve(Response.json({ items, note: '' })) : real(path, options);
    })()""")
    chrome_page.eval("void openSettings('usage')")
    chrome_page.wait_for("Boolean(document.querySelector('dialog.settings .usage-model'))")
    assert chrome_page.eval("document.querySelector('.usage-total b').textContent") == "—"
    assert chrome_page.eval("document.querySelector('.usage-empty').textContent") == (
        "No price is known for the models used in this period.")
    assert chrome_page.eval("document.querySelector('.usage-ring .middle b').textContent") == "—"
    assert chrome_page.eval("document.querySelector('.usage-model .amount').textContent") == "No price"
    stats = "[...document.querySelectorAll('.usage-stat b')].map(n => n.textContent)"
    assert chrome_page.eval(stats) == ["2", "—", "2K", "20"]
    assert not chrome_page.exceptions
