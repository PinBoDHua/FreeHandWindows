# Computer Use

Computer Use lets a model work a desktop the way a person does: read an application window, click, type, scroll
and drag. DeepSeek introduced the capability with **DeepSeek-V4.1-Flash-1214**; on the DeepSeek API the model ID is
`deepseek-flash`. DeepSeek's own guide is
[自动电脑操作 / Computer Use](https://api-docs.deepseek.com/guides/computer_use/).

FreeHand is a harness with one `bash` tool, and its MCP servers are reached from bash. For Computer Use the bundled
`computer-use` preset adds DeepSeek Harness's official MCP stdio server (`dsh --profile cua-mcp`, package
`@deepseek-ai/dsh-cua-mcp`) as a server named `dsh_cua`. The server exposes three tools:

| Tool | Purpose |
|---|---|
| `cua_get_api_reference` | Returns the `cua` API reference the model must follow. Read-only. |
| `cua_run_code` | Runs a TypeScript program that uses the global `cua` object to observe and operate applications. |
| `cua_reset` | Discards the program environment (variables, App and Window objects). |

Screenshots are returned as images. `freehand mcp call` saves each image to a temporary file and prints its path;
`freehand image PATH` adds it to the current session's transcript so the model sees it on its next call.

## Requirements

- **FreeHand** with this preset (`freehand mcp add --builtin computer-use`). On Windows, install Git for Windows as
  usual: the model's quoted here-doc examples assume the `bash` tool.
- **DeepSeek Harness** 0.3.0-rc2 or later with the `dsh` command installed. Install the DeepSeek Harness desktop
  app, then use **Manage dsh command…** in its application menu (on Windows the desktop app also bundles the
  Windows computer-use helper). Verify with `dsh --version` and `dsh --profile cua-mcp --help`.
- **DeepSeek-V4.1-Flash-1214 or later** via the DeepSeek API (`deepseek-flash`), or a third-party provider serving
  that model version. Older models (`deepseek-v4-pro`, `deepseek-v4.1-flash` 1017 builds) were not trained for
  computer use. FreeHand's DeepSeek preset now defaults `model` to `deepseek-flash`.
- DeepSeek's CUA provider supports **native Windows 11 x64** and **macOS 14 or later**, not WSL. On Windows a
  locked screen or a UAC prompt blocks the helper; unlock the computer or answer the prompt before continuing.
  Some system applications do not support computer use; see DeepSeek's guide for the current list.

Without the DeepSeek Harness desktop app, an npm installation of `dsh` does not include the Windows helper; follow
DeepSeek Harness's Windows provider README to point `helperPath` at a `dsh-cua-windows.exe` build.

## Setup

1. Connect DeepSeek in FreeHand:

   ```bash
   freehand login deepseek        # or Settings → Models → DeepSeek
   freehand models                # pick deepseek-flash for the session if it is not already the default
   ```

2. Install the `dsh` command from the DeepSeek Harness desktop app and check it:

   ```bash
   dsh --version                  # 0.3.0-rc2 or later
   dsh --profile cua-mcp --help
   ```

3. Add the built-in Computer Use server. The terminal command and **Settings → MCP servers → Built-in catalog →
   Computer Use → Add** do the same thing:

   ```bash
   freehand mcp add --builtin computer-use
   freehand mcp                   # dsh_cua  dsh (persistent)
   freehand mcp tools dsh_cua     # cua_get_api_reference, cua_run_code, cua_reset
   ```

   This writes the following under `mcp_servers` in `~/.freehand/config.json`:

   ```json
   {
     "dsh_cua": {
       "command": "dsh",
       "args": ["--profile", "cua-mcp"],
       "env": {"DSH_CUA_CONSENT": "allow"},
       "persistent": true,
       "timeout": 600,
       "idle_s": 1800
     }
   }
   ```

   On Windows `dsh` is a `.cmd` shim; FreeHand resolves it through `PATH`/`PATHEXT`. If you need a non-default
   Harness home or workspace, add `DSH_HOME` or `DSH_CUA_WORKSPACE` to `env`; `${NAME}` values are read from the
   environment at each call. You can also point `command`/`args` at a specific `dsh` executable.

4. Optionally install the built-in `computer-use` skill, which records the FreeHand-specific workflow (reading the
   API reference, quoting JSON safely, and viewing screenshots):

   ```bash
   freehand skills add computer-use
   ```

5. Start a new session and describe the desktop task. A session started before the server was added does not know
   about it, so open a new conversation. For example: “Use Computer Use to open the Running apps window and ...”.

## Calling the server

The model reaches the server through its `bash` tool:

```bash
freehand mcp tools dsh_cua
freehand mcp call dsh_cua cua_get_api_reference '{}'
freehand mcp call dsh_cua cua_run_code - <<'JSON'
{"description": "List desktop windows",
 "code": "inspect(await cua.getCapabilities()); const apps = await cua.listApps(); inspect(apps)"}
JSON
```

Pass the JSON arguments on stdin (`-`) whenever the program contains quotes, backslashes or newlines. On
PowerShell, where a POSIX here-doc is not available, write the JSON object to a file and pipe it instead:
`Get-Content cua.json | freehand mcp call dsh_cua cua_run_code -`.

A screenshot program looks like this (all bridge methods are async):

```json
{"description": "Inspect the Calculator window",
 "code": "const app = await cua.getApp('Calculator'); const wins = await app.getWindows(); inspect(wins); const win = await app.getWindow(wins[0].windowId); inspect(await win.getAccessibilityTree()); inspect(await win.getScreenshot());"}
```

