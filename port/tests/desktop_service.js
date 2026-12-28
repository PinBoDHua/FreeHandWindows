"use strict";
// Run the real desktop launcher and heartbeat without Electron, a daemon, or any model API.
const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const root = path.join(__dirname, "..", "desktop");
const source = fs.readFileSync(path.join(root, "main.js"), "utf8");
const OLD = "http://127.0.0.1:8123/?token=test-only-old";
const NEW = "http://127.0.0.1:8124/?token=test-only-new";
const settle = () => new Promise((resolve) => setImmediate(resolve));
const scopeA = "a".repeat(64), scopeB = "b".repeat(64);
function deferred() {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
}

function harness(first, platform = "darwin") {
  const h = { outputs: [first], starts: [], loads: [], notices: [], events: [], pings: 0,
    health: { busy: true }, recovery: {}, saved: {}, flush: async () => true, scope: scopeA,
    bins: [], dialogs: [], choices: [], replays: [],
    handlers: {}, menuBuilds: 0, desktopState: { session: "#session/s1" },
    displays: [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }] };
  const renderer = vm.createContext({
    document: { body: { inert: false }, documentElement: { lang: "en" } }, notice: (text) => h.notices.push(text),
    keepDraft() { h.events.push("keep"); },
    saveDrafts() {
      h.events.push("save");
      if (!h.cleanRenderer) h.recovery["freehand.drafts"] = { s1: "unsent draft" };
    },
    window: { freehandStorage: { async flush() {
      h.events.push("flush");
      const result = await h.flush();
      h.events.push("flushed");
      return result;
    }, async backupReady() { if (h.backupGate) await h.backupGate.promise; } } },
  });
  class FakeWindow extends EventEmitter {
    constructor(options) {
      super();
      h.window = this;
      h.windowOptions = options;
      this.webContents = new EventEmitter();
      this.webContents.getZoomFactor = () => 1.25;
      this.webContents.setWindowOpenHandler = () => {};
      this.webContents.getURL = () => this.url;
      this.webContents.executeJavaScript = async (script) => vm.runInContext(script, renderer);
      this.webContents.send = (...args) => { h.command = args; };
    }
    getContentSize() { return [800, 600]; }
    async loadURL(url) {
      h.events.push("load");
      h.loads.push(url);
      const page = new URL(url);
      page.search = "";
      this.url = page.href;
      this.webContents.emit("did-finish-load");
    }
    show() {}
    isDestroyed() { return Boolean(this.closed); }
    isFullScreen() { return false; }
    getNormalBounds() { return h.windowOptions; }
    close() {
      let prevented = false;
      this.emit("close", { preventDefault() { prevented = true; } });
      if (!prevented) { this.closed = true; this.emit("closed"); }
    }
  }
  const context = vm.createContext({
    __dirname: root, URL, AbortSignal, process: { env: { FREEHAND_BIN: "/fake/freehand" }, platform },
    setTimeout() { return 1; }, clearTimeout() {},
    setInterval(fn, ms) { assert.equal(ms, 60_000); h.tick = fn; },
    async fetch(url, options) {
      assert.equal(options.redirect, "error");
      const route = new URL(url).pathname;
      if (route === "/api/ping") {
        h.pings++;
        if (h.pingGate) await h.pingGate.promise;
        if (h.health instanceof Error) throw h.health;
        return { ok: !h.unavailable, json: async () => h.health };
      }
      if (route === "/api/workbench/state-scope") return { ok: true, json: async () => ({ scope: h.scope }) };
      assert.equal(route, "/api/workbench/state", "automatic replacement must use ensure, not force a shutdown");
      assert.equal(JSON.parse(options.body).scope, h.scope);
      h.events.push("replay");
      if (h.replayRefused || (h.rejectLarge && JSON.parse(options.body).changes["freehand.draftImages"]?.large)) {
        return { ok: false, json: async () => ({ error: "Draft storage unavailable" }) };
      }
      h.saved = JSON.parse(options.body).changes;
      h.replays.push([h.scope, h.saved]);
      return { ok: true, json: async () => ({}) };
    },
    require(name) {
      if (name === "electron") return {
        app: { isPackaged: true, getPath: () => "/unused", requestSingleInstanceLock: () => false, quit() {} },
        dialog: {
          showMessageBox: async () => ({ response: h.dialogs.shift() ?? 4 }),
          showOpenDialog: async () => ({ canceled: !h.choices.length, filePaths: [h.choices.shift()] }),
        },
        BrowserWindow: FakeWindow,
        screen: { getAllDisplays: () => h.displays },
        ipcMain: { on() {}, handle(name, handler) { h.handlers[name] = handler; } },
        Menu: { buildFromTemplate: (items) => ({ items, popup: (options) => {
          if (options.callback) { h.popup = options; return; }
          assert.equal(options.window, h.window);
          h.menu = Array.from(items, item => item.role ? [item.role, item.enabled !== false] : item.type);
        } }),
          setApplicationMenu(menu) { h.menuBuilds++; h.menu = menu; }, getApplicationMenu: () => h.menu },
      };
      if (name === "node:fs") return {
        constants: fs.constants, accessSync(file) {
          if (!h.bundled || file !== path.join(root, "freehand", "freehand.exe")) throw new Error("missing");
        },
        readFileSync(file) {
        assert.equal(file, path.join("/unused", "state.json"));
        return JSON.stringify(h.desktopState);
      }, mkdirSync() {}, writeFileSync(file, data) {
        assert.equal(file, path.join("/unused", "state.json"));
        h.desktopState = JSON.parse(data);
      } };
      if (name === "node:os") return { homedir: () => "/home" };
      if (name === "node:path") return path;
      if (name === "./package.json") return { freehandDevelopment: true };
      if (name === "./notice") return { createNotices: () => ({ close() {} }) };
      if (name === "./recovery") return {
        read: async (file) => {
          if (h.backups) return h.backups.get(path.basename(file)) || {};
          if (path.basename(file) === "draft-recovery.json") return {};
          assert.equal(path.basename(file), `draft-recovery-${h.scope}.json`);
          if (h.unreadableBackup) throw new Error("Damaged backup");
          return h.recovery;
        },
        save: async (file, changes) => h.backups.set(path.basename(file), changes),
        ack: async (file, changes) => {
          if (h.backups) h.backups.delete(path.basename(file));
          else for (const [key, patch] of Object.entries(changes)) {
            if (patch && typeof patch === "object") {
              for (const part of Object.keys(patch)) delete h.recovery[key][part];
              if (Object.keys(h.recovery[key]).length) continue;
            }
            delete h.recovery[key];
          }
        },
        async settled() { if (h.diskGate) await h.diskGate.promise; },
      };
      if (name === "node:child_process") return { spawn(bin, args, options) {
        h.bins.push(bin);
        assert.deepEqual(Array.from(args), ["web", "--background"]);
        assert.equal(options.cwd, "/home");
        assert.equal(options.windowsHide, true);
        assert.ok(h.outputs.length, "unexpected attempt to start a service");
        const answer = h.outputs.shift();
        h.starts.push(answer);
        h.events.push("start");
        const child = new EventEmitter();
        child.stdout = new EventEmitter();
        child.stderr = new EventEmitter();
        child.stdout.setEncoding = child.stderr.setEncoding = (encoding) => assert.equal(encoding, "utf8");
        queueMicrotask(() => {
          const code = answer instanceof Error ? 1 : 0;
          child.emit("exit", code);  // On Windows the remaining pipe data can arrive after the process exits.
          if (answer instanceof Error) {
            child.stderr.emit("data", answer.message);
          } else {
            child.stdout.emit("data", JSON.stringify(answer) + "\n");
          }
          child.emit("close", code);
        });
        return child;
      } };
      throw new Error(`Unexpected dependency: ${name}`);
    },
  });
  vm.runInContext(source, context, { timeout: 1000 });
  h.launch = () => context.launchWithRecovery();
  h.useBundle = () => { delete context.process.env.FREEHAND_BIN; h.bundled = true; };
  h.buildMenu = () => context.buildMenu();
  h.restart = () => context.restartService(false);
  h.state = () => vm.runInContext("({address, allowedOrigin, serviceStale, restarting})", context);
  h.inert = () => renderer.document.body.inert;
  h.close = () => h.window.emit("closed");
  return h;
}

