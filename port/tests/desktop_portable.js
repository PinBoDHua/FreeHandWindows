"use strict";
// The portable build stages a CLI runtime per build ID; older copies are pruned without touching one a service uses.
const assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");
const root = path.join(__dirname, "..", "desktop");
const source = fs.readFileSync(path.join(root, "main.js"), "utf8");
const CACHE = "/cache/portable-runtime";
const CURRENT = "11111111-1111-1111-1111-111111111111";
const OLD = "22222222-2222-2222-2222-222222222222";
const RECENT = "33333333-3333-3333-3333-333333333333";
const COPY = "copy-temporary";
const IN_USE = "44444444-4444-4444-4444-444444444444";
const DAY = 24 * 60 * 60 * 1000;
const removed = [];
const attempted = [];
const mtimes = new Map([[CURRENT, Date.now()], [OLD, Date.now() - 8 * DAY], [RECENT, Date.now() - 60 * 60 * 1000],
  [IN_USE, Date.now() - 8 * DAY]]);

const context = vm.createContext({
  __dirname: root, URL, AbortSignal, console,
  process: { platform: "win32", env: {}, resourcesPath: "/bundle", argv: [], getPath: () => "/unused" },
  require(name) {
    if (name === "electron") return {
      app: { isPackaged: true, getPath: (what) => (what === "userData" ? "/data" : "/unused"),
        requestSingleInstanceLock: () => true, on() {}, whenReady: () => new Promise(() => {}),
        quit() {}, exit() {}, setAppUserModelId() {}, dock: { setBadge() {}, setIcon() {} } },
      BrowserWindow: class { constructor() { this.webContents = { session: {}, on() {}, once() {} }; }
        on() {} loadURL() {} show() {} isDestroyed() { return false; } getNormalBounds() { return {}; } },
      Menu: { buildFromTemplate: () => ({ popup() {}, setApplicationMenu() {} }),
        setApplicationMenu() {}, getApplicationMenu: () => null },
      dialog: { showMessageBox: async () => ({ response: 1 }), showErrorBox() {} },
      ipcMain: { on() {}, handle() {} }, shell: { openExternal() {} },
      nativeImage: { createFromPath: () => ({ isEmpty: () => true, toDataURL: () => "" }) },
      nativeTheme: { shouldUseDarkColors: false },
      screen: { getAllDisplays: () => [{ workArea: { x: 0, y: 0, width: 1920, height: 1080 } }] },
    };
    if (name === "node:fs") return {
      constants: { X_OK: 1 }, accessSync() { throw Error("missing"); }, existsSync: () => false,
      readFileSync() { throw Error("No saved state"); }, mkdirSync() {}, promises: {
        async readdir() {
          return [CURRENT, OLD, RECENT, COPY, IN_USE].map((name) => ({ name, isDirectory: () => true }));
        },
        async stat(folder) { return { mtimeMs: mtimes.get(path.basename(folder)) }; },
        async readFile(file) {
          assert.equal(file, path.join("/home", ".freehand", "web.json"));
          return JSON.stringify({ build: IN_USE });
        },
        async rm(folder, options) {
          const name = path.basename(folder);
          attempted.push(name);
          if (name === IN_USE) throw Error("The file is in use");
          removed.push([folder, options]);
        },
      } };
    if (name === "node:os") return { homedir: () => "/home" };
    if (name === "node:path") return path;
    if (name === "node:child_process") return { spawn() { throw Error("Must not start a service"); } };
    if (name === "./package.json") return { version: "0.1.4" };
    if (name === "./recovery") return { read: () => ({}), ack() {}, save() {} };
    if (name === "./notice") return { createNotices: () => ({ close() {}, show() {}, clear() {}, resized() {}, clicked() {} }) };
    throw Error("Unexpected dependency: " + name);
  },
});
vm.runInContext(source + "\nglobalThis.__prunePortableRuntimes = prunePortableRuntimes;", context, { timeout: 1000 });

(async () => {
  await context.__prunePortableRuntimes(CACHE, CURRENT);
  const names = removed.map(([folder]) => path.basename(folder));
  assert.deepEqual(names, [OLD], "only the week-old copy that is not in use is removed");
  assert.equal(attempted.includes(IN_USE), false, "the background service's runtime is protected before deletion");
  assert.ok(removed.every(([, options]) => options.recursive && options.force), "a directory is removed whole");
  assert.equal(names.includes(COPY), false, "an interrupted copy is not a staged runtime");
  assert.equal(names.includes(IN_USE), false, "a runtime a service still uses is left for a later launch");
  console.log("ok");
})().catch((error) => { console.error(error); process.exitCode = 1; });
