# Freehand on Windows

Freehand targets Windows 10 1809 (build 17763) or later on x64, and Windows 11 on ARM64. The CLI, web and desktop
app use the same code as on macOS and Linux. This page describes what changes on Windows and what to do when a
terminal or a command does not behave as expected.

## Install

From the root of the Windows port checkout (PowerShell):

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

`install.ps1` checks for Git for Windows (and offers `winget install --id Git.Git` when it is missing), installs
[uv](https://docs.astral.sh/uv/) when needed, then installs Freehand from the checkout with its own Python 3.12:

```powershell
uv tool install --python 3.12 .
```

To install a different checkout:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallSpec D:\src\FreeHand
```

To refresh a Windows CLI installation, close running Freehand CLI and web processes, then run `install.ps1` from the
updated checkout. This refreshes the installed files even when the upstream version number is the same. `freehand doctor`
checks Git, the shell, credentials, ConPTY, proxy settings and disk usage.

`freehand update` checks the Windows port's GitHub releases and shows the newest published numeric version and its
release page. For a standalone installation it prints a uv command pinned to that release's source tag. Run it
once the current CLI and background service have exited, so Windows can replace the executable. The check leaves the
installed tool in place if release discovery fails. A CLI bundled with the desktop app points to the desktop download.

The installer refuses to run while a `freehand.exe` from the uv tool directory is still running: Windows cannot replace
a running image, and the background service outlives the terminal or window that started it. Quit Freehand, close its
integrated terminals and stop that service, then run the installer again.

## The `bash` tool

The harness keeps one tool, named `bash`, because its commands are the shell language the model knows best. On Windows
the tool runs through **Git for Windows' bash**, not WSL: the working directory and the files the model edits are the
native ones on this side of the VM boundary.

`bash` is found in this order:

1. `FREEHAND_BASH` (an explicit path to `bash.exe`);
2. `bash` on `PATH`, except the WSL launcher in `System32`/`WindowsApps`;
3. Git for Windows registry entries, Bash alongside a `git.exe` on `PATH`, standard installer locations, and a
   `Git` folder at the root of a fixed drive.

If no bash is found, the tool runs **PowerShell** (`pwsh` when installed, else Windows PowerShell) and the runtime
description tells the model so. Install Git for Windows for POSIX commands (`ls`, `grep`, `sed`, `&&`, heredocs,
nohup, …). `FREEHAND_SHELL=bash|powershell|cmd` chooses explicitly. When Bash is explicitly selected, commands
report missing Bash and point to `FREEHAND_BASH`.

Git Bash command output uses UTF-8. For commands in a hidden Windows console and for the line-mode terminal,
Freehand uses the console OEM code page for PowerShell 7, Windows PowerShell 5.1 and cmd.exe. If your code page
cannot represent a character in a line-mode command, try a Git Bash tab or **Open console**. The interactive
ConPTY terminal uses UTF-8 for every shell.

Commands get a process group of their own (and a hidden console), so a timeout or **Esc** stops the command and every
child it started (`taskkill /T /F`). The session's environment is filtered as on other platforms;
`FREEHAND_SESSION`, `FREEHAND_HOME`, `HOME` and `TMPDIR` are translated to `/c/...` form for bash; UNC paths use
`//server/share/...` form.

Commands that would exceed Windows' command-line limit (32767 UTF-16 code units, or cmd.exe's 8191) are written
to a temporary script and run by the same shell, so a long heredoc that writes a report or source file succeeds
in one call instead of failing with `WinError 206`. The script is removed when the command exits; isolated
commands with `FREEHAND_SANDBOX_IMAGE` mount it read-only in the container instead.

Paths the model sees are Windows paths (`D:\work`); inside bash `pwd` is the MSYS form (`/d/work`). Both name the same
place, and the first message says `os: Windows ...` and `shell: bash (Git for Windows)` so the model knows which
conventions to use.

## Isolated model commands

Set `FREEHAND_SANDBOX_IMAGE` before starting Freehand to run model shell commands with Docker Desktop's local Linux
engine. Supply a locally installed image with `/bin/bash` and the project's tools. For example:

