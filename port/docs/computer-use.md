# Computer Use

Computer Use lets a model work a Windows desktop the way a person does: read an application window, click, type,
scroll and drag. DeepSeek introduced the capability with **DeepSeek-V4.1-Flash-1214**; on the DeepSeek API the
model ID is `deepseek-flash`. DeepSeek's own guide is
[自动电脑操作 / Computer Use](https://api-docs.deepseek.com/guides/computer_use/).

FreeHand for Windows includes a **native Computer Use backend** that runs inside the current Windows session. It
does not require DeepSeek Harness or any external computer-use helper:

- **Discovery and selection:** running applications and their windows come from the Win32 window manager.
- **Accessibility tree:** Windows UI Automation (loaded in a persistent PowerShell helper) exposes element names,
  control types, bounds, enabled/offscreen state and advertised patterns; `invoke`, `setValue`, `performAction` and
  `selectText` use those patterns.
- **Screenshots:** `PrintWindow` with a screen `BitBlt` fallback captures one window as a PNG (encoded with the
  standard library).
- **Input:** background windows receive posted mouse/keyboard messages without taking focus; once a window is
  foreground, real `SendInput` mouse and keyboard events are used.
- **Programs:** the `cua_run_code` TypeScript/JavaScript programs run in a persistent Node.js worker managed by
  FreeHand. The desktop app supplies its bundled Electron runtime automatically; a standalone CLI uses `node` from
  `PATH` (Node.js 22+; set `FREEHAND_NODE` to choose one explicitly).

The MCP server is the FreeHand CLI itself:

```bash
freehand cua serve     # MCP stdio server: cua_get_api_reference, cua_run_code, cua_reset
freehand cua probe     # human-readable backend check (--json for machines)
```

## Requirements

- **Windows 10/11 x64**, native (not WSL), with an unlocked interactive desktop. A locked screen or UAC prompt
  blocks UI Automation, capture and input.
- **FreeHand** with the built-in `computer-use` preset (`freehand mcp add --builtin computer-use`). The preset is
  named `freehand_cua` and runs `freehand cua serve` as a persistent MCP server.
- **Node.js 22 or newer** for `cua_run_code`. The FreeHand desktop app already ships an Electron runtime and uses
  it automatically; a standalone CLI needs `node` on `PATH` (or `FREEHAND_NODE`).
- **DeepSeek-V4.1-Flash-1214 or later** via the DeepSeek API (`deepseek-flash`), or another model that follows the
  `cua` API reference. FreeHand's DeepSeek preset defaults to `deepseek-flash`.
- No DeepSeek Harness installation is needed. Models that are not trained for computer use can still call the
  tools, but they may need more explicit instructions.

## Setup

1. Connect DeepSeek in FreeHand:

   ```bash
   freehand login deepseek        # or Settings → Models → DeepSeek
   freehand models                # pick deepseek-flash for the session if it is not already the default
   ```

2. Add the built-in Computer Use server. The terminal command and **Settings → MCP servers → Built-in catalog →
   Computer Use → Add** do the same thing:

   ```bash
   freehand mcp add --builtin computer-use
   freehand mcp                   # freehand_cua  freehand cua (persistent)
   freehand mcp tools freehand_cua
   freehand cua probe             # capabilities, JS runtime and running applications
   ```

   This writes the following under `mcp_servers` in `~/.freehand/config.json`:

   ```json
   {
     "freehand_cua": {
       "command": "C:\path\to\freehand.exe",
       "args": ["cua", "serve"],
       "persistent": true,
       "timeout": 600,
       "idle_s": 1800
     }
   }
   ```

   The stored `command` is the FreeHand executable that added the preset (the bundled CLI in the desktop app, or the
   Python interpreter with `-m freehand` in a source checkout). If you move the installation, edit that path or
   re-add the preset.

3. Optionally install the built-in `computer-use` skill, which records the FreeHand-specific workflow (reading the
   API reference, quoting JSON safely, background vs foreground input and viewing screenshots):

   ```bash
   freehand skills add computer-use
   ```

4. Start a new session and describe the desktop task. A session started before the server was added does not know
   about it, so open a new conversation. For example: “Use Computer Use to open the Calculator and compute ...”.

## Calling the server

The model reaches the server through its `bash` tool:

```bash
freehand mcp tools freehand_cua
freehand mcp call freehand_cua cua_get_api_reference '{}'
freehand mcp call freehand_cua cua_run_code - <<'JSON'
{"description": "List desktop applications",
 "code": "inspect(await cua.getCapabilities()); inspect(await cua.listApps())"}
JSON
```

Pass the JSON arguments on stdin (`-`) whenever the program contains quotes, backslashes or newlines. On
PowerShell, where a POSIX here-doc is not available, write the JSON object to a file and pipe it:
`Get-Content cua.json | freehand mcp call freehand_cua cua_run_code -`.

A program that inspects a window and its screenshot:

```json
{"description": "Inspect the test window",
 "code": "const app = await cua.getApp((await cua.listApps()).find(a => /notepad/i.test(a.id)).id); const wins = await app.getWindows(); inspect(wins); const win = await app.getWindow(wins[0].windowId); inspect(await win.getAccessibilityTree()); inspect(await win.getScreenshot());"}
```

`freehand mcp call` prints text output and saves every returned image, for example:

```text
[image (image/png) saved to C:\Users\you\AppData\Local\Temp\freehand-mcp-abc123\image-2.png]
```

Then add it to the model's context with `freehand image "C:\...\image-2.png"` (the model can run this itself), or
let the model edit `transcript.json` as its system prompt describes. `freehand image` writes the image part in the
session's current provider format and accepts several paths in one message. Remove old screenshots from
`transcript.json` when they are no longer useful: each stays in the model's context until removed.

## Settings and live preview

**Settings → Computer Use** has three switches (stored at the top level of `~/.freehand/config.json`; unset means
on, matching DeepSeek Harness):

| UI switch | `config.json` | Effect |
|---|---|---|
| Live preview | `computer_preview` | While the model operates a window, FreeHand shows a small live preview panel over the conversation: the target window's latest frame, a virtual pointer and the current action. |
| Operation animations | `computer_animations` | Animate the virtual pointer for clicks, drags, scrolling and UI Automation actions. Turning it off makes pointer updates jump instead of animating and removes the click ripple. |
| Allow system mouse and keyboard | `computer_allow_system_input` | When on (default), once a window is foreground the backend may use real `SendInput` mouse/keyboard events. When off, `cua.getCapabilities().systemInput` is false and all input stays on the background window-message route; foreground `toggleMouse` or system-input operations fail with `SYSTEM_INPUT_DISABLED`. |

The preview panel is written by the native backend under the active session's `cua/` directory (`preview.json` and
`preview.png`) and served by `freehand web`/the desktop app at `/api/sessions/<id>/cua-preview`; the page polls it
while a conversation is open. The panel follows the working turn: once Computer Use has shown a window it stays on
screen while the model thinks between tool calls and hides when the turn ends or **Live preview** is off. The
preview refreshes for five seconds after each action (every ~0.5 s) and publishes a new frame only when the window's
pixels actually change; the page double-buffers frames so the last good picture stays visible while the next one
loads. The virtual pointer starts at the real pointer when it is over the target window, follows clicks, moves,
drags, scrolling and UI Automation actions, and the status line reports the current action. Capture reads only the
selected window's pixels, takes no focus and does not affect automation if it fails. The close button hides the
panel for that conversation; turn **Live preview** off to disable it everywhere. In the terminal interface the
preview panel is not drawn, but settings and pointer metadata still apply.

