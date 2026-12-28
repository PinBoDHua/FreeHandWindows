// Freehand's desktop app: a window around `freehand web`.
//
// The shell has no agent logic. It asks the bundled (or development) CLI for the browser interface's server running
// in the background (`freehand web --background`, which starts one when there is none), and shows its page. The
// server outlives the app: quitting it, or closing its window, leaves running turns running, and opening it again
// shows them. The server ends by itself once idle. Sessions, settings and credentials are the terminal's, in
// ~/.freehand.
const { app, BrowserWindow, Menu, dialog, ipcMain, shell, nativeImage, nativeTheme, screen } = require("electron");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const ICON = path.join(__dirname, "build", "icon.png");
// macOS draws an icon as it is given, so the Dock's has the margin every Mac icon has; the full one would look large
const DOCK_ICON = path.join(__dirname, "build", "icon-mac.png");
const DEVELOPMENT = !app.isPackaged || Boolean(require("./package.json").freehandDevelopment);
const SMOKE = process.env.FREEHAND_DESKTOP_SMOKE === "1";   // load the page, report, quit: for checking a build
const recovery = require("./recovery");
const { createNotices } = require("./notice");
const INSTALL = process.platform === "win32"
  ? "powershell -ExecutionPolicy Bypass -File .\\install.ps1"
  : "curl -LsSf https://raw.githubusercontent.com/microsoft/FreeHand/main/install.sh | sh";
let win = null;
let unseenTurns = 0, taskbarArt;
let serviceBin = null, restarting = null, serviceStale = false;
let recoveryPending = false, quittingForUpdate = false;
let recoveryScope = "", unassignedBackup = false;
let address = null;                                   // the page's address, token included
let allowedOrigin = null;                             // updated whenever keepServer starts a server on a new port
let chineseMenu = process.platform === "win32";
const menuText = (en, zh) => chineseMenu ? zh : en;

// An app started from the Finder or a launcher does not get the shell's PATH, so the usual install locations are
// looked at too. FREEHAND_BIN names the command outright.
function findFreehand() {
  if (process.env.FREEHAND_BIN) return process.env.FREEHAND_BIN;
  if (!app.isPackaged) {
    const local = path.join(__dirname, "..", ".venv", process.platform === "win32" ? "Scripts" : "bin",
      process.platform === "win32" ? "freehand.exe" : "freehand");
    try { fs.accessSync(local, fs.constants.X_OK); return local; } catch { /* use the installed CLI */ }
  }
  const bundled = bundledFreehand();
  try { fs.accessSync(bundled, fs.constants.X_OK); return bundled; } catch { /* development checkout */ }
  const chosen = readState().cli;
  if (chosen) { try { fs.accessSync(chosen, fs.constants.X_OK); return chosen; } catch { /* moved */ } }
  const dirs = [...(process.env.PATH || "").split(path.delimiter), path.join(os.homedir(), ".local", "bin"),
                "/opt/homebrew/bin", "/usr/local/bin"];
  for (const dir of dirs) {
    const candidate = path.join(dir, process.platform === "win32" ? "freehand.exe" : "freehand");
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch {
      // not here
    }
  }
  return null;
}

function bundledFreehand() {
  return path.join(process.resourcesPath || __dirname, "freehand",
    process.platform === "win32" ? "freehand.exe" : "freehand");
}

async function prunePortableRuntimes(cache, current) {
  // Every portable build stages its own full CLI runtime. The service state names a build that must survive even
  // while its turn keeps the older service alive; recursive deletion can otherwise remove assets before hitting
  // the locked executable.
  const cutoff = Date.now() - 7 * 24 * 60 * 60 * 1000;
  let serviceBuild = "";
  try {
    const home = process.env.FREEHAND_HOME || path.join(os.homedir(), ".freehand");
    const state = JSON.parse(await fs.promises.readFile(path.join(home, "web.json"), "utf8"));
    if (typeof state.build === "string"
      && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(state.build)) serviceBuild = state.build;
  } catch { /* no running service, or an older build without a portable runtime ID */ }
  let entries = [];
  try {
    entries = await fs.promises.readdir(cache, { withFileTypes: true });
  } catch {
    return;
  }
  await Promise.all(entries.filter((entry) => entry.isDirectory() && entry.name !== current
    && entry.name !== serviceBuild
    && !entry.name.startsWith("copy-")).map(async (entry) => {
    const folder = path.join(cache, entry.name);
    try {
      const info = await fs.promises.stat(folder);
      if (info.mtimeMs >= cutoff) return;
      await fs.promises.rm(folder, { recursive: true, force: true });
    } catch { /* still in use by an older service: a later launch can remove it */ }
  }));
}