```powershell
docker pull debian:bookworm-slim
$env:FREEHAND_SANDBOX_IMAGE = 'debian:bookworm-slim'
freehand
```

Each command gets an unprivileged container, an ephemeral writable temporary directory and one writable bind mount
of the session's workspace. The network and container root writes are disabled. Host model credentials, shell
environment and Freehand state stay outside the container. Use the `/d/...` form of Windows paths in the container.
Avoid workspace links to other host data, and review workspace changes before running them outside isolation.
If the engine, image or mount cannot be used, the command fails. Finish existing desktop or background tasks before
switching modes. The integrated terminal, external console and user-installed hooks are local user actions.

## Interactive terminal

- **Windows Terminal, PowerShell, cmd.exe**: the full-screen interface runs normally. prompt_toolkit uses the Windows
  console API. `freehand doctor` tests ConPTY output separately for the integrated web terminal.
- **Git Bash / mintty**: prompt_toolkit cannot draw on an MSYS pseudo terminal. Freehand recognizes mintty's
  pseudo-terminal pipes and re-runs itself under the `winpty` that ships with Git for Windows, which gives it a real
  console. (`isatty()` is not the test: it is false under mintty for a native program, and true for the NUL device.)
  Set `FREEHAND_NO_WINPTY=1` to opt out, or run `winpty freehand` yourself. If `winpty` is missing, run Freehand from
  Windows Terminal or PowerShell.

## Web terminal

The browser's terminal uses a Windows pseudo console (ConPTY), implemented in `src/freehand/winpty.py` with the
Windows API and no extra package. It needs Windows 10 1809 or later. The child is started with `STARTF_USESTDHANDLES`
so that it takes the pseudo console's handles; without it, a server whose own output is redirected (which is how
Freehand runs) leaves the terminal empty. Some locked-down or remote sessions can still create the pseudo console
without delivering its output. Freehand tests this and provides a command input below the output in line mode. Edit or
paste a command, then press Enter to run it. Shift+Enter inserts a new line, and the Ctrl-C toolbar button interrupts
the running command. Full-screen programs such as `vim` need a working ConPTY.

Use the arrow next to **New terminal** to start a tab with Git Bash, PowerShell 7, Windows PowerShell, or Command
Prompt. The menu lists the shells installed on this machine. Each tab starts in the conversation’s working folder.
In line mode, **Open console** starts a separate Windows console using the current tab’s shell.

`Ctrl+V` (and `Ctrl+Shift+V`) pastes into the terminal on Windows; the key is left to the browser's paste event instead
of being sent as `^V` to the shell. The page's menu Edit▸Paste does the same.

When no working pseudo console is available the terminal runs line-based. Its toolbar Ctrl-C stops the running command
and keeps the shell at its prompt: a Windows job object tracks the commands Git Bash starts, including the ones its fork
emulation reparents out of the process tree, and the job also cleans them up when the terminal closes.

## Locks, snapshots and paths

- Session locks use `msvcrt.locking` on Windows. The lock file lives under `%TEMP%\freehand-locks` (hashed by session),
  not inside the session or the project: a locked file cannot be moved to the trash, and a lock inside a project would
  be picked up by `/undo`'s snapshot repository.
- Settings, snapshots and session locks all use the same cross-platform `FileLock`; Windows has no shared locks, so a
  reader's probe is an exclusive non-blocking one.
- Git metadata written by Freehand (`objects/info/alternates`, `info/exclude`, the workdir marker) uses LF even on
  Windows. Git does not trim a CR from an alternates path.
- A working directory that contains Freehand's own home (`FREEHAND_HOME` inside a project, or a project inside the
  default `~/.freehand`) never snapshots Freehand's files: the snapshot store lives there, so a checkpoint would copy
  the previous checkpoints into itself and grow with every save.
- A file a turn added with the read-only attribute can still be removed by `/undo`: the attribute is cleared first,
  as it must be on Windows.
