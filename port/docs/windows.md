# Freehand on Windows

Freehand runs natively on Windows 10 1809 (build 17763) or later, on x64. The CLI, the web interface and the desktop
app are the same code as on macOS and Linux; this page describes what changes on Windows and what to do when a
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
3. Git for Windows' installer locations (`%ProgramFiles%\Git`, `%LOCALAPPDATA%\Programs\Git`, Scoop, Chocolatey) and
   its registry entry.

If no bash is found, the tool runs **PowerShell** (`pwsh` when installed, else Windows PowerShell) and the runtime
description tells the model so. Install Git for Windows for POSIX commands (`ls`, `grep`, `sed`, `&&`, heredocs,
nohup, …). `FREEHAND_SHELL=bash|powershell|cmd` chooses explicitly.

Command output is decoded in the shell's own encoding: Git Bash and PowerShell 7 write UTF-8, while Windows
PowerShell 5.1 and cmd.exe use the console OEM code page. Non-ASCII output, localised error messages and file names
therefore reach the model intact, and the live tail of a running command uses the same decoding.

Commands get a process group of their own (and a hidden console), so a timeout or **Esc** stops the command and every
child it started (`taskkill /T /F`). The session's environment is filtered as on other platforms;
`FREEHAND_SESSION`, `FREEHAND_HOME`, `HOME` and `TMPDIR` are translated to `/c/...` form for bash.

Paths the model sees are Windows paths (`D:\work`); inside bash `pwd` is the MSYS form (`/d/work`). Both name the same
place, and the first message says `os: Windows ...` and `shell: bash (Git for Windows)` so the model knows which
conventions to use.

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
- File lists shown to the page and `@` completion use `/` separators on every platform.
- A Windows account protects `~/.freehand` with its profile ACLs; `stat` mode bits (`0600`) are a POSIX concept and
  `freehand doctor` reports the ACL situation instead.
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

## Desktop app

`desktop/package.json` builds all three platforms. The Windows target is an NSIS installer and a portable executable:

```powershell
cd desktop
npm install
npm run bundle:cli     # PyInstaller CLI into desktop/runtime/freehand/freehand.exe (needs uv; Python 3.12)
npm run dist -- --win --x64 --publish never
```

`desktop/main.js` looks for `resources\freehand\freehand.exe` in a packaged build and for `.venv\Scripts\freehand.exe`
in a development checkout. The bundled CLI is the same program the terminal runs; sessions and credentials are shared.
The installer is `dist\Freehand-<version>-x64.exe` and the portable launcher is
`dist\Freehand-<version>-x64-portable.exe`. On its first launch, the portable app copies the bundled CLI to its app data
folder so background turns can continue after the portable launcher removes its temporary extraction directory.
The desktop and `freehand web --background` share one background service per Freehand home. An open integrated
terminal keeps that service running during an update. If startup fails, the launcher reports the exit status and
points to `~/.freehand/web.log`.

Code signing is not configured for the preview builds: Windows SmartScreen may show an "unrecognized app" warning, as
with the unsigned macOS and Linux previews.

Because a preview build is unsigned, an update is installed from the official NSIS download: the update dialog links
the matching `Freehand-<version>-x64.exe` (or the release page when that asset is missing) instead of promising an
in-place update. The portable build keeps one staged CLI runtime per build; older copies are removed after a week.

Choosing **Later** remembers that version: the startup check stays quiet until you choose Check for Updates yourself
or a newer release appears.

## Limitations

- A Windows path that a POSIX test would treat as a filename with a backslash or a quote cannot exist; the POSIX-only
  tests that assert this are skipped on Windows (the suite reports them as skipped).
- Git cannot create a worktree whose folder name contains a double quote on Windows; Freehand's own worktrees use
  sanitised names and are unaffected.
- The pipe fallback for a broken ConPTY does not give full-screen programs a terminal; commands and their output work.
  Each line-mode tab keeps its unsent command while you switch tabs. When the shell stops reading, input is queued
  within a fixed limit so other terminals stay responsive.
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