async function stagePortableCli(bin) {
  if (process.platform !== "win32" || !process.env.PORTABLE_EXECUTABLE_FILE || bin !== bundledFreehand()) return bin;
  // NSIS deletes its extraction directory as the window exits. The service and its assets have to outlive it.
  const source = path.dirname(bin);
  const id = await fs.promises.readFile(path.join(source, "build-id"), "utf8");
  if (!/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(id)) throw new Error("Invalid bundled CLI build ID.");
  const cache = path.join(app.getPath("userData"), "portable-runtime");
  const target = path.join(cache, id);
  const executable = path.join(target, path.basename(bin));
  if (!fs.existsSync(executable)) {
    await fs.promises.mkdir(cache, { recursive: true });
    const temp = await fs.promises.mkdtemp(path.join(cache, "copy-"));
    try {
      await fs.promises.cp(source, temp, { recursive: true });
      await fs.promises.rename(temp, target);
    } catch (error) {
      if (!fs.existsSync(executable)) throw error;
    } finally {
      await fs.promises.rm(temp, { recursive: true, force: true });
    }
  }
  await prunePortableRuntimes(cache, id);
  return executable;
}

const statePath = () => path.join(app.getPath("userData"), "state.json");

// What the app keeps between starts: the folder last worked in, and where the window was.
function readState() {
  try {
    const state = JSON.parse(fs.readFileSync(statePath(), "utf8"));
    return state && typeof state === "object" ? state : {};
  } catch {
    return {};                                        // first start
  }
}

function remember(changes) {
  try {
    fs.mkdirSync(path.dirname(statePath()), { recursive: true });
    fs.writeFileSync(statePath(), JSON.stringify({ ...readState(), ...changes }) + "\n");
  } catch {
    // not worth stopping for
  }
}

const isFolder = (folder) => {
  try {
    return typeof folder === "string" && fs.statSync(folder).isDirectory();
  } catch {
    return false;
  }
};
const selectedFolder = () => {
  const { folder } = readState();
  return isFolder(folder) ? folder : null;
};
const lastFolder = () => selectedFolder() || os.homedir();
const rememberFolder = (folder) => { if (folder === null || isFolder(folder)) remember({ folder }); };

// Resolves to the page's address and whether a busy older build is still serving it.
function startServer(bin) {
  return new Promise((resolve, reject) => {
    let out = "", err = "";
    const run = spawn(bin, ["web", "--background"], {
      cwd: lastFolder(), stdio: ["ignore", "pipe", "pipe"], windowsHide: true,
    });
    const timer = setTimeout(() => { run.kill();
      reject(new Error("Local service startup timed out (45 seconds).")); }, 45000);
    run.on("error", (error) => { clearTimeout(timer); reject(error); });
    run.stdout.setEncoding("utf8");
    run.stderr.setEncoding("utf8");
    run.stdout.on("data", (chunk) => { out += chunk; });
    run.stderr.on("data", (chunk) => { err = (err + chunk).slice(-4000); });
    run.on("close", (code) => {
      clearTimeout(timer);
      try {
        if (code !== 0) throw new Error("The CLI exited before starting the local service.");
        const server = JSON.parse(out.split("\n")[0]);
        const url = new URL(server.url);
        if (url.protocol !== "http:" || url.hostname !== "127.0.0.1" || !url.searchParams.get("token"))
          throw new Error("The CLI returned an invalid local service address.");
        resolve({ url: url.href, stale: server.stale === true });
      } catch {
        reject(new Error(err.trim() || `freehand web --background exited with status ${code}`));
      }
    });
  });
}

// While the app is open it keeps the server alive and recovers it if it stops answering. A busy older build is
// replaced once idle; ensure() checks again before stopping it, since another window may have started a task.
function keepServer(bin) {
  let misses = 0, checking = false;
  setInterval(async () => {
    if (!address || !win || restarting || checking) return;
    checking = true;
    try {
      let replace = false;
      const url = new URL(address);
      try {
        const reply = await fetch(`${url.origin}/api/ping`,
          { headers: { Authorization: `Bearer ${url.searchParams.get("token")}` }, redirect: "error",
            signal: AbortSignal.timeout(5000) });
        misses = reply.ok ? 0 : misses + 1;
        if (reply.ok && serviceStale) replace = (await reply.json()).busy === false;
      } catch {
        misses += 1;
      }
      if (replace || misses >= 2) {
        misses = 0;
        try {
          await restartService(false, bin);
        } catch {
          // tried again in a minute
        }
      }
    } finally { checking = false; }
  }, 60_000);
}

function showServiceUpdate() {
  if (!win || !serviceStale) return;
  win.webContents.executeJavaScript("notice(document.documentElement.lang === 'zh-CN' ? " +
    "'应用已更新，本地服务将在当前任务结束后自动切换到新版。' : " +
    "'The app was updated. The local service will switch to the new version when running tasks finish.');")
    .catch(() => {});
}