- Command output from native Windows programs is normalised from CRLF to LF before the model and the interfaces read it.
- Settings and session files are replaced atomically. Windows refuses a rename while a reader has the file open
  (WinError 5/32) where other platforms replace it at once, so a save waits for the reader instead of failing; each
  writer uses a temporary name of its own, so two saves of one session cannot publish each other's bytes.
- File lists and `@` completion display `/` separators on every platform. On Windows you can type either
  `@.\src\main` or `@src/main` to find a file in the project, in both the terminal and the browser.
- Windows encrypts `auth.json` using current-user DPAPI and migrates older stores on access. `freehand doctor`
  checks the ACL of the state directory and the main credential, session, draft and service paths, including a custom
  `FREEHAND_HOME`. For a dedicated folder you own, `freehand doctor --fix-permissions` can restrict those paths to your
  account, Windows SYSTEM and local administrators. The state folder's new inheritance also applies to its children
  that inherit access rules. The command prints the resulting ACL checks. Review independently granted permissions
  on older child files if you have shared those files separately.
- Windows still limits a path to 260 characters unless `LongPathsEnabled` is on (registry
  `HKLM\SYSTEM\CurrentControlSet\Control\FileSystem`, or the Group Policy for long paths) and the program is
  long-path aware. `freehand doctor` reports the setting, so a deep project that fails in Git or Python has a visible
  reason instead of a mysterious `path too long`.

## ACP and MCP

ACP (the editor integration) is supported. Windows Python has no `socket.AF_UNIX`, so the sockets that would be Unix
domain sockets use a loopback `tcp://127.0.0.1:PORT` address with a random token instead: the per-session ACP MCP broker
keeps its token in the session's `.state/acp-mcp.json`, and a persistent MCP daemon (`freehand mcp add --persistent`)
publishes its port and token in a file under `~/.freehand/mcp/`, which the account's profile ACLs protect. Both listen
on `127.0.0.1` only, the token never appears in `config.json`, and clients still reach the servers through
`freehand mcp`. A persistent daemon ends after five idle minutes, as on other platforms, and removes its state file
when it exits; `freehand mcp stop NAME` ends it immediately. If a daemon cannot start, its log (next to the state
file) says why.

A stdio server command may be a `.cmd` or `.bat` shim (the documented `npx` is one): Freehand resolves the name through
`PATH` and `PATHEXT` before starting it, because CreateProcess cannot start the bare name. The same resolution is used
for the editors the file actions open (`code`, `cursor`, `windsurf`, `zed`).

For a bare command name, Freehand searches absolute local directories on `PATH`, skipping the launch directory
and the working folder passed to the lookup. Windows shims can use `.com`, `.exe`, `.bat` or `.cmd` in `PATHEXT`
order. If a tool is missing, add its installation folder to `PATH` and restart Freehand. To run a local MCP
server intentionally, configure its full path. Freehand omits command arguments from startup error messages.

## Computer Use

FreeHand ships a native Windows Computer Use backend (`freehand cua serve`, used by the built-in `computer-use`
MCP preset as `freehand_cua`); DeepSeek Harness is not required. Window discovery uses the Win32 window manager,
accessibility trees come from a persistent Windows PowerShell UI Automation helper, screenshots use `PrintWindow`
with a screen `BitBlt` fallback, and input uses posted window messages in the background or `SendInput` once the
window is foreground. `freehand cua probe` shows the detected capabilities, JavaScript runtime and applications;
`freehand doctor` reports whether the Node/Electron runtime and preset are ready.

`cua_run_code` runs TypeScript/JavaScript in a persistent Node.js worker. The desktop app automatically uses its
bundled Electron runtime (`D:\FreeHand\Freehand.exe` run as Node); a standalone CLI needs Node.js 22+ on `PATH`
or `FREEHAND_NODE`. The persistent MCP daemon keeps one connection so `cua_run_code` variables and App/Window
objects survive between calls; `freehand mcp stop freehand_cua` ends it. Screenshots returned through MCP are saved
to temporary files; `freehand image PATH` adds them to the current session's transcript for the model to view.
A locked screen, UAC prompt or WSL blocks native computer use; UI Automation coverage depends on the application
and Windows build (some controls expose only names and bounds, so the model clicks them by element id). See
[computer-use.md](computer-use.md) for setup, limits and troubleshooting.