## How the session behaves

- **Persistent connection.** The preset sets `persistent: true`. One `freehand cua serve` process stays alive
  between calls, with one Node program worker and one UI Automation helper. Variables and `App`/`Window` objects
  created by a `cua_run_code` program remain available to the next call. The daemon starts on the first
  `freehand mcp tools freehand_cua` or `call` and ends after `idle_s` seconds without a caller (30 minutes here).
  `freehand mcp stop freehand_cua` ends it immediately and discards program state. `cua_reset` discards the program
  environment without closing the server.
- **Long calls.** The preset sets `timeout: 600`; `freehand mcp call` and `tools` use it when `--timeout` is not
  given. `cua_run_code`'s own `timeoutMs` defaults to 120000 ms and is capped at 600000 ms. A program that exceeds
  its budget is stopped and the program environment is reset (retained variables are lost).
- **Background and foreground input.** When the target window is not foreground (or system mouse and keyboard input
  is disabled in Settings), mouse and keyboard events are posted to the window and its child controls without
  taking focus. Some controls ignore posted input (background
  Ctrl+V and clicks on WinForms buttons are common examples; only listed UIA patterns work reliably in the
  background). If an action changed nothing, call `app.activate()` (or `window.activate()`), observe again and
  retry; a foreground window receives real `SendInput` events and the system pointer.