function showRecoveryNotice() {
  if (win && unassignedBackup) {
    win.webContents.executeJavaScript("notice(document.documentElement.lang === 'zh-CN' ? " +
      "'旧草稿备份无法确认所属的数据目录，已保留在 draft-recovery.json 中，未自动导入。' : " +
      "'An older backup has no data folder ID. It was kept in draft-recovery.json and was not imported.');")
      .catch(() => {});
    return;
  }
  if (!win || !recoveryPending) return;
  win.webContents.executeJavaScript("notice(document.documentElement.lang === 'zh-CN' ? " +
    "'部分草稿仍保存在桌面备份中。可在服务状态与恢复中重启本地服务以重试。' : " +
    "'Some drafts are still in the desktop backup. Restart the local service in Service Health & Recovery to retry.');")
    .catch(() => {});
}

// Asks the page to do something its own keys also do: "new", "settings", "find" (sessions), "findtext", "findnext",
// "findprev" (the conversation), "sidebar", or "folder" with a path.
const tell = (name, value) => { if (win) win.webContents.send("command", name, value); };

async function pickFolder() {
  const picked = await dialog.showOpenDialog(win, { properties: ["openDirectory", "createDirectory"] });
  if (picked.canceled || !picked.filePaths.length) return null;
  rememberFolder(picked.filePaths[0]);
  return picked.filePaths[0];
}

// The window's own top edge. macOS: no title bar, the window's buttons sit in the sidebar. Windows: no title bar and
// no menu bar (its shortcuts still work), only the three window buttons over the page's top strip: the system's light
// title bar and a white menu bar sat on a dark page. Linux keeps what its desktop draws.
// The buttons have no background of their own, so the page shows behind them, dimmed with it under a dialog; a
// colour of theirs stayed a bright block in the corner.
const TITLE_BAR_HEIGHT = 32, TITLE_BAR_CLEAR = "#00000000";
function titleBarColors(dark) {
  return { color: TITLE_BAR_CLEAR, symbolColor: dark ? "#ededef" : "#18181b" };
}
function windowChrome(platform, dark) {
  if (platform === "darwin") return { titleBarStyle: "hiddenInset" };
  if (platform !== "win32") return {};
  return { titleBarStyle: "hidden", titleBarOverlay: { ...titleBarColors(dark), height: TITLE_BAR_HEIGHT } };
}

function buildMenu({ shortcuts = {}, menuLanguage } = readState()) {
  const mac = process.platform === "darwin";
  const menuText = (en, zh) => chineseMenu ? zh : en;
  chineseMenu = process.platform === "win32" && menuLanguage !== "en";
  const accelerator = (name, fallback) => (shortcuts?.[name] || fallback).replace("Mod", "CmdOrCtrl");
  const native = (role, label) => chineseMenu ? { role, label } : { role };
  const rule = { type: "separator" };
  const settings = { label: menuText("Settings…", "设置…"), accelerator: accelerator("settings", "Mod+,"),
    click: () => tell("settings") };
  // Electron's zoomIn answers to Ctrl+Plus, which a keyboard types as Ctrl+Shift+=: zooming out worked and zooming in
  // did not. Ctrl+= zooms in as it does in a browser, and so do the number pad's keys.
  const zoomKeys = mac ? [] : [["zoomIn", "CmdOrCtrl+="], ["zoomIn", "CmdOrCtrl+numadd"],
    ["zoomOut", "CmdOrCtrl+numsub"]].map(([role, accelerator]) => ({ role, accelerator, visible: false }));
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    ...(mac ? [{ role: "appMenu", submenu: [{ role: "about" }, { type: "separator" }, settings,
                                             { type: "separator" }, { role: "hide" }, { role: "hideOthers" },
                                             { role: "unhide" }, { type: "separator" }, { role: "quit" }] }] : []),
    { label: menuText("File", "文件"), submenu: [
      { label: menuText("New Session", "新建会话"), accelerator: accelerator("new", "Mod+N"), click: () => tell("new") },
      { label: menuText("Open Folder…", "打开文件夹…"), accelerator: "CmdOrCtrl+O",
        click: async () => { const folder = await pickFolder(); if (folder) tell("folder", folder); } },
      { label: menuText("Go Anywhere…", "快速跳转…"), accelerator: accelerator("switcher", "Mod+K"),
        click: () => tell("find") },
      ...(mac ? [] : [rule, settings, rule, native("quit", "退出")]),
    ] },
    { label: menuText("Edit", "编辑"), submenu: [
      native("undo", "撤销"), native("redo", "重做"), rule, native("cut", "剪切"), native("copy", "复制"),
      native("paste", "粘贴"), native("selectAll", "全选"), rule,
      // Electron has no find of its own: the page's looks through the conversation, folded work included
      { label: menuText("Find…", "在会话中查找…"), accelerator: "CmdOrCtrl+F", click: () => tell("findtext") },
      { label: menuText("Find Next", "查找下一处"), accelerator: "CmdOrCtrl+G", click: () => tell("findnext") },
      { label: menuText("Find Previous", "查找上一处"), accelerator: "CmdOrCtrl+Shift+G", click: () => tell("findprev") },
    ] },
    { label: menuText("View", "视图"), submenu: [
      ...[["files", "Files", "文件", "Alt+1"], ["git", "Git", "Git", "Alt+2"],
        ["terminal", "Terminal", "终端", "Alt+3"], ["tasks", "Inbox", "活动", "Alt+4"],
        ["health", "Service Health", "服务状态", "Alt+5"]].map(([key, en, zh, fallback]) => ({
          label: menuText(en, zh), accelerator: accelerator(key, fallback), click: () => tell("workbench", key),
        })),
      rule, { label: menuText("Toggle Sidebar", "显示或隐藏侧边栏"), accelerator: accelerator("sidebar", "Mod+B"),
        click: () => tell("sidebar") },
      rule, native("reload", "重新加载"), native("toggleDevTools", "开发者工具"),
      rule, native("resetZoom", "重置缩放"), native("zoomIn", "放大"), native("zoomOut", "缩小"), ...zoomKeys,
      rule, native("togglefullscreen", "切换全屏"),
    ] },
    chineseMenu ? { label: "窗口", submenu: [native("minimize", "最小化"), native("zoom", "最大化或还原"),
      native("close", "关闭窗口")] } : { role: "windowMenu" },
    { label: menuText("Help", "帮助"), submenu: [
      { label: menuText("Service Health & Recovery", "服务状态与恢复"), click: () => tell("workbench", "health") },
      { label: menuText("Check for Updates…", "检查更新…"), click: async () => {
        const result = await checkUpdates(true);
        dialog.showMessageBox(win, { type: "info", message: result.message, buttons: [menuText("OK", "确定")] });
      } },
    ] },
  ]));
}

