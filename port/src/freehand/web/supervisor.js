// The Supervisor panel: a second model that watches every session of this machine in real time.
// Opened from the sidebar (#supervisor); it covers <main> in its own view without touching the conversation
// underneath. It polls /api/supervisor/state, keeps the sidebar badge on unread alerts and toasts new ones.
(() => {
  const zh = () => document.documentElement.lang === "zh-CN";
  const tr = (en, cn) => (zh() && cn ? cn : en);
  const root = $("supervisor-view");
  const nav = $("supervisor");
  const main = document.querySelector("main");
  const ui = {};
  let data = null, lastRev = "", open = false, inFlight = false, kick = false, timer = 0;
  let keys = {}, sending = false;
  const knownAlerts = new Set();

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
    const autoLabel = el("label", "sup-auto");
    ui.auto = el("input");
    ui.auto.type = "checkbox";
    ui.auto.addEventListener("change", () => act({ action: "prefs", auto: ui.auto.checked }));
    autoLabel.append(ui.auto, el("span", "", tr("Auto checks", "自动巡检")));
    ui.interval = el("select", "sup-interval");
    ui.interval.setAttribute("aria-label", tr("Check interval", "巡检间隔"));
    for (const n of [15, 30, 60, 120, 300]) {
      const o = el("option", "", tr(`${n}s`, `${n} 秒`));
      o.value = String(n);
      ui.interval.append(o);
    }
    ui.interval.addEventListener("change", () => act({ action: "prefs", interval_s: Number(ui.interval.value) }));
    ui.stop = button("btn danger", tr("Stop", "停止"), () => act({ action: "stop" }),
      tr("Stop the current reply or check", "停止监工当前的回复或巡检"));
    ui.stop.hidden = true;
    const close = button("icon sup-close", "", closeSupervisor, tr("Close", "关闭"));
    close.setAttribute("aria-label", tr("Close", "关闭"));
    close.append(icon("close"));
    tools.append(ui.run, autoLabel, ui.interval, ui.stop, close);
    head.append(title, tools);

    const body = el("div", "sup-body");
    const left = el("aside", "sup-left");
    const alertsSec = el("section", "sup-sec");
    const ah = el("h3", "sup-sec-head");
    ui.unread = el("span", "sup-sub");
    ui.ackAll = button("quiet sup-sec-tool", tr("Dismiss all", "全部已读"), () => act({ action: "ack", all: true }));
    ui.ackAll.hidden = true;
    ah.append(el("span", "", tr("Alerts", "提醒")), ui.unread, ui.ackAll);
    ui.alerts = el("div", "sup-list");
    alertsSec.append(ah, ui.alerts);
    ui.alertsSec = alertsSec;
    const sessionsSec = el("section", "sup-sec");
    const sh = el("h3", "sup-sec-head");
    ui.count = el("span", "sup-sub");
    sh.append(el("span", "", tr("Sessions", "会话")), ui.count);
    ui.sessions = el("div", "sup-list");
    sessionsSec.append(sh, ui.sessions);
    const actionsSec = el("section", "sup-sec");
    const oh = el("h3", "sup-sec-head");
    oh.append(el("span", "", tr("What the supervisor did", "监工的操作")));
    ui.actions = el("div", "sup-list");
    actionsSec.append(oh, ui.actions);
    ui.actionsSec = actionsSec;
    left.append(alertsSec, sessionsSec, actionsSec);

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
    root.append(head, body);
  }

  const busyText = () => {
    const b = data && data.busy;
    if (!b) return "";
    if (b.kind === "chat") return tr("thinking…", "正在思考…");
    const why = { signals: tr("events", "事件"), periodic: tr("periodic", "周期"), manual: tr("manual", "手动") }[b.reason]
      || b.reason || "";
    return tr(`checking (${why})…`, `正在巡检（${why}）…`);
  };

  function drawHead() {
    ui.model.textContent = data.model ? tr(`model ${data.model}`, `模型 ${data.model}`) : "";
    ui.model.hidden = !data.model;
    ui.auto.checked = Boolean(data.prefs.auto);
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
    ui.state.classList.toggle("live", Boolean(data.busy));
    if (data.busy) {
      ui.state.append(el("span", "sup-spin"), document.createTextNode(busyText()));
    } else {
      const text = data.prefs.auto
        ? tr(`checks every ${secs}s while work is running`, `运行中每 ${secs} 秒自动巡检`)
        : tr("auto checks are off", "自动巡检已关闭");
      ui.state.append(document.createTextNode(text));
    }
    if (data.last_error) ui.state.title = data.last_error;
    else ui.state.removeAttribute("title");
  }

  function drawAlerts() {
    const alerts = [...(data.alerts || [])].reverse();
    ui.unread.textContent = data.unread ? tr(`${data.unread} unread`, `${data.unread} 条未读`) : "";
    ui.ackAll.hidden = !data.unread;
    ui.alertsSec.hidden = !alerts.length;
    const key = alerts.map((a) => `${a.id}:${a.read ? 1 : 0}`).join(",");
    if (key === keys.alerts) return;
    keys.alerts = key;
    ui.alerts.replaceChildren();
    const shown = alerts.filter((a) => !a.read).concat(alerts.filter((a) => a.read)).slice(0, 10);
    for (const a of shown) ui.alerts.append(alertRow(a));
  }

  function alertRow(a) {
    const row = el("div", `sup-alert ${a.urgency || "attention"}${a.read ? " read" : ""}`);
    const box = el("div", "sup-alert-main");
    box.append(el("div", "sup-alert-text", a.text));
    const s = a.session_id ? (data.sessions || []).find((x) => x.id === a.session_id) : null;
    const bits = [];
    if (a.urgency === "urgent") bits.push(tr("urgent", "紧急"));
    else if (a.urgency === "attention") bits.push(tr("attention", "需关注"));
    if (a.at) bits.push(ago(a.at));
    if (s) bits.push(s.title || s.id);
    else if (a.session_id) bits.push(a.session_id);
    box.append(el("div", "sup-alert-meta", bits.join(" · ")));
    row.append(box);
    if (!a.read) row.append(button("quiet sup-ack", tr("Dismiss", "知道了"), () => act({ action: "ack", id: a.id })));
    return row;
  }

  function drawActions() {
    const items = [...(data.actions || [])].reverse();
    ui.actionsSec.hidden = !items.length;
    const key = items.map((a) => `${a.at}:${a.kind}:${a.session_id}`).join(",");
    if (key === keys.actions) return;
    keys.actions = key;
    ui.actions.replaceChildren();
    const KIND = { send: ["sent a message", "发消息"], interrupt: ["stopped", "停止"], answer: ["answered", "回答"] };
    for (const a of items.slice(0, 12)) {
      const row = el("div", "sup-act");
      row.append(el("time", "", clock(a.at)));
      row.append(el("b", "", KIND[a.kind] ? tr(...KIND[a.kind]) : a.kind));
      const s = (data.sessions || []).find((x) => x.id === a.session_id);
      const label = s ? (s.title || s.id) : a.session_id;
      row.append(el("span", "", `${label} — ${a.text}${a.result ? ` → ${a.result}` : ""}`));
      ui.actions.append(row);
    }
  }

  function drawSessions() {
    const list = (data.sessions || []).filter((s) => !s.archived);
    const busy = list.filter((s) => s.busy).length;
    ui.count.textContent = list.length
      ? (busy ? tr(`${busy} working · ${list.length} total`, `${busy} 个运行中 · 共 ${list.length} 个`)
        : tr(`${list.length} total`, `共 ${list.length} 个`))
      : "";
    const key = JSON.stringify(list.map((s) => [s.id, s.busy, s.status, s.steps, s.commands, s.health, s.health_summary,
      s.health_at, s.watched, s.watch_instruction, (s.questions || []).map((q) => q.id), (s.queued || []).length,
      Math.round((s.cost || 0) * 100), Math.round(s.context_share || 0), s.title, s.doing, s.turn_summary, s.retry,
      s.updated, s.since]));
    if (key === keys.sessions) return;
    keys.sessions = key;
    ui.sessions.replaceChildren();
    if (!list.length) {
      ui.sessions.append(el("div", "sup-muted", tr("No conversations yet.", "还没有会话。")));
      return;
    }
    for (const s of list.slice(0, 30)) ui.sessions.append(sessionCard(s));
  }

  function sessionCard(s) {
    const attn = ["needs_user", "stuck", "off_track", "error"].includes(s.health);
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
    if (s.health) top.append(el("span", `sup-pill h-${s.health}`, healthLabel(s.health)));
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
    if (s.health_summary) {
      const line = el("div", "sup-card-sum");
      line.append(el("span", "", `${tr("Supervisor: ", "监工：")}${s.health_summary}`));
      if (s.health_at) line.append(el("span", "sup-ago", ` · ${ago(s.health_at)}`));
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
          `“${name}” 正在跑的回合会被停止，等同于在会话里按了停止。`),
        tr("Stop", "停止"), { danger: true });
    } catch { ok = false; }
    if (ok) void act({ action: "interrupt", session_id: s.id });
  }

  function intro() {
    const box = el("div", "sup-empty");
    const mark = el("span", "sup-mark big");
    mark.append(icon("gauge"));
    box.append(mark, el("div", "sup-empty-title", tr("A second model watches your sessions", "让第二个模型替你盯着会话")));
    box.append(el("p", "", tr(
      "It reads every session's live state, tells you when one gets stuck, goes off track, errors or waits "
      + "for your answer, and can act for you. Tell it what to watch in your own words:",
      "它会实时读取所有会话的状态：卡住、跑偏、出错或需要你回答时提醒你，也能按你的吩咐直接干预。直接用大白话说要它盯什么：")));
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

  function drawChat() {
    const chat = data.chat || [];
    const last = chat[chat.length - 1];
    const b = data.busy;
    const key = `${chat.length}:${last ? last.id : ""}:${last ? last.text.length : 0}:${zh() ? 1 : 0}:`
      + (b ? `${b.kind}:${b.reason || ""}:${b.step || 0}:${(b.tools || []).join(",")}` : "");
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

  function drawBadge() {
    const unread = Number(data && data.unread) || 0;
    const badge = nav.querySelector(".badge");
    badge.hidden = !unread;
    badge.textContent = unread > 99 ? "99+" : String(unread);
    nav.classList.toggle("attn", unread > 0);
    const title = unread
      ? tr(`Supervisor: ${unread} unread alert${unread === 1 ? "" : "s"}`, `监工：${unread} 条未读提醒`)
      : tr("Supervisor: a second model that watches your sessions",
        "监工：让第二个模型实时盯着你的会话");
    nav.title = title;
    badge.setAttribute("aria-label", title);
  }

  function apply(got) {
    const first = data === null;
    data = got;
    lastRev = String(got.rev);
    const alerts = got.alerts || [];
    if (first) {
      for (const a of alerts) knownAlerts.add(a.id);
    } else {
      const fresh = alerts.filter((a) => !knownAlerts.has(a.id));
      for (const a of alerts) knownAlerts.add(a.id);
      for (const a of fresh.slice(-2)) toast(a.text, [tr("View", "查看"), openSupervisor]);
    }
    drawBadge();
    if (open) render();
  }

  function render() {
    if (!data || !ui.chat) return;
    drawHead();
    drawAlerts();
    drawActions();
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
    setTimeout(() => { if (open) ui.input.focus(); }, 30);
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
      if (root.contains(t) || t.closest("#supervisor")) return;
      if (t.closest("#side, #drawer")) closeSupervisor();
    }, true);
    addEventListener("hashchange", () => { if (open) closeSupervisor(); });
    addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !open || event.defaultPrevented) return;
      if (document.querySelector("dialog[open], .pop")) return;
      event.preventDefault();
      event.stopPropagation();
      closeSupervisor();
    }, true);
    new MutationObserver(() => { keys = {}; if (open) render(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
    window.freehandSupervisor = { open: openSupervisor, close: closeSupervisor, poll: pollNow };
    schedule(60);
  }

  init();
})();