## Desktop app

The Windows targets are an NSIS installer and a portable executable:

```powershell
cd desktop
npm install
npm run bundle:cli     # PyInstaller CLI into desktop/runtime/freehand/freehand.exe (needs uv; Python 3.12)
npm run dist -- --win --x64 --publish never
```

On a native ARM64 runner, use ARM64 Node and `--arm64`. The CLI build uses ARM64 Python 3.13 there, and the packaging
hook checks that the CLI's PE architecture matches Electron's.

`desktop/main.js` looks for `resources\freehand\freehand.exe` in a packaged build and for `.venv\Scripts\freehand.exe`
in a development checkout. The bundled CLI is the same program the terminal runs; sessions and credentials are shared.
The installer is `dist\Freehand-<version>-x64.exe` and the portable launcher is
`dist\Freehand-<version>-x64-portable.exe`. On its first launch, the portable app copies the bundled CLI to its app data
folder so background turns can continue after the portable launcher removes its temporary extraction directory.
The desktop and `freehand web --background` share one background service per Freehand home. An open integrated
terminal keeps that service running during an update. If startup fails, the launcher reports the exit status and
points to `~/.freehand/web.log`.

Windows update discovery uses the [Windows port's releases](https://github.com/PinBoDHua/FreeHandWindows/releases).
Signed NSIS installations verify package integrity and the publisher's Authenticode signature before updating.
Unsigned previews and portable packages open the download for their own architecture and package type. Install a
build from this repository once when moving from an older build that used the upstream feed. Portable updates retain
the runtime named by the background service until it has stopped, so an old turn cannot lose its assets while a newer
build is being prepared.

The root **Signed Windows release** workflow requires the repository's `WIN_CSC_LINK` and `WIN_CSC_KEY_PASSWORD`
secrets for signed packages. It verifies the timestamped signatures and runs install, launch, upgrade and uninstall
on both architectures before an optional draft. Supply the preceding signed tag as `baseline` for a cross-version
upgrade test. The regular Windows CI job runs installer acceptance with unsigned packages on clean runners.

Choosing **Later** remembers that version: the startup check stays quiet until you choose Check for Updates yourself
or a newer release appears.

## Limitations

- A Windows path that a POSIX test would treat as a filename with a backslash or a quote cannot exist; the POSIX-only
  tests that assert this are skipped on Windows (the suite reports them as skipped).
- Git cannot create a worktree whose folder name contains a double quote on Windows; Freehand's own worktrees use
  sanitised names and are unaffected.
- The pipe fallback for a broken ConPTY does not give full-screen programs a terminal; commands and their output work.
  Choose **Open console** in a line-mode tab to run full-screen programs in a separate Windows console. Each line-mode
  tab keeps unsent input while you switch tabs and bounds queued input when the shell stops reading.
- Ctrl-C in an interactive Git Bash works through winpty; `Ctrl-Break` is mapped to an interrupt for the local web
  server.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| `freehand doctor` says bash not found | Install Git for Windows, or set `FREEHAND_BASH` to its `bin\bash.exe`. |
| Commands run in PowerShell | Install Git for Windows; set `FREEHAND_SHELL=bash` to require bash. |
| The interactive UI works in PowerShell but not Git Bash | Let Freehand re-exec under winpty (remove `FREEHAND_NO_WINPTY`), or run `winpty freehand`. |
| The web terminal is blank or line-based | ConPTY is unavailable or not delivering output; run `freehand doctor`, try Windows Terminal. |
| `/undo` says undo is off | The snapshot Git failed; read the message, check that the folder is writable and not on a disconnected drive. |
| Corporate proxy / TLS | `HTTPS_PROXY` / `NO_PROXY` are honoured; `freehand doctor` shows them with credentials redacted. |
