"""Model-facing instructions and the `cua` API reference for FreeHand's native Computer Use backend."""
from __future__ import annotations

INSTRUCTIONS = (
    "FreeHand Computer Use: observe and operate desktop applications on this Windows machine. Start every "
    "conversation by calling cua_get_api_reference: it returns the complete cua API reference, and programs written "
    "without it guess the API wrong. Then call cua_run_code with a TypeScript program that uses the global cua "
    "object and inspect(...) for output; program state persists across calls on this connection. Call cua_reset to "
    "discard program state."
)

RUN_CODE_DESCRIPTION = (
    "Run a TypeScript program to observe and operate desktop applications. The global `cua` object and "
    "`inspect(...values)` are ready to use; retained application and window objects persist across calls. Program "
    "rules: programs run in strict mode with top-level await; top-level const/let/var/function/class declarations "
    "remain available (as copied bindings) to later programs, so keep shared mutable state in an object; do not "
    "use top-level return. Use `inspect(...values)` to display the results you need (strings print as text, objects "
    "with util.inspect, screenshots as metadata plus an inline image); console.log is routed to inspect. Use "
    "`await import(...)` for modules. Type annotations are advisory, but only erasable TypeScript syntax is "
    "accepted (no enum, namespace or parameter properties). Write file contents and commands as ordinary quoted "
    "strings joined with newlines, not template literals. Each program starts in the working directory of the MCP "
    "server process (process.cwd()). "
    "A thrown error returns a failed result; a timed-out program resets the program environment and loses retained "
    "variables. `timeoutMs` is the program budget in milliseconds (default 120000, capped at 600000). Close the "
    "observation loop: read the accessibility tree or a screenshot before coordinate input, and inspect the "
    "result before the next action."
)

API_REFERENCE = """
## cua API reference (FreeHand native Windows backend)

Use `cua` to observe and operate native Windows desktop applications. All methods are async. Actions report
dispatch evidence, not verified completion. Always call `await cua.getCapabilities()` first and follow its
`methods` and `sessionLocked`; if sessionLocked is true or an operation reports SESSION_LOCKED, stop UI actions and
ask the person to unlock the desktop.

FreeHand runs this helper in the current Windows session and executes cua_run_code TypeScript programs through
Node. `inspect(...values)` is the output path: strings print as text, objects print with util.inspect, and a
CuaScreenshot prints metadata plus an inline image.

Computer Use actions use two input routes:
1. Background window messages (used by default when the target window is not foreground): mouse and keyboard
   events are posted directly to the window without taking focus. Some controls ignore posted input.
2. Foreground system input (used when the target window is foreground, after `await app.activate()`): SendInput
   uses the real pointer and keyboard. Call app.activate() only when the operation needs the foreground; explain
   the focus change first.
Use the least disruptive route that works. Start in the background. If a control in the accessibility tree
advertises actions (actions=...), prefer invoke(id) or performAction over clicking. Many Windows controls expose no
UI Automation patterns; they are still listed with bounds and can be clicked with click(elementId). Restore a
minimized window with window.show() or app.show() before capturing or clicking; use activate only for foreground
input.

Types: ActionResult = {dispatched: boolean, foregroundChanged?: boolean | null}. CuaAppInfo = {id: string,
displayName: string, identity: null, isRunning: boolean, pid?: number}. App and Window are retained objects with
readonly appHandle / windowId strings. Image (CuaScreenshot) has readonly attachmentId, path, width, height.

### Setup and discovery
- cua.getCapabilities() -> {platform: 'windows', permissions: {accessibility: true, screenRecording: true},
  appLevelAccessibility: false, systemInput: boolean, keyboard: ['window'], sessionLocked: boolean, methods:
  string[], coordinateSpace: 'screenshot-pixels', browser: false} - inspect reported permissions, sessionLocked
  and methods without touching the desktop. systemInput is false when the person disabled system mouse and
  keyboard input in FreeHand's Computer Use settings; then all input stays in the background window-message route
  and foreground SendInput / toggleMouse calls fail with SYSTEM_INPUT_DISABLED.
- cua.listApps() -> CuaAppInfo[] - running applications that own a visible or minimized top-level window. `id`
  is an absolute executable path; pass it unchanged to cua.getApp (or pass an absolute .exe path, which is
  launched if it has no window).
- cua.findApps(query: string | null) -> CuaAppInfo[] - case-insensitive search over running apps' names and ids;
  an existing absolute .exe path is returned even when not running; null returns all running apps.
- cua.getState() -> {apps: CuaAppInfo[], browsers: []}
- cua.getApp(selector: string) -> App - select an application by a returned id or an existing .exe path. Selecting
  does not read the accessibility tree or activate a window. Launching may take a few seconds; refresh
  getWindows() if the first list is empty.

### Application and window selection
- app.getWindows() -> {windowId: string, appName: string, title: string, bounds: {x, y, width, height},
  isOnScreen: boolean, onCurrentSpace: null}[]
- app.getWindow(windowId: string) -> Window - select a window; IDs are opaque strings from getWindows().
- app.launch() -> ActionResult - start the application if it has no window.
- app.activate() -> ActionResult - request foreground activation of the app's default window.
- app.show() -> {dispatched, windowId, foregroundChanged} - restore the default window without requesting
  activation; AMBIGUOUS_WINDOW when several windows exist.
- window.show() -> same shape, for this window.
- window.activate() -> ActionResult - foreground activation of this window.
"""

