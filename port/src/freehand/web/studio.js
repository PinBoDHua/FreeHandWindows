// The Studio (工作室): a team view over the sessions — the lead plans tasks, workers (real Freehand sessions) run
// them within the concurrency limit, the lead reviews what comes back, the person approves plans. The panel polls
// /api/studio/state; the sidebar badge counts what waits for the person's approval.
(() => {
  const zh = () => document.documentElement.lang === "zh-CN";
  const tr = (en, cn) => (zh() && cn ? cn : en);
  const root = $("studio-view");
  const nav = $("studio");
  const main = document.querySelector("main");
  const desktop = window.freehandDesktop || null;
  const ui = {};
  let data = null, lastRev = "", open = false, inFlight = false, kick = false, timer = 0;
  let keys = {}, sending = false, tab = "", settingsDirty = {};
  let connections = null, connectionsLoading = false;
  const knownApprovals = new Set();
  const ROLE_LABELS = [["lead", "Lead", "总负责人"], ["secretary", "Secretary", "秘书"], ["pm", "Project manager", "项目管理"],
    ["worker", "Worker", "组员"], ["group_lead", "Group lead", "组长"], ["subagent", "Subagent", "子智能体"]];
  const WORKER_STATES = { idle: ["idle", "空闲"], running: ["working", "运行中"], queued: ["queued", "排队"],
    review: ["waiting review", "待验收"], offline: ["offline", "离线"] };
  const TASK_STATES = { todo: ["todo", "待办"], doing: ["working", "进行中"], review: ["to review", "待验收"],
    done: ["done", "已完成"] };
  const ACTOR = { lead: ["Lead", "总负责人"], secretary: ["Secretary", "秘书"], user: ["You", "你"],
    studio: ["Studio", "工作室"] };

  const button = (cls, text, fn, title = "") => {
    const b = el("button", cls, text);
    b.type = "button";
    if (title) b.title = title;
    b.addEventListener("click", fn);
    return b;
  };
  const clock = (ts) => (ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "");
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
  const workerLabel = (id) => {
    const w = data && (data.team.workers || []).find((x) => x.id === id);
    return w && w.group_name ? `${w.group_name} / ${id}` : id;
  };
  const actorLabel = (a) => {
    if (a && a.startsWith("worker:")) return `组员 ${a.slice(7)}`;
    const v = ACTOR[a];
    return v ? tr(...v) : a || "";
  };
  const stateLabel = (table, s) => (table[s] ? tr(...table[s]) : s || "");
  const grow = (node) => {
    node.style.height = "auto";
    node.style.height = Math.min(150, node.scrollHeight) + "px";
  };

  function column(id, label) {
    const col = el("section", "stu-col");
    col.dataset.col = id;
    const head = el("h3", "stu-col-head");
    const count = el("span", "stu-col-count");
    head.append(el("span", "", label), count);
    const list = el("div", "stu-col-list");
    col.append(head, list);
    return { root: col, count, list };
  }

  function build() {
    const bar = el("header", "stu-bar");
    const title = el("div", "stu-title");
    const mark = el("span", "stu-mark");
    mark.append(icon("columns"));
    ui.name = el("span", "stu-name");
    ui.state = el("span", "stu-state");
    title.append(mark, el("h2", "", tr("Studio", "工作室")), ui.name, ui.state);
    const chips = el("div", "stu-chips");
    ui.chipConc = el("span", "stu-chip");
    ui.chipQueue = el("span", "stu-chip");
    ui.chipReview = el("span", "stu-chip");
    ui.chipAppr = el("span", "stu-chip");
    ui.chipSec = el("span", "stu-chip");
    chips.append(ui.chipConc, ui.chipQueue, ui.chipReview, ui.chipAppr, ui.chipSec);
    const tools = el("div", "stu-tools");
    ui.refresh = button("btn", tr("Refresh", "刷新"), () => act({ action: "refresh" }));
    ui.stop = button("btn danger", tr("Stop", "停止"), () => act({ action: "stop_job" }),
      tr("Stop what the lead is doing now", "停止总负责人当前的动作"));
    ui.stop.hidden = true;
    const close = button("icon stu-close", "", closeStudio, tr("Close", "关闭"));
    close.setAttribute("aria-label", tr("Close", "关闭"));
    close.append(icon("close"));
    tools.append(ui.refresh, ui.stop, close);
    bar.append(title, chips, tools);

    const body = el("div", "stu-body");
    const mainCol = el("section", "stu-main");
    const team = el("section", "stu-team");
    team.setAttribute("aria-label", tr("Team", "团队"));
    ui.team = team;
    const board = el("section", "stu-board");
    const bh = el("div", "stu-board-head");
    const bl = el("div", "stu-board-title");
    bl.append(el("span", "", tr("Tasks / iteration", "任务 / 迭代工作区")));
    ui.iterName = el("span", "stu-iter");
    ui.counts = el("span", "stu-counts");
    bl.append(ui.iterName, ui.counts);
    ui.percent = el("span", "stu-percent");
    ui.progress = el("div", "stu-progress");
    ui.progressBar = el("span");
    ui.progress.append(ui.progressBar);
    const prow = el("div", "stu-progress-row");
    prow.append(ui.progress, ui.percent);
    bh.append(bl, prow);
    ui.colTodo = column("todo", tr("To do", "待办"));
    ui.colDoing = column("doing", tr("In progress", "进行中"));
    ui.colDone = column("done", tr("Done", "已完成"));
    ui.cols = el("div", "stu-cols");
    ui.cols.append(ui.colTodo.root, ui.colDoing.root, ui.colDone.root);
    board.append(bh, ui.cols);
    mainCol.append(team, board);

    const side = el("aside", "stu-side");
    const tabs = el("nav", "stu-tabs");
    tabs.setAttribute("role", "tablist");
    ui.tabs = {};
    for (const [id, en, cn] of [["feed", "Messages", "消息"], ["approvals", "Approvals", "审批"],
      ["monitor", "Monitor", "监控"], ["settings", "Settings", "设置"], ["history", "History", "历史"]]) {
      const b = button("stu-tab", tr(en, cn), () => {
        tab = id;
        keys.tab = "";
        settingsDirty = {};
        if (data) render();
      });
      b.dataset.tab = id;
      b.setAttribute("role", "tab");
      ui.tabs[id] = b;
      tabs.append(b);
    }
    const panels = el("div", "stu-panels");
    ui.panelFeed = el("div", "stu-panel");
    ui.panelApprovals = el("div", "stu-panel");
    ui.panelMonitor = el("div", "stu-panel");
    ui.panelSettings = el("div", "stu-panel");
    ui.panelHistory = el("div", "stu-panel");
    panels.append(ui.panelFeed, ui.panelApprovals, ui.panelMonitor, ui.panelSettings, ui.panelHistory);
    side.append(tabs, panels, buildComposer());
    body.append(mainCol, side);
    root.append(bar, body);
  }

  // ---- drawing: top bar and team ----------------------------------------------------------------------------- //
  function drawBar() {
    ui.name.textContent = data.name || "";
    const c = data.concurrency || {};
    const limit = c.limit || 0, running = c.running || 0;
    ui.chipConc.textContent = tr(`concurrency ${running}/${limit}`, `并发 ${running}/${limit}`);
    ui.chipConc.classList.toggle("full", limit > 0 && running >= limit);
    ui.chipQueue.textContent = tr(`queue ${c.queue || 0}`, `排队 ${c.queue || 0}`);
    ui.chipQueue.classList.toggle("warn", (c.queue || 0) > 0);
    ui.chipReview.textContent = tr(`to review ${c.review || 0}`, `待验收 ${c.review || 0}`);
    ui.chipReview.classList.toggle("warn", (c.review || 0) > 0);
    ui.chipAppr.textContent = tr(`approvals ${(data.approvals || []).length}`, `待审批 ${(data.approvals || []).length}`);
    ui.chipAppr.classList.toggle("warn", (data.approvals || []).length > 0);
    ui.chipSec.textContent = tr(`secretary ${data.settings.secretary_mode}`, `秘书 ${data.settings.secretary_mode}`);
    ui.state.replaceChildren();
    ui.state.classList.toggle("live", Boolean(data.busy));
    if (data.busy) {
      const who = data.busy.role === "secretary" ? tr("secretary", "秘书") : tr("lead", "总负责人");
      const what = data.busy.kind === "review"
        ? tr(`reviewing ${data.busy.task_id || ""}`, `验收 ${data.busy.task_id || ""}`)
        : data.busy.kind === "brief" ? tr("briefing", "写简报") : tr("replying", "回复中");
      ui.state.append(el("span", "stu-spin"), document.createTextNode(`${who} ${what}…`));
    } else {
      const lead = data.team.lead || {};
      ui.state.append(document.createTextNode(lead.state === "idle" || !lead.doing
        ? tr("lead idle", "总负责人空闲") : lead.doing));
    }
    ui.stop.hidden = !data.busy;
    ui.refresh.disabled = Boolean(data.busy);
  }

  function personCard(name, model, text, live, extra = null, cls = "") {
    const card = el("section", `stu-card stu-person ${cls}`.trim());
    const head = el("div", "stu-card-head");
    head.append(el("span", "stu-dot " + (live ? "running" : "idle")), el("span", "stu-group-name", name));
    if (model) head.append(el("span", "stu-worker-model", model));
    if (extra) head.append(extra);
    card.append(head, el("div", "stu-person-line", text));
    return card;
  }

  function drawTeam() {
    const t = data.team || {};
    const key = JSON.stringify([t.lead, t.secretary, t.pm, t.groups]);
    if (key === keys.team) return;
    keys.team = key;
    ui.team.replaceChildren();
    const lead = t.lead || {};
    ui.team.append(personCard(tr("Lead", "总负责人"), lead.model || "",
      lead.state === "working" ? lead.doing || tr("working…", "处理中…") : tr("idle", "空闲"),
      lead.state === "working", null, "lead"));
    const sec = t.secretary || {};
    ui.team.append(personCard(tr("Secretary", "秘书"), sec.model || "",
      sec.state === "working" ? tr("writing a brief…", "正在写简报…")
        : `${tr("idle", "空闲")} · ${tr("mode", "模式")} ${sec.mode || "minimal"}`,
      sec.state === "working",
      button("btn stu-mini", tr("Brief", "简报"), () => act({ action: "brief" }),
        tr("Ask the secretary for a short briefing", "让秘书写一份当前简报")), "secretary"));
    for (const g of t.groups || []) {
      const card = el("section", "stu-card stu-group");
      const head = el("div", "stu-card-head");
      head.append(el("span", "stu-group-name", g.name),
        el("span", "stu-pill", tr(`${g.workers.length} ${g.workers.length === 1 ? "person" : "people"}`,
          `${g.workers.length} 人`)));
      card.append(head);
      for (const w of g.workers || []) {
        const row = el("div", "stu-worker");
        row.append(el("span", "stu-dot " + (w.state || "idle")), el("span", "stu-worker-name", w.id));
        row.append(el("span", "stu-worker-model", w.task ? `${w.task.id} · ${w.task.title}` : ""));
        row.append(el("span", "stu-worker-state", stateLabel(WORKER_STATES, w.state)));
        if (w.session) {
          row.append(button("quiet stu-open", tr("Open", "打开"), () => openSessionFromPanel(w.session),
            tr("Open this worker's session", "打开这个组员的会话")));
        }
        card.append(row);
      }
      ui.team.append(card);
    }
    const pm = t.pm || {};
    ui.team.append(personCard(tr("Project management", "项目管理"), "",
      tr(`phase 2 · ${pm.count || 1} seat(s) reserved`, `二期 · 已预留 ${pm.count || 1} 人`), false,
      el("span", "stu-pill", tr("phase 2", "二期")), "disabled"));
  }

  // ---- drawing: the task board ------------------------------------------------------------------------------- //
  function drawBoard() {
    const it = data.iteration || {};
    ui.iterName.textContent = it.name || it.id || "";
    ui.counts.textContent = tr(
      `total ${it.total || 0} · todo ${it.todo || 0} · working ${(it.doing || 0) + (it.review || 0)}`
      + ` · done ${it.done || 0}`,
      `总任务 ${it.total || 0} · 待办 ${it.todo || 0} · 进行中 ${(it.doing || 0) + (it.review || 0)} · 完成 ${it.done || 0}`);
    ui.percent.textContent = `${it.percent || 0}%`;
    ui.progressBar.style.width = `${it.percent || 0}%`;
    const tasks = data.tasks || [];
    const todo = tasks.filter((t) => t.status === "todo");
    const doing = [...tasks.filter((t) => t.status === "doing"), ...tasks.filter((t) => t.status === "review")];
    const done = tasks.filter((t) => t.status === "done").reverse();
    ui.colTodo.count.textContent = String(todo.length);
    ui.colDoing.count.textContent = String(doing.length);
    ui.colDone.count.textContent = String(done.length);
    const key = JSON.stringify(tasks.map((t) => [t.id, t.status, t.worker, t.assignee, t.title, t.result,
      t.review_note, t.session, t.created, t.started, t.finished]));
    if (key === keys.board) return;
    keys.board = key;
    fillColumn(ui.colTodo.list, todo, tr("Nothing queued.", "没有待办任务。"));
    fillColumn(ui.colDoing.list, doing, tr("Nothing in progress.", "没有进行中的任务。"));
    fillColumn(ui.colDone.list, done.slice(0, 30), tr("Nothing done yet.", "还没有完成的任务。"));
  }

  function fillColumn(list, tasks, emptyText) {
    list.replaceChildren();
    if (!tasks.length) {
      list.append(el("div", "stu-muted", emptyText));
      return;
    }
    for (const t of tasks) list.append(taskCard(t));
  }

  function taskCard(t) {
    const card = el("article", "stu-task " + (t.status || "todo"));
    const top = el("div", "stu-task-top");
    top.append(el("span", "stu-task-id", t.id), el("span", "stu-task-title", t.title || ""));
    card.append(top);
    const bits = [stateLabel(TASK_STATES, t.status)];
    const who = t.worker || t.assignee;
    if (who) bits.push(tr(`worker ${who}`, `组员 ${who}`));
    if (t.created) bits.push(tr(`created ${ago(t.created)}`, `创建于 ${ago(t.created)}`));
    if (t.started && !t.finished) bits.push(tr(`started ${ago(t.started)}`, `开始于 ${ago(t.started)}`));
    if (t.finished) bits.push(tr(`finished ${ago(t.finished)}`, `完成于 ${ago(t.finished)}`));
    if (t.turn_status && t.turn_status !== "replied" && t.status !== "done") bits.push(t.turn_status);
    card.append(el("div", "stu-task-meta", bits.join(" · ")));
    if (t.detail) card.append(el("div", "stu-task-detail", t.detail));
    if (t.review_note && t.status === "review") {
      card.append(el("div", "stu-task-note", `${tr("Lead note: ", "总负责人：")}${t.review_note}`));
    }
    if (t.result && (t.status === "review" || t.status === "done")) {
      const res = el("details", "stu-task-result");
      res.append(el("summary", "", t.status === "done" ? (t.review_note || tr("result", "结果"))
        : tr("worker's reply", "组员回复")));
      res.append(el("div", "stu-task-result-text", t.result));
      card.append(res);
    }
    const acts = el("div", "stu-task-acts");
    if (t.session) {
      acts.append(button("quiet", tr("Open session", "打开会话"), () => openSessionFromPanel(t.session),
        tr("Open this worker's session", "打开这个组员的会话")));
    }
    if (t.status === "todo") {
      acts.append(button("quiet", tr("Done", "完成"), () => act({ action: "done_task", task_id: t.id }),
        tr("Mark this task done by hand", "手动把这个任务标记完成")));
    }
    if (t.status === "doing" || t.status === "review") {
      acts.append(button("quiet", tr("Stop", "停止"), () => act({ action: "stop_task", task_id: t.id }),
        tr("Stop the worker's turn", "停止组员正在跑的回合")));
    }
    if (t.status !== "todo") {
      acts.append(button("quiet", tr("Back to queue", "放回待办"), () => act({ action: "retry_task", task_id: t.id }),
        tr("Put this task back to the queue", "把这个任务放回待办")));
    }
    card.append(acts);
    return card;
  }

  // ---- side panel: monitor (read-only) and management settings ----------------------------------------------- //
  const SECRETARY_MODES = ["chat", "minimal", "agent"];

  async function loadConnections() {
    if (connectionsLoading || connections) return;
    connectionsLoading = true;
    try {
      const got = await api("/api/workbench/connections");
      connections = got.items || [];
    } catch {
      connections = connections || [];
    }
    connectionsLoading = false;
    if (open && tab === "settings" && data) {
      keys.settings = "";
      drawSettings();
    }
  }

  function strategyOptions(select, current) {
    select.replaceChildren();
    const follow = el("option", "", tr("Follow the active connection", "跟随当前活跃连接"));
    follow.value = "";
    select.append(follow);
    let found = current === "";
    for (const item of connections || []) {
      const cid = item.id, name = item.name || cid;
      const def = (item.config && item.config.model) || item.default_model || "";
      const base = el("option", "", `${name} · ${tr("default", "默认")}${def ? ` (${def})` : ""}`);
      base.value = `${cid}|`;
      select.append(base);
      if (base.value === current) found = true;
      for (const m of item.models || []) {
        const o = el("option", "", `${name} · ${m}`);
        o.value = `${cid}|${m}`;
        select.append(o);
        if (o.value === current) found = true;
      }
    }
    if (!found && current) {
      const o = el("option", "", current.replace("|", " · "));
      o.value = current;
      select.append(o);
    }
    select.value = current;
  }

  function setRow(label, node) {
    const row = el("div", "stu-set-row");
    row.append(el("span", "stu-set-label", label), node);
    return row;
  }

  function seg(label, options, current, onPick) {
    const box = el("div", "stu-seg");
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", label);
    for (const [value, text] of options) {
      const b = button("", text, () => onPick(value));
      b.dataset.value = String(value);
      b.setAttribute("aria-pressed", String(String(value) === String(current)));
      box.append(b);
    }
    return setRow(label, box);
  }

  function monitorRow(name, text, model, live) {
    const card = el("div", "stu-mon-card");
    const top = el("div", "stu-mon-top");
    top.append(el("span", "stu-dot " + (live ? "running" : "idle")), el("span", "stu-mon-name", name));
    if (model) top.append(el("span", "stu-mon-sub", model));
    card.append(top, el("div", "stu-mon-text", text));
    return card;
  }

  function drawMonitor() {
    const key = JSON.stringify([data.team.workers, data.team.lead, data.team.secretary]);
    if (key === keys.monitor) return;
    keys.monitor = key;
    const p = ui.panelMonitor;
    p.replaceChildren();
    p.append(el("h3", "stu-sec-head", tr("Live monitor (read-only)", "实时监控（只读）")));
    const lead = data.team.lead || {};
    const sec = data.team.secretary || {};
    const top = el("div", "stu-mon-list");
    top.append(
      monitorRow(tr("Lead", "总负责人"),
        lead.state === "working" ? lead.doing || tr("working…", "处理中…") : tr("idle", "空闲"),
        lead.model || "", lead.state === "working"),
      monitorRow(tr("Secretary", "秘书"),
        sec.state === "working" ? tr("writing a brief…", "正在写简报…")
          : `${tr("idle", "空闲")} · ${tr("mode", "模式")} ${sec.mode || "minimal"}`,
        sec.model || "", sec.state === "working"));
    p.append(top);
    p.append(el("h3", "stu-sec-head stu-gap", tr("Workers", "组员")));
    const list = el("div", "stu-mon-list");
    for (const w of data.team.workers || []) {
      const card = el("div", "stu-mon-card");
      const head = el("div", "stu-mon-top");
      head.append(el("span", "stu-dot " + (w.state || "idle")), el("span", "stu-mon-name", w.id),
        el("span", "stu-pill", stateLabel(WORKER_STATES, w.state)), el("span", "stu-mon-sub", w.group_name || ""));
      const bits = [];
      if (w.task) bits.push(`${w.task.id} · ${w.task.title}`);
      if (w.steps) bits.push(tr(`${w.steps} steps`, `${w.steps} 步`));
      if (w.cost) bits.push(`$${Number(w.cost).toFixed(2)}`);
      if (w.doing) bits.push(w.doing);
      card.append(head, el("div", "stu-mon-text", bits.join(" · ") || tr("nothing running", "没有在跑的任务")));
      if (w.session) {
        const acts = el("div", "stu-mon-acts");
        acts.append(button("quiet", tr("Open session", "打开会话"), () => openSessionFromPanel(w.session)));
        card.append(acts);
      }
      list.append(card);
    }
    if (!(data.team.workers || []).length) list.append(el("div", "stu-muted", tr("No workers.", "没有组员。")));
    p.append(list);
  }

  // ---- side panel: settings (roomy cards, labels above their controls) --------------------------------------- //
  function field(label, control, hint = "") {
    const box = el("div", "stu-field");
    box.append(el("div", "stu-field-label", label));
    if (hint) box.append(el("div", "stu-field-hint", hint));
    box.append(control);
    return box;
  }

  function seg(options, current, onPick) {
    const box = el("div", "stu-seg");
    for (const [value, text] of options) {
      const b = button("", text, () => onPick(value));
      b.dataset.value = String(value);
      b.setAttribute("aria-pressed", String(String(value) === String(current)));
      box.append(b);
    }
    return box;
  }

  function card(title) {
    const c = el("section", "stu-set-card");
    if (title) c.append(el("h3", "stu-sec-head", title));
    return c;
  }

  function drawSettings() {
    if (Object.keys(settingsDirty).length) return;
    const s = data.settings || {};
    const key = JSON.stringify([s, data.workspace, data.usage, data.models, connections ? connections.length : -1]);
    if (key === keys.settings) return;
    keys.settings = key;
    const p = ui.panelSettings;
    p.replaceChildren();

    const sched = card(tr("Scheduling", "调度"));
    const conc = seg([1, 2, 3, 4, 5, 6].map((n) => [n, String(n)]), s.concurrency,
      (v) => act({ action: "prefs", concurrency: Number(v) }));
    conc.setAttribute("aria-label", "Concurrency limit");
    sched.append(field(tr("Concurrency limit", "并发上限"), conc,
      tr("Workers running at the same time; the rest wait in the queue", "同时运行的组员数量；其余任务排队等待")));
    const groups = s.groups || [];
    const gcount = groups.length || 1;
    const per = (groups[0] && groups[0].workers) || 1;
    const setGroups = (n, m) => act({ action: "prefs",
      groups: Array.from({ length: n }, (_, i) => ({ name: `work-group-${i + 1}`, workers: m })) });
    const gc = seg([1, 2, 3, 4].map((n) => [n, String(n)]), gcount, (v) => setGroups(Number(v), per));
    gc.setAttribute("aria-label", "Work groups");
    sched.append(field(tr("Work groups", "工作组数量"), gc));
    const pc = seg([1, 2, 3, 4].map((n) => [n, String(n)]), per, (v) => setGroups(gcount, Number(v)));
    pc.setAttribute("aria-label", "Workers per group");
    sched.append(field(tr("Workers per group", "每组人数"), pc));
    p.append(sched);

    const roles = card(tr("Roles", "角色"));
    const sm = seg(SECRETARY_MODES.map((m) => [m, m]), s.secretary_mode,
      (v) => act({ action: "prefs", secretary_mode: v }));
    sm.setAttribute("aria-label", "Secretary mode");
    roles.append(field(tr("Secretary mode", "秘书模式"), sm,
      tr("minimal: briefs only; chat and agent arrive in phase 2", "minimal：只做简报；chat / agent 二期实现")));
    const pm = seg([[1, "1"], [2, "2"]], s.pm_count, (v) => act({ action: "prefs", pm_count: Number(v) }));
    pm.setAttribute("aria-label", "Project managers");
    roles.append(field(tr("Project managers", "项目管理人数"), pm, tr("reserved for phase 2", "二期启用")));
    const planRow = el("label", "stu-toggle");
    const planBox = el("input");
    planBox.type = "checkbox";
    planBox.checked = Boolean(s.plan_approval);
    planBox.addEventListener("change", () => act({ action: "prefs", plan_approval: planBox.checked }));
    planRow.append(planBox, el("span", "", tr("Plans wait for my approval", "计划需经我审批")));
    roles.append(field(tr("Approval", "审批"), planRow,
      tr("Plans appear under Approvals first; nothing runs until you allow it",
        "总负责人拆出的计划会先出现在「审批」里，你允许后才开始执行")));
    p.append(roles);

    const work = card(tr("Workspace", "工作目录"));
    const ws = el("input", "stu-input");
    ws.type = "text";
    ws.value = data.workspace || "";
    ws.setAttribute("aria-label", tr("Workspace folder", "工作目录"));
    const wsRow = el("div", "stu-field-row");
    wsRow.append(ws, button("btn stu-apply", tr("Apply", "应用"), () => act({ action: "prefs", workspace: ws.value })));
    work.append(field(tr("Folder the workers work in", "组员工作的文件夹"), wsRow,
      tr("Changing it starts fresh worker sessions there", "更改后组员会在新目录重新开会话")));
    p.append(work);

    const models = card(tr("Model strategy by role", "模型策略（按角色）"));
    for (const [role, en, cn] of ROLE_LABELS) {
      const cfg = (data.models && data.models[role]) || {};
      const box = el("div", "stu-role-row");
      box.append(el("div", "stu-role-name", tr(en, cn)));
      const sel = el("select", "stu-select");
      sel.dataset.role = role;
      sel.setAttribute("aria-label", `${tr(en, cn)} ${tr("model strategy", "模型策略")}`);
      const current = cfg.connection || cfg.model ? `${cfg.connection || ""}|${cfg.model || ""}` : "";
      strategyOptions(sel, current);
      sel.addEventListener("change", () => { settingsDirty[role] = sel.value; });
      const row = el("div", "stu-field-row");
      row.append(sel);
      const effort = el("select", "stu-select stu-effort");
      effort.dataset.role = role;
      effort.setAttribute("aria-label", `${tr(en, cn)} ${tr("effort", "思考强度")}`);
      for (const e of ["low", "medium", "high"]) {
        const o = el("option", "", e);
        o.value = e;
        effort.append(o);
      }
      effort.value = cfg.effort || "low";
      effort.addEventListener("change", () => { settingsDirty[role + ":effort"] = effort.value; });
      row.append(effort);
      row.append(button("btn stu-mini", tr("Apply", "应用"), () => {
        const raw = sel.value || "";
        const cut = raw.indexOf("|");
        const conn = cut < 0 ? "" : raw.slice(0, cut);
        const model = cut < 0 ? "" : raw.slice(cut + 1);
        delete settingsDirty[role];
        delete settingsDirty[role + ":effort"];
        act({ action: "prefs", models: { [role]: { connection: conn, model, effort: effort.value } } });
      }));
      row.append(button("quiet stu-mini", tr("Clear", "清除"), () =>
        act({ action: "prefs", models: { [role]: { connection: "", model: "", effort: "low" } } })));
      box.append(row);
      models.append(box);
    }
    models.append(el("div", "stu-muted", tr(
      "Project management, group leads and subagents are configured here; they start in phase 2.",
      "项目管理、组长、子智能体的策略也在这里配置；它们到二期才开始运行。")));
    p.append(models);

    const u = data.usage || {};
    const cost = u.cost_known === false ? tr("cost unknown", "费用未知") : `$${Number(u.cost_usd || 0).toFixed(3)}`;
    const usage = card("");
    usage.append(el("div", "stu-usage", tr(
      `Today: ${u.turns || 0} lead/secretary turns · ${u.input_tokens || 0} in / ${u.output_tokens || 0} out`
      + ` tokens · ${cost}`,
      `今日：${u.turns || 0} 次总负责人/秘书调用 · 输入 ${u.input_tokens || 0} / 输出 ${u.output_tokens || 0}`
      + ` tokens · ${cost}`)));
    p.append(usage);
  }

  // ---- side panel: approvals ---------------------------------------------------------------------------------- //
  function drawApprovals() {
    const pending = data.approvals || [];
    const decided = data.decided_approvals || [];
    const key = JSON.stringify([pending, decided]);
    if (key === keys.approvals) return;
    keys.approvals = key;
    const p = ui.panelApprovals;
    p.replaceChildren();
    p.append(el("h3", "stu-sec-head", tr("Waiting for your approval", "等你审批")));
    if (!pending.length) p.append(el("div", "stu-muted", tr("Nothing waits for approval.", "没有待审批的事项。")));
    for (const a of pending) {
      const box = el("div", "stu-approval");
      const head = el("div", "stu-approval-head");
      head.append(el("span", "stu-pill h-warn",
        tr(`plan · ${(a.tasks || []).length} task${(a.tasks || []).length === 1 ? "" : "s"}`,
          `计划 · ${(a.tasks || []).length} 个任务`)),
        el("span", "stu-approval-time", ago(a.at)));
      box.append(head);
      if (a.note) box.append(el("div", "stu-approval-note", a.note));
      const ol = el("ol", "stu-approval-tasks");
      for (const t of a.tasks || []) {
        const li = el("li", "");
        li.append(el("b", "", t.title));
        if (t.detail) li.append(el("span", "stu-approval-detail", t.detail));
        ol.append(li);
      }
      box.append(ol);
      const acts = el("div", "stu-task-acts");
      acts.append(button("btn ink stu-allow", tr("Allow", "允许"), () => act({ action: "approve", id: a.id }),
        tr("Create these tasks and let the studio schedule them", "创建这些任务并让工作室开始调度")),
        button("btn stu-deny", tr("Deny", "拒绝"), () => act({ action: "deny", id: a.id }),
          tr("Do not create these tasks", "不创建这些任务")));
      box.append(acts);
      p.append(box);
    }
    if (decided.length) {
      p.append(el("h3", "stu-sec-head stu-gap", tr("Decided", "已处理")));
      for (const a of [...decided].reverse()) {
        const row = el("div", "stu-decided");
        row.append(el("time", "", clock(a.decided_at || a.at)), el("b", "", decidedLabel(a.status)),
          el("span", "", tr(`${(a.tasks || []).length} tasks`, `${(a.tasks || []).length} 个任务`)));
        p.append(row);
      }
    }
  }
  const decidedLabel = (status) => (status === "approved" ? tr("approved", "已批准")
    : status === "denied" ? tr("denied", "已拒绝") : status === "expired" ? tr("expired", "已过期") : status);

  // ---- side panel: the conversation with the lead and the activity feed --------------------------------------- //
  function buildComposer() {
    const form = el("form", "stu-composer");
    ui.feedInput = el("textarea", "stu-input stu-chat-input");
    ui.feedInput.rows = 2;
    ui.feedInput.placeholder = tr("Tell the lead what you want done… (Enter sends, Shift+Enter for a new line)",
      "告诉总负责人你想完成什么……（Enter 发送，Shift+Enter 换行）");
    ui.feedInput.setAttribute("aria-label", ui.feedInput.placeholder);
    ui.feedInput.addEventListener("input", () => grow(ui.feedInput));
    ui.feedInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        form.requestSubmit();
      }
    });
    ui.feedSend = el("button", "round");
    ui.feedSend.type = "submit";
    ui.feedSend.title = tr("Send", "发送");
    ui.feedSend.setAttribute("aria-label", ui.feedSend.title);
    ui.feedSend.append(icon("send"));
    form.append(ui.feedInput, ui.feedSend);
    form.addEventListener("submit", (event) => { event.preventDefault(); void sendChat(); });
    return form;
  }

  function ensureFeed() {
    if (ui.feedChat) return;
    const p = ui.panelFeed;
    ui.feedChat = el("div", "stu-chat");
    ui.feedActivity = el("div", "stu-activity");
    p.append(el("h3", "stu-sec-head", tr("Conversation with the lead", "与总负责人的对话")),
      ui.feedChat, el("h3", "stu-sec-head stu-gap", tr("Activity", "活动")), ui.feedActivity);
  }

  function drawFeed() {
    ensureFeed();
    const chat = data.chat || [];
    const last = chat[chat.length - 1];
    const busy = data.busy && (data.busy.kind === "chat" || data.busy.kind === "brief")
      ? `${data.busy.kind}:${data.busy.step || 0}:${(data.busy.tools || []).join(",")}` : "";
    const ckey = `${chat.length}:${last ? last.id : ""}:${zh() ? 1 : 0}:${busy}`;
    if (ckey !== keys.chat) {
      keys.chat = ckey;
      ui.feedChat.replaceChildren();
      for (const m of chat) {
        if (m.role === "user") ui.feedChat.append(el("div", "stu-msg user", m.text));
        else if (m.role === "secretary") {
          const row = el("div", "stu-msg secretary");
          row.append(el("b", "", tr("Secretary brief", "秘书简报")), el("div", "", m.text));
          ui.feedChat.append(row);
        } else if (m.kind === "error") ui.feedChat.append(el("div", "stu-note error", m.text));
        else ui.feedChat.append(el("div", "stu-msg lead", m.text));
      }
      if (busy) {
        const row = el("div", "stu-typing");
        row.append(el("span", "stu-spin"), el("span", "", data.busy.kind === "brief"
          ? tr("the secretary is writing a brief…", "秘书正在写简报…") : tr("the lead is thinking…", "总负责人正在思考…")));
        ui.feedChat.append(row);
      }
      ui.feedChat.scrollTop = ui.feedChat.scrollHeight;
    }
    const acts = [...(data.activity || [])].reverse().slice(0, 80);
    const akey = acts.map((a) => `${a.at}:${a.kind}:${a.text.length}`).join(",");
    if (akey !== keys.activity) {
      keys.activity = akey;
      ui.feedActivity.replaceChildren();
      for (const a of acts) {
        const row = el("div", `stu-act ${a.kind || ""}`);
        row.append(el("time", "", clock(a.at)), el("b", "", actorLabel(a.actor)), el("span", "", a.text));
        ui.feedActivity.append(row);
      }
      if (!acts.length) ui.feedActivity.append(el("div", "stu-muted", tr("No activity yet.", "还没有活动。")));
    }
  }

  async function sendChat() {
    const text = ui.feedInput.value.trim();
    if (!text || sending) return;
    sending = true;
    ui.feedSend.disabled = true;
    try {
      await api("/api/studio/chat", { text });
      ui.feedInput.value = "";
      grow(ui.feedInput);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    } finally {
      sending = false;
      ui.feedSend.disabled = false;
      if (open) ui.feedInput.focus();
    }
  }

  // ---- side panel: history ------------------------------------------------------------------------------------ //
  function drawHistory() {
    const done = (data.tasks || []).filter((t) => t.status === "done").reverse();
    const decided = data.decided_approvals || [];
    const key = JSON.stringify([done.map((t) => [t.id, t.finished, t.review_note]),
      decided.map((a) => [a.id, a.status])]);
    if (key === keys.history) return;
    keys.history = key;
    const p = ui.panelHistory;
    p.replaceChildren();
    p.append(el("h3", "stu-sec-head", tr("Done tasks", "已完成任务")));
    if (!done.length) p.append(el("div", "stu-muted", tr("Nothing done yet.", "还没有完成的任务。")));
    for (const t of done.slice(0, 40)) {
      const row = el("div", "stu-hist");
      const top = el("div", "stu-hist-top");
      top.append(el("b", "", `${t.id} · ${t.title || ""}`), el("time", "", t.finished ? ago(t.finished) : ""));
      row.append(top, el("div", "stu-hist-text",
        `${tr("worker", "组员")} ${t.worker || "?"} · ${t.review_note || t.result || ""}`));
      p.append(row);
    }
    if (decided.length) {
      p.append(el("h3", "stu-sec-head stu-gap", tr("Approvals decided", "已处理的审批")));
      for (const a of [...decided].reverse()) {
        const row = el("div", "stu-decided");
        row.append(el("time", "", clock(a.decided_at || a.at)), el("b", "", decidedLabel(a.status)),
          el("span", "", tr(`${(a.tasks || []).length} tasks`, `${(a.tasks || []).length} 个任务`)));
        p.append(row);
      }
    }
  }

  function drawBadge() {
    const pending = ((data && data.approvals) || []).length;
    const review = ((data && data.tasks) || []).filter((t) => t.status === "review").length;
    const total = pending + review;
    const badge = nav.querySelector(".badge");
    badge.hidden = !total;
    badge.textContent = total > 99 ? "99+" : String(total);
    nav.classList.toggle("attn", total > 0);
    const parts = [];
    if (pending) parts.push(tr(`${pending} waiting for your approval`, `${pending} 条待审批`));
    if (review) parts.push(tr(`${review} to review`, `${review} 个待验收`));
    const title = parts.length ? tr(`Studio: ${parts.join(", ")}`, `工作室：${parts.join("，")}`)
      : tr("Studio: a team that plans, assigns and checks work", "工作室：一个替你拆任务、派工、验收的团队");
    nav.title = title;
    badge.setAttribute("aria-label", title);
  }

  function outward(title, body) {
    if (desktop && desktop.attention) desktop.attention();
    if (desktop && desktop.notify) {
      desktop.notify(title, body, "", { ok: false,
        dark: getComputedStyle(document.documentElement).colorScheme === "dark",
        lang: document.documentElement.lang });
    }
  }

  function apply(got) {
    const first = data === null;
    data = got;
    lastRev = String(got.rev);
    const pending = got.approvals || [];
    if (first) {
      for (const a of pending) knownApprovals.add(a.id);
      if (!tab) tab = "feed";
    } else {
      const fresh = pending.filter((a) => !knownApprovals.has(a.id));
      for (const a of pending) knownApprovals.add(a.id);
      for (const a of fresh.slice(-2)) {
        const text = `${(a.tasks || []).length} ${tr("tasks", "个任务")}: `
          + (a.tasks || []).slice(0, 3).map((t) => t.title).join("；");
        toast(tr(`The lead proposes a plan: ${text}`, `总负责人提议计划：${text}`),
          [tr("Review", "去审批"), () => {
            openStudio(); tab = "approvals"; keys.tab = ""; settingsDirty = {}; render();
          }]);
        outward(tr("Studio: a plan waits for your approval", "工作室：有一份计划等你审批"), a.note || text);
      }
    }
    drawBadge();
    if (open) render();
  }

  function render() {
    if (!data || !ui.team) return;
    const panels = { feed: ui.panelFeed, approvals: ui.panelApprovals, monitor: ui.panelMonitor,
      settings: ui.panelSettings, history: ui.panelHistory };
    for (const [id, node] of Object.entries(panels)) {
      node.hidden = id !== tab;
      ui.tabs[id].setAttribute("aria-selected", String(id === tab));
    }
    const n = (data.approvals || []).length;
    ui.tabs.approvals.textContent = n ? tr(`Approvals (${n})`, `审批 (${n})`) : tr("Approvals", "审批");
    drawBar();
    drawTeam();
    drawBoard();
    if (tab === "feed") drawFeed();
    else if (tab === "approvals") drawApprovals();
    else if (tab === "monitor") drawMonitor();
    else if (tab === "settings") {
      drawSettings();
      if (!connections) void loadConnections();
    } else drawHistory();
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
      const got = await api(`/api/studio/state${lastRev ? `?since=${encodeURIComponent(lastRev)}` : ""}`);
      if (got && !got.unchanged) apply(got);
    } catch (err) {
      if (open) drawOffline(err);
    }
    inFlight = false;
    if (kick) { kick = false; schedule(20); } else schedule(open ? 1200 : 6000);
  }

  async function act(payload) {
    try {
      await api("/api/studio/act", payload);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    }
  }

  function openSessionFromPanel(id) {
    closeStudio();
    guard(openSession)(id);
  }

  function openStudio() {
    if (open) return;
    open = true;
    root.hidden = false;
    main.classList.add("stu-open");
    nav.setAttribute("aria-current", "page");
    keys = { tab: keys.tab };
    if (data) render();
    else ui.team.replaceChildren(el("div", "stu-muted", tr("Loading…", "加载中……")));
    pollNow();
    setTimeout(() => { if (open && tab === "feed") ui.feedInput.focus(); }, 40);
  }

  function closeStudio() {
    if (!open) return;
    open = false;
    root.hidden = true;
    main.classList.remove("stu-open");
    nav.removeAttribute("aria-current");
    schedule(6000);
  }

  function init() {
    nav.prepend(icon("columns"));
    build();
    nav.addEventListener("click", () => (open ? closeStudio() : openStudio()));
    document.addEventListener("click", (event) => {
      if (!open) return;
      const t = event.target;
      if (!(t instanceof Element)) return;
      if (root.contains(t) || t.closest("#studio")) return;
      if (t.closest("#side, #drawer")) closeStudio();
    }, true);
    addEventListener("hashchange", () => { if (open) closeStudio(); });
    addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !open || event.defaultPrevented) return;
      if (document.querySelector("dialog[open], .pop")) return;
      event.preventDefault();
      event.stopPropagation();
      closeStudio();
    }, true);
    new MutationObserver(() => { keys = {}; if (open) render(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
    window.freehandStudio = { open: openStudio, close: closeStudio, poll: pollNow };
    schedule(60);
  }

  init();
})();
