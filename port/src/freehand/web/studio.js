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
  // *view* is the main column's tab, *sideTab* the conversation panel's own tab; the panel folds away on the
  // management views (which need the width) and comes back on the board and on Messages/Approvals.
  let keys = {}, sending = false, view = "board", sideTab = "feed", settingsDirty = {}, boardView = "board",
    chatMode = "lead", editOpen = "", teamOpen = true, sideOpen = true, sideFolded = false;
  let connections = null, connectionsLoading = false;
  let railOpen = false, railKey = "", railSubOpen = false, railHost = null;
  const knownApprovals = new Set(), knownAlerts = new Set();
  const knownActivity = new Set(), knownTurns = new Set();
  const ROLE_LABELS = [["supervisor", "Supervisor", "监工"], ["lead", "Lead", "总负责人"],
    ["secretary", "Secretary", "秘书"], ["pm", "Project manager", "项目管理"],
    ["worker", "Worker", "组员"], ["group_lead", "Group lead", "组长"], ["subagent", "Subagent", "子智能体"]];
  const HEALTH = { working: ["working", "正常进行"], ok: ["ok", "正常"], done: ["done", "已完成"],
    needs_user: ["needs you", "需要你"], stuck: ["stuck", "可能卡住"], off_track: ["off track", "跑偏了"],
    error: ["error", "出错"] };
  const healthLabel = (h) => (HEALTH[h] ? tr(...HEALTH[h]) : h || "");
  const SV_MODES = [["readonly", "Read-only", "只读"], ["confirm", "Ask first", "先确认"], ["auto", "Auto", "自动"]];
  const SV_KINDS = { send: ["send a message", "发消息"], interrupt: ["stop a turn", "停止回合"],
    answer: ["answer a question", "回答问题"] };
  const WORKER_STATES = { idle: ["idle", "空闲"], running: ["working", "运行中"], queued: ["queued", "排队"],
    review: ["waiting review", "待验收"], offline: ["offline", "离线"] };
  // Which views live in the main column (a single tab bar) and which in the side panel (the conversation).
  const MAIN_TABS = [["board", "Board", "看板"], ["monitor", "Monitor", "监控"], ["auto", "Autopilot", "自动运行"],
    ["supervisor", "Supervisor", "监工"], ["settings", "Settings", "设置"], ["history", "History", "历史"]];
  const SIDE_TABS = [["feed", "Messages", "消息", "chat"], ["approvals", "Approvals", "审批", "check"]];
  const TASK_STATES = { todo: ["todo", "待办"], doing: ["working", "进行中"], review: ["to review", "待验收"],
    done: ["done", "已完成"] };
  const ACTOR = { lead: ["Lead", "总负责人"], secretary: ["Secretary", "秘书"], user: ["You", "你"],
    studio: ["Studio", "工作室"], supervisor: ["Supervisor", "监工"], pm: ["Project manager", "项目管理"],
    subagent: ["Subagent", "子智能体"], autopilot: ["Autopilot", "自动运行"] };
  const AGENT_STATES = { queued: ["queued", "排队"], running: ["working", "运行中"], done: ["done", "完成"],
    failed: ["failed", "失败"] };
  const PRIORITIES = { high: ["high", "高"], normal: ["normal", "普通"], low: ["low", "低"] };
  const priorityLabel = (p) => (PRIORITIES[p] ? tr(...PRIORITIES[p]) : p || "");
  // Worker turns that did not simply reply (a person stopping a turn is not a problem to announce).
  const TURN_PROBLEMS = {
    error: ["Worker error", "组员出错"],
    max_steps: ["Worker ran out of steps", "组员用完步数"],
    stopped_max_turns: ["Worker ran out of steps", "组员用完步数"],
    context_full: ["Worker ran out of context", "组员上下文已满"],
    stopped_usage_limit: ["Worker hit the usage limit", "组员达到用量上限"],
    stopped_refusal: ["Worker stopped", "组员停止了回合"],
  };
  const turnProblem = (t) => (Object.prototype.hasOwnProperty.call(TURN_PROBLEMS, t.turn_status || "")
    ? TURN_PROBLEMS[t.turn_status] : null);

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
  const modeLabel = (m) => (m ? tr(m[1], m[2]) : "");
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
    // Only what asks for attention stays in the bar; the rest is a tooltip on the roster.
    const chips = el("div", "stu-chips");
    ui.chipConc = el("span", "stu-chip");
    ui.chipReview = el("span", "stu-chip");
    ui.chipAppr = el("span", "stu-chip");
    ui.chipSub = el("span", "stu-chip");
    ui.chipSub.hidden = true;
    ui.chipAuto = el("span", "stu-chip auto");
    ui.chipAuto.hidden = true;
    ui.chipErr = el("span", "stu-chip warn");
    ui.chipErr.hidden = true;
    ui.chipErr.textContent = tr("error", "有错误");
    chips.append(ui.chipConc, ui.chipReview, ui.chipAppr, ui.chipSub, ui.chipAuto, ui.chipErr);
    const tools = el("div", "stu-tools");
    ui.workPanel = button("btn stu-mini stu-work-panel", tr("Work panel", "干活面板"), () => showTab("monitor"),
      tr("See what every role and subagent is doing right now", "查看每个角色和子智能体现在在做什么"));
    ui.refresh = button("icon stu-refresh", "", () => act({ action: "refresh" }),
      tr("Refresh", "刷新"));
    ui.refresh.setAttribute("aria-label", tr("Refresh", "刷新"));
    ui.refresh.append(icon("refresh"));
    ui.stop = button("icon stu-stop danger", "", () => act({ action: "stop_job" }),
      tr("Stop what the lead is doing now", "停止总负责人当前的动作"));
    ui.stop.setAttribute("aria-label", tr("Stop", "停止"));
    ui.stop.append(icon("stop"));
    ui.stop.hidden = true;
    ui.sideToggle = button("icon stu-side-toggle", "", () => toggleSide(),
      tr("Show or hide the conversation panel", "显示或隐藏对话面板"));
    ui.sideToggle.setAttribute("aria-label", tr("Toggle the conversation panel", "切换对话面板"));
    ui.sideToggle.setAttribute("aria-expanded", "true");
    ui.sideToggle.append(icon("panel"));
    const close = button("icon stu-close", "", closeStudio, tr("Close", "关闭"));
    close.setAttribute("aria-label", tr("Close", "关闭"));
    close.append(icon("close"));
    tools.append(ui.workPanel, ui.refresh, ui.stop, ui.sideToggle, close);
    bar.append(title, chips, tools);

    const body = el("div", "stu-body");
    const mainCol = el("section", "stu-main");
    ui.main = mainCol;
    const teamWrap = el("section", "stu-team-wrap");
    const teamHead = el("div", "stu-team-head");
    ui.teamToggle = button("quiet stu-mini stu-team-toggle", "", () => toggleTeam());
    ui.teamToggle.setAttribute("aria-expanded", "true");
    ui.teamSummary = el("div", "stu-muted");
    teamHead.append(ui.teamToggle, ui.teamSummary);
    const team = el("section", "stu-team");
    team.setAttribute("aria-label", tr("Team", "团队"));
    ui.team = team;
    teamWrap.append(teamHead, team);
    const tabs = el("nav", "stu-tabs");
    tabs.setAttribute("role", "tablist");
    tabs.setAttribute("aria-label", tr("Studio views", "工作室视图"));
    ui.tabs = {};
    for (const [id, en, cn] of MAIN_TABS) {
      const b = button("stu-tab", tr(en, cn), () => showTab(id));
      b.dataset.tab = id;
      b.setAttribute("role", "tab");
      ui.tabs[id] = b;
      tabs.append(b);
    }
    // The board's own sub-views are a segmented control in the board's head, so the tab row stays one row of six.
    ui.boardTabs = {};
    ui.boardSeg = el("div", "stu-seg stu-board-tabs stu-board-seg");
    for (const [id, en, cn] of [["board", "Tasks", "任务"], ["worktrees", "Worktrees", "Worktree"],
      ["graph", "Commits", "提交图"]]) {
      const b = button("stu-tab stu-board-tab", tr(en, cn), () => {
        boardView = id;
        keys.board = "";
        if (data) drawBoard();
      });
      b.dataset.board = id;
      b.setAttribute("role", "tab");
      ui.boardTabs[id] = b;
      ui.boardSeg.append(b);
    }
    const views = el("div", "stu-views");
    ui.panelBoard = el("div", "stu-panel");
    ui.panelMonitor = el("div", "stu-panel");
    ui.panelAuto = el("div", "stu-panel");
    ui.panelSupervisor = el("div", "stu-panel");
    ui.panelSettings = el("div", "stu-panel");
    ui.panelHistory = el("div", "stu-panel");
    views.append(ui.panelBoard, ui.panelMonitor, ui.panelAuto, ui.panelSupervisor, ui.panelSettings,
      ui.panelHistory);
    mainCol.append(teamWrap, tabs, views);

    const board = el("section", "stu-board");
    const bh = el("div", "stu-board-head");
    const bl = el("div", "stu-board-title");
    bl.append(el("span", "", tr("Tasks / iteration", "任务 / 迭代工作区")));
    ui.iterName = el("span", "stu-iter");
    ui.counts = el("span", "stu-counts");
    bl.append(ui.iterName, el("span", "stu-spacer"), ui.boardSeg);
    ui.percent = el("span", "stu-percent");
    ui.progress = el("div", "stu-progress");
    ui.progressBar = el("span");
    ui.progress.append(ui.progressBar);
    ui.addTaskBtn = button("btn stu-mini stu-add-task", tr("New task", "新建任务"), () => toggleAddForm(),
      tr("Add a task to this iteration by hand", "手动往当前迭代加一个任务"));
    ui.newIterBtn = button("quiet stu-mini stu-new-iter", tr("New iteration", "新迭代"), () => void startIteration(),
      tr("Archive the completed tasks and start a new iteration", "归档已完成任务，开始新迭代"));
    const sub = el("div", "stu-board-sub");
    sub.append(ui.counts, el("span", "stu-spacer"), ui.addTaskBtn, ui.newIterBtn);
    const prow = el("div", "stu-progress-row");
    prow.append(ui.progress, ui.percent);
    bh.append(bl, sub, prow);
    ui.gitView = el("div", "stu-gitview");
    ui.gitView.hidden = true;
    ui.addForm = el("form", "stu-add-form");
    ui.addForm.hidden = true;
    ui.addTitle = el("input", "stu-input");
    ui.addTitle.type = "text";
    ui.addTitle.placeholder = tr("Task title", "任务标题");
    ui.addTitle.setAttribute("aria-label", ui.addTitle.placeholder);
    ui.addDetail = el("textarea", "stu-input stu-add-detail");
    ui.addDetail.rows = 2;
    ui.addDetail.placeholder = tr("Details: what to do, where, how to verify (optional)",
      "说明：做什么、在哪、怎么验证（可选）");
    ui.addDetail.setAttribute("aria-label", ui.addDetail.placeholder);
    ui.addPriority = el("select", "stu-select stu-add-priority");
    ui.addPriority.setAttribute("aria-label", tr("Priority", "优先级"));
    for (const p of ["normal", "high", "low"]) {
      const o = el("option", "", priorityLabel(p));
      o.value = p;
      ui.addPriority.append(o);
    }
    const addActs = el("div", "stu-field-row");
    addActs.append(ui.addPriority, button("btn ink stu-mini", tr("Add", "添加"), (event) => {
      event.preventDefault();
      void submitAddTask();
    }, tr("Add this task to the queue", "把这个任务加到待办")),
      button("quiet stu-mini", tr("Cancel", "取消"), () => toggleAddForm(false)));
    const addFields = el("div", "stu-add-fields");
    addFields.append(ui.addTitle, ui.addDetail, addActs);
    ui.addForm.append(addFields);
    ui.addForm.addEventListener("submit", (event) => { event.preventDefault(); void submitAddTask(); });
    ui.boardHint = el("div", "stu-hint");
    ui.boardHint.hidden = true;
    ui.boardHint.textContent = tr(
      "No tasks yet. Tell the lead in Messages what you want done (it proposes a plan you approve), "
      + "or add a task by hand.",
      "还没有任务：在右侧「消息」里告诉总负责人你想做什么（它会拆成计划等你批准），或者点「新建任务」手动加一个。");
    ui.colTodo = column("todo", tr("To do", "待办"));
    ui.colDoing = column("doing", tr("In progress", "进行中"));
    ui.colDone = column("done", tr("Done", "已完成"));
    ui.cols = el("div", "stu-cols");
    ui.cols.append(ui.colTodo.root, ui.colDoing.root, ui.colDone.root);
    board.append(bh, ui.boardHint, ui.addForm, ui.cols, ui.gitView);
    ui.panelBoard.append(board);

    const side = el("aside", "stu-side");
    ui.side = side;
    const sideHead = el("div", "stu-side-head");
    const sideTabs = el("nav", "stu-tabs stu-side-tabs");
    sideTabs.setAttribute("role", "tablist");
    sideTabs.setAttribute("aria-label", tr("Conversation and approvals", "对话与审批"));
    ui.sideTabs = {};
    for (const [id, en, cn, glyph] of SIDE_TABS) {
      const b = button("stu-tab", "", () => {
        sideTab = id;
        setSide(true, false);
        keys.tab = "";
        settingsDirty = {};
        if (data) render();
      });
      b.dataset.tab = id;
      b.setAttribute("role", "tab");
      const iconBox = el("span", "stu-tab-icon");
      iconBox.append(icon(glyph));
      b.append(el("span", "stu-tab-label", tr(en, cn)), iconBox);
      b.title = tr(en, cn);
      ui.sideTabs[id] = b;
      sideTabs.append(b);
    }
    sideHead.append(sideTabs);
    const panels = el("div", "stu-panels");
    ui.panelFeed = el("div", "stu-panel");
    ui.panelApprovals = el("div", "stu-panel");
    panels.append(ui.panelFeed, ui.panelApprovals);
    side.append(sideHead, panels, buildComposer());
    body.append(mainCol, side);
    root.append(bar, body);
  }

  // The Studio's presence in the conversation header: a status pill that opens the Studio side panel.
  function buildHeadPill() {
    const tools = document.querySelector(".head-tools");
    if (!tools || ui.headPill) return;
    ui.headPill = button("stu-head-pill", "", () => toggleRail(),
      tr("Show or hide the Studio side panel", "显示或隐藏工作室侧边面板"));
    ui.headPill.setAttribute("aria-controls", "drawer");
    ui.headPill.setAttribute("aria-pressed", "false");
    ui.headIcon = icon("columns");
    ui.headDot = el("span", "stu-dot idle");
    ui.headLabel = el("span", "stu-head-label", tr("Studio", "工作室"));
    ui.headCount = el("span", "stu-head-count", "");
    ui.headBadge = el("span", "stu-head-badge", "");
    ui.headBadge.hidden = true;
    ui.headPill.append(ui.headIcon, ui.headDot, ui.headLabel, ui.headCount, ui.headBadge);
    tools.prepend(ui.headPill);
  }

  function toggleTeam(show) {
    teamOpen = show === undefined ? !teamOpen : Boolean(show);
    ui.team.hidden = !teamOpen;
    ui.teamToggle.setAttribute("aria-expanded", String(teamOpen));
    ui.teamToggle.textContent = teamOpen ? tr("Hide team", "收起团队") : tr("Show team", "展开团队");
  }

  // *show* unfolds the panel; *folded* only narrows it to its two icons (the management views need the width,
  // yet Messages and Approvals stay one click away).
  function setSide(show, folded = false) {
    sideOpen = Boolean(show);
    sideFolded = sideOpen && folded;
    ui.side.hidden = !sideOpen;
    ui.side.classList.toggle("folded", sideFolded);
    ui.sideToggle.setAttribute("aria-expanded", String(sideOpen));
    ui.sideToggle.title = sideOpen ? tr("Hide the conversation panel", "收起对话面板")
      : tr("Show the conversation panel", "展开对话面板");
  }

  function toggleSide() {
    setSide(!sideOpen);
    if (sideOpen && open && data) render();
  }

  // ---- drawing: top bar and team ----------------------------------------------------------------------------- //
  function drawBar() {
    ui.name.textContent = data.name || "";
    const c = data.concurrency || {};
    const limit = c.limit || 0, running = c.running || 0;
    ui.chipConc.textContent = tr(`${running}/${limit} running`, `运行 ${running}/${limit}`);
    ui.chipConc.classList.toggle("full", limit > 0 && running >= limit);
    ui.chipReview.textContent = tr(`to review ${c.review || 0}`, `待验收 ${c.review || 0}`);
    ui.chipReview.classList.toggle("warn", (c.review || 0) > 0);
    ui.chipAppr.textContent = tr(`approvals ${(data.approvals || []).length}`, `待审批 ${(data.approvals || []).length}`);
    ui.chipAppr.classList.toggle("warn", (data.approvals || []).length > 0);
    const subs = data.subagents || [];
    const subActive = subs.filter((x) => x.status === "running" || x.status === "queued").length;
    ui.chipSub.hidden = subActive === 0;
    ui.chipSub.textContent = tr(`subagents ${subActive}`, `子智能体 ${subActive}`);
    const waiting = data.queued || [];
    ui.chipErr.hidden = !(data.last_error || waiting.length);
    ui.chipErr.textContent = data.last_error ? tr("error", "有错误")
      : tr(`queued ${waiting.length}`, `排队 ${waiting.length} 项`);
    ui.chipErr.title = data.last_error || tr(`Waiting jobs: ${waiting.join(", ")}`,
      `排队等待：${waiting.join("、")}`);
    const ap = data.autopilot || {};
    ui.chipAuto.hidden = !ap.enabled;
    if (ap.enabled) {
      ui.chipAuto.textContent = tr("autopilot on", "自动运行中");
      ui.chipAuto.title = ap.idle
        ? tr("Autopilot is idle: waiting for the next upstream check or idea",
          "自动运行空闲：等待下次上游检查或自主目标")
        : tr("Autopilot is working", "自动运行正在工作");
    }
    ui.state.replaceChildren();
    ui.state.classList.toggle("live", Boolean(data.busy));
    if (data.busy) {
      const who = data.busy.auto ? tr("autopilot", "自动运行")
        : data.busy.role === "secretary" ? tr("secretary", "秘书")
          : data.busy.role === "pm" ? tr("project manager", "项目管理") : tr("lead", "总负责人");
      const what = data.busy.kind === "review"
        ? tr(`reviewing ${data.busy.task_id || ""}`, `验收 ${data.busy.task_id || ""}`)
        : data.busy.kind === "brief" ? tr("briefing", "写简报")
          : data.busy.kind === "pm" ? tr("looking after git", "处理 git") : tr("replying", "回复中");
      ui.state.append(el("span", "stu-spin"), document.createTextNode(`${who} ${what}…`));
    } else {
      const lead = data.team.lead || {};
      ui.state.append(document.createTextNode(lead.state === "idle" || !lead.doing
        ? tr("lead idle", "总负责人空闲") : lead.doing));
    }
    ui.stop.hidden = !data.busy;
  }

  function personCard(name, model, text, live, extra = null, cls = "") {
    const card = el("section", `stu-card stu-person ${cls}`.trim());
    card.append(el("span", "stu-dot " + (live ? "running" : "idle")), el("span", "stu-group-name", name));
    if (model) card.append(el("span", "stu-worker-model", model));
    card.append(el("span", "stu-person-line", text));
    if (extra) card.append(extra);
    card.title = text;
    return card;
  }

  const roleName = (role) => {
    const hit = ROLE_LABELS.find((x) => x[0] === role);
    return hit ? tr(hit[1], hit[2]) : role || "";
  };

  function secretaryIdle(mode) {
    if (mode === "chat") return tr("idle · talks when @secretary is mentioned", "空闲 · 待命（群聊 @秘书 时回复）");
    if (mode === "agent") return tr("idle · @secretary in group chat; may add tasks",
      "空闲 · 待命（群聊 @秘书 时回复，可建任务）");
    return tr("idle · minimal: runs when you click Brief", "空闲 · 待命（点「简报」时才运行）");
  }

  function roleElapsed(start, end) {
    if (!start) return "";
    const sec = Math.max(0, Math.round((end || data.now || Date.now() / 1000) - start));
    if (sec < 60) return tr(`${sec}s`, `${sec} 秒`);
    const m = Math.floor(sec / 60);
    if (m < 60) return tr(`${m}m ${sec % 60}s`, `${m} 分 ${sec % 60} 秒`);
    return tr(`${Math.floor(m / 60)}h ${m % 60}m`, `${Math.floor(m / 60)} 小时 ${m % 60} 分`);
  }

  function busyDetail(busy, base) {
    if (!busy) return base || "";
    const bits = [];
    if (base) bits.push(base);
    if (busy.step) bits.push(tr(`step ${busy.step}`, `第 ${busy.step} 步`));
    const tools = busy.tools || [];
    if (tools.length) bits.push(tr(`last tool: ${tools[tools.length - 1]}`, `最近工具：${tools[tools.length - 1]}`));
    if (busy.since) bits.push(tr(`running ${roleElapsed(busy.since)}`, `已运行 ${roleElapsed(busy.since)}`));
    return bits.join(" · ");
  }

  function drawTeam() {
    const t = data.team || {};
    const key = JSON.stringify([t.supervisor, t.lead, t.secretary, t.pm, t.groups, teamOpen, zh() ? 1 : 0]);
    if (key === keys.team) return;
    keys.team = key;
    const workers = t.workers || [];
    const running = workers.filter((w) => w.state === "running").length;
    ui.teamSummary.textContent = tr(
      `${workers.length} workers in ${(t.groups || []).length} groups · ${running} working`
      + ` · secretary ${(t.secretary || {}).mode || "minimal"}`
      + ` · supervisor ${(t.supervisor || {}).mode || "confirm"}`,
      `${(t.groups || []).length} 个工作组共 ${workers.length} 名组员 · ${running} 名运行中`
      + ` · 秘书 ${(t.secretary || {}).mode || "minimal"}`
      + ` · 监工 ${(t.supervisor || {}).mode || "confirm"}`);
    ui.teamToggle.textContent = teamOpen ? tr("Hide team", "收起团队") : tr("Show team", "展开团队");
    ui.team.hidden = !teamOpen;
    ui.teamToggle.setAttribute("aria-expanded", String(teamOpen));
    ui.team.replaceChildren();
    const svc = t.supervisor || {};
    const svCard = el("section", "stu-card stu-person supervisor");
    const svHead = el("div", "stu-card-head");
    svHead.append(el("span", "stu-dot " + (svc.state === "working" ? "running" : "idle")),
      el("span", "stu-group-name", tr("Supervisor", "监工")));
    if (svc.model) svHead.append(el("span", "stu-worker-model", svc.model));
    if ((svc.unread || 0) > 0) {
      svHead.append(el("span", "stu-pill h-warn", tr(`${svc.unread} alerts`, `${svc.unread} 条提醒`)));
    }
    const openSv = () => {
      view = "supervisor";
      setSide(true, true);
      keys.tab = "";
      render();
    };
    svHead.append(button("quiet stu-mini stu-open-sv", tr("Open", "打开"), openSv,
      tr("Open the supervisor's alerts and sessions", "打开监工的提醒与会话")));
    svCard.append(svHead);
    const svMode = (SV_MODES.find((m) => m[0] === (svc.mode || "confirm")) || SV_MODES[1]);
    svCard.append(el("div", "stu-person-line", svc.state === "working"
      ? svc.doing || tr("checking…", "巡检中…")
      : `${tr("idle", "空闲")} · ${tr("mode", "模式")} ${tr(modeLabel(svMode))}`));
    svCard.title = tr("Open the supervisor", "打开监工");
    ui.team.append(svCard);
    const lead = t.lead || {};
    ui.team.append(personCard(tr("Lead", "总负责人"), lead.model || "",
      lead.state === "working" ? busyDetail((data.busy && data.busy.role === "lead") ? data.busy : null,
        lead.doing || tr("working…", "处理中…"))
        : tr("idle · waiting for a message or autopilot goal", "空闲 · 待命（等待消息或自动目标）"),
      lead.state === "working", null, "lead"));
    const sec = t.secretary || {};
    const secBusy = (data.busy && data.busy.role === "secretary") ? data.busy : null;
    ui.team.append(personCard(tr("Secretary", "秘书"), sec.model || "",
      sec.state === "working" ? busyDetail(secBusy, secBusy && secBusy.kind === "brief"
        ? tr("writing a brief…", "正在写简报…") : tr("replying in group chat…", "正在回复群聊…"))
        : secretaryIdle(sec.mode),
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
    const pmBusy = (data.busy && data.busy.role === "pm") ? data.busy : null;
    ui.team.append(personCard(tr("Project management", "项目管理"), pm.model || "",
      pm.state === "working" ? busyDetail(pmBusy, pm.doing || tr("working…", "处理中…"))
        : tr("idle · waits for accepted tasks or Tidy git", "空闲 · 待命（验收通过后收尾或点「收尾 git」）"),
      pm.state === "working",
      button("btn stu-mini stu-pm-run", tr("Tidy git", "收尾 git"), () => act({ action: "pm_run" }),
        tr("Commit and merge finished worker branches, report blockers",
          "提交并合并已完成任务的分支，报告阻塞")), "pm"));
  }

  // ---- drawing: the task board ------------------------------------------------------------------------------- //
  function toggleAddForm(show) {
    const next = show === undefined ? ui.addForm.hidden : Boolean(show);
    ui.addForm.hidden = !next;
    if (next) ui.addTitle.focus();
  }

  async function submitAddTask() {
    const title = ui.addTitle.value.trim();
    if (!title) {
      toast(tr("Give the task a title first.", "先给任务起个标题。"));
      ui.addTitle.focus();
      return;
    }
    try {
      await api("/api/studio/act", { action: "add_task", title, detail: ui.addDetail.value.trim(),
        priority: ui.addPriority.value });
      ui.addTitle.value = "";
      ui.addDetail.value = "";
      ui.addPriority.value = "normal";
      toggleAddForm(false);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    }
  }

  async function startIteration() {
    let ok = false;
    try {
      ok = await confirmDialog(tr("Start a new iteration?", "开始新迭代？"),
        tr("Completed tasks stay in the history; tasks in To do carry over to the new iteration.",
          "已完成的任务留在历史里；待办任务顺延到新迭代。"), tr("Start", "开始"));
    } catch {
      ok = false;
    }
    if (ok) void act({ action: "new_iteration" });
  }

  function drawBoard() {
    const it = data.iteration || {};
    ui.iterName.textContent = it.name || it.id || "";
    const blocked = it.blocked || 0;
    ui.counts.textContent = tr(
      `${it.total || 0} tasks · ${it.todo || 0} to do${blocked ? ` (${blocked} blocked)` : ""}`
      + ` · ${(it.doing || 0) + (it.review || 0)} in progress · ${it.done || 0} done`,
      `共 ${it.total || 0} 个 · 待办 ${it.todo || 0}${blocked ? `（${blocked} 个等待依赖）` : ""}`
      + ` · 进行中 ${(it.doing || 0) + (it.review || 0)} · 完成 ${it.done || 0}`);
    ui.percent.textContent = `${it.percent || 0}%`;
    ui.progressBar.style.width = `${it.percent || 0}%`;
    for (const [id, b] of Object.entries(ui.boardTabs)) {
      b.setAttribute("aria-selected", String(id === boardView));
    }
    const isBoard = boardView === "board";
    const tasks = (data.tasks || []).filter((t) => (t.iteration || it.id) === it.id);
    ui.cols.hidden = !isBoard;
    ui.gitView.hidden = isBoard;
    ui.boardHint.hidden = !isBoard || tasks.length > 0;
    if (!isBoard) {
      ui.addForm.hidden = true;
      const gkey = boardView + "|" + JSON.stringify(data.git || {}) + "|" + (zh() ? 1 : 0);
      if (gkey === keys.git) return;
      keys.git = gkey;
      drawGitView();
      return;
    }
    const todo = tasks.filter((t) => t.status === "todo");
    const doing = [...tasks.filter((t) => t.status === "doing"), ...tasks.filter((t) => t.status === "review")];
    const done = tasks.filter((t) => t.status === "done").reverse();
    ui.colTodo.count.textContent = String(todo.length);
    ui.colDoing.count.textContent = String(doing.length);
    ui.colDone.count.textContent = String(done.length);
    const key = it.id + "|" + editOpen + "|" + JSON.stringify(tasks.map((t) => [t.id, t.status, t.worker,
      t.assignee, t.title, t.detail, t.result, t.review_note, t.session, t.created, t.started, t.finished,
      t.supervisor, (t.subagent_reports || []).length, t.priority, (t.depends_on || []).join(","),
      (t.blocked_by || []).join(","), (t.events || []).length,
      t.events && t.events.length ? t.events[t.events.length - 1].at : 0]));
    if (key === keys.board) return;
    keys.board = key;
    fillColumn(ui.colTodo.list, todo, tr("Nothing queued.", "没有待办任务。"));
    fillColumn(ui.colDoing.list, doing, tr("Nothing in progress.", "没有进行中的任务。"));
    fillColumn(ui.colDone.list, done.slice(0, 30), tr("Nothing done yet.", "还没有完成的任务。"));
  }

  function drawGitView() {
    const g = data.git || {};
    ui.gitView.replaceChildren();
    if (!g.repo) {
      ui.gitView.append(el("div", "stu-hint", tr(
        "The workspace is not a git repository. Workers run in the shared folder; worktrees and the commit graph "
        + "need a git repository as the workspace folder.",
        "工作目录不是 git 仓库：组员在共享目录里工作；Worktree 与提交图需要把 git 仓库设为工作目录。")));
      return;
    }
    if (boardView === "worktrees") {
      const list = el("div", "stu-wt-list");
      for (const w of g.worktrees || []) {
        const card = el("div", "stu-wt-card" + (w.main ? " main" : ""));
        const top = el("div", "stu-wt-top");
        const label = w.main ? tr("main folder", "主目录") : (w.branch || "?");
        top.append(el("span", "stu-pill" + (w.main ? "" : " lead"), label),
          el("span", "stu-wt-head", w.head || ""));
        if (w.worker) top.append(el("span", "stu-pill", w.worker));
        if (w.task_id) top.append(el("span", "stu-pill h-warn", `${w.task_id} ${w.task_title || ""}`));
        card.append(top);
        const bits = [];
        if (w.task_status) bits.push(stateLabel(TASK_STATES, w.task_status));
        const pending = (w.dirty || 0) + (w.untracked || 0);
        bits.push(pending ? tr(`${pending} uncommitted file(s)`, `${pending} 个未提交改动`)
          : tr("clean", "干净"));
        card.append(el("div", "stu-wt-meta", bits.join(" · ")));
        card.append(el("div", "stu-wt-path", w.path || ""));
        const t = w.task_id ? (data.tasks || []).find((x) => x.id === w.task_id) : null;
        if (t && t.session) {
          const acts = el("div", "stu-task-acts");
          acts.append(button("quiet stu-mini", tr("Open session", "打开会话"), () => openSessionFromPanel(t.session)));
          card.append(acts);
        }
        list.append(card);
      }
      if (!(g.worktrees || []).length) list.append(el("div", "stu-muted", tr("No worktrees yet.", "还没有 worktree。")));
      ui.gitView.append(el("div", "stu-muted", tr(`Repository ${g.root} · main branch ${g.branch || "?"}`,
        `仓库 ${g.root} · 主分支 ${g.branch || "?"}`)), list);
      return;
    }
    const list = el("div", "stu-graph");
    for (const c of g.graph || []) {
      const row = el("div", "stu-graph-row");
      row.append(el("span", "stu-graph-hash", c.short || ""));
      const refs = el("span", "stu-graph-refs");
      for (const r of c.refs || []) refs.append(el("span", "stu-graph-ref", r));
      row.append(refs, el("span", "stu-graph-subject", c.subject || ""));
      row.append(el("span", "stu-graph-meta", `${c.author || ""} · ${c.when || ""}`));
      list.append(row);
    }
    if (!(g.graph || []).length) list.append(el("div", "stu-muted", tr("No commits yet.", "还没有提交。")));
    ui.gitView.append(list);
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
    if (t.priority && t.priority !== "normal") {
      top.append(el("span", `stu-pill prio-${t.priority}`, priorityLabel(t.priority)));
    }
    card.append(top);
    const bits = [stateLabel(TASK_STATES, t.status)];
    const who = t.worker || t.assignee;
    if (who) bits.push(tr(`worker ${who}`, `组员 ${who}`));
    if (t.created) bits.push(tr(`created ${ago(t.created)}`, `创建于 ${ago(t.created)}`));
    if (t.started && !t.finished) bits.push(tr(`started ${ago(t.started)}`, `开始于 ${ago(t.started)}`));
    if (t.finished) bits.push(tr(`finished ${ago(t.finished)}`, `完成于 ${ago(t.finished)}`));
    if (t.turn_status && t.turn_status !== "replied" && t.status !== "done") bits.push(t.turn_status);
    card.append(el("div", "stu-task-meta", bits.join(" · ")));
    if ((t.blocked_by || []).length) {
      card.append(el("div", "stu-task-blocked",
        tr(`Blocked by ${t.blocked_by.join(", ")}`, `等待 ${t.blocked_by.join("、")} 完成`)));
    }
    if (t.supervisor && t.supervisor.health) {
      const line = el("div", "stu-task-sup");
      line.append(el("span", `stu-pill h-${t.supervisor.health}${t.supervisor.stale ? " stale" : ""}`,
        `${tr("supervisor: ", "监工：")}${healthLabel(t.supervisor.health)}`));
      if (t.supervisor.summary) line.append(el("span", "stu-task-sup-text", t.supervisor.summary));
      card.append(line);
    }
    if (editOpen === t.id) {
      const form = el("div", "stu-edit-form");
      const ti = el("input", "stu-input");
      ti.type = "text";
      ti.value = t.title || "";
      ti.setAttribute("aria-label", tr("Task title", "任务标题"));
      const de = el("textarea", "stu-input stu-add-detail");
      de.rows = 2;
      de.value = t.detail || "";
      de.setAttribute("aria-label", tr("Task details", "任务说明"));
      const pr = el("select", "stu-select stu-edit-priority");
      pr.setAttribute("aria-label", tr("Priority", "优先级"));
      for (const p of ["normal", "high", "low"]) {
        const o = el("option", "", priorityLabel(p));
        o.value = p;
        pr.append(o);
      }
      pr.value = t.priority || "normal";
      let dep = null;
      if (t.status === "todo") {
        dep = el("input", "stu-input stu-edit-deps");
        dep.type = "text";
        dep.value = (t.depends_on || []).join(", ");
        dep.placeholder = tr("Depends on: task ids, e.g. T1, T2", "依赖的任务编号，例如 T1, T2");
        dep.setAttribute("aria-label", dep.placeholder);
      }
      const row = el("div", "stu-field-row");
      row.append(button("btn ink stu-mini", tr("Save", "保存"), () => {
        editOpen = "";
        const payload = { action: "edit_task", task_id: t.id, title: ti.value, detail: de.value,
          priority: pr.value };
        if (dep) payload.depends_on = dep.value.split(/[,\s]+/).filter(Boolean);
        act(payload);
      }), button("quiet stu-mini", tr("Cancel", "取消"), () => {
        editOpen = "";
        keys.board = "";
        drawBoard();
      }));
      form.append(ti, de, pr);
      if (dep) form.append(dep);
      form.append(row);
      card.append(form);
    } else if (t.detail) {
      card.append(el("div", "stu-task-detail", t.detail));
    }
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
    for (const rep of t.subagent_reports || []) {
      const det = el("details", "stu-task-result");
      det.append(el("summary", "", `${tr("subagent", "子智能体")} ${rep.id}: ${rep.goal || ""}`.slice(0, 90)));
      det.append(el("div", "stu-task-result-text", rep.report || ""));
      card.append(det);
    }
    if ((t.events || []).length) {
      const ev = el("details", "stu-task-result stu-task-events");
      ev.append(el("summary", "", tr(`History (${t.events.length})`, `历史（${t.events.length}）`)));
      const box = el("div", "stu-task-result-text");
      for (const e of t.events) {
        box.append(el("div", "stu-task-event", `${clock(e.at)} · ${e.text || ""}`));
      }
      ev.append(box);
      card.append(ev);
    }
    // One primary action per status stays visible; everything rarer waits behind "More".
    const acts = el("div", "stu-task-acts");
    const more = el("details", "stu-more");
    const moreItems = [];
    if (t.session) {
      acts.append(button("quiet", tr("Open session", "打开会话"), () => openSessionFromPanel(t.session),
        tr("Open this worker's session", "打开这个组员的会话")));
    }
    if (t.status === "todo") {
      const who = el("select", "stu-select stu-assign");
      who.setAttribute("aria-label", tr("Assign this task", "指派这个任务的组员"));
      const auto = el("option", "", tr("any worker", "自动分配"));
      auto.value = "";
      who.append(auto);
      for (const w of (data.team && data.team.workers) || []) {
        const o = el("option", "", w.id);
        o.value = w.id;
        who.append(o);
      }
      who.value = t.assignee || "";
      who.addEventListener("change", () => act({ action: "assign", task_id: t.id, worker_id: who.value }));
      acts.append(who);
      moreItems.push([tr("Mark done", "标记完成"), () => act({ action: "done_task", task_id: t.id }),
        tr("Mark this task done by hand", "手动把这个任务标记完成")]);
    }
    if (t.status === "doing") {
      acts.append(button("quiet", tr("Stop", "停止"), () => act({ action: "stop_task", task_id: t.id }),
        tr("Stop the worker's turn", "停止组员正在跑的回合")));
    }
    if (t.status === "review") {
      acts.append(button("quiet", tr("Review again", "再验收"), () => act({ action: "review_task", task_id: t.id }),
        tr("Ask the lead to review this task again", "让总负责人重新验收这个任务")));
    }
    if (t.status !== "todo") {
      moreItems.push([tr("Back to queue", "放回待办"), () => act({ action: "retry_task", task_id: t.id }),
        tr("Put this task back to the queue", "把这个任务放回待办")]);
    }
    moreItems.push([tr("Edit", "编辑"), () => {
      editOpen = editOpen === t.id ? "" : t.id;
      keys.board = "";
      drawBoard();
    }, tr("Edit the title and details", "修改标题和说明")]);
    if (t.status === "todo" || t.status === "done") {
      moreItems.push([tr("Delete", "删除"), () => void deleteTask(t), tr("Remove this task", "删除这个任务"),
        true]);
    }
    if (moreItems.length) {
      const sum = el("summary", "stu-more-sum");
      sum.setAttribute("aria-label", tr("More actions", "更多操作"));
      sum.title = tr("More actions", "更多操作");
      sum.append(icon("more"));
      const menu = el("div", "stu-more-menu");
      for (const [label, fn, title, danger] of moreItems) {
        const b = button("quiet" + (danger ? " danger" : ""), label, () => {
          more.open = false;
          fn();
        }, title);
        menu.append(b);
      }
      more.append(sum, menu);
      more.addEventListener("toggle", () => {
        if (!more.open) return;
        for (const other of root.querySelectorAll("details.stu-more[open]")) {
          if (other !== more) other.open = false;
        }
        // near the foot of the board the menu would be cut off: open it upward instead
        const box = menu.getBoundingClientRect();
        const room = ui.main ? ui.main.getBoundingClientRect().bottom : innerHeight;
        more.classList.toggle("up", box.bottom > room - 8);
      });
      acts.append(more);
    }
    card.append(acts);
    return card;
  }

  async function deleteTask(t) {
    let ok = false;
    try {
      ok = await confirmDialog(tr("Delete this task?", "删除这个任务？"),
        tr(`“${t.title || t.id}” will be removed from the board.`, `“${t.title || t.id}” 会从看板上移除。`),
        tr("Delete", "删除"), { danger: true });
    } catch {
      ok = false;
    }
    if (ok) void act({ action: "delete_task", task_id: t.id });
  }

  // ---- side panel: the supervisor (monitoring, alerts, its own conversation) --------------------------------- //
  async function svAct(payload) {
    try {
      await api("/api/supervisor/act", payload);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    }
  }

  async function svChat() {
    const input = ui.svInput;
    const text = input.value.trim();
    if (!text || sending) return;
    sending = true;
    ui.svSend.disabled = true;
    try {
      await api("/api/supervisor/chat", { text });
      input.value = "";
      grow(input);
      pollNow();
    } catch (err) {
      toast(err.message || String(err));
    } finally {
      sending = false;
      ui.svSend.disabled = false;
    }
  }

  function ensureSupervisor() {
    if (ui.svRoot) return;
    const p = ui.panelSupervisor;
    ui.svRoot = el("div", "stu-sv");
    const head = el("div", "stu-sv-head");
    ui.svState = el("div", "stu-sv-state");
    ui.svRun = button("btn stu-mini", tr("Check now", "立即巡检"), () => svAct({ action: "run" }),
      tr("Assess the sessions now", "马上评估一遍所有会话"));
    ui.svStop = button("btn stu-mini danger", tr("Stop", "停止"), () => svAct({ action: "stop" }));
    ui.svStop.hidden = true;
    head.append(ui.svState, ui.svRun, ui.svStop);
    const controls = el("div", "stu-sv-controls");
    const autoLabel = el("label", "stu-toggle");
    ui.svAuto = el("input");
    ui.svAuto.type = "checkbox";
    ui.svAuto.addEventListener("change", () => svAct({ action: "prefs", auto: ui.svAuto.checked }));
    autoLabel.append(ui.svAuto, el("span", "", tr("Auto checks", "自动巡检")));
    ui.svInterval = el("select", "stu-select stu-effort");
    ui.svInterval.setAttribute("aria-label", tr("Check interval", "巡检间隔"));
    for (const n of [15, 30, 60, 120, 300]) {
      const o = el("option", "", tr(`${n}s`, `${n} 秒`));
      o.value = String(n);
      ui.svInterval.append(o);
    }
    ui.svInterval.addEventListener("change", () => svAct({ action: "prefs", interval_s: Number(ui.svInterval.value) }));
    ui.svMode = el("div", "stu-seg");
    ui.svMode.setAttribute("aria-label", "Supervisor permission mode");
    for (const [value, en, cn] of SV_MODES) {
      const b = button("", tr(en, cn), () => svAct({ action: "modes", mode: value }));
      b.dataset.mode = value;
      b.title = tr(`Permission mode: ${en}`, `权限模式：${cn}`);
      ui.svMode.append(b);
    }
    controls.append(autoLabel, ui.svInterval, ui.svMode);
    ui.svNote = el("div", "stu-muted");
    ui.svNote.hidden = true;
    const alertsSec = el("section", "stu-sv-sec");
    alertsSec.append(el("h3", "stu-sec-head", tr("Alerts", "提醒")), ui.svAlerts = el("div", "stu-sv-list"));
    const sessSec = el("section", "stu-sv-sec");
    sessSec.append(el("h3", "stu-sec-head", tr("Sessions the supervisor watches", "监工关注的会话")),
      ui.svSessions = el("div", "stu-sv-list"));
    const chatSec = el("section", "stu-sv-sec");
    chatSec.append(el("h3", "stu-sec-head", tr("Talk to the supervisor", "与监工的对话")),
      ui.svChat = el("div", "stu-sv-chat"));
    const form = el("form", "stu-sv-form");
    ui.svInput = el("textarea", "stu-input stu-sv-input");
    ui.svInput.rows = 2;
    ui.svInput.placeholder = tr("Tell the supervisor what to watch… (Enter sends)", "告诉监工要盯什么……（Enter 发送）");
    ui.svInput.setAttribute("aria-label", ui.svInput.placeholder);
    ui.svInput.addEventListener("input", () => grow(ui.svInput));
    ui.svInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        form.requestSubmit();
      }
    });
    ui.svSend = el("button", "round");
    ui.svSend.type = "submit";
    ui.svSend.title = tr("Send", "发送");
    ui.svSend.setAttribute("aria-label", ui.svSend.title);
    ui.svSend.append(icon("send"));
    form.append(ui.svInput, ui.svSend);
    form.addEventListener("submit", (event) => { event.preventDefault(); void svChat(); });
    chatSec.append(form);
    ui.svRoot.append(head, controls, ui.svNote, alertsSec, sessSec, chatSec);
    p.append(ui.svRoot);
  }

  function drawSupervisor() {
    const sv = data.supervisor || {};
    const prefs = sv.prefs || {};
    ensureSupervisor();
    const key = JSON.stringify([sv.busy, sv.model, prefs, sv.alerts, sv.sessions, sv.chat, sv.unread,
      sv.budget_blocked, zh() ? 1 : 0]);
    if (key === keys.sv) return;
    keys.sv = key;
    ui.svState.replaceChildren();
    ui.svState.classList.toggle("live", Boolean(sv.busy));
    ui.svState.append(el("span", "stu-dot " + (sv.busy ? "running" : "idle")));
    const text = el("span", "");
    const head = `${tr("Supervisor", "监工")}${sv.model ? ` · ${sv.model}` : ""}`;
    if (sv.busy) {
      const what = sv.busy.kind === "chat" ? tr("replying…", "回复中…")
        : tr(`checking (${sv.busy.reason || ""}), step ${sv.busy.step || 1}…`,
          `巡检（${sv.busy.reason || ""}）第 ${sv.busy.step || 1} 步…`);
      text.textContent = `${head} · ${what}`;
    } else {
      text.textContent = `${head} · ${tr("idle", "空闲")}`;
    }
    ui.svState.append(text);
    ui.svStop.hidden = !sv.busy;
    ui.svRun.disabled = Boolean(sv.busy);
    ui.svAuto.checked = Boolean(prefs.auto);
    const secs = Math.round(Number(prefs.interval_s) || 30);
    if (![...ui.svInterval.options].some((o) => Number(o.value) === secs)) {
      const o = el("option", "", tr(`${secs}s`, `${secs} 秒`));
      o.value = String(secs);
      ui.svInterval.append(o);
    }
    ui.svInterval.value = String(secs);
    ui.svInterval.disabled = !prefs.auto;
    for (const b of ui.svMode.querySelectorAll("button")) {
      b.setAttribute("aria-pressed", String(b.dataset.mode === (prefs.mode || "confirm")));
    }
    if (sv.budget_blocked) {
      ui.svNote.hidden = false;
      ui.svNote.textContent = tr(
        "Daily budget reached: automatic checks pause until tomorrow (manual checks still run).",
        "今日预算已用完：自动巡检暂停（手动仍可用）。");
    } else if (prefs.dnd) {
      ui.svNote.hidden = false;
      ui.svNote.textContent = tr("Do not disturb: notifications are silent.", "勿扰中：不弹通知。");
    } else {
      ui.svNote.hidden = true;
    }
    drawSvAlerts(sv);
    drawSvSessions(sv);
    drawSvChat(sv);
  }

  function drawSvAlerts(sv) {
    const now = data.now || Date.now() / 1000;
    const alerts = [...(sv.alerts || [])].reverse();
    const akey = JSON.stringify(alerts.map((a) => [a.id, a.read, Math.round((a.snoozed_until || 0) / 60)]));
    if (akey === keys.svAlerts) return;
    keys.svAlerts = akey;
    ui.svAlerts.replaceChildren();
    if (!alerts.length) {
      ui.svAlerts.append(el("div", "stu-muted", tr("No alerts.", "没有提醒。")));
      return;
    }
    const shown = alerts.filter((a) => !a.read && !((a.snoozed_until || 0) > now))
      .concat(alerts.filter((a) => a.read || (a.snoozed_until || 0) > now)).slice(0, 8);
    for (const a of shown) {
      const snoozed = !a.read && (a.snoozed_until || 0) > now;
      const cls = `stu-sv-alert ${a.urgency || "attention"}${a.read ? " read" : ""}`;
      const row = el("div", snoozed ? `${cls} snoozed` : cls);
      const box = el("div", "stu-sv-alert-main");
      box.append(el("div", "stu-sv-alert-text", a.text));
      const bits = [];
      if (snoozed) {
        const mins = Math.max(1, Math.round((a.snoozed_until - now) / 60));
        bits.push(tr(`snoozed · back in ${mins}m`, `已稍后 · ${mins} 分钟后提醒`));
      } else if (a.urgency === "urgent") bits.push(tr("urgent", "紧急"));
      else if (a.urgency === "attention") bits.push(tr("needs a look", "需关注"));
      if (a.at) bits.push(ago(a.at));
      const s = a.session_id ? (sv.sessions || []).find((x) => x.id === a.session_id) : null;
      if (s) bits.push(s.task ? `${s.task.id} · ${s.title || s.id}` : (s.title || s.id));
      box.append(el("div", "stu-sv-alert-meta", bits.join(" · ")));
      row.append(box);
      const acts = el("div", "stu-sv-alert-acts");
      if (a.session_id) {
        acts.append(button("quiet stu-mini", tr("Open", "打开"), () => {
          svAct({ action: "ack", id: a.id });
          openSessionFromPanel(a.session_id);
        }));
      }
      if (!a.read && !snoozed) {
        acts.append(button("quiet stu-mini", tr("Snooze", "稍后"),
          () => svAct({ action: "snooze", id: a.id, minutes: 15 })));
      }
      if (!a.read) {
        acts.append(button("quiet stu-mini", tr("Dismiss", "知道了"), () => svAct({ action: "ack", id: a.id })));
      }
      row.append(acts);
      ui.svAlerts.append(row);
    }
  }

  function drawSvSessions(sv) {
    const list = (sv.sessions || []).filter((s) => !s.archived).slice(0, 10);
    const skey = JSON.stringify(list.map((s) => [s.id, s.busy, s.status, s.health, s.health_summary,
      s.health_stale, s.watched, (s.questions || []).length, s.task && s.task.id, s.task && s.task.status,
      s.title, Math.round((s.cost || 0) * 100), s.doing && s.doing.text, s.since]));
    if (skey === keys.svSessions) return;
    keys.svSessions = skey;
    ui.svSessions.replaceChildren();
    if (!list.length) {
      ui.svSessions.append(el("div", "stu-muted", tr("No sessions yet.", "还没有会话。")));
      return;
    }
    for (const s of list) {
      const row = el("div", "stu-sv-session" + (s.busy ? " busy" : ""));
      const top = el("div", "stu-sv-session-top");
      const dot = el("span", "stu-dot " + (s.busy ? "running" : s.health === "error" ? "offline"
        : (s.questions || []).length ? "queued" : "idle"));
      top.append(dot, button("stu-sv-session-name", s.title || tr("Untitled", "未命名"),
        () => openSessionFromPanel(s.id), s.title || s.id));
      if (s.task) top.append(el("span", "stu-pill lead", s.task.id));
      if (s.health) {
        top.append(el("span", `stu-pill h-${s.health}${s.health_stale ? " stale" : ""}`, healthLabel(s.health)));
      }
      if (s.watched) top.append(el("span", "stu-pill watch", tr("watched", "盯紧中")));
      row.append(top);
      const bits = [];
      if (s.busy) {
        const mins = Math.max(1, Math.round(((data.now || 0) - (s.since || data.now || 0)) / 60));
        bits.push(tr(`working ${mins}m`, `运行中 ${mins} 分钟`));
        if (s.doing && s.doing.text) bits.push(String(s.doing.text).slice(0, 60));
      } else {
        bits.push(s.status || tr("idle", "空闲"));
      }
      if (s.task) bits.push(`${s.task.id} ${s.task.title}`);
      if ((s.questions || []).length) {
        bits.push(tr(`${s.questions.length} question(s) waiting`, `${s.questions.length} 个待答问题`));
      }
      row.append(el("div", "stu-sv-session-meta", bits.join(" · ")));
      if (s.health_summary) {
        const line = el("div", "stu-sv-session-sum");
        line.append(el("span", "", `${tr("Supervisor: ", "监工：")}${s.health_summary}`));
        line.append(el("span", "stu-ago", ` · ${ago(s.health_at)}${s.health_stale ? tr(" · stale", " · 已过期") : ""}`));
        row.append(line);
      }
      const acts = el("div", "stu-sv-session-acts");
      acts.append(button("quiet stu-mini", tr("Look now", "看一眼"),
        () => svAct({ action: "look", session_id: s.id })));
      if (s.watched) {
        acts.append(button("quiet stu-mini", tr("Unwatch", "取消盯紧"),
          () => svAct({ action: "unwatch", session_id: s.id })));
      } else {
        acts.append(button("quiet stu-mini", tr("Watch", "盯紧"),
          () => svAct({ action: "watch", session_id: s.id })));
      }
      if (s.busy) {
        acts.append(button("quiet stu-mini", tr("Stop", "停止"),
          () => svAct({ action: "interrupt", session_id: s.id })));
      }
      row.append(acts);
      ui.svSessions.append(row);
    }
  }

  function drawSvChat(sv) {
    const chat = (sv.chat || []).filter((m) => !(m.role === "note" && m.kind === "assess"));
    const last = chat[chat.length - 1];
    const busy = sv.busy && sv.busy.kind === "chat" ? `chat:${sv.busy.step || 0}` : "";
    const ckey = `${chat.length}:${last ? last.id : ""}:${zh() ? 1 : 0}:${busy}`;
    if (ckey === keys.svChat) return;
    keys.svChat = ckey;
    ui.svChat.replaceChildren();
    for (const m of chat) {
      if (m.role === "user") ui.svChat.append(el("div", "stu-sv-msg user", m.text));
      else if (m.role === "assistant") ui.svChat.append(el("div", "stu-sv-msg assistant", m.text));
      else ui.svChat.append(el("div", "stu-sv-note", m.text));
    }
    if (busy) {
      const row = el("div", "stu-typing");
      row.append(el("span", "stu-spin"), el("span", "", tr("the supervisor is thinking…", "监工正在思考…")));
      ui.svChat.append(row);
    }
    if (!chat.length && !busy) {
      ui.svChat.append(el("div", "stu-muted", tr(
        "Tell the supervisor what to watch, e.g. “tell me if the session fixing the login bug is stuck for 5 minutes”.",
        "告诉监工要盯什么，比如「盯着修登录 bug 那个会话，卡住超过 5 分钟就告诉我」")));
    }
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
    if (open && view === "settings" && data) {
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

  function monitorRow(name, text, model, live) {
    const card = el("div", "stu-mon-card");
    const top = el("div", "stu-mon-top");
    top.append(el("span", "stu-dot " + (live ? "running" : "idle")), el("span", "stu-mon-name", name));
    if (model) top.append(el("span", "stu-mon-sub", model));
    card.append(top, el("div", "stu-mon-text", text));
    return card;
  }

  function drawMonitor() {
    const key = JSON.stringify([data.team.supervisor, data.team.lead, data.team.secretary, data.team.pm,
      data.team.workers, data.subagents, data.busy, data.queued, Math.floor((data.now || 0) / 5)]);
    if (key === keys.monitor) return;
    keys.monitor = key;
    const p = ui.panelMonitor;
    p.replaceChildren();
    p.append(el("h3", "stu-sec-head", tr("Live work panel (read-only)", "实时干活面板（只读）")));
    const busy = data.busy || null;
    const queued = data.queued || [];
    const headBits = [busy
      ? tr(`Running: ${roleName(busy.role)} · ${busyDetail(busy, "")}`,
        `正在运行：${roleName(busy.role)} · ${busyDetail(busy, "")}`)
      : tr("No role is running a model turn right now.", "当前没有角色在运行模型回合。")];
    if (queued.length) headBits.push(tr(`Queued jobs: ${queued.join(", ")}`, `排队任务：${queued.join(", ")}`));
    p.append(el("div", "stu-mon-summary", headBits.join(" · ")));
    const svc = data.team.supervisor || {};
    const lead = data.team.lead || {};
    const sec = data.team.secretary || {};
    const pm = data.team.pm || {};
    const leadBusy = (busy && busy.role === "lead") ? busy : null;
    const secBusy = (busy && busy.role === "secretary") ? busy : null;
    const pmBusy = (busy && busy.role === "pm") ? busy : null;
    const top = el("div", "stu-mon-list");
    top.append(
      monitorRow(tr("Supervisor", "监工"), svc.state === "working"
        ? svc.doing || tr("checking…", "巡检中…")
        : tr("standby · waits for the next periodic check or event", "待命 · 等待下次定时巡检或事件"),
        svc.model || "", svc.state === "working"),
      monitorRow(tr("Lead", "总负责人"), lead.state === "working"
        ? busyDetail(leadBusy, lead.doing || tr("working…", "处理中…"))
        : tr("standby · waits for a message, review or autopilot goal", "待命 · 等待消息、验收或自动运行目标"),
        lead.model || "", lead.state === "working"),
      monitorRow(tr("Secretary", "秘书"), sec.state === "working"
        ? busyDetail(secBusy, secBusy && secBusy.kind === "brief"
          ? tr("writing a brief…", "正在写简报…") : tr("replying in group chat…", "正在回复群聊…"))
        : secretaryIdle(sec.mode),
        sec.model || "", sec.state === "working"),
      monitorRow(tr("Project management", "项目管理"), pm.state === "working"
        ? busyDetail(pmBusy, pm.doing || tr("looking after git…", "处理 git…"))
        : tr("standby · waits for accepted tasks or Tidy git", "待命 · 验收通过后收尾或点「收尾 git」"),
        pm.model || "", pm.state === "working"));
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
      let summary = bits.join(" · ");
      if (!summary && (w.state || "idle") === "idle") {
        summary = tr("standby · waiting for a todo task to be dispatched", "待命 · 等待待办任务派工");
      }
      card.append(head, el("div", "stu-mon-text", summary || tr("nothing running", "没有在跑的任务")));
      const acts = el("div", "stu-mon-acts");
      if (w.session) {
        acts.append(button("quiet", tr("Open session", "打开会话"), () => openSessionFromPanel(w.session)));
      }
      if (!w.task) {
        acts.append(button("quiet stu-reset-worker", tr("New session", "新会话"),
          () => act({ action: "reset_worker", worker_id: w.id }),
          tr("Start this worker's next task in a fresh session (applies the current model strategy)",
            "让这个组员的下次任务使用新会话（应用当前模型策略）")));
      }
      if (acts.childNodes.length) card.append(acts);
      list.append(card);
    }
    if (!(data.team.workers || []).length) list.append(el("div", "stu-muted", tr("No workers.", "没有组员。")));
    p.append(list);
    p.append(el("h3", "stu-sec-head stu-gap", tr("Subagents", "子智能体")));
    const subs = [...(data.subagents || [])].reverse().slice(0, 12);
    const slist = el("div", "stu-mon-list");
    if (!subs.length) {
      slist.append(el("div", "stu-muted", tr("None yet: the lead can spawn one to investigate read-only.",
        "还没有：总负责人可以派出子智能体做只读调查。")));
    }
    for (const sub of subs) {
      const dot = sub.status === "running" ? "running" : sub.status === "done" ? "review"
        : sub.status === "failed" ? "offline" : "queued";
      const card = el("div", "stu-mon-card");
      const top = el("div", "stu-mon-top");
      top.append(el("span", "stu-dot " + dot), el("span", "stu-mon-name", sub.id),
        el("span", "stu-pill", stateLabel(AGENT_STATES, sub.status)));
      if (sub.task_id) top.append(el("span", "stu-pill h-warn", sub.task_id));
      const meta = [];
      if (sub.status === "running") {
        meta.push(tr("read-only investigation", "只读调查中"));
        if (sub.step) meta.push(tr(`step ${sub.step}`, `第 ${sub.step} 步`));
        const tools = sub.tools || [];
        if (tools.length) {
          meta.push(tr(`tools: ${tools.slice(-4).join(" → ")}`, `最近工具：${tools.slice(-4).join(" → ")}`));
        }
        if (sub.started) meta.push(tr(`running ${roleElapsed(sub.started)}`, `已运行 ${roleElapsed(sub.started)}`));
      } else if (sub.status === "queued") {
        if (sub.at) meta.push(tr(`queued ${roleElapsed(sub.at)}`, `已排队 ${roleElapsed(sub.at)}`));
      } else if (sub.started && sub.finished) {
        meta.push(tr(`took ${roleElapsed(sub.started, sub.finished)}`,
          `用时 ${roleElapsed(sub.started, sub.finished)}`));
        if (sub.step) meta.push(tr(`${sub.step} steps`, `${sub.step} 步`));
      }
      if (meta.length) top.append(el("span", "stu-mon-sub", meta.join(" · ")));
      card.append(top, el("div", "stu-mon-text", sub.goal || ""));
      if (sub.report === "(no report)") {
        card.append(el("div", "stu-mon-warn", tr("No report: the subagent did not call finish(report).",
          "没有报告：子智能体没有调用 finish(report)。")));
      } else if (sub.report) {
        const det = el("details", "stu-sub-details");
        if (sub === subs[0]) det.open = true;
        det.append(el("summary", "", tr(`report (${sub.report.length} chars)`, `查看报告（${sub.report.length} 字）`)),
          el("div", "stu-sub-report", sub.report));
        card.append(det);
      }
      slist.append(card);
    }
    p.append(slist);
  }

  // ---- side panel: autopilot (upstream watch, self iteration, unattended behaviour) -------------------------- //
  function drawAutopilot() {
    const ap = data.autopilot || {};
    const key = JSON.stringify([ap, zh() ? 1 : 0]);
    if (key === keys.autopilot) return;
    keys.autopilot = key;
    const p = ui.panelAuto;
    p.replaceChildren();
    const grid = el("div", "stu-auto-grid");
    p.append(grid);
    const status = card("");
    const head = el("div", "stu-auto-head");
    const onLabel = el("label", "stu-toggle stu-auto-on");
    const onBox = el("input");
    onBox.type = "checkbox";
    onBox.checked = Boolean(ap.enabled);
    onBox.addEventListener("change", () => act({ action: "prefs", autopilot: { enabled: onBox.checked } }));
    onLabel.append(onBox, el("span", "", tr("Autopilot", "自动运行")));
    const pill = el("span", `stu-pill ${ap.enabled ? (ap.idle ? "lead" : "h-warn") : ""}`,
      ap.enabled ? (ap.idle ? tr("idle · watching", "空闲 · 待命") : tr("working", "运行中"))
        : tr("off", "已关闭"));
    head.append(onLabel, pill);
    status.append(head);
    const goalsCap = ap.goals_per_day ? `/${ap.goals_per_day}` : tr("/∞", "/不限");
    const tasksCap = ap.tasks_per_day ? `/${ap.tasks_per_day}` : tr("/∞", "/不限");
    status.append(el("div", "stu-usage", tr(
      `Today: ${ap.goals_today || 0}${goalsCap} goals · ${ap.tasks_today || 0}${tasksCap} tasks`,
      `今日：${ap.goals_today || 0}${goalsCap} 个目标 · ${ap.tasks_today || 0}${tasksCap} 个任务`)));
    if (ap.last_result) {
      status.append(el("div", "stu-auto-last" + (ap.last_result_kind === "error" ? " error" : ""),
        `${ap.last_result_at ? `${clock(ap.last_result_at)} · ` : ""}${ap.last_result}`));
    } else {
      status.append(el("div", "stu-muted", tr("No Autopilot activity yet.", "自动运行还没有动作。")));
    }
    status.append(el("div", "stu-muted", tr(
      "Autopilot works locally (branches, commits, merges) and never pushes or deploys.",
      "自动运行只在本地工作（分支、提交、合并），不会推送远端或部署到本机。")));
    grid.append(status);

    const until = (ts) => {
      if (!ts) return tr("not checked yet", "尚未检查");
      const left = Math.round((ts - (data.now || Date.now() / 1000)) / 60);
      return left <= 0 ? tr("soon", "即将") : tr(`in ${left}m`, `${left} 分钟后`);
    };
    const textInput = (value, aria, onCommit) => {
      const i = el("input", "stu-input");
      i.type = "text";
      i.value = value || "";
      i.setAttribute("aria-label", aria);
      i.addEventListener("change", () => onCommit(i.value));
      return i;
    };
    const up = card(tr("Upstream watch", "上游监听"));
    const upLabel = el("label", "stu-toggle");
    const upBox = el("input");
    upBox.type = "checkbox";
    upBox.checked = ap.upstream_enabled !== false;
    upBox.addEventListener("change", () => act({ action: "prefs", autopilot: { upstream_enabled: upBox.checked } }));
    upLabel.append(upBox, el("span", "", tr("Watch upstream for new commits", "监听上游新提交")));
    up.append(field(tr("Upstream", "上游"), upLabel, tr(
      "When the upstream branch moves past the local sync baseline, the lead plans the port and the team runs it.",
      "上游分支超过本地同步基线时，总负责人会拆解移植计划，团队自动执行。")));
    const urlRow = el("div", "stu-field-row");
    urlRow.append(textInput(ap.upstream_url, tr("Upstream repository URL", "上游仓库地址"),
      (v) => act({ action: "prefs", autopilot: { upstream_url: v } })));
    up.append(field(tr("Repository", "仓库地址"), urlRow));
    const brRow = el("div", "stu-field-row");
    brRow.append(textInput(ap.upstream_branch || "main", tr("Upstream branch", "上游分支"),
      (v) => act({ action: "prefs", autopilot: { upstream_branch: v } })));
    up.append(field(tr("Branch", "分支"), brRow));
    const pxRow = el("div", "stu-field-row");
    pxRow.append(textInput(ap.upstream_proxy, tr("Proxy for git (e.g. http://127.0.0.1:7897)",
      "git 代理（例如 http://127.0.0.1:7897）"),
      (v) => act({ action: "prefs", autopilot: { upstream_proxy: v } })));
    up.append(field(tr("Proxy", "代理"), pxRow, tr(
      "Needed when GitHub is reachable only through a local proxy; empty = git's own setting.",
      "只有通过本机代理才能访问 GitHub 时需要；留空 = 使用 git 自己的配置。")));
    const upRow = el("div", "stu-field-row");
    const upInt = el("select", "stu-select stu-effort");
    upInt.setAttribute("aria-label", tr("Upstream check interval", "上游检查间隔"));
    for (const n of [5, 15, 30, 60, 120, 240, 480]) {
      const o = el("option", "", tr(`${n} min`, `${n} 分钟`));
      o.value = String(n);
      upInt.append(o);
    }
    const curUp = Math.round(Number(ap.upstream_interval_min) || 30);
    if (![...upInt.options].some((o) => Number(o.value) === curUp)) {
      const o = el("option", "", tr(`${curUp} min`, `${curUp} 分钟`));
      o.value = String(curUp);
      upInt.append(o);
    }
    upInt.value = String(curUp);
    upInt.addEventListener("change", () =>
      act({ action: "prefs", autopilot: { upstream_interval_min: Number(upInt.value) } }));
    upRow.append(upInt, button("btn stu-mini stu-auto-check", tr("Check now", "立即检查"),
      () => act({ action: "autopilot_check" })));
    up.append(field(tr("Check every", "检查间隔"), upRow));
    const upBits = [];
    if (ap.upstream_head) upBits.push(tr(`upstream ${String(ap.upstream_head).slice(0, 10)}`,
      `上游 ${String(ap.upstream_head).slice(0, 10)}`));
    if (ap.upstream_baseline) upBits.push(tr(`baseline ${String(ap.upstream_baseline).slice(0, 10)}`,
      `基线 ${String(ap.upstream_baseline).slice(0, 10)}`));
    if (ap.upstream_checked_at) upBits.push(tr(`checked ${ago(ap.upstream_checked_at)}`,
      `上次检查 ${ago(ap.upstream_checked_at)}`));
    if (ap.upstream_new) upBits.push(tr("new commits found", "发现新提交"));
    upBits.push(tr(`next check ${until(ap.next_upstream_at)}`, `下次检查 ${until(ap.next_upstream_at)}`));
    if (ap.upstream_error) upBits.push(tr(`error: ${ap.upstream_error}`, `出错：${ap.upstream_error}`));
    up.append(el("div", "stu-auto-meta" + (ap.upstream_error ? " error" : ""), upBits.join(" · ")));
    grid.append(up);

    const self = card(tr("Self iteration", "自主迭代"));
    const selfLabel = el("label", "stu-toggle");
    const selfBox = el("input");
    selfBox.type = "checkbox";
    selfBox.checked = ap.self_enabled !== false;
    selfBox.addEventListener("change", () => act({ action: "prefs", autopilot: { self_enabled: selfBox.checked } }));
    selfLabel.append(selfBox, el("span", "", tr("Let the team iterate the Studio itself when idle",
      "空闲时让团队自主迭代工作室")));
    self.append(field(tr("Self iteration", "自主迭代"), selfLabel, tr(
      "When no tasks are running and the interval passed, the lead gets a self-improvement goal.",
      "没有任务在跑且间隔已到时，总负责人会收到一个自主改进目标。")));
    const selfRow = el("div", "stu-field-row");
    const selfInt = el("select", "stu-select stu-effort");
    selfInt.setAttribute("aria-label", tr("Self-iteration interval", "自主迭代间隔"));
    for (const n of [15, 30, 60, 120, 240, 480]) {
      const o = el("option", "", tr(`${n} min`, `${n} 分钟`));
      o.value = String(n);
      selfInt.append(o);
    }
    const curSelf = Math.round(Number(ap.self_interval_min) || 60);
    if (![...selfInt.options].some((o) => Number(o.value) === curSelf)) {
      const o = el("option", "", tr(`${curSelf} min`, `${curSelf} 分钟`));
      o.value = String(curSelf);
      selfInt.append(o);
    }
    selfInt.value = String(curSelf);
    selfInt.addEventListener("change", () =>
      act({ action: "prefs", autopilot: { self_interval_min: Number(selfInt.value) } }));
    selfRow.append(selfInt, button("btn stu-mini stu-auto-iterate", tr("Iterate now", "立即迭代"),
      () => act({ action: "autopilot_iterate" })));
    self.append(field(tr("Every", "间隔"), selfRow));
    const prompt = el("textarea", "stu-input");
    prompt.rows = 4;
    prompt.value = ap.self_prompt || "";
    prompt.setAttribute("aria-label", tr("Self-iteration prompt", "自主迭代提示词"));
    prompt.addEventListener("change", () => act({ action: "prefs", autopilot: { self_prompt: prompt.value } }));
    self.append(field(tr("Prompt", "提示词"), prompt));
    self.append(el("div", "stu-auto-meta", tr(`next goal ${until(ap.next_self_at)}`,
      `下次目标 ${until(ap.next_self_at)}`)));
    grid.append(self);

    const rules = card(tr("Unattended behaviour", "无人值守行为"));
    const toggle = (label, key, checked, hint) => {
      const row = el("label", "stu-toggle");
      const box = el("input");
      box.type = "checkbox";
      box.checked = checked;
      box.dataset.auto = key;
      box.addEventListener("change", () => act({ action: "prefs", autopilot: { [key]: box.checked } }));
      row.append(box, el("span", "", label));
      return field("", row, hint);
    };
    rules.append(toggle(tr("Auto-approve Autopilot plans", "自动批准自动运行的计划"),
      "auto_approve", ap.auto_approve !== false, tr(
        "Plans from Autopilot turns become tasks directly (max 8 tasks, daily cap below); "
          + "over a limit they wait for you.",
        "自动运行回合提出的计划会直接变成任务（单次最多 8 个，受每日上限限制）；超过时留给你审批。")));
    rules.append(toggle(tr("Auto commit & merge accepted branches", "自动提交并合并已验收分支"),
      "auto_merge", ap.auto_merge !== false, tr(
        "After the lead accepts a task in a worktree, the project manager commits and merges its branch.",
        "总负责人验收通过带 worktree 的任务后，项目管理会自动提交并合并该分支。")));
    rules.append(toggle(tr("Start a new iteration before each automatic goal", "每个自动目标前自动开始新迭代"),
      "auto_iteration", ap.auto_iteration !== false, tr(
        "Completed tasks are archived in history; anything left to do carries over.",
        "已完成任务归档到历史；待办任务顺延到新迭代。")));
    const caps = el("div", "stu-field-row");
    const num = (value, aria, key) => {
      const i = el("input", "stu-input stu-auto-num");
      i.type = "number";
      i.min = "0";
      i.step = "1";
      i.value = String(value ?? 0);
      i.setAttribute("aria-label", aria);
      i.addEventListener("change", () => act({ action: "prefs", autopilot: { [key]: Number(i.value) || 0 } }));
      return i;
    };
    caps.append(num(ap.goals_per_day, tr("Automatic goals per day", "每日自动目标数"), "goals_per_day"),
      el("span", "stu-muted", tr("goals / day", "目标 / 天")),
      num(ap.tasks_per_day, tr("Automatic tasks per day", "每日自动任务数"), "tasks_per_day"),
      el("span", "stu-muted", tr("tasks / day", "任务 / 天")));
    rules.append(field(tr("Daily limits", "每日上限"), caps,
      tr("0 = no limit. Reaching a limit stops new automatic goals until the next day.",
        "0 = 不限。达到上限后当天不再启动新的自动目标。")));
    grid.append(rules);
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
    const sv = data.supervisor || {};
    const key = JSON.stringify([s, data.workspace, data.usage, data.models, sv.prefs, sv.usage,
      sv.budget_blocked, sv.model, connections ? connections.length : -1]);
    if (key === keys.settings) return;
    keys.settings = key;
    const p = ui.panelSettings;
    p.replaceChildren();
    const grid = el("div", "stu-set-grid");
    p.append(grid);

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
    const wtLabel = el("label", "stu-toggle");
    const wtBox = el("input");
    wtBox.type = "checkbox";
    wtBox.checked = s.worktrees !== false;
    wtBox.addEventListener("change", () => act({ action: "prefs", worktrees: wtBox.checked }));
    wtLabel.append(wtBox, el("span", "", tr("One git worktree and branch per worker", "每个组员用自己的 git worktree 和分支")));
    sched.append(field(tr("Worktrees", "Worktree"), wtLabel, tr(
      "When the workspace is a git repository, new workers get a branch of their own; the project manager can "
      + "commit and merge them.",
      "工作目录是 git 仓库时，新组员会有自己的分支；项目管理可以提交并合并它们。")));
    const sa = seg([1, 2, 3, 4].map((n) => [n, String(n)]), s.subagent_limit || 2,
      (v) => act({ action: "prefs", subagent_limit: Number(v) }));
    sa.setAttribute("aria-label", "Subagent limit");
    sched.append(field(tr("Subagents at once", "子智能体并发"), sa, tr(
      "Read-only helpers the lead may spawn to investigate; the rest queue.",
      "总负责人可派出的只读调查助手数量；其余排队。")));
    const rr = seg([0, 1, 2, 3].map((n) => [n, String(n)]), s.review_retries ?? 1,
      (v) => act({ action: "prefs", review_retries: Number(v) }));
    rr.setAttribute("aria-label", "Review retries");
    sched.append(field(tr("Automatic review retries", "验收自动重试次数"), rr, tr(
      "When the lead gives no verdict or its call fails, how many times to ask again by itself.",
      "总负责人没给结论或调用失败时，自动再验收几次。")));
    grid.append(sched);

    const roles = card(tr("Roles", "角色"));
    const sm = seg(SECRETARY_MODES.map((m) => [m, m]), s.secretary_mode,
      (v) => act({ action: "prefs", secretary_mode: v }));
    sm.setAttribute("aria-label", "Secretary mode");
    roles.append(field(tr("Secretary mode", "秘书模式"), sm,
      tr("minimal: briefings only · chat: talks in the group chat · agent: may also add tasks",
        "minimal：只做简报 · chat：可在群聊里对话 · agent：还可新建任务")));
    const pm = seg([[1, "1"], [2, "2"]], s.pm_count, (v) => act({ action: "prefs", pm_count: Number(v) }));
    pm.setAttribute("aria-label", "Project managers");
    roles.append(field(tr("Project managers", "项目管理人数"), pm, tr(
      "The project manager commits and merges worker branches (Tidy git in its card).",
      "项目管理负责提交并合并组员分支（点团队卡里的「收尾 git」）。")));
    const planRow = el("label", "stu-toggle");
    const planBox = el("input");
    planBox.type = "checkbox";
    planBox.checked = Boolean(s.plan_approval);
    planBox.addEventListener("change", () => act({ action: "prefs", plan_approval: planBox.checked }));
    planRow.append(planBox, el("span", "", tr("Plans wait for my approval", "计划需经我审批")));
    roles.append(field(tr("Approval", "审批"), planRow,
      tr("Plans appear under Approvals first; nothing runs until you allow it",
        "总负责人拆出的计划会先出现在「审批」里，你允许后才开始执行")));
    grid.append(roles);

    const sp = sv.prefs || {};
    const supCard = card(tr("Supervisor", "监工"));
    const autoRow = el("div", "stu-field-row");
    const autoLabel = el("label", "stu-toggle");
    const autoBox = el("input");
    autoBox.type = "checkbox";
    autoBox.checked = Boolean(sp.auto);
    autoBox.addEventListener("change", () => svAct({ action: "prefs", auto: autoBox.checked }));
    autoLabel.append(autoBox, el("span", "", tr("Auto checks", "自动巡检")));
    const iv = el("select", "stu-select stu-effort");
    iv.setAttribute("aria-label", tr("Supervisor check interval", "监工巡检间隔"));
    for (const n of [15, 30, 60, 120, 300]) {
      const o = el("option", "", tr(`${n}s`, `${n} 秒`));
      o.value = String(n);
      iv.append(o);
    }
    const isecs = Math.round(Number(sp.interval_s) || 30);
    if (![...iv.options].some((o) => Number(o.value) === isecs)) {
      const o = el("option", "", tr(`${isecs}s`, `${isecs} 秒`));
      o.value = String(isecs);
      iv.append(o);
    }
    iv.value = String(isecs);
    iv.disabled = !sp.auto;
    iv.addEventListener("change", () => svAct({ action: "prefs", interval_s: Number(iv.value) }));
    autoRow.append(autoLabel, iv);
    supCard.append(field(tr("Automatic checks", "自动巡检"), autoRow,
      tr("Watches running and watched sessions; checks after events and every interval",
        "盯着运行中和被盯紧的会话：有事件就检查，并按间隔巡检")));
    const modeSeg = seg(SV_MODES.map((m) => [m[0], tr(m[1], m[2])]), sp.mode || "confirm",
      (v) => svAct({ action: "modes", mode: v }));
    modeSeg.setAttribute("aria-label", "Supervisor permission mode");
    supCard.append(field(tr("Permission mode", "监工权限"), modeSeg,
      tr("read-only: alerts only · ask first: every action waits for you · auto: acts when authorised",
        "只读：只提醒 · 先确认：任何操作都等你点允许 · 自动：授权内直接动手")));
    const dndLabel = el("label", "stu-toggle");
    const dndBox = el("input");
    dndBox.type = "checkbox";
    dndBox.checked = Boolean(sp.dnd);
    dndBox.addEventListener("change", () => svAct({ action: "prefs", dnd: dndBox.checked }));
    dndLabel.append(dndBox, el("span", "", tr("Do not disturb", "勿扰（不弹通知）")));
    const sndLabel = el("label", "stu-toggle");
    const sndBox = el("input");
    sndBox.type = "checkbox";
    sndBox.checked = sp.sound !== false;
    sndBox.addEventListener("change", () => svAct({ action: "prefs", sound: sndBox.checked }));
    sndLabel.append(sndBox, el("span", "", tr("Chime in the app", "应用内响铃")));
    const flags = el("div", "stu-field-row");
    flags.append(dndLabel, sndLabel);
    supCard.append(field(tr("Notifications", "通知"), flags));
    const budRow = el("div", "stu-field-row");
    const bud = el("input", "stu-input");
    bud.type = "number";
    bud.min = "0";
    bud.step = "0.01";
    bud.value = sp.budget_usd ? String(sp.budget_usd) : "";
    bud.setAttribute("aria-label", tr("Supervisor daily budget (USD)", "监工每日预算（美元）"));
    budRow.append(bud, button("btn stu-apply", tr("Apply", "应用"),
      () => svAct({ action: "prefs", budget_usd: Math.max(0, Number(bud.value) || 0) })));
    supCard.append(field(tr("Daily budget (USD)", "每日预算（美元）"), budRow,
      tr("0 = no limit; over it the automatic checks pause", "0 = 不限；用完后自动巡检暂停")));
    const su = sv.usage || {};
    const scost = su.cost_known === false ? tr("cost unknown", "费用未知") : `$${Number(su.cost_usd || 0).toFixed(3)}`;
    supCard.append(field(tr("Today", "今日"), el("div", "stu-usage", tr(
      `${su.turns || 0} checks · ${su.input_tokens || 0} in / ${su.output_tokens || 0} out tokens · ${scost}`,
      `${su.turns || 0} 次巡检 · 输入 ${su.input_tokens || 0} / 输出 ${su.output_tokens || 0} tokens · ${scost}`))));
    grid.append(supCard);

    const work = card(tr("Workspace", "工作目录"));
    const ws = el("input", "stu-input");
    ws.type = "text";
    ws.value = data.workspace || "";
    ws.setAttribute("aria-label", tr("Workspace folder", "工作目录"));
    const wsRow = el("div", "stu-field-row");
    wsRow.append(ws, button("btn stu-apply", tr("Apply", "应用"), () => act({ action: "prefs", workspace: ws.value })));
    work.append(field(tr("Folder the workers work in", "组员工作的文件夹"), wsRow,
      tr("Changing it starts fresh worker sessions there", "更改后组员会在新目录重新开会话")));
    grid.append(work);

    const models = card(tr("Model strategy by role", "模型策略（按角色）"));
    const roleGrid = el("div", "stu-role-grid");
    models.append(roleGrid);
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
      for (const e of ["low", "medium", "high", "xhigh", "max"]) {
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
      if (role === "worker") {
        box.append(el("div", "stu-field-hint", tr(
          "Takes effect for new worker sessions; for an idle worker, reset it in Monitor → New session.",
          "新建的组员会话生效；空闲组员可在「监控」里点「新会话」重置以应用新模型。")));
      }
      roleGrid.append(box);
    }
    models.append(el("div", "stu-muted", tr(
      "Each role uses its own strategy; the supervisor keeps its own setting in the Supervisor tab. Effort levels "
      + "a model does not support are mapped to the nearest one it does.",
      "每个角色用自己的模型策略；监工的模型在「监工」页单独设置。模型不支持的思考强度会自动映射到最接近的支持档位。")));
    models.classList.add("wide");
    grid.append(models);

    const u = data.usage || {};
    const cost = u.cost_known === false ? tr("cost unknown", "费用未知") : `$${Number(u.cost_usd || 0).toFixed(3)}`;
    const usage = card("");
    usage.append(el("div", "stu-usage", tr(
      `Today: ${u.turns || 0} lead/secretary turns · ${u.input_tokens || 0} in / ${u.output_tokens || 0} out`
      + ` tokens · ${cost}`,
      `今日：${u.turns || 0} 次总负责人/秘书调用 · 输入 ${u.input_tokens || 0} / 输出 ${u.output_tokens || 0}`
      + ` tokens · ${cost}`)));
    usage.classList.add("wide");
    grid.append(usage);
  }

  // ---- side panel: approvals ---------------------------------------------------------------------------------- //
  function decide(a, allow) {
    const action = allow ? "approve" : "deny";
    if (a.source === "supervisor") return svAct({ action, id: a.id });
    return act({ action, id: a.id });
  }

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
      const box = el("div", `stu-approval${a.source === "supervisor" ? " supervisor" : ""}`);
      box.dataset.source = a.source || "studio";
      const head = el("div", "stu-approval-head");
      if (a.source === "supervisor") {
        const kind = SV_KINDS[a.kind] || [a.kind, a.kind];
        head.append(el("span", "stu-pill h-warn", tr(`supervisor · ${kind[0]}`, `监工请求 · ${kind[1]}`)),
          el("span", "stu-approval-time", ago(a.at)));
        box.append(head, el("div", "stu-approval-note", a.summary || ""));
      } else {
        const n = (a.tasks || []).length;
        head.append(el("span", "stu-pill h-warn", tr(`plan · ${n} task${n === 1 ? "" : "s"}`, `计划 · ${n} 个任务`)),
          el("span", "stu-approval-time", ago(a.at)));
        box.append(head);
        if (a.note) box.append(el("div", "stu-approval-note", a.note));
        const ol = el("ol", "stu-approval-tasks");
        for (const t of a.tasks || []) {
          const li = el("li", "");
          li.append(el("b", "", t.title));
          if (t.priority && t.priority !== "normal") {
            li.append(el("span", `stu-pill prio-${t.priority}`, priorityLabel(t.priority)));
          }
          const waits = [];
          if (Array.isArray(t.after) && t.after.length) {
            waits.push(tr(`after #${t.after.map((i) => i + 1).join(", #")}`,
              `在 #${t.after.map((i) => i + 1).join("、#")} 之后`));
          }
          if ((t.depends_on || []).length) {
            waits.push(tr(`depends on ${t.depends_on.join(", ")}`, `依赖 ${t.depends_on.join("、")}`));
          }
          if (waits.length) li.append(el("span", "stu-approval-dep", ` · ${waits.join(" · ")}`));
          if (t.detail) li.append(el("span", "stu-approval-detail", t.detail));
          ol.append(li);
        }
        box.append(ol);
      }
      const acts = el("div", "stu-task-acts");
      acts.append(button("btn ink stu-allow", tr("Allow", "允许"), () => decide(a, true),
          tr("Run this now", "允许并执行")),
        button("btn stu-deny", tr("Deny", "拒绝"), () => decide(a, false), tr("Do not run this", "不执行")));
      box.append(acts);
      p.append(box);
    }
    if (decided.length) {
      p.append(el("h3", "stu-sec-head stu-gap", tr("Decided", "已处理")));
      for (const a of [...decided].reverse()) {
        const row = el("div", "stu-decided");
        const what = a.source === "supervisor"
          ? (a.summary || (SV_KINDS[a.kind] ? tr(...SV_KINDS[a.kind]) : a.kind))
          : tr(`${(a.tasks || []).length} tasks`, `${(a.tasks || []).length} 个任务`);
        const who = a.source === "supervisor" ? tr("supervisor", "监工") : tr("plan", "计划");
        row.append(el("time", "", clock(a.decided_at || a.at)), el("b", "", decidedLabel(a.status)),
          el("span", "", `${who} · ${what}`));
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
    const toggle = el("div", "stu-chat-toggle");
    toggle.setAttribute("role", "tablist");
    ui.chatToggle = {};
    for (const [id, en, cn] of [["lead", "Lead", "总负责人"], ["group", "Group", "群聊"]]) {
      const b = button("stu-tab stu-board-tab", tr(en, cn), () => setChatMode(id));
      b.dataset.chat = id;
      b.setAttribute("role", "tab");
      ui.chatToggle[id] = b;
      toggle.append(b);
    }
    ui.feedChat = el("div", "stu-chat");
    ui.feedHint = el("div", "stu-muted", tr(
      "Tell the lead what you want done, e.g. “create hello.txt in this folder with hi in it”. "
      + "It proposes a plan here for you to approve.",
      "告诉总负责人你想完成什么，比如「在当前目录创建 hello.txt，内容是 hi」。它会在这里给出任务计划，等你批准。"));
    ui.groupList = el("div", "stu-group-chat");
    ui.groupList.hidden = true;
    ui.feedActivity = el("div", "stu-activity");
    p.append(toggle, el("h3", "stu-sec-head", tr("Conversation", "对话")),
      ui.feedHint, ui.feedChat, ui.groupList, el("h3", "stu-sec-head stu-gap", tr("Activity", "活动")),
      ui.feedActivity);
  }

  function applyChatMode() {
    for (const [id, b] of Object.entries(ui.chatToggle || {})) {
      b.setAttribute("aria-selected", String(id === chatMode));
    }
    const chat = (data.chat || []).filter((m) => !(m.role === "note" && m.kind === "assess"));
    const busyChat = Boolean(data.busy) && ["chat", "brief", "secretary", "group_lead"].includes(data.busy.kind);
    ui.feedHint.hidden = chatMode !== "lead" || chat.length > 0 || busyChat;
    ui.feedChat.hidden = chatMode !== "lead";
    ui.groupList.hidden = chatMode !== "group";
    ui.feedInput.placeholder = chatMode === "group"
      ? tr("Message the group… (@secretary, @pm, @worker-1-1; default the lead)",
        "在群聊里说……（@秘书、@pm、@worker-1-1，默认总负责人）")
      : tr("Tell the lead what you want done… (Enter sends, Shift+Enter for a new line)",
        "告诉总负责人你想完成什么……（Enter 发送，Shift+Enter 换行）");
  }

  function setChatMode(mode) {
    chatMode = mode;
    applyChatMode();
    if (chatMode === "group" && data) drawGroupChat();
    if (open) ui.feedInput.focus();
  }

  function drawGroupChat() {
    const items = data.group || [];
    const last = items[items.length - 1];
    const key = `${items.length}:${last ? last.id : ""}:${zh() ? 1 : 0}`;
    if (key === keys.group) return;
    keys.group = key;
    ui.groupList.replaceChildren();
    if (!items.length) {
      ui.groupList.append(el("div", "stu-muted", tr(
        "The group room: @secretary asks the secretary, @pm asks the project manager, @worker-1-1 messages a "
        + "worker's session; anything else goes to the lead.",
        "群聊：@秘书 找秘书、@pm 找项目管理、@worker-1-1 给组员会话发消息；不 @ 就交给总负责人。")));
      return;
    }
    for (const m of items) {
      const from = m.from || "studio";
      const mine = from === "user";
      const row = el("div", "stu-gmsg " + (mine ? "user" : "other"));
      if (!mine) {
        const who = from.startsWith("worker:") ? from.slice(7) : (ACTOR[from] ? tr(...ACTOR[from]) : from);
        row.append(el("b", "stu-gmsg-from", who));
      }
      row.append(el("div", "stu-gmsg-text", m.text || ""));
      ui.groupList.append(row);
    }
    ui.groupList.scrollTop = ui.groupList.scrollHeight;
  }

  function drawFeed() {
    ensureFeed();
    applyChatMode();
    if (chatMode === "group") drawGroupChat();
    const chat = data.chat || [];
    const last = chat[chat.length - 1];
    const busy = data.busy && ["chat", "brief", "secretary", "group_lead"].includes(data.busy.kind)
      ? `${data.busy.kind}:${data.busy.step || 0}:${(data.busy.tools || []).join(",")}` : "";
    const ckey = `${chat.length}:${last ? last.id : ""}:${zh() ? 1 : 0}:${busy}`;
    if (chatMode === "lead" && ckey !== keys.chat) {
      keys.chat = ckey;
      ui.feedChat.replaceChildren();
      for (const m of chat) {
        if (m.role === "user") ui.feedChat.append(el("div", "stu-msg user", m.text));
        else if (m.role === "autopilot") {
          const row = el("div", "stu-msg auto");
          const label = m.source === "upstream"
            ? tr("Autopilot · upstream", "自动运行 · 上游更新")
            : tr("Autopilot · self iteration", "自动运行 · 自主迭代");
          row.append(el("b", "", label), el("div", "", m.text));
          ui.feedChat.append(row);
        } else if (m.role === "secretary") {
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
      if (chatMode === "group") await api("/api/studio/act", { action: "group_post", text });
      else await api("/api/studio/chat", { text });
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

  // ---- side panel: history ------------------------------------------------------------------------------------ //
  function drawHistory() {
    const done = (data.tasks || []).filter((t) => t.status === "done").reverse();
    const decided = data.decided_approvals || [];
    const key = JSON.stringify([done.map((t) => [t.id, t.finished, t.review_note, t.iteration_name]),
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
      const iter = t.iteration_name ? `${t.iteration_name} · ` : "";
      row.append(top, el("div", "stu-hist-text",
        `${iter}${tr("worker", "组员")} ${t.worker || "?"} · ${t.review_note || t.result || ""}`));
      const acts = el("div", "stu-task-acts");
      acts.append(button("quiet stu-mini", tr("Delete", "删除"), () => void deleteTask(t)));
      row.append(acts);
      p.append(row);
    }
    if (decided.length) {
      p.append(el("h3", "stu-sec-head stu-gap", tr("Approvals decided", "已处理的审批")));
      for (const a of [...decided].reverse()) {
        const row = el("div", "stu-decided");
        const what = a.source === "supervisor" ? (a.summary || a.kind || "")
          : tr(`${(a.tasks || []).length} tasks`, `${(a.tasks || []).length} 个任务`);
        row.append(el("time", "", clock(a.decided_at || a.at)), el("b", "", decidedLabel(a.status)),
          el("span", "", what));
        p.append(row);
      }
    }
  }
  // ---- the Studio's right-hand panel (ambient status in the conversation's side panel) ------------------------ //
  const railClip = (text, limit) => {
    text = String(text || "");
    return text.length <= limit ? text : text.slice(0, limit - 1) + "…";
  };

  function railHostNode() {
    if (!railHost) railHost = el("div", "stu-rail");
    return railHost;
  }

  function openPanel() {
    const host = railHostNode();
    openDrawer("studio", tr("Studio", "工作室"), [], [host]);
    if (!window.freehandPanels) {
      railOpen = true;
      drawRail(true);
    }
    pollNow();
  }

  function panelChanged(isStudio) {
    railOpen = Boolean(isStudio);
    if (railOpen) {
      drawRail(true);
      pollNow();
    } else {
      railKey = "";
    }
    drawBadge();
  }

  function toggleRail() {
    if (railOpen && $("drawer") && !$("drawer").hidden) {
      closeDrawer();
      return;
    }
    if (window.freehandPanels && window.freehandPanels.openPanel) window.freehandPanels.openPanel("studio");
    else openPanel();
  }

  function openStudioTab(tabId) {
    openStudio();
    if (tabId === "group") {
      view = "board";
      chatMode = "group";
      showTab("feed");
    } else {
      showTab(tabId);
    }
  }

  function railRow(dot, name, text, onClick, extra = null) {
    const b = button("stu-rail-row", "", onClick);
    b.append(el("span", "stu-dot " + dot), el("span", "stu-rail-name", name),
      el("span", "stu-rail-meta", text));
    if (extra) b.append(extra);
    return b;
  }

  function drawRail(force = false) {
    if (!railOpen) return;
    const host = railHostNode();
    if (!host.isConnected) return;
    const key = `${data ? data.rev : "loading"}:${zh() ? 1 : 0}`;
    if (!force && key === railKey) return;
    railKey = key;
    const body = $("drawer-body");
    const top = body.scrollTop;
    host.replaceChildren();
    if (!data) {
      host.append(el("div", "stu-muted", tr("Loading Studio…", "正在加载工作室……")));
      return;
    }
    const team = data.team || {};
    const conc = data.concurrency || {};
    const limit = Number(conc.limit) || 0;
    const running = Number(conc.running) || 0;
    const queue = Number(conc.queue) || 0;
    const pending = (data.approvals || []).length;
    const review = (data.tasks || []).filter((t) => t.status === "review").length;
    const svUnread = Number((data.supervisor || {}).unread || 0);
    const attention = pending + review + svUnread;
    const ap = data.autopilot || {};
    const livest = Boolean(data.busy) || running > 0 || (team.supervisor || {}).state === "working";

    const head = el("section", "stu-rail-head");
    const title = el("div", "stu-rail-title");
    title.append(el("span", "stu-dot " + (livest ? "running" : attention ? "queued" : "idle")),
      el("span", "stu-rail-name", data.name || "Studio"),
      el("span", `stu-pill${livest ? " lead" : ""}`, livest ? tr("working", "运行中")
        : attention ? tr("needs you", "待处理") : tr("idle", "空闲")));
    head.append(title);
    const acts = el("div", "stu-rail-acts");
    acts.append(button("btn stu-mini stu-rail-expand", tr("Open Studio", "展开工作室"),
        () => openStudioTab("board"), tr("Open the full Studio board", "打开完整工作室看板")),
      button("quiet stu-mini stu-rail-refresh", tr("Refresh", "刷新"),
        () => { railKey = ""; drawRail(true); pollNow(); }, tr("Refresh the Studio status", "刷新工作室状态")));
    head.append(acts);
    if (data.busy) {
      const b = data.busy;
      const who = b.auto ? tr("autopilot", "自动运行") : roleName(b.role);
      const what = b.kind === "review" ? tr(`reviewing ${b.task_id || ""}`, `验收 ${b.task_id || ""}`)
        : b.kind === "brief" ? tr("briefing", "写简报")
          : b.kind === "pm" ? tr("looking after git", "处理 git") : tr("replying", "回复中");
      head.append(el("div", "stu-rail-busy", `${who} · ${busyDetail(b, what)}`));
    }
    const chips = el("div", "stu-rail-chips");
    const chip = (label, onClick, cls = "", titleText = "") =>
      button(`stu-chip stu-rail-chip${cls ? " " + cls : ""}`, label, onClick, titleText);
    chips.append(chip(tr(`${running}/${limit} running`, `运行 ${running}/${limit}`),
      () => openStudioTab("monitor"), running > 0 && running >= limit ? "full" : "",
      tr("Open the live work panel", "打开实时干活面板")));
    if (queue) {
      chips.append(chip(tr(`${queue} queued`, `排队 ${queue}`), () => openStudioTab("board"), "",
        tr("Open the board", "打开看板")));
    }
    if (pending) {
      chips.append(chip(tr(`${pending} approvals`, `待审批 ${pending}`), () => openStudioTab("approvals"),
        "warn", tr("Review plans waiting for you", "查看等你审批的计划")));
    }
    if (review) {
      chips.append(chip(tr(`${review} to review`, `待验收 ${review}`), () => openStudioTab("board"), "warn",
        tr("Open the board", "打开看板")));
    }
    if (svUnread) {
      chips.append(chip(tr(`${svUnread} alerts`, `提醒 ${svUnread}`), () => openStudioTab("supervisor"),
        "warn", tr("Open the supervisor", "打开监工")));
    }
    if (ap.enabled) {
      chips.append(chip(ap.idle ? tr("autopilot idle", "自动运行空闲") : tr("autopilot working", "自动运行中"),
        () => openStudioTab("auto"), "auto", tr("Open Autopilot", "打开自动运行")));
    }
    if (data.last_error) {
      chips.append(chip(tr("error", "有错误"), () => openStudioTab("monitor"), "warn", data.last_error));
    }
    head.append(chips);
    host.append(head);

    const roles = el("section", "stu-rail-sec");
    roles.append(el("h3", "stu-sec-head", tr("Roles", "角色")));
    const list = el("div", "stu-rail-list");
    const lead = team.lead || {};
    list.append(railRow(lead.state === "working" ? "running" : "idle", roleName("lead"),
      lead.state === "working" ? (lead.doing || tr("working…", "处理中…")) : tr("idle", "空闲"),
      () => openStudioTab("monitor")));
    const sec = team.secretary || {};
    list.append(railRow(sec.state === "working" ? "running" : "idle", roleName("secretary"),
      sec.state === "working" ? (data.busy && data.busy.kind === "brief"
        ? tr("writing a brief…", "正在写简报…") : tr("replying in group chat…", "正在回复群聊…"))
        : `${tr("idle", "空闲")} · ${sec.mode || "minimal"}`, () => openStudioTab("monitor")));
    const pm = team.pm || {};
    list.append(railRow(pm.state === "working" ? "running" : "idle", roleName("pm"),
      pm.state === "working" ? (pm.doing || tr("looking after git…", "处理 git…")) : tr("idle", "空闲"),
      () => openStudioTab("monitor")));
    const svc = team.supervisor || {};
    list.append(railRow(svc.state === "working" ? "running" : "idle", roleName("supervisor"),
      svc.state === "working" ? (svc.doing || tr("checking…", "巡检中…"))
        : `${tr("idle", "空闲")} · ${svc.mode || "confirm"}`, () => openStudioTab("supervisor"),
      svUnread ? el("span", "stu-pill h-warn", String(svUnread)) : null));
    roles.append(list);
    host.append(roles);

    const workersSec = el("section", "stu-rail-sec");
    const wh = el("div", "stu-rail-sec-head");
    wh.append(el("h3", "stu-sec-head", tr("Workers", "组员")),
      button("quiet stu-mini", tr("Monitor", "监控"), () => openStudioTab("monitor"),
        tr("Open the live work panel", "打开实时干活面板")));
    workersSec.append(wh);
    const groups = team.groups || [];
    if (!groups.length) workersSec.append(el("div", "stu-muted", tr("No workers.", "没有组员。")));
    for (const g of groups) {
      const gbox = el("div", "stu-rail-group");
      const gh = el("div", "stu-rail-group-head");
      const gw = g.workers || [];
      const gRunning = gw.filter((w) => w.state === "running").length;
      gh.append(el("span", "stu-rail-name", g.name),
        el("span", "stu-rail-count", tr(`${gRunning}/${gw.length} working`, `${gRunning}/${gw.length} 运行`)));
      gbox.append(gh);
      for (const w of gw) {
        const row = el("div", "stu-rail-worker");
        const wtop = el("div", "stu-rail-worker-top");
        wtop.append(el("span", "stu-dot " + (w.state || "idle")), el("span", "stu-worker-name", w.id),
          el("span", "stu-worker-state", stateLabel(WORKER_STATES, w.state)));
        if (w.session) {
          wtop.append(button("quiet stu-mini stu-rail-open", tr("Session", "会话"),
            () => openSessionFromPanel(w.session), tr("Open this worker's session", "打开这个组员的会话")));
        }
        row.append(wtop);
        if (w.task) {
          row.append(button("stu-rail-task", `${w.task.id} · ${w.task.title || ""}`,
            () => openStudioTab("board"), tr("Open this task on the board", "在看板上打开这个任务")));
        }
        gbox.append(row);
      }
      workersSec.append(gbox);
    }
    host.append(workersSec);

    const group = data.group || [];
    const chatSec = el("section", "stu-rail-sec");
    const ch = el("div", "stu-rail-sec-head");
    ch.append(el("h3", "stu-sec-head", tr("Group chat", "群聊")),
      button("quiet stu-mini stu-rail-group-open", tr("Open", "打开"), () => openStudioTab("group"),
        tr("Open the group chat", "打开群聊")));
    chatSec.append(ch);
    const last = group[group.length - 1];
    if (last) {
      const msg = button("stu-rail-lastmsg", "", () => openStudioTab("group"),
        tr("Open the group chat", "打开群聊"));
      const meta = el("div", "stu-rail-lastmsg-meta");
      meta.append(el("span", "stu-gmsg-from", actorLabel(last.from || "studio")), el("time", "", clock(last.at)));
      msg.append(meta, el("span", "stu-rail-lastmsg-text", last.text || ""));
      chatSec.append(msg);
    } else {
      chatSec.append(el("div", "stu-muted", tr("No messages yet.", "还没有群聊消息。")));
    }
    host.append(chatSec);

    const subs = data.subagents || [];
    const activeSubs = subs.filter((s) => s.status === "running" || s.status === "queued").length;
    const det = el("details", "stu-rail-subagents");
    const sum = el("summary", "stu-rail-sub-sum");
    sum.append(el("span", "stu-sec-head", tr("Subagents", "子智能体")),
      el("span", "stu-pill", tr(`${activeSubs} active · ${subs.length}`, `${activeSubs} 进行中 · 共 ${subs.length}`)));
    det.append(sum);
    det.open = railSubOpen;
    det.addEventListener("toggle", () => { railSubOpen = det.open; });
    if (!subs.length) {
      det.append(el("div", "stu-muted", tr("None yet: the lead can spawn one to investigate read-only.",
        "还没有：总负责人可以派出子智能体做只读调查。")));
    } else {
      const subList = el("div", "stu-rail-sub-list");
      for (const sub of [...subs].reverse().slice(0, 8)) {
        const row = button("stu-rail-sub", "", () => openStudioTab("monitor"));
        const st = sub.status === "running" ? "running" : sub.status === "done" ? "review"
          : sub.status === "failed" ? "offline" : "queued";
        const rtop = el("div", "stu-rail-sub-top");
        rtop.append(el("span", "stu-dot " + st), el("span", "stu-rail-name", sub.id),
          el("span", "stu-pill", stateLabel(AGENT_STATES, sub.status)));
        if (sub.status === "running" && sub.started) {
          rtop.append(el("span", "stu-rail-meta", roleElapsed(sub.started)));
        }
        row.append(rtop, el("div", "stu-rail-sub-goal", sub.goal || ""));
        const meta = [];
        if (sub.status === "running") {
          if (sub.step) meta.push(tr(`step ${sub.step}`, `第 ${sub.step} 步`));
          const tools = sub.tools || [];
          if (tools.length) {
            meta.push(tr(`tools: ${tools.slice(-2).join(" → ")}`, `最近工具：${tools.slice(-2).join(" → ")}`));
          }
        } else if (sub.status === "done" && sub.report) {
          meta.push(railClip(sub.report, 140));
        }
        if (meta.length) row.append(el("div", "stu-rail-sub-meta", meta.join(" · ")));
        subList.append(row);
      }
      if (subs.length > 8) {
        subList.append(button("quiet stu-mini", tr(`View all ${subs.length} in Monitor`,
          `在监控中查看全部 ${subs.length} 个`), () => openStudioTab("monitor")));
      }
      det.append(subList);
    }
    host.append(det);
    body.scrollTop = top;
  }

  function drawBadge() {
    const pending = ((data && data.approvals) || []).length;
    const review = ((data && data.tasks) || []).filter((t) => t.status === "review").length;
    const svUnread = Number((data && data.supervisor && data.supervisor.unread) || 0);
    const total = pending + review + svUnread;
    const badge = nav.querySelector(".badge");
    badge.hidden = !total;
    badge.textContent = total > 99 ? "99+" : String(total);
    nav.classList.toggle("attn", total > 0);
    const parts = [];
    if (pending) parts.push(tr(`${pending} waiting for your approval`, `${pending} 条待审批`));
    if (review) parts.push(tr(`${review} to review`, `${review} 个待验收`));
    if (svUnread) parts.push(tr(`${svUnread} supervisor alert${svUnread === 1 ? "" : "s"}`, `${svUnread} 条监工提醒`));
    const title = parts.length ? tr(`Studio: ${parts.join(", ")}`, `工作室：${parts.join("，")}`)
      : tr("Studio: a team that plans, assigns and checks work", "工作室：一个替你拆任务、派工、验收的团队");
    nav.title = title;
    badge.setAttribute("aria-label", title);
    if (ui.headPill) {
      const c = (data && data.concurrency) || {};
      const running = Number(c.running || 0), limit = Number(c.limit || 0);
      const busy = Boolean(data && (data.busy || running > 0
        || ((data.team || {}).supervisor || {}).state === "working"));
      ui.headLabel.textContent = tr("Studio", "工作室");
      ui.headCount.textContent = data ? `${running}/${limit}` : "";
      ui.headBadge.hidden = !total;
      ui.headBadge.textContent = total > 99 ? "99+" : String(total);
      ui.headDot.className = "stu-dot " + (busy ? "running" : total > 0 ? "queued" : "idle");
      ui.headPill.classList.toggle("attn", total > 0);
      ui.headPill.classList.toggle("busy", busy);
      ui.headPill.classList.toggle("auto", Boolean(data && (data.autopilot || {}).enabled));
      const hint = tr("Show or hide the Studio side panel", "显示或隐藏工作室侧边面板");
      const detail = parts.length ? tr(`Studio: ${parts.join(", ")}`, `工作室：${parts.join("，")}`) : title;
      ui.headPill.title = `${detail} · ${hint}`;
      ui.headPill.setAttribute("aria-label", ui.headPill.title);
      ui.headPill.setAttribute("aria-pressed", String(railOpen));
    }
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
    const sup = got.supervisor || {};
    const svDnd = Boolean((sup.prefs || {}).dnd);
    const pending = got.approvals || [];
    const svAlerts = sup.alerts || [];
    const keyOf = (a) => `${a.source || "studio"}:${a.id}`;
    const activity = got.activity || [];
    const actKey = (a) => `${a.at || 0}|${a.kind || ""}|${a.actor || ""}|${a.task_id || ""}|${a.text || ""}`;
    const incoming = first ? [] : activity.filter((a) => !knownActivity.has(actKey(a)));
    knownActivity.clear();
    for (const a of activity) knownActivity.add(actKey(a));
    const tasks = got.tasks || [];
    const turnKey = (t) => `${t.id || ""}|${t.finished_turn || 0}|${t.turn_status || ""}`;
    const freshTurns = first ? [] : tasks.filter((t) => turnProblem(t) && !knownTurns.has(turnKey(t)));
    knownTurns.clear();
    for (const t of tasks) if (turnProblem(t)) knownTurns.add(turnKey(t));
    if (first) {
      for (const a of pending) knownApprovals.add(keyOf(a));
      for (const a of svAlerts) knownAlerts.add(a.id);
    } else {
      const fresh = pending.filter((a) => !knownApprovals.has(keyOf(a)));
      for (const a of pending) knownApprovals.add(keyOf(a));
      for (const a of fresh.slice(-3)) {
        if (a.source === "supervisor") {
          if (svDnd) continue;
          const text = a.summary || (SV_KINDS[a.kind] ? tr(...SV_KINDS[a.kind]) : a.kind);
          toast(tr(`The supervisor asks: ${text}`, `监工请求确认：${text}`),
            [tr("Review", "去确认"), () => showTab("approvals")]);
          outward(tr("Supervisor: needs your OK", "监工：请求你确认"), text);
        } else {
          const text = `${(a.tasks || []).length} ${tr("tasks", "个任务")}: `
            + (a.tasks || []).slice(0, 3).map((t) => t.title).join("；");
          toast(tr(`The lead proposes a plan: ${text}`, `总负责人提议计划：${text}`),
            [tr("Review", "去审批"), () => showTab("approvals")]);
          outward(tr("Studio: a plan waits for your approval", "工作室：有一份计划等你审批"), a.note || text);
        }
      }
      const freshAlerts = svAlerts.filter((a) => !knownAlerts.has(a.id));
      for (const a of svAlerts) knownAlerts.add(a.id);
      for (const a of freshAlerts.slice(-2)) {
        if (a.read || (a.snoozed_until || 0) > (got.now || 0) || svDnd) continue;
        toast(a.text, [tr("View", "查看"), () => showTab("supervisor")]);
        outward(a.urgency === "urgent" ? tr("Supervisor: urgent", "监工：紧急") : tr("Supervisor", "监工"), a.text);
      }
    }
    if (!first && !svDnd) {
      for (const t of freshTurns.slice(-2)) {
        const problem = turnProblem(t);
        if (!problem) continue;
        const label = tr(problem[0], problem[1]);
        const why = railClip(String(t.result || "").split(String.fromCharCode(10))
          .map((x) => x.trim()).find(Boolean) || "", 160);
        const head = tr(`${label}: ${t.id} “${t.title || t.id}”`, `${label}：${t.id}「${t.title || t.id}」`);
        const msg = why ? `${head} — ${why}` : head;
        toast(msg, [tr("Open", "查看"), () => openStudioTab("board")]);
        outward(tr(`Studio: ${problem[0].toLowerCase()}`, `工作室：${problem[1]}`), msg);
      }
      for (const a of incoming.filter((x) => x.kind === "notify").slice(-3)) {
        const who = actorLabel(a.actor || "studio");
        const text = String(a.text || "");
        toast(tr(`${who}: ${text}`, `${who}：${text}`), [tr("Open", "查看"), () => openStudioTab("feed")]);
        outward(tr(`${who} · Studio notice`, `${who} · 工作室提醒`), text);
      }
      for (const a of incoming.filter((x) => x.kind === "review_stalled").slice(-2)) {
        const text = String(a.text || "");
        toast(tr(`Review needs you: ${text}`, `验收需要你处理：${text}`),
          [tr("Open", "查看"), () => openStudioTab("board")]);
        outward(tr("Studio: review needs you", "工作室：验收需要你处理"), text);
      }
      for (const a of incoming.filter((x) => x.actor === "autopilot"
        && ["goal_done", "error", "empty"].includes(x.kind)).slice(-2)) {
        const text = String(a.text || "");
        if (a.kind === "goal_done") {
          toast(tr(`Autopilot goal done: ${text}`, `自动运行目标完成：${text}`),
            [tr("Open", "查看"), () => openStudioTab("auto")]);
          outward(tr("Studio: Autopilot goal done", "工作室：自动运行目标完成"), text);
        } else {
          toast(tr(`Autopilot failed: ${text}`, `自动运行失败：${text}`),
            [tr("Open", "查看"), () => openStudioTab("auto")]);
          outward(tr("Studio: Autopilot failed", "工作室：自动运行失败"), text);
        }
      }
    }
    drawBadge();
    if (open) render();
    if (railOpen) drawRail();
  }

  function showTab(id) {
    openStudio();
    keys.tab = "";
    settingsDirty = {};
    if (id === "feed" || id === "approvals") {
      sideTab = id;
      setSide(true, false);
    } else {
      view = id;
      setSide(true, id !== "board");
    }
    if (data) render();
  }

  function render() {
    if (!data || !ui.team) return;
    const panels = { board: ui.panelBoard, monitor: ui.panelMonitor, auto: ui.panelAuto,
      supervisor: ui.panelSupervisor, settings: ui.panelSettings, history: ui.panelHistory };
    const main = panels[view] ? view : "board";
    for (const [id, node] of Object.entries(panels)) {
      node.hidden = id !== main;
      ui.tabs[id].setAttribute("aria-selected", String(id === main));
    }
    for (const [id, node] of Object.entries({ feed: ui.panelFeed, approvals: ui.panelApprovals })) {
      node.hidden = !sideOpen || sideFolded || id !== sideTab;
      ui.sideTabs[id].setAttribute("aria-selected", String(id === sideTab));
    }
    for (const id of Object.keys(ui.boardTabs)) {
      ui.boardTabs[id].setAttribute("aria-selected", String(id === boardView));
    }
    const n = (data.approvals || []).length;
    ui.sideTabs.approvals.textContent = n ? tr(`Approvals (${n})`, `审批 (${n})`) : tr("Approvals", "审批");
    const unread = Number((data.supervisor || {}).unread || 0);
    ui.tabs.supervisor.textContent = unread ? tr(`Supervisor (${unread})`, `监工 (${unread})`)
      : tr("Supervisor", "监工");
    const pending = (data.tasks || []).filter((t) => t.status === "review").length;
    ui.tabs.board.textContent = pending ? tr(`Board (${pending})`, `看板 (${pending})`) : tr("Board", "看板");
    drawBar();
    drawTeam();
    drawBoard();
    if (sideOpen && !sideFolded && sideTab === "feed") drawFeed();
    else if (sideOpen && !sideFolded && sideTab === "approvals") drawApprovals();
    if (main === "monitor") drawMonitor();
    else if (main === "auto") drawAutopilot();
    else if (main === "supervisor") drawSupervisor();
    else if (main === "settings") {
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
    if (kick) { kick = false; schedule(20); } else schedule(open ? 1200 : railOpen ? 1500 : 6000);
  }

  function openStudio() {
    if (open) return;
    if ($("drawer") && !$("drawer").hidden) closeDrawer();     // the full view owns the window
    open = true;
    root.hidden = false;
    main.classList.add("stu-open");
    document.body.classList.add("stu-open");
    nav.setAttribute("aria-current", "page");
    keys = { tab: keys.tab };
    if (data) render();
    else ui.team.replaceChildren(el("div", "stu-muted", tr("Loading…", "加载中……")));
    pollNow();
    setTimeout(() => { if (open && sideOpen && sideTab === "feed") ui.feedInput.focus(); }, 40);
  }

  function closeStudio() {
    if (!open) return;
    open = false;
    root.hidden = true;
    main.classList.remove("stu-open");
    document.body.classList.remove("stu-open");
    nav.removeAttribute("aria-current");
    schedule(railOpen ? 1500 : 6000);
  }

  function init() {
    nav.prepend(icon("columns"));
    build();
    buildHeadPill();
    nav.addEventListener("click", () => (open ? closeStudio() : openStudio()));
    document.addEventListener("click", (event) => {
      if (!open) return;
      const t = event.target;
      if (!(t instanceof Element)) return;
      // only one task menu is open at a time, and a click elsewhere closes it
      for (const other of root.querySelectorAll("details.stu-more[open]")) {
        if (!other.contains(t)) other.open = false;
      }
      if (root.contains(t) || t.closest("#studio")) return;
      if (t.closest("#side, #drawer")) closeStudio();
    }, true);
    addEventListener("hashchange", () => { if (open) closeStudio(); });
    addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || !open || event.defaultPrevented) return;
      const menu = root.querySelector("details.stu-more[open]");
      if (menu) {
        menu.open = false;
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      if (document.querySelector("dialog[open], .pop")) return;
      event.preventDefault();
      event.stopPropagation();
      closeStudio();
    }, true);
    new MutationObserver(() => { keys = {}; railKey = ""; if (open) render(); drawRail(true); drawBadge(); })
      .observe(document.documentElement, { attributes: true, attributeFilter: ["lang"] });
    window.freehandStudio = { open: openStudio, close: closeStudio, poll: pollNow, openPanel, panelChanged,
      openTab: openStudioTab };
    drawBadge();
    schedule(60);
  }

  init();
})();
