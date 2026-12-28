# Freehand desktop

A window around `freehand web`. The Electron shell has no agent logic: released builds include the CLI, while a
development checkout prefers its own `.venv` CLI, then an installed `freehand`. It asks for the background server
(`freehand web --background`, which starts one when there
is none) and shows its page. Sessions, settings and credentials are the ones the terminal uses (`~/.freehand`), so
a session started in one can be continued in the other.

The server outlives the app: quitting the app, or closing its window, leaves running turns running, and opening it
again shows them where they are. It is found through `~/.freehand/web.json` (address and token, readable by your
account only), ends by itself after ten minutes with nothing running and no window open, and is replaced by the
next start when Freehand was updated, unless something is running in it.

```
desktop app (Electron)  ──asks──▶  freehand web --background  ──▶  http://127.0.0.1:<port>/?token=…
        │                                   │
        └──────── shows the page ◀──────────┘   src/freehand/web/ (the same page a browser gets)
```

The app starts in **No project** when no folder was selected before. Each new session then gets a persistent
working directory under `~/.freehand/workspaces/`; reopening a session keeps its files. Select a project or
**No project** in the sidebar to switch. The selection is remembered across app restarts.
You can also drag a folder from File Explorer, Finder, or your file manager onto **Projects** to open it.

Local Markdown file links in replies open in the default application. The adjacent `⋯` or right-click menu
provides **Show in Finder**, **Open in Preview** (PDFs and images on macOS), **Download**, and **Copy path**.
These actions use the shared local server API, so they also work in `freehand web`; no new desktop bridge is needed.

## Supported platforms

The language setting switches the native application menu between Chinese and English on Windows only.
On macOS and Linux, changing the interface language leaves the native menu unchanged.

Desktop builds target **macOS (Apple Silicon and Intel)**, **Linux x64** and **Windows x64**. The release workflow
builds on native macOS runners and Ubuntu 24.04. Local Windows builds produce an NSIS installer and a portable `.exe`.
RPM packages are intended for Fedora users; the build matrix does not test every Linux distribution.
Linux ARM64 desktop builds are not covered by the release matrix.
The CLI, web interface and desktop app support Windows 10 1809+ natively; WSL2 is no longer needed (it remains a
supported Linux environment, but WSL2 desktop GUI builds are not a release target). The published 0.1.1 macOS previews are ad-hoc signed, not Developer ID signed/notarized;
install them manually. See the update and release requirements below.

## Install the RPM on Fedora