function restoredBounds() {
  const saved = readState().bounds || {};
  const width = Number.isFinite(saved.width) && saved.width >= 420 ? Math.round(saved.width) : 1280;
  const height = Number.isFinite(saved.height) && saved.height >= 480 ? Math.round(saved.height) : 860;
  if (!Number.isFinite(saved.x) || !Number.isFinite(saved.y)) return { width, height };
  const rect = { x: Math.round(saved.x), y: Math.round(saved.y), width, height };
  try {
    const visible = screen.getAllDisplays().some(({ workArea }) => rect.x < workArea.x + workArea.width
      && rect.x + rect.width > workArea.x && rect.y < workArea.y + workArea.height
      && rect.y + rect.height > workArea.y);
    // A window saved on a monitor that is gone would open off-screen: let the OS place it instead.
    return visible ? rect : { width, height };
  } catch {
    return rect;
  }
}

function createWindow(url) {
  allowedOrigin = new URL(url).origin;
  const bounds = restoredBounds();
  win = new BrowserWindow({
    width: bounds.width, height: bounds.height, x: bounds.x, y: bounds.y, minWidth: 420,
    // shown once the page has drawn its first frame, never as an empty window first; until then, and while it is
    // resized, the window is the colour of the system's appearance
    minHeight: 480, show: false, title: "Freehand", icon: ICON,
    backgroundColor: nativeTheme?.shouldUseDarkColors ? "#0f0f11" : "#ffffff",
    ...windowChrome(process.platform, nativeTheme?.shouldUseDarkColors),
    webPreferences: { preload: path.join(__dirname, "preload.js"), contextIsolation: true, nodeIntegration: false,
                      sandbox: true },
  });
  if (!app.isPackaged) {
    require("./development").install(win.webContents.session,
      path.join(__dirname, "..", "src", "freehand", "web"), () => allowedOrigin);
  }
  const window = win;
  let savingOnClose = false, readyToClose = false;
  window.on("close", (event) => {
    if (SMOKE) return;
    if (readyToClose || quittingForUpdate) {
      if (!window.isFullScreen()) remember({ bounds: window.getNormalBounds() });
      return;
    }
    event.preventDefault();
    if (savingOnClose) return;
    savingOnClose = true;
    void saveBeforeClose(window).finally(() => {
      readyToClose = true;
      if (!window.isDestroyed()) window.close();
    });
  });
  win.on("focus", () => {
    notices.clear();
    if (app.dock) app.dock.setBadge("");
    else if (process.platform === "win32") {
      if (unseenTurns) win.setIcon(ICON);
    } else win.flashFrame(false);
    unseenTurns = 0;
  });
  win.webContents.on("context-menu", (_, { isEditable, selectionText, editFlags }) => {
    if (isEditable) {
      Menu.buildFromTemplate([
        { role: "undo", enabled: editFlags.canUndo }, { role: "redo", enabled: editFlags.canRedo },
        { type: "separator" },
        { role: "cut", enabled: editFlags.canCut }, { role: "copy", enabled: editFlags.canCopy },
        { role: "paste", enabled: editFlags.canPaste },
        { type: "separator" }, { role: "selectAll", enabled: editFlags.canSelectAll },
      ]).popup({ window: win });
    } else if (selectionText && editFlags.canCopy) {
      Menu.buildFromTemplate([{ role: "copy" }]).popup({ window: win });
    }
  });
  // The window shows Freehand's own page and nothing else: links the model writes open in the browser.
  win.webContents.setWindowOpenHandler(({ url: target }) => {
    if (/^https?:\/\//.test(target)) shell.openExternal(target);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, target) => {
    let targetOrigin = "";
    try { targetOrigin = new URL(target).origin; } catch { targetOrigin = ""; }
    if (targetOrigin !== allowedOrigin) {
      event.preventDefault();
      if (/^https?:\/\//.test(target)) shell.openExternal(target);
    }
  });
  if (SMOKE) {
    win.webContents.once("did-finish-load", async () => {
      let report;
      try {
        await win.webContents.executeJavaScript("new Promise(resolve => {const started = Date.now(); " +
          "const check = () => typeof view !== 'undefined' && view.overview || Date.now() - started > 10000 " +
          "? resolve() : setTimeout(check, 100); check();})");
        report = await win.webContents.executeJavaScript(
          "({title: document.title, page: Boolean(document.getElementById('app')), " +
          "bridge: typeof window.freehandDesktop?.pickFolder, about: document.getElementById('about')?.textContent, " +
          "headerButtons: document.querySelectorAll('.head-tools > button').length, " +
          "menuButton: Boolean(document.getElementById('app-menu')), " +
          "language: document.documentElement.lang, " +
          "workspaceOverview: Boolean(document.querySelector('.workspace-menu.icon')), " +
          "ready: typeof view !== 'undefined' && Boolean(view.overview), " +
          "signedIn: !location.search.includes('token=')})");
        if (process.env.FREEHAND_DESKTOP_SMOKE_METRICS === "1") {
          report.readyMs = process.uptime() * 1000;
          await new Promise((resolve) => setTimeout(resolve, 1500));
          report.electronRssKiB = app.getAppMetrics().reduce((total, item) => total + item.memory.workingSetSize, 0);
        }
        if (process.platform === "win32") {
          report.menuBarVisible = win.isMenuBarVisible();
          report.menuLabels = Menu.getApplicationMenu().items.map((item) => item.label);
        }
        if (process.env.FREEHAND_DESKTOP_SHOT) {
          fs.writeFileSync(process.env.FREEHAND_DESKTOP_SHOT, (await win.webContents.capturePage()).toPNG());
        }
        console.log(JSON.stringify(report));
        const menuReady = process.platform !== "win32" || (report.menuButton && !report.menuBarVisible
          && report.language === "zh-CN" && report.menuLabels.join(",") === "文件,编辑,视图,窗口,帮助");
        process.exitCode = report.page && report.ready && report.bridge === "function" && menuReady ? 0 : 1;
      } catch (error) {
        console.error(error.message);
        process.exitCode = 1;
      } finally {
        try {
          await callService("/api/shutdown", {});
          if (process.exitCode === 0 && process.env.FREEHAND_DESKTOP_SMOKE_REPORT) {
            fs.writeFileSync(process.env.FREEHAND_DESKTOP_SMOKE_REPORT, JSON.stringify(report));
          }
        } catch (error) {
          console.error(error.message);
          process.exitCode = 1;
        }
        app.exit(process.exitCode);
      }
    });
  }
  if (!SMOKE) {
    let shown = false;
    const reveal = () => {
      if (shown || !win || win.isDestroyed()) return;
      shown = true;
      win.show();
    };
    win.once("ready-to-show", reveal);
    // a page that failed to load, or never drew, still gets its window
    win.webContents.once("did-finish-load", reveal);
    win.webContents.once("did-fail-load", reveal);
  }
  win.webContents.on("did-finish-load", showServiceUpdate);
  win.webContents.on("did-finish-load", showRecoveryNotice);
  win.loadURL(url);
  win.webContents.on("did-navigate-in-page", (_event, target, isMainFrame) => {
    if (isMainFrame) {
      const url = new URL(target);
      if (url.origin === allowedOrigin) remember({ session: url.hash });
    }
  });
  win.on("closed", () => { win = null; notices.close(); });
}

ipcMain.handle("pick-folder", (event) => { assertTrusted(event); return pickFolder(); });
ipcMain.handle("set-menu-language", (event, language) => {
  assertTrusted(event);
  if (process.platform !== "win32" || !["zh", "en"].includes(language)) return;
  const state = readState();
  if ((state.menuLanguage === "en" ? "en" : "zh") === language) return;
  remember({ menuLanguage: language });
  buildMenu({ ...state, menuLanguage: language });
});
ipcMain.handle("show-app-menu", (event, x, y) => {
  assertTrusted(event);
  if (process.platform !== "win32" || !Number.isFinite(x) || !Number.isFinite(y)) return;
  const menu = Menu.getApplicationMenu();
  if (!menu) return;
  const zoom = win.webContents.getZoomFactor();
  const [width, height] = win.getContentSize();
  const clamp = (value, size) => Math.max(0, Math.min(size - 1, Math.round(value * zoom)));
  return new Promise((resolve) => menu.popup({ window: win, x: clamp(x, width), y: clamp(y, height),
    callback: () => resolve() }));
});
ipcMain.handle("last-folder", (event) => { assertTrusted(event); return selectedFolder(); });
ipcMain.on("folder", (event, folder) => { if (trusted(event)) rememberFolder(folder); });
ipcMain.on("focus", (event) => {                     // a notification of the page was clicked
  if (!trusted(event) || !win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
});
// A turn ended out of sight, with notifications on: Freehand's own card (notice.js), which needs no signature.
const notices = createNotices({ BrowserWindow, screen, platform: process.platform, onOpen(id) {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
  if (id) tell("session", id);
} });
ipcMain.on("notify", (event, title, body, id, look) => {
  if (!trusted(event) || !win || win.isFocused()) return;
  look = look && typeof look === "object" ? look : {};
  void notices.show({ title: String(title || "Freehand").slice(0, 200), body: String(body || "").slice(0, 500),
                      id: String(id || ""), ok: Boolean(look.ok), dark: Boolean(look.dark),
                      lang: String(look.lang || "en").slice(0, 16) });
});
ipcMain.on("notice-resize", (event, height) => notices.resized(event.sender, height));
ipcMain.on("notice-open", (event, id) => notices.clicked(event.sender, id));
ipcMain.on("notice-pointer", (event, over) => notices.pointer(event.sender, over));
ipcMain.on("attention", (event) => {                 // a turn ended while the person was looking elsewhere
  if (!trusted(event) || !win || win.isFocused()) return;
  unseenTurns += 1;
  if (app.dock) app.dock.setBadge(String(unseenTurns));
  else if (process.platform === "win32") {
    // Windows fixes native overlays at the lower right. Compose the window icon for an upper-right count.
    taskbarArt ??= nativeImage.createFromPath(ICON).resize({ width: 128 }).toDataURL();
    win.webContents.send("taskbar-badge", unseenTurns, taskbarArt);
  } else win.flashFrame(true);
});
ipcMain.on("taskbar-badge", (event, count, png) => {
  // Drawing in the renderer takes a round trip. A focus change or another turn can supersede it.
  if (process.platform !== "win32" || !trusted(event) || !win || win.isFocused() || !unseenTurns) return;
  if (count !== unseenTurns || typeof png !== "string" || !png.startsWith("data:image/png;base64,")) return;
  win.setIcon(nativeImage.createFromDataURL(png));
});

// A check of a build is an app of its own: with the app's folder it would find the open app's lock and quit at once,
// reporting nothing, as if it had passed (and bring the open app's window forward).
if (SMOKE) {
  const profile = process.env.FREEHAND_DESKTOP_SMOKE_PROFILE
    || fs.mkdtempSync(path.join(os.tmpdir(), "freehand-smoke-"));
  fs.mkdirSync(profile, { recursive: true });
  app.setPath("userData", profile);
  process.env.FREEHAND_HOME = path.join(app.getPath("userData"), "home");
}
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  if (process.platform === "win32") app.setAppUserModelId("com.microsoft.freehand");

  app.on("second-instance", () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
  app.on("before-quit", () => { app.isQuitting = true; });   // the server and its running turns carry on
  app.on("window-all-closed", () => app.quit());
  app.whenReady().then(async () => {
    if (app.dock && !app.isPackaged) app.dock.setIcon(DOCK_ICON);   // run from source, the Dock would show Electron's
    buildMenu();
    await launchWithRecovery();
  });
}

function recoveryPath(scope = recoveryScope) {
  if (!scope || scope !== recoveryScope) throw new Error("Draft recovery data folder changed.");
  return path.join(app.getPath("userData"), `draft-recovery-${scope}.json`);
}
async function saveBeforeClose(window) {
  let timer;
  try {
    await Promise.race([
      window.webContents.executeJavaScript("keepDraft(); saveDrafts(); window.freehandStorage?.backupReady?.()"),
      new Promise((resolve) => { timer = setTimeout(resolve, 3000); }),
    ]);
  } catch { /* a crashed renderer can still have pending saves already delivered to the main process */ }
  finally { clearTimeout(timer); }
  if (recoveryScope) await recovery.settled(recoveryPath());
}

async function persistDrafts(window, reconnecting = false) {
  if (!window || window.isDestroyed()) throw new Error("No window to save");
  const saved = await window.webContents.executeJavaScript("keepDraft(); saveDrafts(); " + (reconnecting
    ? "document.body.inert = true; notice('Reconnecting to the local service…'); " : "") +
    "(window.freehandStorage?.ensureSaved?.() ?? window.freehandStorage?.flush?.())");
  if (saved !== true) throw new Error(menuText("Drafts could not be saved. Keep Freehand open and try again.",
    "草稿尚未保存。请保留 Freehand 窗口并重试。"));
  if (recoveryScope) await recovery.settled(recoveryPath());
}

function trusted(event) {
  try {
    const frame = event?.senderFrame;
    return event?.sender === win?.webContents && Boolean(frame && !frame.parent
      && new URL(frame.url).origin === allowedOrigin);
  } catch { return false; }
}
function assertTrusted(event) {
  if (!trusted(event)) throw new Error("Untrusted window");
}
async function callService(route, body, url = address) {
  const base = new URL(url);
  const result = await fetch(base.origin + route, { method: body === undefined ? "GET" : "POST",
    headers: { Authorization: `Bearer ${base.searchParams.get("token")}`, "Content-Type": "application/json" },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }), redirect: "error",
    signal: AbortSignal.timeout(10000) });
  const data = await result.json();
  if (!result.ok) throw new Error(data.error || "The local service refused this operation.");
  return data;
}
async function replayRecovery() {
  const url = address;
  recoveryScope = "";
  unassignedBackup = false;
  try {
    const { scope } = await callService("/api/workbench/state-scope", undefined, url);
    if (url !== address || !/^[0-9a-f]{64}$/.test(scope)) throw new Error("Missing recovery scope.");
    recoveryScope = scope;
    const small = { ...await recovery.read(recoveryPath(scope)) }, batches = [];
    // Match renderer saves. A rejected attachment must not strand another conversation's draft at startup.
    for (const field of ["freehand.draftImages", "freehand.draftFiles"]) {
      const entries = small[field];
      if (!entries || typeof entries !== "object") continue;
      delete small[field];
      for (const [id, value] of Object.entries(entries)) batches.push({ [field]: { [id]: value } });
    }
    if (Object.keys(small).length) batches.unshift(small);
    recoveryPending = false;
    for (const changes of batches) {
      if (url !== address || recoveryScope !== scope) throw new Error("Draft recovery data folder changed.");
      try {
        await callService("/api/workbench/state", { changes, scope }, url);
        await recovery.ack(recoveryPath(scope), changes);
      } catch (error) {
        recoveryPending = true;
        if (error.name === "TimeoutError" || error.name === "TypeError") break;
      }
    }
  } catch {
    recoveryPending = true;
  }
  try {
    const legacy = path.join(app.getPath("userData"), "draft-recovery.json");
    unassignedBackup = Object.keys(await recovery.read(legacy)).length > 0;
  } catch { unassignedBackup = true; }
}
async function restartService(stop = true, bin = serviceBin) {
  if (restarting) return restarting;
  restarting = (async () => {
    const hash = win ? new URL(win.webContents.getURL()).hash : readState().session || "";
    if (win) await persistDrafts(win, true);
    if (stop && address) {
      await callService("/api/shutdown", {});
      await new Promise((resolve) => setTimeout(resolve, 750));
    }
    const server = await startServer(bin);
    serviceStale = server.stale;
    if (server.stale && server.url === address) {
      showServiceUpdate();
      return;                                         // it became busy again: leave its page and stream in place
    }
    address = server.url;
    allowedOrigin = new URL(address).origin;
    await replayRecovery();
    if (win) await win.loadURL(address + hash);
  })();
  try { await restarting; } finally {
    restarting = null;
    if (win) win.webContents.executeJavaScript("document.body.inert = false").catch(() => {});
  }
}
async function launchWithRecovery() {
  let error = "", selected = null;
  while (true) {
    serviceBin = selected || findFreehand();
    if (serviceBin) {
      try {
        serviceBin = await stagePortableCli(serviceBin);
        const server = await startServer(serviceBin);
        if (selected) remember({ cli: selected });
        address = server.url;
        serviceStale = server.stale;
        await replayRecovery();
        createWindow(address + (readState().session || ""));
        keepServer(serviceBin);
        if (!DEVELOPMENT && !SMOKE) setTimeout(() => checkUpdates(), 15000);
        return;
      } catch (failure) { error = failure.message; }
    } else error = "The bundled CLI is missing. Reinstall Freehand, or choose an existing CLI for development.";
    if (SMOKE) {
      console.error(error);
      app.exit(1);
      return;
    }
    const answer = await dialog.showMessageBox({ type: "error", title: "Freehand recovery",
      message: "The local service could not start",
      detail: error + "\n\nConversations and credentials were not removed.",
      buttons: ["Retry", "Choose CLI…", "Open data folder", "Installation help", "Quit"], defaultId: 0, cancelId: 4 });
    if (answer.response === 4) { app.quit(); return; }
    if (answer.response === 1) {
      const chosen = await dialog.showOpenDialog({ title: "Choose the freehand executable", properties: ["openFile"] });
      if (!chosen.canceled && chosen.filePaths[0]) selected = chosen.filePaths[0];
    }
    if (answer.response === 2) await shell.openPath(process.env.FREEHAND_HOME || path.join(os.homedir(), ".freehand"));
    if (answer.response === 3) await dialog.showMessageBox({ type: "info", message: "Development installation",
      detail: "Released builds include the CLI. For a source checkout, install it with:\n\n" + INSTALL });
  }
}
ipcMain.handle("file-thumbnail", async (event, file) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  // Ask the OS for a thumbnail, never launch the file or a document application. Unsupported types stay as icons.
  if (!["darwin", "win32"].includes(process.platform) || typeof file !== "string" || file.includes("\0")
    || !path.isAbsolute(file) || /^(?:\\\\|\/\/)/.test(file)
    || !/\.(pdf|xlsx?|ods|docx?|odt|pptx?|odp|pages|numbers|key)$/i.test(file)) return "";
  try {
    const stat = await fs.promises.stat(file);
    if (!stat.isFile() || stat.size > 64_000_000) return "";
    const image = await nativeImage.createThumbnailFromPath(file, { width: 320, height: 180 });
    return image.isEmpty() ? "" : image.toDataURL();
  } catch { return ""; }
});
ipcMain.handle("save-as", async (event, name) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  const result = await dialog.showSaveDialog(win, { defaultPath: path.basename(String(name || "artifact")) });
  // The dialog itself asked about replacing an existing file; the page needs to know it happened.
  return result.canceled || !result.filePath
    ? null : { path: result.filePath, existed: fs.existsSync(result.filePath) };
});
ipcMain.handle("restart-service", async (event) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  await restartService(true);
  return { ok: true };
});
ipcMain.handle("save-ui-state", (event, changes, scope) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  return recovery.save(recoveryPath(scope || ""), changes);
});
ipcMain.handle("ack-ui-state", (event, changes, scope) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  return recovery.ack(recoveryPath(scope || ""), changes);
});
let installedUpdates = null;
async function checkUpdates(force = false) {
  if (DEVELOPMENT) return { message: menuText("Updates are available in installed releases, not development builds.",
    "开发版本请通过项目源码更新。") };
  if (!installedUpdates) {
    require("electron").autoUpdater?.on("before-quit-for-update", () => { quittingForUpdate = true; });
    const metadata = require("./package.json");
    let packageType = process.env.APPIMAGE ? "AppImage" : "";
    if (process.platform === "win32" && process.env.PORTABLE_EXECUTABLE_FILE) packageType = "portable";
    if (process.platform === "linux" && !packageType) {
      try { packageType = fs.readFileSync(path.join(process.resourcesPath, "package-type"), "utf8").trim(); }
      catch { /* unpacked Linux builds use manual downloads */ }
    }
    const { createUpdates, prepareMacInstall } = require("./updates");
    installedUpdates = createUpdates({ currentVersion: app.getVersion(),
      text: menuText,
      channel: metadata.freehandUpdateChannel, macSigned: metadata.freehandMacSigned === true,
      windowsSigned: metadata.freehandWindowsSigned === true || metadata.freehandWindowsSigned === "true",
      platform: process.platform, arch: app.runningUnderARM64Translation ? "arm64" : process.arch, packageType,
      getUpdater: () => require("electron-updater").autoUpdater,
      showDialog: (options) => dialog.showMessageBox(win, options), openExternal: (url) => shell.openExternal(url),
      callService, prepareInstall: () => prepareMacInstall(require("electron").autoUpdater),
      recoverService: () => restartService(false), saveDrafts: () => persistDrafts(win),
      // "Later" keeps this version quiet until the person asks, or a newer one appears.
      isPostponed: (version) => readState().updatesPostponed === version,
      postpone: (version) => remember({ updatesPostponed: version }),
    });
  }
  return installedUpdates(force);
}
ipcMain.handle("check-updates", (event) => {
  if (!trusted(event)) throw new Error("Untrusted window");
  return checkUpdates(true);          // the page's button is a person asking now
});

