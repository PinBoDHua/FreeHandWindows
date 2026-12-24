// The Supervisor panel: a second model that watches every session of this machine in real time.
// Opened from the sidebar (#supervisor); it covers <main> in its own view without touching the conversation
// underneath. It polls /api/supervisor/state, keeps the sidebar badge on unread alerts and pending approvals, and
// raises the desktop's own notice card (or the browser's notification, or just a chime) when something needs the
// person while they are looking elsewhere.
(() => {
  const zh = () => document.documentElement.lang === "zh-CN";
  const tr = (en, cn) => (zh() && cn ? cn : en);
  const root = $("supervisor-view");
  const nav = $("supervisor");
  const main = document.querySelector("main");
  const desktop = window.freehandDesktop || null;
  const ui = {};
  let data = null, lastRev = "", open = false, inFlight = false, kick = false, timer = 0;
  let keys = {}, sending = false, search = "", filter = "all", settingsOpen = false;
  let connections = null, connectionsLoading = false, connectionsError = "";
  const knownAlerts = new Set(), knownApprovals = new Set();
  const FILTERS = [["all", "All", "全部"], ["busy", "Working", "运行中"], ["attention", "Needs attention", "需关注"],
    ["watched", "Watched", "盯紧中"], ["asking", "Questions", "有提问"]];
  const MODES = [["readonly", "Read-only", "只读"], ["confirm", "Ask first", "先确认"], ["auto", "Auto", "自动"]];
  const ATTENTION_HEALTH = ["needs_user", "stuck", "off_track", "error"];

  const button = (cls, text, fn, title = "") => {
    const b = el("button", cls, text);
    b.type = "button";
    if (title) b.title = title;
    b.addEventListener("click", fn);
    return b;
  };
  const clock = (ts) => {
    if (!ts) return "";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  };
  const ago = (ts) => {
    if (!ts) return "";
    const sec = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (sec < 60) return tr(`${sec}s ago`, `${sec} 秒前`);
    const m = Math.round(sec / 60);
    if (m < 60) return tr(`${m}m ago`, `${m} 分钟前`);
    const h = Math.round(m / 60);
    if (h < 24) return tr(`${h}h ago`, `${h} 小时前`);
    return tr(`${Math.round(h / 24)}d ago`, `${Math.round(h / 24)} 天前`);
  };
  const HEALTH = { working: ["working", "正常进行"], ok: ["ok", "正常"], done: ["done", "已完成"],
    needs_user: ["needs you", "需要你"], stuck: ["stuck", "可能卡住"], off_track: ["off track", "跑偏了"],
    error: ["error", "出错"] };
  const healthLabel = (h) => (HEALTH[h] ? tr(...HEALTH[h]) : h);
  const STATUS = { replied: ["replied", "已回复"], done: ["done", "已完成"], error: ["error", "出错"],
    interrupted: ["interrupted", "已中断"], running: ["running", "运行中"], idle: ["idle", "空闲"],
    stopped_usage_limit: ["usage limit reached", "额度用尽"], context_full: ["context full", "上下文已满"],
    stopped_max_turns: ["max turns reached", "达到轮数上限"], stopped_refusal: ["refused", "被拒绝"],
    stopped_max_cost: ["budget reached", "达到预算上限"] };
  const statusLabel = (s) => (STATUS[s] ? tr(...STATUS[s]) : (s || tr("idle", "空闲")));

  function doingLabel(s) {
    const d = s.doing;
    if (!d) return "";
    const text = String(d.label || d.text || "").slice(0, 120);
    if (d.kind === "command") return tr(`running ${text}`, `运行命令：${text}`);
    if (d.kind === "tool") return tr(`using ${d.text}`, `调用工具 ${d.text}`);
    if (d.kind === "writing") return tr("writing the reply", "输出回复中");
    if (d.kind === "thinking") return d.label ? tr(`thinking: ${d.label}`, `思考：${d.label}`) : tr("thinking", "思考中");
    if (d.kind === "retrying") return tr("retrying the model call", "重试模型调用中");
    if (d.kind === "compacting") return tr("compacting context", "压缩上下文中");
    return s.doing_text || "";
  }

  function busyFor(s) {
    if (!s.busy || !s.since || !data) return "";
    const sec = Math.max(0, Math.round(data.now - s.since));
    if (sec < 60) return tr(`${sec}s`, `${sec} 秒`);
    const m = Math.floor(sec / 60);
    if (m < 60) return tr(`${m}m`, `${m} 分钟`);
    return tr(`${Math.floor(m / 60)}h ${m % 60}m`, `${Math.floor(m / 60)} 小时 ${m % 60} 分`);
  }

  function grow() {
    ui.input.style.height = "auto";
    ui.input.style.height = Math.min(170, ui.input.scrollHeight) + "px";
  }

  // A short chime made with Web Audio: only when the person is in the app and sound is on (away, the desktop's
  // own notice card plays its own).
  function chime(urgent) {
    try {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      const ctx = window.__supAudio || (window.__supAudio = new Ctx());
      if (ctx.state === "suspended") void ctx.resume();
      const t0 = ctx.currentTime;
      const notes = urgent ? [880, 660, 880] : [660, 880];
      notes.forEach((freq, i) => {
        const osc = ctx.createOscillator(), gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.0001, t0 + i * 0.16);
        gain.gain.exponentialRampToValueAtTime(0.07, t0 + i * 0.16 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t0 + i * 0.16 + 0.28);
        osc.connect(gain).connect(ctx.destination);
        osc.start(t0 + i * 0.16);
        osc.stop(t0 + i * 0.16 + 0.32);
      });
    } catch { /* no sound is fine */ }
  }

  // Tell the person about something new: a toast, and when they are looking elsewhere the desktop's notice card
  // (with its chime, click opens the session), the browser's notification, or at least the chime. Do-not-disturb
  // silences all of it; the alert stays in the panel and the badge.
  function outward(title, body, sid, urgent) {
    const prefs = (data && data.prefs) || {};
    if (prefs.dnd) return;
    const away = document.hidden || !document.hasFocus();
    if (away) {
      if (desktop && desktop.attention) desktop.attention();
      if (desktop && desktop.notify) {
        desktop.notify(title, body, sid || "", { ok: false, urgent: Boolean(urgent),
          dark: getComputedStyle(document.documentElement).colorScheme === "dark",
          lang: document.documentElement.lang });
        return;
      }
      if (window.Notification && Notification.permission === "granted") {
        try {
          const note = new Notification(title, { body, tag: `freehand-supervisor-${sid || "alert"}` });
          note.onclick = () => {
            window.focus();
            if (desktop && desktop.focus) desktop.focus();
            note.close();
            if (sid) openSessionFromPanel(sid);
            else openSupervisor();
          };
          return;
        } catch { /* a browser that only shows them from a service worker */ }
      }
    }
    if (prefs.sound !== false) chime(Boolean(urgent));
  }

  function build() {
    const head = el("header", "sup-head");
    const title = el("div", "sup-title");
    const mark = el("span", "sup-mark");
    mark.append(icon("gauge"));
    ui.model = el("span", "sup-model");
    ui.state = el("span", "sup-state");
    title.append(mark, el("h2", "", tr("Supervisor", "监工")), ui.model, ui.state);
    const tools = el("div", "sup-tools");
    ui.run = button("btn", tr("Check now", "立即巡检"), () => act({ action: "run" }),
      tr("Assess the sessions now", "马上评估一遍所有会话"));
    ui.modeSeg = el("div", "sup-seg");
    ui.modeSeg.setAttribute("role", "group");
    ui.modeSeg.setAttribute("aria-label", tr("What the supervisor may do to a session", "监工能对会话做什么"));
    for (const [value, en, cn] of MODES) {
      const b = button("", tr(en, cn), () => act({ action: "modes", mode: value }),
        tr(`Permission mode: ${en}`, `权限模式：${cn}`));
      b.dataset.mode = value;
      ui.modeSeg.append(b);
    }
    const autoLabel = el("label", "sup-auto");
    ui.auto = el("input");
    ui.auto.type = "checkbox";
    ui.auto.addEventListener("change", () => act({ action: "prefs", auto: ui.auto.checked }));
    autoLabel.append(ui.auto, el("span", "", tr("Auto", "自动巡检")));
    ui.interval = el("select", "sup-interval");
    ui.interval.setAttribute("aria-label", tr("Check interval", "巡检间隔"));
    for (const n of [15, 30, 60, 120, 300]) {
      const o = el("option", "", tr(`${n}s`, `${n} 秒`));
      o.value = String(n);
      ui.interval.append(o);
    }
    ui.interval.addEventListener("change", () => act({ action: "prefs", interval_s: Number(ui.interval.value) }));
    ui.gear = button("icon sup-gear", "", toggleSettings,
      tr("Supervisor settings: model, budget, notifications", "监工设置：模型、预算、通知"));
    ui.gear.setAttribute("aria-label", tr("Supervisor settings", "监工设置"));
    ui.gear.append(icon("gear"));
    ui.stop = button("btn danger", tr("Stop", "停止"), () => act({ action: "stop" }),
      tr("Stop the current reply or check", "停止监工当前的回复或巡检"));
    ui.stop.hidden = true;
    const close = button("icon sup-close", "", closeSupervisor, tr("Close", "关闭"));
    close.setAttribute("aria-label", tr("Close", "关闭"));
    close.append(icon("close"));
    tools.append(ui.run, ui.modeSeg, autoLabel, ui.interval, ui.gear, ui.stop, close);
    head.append(title, tools);

    ui.settings = el("div", "sup-settings");
    ui.settings.hidden = true;
    ui.settings.setAttribute("role", "dialog");
    ui.settings.setAttribute("aria-label", tr("Supervisor settings", "监工设置"));
    const row = (label, control, hint = "") => {
      const r = el("div", "sup-set-row");
      const lab = el("div", "sup-set-label");
      lab.append(el("span", "", label));
      if (hint) lab.append(el("span", "sup-set-hint", hint));
      r.append(lab, control);
      return r;
    };
    ui.modelSel = el("select", "sup-select");
    ui.modelSel.setAttribute("aria-label", tr("Supervisor model", "监工模型"));
    ui.modelSel.addEventListener("change", onModelChange);
    ui.effortSel = el("select", "sup-select");
    ui.effortSel.setAttribute("aria-label", tr("Thinking effort", "思考强度"));
    for (const [v, en, cn] of [["low", "low", "低"], ["medium", "medium", "中"], ["high", "high", "高"]]) {
      const o = el("option", "", tr(en, cn));
      o.value = v;
      ui.effortSel.append(o);
    }
    ui.effortSel.addEventListener("change", () => act({ action: "prefs", effort: ui.effortSel.value }));
    ui.budget = el("input", "sup-input-num");
    ui.budget.type = "number";
    ui.budget.min = "0";
    ui.budget.step = "0.01";
    ui.budget.setAttribute("aria-label", tr("Daily budget in US dollars", "每日预算（美元）"));
    ui.budget.addEventListener("change", () => act({ action: "prefs",
      budget_usd: Math.max(0, Number(ui.budget.value) || 0) }));
    const checks = el("div", "sup-checks");
    ui.dnd = el("input");
    ui.dnd.type = "checkbox";
    ui.dnd.addEventListener("change", () => act({ action: "prefs", dnd: ui.dnd.checked }));
    const dndLabel = el("label", "sup-auto");
    dndLabel.append(ui.dnd, el("span", "", tr("Do not disturb (no notifications or chime)", "勿扰（不弹通知、不响铃）")));
    ui.sound = el("input");
    ui.sound.type = "checkbox";
    ui.sound.addEventListener("change", () => act({ action: "prefs", sound: ui.sound.checked }));
    const soundLabel = el("label", "sup-auto");
    soundLabel.append(ui.sound, el("span", "", tr("Chime when in the app", "在应用内响铃提示")));
    checks.append(dndLabel, soundLabel);
    ui.usageLine = el("div", "sup-usage");
    ui.settings.append(
      el("div", "sup-set-title", tr("Supervisor model and cost", "监工模型与成本")),
      row(tr("Model", "监工模型"), ui.modelSel,
        tr("Follows the active connection unless chosen here", "默认跟随当前活跃连接，也可单独指定")),
      row(tr("Thinking effort", "思考强度"), ui.effortSel),
      row(tr("Daily budget (USD)", "每日预算（美元）"), ui.budget,
        tr("0 = no limit; over it the automatic checks pause", "0 = 不限；用完后自动巡检暂停，手动仍可用")),
      checks, ui.usageLine);

    const body = el("div", "sup-body");
    const left = el("aside", "sup-left");
    // pending approvals
    const apprSec = el("section", "sup-sec");
    const aph = el("h3", "sup-sec-head");
    ui.apprCount = el("span", "sup-sub");
    aph.append(el("span", "", tr("Waiting for your OK", "等你确认")), ui.apprCount);
    ui.approvals = el("div", "sup-list");
    apprSec.append(aph, ui.approvals);
    ui.apprSec = apprSec;
    // alerts
    const alertsSec = el("section", "sup-sec");
    const ah = el("h3", "sup-sec-head");
    ui.unread = el("span", "sup-sub");
    ui.ackAll = button("quiet sup-sec-tool", tr("Dismiss all", "全部已读"), () => act({ action: "ack", all: true }));
    ui.ackAll.hidden = true;
    ah.append(el("span", "", tr("Alerts", "提醒")), ui.unread, ui.ackAll);
    ui.alerts = el("div", "sup-list");
    alertsSec.append(ah, ui.alerts);
    ui.alertsSec = alertsSec;
    // sessions: search, filter chips, cards
    const sessionsSec = el("section", "sup-sec");
    const sh = el("h3", "sup-sec-head");
    ui.count = el("span", "sup-sub");
    sh.append(el("span", "", tr("Sessions", "会话")), ui.count);
    const toolsRow = el("div", "sup-find");
    ui.search = el("input", "sup-search");
    ui.search.type = "search";
    ui.search.placeholder = tr("Search sessions", "搜索会话");
    ui.search.setAttribute("aria-label", ui.search.placeholder);
    ui.search.addEventListener("input", () => {
      search = ui.search.value.trim().toLowerCase();
      keys.sessions = "";
      if (data) drawSessions();
    });
    ui.filters = el("div", "sup-filters");
    ui.filters.setAttribute("role", "group");
    for (const [value, en, cn] of FILTERS) {
      const b = button("sup-chip", tr(en, cn), () => {
        filter = value;
        keys.sessions = "";
        if (data) drawSessions();
      });
      b.dataset.filter = value;
      ui.filters.append(b);
    }
    toolsRow.append(ui.search, ui.filters);
    ui.sessions = el("div", "sup-list");
    sessionsSec.append(sh, toolsRow, ui.sessions);
    // what the supervisor did + its checks
    const feedSec = el("section", "sup-sec");
    const fh = el("h3", "sup-sec-head");
    fh.append(el("span", "", tr("Feed: checks and actions", "监工动态：巡检与操作")));
    ui.feed = el("div", "sup-list");
    feedSec.append(fh, ui.feed);
    ui.feedSec = feedSec;
    left.append(apprSec, alertsSec, sessionsSec, feedSec);

    const right = el("section", "sup-right");
    ui.chat = el("div", "sup-chat");
    ui.chat.setAttribute("role", "log");
    ui.chat.setAttribute("aria-label", tr("Conversation with the supervisor", "与监工的对话"));
    const form = el("form", "sup-form");
    ui.input = el("textarea", "sup-input");
    ui.input.rows = 2;
    ui.input.placeholder = tr("Tell the supervisor what to watch… (Enter sends, Shift+Enter for a new line)",
      "告诉监工要盯什么……（Enter 发送，Shift+Enter 换行）");
    ui.input.setAttribute("aria-label", ui.input.placeholder);
    ui.input.addEventListener("input", grow);
    ui.input.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        form.requestSubmit();
      }
    });
    ui.send = el("button", "round");
    ui.send.type = "submit";
    ui.send.title = tr("Send", "发送");
    ui.send.setAttribute("aria-label", ui.send.title);
    ui.send.append(icon("send"));
    form.append(ui.input, ui.send);
    form.addEventListener("submit", (event) => { event.preventDefault(); void sendMsg(); });
    right.append(ui.chat, form);
    body.append(left, right);
    root.append(head, ui.settings, body);
  }

  // ---- settings: the supervisor's own model, effort, budget and notifications ------------------------------ //
  function toggleSettings() {
    settingsOpen = !settingsOpen;
    ui.settings.hidden = !settingsOpen;
    ui.gear.setAttribute("aria-pressed", String(settingsOpen));
    if (settingsOpen) {
      if (data) drawSettings();
      void loadConnections();
    }
  }
  async function loadConnections() {
    if (connectionsLoading || connections) return;
    connectionsLoading = true;
    connectionsError = "";
    try {
      const got = await api("/api/workbench/connections");
      connections = got.items || [];
    } catch (err) {
      connectionsError = err.message || String(err);
    }
    connectionsLoading = false;
    if (settingsOpen && data) drawSettings();
  }
  function drawModelSelect() {
    const prefs = data.prefs;
    const current = prefs.connection || prefs.model ? `${prefs.connection || ""}|${prefs.model || ""}` : "";
    ui.modelSel.replaceChildren();
    const follow = el("option", "", tr("Follow the active connection", "跟随当前活跃连接"));
    follow.value = "";
    ui.modelSel.append(follow);
    let found = current === "";
    for (const item of connections || []) {
      const cid = item.id, name = item.name || cid;
      const def = (item.config && item.config.model) || item.default_model || "";
      const base = el("option", "", `${name} · ${tr("default", "默认")}${def ? ` (${def})` : ""}`);
      base.value = `${cid}|`;
      ui.modelSel.append(base);
      if (base.value === current) found = true;
      for (const m of item.models || []) {
        const o = el("option", "", `${name} · ${m}`);
        o.value = `${cid}|${m}`;
        ui.modelSel.append(o);
        if (o.value === current) found = true;
      }
    }
    if (!found && prefs.connection) {
      const o = el("option", "", `${prefs.connection} · ${prefs.model || tr("default", "默认")}`);
      o.value = current;
      ui.modelSel.append(o);
    }
    ui.modelSel.value = current;
    if (connectionsError) ui.modelSel.title = tr(`connections unavailable: ${connectionsError}`,
      `连接列表读取失败：${connectionsError}`);
  }
  function onModelChange() {
    const raw = ui.modelSel.value || "";
    const cut = raw.indexOf("|");
    act({ action: "prefs", connection: cut < 0 ? "" : raw.slice(0, cut), model: cut < 0 ? "" : raw.slice(cut + 1) });
  }
  function drawSettings() {
    if (!data) return;
    const prefs = data.prefs;
    drawModelSelect();
    ui.effortSel.value = prefs.effort || "low";
    if (document.activeElement !== ui.budget) ui.budget.value = prefs.budget_usd ? String(prefs.budget_usd) : "";
    ui.dnd.checked = Boolean(prefs.dnd);
    ui.sound.checked = prefs.sound !== false;
    const u = data.usage || {};
    const cost = u.cost_known === false ? tr("cost unknown", "费用未知") : `$${Number(u.cost_usd || 0).toFixed(3)}`;
    ui.usageLine.textContent = tr(
      `Today: ${u.turns || 0} checks · ${u.input_tokens || 0} in / ${u.output_tokens || 0} out tokens · ${cost}`,
      `今日：${u.turns || 0} 次巡检 · 输入 ${u.input_tokens || 0} / 输出 ${u.output_tokens || 0} tokens · ${cost}`);
  }

  // ---- drawing ---------------------------------------------------------------------------------------------- //
  const busyText = () => {
    const b = data && data.busy;
    if (!b) return "";
    if (b.kind === "chat") return tr("thinking…", "正在思考…");
    const why = { signals: tr("events", "事件"), periodic: tr("periodic", "周期"), manual: tr("manual", "手动"),
      look: tr("one session", "单个会话") }[b.reason] || b.reason || "";
    return tr(`checking (${why})…`, `正在巡检（${why}）…`);
  };

  function drawHead() {
    ui.model.textContent = data.model ? tr(`model ${data.model}`, `模型 ${data.model}`) : "";
    ui.model.hidden = !data.model;
    ui.auto.checked = Boolean(data.prefs.auto);
    for (const b of ui.modeSeg.querySelectorAll("button")) {
      b.setAttribute("aria-pressed", String(b.dataset.mode === (data.prefs.mode || "confirm")));
    }
    const secs = Math.round(Number(data.prefs.interval_s) || 0);
    if (secs && ![...ui.interval.options].some((o) => Number(o.value) === secs)) {
      const o = el("option", "", tr(`${secs}s`, `${secs} 秒`));
      o.value = String(secs);
      ui.interval.append(o);
    }
    ui.interval.value = String(secs);
    ui.interval.disabled = !data.prefs.auto;
    ui.stop.hidden = !data.busy;
    ui.run.disabled = Boolean(data.busy);
    ui.state.replaceChildren();
    ui.state.classList.remove("warn");
    ui.state.classList.toggle("live", Boolean(data.busy));
    if (data.busy) {
      ui.state.append(el("span", "sup-spin"), document.createTextNode(busyText()));
    } else if (data.budget_blocked) {
      ui.state.append(document.createTextNode(tr("daily budget reached: automatic checks paused",
        "今日预算已用完：自动巡检暂停")));
      ui.state.classList.add("warn");
    } else if (data.prefs.dnd) {
      ui.state.append(document.createTextNode(tr("do not disturb: notifications silent", "勿扰中：不弹通知")));
    } else {
      const text = data.prefs.auto
        ? tr(`checks every ${secs}s while work is running`, `运行中每 ${secs} 秒自动巡检`)
        : tr("auto checks are off", "自动巡检已关闭");
      ui.state.append(document.createTextNode(text));
    }
    if (data.last_error) ui.state.title = data.last_error;
    else ui.state.removeAttribute("title");
    if (settingsOpen) drawSettings();
  }

  function drawApprovals() {
    const pending = data.approvals || [];
    ui.apprSec.hidden = !pending.length;
    ui.apprCount.textContent = pending.length ? tr(`${pending.length} waiting`, `${pending.length} 条待确认`) : "";
    const key = JSON.stringify(pending.map((a) => [a.id, a.status]));
    if (key === keys.approvals) return;
    keys.approvals = key;
    ui.approvals.replaceChildren();
    const KIND = { send: ["send message", "发消息"], interrupt: ["stop the turn", "停止回合"],
      answer: ["answer a question", "回答问题"] };
    for (const a of pending) {
      const box = el("div", "sup-approval");
      const top = el("div", "sup-approval-top");
      top.append(el("span", "sup-pill h-needs_user", KIND[a.kind] ? tr(...KIND[a.kind]) : a.kind),
        el("span", "sup-approval-time", ago(a.at)));
      const acts = el("div", "sup-card-acts");
      const allow = button("btn ink sup-allow", tr("Allow", "允许"), () => act({ action: "approve", id: a.id }),
        tr("Run this action now", "现在执行这个操作"));
      const deny = button("btn sup-deny", tr("Deny", "拒绝"), () => act({ action: "deny", id: a.id }),
        tr("Do not run it", "不执行"));
      acts.append(allow, deny);
      box.append(top, el("div", "sup-approval-text", a.summary || ""), acts);
      ui.approvals.append(box);
    }
  }

  function drawAlerts() {
    const now = data.now || Date.now() / 1000;
    const alerts = [...(data.alerts || [])].reverse();
    ui.unread.textContent = data.unread ? tr(`${data.unread} unread`, `${data.unread} 条未读`) : "";
    ui.ackAll.hidden = !data.unread;
    ui.alertsSec.hidden = !alerts.length;
    const key = alerts.map((a) => `${a.id}:${a.read ? 1 : 0}:${Math.round((a.snoozed_until || 0) / 60)}`).join(",");
    if (key === keys.alerts) return;
    keys.alerts = key;
    ui.alerts.replaceChildren();
    const live = alerts.filter((a) => !a.read && !((a.snoozed_until || 0) > now));
    const rest = alerts.filter((a) => !live.includes(a)).slice(0, Math.max(0, 10 - Math.min(live.length, 10)));
    for (const a of [...live.slice(0, 10), ...rest]) ui.alerts.append(alertRow(a, now));
  }

  function alertRow(a, now) {
    const snoozed = !a.read && (a.snoozed_until || 0) > now;
    const row = el("div", `sup-alert ${a.urgency || "attention"}${a.read ? " read" : ""}${snoozed ? " snoozed" : ""}`);
    const box = el("div", "sup-alert-main");
    box.append(el("div", "sup-alert-text", a.text));
    const s = a.session_id ? (data.sessions || []).find((x) => x.id === a.session_id) : null;
    const bits = [];
    if (snoozed) {
      const mins = Math.max(1, Math.round((a.snoozed_until - now) / 60));
      bits.push(tr(`snoozed · back in ${mins}m`, `已稍后 · ${mins} 分钟后提醒`));
    } else if (a.urgency === "urgent") bits.push(tr("urgent", "紧急"));
    else if (a.urgency === "attention") bits.push(tr("attention", "需关注"));
    if (a.at) bits.push(ago(a.at));
    if (s) bits.push(s.title || s.id);
    else if (a.session_id) bits.push(a.session_id);
    box.append(el("div", "sup-alert-meta", bits.join(" · ")));
    row.append(box);
    const acts = el("div", "sup-alert-acts");
    const actButton = (cls, text, fn, title, name) => {
      const b = button(cls, text, fn, title);
      b.dataset.act = name;
      return b;
    };
    if (a.session_id) {
      acts.append(actButton("quiet sup-ack", tr("Open", "打开"), () => {
        act({ action: "ack", id: a.id });
        openSessionFromPanel(a.session_id);
      }, tr("Open this conversation", "打开这个会话"), "open"));
    }
    if (!a.read && !snoozed) {
      acts.append(actButton("quiet sup-ack", tr("Snooze", "稍后"),
        () => act({ action: "snooze", id: a.id, minutes: 15 }),
        tr("Remind me again in 15 minutes", "15 分钟后再提醒"), "snooze"));
    }
    if (!a.read) {
      acts.append(actButton("quiet sup-ack", tr("Dismiss", "知道了"), () => act({ action: "ack", id: a.id }), "",
        "dismiss"));
    }
    if (acts.childNodes.length) row.append(acts);
    return row;
  }

  function drawFeed() {
    const items = [];
    for (const m of data.chat || []) {
      if (m.role === "note" && m.kind === "assess") {
        const why = { signals: tr("events", "事件"), periodic: tr("periodic", "周期"), manual: tr("manual", "手动"),
          look: tr("look", "查看") }[m.reason] || m.reason || "";
        items.push({ at: m.at, tag: tr(`check · ${why}`, `巡检 · ${why}`), text: m.text, cls: "assess" });
      }
    }
    for (const a of data.actions || []) {
      const kind = { send: tr("sent", "发消息"), interrupt: tr("stopped", "停止"), answer: tr("answered", "回答") }[a.kind]
        || a.kind;
      const s = (data.sessions || []).find((x) => x.id === a.session_id);
      items.push({ at: a.at, tag: kind, cls: "action",
        text: `${s ? (s.title || s.id) : a.session_id} — ${a.text}${a.result ? ` → ${a.result}` : ""}` });
    }
    for (const a of data.decided_approvals || []) {
      if (["denied", "expired", "failed"].includes(a.status)) {
        const label = { denied: tr("denied", "已拒绝"), expired: tr("expired", "已过期"),
          failed: tr("failed", "执行失败") }[a.status];
        items.push({ at: a.decided_at || a.at, tag: label, cls: "action",
          text: `${a.summary || ""}${a.result ? ` → ${a.result}` : ""}` });
      }
    }
    items.sort((x, y) => (y.at || 0) - (x.at || 0));
    ui.feedSec.hidden = !items.length;
    const key = items.slice(0, 20).map((i) => `${i.at}:${i.cls}:${i.tag}:${i.text.length}`).join(",");
    if (key === keys.feed) return;
    keys.feed = key;
    ui.feed.replaceChildren();
    for (const i of items.slice(0, 20)) {
      const row = el("div", `sup-feed-row ${i.cls}`);
      row.append(el("time", "", clock(i.at)), el("b", "", i.tag), el("span", "", i.text));
      ui.feed.append(row);
    }
  }

  const isAttention = (s) => ATTENTION_HEALTH.includes(s.health) || (s.questions || []).length > 0;

  function visibleSessions() {
    const all = (data.sessions || []).filter((s) => !s.archived);
    return all.filter((s) => {
      if (filter === "busy" && !s.busy) return false;
      if (filter === "attention" && !isAttention(s)) return false;
      if (filter === "watched" && !s.watched) return false;
      if (filter === "asking" && !(s.questions || []).length) return false;
      if (search) {
        const hay = `${s.title || ""} ${s.project || ""} ${s.id} ${s.project_path || ""}`.toLowerCase();
        if (!hay.includes(search)) return false;
      }
      return true;
    });
  }

  function drawSessions() {
    const all = (data.sessions || []).filter((s) => !s.archived);
    const busy = all.filter((s) => s.busy).length;
    const attn = all.filter(isAttention).length;
    const list = visibleSessions();
    ui.count.textContent = all.length
      ? [busy ? tr(`${busy} working`, `${busy} 个运行中`) : "",
        attn ? tr(`${attn} need attention`, `${attn} 个需关注`) : "",
        tr(`${all.length} total`, `共 ${all.length} 个`)].filter(Boolean).join(" · ")
      : "";
    for (const b of ui.filters.querySelectorAll("button")) {
      b.setAttribute("aria-pressed", String(b.dataset.filter === filter));
    }
    const key = filter + "|" + search + "|" + JSON.stringify(list.map((s) => [s.id, s.busy, s.status, s.steps,
      s.commands, s.health, s.health_summary, s.health_stale, s.health_at, s.watched, s.watch_instruction,
      (s.questions || []).map((q) => q.id), (s.queued || []).length, Math.round((s.cost || 0) * 100),
      Math.round(s.context_share || 0), s.title, s.doing, s.turn_summary, s.retry, s.updated, s.since, s.files,
      s.mode, s.mode_override]));
    if (key === keys.sessions) return;
    keys.sessions = key;
    ui.sessions.replaceChildren();
    if (!list.length) {
      ui.sessions.append(el("div", "sup-muted", all.length ? tr("No session matches.", "没有匹配的会话。")
        : tr("No conversations yet.", "还没有会话。")));
      return;
    }
    for (const s of list.slice(0, 40)) ui.sessions.append(sessionCard(s));
  }

  function sessionCard(s) {
    const attn = isAttention(s);
    const urgent = s.health === "error";
    const node = el("article", "sup-card" + (s.busy ? " busy" : "") + (urgent ? " urgent" : attn ? " attn" : ""));
    const top = el("div", "sup-card-top");
    const waiting = (s.questions || []).length > 0;
    const dot = el("span", "sup-dot" + (s.busy ? " busy" : s.health === "error" ? " err" : waiting ? " wait" : ""));
    const title = el("button", "sup-card-title", s.title || tr("Untitled", "未命名"));
    title.type = "button";
    title.title = tr("Open this conversation", "打开这个会话");
    title.addEventListener("click", () => openSessionFromPanel(s.id));
    top.append(dot, title);
    if (s.health) {
      const pill = el("span", `sup-pill h-${s.health}${s.health_stale ? " stale" : ""}`, healthLabel(s.health));
      if (s.health_stale) pill.title = tr("This judgement is older than the session's last change",
        "这个判断比会话的最后改动更早，可能已过期");
      top.append(pill);
    }
    if (s.watched) {
      const w = el("span", "sup-pill watch", tr("watched", "盯紧中"));
      if (s.watch_instruction) w.title = s.watch_instruction;
      top.append(w);
    }
    node.append(top);
    const bits = [];
    if (s.project) bits.push(s.project);
    if (s.busy) {
      bits.push(tr(`working ${busyFor(s)}`, `运行中 ${busyFor(s)}`));
      const doing = doingLabel(s);
      if (doing) bits.push(doing);
      bits.push(tr(`step ${s.steps}`, `第 ${s.steps} 步`));
      if (s.commands) bits.push(tr(`${s.commands} commands`, `${s.commands} 条命令`));
      if (s.retry) bits.push(tr("retrying", "重试中"));
      if ((s.queued || []).length) bits.push(tr(`${s.queued.length} queued`, `${s.queued.length} 条排队`));
    } else {
      bits.push(statusLabel(s.status));
      if (s.updated) bits.push(ago(s.updated));
    }
    if (s.context_window) {
      const share = `${Math.round(s.context_share || 0)}%`;
      bits.push(tr(`context ${share}`, `上下文 ${share}`));
    }
    if (s.cost) bits.push(`$${Number(s.cost).toFixed(2)}`);
    node.append(el("div", "sup-card-meta", bits.join(" · ")));
    if (!s.busy && s.status === "error" && s.turn_summary) node.append(el("div", "sup-card-err", s.turn_summary));
    if (s.files && s.files.length) {
      node.append(el("div", "sup-card-files",
        `${tr("changed: ", "改动：")}${s.files.slice(0, 6).join(", ")}${s.files.length > 6 ? " …" : ""}`));
    }
    if (s.health_summary) {
      const line = el("div", "sup-card-sum");
      line.append(el("span", "", `${tr("Supervisor: ", "监工：")}${s.health_summary}`));
      line.append(el("span", "sup-ago", ` · ${ago(s.health_at)}${s.health_stale ? tr(" · stale", " · 已过期") : ""}`));
      node.append(line);
    }
    if (s.watched && s.watch_instruction) {
      const w = el("div", "sup-card-watch");
      w.append(el("b", "", tr("Watching: ", "盯紧：")), document.createTextNode(s.watch_instruction));
      node.append(w);
    }
    for (const q of s.questions || []) {
      const box = el("div", "sup-card-q");
      const head = q.wait ? tr("waiting for your answer", "等你回答") : tr("question", "问题");
      box.append(el("div", "sup-q-head", `${head} · ${q.id}`));
      for (const item of q.questions || []) {
        box.append(el("div", "sup-q-title", item.title));
        if (item.options && item.options.length) {
          const opts = el("div", "sup-q-opts");
          for (const o of item.options) opts.append(el("span", "sup-q-opt", o));
          box.append(opts);
        }
      }
      node.append(box);
    }

    const acts = el("div", "sup-card-acts");
    acts.append(button("btn", tr("Open", "打开"), () => openSessionFromPanel(s.id)));
    acts.append(button("btn", tr("Look now", "看一眼"), () => act({ action: "look", session_id: s.id }),
      tr("Have the supervisor read this session and judge it now", "让监工现在读一遍这个会话并给出判断")));
    if (s.watched) {
      acts.append(button("btn", tr("Unwatch", "取消盯紧"), () => act({ action: "unwatch", session_id: s.id }),
        tr("Stop watching this session", "不再盯紧这个会话")));
    } else {
      acts.append(button("btn", tr("Watch", "盯紧"), () => act({ action: "watch", session_id: s.id }),
        tr("Have the supervisor watch this session and alert you about trouble", "让监工盯紧这个会话，有异常就提醒你")));
    }
    if (s.busy) {
      acts.append(button("btn danger", tr("Stop", "停止"), () => void stopSession(s),
        tr("Stop this session's running turn", "停止这个会话正在跑的回合")));
    }
    const modeSel = el("select", "sup-card-mode");
    modeSel.title = tr("Permission mode for this session", "这个会话的权限模式");
    modeSel.setAttribute("aria-label", modeSel.title);
    for (const [value, en, cn] of [["", "Mode: follow global", "权限：跟随全局"],
      ["readonly", "Mode: read-only", "权限：只读"], ["confirm", "Mode: ask first", "权限：先确认"],
      ["auto", "Mode: auto", "权限：自动"]]) {
      const o = el("option", "", tr(en, cn));
      o.value = value;
      modeSel.append(o);
    }
    modeSel.value = s.mode_override || "";
    modeSel.addEventListener("change", () => act({ action: "modes", session_id: s.id, session_mode: modeSel.value }));
    acts.append(modeSel);
    node.append(acts);
    return node;
  }

  function openSessionFromPanel(id) {
    closeSupervisor();
    guard(openSession)(id);
  }

  async function stopSession(s) {
    const name = s.title || s.id;
    let ok = false;
    try {
      ok = await confirmDialog(tr("Stop this session?", "停止这个会话？"),
        tr(`The running turn of “${name}” will be stopped, as if you pressed Stop in it.`,
          `“${name}” 正在跑的回合会被停止，等同于在会话里按了停止。`), tr("Stop", "停止"), { danger: true });
    } catch { ok = false; }
    if (ok) void act({ action: "interrupt", session_id: s.id });
  }

  // ---- the conversation with the supervisor (checks live in the feed, not here) ----------------------------- //
  function drawChat() {
    const chat = (data.chat || []).filter((m) => !(m.role === "note" && m.kind === "assess"));
    const last = chat[chat.length - 1];
    const b = data.busy;
    const key = `${chat.length}:${last ? last.id : ""}:${last ? last.text.length : 0}:${zh() ? 1 : 0}:`
      + (b ? `${b.kind}:${b.reason || ""}:${b.step || 0}:${(b.tools || []).join(",")}:${b.sid || ""}` : "");
    if (key === keys.chat) return;
    const box = ui.chat;
    const stick = !keys.chat || box.scrollHeight - box.scrollTop - box.clientHeight < 90;
    keys.chat = key;
    box.replaceChildren();
    if (!chat.length && !b) {
      box.append(intro());
      return;
    }
    for (const m of chat) {
      if (m.role === "user") box.append(el("div", "sup-msg user", m.text));
      else if (m.role === "assistant") box.append(el("div", "sup-msg assistant", m.text));
      else {
        const row = el("div", `sup-note kind-${m.kind || "assess"}`);
        row.append(el("span", "sup-note-mark"), el("time", "", clock(m.at)), el("span", "", m.text));
        box.append(row);
      }
    }
    if (b) {
      const row = el("div", "sup-typing");
      row.append(el("span", "sup-spin"));
      let text = busyText();
      if (b.step) text += tr(` · step ${b.step}`, ` · 第 ${b.step} 步`);
      const tools = b.tools || [];
      if (tools.length) text += ` · ${b.kind === "assess" ? tools.slice(-2).join(" → ") : tools.slice(-1).join("")}`;
      row.append(el("span", "", text));
      box.append(row);
    }
    if (stick) box.scrollTop = box.scrollHeight;
  }

  async function sendMsg() {
    const text = ui.input.value.trim();
    if (!text || sending) return;
    sending = true;
    ui.send.disabled = true;
    try {
      await api("/api/supervisor/chat", { text });
      ui.input.value = "";
      grow();
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    } finally {
      sending = false;
      ui.send.disabled = false;
      if (open) ui.input.focus();
    }
  }

  async function act(payload) {
    try {
      await api("/api/supervisor/act", payload);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    }
  }

  function intro() {
    const box = el("div", "sup-empty");
    const mark = el("span", "sup-mark big");
    mark.append(icon("gauge"));
    box.append(mark, el("div", "sup-empty-title", tr("A second model watches your sessions", "让第二个模型替你盯着会话")));
    box.append(el("p", "", tr(
      "It reads every session's live state, tells you when one gets stuck, goes off track, errors or waits "
      + "for your answer, and can act for you when you allow it. Tell it what to watch in your own words:",
      "它会实时读取所有会话的状态：卡住、跑偏、出错或需要你回答时提醒你，得到你的允许后也能直接干预。直接用大白话说要它盯什么：")));
    const examples = tr([
      "Watch the session fixing the login bug; if it's stuck for 5 minutes, tell me where",
      "Summarize what every running session is doing",
      "If any session is about to delete files or goes off track, stop it and tell me",
    ], [
      "盯着修登录 bug 的那个会话，卡住超过 5 分钟就告诉我卡在哪",
      "总结一下现在每个在跑的会话都在干什么",
      "有会话要删文件或者跑偏了就帮我停掉，然后提醒我",
    ]);
    const row = el("div", "sup-examples");
    for (const text of examples) {
      row.append(button("sup-example", text, () => {
        ui.input.value = text;
        ui.input.focus();
        grow();
      }));
    }
    box.append(row);
    return box;
  }

  function drawBadge() {
    const unread = Number(data && data.unread) || 0;
    const pending = ((data && data.approvals) || []).length;
    const total = unread + pending;
    const badge = nav.querySelector(".badge");
    badge.hidden = !total;
    badge.textContent = total > 99 ? "99+" : String(total);
    nav.classList.toggle("attn", total > 0);
    const parts = [];
    if (pending) parts.push(tr(`${pending} waiting for your OK`, `${pending} 条待确认`));
    if (unread) parts.push(tr(`${unread} unread alert${unread === 1 ? "" : "s"}`, `${unread} 条未读提醒`));
    const title = parts.length
      ? tr(`Supervisor: ${parts.join(", ")}`, `监工：${parts.join("，")}`)
      : tr("Supervisor: a second model that watches your sessions", "监工：让第二个模型实时盯着你的会话");
    nav.title = title;
    badge.setAttribute("aria-label", title);
  }

  function apply(got) {
    const first = data === null;
    data = got;
    lastRev = String(got.rev);
    const prefs = got.prefs || {};
    if (first) {
      for (const a of got.alerts || []) knownAlerts.add(a.id);
      for (const a of got.approvals || []) knownApprovals.add(a.id);
    } else {
      const alerts = got.alerts || [];
      const fresh = alerts.filter((a) => !knownAlerts.has(a.id));
      for (const a of alerts) knownAlerts.add(a.id);
      for (const a of fresh.slice(-3)) {
        if ((a.snoozed_until || 0) > (got.now || 0) || prefs.dnd) continue;
        toast(a.text, [tr("View", "查看"), openSupervisor]);
        outward(a.urgency === "urgent" ? tr("Supervisor: urgent", "监工：紧急") : tr("Supervisor", "监工"), a.text,
          a.session_id || "", a.urgency !== "info");
      }
      const approvals = got.approvals || [];
      const freshAp = approvals.filter((a) => !knownApprovals.has(a.id));
      for (const a of approvals) knownApprovals.add(a.id);
      for (const a of freshAp.slice(-3)) {
        if (prefs.dnd) continue;
        toast(tr(`The supervisor asks: ${a.summary}`, `监工请求确认：${a.summary}`),
          [tr("Review", "去确认"), openSupervisor]);
        outward(tr("Supervisor: needs your OK", "监工：请求你确认"), a.summary || "", a.session_id || "", true);
      }
    }
    drawBadge();
    if (open) render();
  }

  function render() {
    if (!data || !ui.chat) return;
    drawHead();
    drawApprovals();
    drawAlerts();
    drawFeed();
    drawSessions();
    drawChat();
  }

  function drawOffline(err) {
    if (!ui.state) return;
    ui.state.replaceChildren(el("span", "", tr("reconnecting…", "连接中断，重连中……")));
    ui.state.title = err && err.message ? err.message : "";
  }

  function schedule(ms) {
    clearTimeout(timer);
    timer = setTimeout(poll, ms);
  }

  function pollNow() {
    if (inFlight) { kick = true; return; }
    schedule(10);
  }

  async function poll() {
    if (inFlight) { kick = true; return; }
    inFlight = true;
    try {
      const got = await api(`/api/supervisor/state${lastRev ? `?since=${encodeURIComponent(lastRev)}` : ""}`);
      if (got && !got.unchanged) apply(got);
    } catch (err) {
      if (open) drawOffline(err);
    }
    inFlight = false;
    if (kick) { kick = false; schedule(20); } else schedule(open ? 1200 : 6000);
  }

  function openSupervisor() {
    if (open) return;
    open = true;
    root.hidden = false;
    main.classList.add("sup-open");
    nav.setAttribute("aria-current", "page");
    keys = {};
    if (data) render();
    else ui.chat.replaceChildren(el("div", "sup-muted", tr("Loading…", "加载中……")));
    pollNow();
    setTimeout(() => { if (open && !settingsOpen) ui.input.focus(); }, 30);
  }

  function closeSupervisor() {
    if (!open) return;
    open = false;
    root.hidden = true;
    main.classList.remove("sup-open");
    nav.removeAttribute("aria-current");
    schedule(6000);
  }

  function init() {
    nav.prepend(icon("gauge"));
    build();
    nav.addEventListener("click", () => (open ? closeSupervisor() : openSupervisor()));
    document.addEventListener("click", (event) => {
      if (!open) return;
      const t = event.target;
      if (!(t instanceof Element)) return;
      if (settingsOpen && !ui.settings.contains(t) && !ui.gear.contains(t)) {
        settingsOpen = false;
        ui.settings.hidden = true;
        ui.gear.setAttribute("aria-pressed", "false");
      }
      if (root.contains(t) || t.closest("#supervisor")) return;
      if (t.closest("#side, #drawer")) closeSupervisor();
    }, true);
    addEventListener("hashchange", () => { if (open) closeSupervisor(); });
    addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !open || event.defaultPrevented) return;
      if (document.querySelector("dialog[open], .pop")) return;
      event.preventDefault();
      event.stopPropagation();
      if (settingsOpen) {
        settingsOpen = false;
        ui.settings.hidden = true;
        ui.gear.setAttribute("aria-pressed", "false");
      } else {
        closeSupervisor();
      }
    }, true);
    new MutationObserver(() => { keys = {}; if (open) render(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
    window.freehandSupervisor = { open: openSupervisor, close: closeSupervisor, poll: pollNow };
    schedule(60);
  }

  init();
})();