API_REFERENCE += """
### Accessibility tree and element actions
Read `await win.getAccessibilityTree(options?)` explicitly before using element ids. Selection and screenshots do
not read or replace the current accessibility snapshot. Element ids are UI Automation RuntimeIds formatted as
slash-separated integers (e.g. "42/123/6"); pass them unchanged. Reading another window replaces the snapshot; a
failed read invalidates the previous one.
Options: {maxElements?: 1..10000 (default 2000), maxDepth?: 1..100 (default 25)}. Each line has: elementId
[ControlType] "Name" [id=AutomationId] [class=ClassName] bounds=x,y,w,h [disabled] [offscreen]
[actions=Pattern.Operation,...].
- listActions(elementId) -> string[] - advertised actions such as "Invoke.Invoke", "Value.SetValue", "Toggle.Toggle",
  "ExpandCollapse.Expand", "SelectionItem.Select", "Scroll.SetScrollPercent", "RangeValue.SetValue",
  "Window.SetWindowVisualState". Windows often reports no patterns for child controls (their lines have no
  actions); those controls are still clickable by elementId with click.
- invoke(elementId) -> ActionResult - invoke the element's default action; dispatched is false when it has none.
  Prefer this over clicking when available. It does not fall back to pointer input.
- performAction(elementId, action, argument?) -> ActionResult - run an advertised Pattern.Operation; use
  getActionSchema(action) for the parameter shape.
- getActionSchema(action) -> JSON Schema
- setValue(elementId, value) -> ActionResult - set a ValuePattern control's value (UNSUPPORTED when the control
  exposes no ValuePattern).
- selectText(elementId, text, options?: {selectionType?: 'text' | 'cursor_before' | 'cursor_after'}) ->
  ActionResult - select a literal occurrence through TextPattern.

### Screenshots
- window.getScreenshot() -> Image - capture the selected window. Use inspect(shot) to return the image plus its
  width x height metadata. Screenshots are window-relative pixels in the window's physical DPI space; coordinates
  refer to the most recent screenshot returned for that window. Minimized windows cannot be captured (restore
  first); a window that is resizing or animating can return WINDOW_CHANGED, so capture again.

### Simulated pointer and keyboard (Window methods)
Before coordinate input, either read the accessibility tree or take a screenshot covering that window. Absolute
pixel coordinates require a returned screenshot for that window; `relative: true` uses integer thousandths 0..999
of the window width and height after a screenshot or tree read. A window size change invalidates earlier
coordinates (WINDOW_CHANGED); STALE_SNAPSHOT means read the tree again; SCREENSHOT_REQUIRED means capture or
observe first.
- click(target: string | [number, number], options?: {mouseButton?: 'left'|'right'|'middle', clickCount?: 1|2,
  modifiers?: Modifier[], holdMs?: number, relative?: boolean}) -> ActionResult - click an element id or a point.
  Modifiers: ctrl (alias control), alt, shift, win.
- mouseMove(target, options?: {relative?: boolean}) -> {dispatched, foregroundChanged, hoverRoute:
  'accessibility'|'window-message'|'system-pointer', systemPointerMoved}
- toggleMouse(button: 'left'|'right'|'middle', direction: 'down'|'up') -> ActionResult - press or release at the
  current system pointer; requires the window to be foreground and the pointer over it (FOREGROUND_REQUIRED or
  WINDOW_OBSCURED).
- scroll(options: {x, y, deltaLinesX, deltaLinesY, relative?: boolean}) -> ActionResult - deltas are integers
  -10..10 with at least one nonzero; positive deltaLinesY reveals content above, positive deltaLinesX reveals
  content left.
- drag(from: [x, y], to: [x, y], options?: {mouseButton?, modifiers?, relative?}) -> ActionResult
- typeText(text: string) -> ActionResult - type literal text at the current focus using Unicode input.
  Background posted text works on many controls; if nothing changes, call app.activate() and retry in the
  foreground.
- paste(text: string, options?: {format?: 'text'}) -> ActionResult - overwrite the clipboard with text and send
  Ctrl+V. Clipboard contents are not restored. Reliable for multiline text in the foreground; background Ctrl+V
  is unreliable on many controls.
- pressKey(key: string, modifiers?: Modifier[]) -> ActionResult - press one key. Key names: single characters,
  Enter, Tab, Escape, Space, Backspace, Delete, Insert, Home, End, PageUp, PageDown, Up, Down, Left, Right,
  F1..F24, plus named punctuation. Example: pressKey('Tab', ['shift']).
- sendKeyEvent(key, direction: 'down' | 'up') -> ActionResult - explicitly hold or release a key across programs;
  held keys are released on failure, cua_reset or disconnect. Prefer pressKey unless you need a held key.

### Rules and errors
- Use inspect(...values) to show observations. Text values become text blocks; each inspected screenshot becomes
  an inline image after its metadata line. In FreeHand, `freehand mcp call` saves returned images to files that you
  can add to your context with `freehand image PATH`.
- Treat dispatched: true as dispatch evidence, not success. Read a fresh observation after an action before
  relying on it. Do not blindly replay uncertain input; activate the app and observe again when a background
  action changed nothing.
- Error codes appear at the start of program exceptions: APP_NOT_FOUND, WINDOW_NOT_FOUND, AMBIGUOUS_WINDOW,
  STALE_HANDLE, STALE_SNAPSHOT, ELEMENT_NOT_FOUND, SCREENSHOT_REQUIRED, WINDOW_CHANGED, FOREGROUND_REQUIRED,
  WINDOW_OBSCURED, SYSTEM_INPUT_DISABLED, SESSION_LOCKED, UNSUPPORTED, INVALID_ARGUMENT, UIA_TIMEOUT,
  RUNNER_STOPPED. On SESSION_LOCKED stop and ask the person to unlock the desktop. On FOREGROUND_REQUIRED or
  WINDOW_OBSCURED explain the focus change, call app.activate(), observe again, then retry. On
  SYSTEM_INPUT_DISABLED keep using background window messages (or ask the person to enable system mouse and
  keyboard in Settings → Computer Use). An unknown `cua` method means the reference is stale or incomplete:
  call cua_get_api_reference again.
- FreeHand's native backend does not implement application consent prompts; applications visible in this Windows
  session are available to the program.
"""
