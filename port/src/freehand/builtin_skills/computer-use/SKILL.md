---
name: computer-use
description: Operate Windows desktop applications with FreeHand's native Computer Use MCP server (freehand_cua): read the accessibility tree, take screenshots, click, type and drive UI Automation actions. No DeepSeek Harness installation is required.
license: MIT
---

# Computer Use on FreeHand (native Windows backend)

Use this skill when a task needs a native desktop application: read a window, click, type, scroll, drag, or inspect
the screen. FreeHand's native backend runs inside the Windows session; it does not need DeepSeek Harness.

## Requirements

- Windows 10/11 x64 with an unlocked interactive desktop.
- The `freehand_cua` MCP server, added with `freehand mcp add --builtin computer-use` (or Settings → MCP servers →
  Computer Use → Add). The preset runs `freehand cua serve` persistently.
- `cua_run_code` programs run on Node.js: the FreeHand desktop app supplies its bundled Electron runtime
  automatically; a standalone CLI needs Node.js 22 or newer on `PATH` (or set `FREEHAND_NODE`).
- A model that can follow the `cua` API reference; DeepSeek-V4.1-Flash-1214 (`deepseek-flash`) or newer is
  recommended.

## Workflow

1. Read the API reference once per conversation. Call it again after pruning it from your context or when a program
   fails on an unknown `cua` method:

   ```bash
   freehand mcp call freehand_cua cua_get_api_reference '{}'
   ```

2. Run a TypeScript program with `cua_run_code`. Pass the JSON arguments on stdin (`-`) with a quoted here-doc so
   quotes, `$` and newlines in the program survive Git Bash. On PowerShell, write the JSON to a file and pipe it:
   `Get-Content cua.json | freehand mcp call freehand_cua cua_run_code -`.

   ```bash
   freehand mcp call freehand_cua cua_run_code - <<'JSON'
   {"description": "List desktop applications",
    "code": "inspect(await cua.getCapabilities()); inspect(await cua.listApps())"}
   JSON
   ```

   Programs run in strict mode with top-level await; the global `cua` object and `inspect(...)` are ready. Top-level
   declarations stay available to later calls on the same connection. `description` is required; `timeoutMs` is
   optional (default 120000, max 600000). A thrown error or timeout returns a failed result; a timeout resets the
   program environment.

3. Observe before and after every action. Start with `await cua.getCapabilities()`, pick an exact `id` from
   `await cua.listApps()`, then `const app = await cua.getApp(id)` and `const wins = await app.getWindows()`.
   `const win = await app.getWindow(windowId)` is async. Read `await win.getAccessibilityTree()` before element ids;
   prefer `invoke(id)` or `performAction` when the tree shows actions. Many Windows controls report no UI Automation
   patterns; they still have bounds and can be clicked with `await win.click(elementId)`. Minimized windows must be
   restored with `window.show()` / `app.show()` before capture.

4. Background vs foreground input. When the window is not foreground, FreeHand posts mouse/keyboard messages
   directly to it without stealing focus. Some controls ignore posted input (notably background Ctrl+V or button
   clicks); if an action changed nothing, call `await win.activate()` (explain the focus change), read the tree or
   screenshot again, and retry with real foreground SendInput. `FOREGROUND_REQUIRED` / `WINDOW_OBSCURED` mean the
   same. Treat `dispatched: true` as dispatch evidence, not success.

5. Screenshots arrive as images. `await win.getScreenshot()` returns a CuaScreenshot; `inspect(shot)` returns its
   metadata and inline image. `freehand mcp call` saves each image to a file and prints
   `[image (image/png) saved to PATH]`. Add it to your context with:

   ```bash
   freehand image "C:\path\to\image-2.png"
   ```

   The image appears on your next model call. Pass several paths at once to view several screenshots. Remove old
   screenshots from `transcript.json` when they are no longer needed; each costs tokens. Coordinates are pixels in
   the latest screenshot of that window (or `relative: true` with 0..999 thousandths after a tree read or
   screenshot). A window size change returns `WINDOW_CHANGED`; capture again.

## Notes

- `capabilities.systemInput: false` means the person turned off **Allow system mouse and keyboard** in Settings →
  Computer Use. Keep using background window messages; `toggleMouse` and foreground-only operations fail with
  `SYSTEM_INPUT_DISABLED`.
- `sessionLocked: true` or `SESSION_LOCKED` means the Windows desktop is locked; stop UI actions and ask the person
  to unlock it.
- `STALE_SNAPSHOT` or `SCREENSHOT_REQUIRED` means read the accessibility tree or take a fresh screenshot before
  using element ids or coordinates. Never blindly replay uncertain input.
- `freehand cua probe` prints the backend capabilities, the JavaScript runtime found and running applications.
  `freehand mcp stop freehand_cua` ends the persistent connection and resets its state.