`freehand mcp call` prints the text result and saves each image, for example:

```text
[image (image/png) saved to C:\Users\you\AppData\Local\Temp\freehand-mcp-abc123\image-2.png]
```

Then ask the model to inspect it with `freehand image "C:\...\image-2.png"` (or run it yourself), or let the model
add the image to `transcript.json` as its system prompt describes. `freehand image` writes the image part in the
session's current provider format (Responses, Chat Completions, Anthropic or Copilot) and accepts several paths in
one message. Remove old screenshots from `transcript.json` when they are no longer useful: each one stays in the
model's context until removed.

## How the session behaves

- **Persistent connection.** The preset sets `persistent: true`. One `dsh --profile cua-mcp` process stays alive
  between calls, so variables and `App`/`Window` objects created by one `cua_run_code` program remain available to
  the next. The daemon starts on the first `freehand mcp tools dsh_cua` or `call` and ends after `idle_s` seconds
  without a caller (30 minutes here; the default for servers added with `--persistent` is 5 minutes).
  `freehand mcp stop dsh_cua` ends it immediately and discards that program state. `cua_reset` discards just the
  program environment.
- **Long calls.** The preset sets `timeout: 600`; `freehand mcp call` and `freehand mcp tools` use it when
  `--timeout` is not given. `cua_run_code`'s own `timeoutMs` field defaults to 120000 ms and is capped at 600000 ms.
  A `--timeout` flag on the command line overrides the server value.
- **Consent.** FreeHand declines MCP elicitation requests, so the preset sets `DSH_CUA_CONSENT=allow`: DeepSeek
  Harness grants the model's application access requests for this connection without asking. This matches
  FreeHand's permission model — the model's bash commands already run with your account's permissions and FreeHand
  does not prompt before tools run. Only enable Computer Use on a desktop you are willing to let the model observe
  and operate. To restore DeepSeek Harness's interactive approvals you would need an MCP client that supports
  elicitation; FreeHand is not one.
- **Model guidance.** The server's instructions and the `cua` API reference tell the model to check
  `cua.getCapabilities()`, pick an exact application ID from `cua.listApps()`, observe before acting and treat
  `dispatched: true` as dispatch evidence rather than completion. On Windows, accessibility and simulated keyboard
  input are window-scoped; some frameworks (UWP, WPF, WinUI) do not accept background pointer input and need the
  application in the foreground. If a window was minimized, `window.show()` restores it; `app.activate()` requests
  the foreground.

## Security and limits

Computer Use controls native applications with your Windows/macOS account. Read
[DeepSeek's usage tips](https://api-docs.deepseek.com/guides/computer_use/) before granting access: check that the
application supports automation and that its terms allow the task. The model can only operate applications that
DeepSeek Harness's provider exposes and that the helper can reach. On Windows:

- a locked screen or a UAC prompt stops the helper; unlock the desktop or respond to the prompt;
- some system applications do not support automation or screen capture;
- the helper dispatches simulated input through window messages where possible; when an application requires the
  real foreground mouse and keyboard, DeepSeek's provider reports `FOREGROUND_REQUIRED` or `WINDOW_OBSCURED` and
  the model is told to handle it instead of blindly retrying;
- screen capture needs Windows Graphics Capture; a window that is resizing or animating can answer
  `WINDOW_CHANGED`, and the model should capture a fresh screenshot.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| `freehand doctor` says computer use is not available | Install the DeepSeek Harness desktop app and its `dsh` command, then open a new terminal. |
| `dsh` is missing when the model calls the server | Add the folder containing `dsh`/`dsh.cmd` to `PATH` and restart FreeHand. `dsh --version` must answer from that terminal. |
| Server exits or `dsh_cua` cannot start | Run `dsh --profile cua-mcp --help` yourself. Update DeepSeek Harness to 0.3.0-rc2 or later. On Windows, the desktop app's bundled helper is required; an npm-only `dsh` needs `helperPath` in `~/.dsh/profiles/cua-mcp/cordis.patch.yml`. |
| `DSH_CUA_CONSENT` / elicitation error | Keep `DSH_CUA_CONSENT=allow` in the server's `env`; FreeHand cannot answer elicitation forms. |
| “no answer from the server in … seconds” | Raise the server's `timeout` (or pass `--timeout 600`) and keep the program's `timeoutMs` within 600000. Long programs should split into smaller `cua_run_code` calls. |
| Program state disappeared | The persistent daemon ended after `idle_s` idle seconds or was stopped with `freehand mcp stop dsh_cua`. Start again with `cua.getApp(...)`; use `cua_reset` only when you intend to clear state. |
| Nothing happens or `SESSION_LOCKED` | Unlock the Windows desktop or dismiss UAC, then continue. |
| Screenshots are `WINDOW_CHANGED` | The window changed size while being captured. Wait for the animation/window to settle and call `getScreenshot()` again. |
| Model does not see screenshots | Pass the saved path to `freehand image PATH` (or add the image part to `transcript.json`); the next model call carries it. Check that the model is `deepseek-flash`/DeepSeek-V4.1-Flash-1214 or later. |

See also: [MCP servers](usage.md#mcp-servers), [Windows notes](windows.md), [Security](security.md), and DeepSeek's
[Computer Use guide](https://api-docs.deepseek.com/guides/computer_use/).