- **Accessibility tree.** `getAccessibilityTree()` returns lines such as
  `42/123 [Button] "OK" id=btnOk class=Button bounds=10,20,80,30 actions=Invoke.Invoke`. The environment on some
  machines (including Windows 10 builds with limited UI Automation providers) reports window-level patterns only;
  child controls still appear with names and bounds, and `click(elementId)` clicks their bounding rectangle.
- **Consent and permissions.** FreeHand has no sandbox or approval prompt by design; the native backend can see
  and drive applications visible in your Windows session. Allow only tasks and applications you are comfortable
  automating, and review Windows' own UAC prompts yourself (UAC and a locked desktop block the helper).
- **Model guidance.** `cua_get_api_reference` returns the complete `cua` API reference for this backend, including
  every method, error code and the coordinate/observation rules. A capable model reads it before writing programs;
  the optional `computer-use` skill adds the FreeHand workflow notes.

## Limitations

- Native Computer Use is **Windows only**. Linux and macOS keep the `freehand` CLI but have no native backend.
- Screen capture uses `PrintWindow` (with a screen `BitBlt` fallback) rather than Windows Graphics Capture. A window
  that is minimized cannot be captured; protected or hardware-accelerated surfaces may come back blank, in which
  case restore the window on screen and capture again. A window that is resizing or animating can return
  `WINDOW_CHANGED`.
- Background posted input is best-effort. Complex key combinations, button clicks in framework controls, and apps
  using UWP/WPF/WinUI pointer stacks may need the window in the foreground (`app.activate()`) for real `SendInput`.
- UI Automation availability depends on the application and on the Windows installation; some apps expose only
  window-level elements or ignore pattern calls. When a control exposes no `ValuePattern`, click it and type/paste
  instead of calling `setValue`.
- `cua_run_code` needs Node.js 22+ or the FreeHand desktop app's bundled Electron runtime. Without either, the
  tool returns an `UNSUPPORTED` error pointing at the runtime requirement; `cua_get_api_reference` and
  `cua_reset` still work.

## Troubleshooting

| Symptom | What to do |
| --- | --- |
| `freehand doctor` says `Node.js 22+ not found` | Install Node.js 22+ (or run FreeHand through the desktop app), then restart the terminal; or set `FREEHAND_NODE` to `node.exe`. |
| `freehand mcp call` says the persistent server did not start | Run `freehand cua probe` and `freehand cua serve` directly; read the daemon log under `~/.freehand/mcp/`. Re-add the preset if the stored `command` path moved. |
| `UNSUPPORTED: cua_run_code needs Node.js` | Ensure `node --version` works (or launch from the desktop app). The tool itself does not require DeepSeek Harness. |
| `SESSION_LOCKED` or `sessionLocked: true` | Unlock the Windows desktop (or dismiss the UAC prompt) and continue. |
| `WINDOW_NOT_FOUND` / `STALE_HANDLE` | The window or app handle closed; call `cua.listApps()`, `cua.getApp()` and `app.getWindows()` again. |
| `STALE_SNAPSHOT` / `ELEMENT_NOT_FOUND` | Read `getAccessibilityTree()` again; element IDs belong to the latest tree read of that window. |
| `SCREENSHOT_REQUIRED` / `WINDOW_CHANGED` | Take a fresh `getScreenshot()` (and/or `getAccessibilityTree()`) before using coordinates; window size changes invalidate earlier coordinates. |
| Click/typing had no effect | The control ignored background posted input or lost focus. Call `app.activate()`, observe, and retry; check that the target element was focused before `typeText`. |
| Screenshot is blank or capture failed (`WINDOW_CHANGED`) | Restore the window on screen (`window.show()`), wait for animations to settle, and capture again; protected surfaces may not be capturable with GDI. |
| `DSH_CUA_CONSENT` / old `dsh_cua` server in config | Remove the old DSH preset (`freehand mcp remove dsh_cua`) and add the native one (`freehand mcp add --builtin computer-use`). DeepSeek Harness is no longer needed. |
| Program state disappeared | The persistent daemon ended after `idle_s` idle seconds or was stopped with `freehand mcp stop freehand_cua`; a timed-out or throwing runner also resets. Recreate apps and windows with `cua.getApp(...)`. |
| Model does not see screenshots | Pass the saved path to `freehand image PATH` (or add the image part to `transcript.json`); the next model call carries it. Use `deepseek-flash`/DeepSeek-V4.1-Flash-1214 or newer. |

See also: [MCP servers](usage.md#mcp-servers), [Windows notes](windows.md), [Security](security.md), and DeepSeek's
[Computer Use guide](https://api-docs.deepseek.com/guides/computer_use/).
