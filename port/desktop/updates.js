// Release discovery is separate from installation: preview releases need not have a prerelease SemVer suffix.
const semver = require("semver");
const UPSTREAM = "microsoft/FreeHand";
const WINDOWS_PORT = require("./package.json").freehandWindowsRepository
  || require("./scripts/windows-publish").extraMetadata.freehandWindowsRepository;
const releaseRoot = (platform) => `https://github.com/${platform === "win32" ? WINDOWS_PORT : UPSTREAM}/releases`;

async function publishedReleases(channel, request = fetch, platform = process.platform) {
  if (!["preview", "stable"].includes(channel)) throw new Error("Invalid update channel");
  const API = `https://api.github.com/repos/${platform === "win32" ? WINDOWS_PORT : UPSTREAM}/releases`;
  const response = await request(channel === "stable" ? `${API}/latest` : `${API}?per_page=100`, {
    headers: { Accept: "application/vnd.github+json", "User-Agent": "Freehand-desktop" },
    signal: AbortSignal.timeout(20000),
  });
  if (response.status === 404 && channel === "stable") return [];
  if (!response.ok) throw new Error("Release discovery failed");
  const data = await response.json();
  if (channel === "stable") return [data];
  if (!Array.isArray(data)) throw new Error("Invalid release response");
  return data;
}

function latestRelease(releases, current, channel) {
  if (!semver.valid(current) || !["preview", "stable"].includes(channel)) throw new Error("Invalid update settings");
  return releases.filter((release) => {
    const version = typeof release.tag_name === "string" ? release.tag_name.slice(1) : "";
    return !release.draft && release.tag_name === `v${version}` && semver.valid(version) === version
      && (channel === "preview" || (!release.prerelease && !semver.prerelease(version)))
      && semver.gt(version, current);
  }).sort((a, b) => semver.rcompare(a.tag_name.slice(1), b.tag_name.slice(1)))[0] || null;
}

function installerNames(version, platform, arch, packageType) {
  if (platform === "darwin" && arch === "arm64") return [`Freehand-${version}-arm64.dmg`];
  if (platform === "darwin" && arch === "x64") return [`Freehand-${version}.dmg`];
  // The NSIS installer; a portable build cannot replace itself, so only its download link is offered.
  if (platform === "win32" && ["x64", "arm64"].includes(arch)) {
    return [`Freehand-${version}-${arch}${packageType === "portable" ? "-portable" : ""}.exe`];
  }
  if (platform === "linux" && arch === "x64") {
    if (packageType === "deb") return [`freehand-desktop_${version}_amd64.deb`];
    if (packageType === "rpm") return [`freehand-desktop-${version}.x86_64.rpm`];
    return [`Freehand-${version}.AppImage`];
  }
  return [];
}

function installerURL(release, platform, arch, packageType) {
  const names = installerNames(release.tag_name.slice(1), platform, arch, packageType);
  for (const name of names) {
    const url = `${releaseRoot(platform)}/download/${release.tag_name}/${encodeURIComponent(name)}`;
    if (release.assets?.some((asset) => asset.name === name && asset.browser_download_url === url)) return url;
  }
  return null;
}

// With autoInstallOnAppQuit=false, downloading the ZIP does not yet ask Squirrel to validate/stage it.
// Wait for the native confirmation before stopping the local service, without enabling install-on-quit.
function prepareMacInstall(nativeUpdater, timeoutMs = 120000) {
  return new Promise((resolve, reject) => {
    const finish = (error) => {
      clearTimeout(timer);
      nativeUpdater.removeListener("update-downloaded", done);
      nativeUpdater.removeListener("error", fail);
      if (error) reject(error); else resolve();
    };
    const done = () => finish(), fail = (error) => finish(error);
    const timer = setTimeout(() => fail(new Error("Native update validation timed out")), timeoutMs);
    nativeUpdater.once("update-downloaded", done);
    nativeUpdater.once("error", fail);
    try { nativeUpdater.checkForUpdates(); } catch (error) { fail(error); }
  });
}