async function check() {
  for (const bundled of [true, false]) {
    const h = harness(bundled ? new Error("broken bundle") : {url:NEW}, "win32");
    h.useBundle();
    h.bundled = bundled;
    if (bundled) h.outputs.push({url:NEW});
    h.dialogs.push(1);
    h.choices.push("/selected/freehand");
    await h.launch();
    assert.equal(h.bins.at(-1), "/selected/freehand");
    assert.equal(h.desktopState.cli, "/selected/freehand");
    assert.equal(h.loads.length, 1);
  }
  for (const cancel of [true, false]) {
    const h = harness(new Error("invalid executable"), "win32");
    h.useBundle();
    h.bundled = false;
    h.dialogs.push(1, 4);
    if (!cancel) h.choices.push("/selected/broken");
    await h.launch();
    assert.equal(h.bins.length, cancel ? 0 : 1);
    assert.equal(h.desktopState.cli, undefined);
  }
  {
    const h = harness({ url: OLD }, "win32");
    h.backups = new Map([["draft-recovery.json", { "freehand.drafts": { s1: "legacy" } }]]);
    await h.launch();
    assert.match(h.notices.at(-1), /no data folder ID/);
    const event = { sender: h.window.webContents, senderFrame: { url: OLD } };
    const unsent = { "freehand.drafts": { s1: "A draft" } };
    await h.handlers["save-ui-state"](event, unsent, scopeA);
    h.outputs.push({ url: NEW }, { url: OLD }, { url: NEW });
    h.scope = scopeB;
    await h.restart();
    assert.deepEqual(h.replays, []);
    event.senderFrame.url = NEW;
    assert.throws(() => h.handlers["ack-ui-state"](event, unsent, scopeA), /folder changed/);
    assert.throws(() => h.handlers["save-ui-state"](event, unsent, scopeA), /folder changed/);
    h.scope = scopeA;
    await h.restart();
    await h.restart();
    assert.deepEqual(h.replays, [[scopeA, unsent]]);
    assert.deepEqual([...h.backups.keys()], ["draft-recovery.json"]);
  }
  {
    const h = harness({ url: OLD }, "win32");
    h.rejectLarge = true;
    h.cleanRenderer = true;
    h.recovery = { "freehand.drafts": { s1: "text" }, "freehand.draftImages": { large: ["big"], small: ["ok"] } };
    await h.launch();
    assert.deepEqual(h.replays, [[scopeA, { "freehand.drafts": { s1: "text" } }],
      [scopeA, { "freehand.draftImages": { small: ["ok"] } }]]);
    assert.deepEqual(h.recovery, { "freehand.draftImages": { large: ["big"] } });
    assert.match(h.notices.at(-1), /drafts are still in the desktop backup/);
    h.rejectLarge = false;
    h.outputs.push({ url: NEW });
    await h.restart();
    assert.equal(h.replays.length, 3);
    assert.deepEqual(h.saved, { "freehand.draftImages": { large: ["big"] } });
    assert.deepEqual(h.recovery, {});
  }
  for (const unreadable of [true, false]) {
    const h = harness({ url: OLD, stale: false }, "win32");
    h.unreadableBackup = unreadable;
    h.replayRefused = !unreadable;
    h.recovery = { "freehand.drafts": { s1: "unsent draft" } };
    await h.launch();
    assert.deepEqual(h.loads, [OLD + "#session/s1"], "a recovery error must not block the conversation");
    assert.deepEqual(h.recovery, { "freehand.drafts": { s1: "unsent draft" } });
    assert.match(h.notices.at(-1), /drafts are still in the desktop backup/);
    h.unreadableBackup = h.replayRefused = false;
    h.outputs.push({ url: NEW, stale: false });
    await h.restart();
    assert.deepEqual(h.saved, { "freehand.drafts": { s1: "unsent draft" } });
    assert.deepEqual(h.recovery, {});
    assert.deepEqual(h.loads, [OLD + "#session/s1", NEW + "#session/s1"]);
  }

  {
    const h = harness({ url: NEW });
    await h.launch();
    const rightClick = (isEditable, selectionText, flags) => {
      h.menu = null;
      const editFlags = { canUndo: false, canRedo: false, canCut: false, canCopy: false,
        canPaste: false, canSelectAll: false, ...flags };
      h.window.webContents.emit("context-menu", {}, { isEditable, selectionText, editFlags });
      return h.menu;
    };
    assert.deepEqual(rightClick(true, "", { canPaste: true }), [
      ["undo", false], ["redo", false], "separator", ["cut", false], ["copy", false],
      ["paste", true], "separator", ["selectAll", false],
    ]);
    const selected = { canUndo: true, canCut: true, canCopy: true, canSelectAll: true };
    assert.deepEqual(rightClick(true, "draft", selected), [
      ["undo", true], ["redo", false], "separator", ["cut", true], ["copy", true],
      ["paste", false], "separator", ["selectAll", true],
    ]);
    assert.deepEqual(rightClick(false, "reply", { canCopy: true }), [["copy", true]]);
    assert.equal(rightClick(false, "reply", {}), null);
    assert.equal(rightClick(false, "", { canCopy: true }), null);
  }


  {
    const h = harness({ url: OLD, stale: false });
    await h.launch();
    h.backupGate = deferred(); h.diskGate = deferred();
    h.window.close();
    h.window.close();
    assert.equal(h.window.isDestroyed(), false);
    assert.equal(h.events.filter((event) => event === "save").length, 1);
    h.backupGate.resolve();
    await settle();
    assert.equal(h.window.isDestroyed(), false, "close waits for the main process to finish its disk write");
    h.diskGate.resolve();
    await settle();
    assert.equal(h.window.isDestroyed(), true);
  }

  {
    const h = harness({ url: NEW, stale: false }, "win32");
    h.buildMenu();
    await h.launch();
    assert.equal(h.windowOptions.titleBarStyle, "hidden");   // the page draws its own top edge; no title or menu bar
    const event = { sender: h.window.webContents, senderFrame: { url: NEW } };
    const showMenu = h.handlers["show-app-menu"], setMenuLanguage = h.handlers["set-menu-language"];
    const untrusted = { ...event, senderFrame: { url: "https://example.test" } };
    assert.throws(() => showMenu(untrusted, 20, 40), /Untrusted/);
    assert.throws(() => setMenuLanguage(untrusted, "en"), /Untrusted/);
    assert.equal(showMenu(event, NaN, 40), undefined);
    assert.equal(h.menu.items.map((item) => item.label).join(","), "文件,编辑,视图,窗口,帮助");
    for (const group of h.menu.items) for (const item of group.submenu) {
      if (item.type !== "separator" && item.visible !== false) assert.match(item.label, /[\p{Script=Han}]|^Git$/u);
    }
    assert.equal(h.menu.items[1].submenu.find((item) => item.role === "copy").label, "复制");
    assert.equal(h.menu.items[3].submenu.map((item) => item.role).join(","), "minimize,zoom,close");
    h.menu.items[0].submenu[0].click();
    assert.deepEqual(h.command, ["command", "new", undefined]);
    let closed = false;
    const opened = showMenu(event, 20, 40).then(() => { closed = true; });
    assert.equal(h.popup.window, h.window);
    assert.deepEqual([h.popup.x, h.popup.y], [25, 50]);
    assert.equal(closed, false);
    h.popup.callback();
    await opened;
    assert.equal(closed, true);
    h.handlers["set-shortcuts"](event, { new: "Mod+Shift+N" });
    setMenuLanguage(event, "en");
    assert.equal(h.desktopState.menuLanguage, "en");
    assert.equal(h.menu.items[0].label, "File");
    assert.equal(h.menu.items[0].submenu[0].accelerator, "CmdOrCtrl+Shift+N");
    const menuBuilds = h.menuBuilds;
    setMenuLanguage(event, "en");
    setMenuLanguage(event, "unknown");
    h.handlers["set-shortcuts"](event, { new: "Mod+Shift+N" });
    assert.equal(h.menuBuilds, menuBuilds);
    setMenuLanguage(event, "zh");
    assert.equal(h.menu.items[0].label, "文件");
    assert.equal(h.menu.items[0].submenu[0].accelerator, "CmdOrCtrl+Shift+N");
  }

  {
    const h = harness({ url: OLD, stale: false });
    await h.launch();
    h.outputs.push({ url: NEW, stale: false });
    h.flush = async () => false;
    await assert.rejects(h.restart(), /Drafts could not be saved/);
    assert.equal(h.inert(), false);
    assert.equal(h.starts.length, 1);
    assert.deepEqual(h.loads, [OLD + "#session/s1"]);
  }

  for (const stale of [false, undefined]) {
    const h = harness({ url: NEW, stale });
    await h.launch();
    h.health = { busy: false };
    await h.tick();
    assert.equal(h.starts.length, 1, "a current service is not restarted; older CLIs may omit stale");
    assert.equal(h.notices.length, 0);
  }

  {
    const h = harness({ url: OLD, stale: true });
    await h.launch();
    assert.match(h.notices.at(-1), /when running tasks finish/);
    await h.tick();
    await h.tick();
    h.health = {};
    await h.tick();
    assert.equal(h.starts.length, 1, "busy or unknown status must not trigger a restart");
    assert.equal(h.inert(), false);
    h.health = { busy: false };
    h.outputs.push({ url: NEW, stale: false });
    const flushing = deferred();
    h.flush = () => flushing.promise;
    const switching = h.tick();
    await settle();
    assert.equal(h.inert(), true);
    assert.equal(h.starts.length, 1, "draft flush must finish before the service is replaced");
    const concurrent = h.restart();
    await h.tick();
    assert.equal(h.events.filter((event) => event === "save").length, 1, "restart attempts are serialized");
    flushing.resolve(true);
    await Promise.all([switching, concurrent]);
    assert.equal(h.state().address, NEW);
    assert.equal(h.state().allowedOrigin, "http://127.0.0.1:8124");
    assert.equal(h.state().serviceStale, false);
    assert.equal(h.inert(), false);
    assert.deepEqual(h.loads, [OLD + "#session/s1", NEW + "#session/s1"]);
    assert.deepEqual(h.events, ["start", "load", "keep", "save", "flush", "flushed", "start", "replay", "load"]);
    assert.deepEqual(h.saved, { "freehand.drafts": { s1: "unsent draft" } });
    await h.tick();
    assert.equal(h.starts.length, 2, "successful replacement clears the pending update");
  }

  {
    const h = harness({ url: OLD, stale: true });
    await h.launch();
    h.health = { busy: false };
    h.outputs.push({ url: OLD, stale: true });
    await h.tick();
    assert.equal(h.state().serviceStale, true);
    assert.equal(h.inert(), false);
    assert.equal(h.loads.length, 1, "a task starting after the heartbeat keeps its page and stream");
    assert.match(h.notices.at(-1), /when running tasks finish/);
    h.health = { busy: true };
    await h.tick();
    assert.equal(h.starts.length, 2);
    h.health = { busy: false };
    h.outputs.push({ url: NEW, stale: false });
    await h.tick();
    assert.equal(h.state().address, NEW, "deferred replacement is retried when it becomes idle again");
  }

  {
    const h = harness({ url: OLD, stale: true });
    await h.launch();
    h.health = { busy: false };
    h.outputs.push(new Error("Startup failed"));
    await h.tick();
    assert.equal(h.state().serviceStale, true);
    assert.equal(h.state().restarting, null);
    assert.equal(h.inert(), false);
    assert.equal(h.loads.length, 1);
    h.outputs.push({ url: NEW, stale: false });
    await h.tick();
    assert.equal(h.state().address, NEW, "startup failure does not lose the pending replacement");
  }

  for (const unavailable of [false, true]) {
    const h = harness({ url: OLD, stale: false });
    await h.launch();
    h.health = unavailable ? {} : new Error("Service unavailable");
    h.unavailable = unavailable;
    await h.tick();
    assert.equal(h.starts.length, 1, "one missed heartbeat is tolerated");
    h.outputs.push({ url: NEW, stale: false });
    await h.tick();
    assert.equal(h.state().address, NEW, "two missed heartbeats still recover a lost service");
  }

  {
    const h = harness({ url: NEW, stale: false }, "win32");
    h.desktopState.bounds = { x: -4000, y: -4000, width: 900, height: 700 };
    await h.launch();
    assert.equal(h.windowOptions.x, undefined, "a window saved off-screen leaves its place to the OS");
    assert.equal(h.windowOptions.y, undefined);
    assert.equal(h.windowOptions.width, 900);
    h.close();
  }

  {
    const h = harness({ url: NEW, stale: false }, "win32");
    h.desktopState.bounds = { x: 100, y: 50, width: 900, height: 700 };
    await h.launch();
    assert.deepEqual([h.windowOptions.x, h.windowOptions.y], [100, 50]);
    h.close();
  }

  {
    const h = harness({ url: OLD, stale: true });
    await h.launch();
    h.pingGate = deferred();
    const checking = h.tick();
    await h.tick();
    assert.equal(h.pings, 1, "slow heartbeats must not overlap");
    h.pingGate.resolve();
    await checking;
    h.close();
    await h.tick();
    assert.equal(h.pings, 1, "closing the window leaves running tasks alone");
  }
}
check().then(() => console.log("ok")).catch((error) => { console.error(error); process.exitCode = 1; });