// The page's theme can differ from the system's: the window's buttons on Windows are drawn in the page's ink.
ipcMain.on("title-bar", (event, symbolColor) => {
  if (!trusted(event) || process.platform !== "win32" || typeof symbolColor !== "string"
    || !/^#[0-9a-f]{6}$/i.test(symbolColor)) return;
  win.setTitleBarOverlay({ color: TITLE_BAR_CLEAR, symbolColor, height: TITLE_BAR_HEIGHT });
});

ipcMain.handle("set-shortcuts", (event, keys) => {
  if (!trusted(event) || !keys || typeof keys !== "object") throw new Error("Untrusted shortcut request");
  const allowed = new Set(["new", "switcher", "settings", "sidebar", "files", "git", "terminal", "tasks", "health",
    "panel"]);
  const values = Object.values(keys);
  const entries = Object.entries(keys);
  if (new Set(values).size !== values.length || entries.some(([key, value]) => !allowed.has(key)
    || typeof value !== "string" || !/^(?:Mod\+)?(?:Alt\+)?(?:Shift\+)?[A-Z0-9,./;`=-]$/.test(value)
    || !value.includes("+") || ["Mod+Q", "Mod+W", "Mod+R", "Mod+L", "Mod+T", "Mod+C", "Mod+V", "Mod+X",
      "Mod+Z", "Mod+A"].includes(value))) throw new Error("Invalid or conflicting shortcut");
  const state = readState(), previous = state.shortcuts || {};
  const unchanged = Object.keys(previous).length === entries.length
    && entries.every(([key, value]) => previous[key] === value);
  if (unchanged) return;
  remember({ shortcuts: keys });
  buildMenu({ ...state, shortcuts: keys });
});