function createUpdates({ currentVersion, channel, platform, arch, packageType, macSigned, windowsSigned,
  getUpdater, showDialog, openExternal, callService, saveDrafts, prepareInstall, recoverService,
  releases = publishedReleases, text = (en) => en, isPostponed = () => false, postpone = () => {} }) {

  // "Later" means until the next version: remembering it keeps the startup check from asking on every launch.
  const postponed = (version) => !version ? false : isPostponed(version);
  const updateChannel = platform === "win32" ? `latest-${arch}` : "latest";
  let pending = null, ready = null, autoUpdater = null, failed = false, prepared = false;

  function updater() {
    if (!autoUpdater) {
      autoUpdater = getUpdater();
      autoUpdater.logger = null;
      autoUpdater.autoDownload = false;
      autoUpdater.autoInstallOnAppQuit = false;
      autoUpdater.allowPrerelease = channel === "preview";
      autoUpdater.channel = updateChannel;
      if (platform === "win32") autoUpdater.disableWebInstaller = true;
      // Setting channel enables downgrades in electron-updater, so override it afterwards.
      autoUpdater.allowDowngrade = false;
      autoUpdater.on("error", () => { failed = true; ready = null; });
    }
    return autoUpdater;
  }

  async function manual(release, reason) {
    const url = installerURL(release, platform, arch, packageType);
    const version = release.tag_name.slice(1);
    const detail = url ? text("Download the installer for this computer, then install it manually.",
      "请下载适合这台电脑的安装包，然后手动安装。")
      : text("No matching installer was found. Open the release page to review supported platforms.",
        "未找到匹配的安装包。可打开发布页面查看支持的平台。");
    const answer = await showDialog({ type: "info",
      message: text(`Freehand ${version} is available`, `发现新版本 Freehand ${version}`), detail: `${reason}\n${detail}`,
      buttons: [url ? text("Open installer download", "下载安装包") : text("Open release page", "打开发布页面"),
        text("Later", "稍后")], cancelId: 1 });
    if (answer.response !== 0) {
      postpone(version);
      return { message: text("Update postponed.", "已推迟更新。") };
    }
    await openExternal(url || `${releaseRoot(platform)}/tag/${release.tag_name}`);
    return { message: text("Opened the official download. Finish tasks and close Freehand before replacing the app.",
      "已打开官方下载。更新前请等待任务完成并退出 Freehand。") };
  }

  async function install() {
    const release = ready;
    let stopped = false;
    const version = ready.tag_name.slice(1);
    const answer = await showDialog({ type: "info",
      message: text(`Freehand ${version} is ready`, `Freehand ${version} 已准备好安装`),
      detail: text("Installation waits until tasks and integrated terminals are finished.",
        "请等待任务完成并关闭集成终端后再安装。"),
      buttons: [text("Restart and install", "重启并安装"), text("Later", "稍后")], cancelId: 1 });
    if (answer.response !== 0) return {
      message: text("Update downloaded. Check for updates again when ready to install.", "更新已下载。准备安装时，请再次检查更新。"),
    };
    try {
      const health = await callService("/api/ping");
      if (health.busy !== false) {
        return { message: text("Finish running tasks and close integrated terminals before installing.",
          "请等待运行中的任务完成，并关闭集成终端后再安装。") };
      }
      if (platform === "darwin" && !prepared) {
        await prepareInstall();
        prepared = true;
      }
      if (failed || !ready) throw new Error("Update is no longer ready");
      try {
        await saveDrafts();
      } catch {
        return { message: text("Drafts could not be saved. Keep Freehand open and try installing again.",
          "草稿尚未保存。请保留 Freehand 窗口，稍后再安装更新。") };
      }
      await callService("/api/shutdown", {});
      stopped = true;
      updater().quitAndInstall(false, true);
      if (failed) throw new Error("Installer refused the update");
      return { message: text("Restarting to install the update.", "正在重启并安装更新。") };
    } catch {
      if (stopped) {
        try { await recoverService(); } catch { /* the existing Service Health panel offers recovery */ }
      }
      if (!ready) return manual(release,
        text("Update verification or installation failed. No automatic update was installed.", "更新验证或安装失败。请手动安装更新。"));
      return { message: text("Installation could not start. Your update is kept; check Service Health and try again.",
        "无法启动安装。已保留下载的更新，请检查服务状态后重试。") };
    }
  }

  async function check(force = false) {
    if (ready) return install();
    const release = latestRelease(await releases(channel, undefined, platform), currentVersion, channel);
    if (!release) return { message: text(`You're up to date on the ${channel} channel.`,
      `当前已是${channel === "preview" ? "预览" : "稳定"}渠道的最新版本。`) };
    if (!force && postponed(release.tag_name.slice(1))) {
      return { message: text("A newer Freehand is ready. Use Check for Updates when you are ready.",
        "有新版本可用。准备好后请使用“检查更新”。") };
    }
    const windowsManual = platform === "win32" && (!windowsSigned || packageType === "portable");
    if ((platform === "darwin" && !macSigned) || windowsManual
      || (platform === "linux" && !["AppImage", "deb"].includes(packageType))
      || !installerNames(release.tag_name.slice(1), platform, arch, packageType).length) {
      return manual(release, platform === "darwin"
        ? text("This Mac build cannot install updates in place: a Developer ID signature is required.",
          "此 macOS 构建需要 Developer ID 签名才能直接安装更新。")
        : platform === "win32" && packageType === "portable"
          ? text("Download and replace the portable executable after closing Freehand.",
            "请退出 Freehand 后下载并替换便携版可执行文件。")
        : platform === "win32"
          ? text("This Windows preview is not signed, so it updates from the official installer.",
            "此 Windows 预览版未签名，需通过官方安装包更新。")
          : text("This package cannot install updates in place.", "此安装包需要手动更新。"));
    }
    try {
      failed = false;
      const engine = updater();
      // Pin the metadata and downloads to the selected release, not GitHub's stable-only /latest redirect.
      engine.setFeedURL({ provider: "generic", url: `${releaseRoot(platform)}/download/${release.tag_name}/`,
        channel: updateChannel, useMultipleRangeRequest: false });
      const found = await engine.checkForUpdates();
      if (!found || found.updateInfo.version !== release.tag_name.slice(1)) throw new Error("Missing update metadata");
      if (platform === "darwin" && found.updateInfo.freehandMacSigned !== true) {
        return manual(release,
          text("This release is not marked Developer ID signed; automatic installation is disabled.",
            "此版本未标记为使用 Developer ID 签名。请手动安装更新。"));
      }
      const version = release.tag_name.slice(1);
      const expected = platform === "darwin"
        ? `Freehand-${version}${arch === "arm64" ? "-arm64" : ""}-mac.zip`
        : installerNames(version, platform, arch, packageType)[0];
      if (platform === "win32" && (found.updateInfo.files?.length !== 1
        || !installerURL(release, platform, arch, packageType))) {
        throw new Error("Windows release metadata does not identify the matching installer.");
      }
      // MacUpdater otherwise permits an Intel fallback when a broken feed omits the Apple Silicon ZIP.
      if (!found.updateInfo.files?.some((file) => file.url === expected && typeof file.sha512 === "string")) {
        throw new Error("Missing update for this architecture and package");
      }
      if (found.isUpdateAvailable === false) {
        return manual(release, text("This update cannot be installed automatically on this system.",
          "请在此系统上手动安装更新。"));
      }
      const answer = await showDialog({ type: "info",
        message: text(`Freehand ${version} is available`, `发现新版本 Freehand ${version}`),
        detail: text("Download the update? You will be asked again before restarting to install.",
          "要下载更新吗？重启安装前会再次确认。"),
        buttons: [text("Download", "下载"), text("Later", "稍后")], cancelId: 1 });
      if (answer.response !== 0) {
        postpone(version);
        return { message: text("Update postponed.", "已推迟更新。") };
      }
      await engine.downloadUpdate();
      if (failed) throw new Error("Update download failed");
      ready = release;
      prepared = false;
    } catch {
      return manual(release, text("Automatic update failed. Check your connection or use the official installer.",
        "自动更新失败。请检查网络连接，或使用官方安装包。"));
    }
    return install();
  }

  return function checkUpdates(force = false) {
    if (!pending) pending = check(force).catch(() => ({
      message: text("Update check failed. Check your connection and try again; no update was installed.",
        "检查更新失败。请检查网络连接后重试。"),
    })).finally(() => { pending = null; });
    return pending;
  };
}

module.exports = { createUpdates, publishedReleases, latestRelease, installerNames, installerURL, prepareMacInstall };
