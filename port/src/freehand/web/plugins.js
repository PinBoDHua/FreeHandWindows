// Freehand plugins: loads the page scripts of installed plugins and gives them a few places to contribute
// (status-bar items, side-panel tabs, settings cards) plus calls into their own actions. Plain JavaScript, no
// build step. The backend and manifest live in freehand/plugins.py; the guide is docs/plugins.md.
(() => {
  "use strict";
  const registry = new Map();
  const statusItems = [];
  const panels = [];
  const cards = [];
  const listeners = new Map();
  const info = new Map();
  const contexts = new Map();
  const state = { loaded: false, plugins: [], error: null, uiErrors: {} };

  const zh = () => document.documentElement.lang === "zh-CN";
  const node = (tag, cls, text) => {
    const item = document.createElement(tag);
    if (cls) item.className = cls;
    if (text !== undefined) item.textContent = text;
    return item;
  };
  const current = (key) => (typeof view !== "undefined" ? view[key] : undefined);
  const place = () => {
    if (current("session")) return { session: current("session") };
    if (current("cwd") === null) return { project: null };
    return current("cwd") ? { cwd: current("cwd") } : {};
  };
  const warn = (message, err) => console.warn(`plugin ${message}:`, err);
  const noteUiError = (id, err) => {
    const message = String((err && err.message) || err || "interface error");
    const list = state.uiErrors[id] || (state.uiErrors[id] = []);
    if (!list.includes(message)) list.push(message);
  };

  // ---- events ----------------------------------------------------------------------------------------------------
  function on(event, handler) {
    if (!listeners.has(event)) listeners.set(event, new Set());
    listeners.get(event).add(handler);
    return () => listeners.get(event)?.delete(handler);
  }
  function emit(event, detail) {
    for (const handler of [...(listeners.get(event) || [])]) {
      try { handler(detail); } catch (err) { warn(`event ${event}`, err); }
    }
  }
  for (const name of ["state", "changes", "session-created", "read-change", "storage"]) {
    window.addEventListener(`freehand-${name}`, (event) => emit(name, event.detail || event));
  }
  window.addEventListener("error", (event) => {
    const match = String(event.filename || "").match(/\/plugin-assets\/([^/]+)\//);
    if (match) noteUiError(decodeURIComponent(match[1]), event.message || "script error");
  });

  // ---- calls into a plugin's actions -----------------------------------------------------------------------------
  async function callAction(id, action, args) {
    return api("/api/plugins/call", { id, action, args: args || {}, ...place() });
  }
  async function savePluginSettings(id, values) {
    const result = await api("/api/plugins/settings", { id, values });
    const saved = result && result.values ? { ...result.values } : {};
    const entry = info.get(id);
    if (entry) entry.settings = { ...(entry.settings || {}), values: saved };
    emit("settings", { id, values: saved });
    return result;
  }
  function storageFor(id) {
    const load = async () => (await api(`/api/plugins/storage?id=${encodeURIComponent(id)}`)).values || {};
    return {
      get: async (key) => (await load())[key],
      all: async () => ({ ...(await load()) }),
      set: async (key, value) => {
        if (typeof key !== "string" || !key) throw new Error("storage key must be a non-empty string");
        const result = await api("/api/plugins/storage", { id, set: { [key]: value } });
        return (result.values || {})[key];
      },
      delete: async (key) => { await api("/api/plugins/storage", { id, remove: [String(key)] }); },
      clear: async () => { await api("/api/plugins/storage", { id, clear: true }); },
    };
  }

  // ---- what a plugin script is handed in setup(ctx) ----------------------------------------------------------------
  function context(id) {
    if (contexts.has(id)) return contexts.get(id);
    const ctx = {
      id,
      get name() { return info.get(id)?.name || id; },
      get version() { return info.get(id)?.version || ""; },
      get settings() { return { ...(info.get(id)?.settings?.values || {}) }; },
      get plugin() { return info.get(id) || null; },
      call: (action, args) => callAction(id, action, args),
      saveSettings: (values) => savePluginSettings(id, values),
      storage: storageFor(id),
      addStatusItem: (item) => addStatusItem(id, item),
      addPanel: (panel) => addPanel(id, panel),
      addSettingsCard: (card) => addSettingsCard(id, card),
      on: (event, handler) => on(event, handler),
      emit: (event, detail) => emit(event, detail),
      toast: (message) => toast(String(message)),
      request: (path, body) => api(path, body),
    };
    contexts.set(id, ctx);
    return ctx;
  }

  // ---- status-bar items ------------------------------------------------------------------------------------------
  function addStatusItem(id, item) {
    if (!item || !item.id || typeof item.mount !== "function") {
      throw new Error("addStatusItem needs {id, mount(node, ctx)}");
    }
    const entry = { plugin: id, id: String(item.id), order: Number(item.order) || 100, title: item.title || "",
      mount: item.mount, update: typeof item.update === "function" ? item.update : null };
    statusItems.push(entry);
    drawStatus();
    return entry;
  }
  function drawStatus() {
    const host = document.getElementById("plugin-status");
    if (!host) return;
    const existing = new Map([...host.children].map((child) => [`${child.dataset.plugin}:${child.dataset.item}`,
      child]));
    host.replaceChildren();
    for (const item of [...statusItems].sort((a, b) => a.order - b.order)) {
      const key = `${item.plugin}:${item.id}`;
      let slot = existing.get(key);
      if (!slot) {
        slot = node("span", "plugin-status-item");
        slot.dataset.plugin = item.plugin;
        slot.dataset.item = item.id;
        if (item.title) {
          slot.title = item.title;
          slot.setAttribute("aria-label", item.title);
        }
        try {
          const result = item.mount(slot, context(item.plugin));
          if (result && typeof result.catch === "function") {
            result.catch((err) => { warn(`status item ${item.id}`, err); slot.textContent = "!"; });
          }
        } catch (err) {
          warn(`status item ${item.id}`, err);
          slot.textContent = "!";
        }
      } else if (item.update) {
        try {
          const result = item.update(slot, context(item.plugin));
          if (result && typeof result.catch === "function") {
            result.catch((err) => { warn(`status item ${item.id}`, err); slot.textContent = "!"; });
          }
        } catch (err) {
          warn(`status item ${item.id}`, err);
          slot.textContent = "!";
        }
      }
      host.append(slot);
    }
  }

  // ---- side-panel tabs -------------------------------------------------------------------------------------------
  function addPanel(id, panel) {
    if (!panel || !panel.id || typeof panel.render !== "function") {
      throw new Error("addPanel needs {id, title, render(container, ctx)}");
    }
    const title = panel.title || String(panel.id);
    const entry = { plugin: id, key: `plugin:${id}:${panel.id}`, title, titleZh: panel.titleZh || title,
      render: panel.render };
    panels.push(entry);
    window.freehandPanels?.refreshTabs?.();
    return entry;
  }
  function panelList() {
    return panels.map((panel) => ({ key: panel.key, title: panel.title, titleZh: panel.titleZh }));
  }
  function openPanel(key) {
    const panel = panels.find((item) => item.key === key);
    if (!panel) return;
    const container = node("div", "plugin-panel");
    try {
      const result = panel.render(container, context(panel.plugin));
      if (result && typeof result.catch === "function") {
        result.catch((err) => panelError(container, err));
      }
    } catch (err) {
      panelError(container, err);
    }
    if (typeof openDrawer === "function") openDrawer(key, zh() ? panel.titleZh : panel.title, [], [container]);
  }
  function panelError(container, err) {
    warn("panel", err);
    container.replaceChildren(node("p", "plugin-error", String(err && err.message || err)));
  }

  function addSettingsCard(id, card) {
    if (!card || !card.id || typeof card.render !== "function") {
      throw new Error("addSettingsCard needs {id, render(container, ctx)}");
    }
    cards.push({ plugin: id, id: card.id, title: card.title || "", render: card.render });
  }

  // ---- registration and startup ----------------------------------------------------------------------------------
  function register(def) {
    if (!def || !def.id || typeof def.setup !== "function") throw new Error("register needs {id, setup(ctx)}");
    registry.set(String(def.id), def);
    if (state.loaded) setup(def);
  }
  function setup(def) {
    if (def.__freehandStarted) return;
    def.__freehandStarted = true;
    try {
      const result = def.setup(context(String(def.id)));
      if (result && typeof result.catch === "function") {
        result.catch((err) => { warn(`setup ${def.id}`, err); noteUiError(String(def.id), err); });
      }
    } catch (err) {
      warn(`setup ${def.id}`, err);
      noteUiError(String(def.id), err);
    }
  }

  // ---- loading the page scripts ----------------------------------------------------------------------------------
  function pluginsUrl() {
    const cwd = current("cwd");
    if (cwd === null) return "/api/plugins?no_project=1";
    return "/api/plugins" + (cwd ? `?cwd=${encodeURIComponent(cwd)}` : "");
  }
  async function refreshState() {
    const data = await api(pluginsUrl());
    state.plugins = Array.isArray(data.plugins) ? data.plugins : [];
    state.pluginsDir = data.plugins_dir || "";
    state.error = null;
    info.clear();
    for (const entry of state.plugins) info.set(entry.id, entry);
    if (state.loaded) emit("plugins", { ids: state.plugins.map((entry) => entry.id) });
    return state.plugins;
  }
  const loadStyle = (id, href) => new Promise((resolve) => {
    const link = node("link");
    link.rel = "stylesheet";
    link.href = href;
    link.dataset.plugin = id;
    link.addEventListener("load", resolve, { once: true });
    link.addEventListener("error", () => {
      warn(`stylesheet ${id}`, href);
      noteUiError(id, `stylesheet failed to load: ${href}`);
      resolve();
    }, { once: true });
    document.head.append(link);
  });
  const loadScript = (id, src) => new Promise((resolve) => {
    const script = node("script");
    script.src = src;
    script.async = false;
    script.dataset.plugin = id;
    script.addEventListener("load", resolve, { once: true });
    script.addEventListener("error", () => {
      warn(`script ${id}`, src);
      noteUiError(id, `script failed to load: ${src}`);
      resolve();
    }, { once: true });
    document.body.append(script);
  });
  async function boot() {
    try {
      const list = await refreshState();
      const loadable = list.filter((entry) => entry.enabled && entry.valid && entry.scope === "user" && entry.ui);
      for (const entry of loadable) if (entry.ui.style) await loadStyle(entry.id, entry.ui.style);
      for (const entry of loadable) if (entry.ui.script) await loadScript(entry.id, entry.ui.script);
      state.loaded = true;
      for (const def of registry.values()) setup(def);
      drawStatus();
      emit("ready", { plugins: list.map((entry) => entry.id) });
    } catch (err) {
      state.error = String(err && err.message || err);
      state.loaded = true;
      console.warn("plugins:", err);
    }
  }

  // ---- Settings -> Plugins ---------------------------------------------------------------------------------------
  function fieldFor(spec, value, onChange) {
    const label = node("label", "plugin-field");
    const caption = node("span", "", spec.label || spec.key);
    label.append(caption);
    let input;
    if (spec.type === "boolean") {
      input = node("input");
      input.type = "checkbox";
      input.checked = Boolean(value);
      input.addEventListener("change", () => onChange(input.checked));
    } else if (spec.type === "select") {
      input = node("select");
      for (const option of spec.options || []) {
        const item = node("option", "", option);
        item.value = option;
        input.append(item);
      }
      input.value = String(value ?? "");
      input.addEventListener("change", () => onChange(input.value));
    } else if (spec.type === "number") {
      input = node("input");
      input.type = "number";
      input.value = value ?? 0;
      input.addEventListener("input", () => onChange(Number(input.value)));
    } else if (spec.type === "text") {
      input = node("textarea");
      input.rows = 3;
      input.value = value ?? "";
      input.addEventListener("input", () => onChange(input.value));
    } else {
      input = node("input");
      input.type = "text";
      input.value = value ?? "";
      input.addEventListener("input", () => onChange(input.value));
    }
    input.dataset.key = spec.key;
    label.append(input);
    if (spec.description) label.append(node("small", "", spec.description));
    return label;
  }

  function readFileBase64(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => {
        const text = String(reader.result || "");
        const comma = text.indexOf(",");
        resolve(comma >= 0 ? text.slice(comma + 1) : "");
      };
      reader.onerror = () => reject(reader.error || new Error("Could not read the file."));
      reader.readAsDataURL(file);
    });
  }

  function pluginCard(entry, redraw) {
    const card = node("section", "plugin-card");
    card.dataset.plugin = entry.id;
    const head = node("div", "plugin-card-head");
    head.append(node("span", "plugin-name", entry.name || entry.id));
    if (entry.version) head.append(node("span", "plugin-badge", entry.version));
    head.append(node("span", "plugin-badge", entry.scope === "user" ? "User" : "Project"));
    head.append(node("span", `plugin-badge ${entry.enabled ? "on" : "off"}`,
      entry.enabled ? "Enabled" : "Disabled"));
    const toggle = node("button", "btn", entry.enabled ? "Disable" : "Enable");
    toggle.type = "button";
    toggle.addEventListener("click", async () => {
      try {
        await api("/api/plugins/toggle", { id: entry.id, enabled: !entry.enabled, ...place() });
        toast("Saved. Reload the page to apply interface changes.");
        await redraw();
      } catch (err) {
        toast(String(err.message || err));
      }
    });
    head.append(toggle);
    card.append(head);
    if (entry.description) card.append(node("p", "plugin-desc", entry.description));
    const uiErrors = (state.uiErrors[entry.id] || []).map((message) => `Page script: ${message}`);
    for (const [cls, items] of [["plugin-errors", [...(entry.errors || []), ...uiErrors]],
      ["plugin-warnings", entry.warnings || []]]) {
      if (!items.length) continue;
      const list = node("ul", cls);
      for (const item of items) list.append(node("li", "", item));
      card.append(list);
    }
    const caps = entry.capabilities || {};
    const parts = [];
    for (const [key, label] of [["commands", "commands"], ["skills", "skills"], ["actions", "actions"],
      ["tools", "tools"], ["hooks", "hooks"], ["mcp", "MCP servers"], ["ui", "UI"]]) {
      if (caps[key]) parts.push(`${caps[key]} ${label}`);
    }
    if (parts.length) card.append(node("div", "plugin-caps", parts.join(" · ")));
    if (entry.restricted) {
      card.append(node("p", "plugin-note", "Project plugins can add commands and skills only; copy it to "
        + "~/.freehand/plugins to use its UI, tools, actions, hooks and MCP servers."));
    }
    if (entry.path) {
      const pathRow = node("div", "plugin-path");
      pathRow.append(node("code", "", entry.path));
      const copy = node("button", "btn", "Copy path");
      copy.type = "button";
      copy.addEventListener("click", async () => {
        try { await navigator.clipboard.writeText(entry.path); toast("path copied"); }
        catch { toast(entry.path); }
      });
      pathRow.append(copy);
      if (entry.scope === "user") {
        const remove = node("button", "btn danger", "Remove");
        remove.type = "button";
        let armed = false;
        let timer = 0;
        remove.addEventListener("click", async () => {
          if (!armed) {
            armed = true;
            remove.textContent = "Confirm remove";
            timer = setTimeout(() => { armed = false; remove.textContent = "Remove"; }, 4000);
            return;
          }
          clearTimeout(timer);
          try {
            await api("/api/plugins/remove", { id: entry.id });
            toast("Removed. Reload the page to unload its interface.");
            await redraw();
          } catch (err) {
            armed = false;
            remove.textContent = "Remove";
            toast(String(err.message || err));
          }
        });
        pathRow.append(remove);
      }
      card.append(pathRow);
    }
    const schema = entry.settings?.schema || [];
    if (schema.length) {
      const form = node("div", "plugin-settings-form");
      const values = { ...(entry.settings?.values || {}) };
      for (const spec of schema) {
        form.append(fieldFor(spec, values[spec.key], (value) => { values[spec.key] = value; }));
      }
      const save = node("button", "btn ink", "Save settings");
      save.type = "button";
      save.addEventListener("click", async () => {
        try {
          await savePluginSettings(entry.id, values);
          toast("Settings saved");
          await redraw();
        } catch (err) {
          toast(String(err.message || err));
        }
      });
      form.append(save);
      card.append(form);
    }
    for (const extra of cards.filter((item) => item.plugin === entry.id)) {
      const host = node("div", "plugin-settings-form");
      try {
        const result = extra.render(host, context(entry.id));
        if (result && typeof result.catch === "function") {
          result.catch((err) => host.append(node("p", "plugin-error", String(err.message || err))));
        }
      } catch (err) {
        host.append(node("p", "plugin-error", String(err.message || err)));
      }
      card.append(host);
    }
    return card;
  }

  function renderSettings(pane) {
    const box = node("div", "plugin-settings");
    pane.append(box);
    const redraw = async () => {
      try {
        await refreshState();
      } catch (err) {
        if (box.isConnected) box.replaceChildren(node("p", "plugin-error", String(err.message || err)));
        return;
      }
      if (!box.isConnected) return;
      box.replaceChildren();
      const head = node("div", "plugin-settings-head");
      const about = node("p", "lede", "Extend Freehand with plugins: status-bar items, side-panel tabs, "
        + "slash commands, skills, hooks, MCP servers and tools.");
      const refresh = node("button", "btn", "Refresh");
      refresh.type = "button";
      refresh.addEventListener("click", () => { void redraw(); });
      const reload = node("button", "btn", "Reload page");
      reload.type = "button";
      reload.addEventListener("click", () => location.reload());
      head.append(about, refresh, reload);
      box.append(head);
      const install = node("form", "plugin-install");
      const archive = node("input");
      archive.type = "file";
      archive.accept = ".zip,application/zip";
      archive.setAttribute("aria-label", "Install plugin from a .zip file");
      const installButton = node("button", "btn ink", "Install .zip");
      installButton.type = "submit";
      install.append(archive, installButton);
      install.addEventListener("submit", async (event) => {
        event.preventDefault();
        const chosen = archive.files && archive.files[0];
        if (!chosen) {
          toast("Choose a .zip plugin archive first.");
          return;
        }
        if (chosen.size > 32 * 1024 * 1024) {
          toast("Plugin archives are limited to 32 MB.");
          return;
        }
        try {
          const upload = await readFileBase64(chosen);
          const result = await api("/api/plugins/install", { upload, filename: chosen.name });
          archive.value = "";
          toast(result.replaced
            ? "Replaced the plugin. Reload the page to apply interface changes."
            : "Installed. Reload the page to apply interface changes.");
          await redraw();
        } catch (err) {
          toast(String(err.message || err));
        }
      });
      box.append(install);
      const create = node("form", "plugin-create");
      const input = node("input");
      input.type = "text";
      input.placeholder = "Plugin name (lowercase letters, digits, - and _)";
      input.setAttribute("aria-label", "Plugin name");
      input.pattern = "[a-z0-9][a-z0-9_-]{0,39}";
      const make = node("button", "btn ink", "Create");
      make.type = "submit";
      create.append(input, make);
      create.addEventListener("submit", async (event) => {
        event.preventDefault();
        const name = input.value.trim();
        if (!name) return;
        try {
          const result = await api("/api/plugins/new", { name });
          input.value = "";
          toast(`Created ${result.path || name}`);
          await redraw();
        } catch (err) {
          toast(String(err.message || err));
        }
      });
      box.append(create);
      if (state.error) box.append(node("p", "plugin-error", state.error));
      if (!state.plugins.length) {
        box.append(node("p", "plugin-note", "No plugins installed yet."));
        if (state.pluginsDir) {
          const where = node("p", "plugin-note");
          where.append(node("code", "", state.pluginsDir));
          box.append(where);
        }
      }
      for (const entry of state.plugins) box.append(pluginCard(entry, redraw));
    };
    void redraw();
  }

  window.freehandPlugins = {
    register, state, panels: panelList, openPanel, renderSettings, emit, on, call: callAction,
    refresh: async () => { await refreshState(); drawStatus(); },
  };
  void boot();
})();