Download the `freehand-desktop-VERSION.x86_64.rpm` asset from
[GitHub Releases](https://github.com/microsoft/FreeHand/releases) when available, replacing `VERSION` below with
that release's version. Install it with dnf so dependencies and installed files are managed by the system:

```sh
sudo dnf install ./freehand-desktop-VERSION.x86_64.rpm
rpm -q freehand-desktop                  # show the installed version
sudo dnf remove freehand-desktop         # uninstall the app
```

Launch **Freehand** from your desktop's application menu. The package includes the CLI; no separate Python or Node
installation is needed. A newer downloaded RPM can be installed with the same `dnf install ./...rpm` command.
These are standalone release assets, not a configured dnf repository. Uninstalling the package does not delete your
sessions and credentials in `~/.freehand`.

## Run from source

Needs Node 22.12 or later and `freehand` installed (`freehand --version` works in a terminal).

```bash
cd desktop
npm install
npm start          # FREEHAND_BIN=/path/to/freehand npm start   uses a particular build
npm run smoke      # loads the page in a hidden window, prints one JSON line about it, quits
```

`npm start` reads UI files from this checkout's `src/freehand/web/`, including when the background service is busy
and still running an older build. Reopen or reload the window after UI edits. Authentication and API requests still
go to the shared service, so running turns and terminals keep working. Packaged apps use their bundled UI snapshot;
Python/backend edits take effect when the service can restart after its running work finishes.

`FREEHAND_DESKTOP_SHOT=/path/to/window.png npm run smoke` also saves a picture of the window.
To check a Windows package after building it, pass the app or portable executable to `npm run smoke -- <path>`.

## Build the app

```bash
npm run app        # desktop/dist/mac-arm64/Freehand.app (or the unpacked app for your system); no installer
```

`npm run app` is a development build: macOS uses an ad-hoc signature with hardened runtime disabled so Electron's
frameworks can load without a Developer ID team. Do not distribute this build as a signed release.
A reply that finishes while the app is in the background is announced by Freehand's own card in the top right
corner (`notice.js`, `notice.html`), not a system notification: macOS delivers none to a build without an Apple
team signature. A click on the card opens its session. These cards are on by default. Turn them off under
**Settings → General → Notifications → When a reply is ready** without disabling the Dock or taskbar count.

## Build installers

Build on the target OS/architecture so the bundled CLI matches Electron. Linux builds also need `rpmbuild` and xz:
install `rpm xz-utils` with apt on Ubuntu, or `rpm-build xz` with dnf on Fedora. The release workflow installs these
build tools on its Ubuntu x64 runner. It bundles uv-managed Python 3.12 rather than the runner's system Python
and checks the bundled CLI on Debian 12 (glibc 2.36) before creating installers. This check covers the CLI,
not Electron or the desktop environment. To reproduce the build locally on Linux, export `UV_MANAGED_PYTHON=1`
and `UV_PYTHON=3.12` before syncing the environment and building.

```bash
npm run dist       # dmg/zip on macOS, AppImage/deb/rpm on Linux, NSIS/portable on Windows, in desktop/dist/
```

On Windows, `bundle:cli` selects Python 3.12 on x64 and Python 3.13 on ARM64.

```powershell
npm run bundle:cli      # desktop/runtime/freehand/freehand.exe
npm run dist -- --win   # desktop/dist/Freehand-<version>-x64.exe and -portable.exe
```

The macOS disk image opens as a window with the slogan above `Freehand.app` and the `Applications` link. The slogan
is the background picture, `build/dmg-background.tiff`, and Finder gives the window the picture's size. The picture
is a dot file in the volume, so `dmg.contents` also gives it a place below the window: a Finder that shows hidden
files would otherwise lay it out beside the application. The volume has no icon of its own for the same reason.
The two icons sit high enough to stay in view when Finder adds its tab, path and status bars to the window.

`build/icon.png` is the logo's square icon, edge to edge, for Linux and Windows; `build/icon.ico` is the same
icon at 16–256 px for the Windows executable and installer. `build/icon-mac.png` is the same
icon at 824 of 1024 pixels with a soft shadow, the margin every macOS icon has: without it the Dock's icon looks
larger than its neighbours. They are generated from `src/freehand/web/favicon.svg`, and the disk image's background
from the welcome page's lettering, `src/freehand/web/welcome-tagline.svg`;
regenerate them from the repository root with `uv run --no-project desktop/scripts/render-icons.py`.

For signed distribution, supply your Developer ID and notarization credentials and run the explicit release
workflow described below. Locally built installers default to the preview channel and manual macOS updates;
merely building an installer does not establish a working public update feed.

## What the app adds to the page

`preload.js` gives the page a small `window.freehandDesktop`:

- `pickFolder()`: the system's folder dialog, for "Open another folder…" (in a browser that asks for a path
  instead). The folder is where the app starts next time.
- `lastFolder()` and `rememberFolder(folder)`: read and save the selected project, with `null` for **No project**.
- `onCommand(listener)`: the application menu. File has New Session (`⌘N`), Open Folder… (`⌘O`) and Go Anywhere
  (`⌘K`, the same switcher as the page); Settings… (`⌘,`) is in the app menu on macOS and in File elsewhere.
- `attention()`: when a turn ends in the background, the macOS Dock and Windows taskbar show a count on the app
  icon (up to `99+` on Windows). On Linux the taskbar entry flashes. Returning to the window clears the reminder.

On macOS the window has no title bar: its buttons sit over the sidebar and the top edge of the page drags the
window. The window's size and place are remembered. Links open in the default browser; the window never navigates
away from the local page.

## Self-contained workbench builds

Release packages include a frozen Python CLI under `Resources/freehand/`; end users do not need Python, uv,
Node or a separately installed `freehand`. `FREEHAND_BIN` still overrides it for development. Building from source
requires uv, Node and the target OS/architecture:

```sh
cd desktop
npm ci
npm run app                 # bundle CLI, then unpacked Electron app
npm run dist                # bundle CLI, then installers
```

`bundle:cli` installs the runtime and `desktop-build` dependencies from `uv.lock` in an isolated environment.
PyInstaller collects the CLI and its resources from this checkout. Each bundle includes `python-dependencies.json`
with the build environment's packages, Python version and lockfile SHA-256.
`npm run app` supplies development-only signing flags via `scripts/dev-app.js`. `npm run dist` does not use them:
release installers keep hardened runtime and notarization enabled. Do not distribute a development build as a release.

