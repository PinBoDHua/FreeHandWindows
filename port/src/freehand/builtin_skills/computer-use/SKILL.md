---
name: computer-use
description: Operate desktop applications with DeepSeek Harness Computer Use (dsh_cua): read the cua API reference, run cua_run_code programs, and view the screenshots they return.
license: MIT
---

# Computer Use on FreeHand

Use this skill when a task needs a native desktop application: read a window, click, type, scroll, drag, or inspect
the screen. The `cua` API itself is returned at runtime by `cua_get_api_reference`; this file covers the FreeHand
side.

## Requirements

- Model: DeepSeek-V4.1-Flash-1214 or later. On the DeepSeek platform the model ID is `deepseek-flash`.
- MCP server: `dsh_cua`, added with `freehand mcp add --builtin computer-use` (or Settings → MCP servers →
  Computer Use → Add). It runs `dsh --profile cua-mcp` from DeepSeek Harness 0.3.0-rc2 or later.
- On Windows the computer must be unlocked; a UAC prompt blocks the computer-use helper. WSL is not supported.

## Workflow

1. Read the API reference once per conversation. Call it again after pruning it from your transcript, or when a
   program fails on an unknown `cua` method:

   ```bash
   freehand mcp call dsh_cua cua_get_api_reference '{}'
   ```

2. Run a TypeScript program with `cua_run_code`. Pass the JSON arguments on stdin (`-`) with a quoted here-doc so
   quotes, `$` and newlines in the program survive Git Bash, PowerShell and cmd.exe:

   ```bash
   freehand mcp call dsh_cua cua_run_code - <<'JSON'
   {"description": "List the open desktop applications",
    "code": "inspect(await cua.getCapabilities()); inspect(await cua.listApps())"}
   JSON
   ```

   The program sees the global `cua` object and prints values with `inspect(...)`. `description` is required;
   `timeoutMs` is optional and defaults to 120000 ms. Variables and App/Window objects persist between calls on
   the same connection. `freehand mcp stop dsh_cua` or `cua_reset` discards them; after a long idle period or a
   restart, recreate them with `cua.getApp(...)`.

3. Observe before and after every action. On Windows, call `await cua.getCapabilities()`, pick an exact `id` from
   `await cua.listApps()`, then call `await app.getWindows()`; the returned `windowId` stays opaque. The bridge
   methods are async: `const win = await app.getWindow(id)` and `await win.getScreenshot()`. Read
   `await win.getAccessibilityTree()` before using element ids, prefer `invoke(id)` over clicking, and activate an
   app only when a foreground operation is required. `dispatched: true` is dispatch evidence, not success:
   observe the new state before the next action.

4. Screenshots arrive as images in the tool result. `freehand mcp call` saves each image to a file and prints
   `[image (image/png) saved to PATH]`. Add it to your context with:

   ```bash
   freehand image "C:\path\to\image-2.png"
   ```

   The image appears on your next model call in the session's provider format. You can pass several paths at once.
   Remove old screenshots from `transcript.json` when they are no longer needed; each costs tokens.

## Notes

- The `dsh_cua` preset runs persistently and allows application access without an elicitation prompt. Do not
  bypass a denied or revoked application; ask the person instead.
- When a call reports `WINDOW_CHANGED` or `SCREENSHOT_REQUIRED`, capture a fresh screenshot before using
  coordinates. If `sessionLocked` is true or `SESSION_LOCKED` appears, stop and ask the person to unlock the
  desktop.
- `freehand doctor` shows whether `dsh` is installed; `freehand mcp tools dsh_cua` shows the three tools.