### Release and update channels

The manual **Desktop release** workflow builds native macOS arm64/x64 and Linux artifacts. Signed macOS builds fail
closed without `MAC_CSC_LINK`, `MAC_CSC_KEY_PASSWORD`, `APPLE_API_KEY_CONTENT`, `APPLE_API_KEY_ID`, and
`APPLE_API_ISSUER` secrets. The key is materialized in a restricted temporary file, not printed. The workflow verifies
code signing and notarization before accepting signed artifacts. `allow_unsigned=true` is an explicit exception for
**preview** builds only; stable builds cannot use it.

`channel` is embedded in the installed application:

- **preview** (default): discovers public GitHub releases including prereleases, even when their version is plain
  `0.2.0` rather than `0.2.0-beta.1`. Discovery considers the latest 100 releases and compares Semantic Versions.
- **stable**: uses GitHub's latest stable release and excludes both GitHub prereleases and prerelease version strings.

Neither channel installs an older or equal version. A channel is selected at build time, not inferred from the version
suffix. There is no periodic background polling or download without confirmation. Downloading alone does not
opt into installation on ordinary app quit.

Publishing is an explicit workflow input and creates **one draft** after the shared CI checks and all three native
builds succeed. The publishing job checks file hashes/sizes, combines both macOS architectures into `latest-mac.yml`,
keeps AppImage, deb and RPM entries in `latest-linux.yml`, and uploads installers, ZIPs, blockmaps, metadata and desktop
checksums together. It refuses to overwrite an existing release or a tag on another commit. Review the draft, keep its
prerelease flag consistent with `channel`, and test it before publishing. See [releasing](../docs/releasing.md).
The official repository is fixed in `updates.js` and `scripts/release-updates.js`; forks must change these as well as
`package.json` before distributing their own installers.

### Checking and installing updates

Use **Settings → Help → Check for updates** in an installed release. Installed builds also check once shortly after
startup; development windows do not check.

- Signed Mac applications use the ZIP for Apple Silicon or Intel (including Apple Silicon running under Rosetta).
  The current app and the target must be marked signed. Native macOS validation is completed **before** the local
  service is stopped; it is not disabled or bypassed. Updates must retain the same signing identity.
- Ad-hoc signed Mac previews offer the matching official DMG download instead of promising an in-place update.
  Missing/unsupported packages link to the release page, never a package for another architecture.
- Installed Linux x64 AppImage/deb builds use their matching native updater. Unpacked builds use manual downloads.
- RPM builds offer the matching RPM download for manual installation with dnf; they do not switch package formats.
- Downloading and restarting each require a separate confirmation. **Later** keeps the downloaded update ready for
  another check during the current app session, without another download. Across app restarts, electron-updater's
  cache is reused and verified after checking the feed again; the app never silently installs a cached update.
- Running tasks or integrated terminals block installation. Draft saving and service shutdown must succeed first;
  errors leave the app open. An installer rejection after shutdown attempts to reconnect the local service, with
  **Service Health & Recovery** available if that fails. Discovery failures are not reported as “up to date”.

**Bootstrapping old previews:** 0.1.0/0.1.1 already shipped with the old updater. Install the first release containing
this update-chain fix manually; changing the workflow cannot repair code in those installed copies. Developer ID
credentials and a signed-to-signed upgrade test on clean target machines are still required before claiming that
macOS automatic updates have shipped successfully. The offline checks do not substitute for that test.

The app offers startup retry, a development CLI picker, data-folder access, and **Help → Service Health & Recovery**.
The server stores drafts/preferences independently of the HTTP port. Desktop changes also have a private local
write-ahead backup until the service acknowledges them. Service restart preserves saved conversations and drafts.
The service refuses a restart while a model turn or integrated terminal is active. The recovery copy is in Electron's
user-data folder. The service stores sessions and credentials under `FREEHAND_HOME` (normally `~/.freehand`).
Closing the desktop window waits for pending backup writes. If the local service cannot restore a draft backup at
startup, Freehand opens the conversation and keeps the backup available for a later recovery attempt.

See [the workbench guide](../docs/workbench.md) for all panels and their safety/compatibility boundaries.
