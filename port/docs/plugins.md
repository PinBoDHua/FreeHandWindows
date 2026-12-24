# Plugins

Plugins let anyone extend Freehand for Windows — the CLI, `freehand web` and the desktop app — without rebuilding
it. A plugin is a plain folder with a `plugin.json` manifest: no compiler, no package manager and no build step.
The same folder works in every installation; when you send someone the Windows installer, they can drop their own
plugins into their user folder and keep them across updates.

Plugins live under the Freehand home (`$FREEHAND_HOME`, default `~/.freehand`, `%USERPROFILE%\.freehand` on
Windows):

```text
~/.freehand/plugins/<id>/plugin.json
~/.freehand/plugin-data/<id>/          plugin state (state.json) and files a plugin may use
~/.freehand/plugin-trash/              removed or replaced plugin folders, kept for recovery
```

A project may also ship `.freehand/plugins/<id>/` (only read in a folder the person trusts). Project plugins are
limited to commands and skills; move the folder to `~/.freehand/plugins` to use its UI, tools, actions, hooks and
MCP servers.

## Quick start

```powershell
freehand plugin new hello        # creates ~/.freehand/plugins/hello
freehand plugin validate hello   # check the manifest and files
freehand plugin list             # [+] hello 1.0.0
freehand plugin call hello greet '{\"name\":\"Windows\"}'
freehand plugin pack hello --out hello.zip   # zip an installed plugin for sharing
freehand plugin install hello.zip            # install a folder or .zip into ~/.freehand/plugins
freehand plugin remove hello                 # move it to ~/.freehand/plugin-trash
```

Open **Settings → Plugins** in `freehand web` or the desktop app to see installed plugins, enable or disable them,
edit their settings, install a `.zip`, remove one, create a starter plugin and copy its folder path. Reload the
page after enabling or removing a plugin that has page scripts (`ui.js`). Commands, skills, hooks, tools and MCP
servers are read per call or new session, so they take effect without restarting the local service.

## Sharing and installing

`freehand plugin pack NAME [--out FILE]` zips an installed user plugin with `<id>/` as the archive's top-level
folder, skipping `.git`, `__pycache__`, `*.pyc` and OS metadata such as `.DS_Store`. `freehand plugin install PATH`
accepts a `.zip` (with `plugin.json` at the root or inside one top-level folder) or a folder; it validates the
manifest and files before copying anything into `~/.freehand/plugins/<id>`, and a folder whose name differs from
its manifest `id` is installed under the manifest's `id`. Installing over an existing plugin needs `--replace`:
the previous folder moves to `~/.freehand/plugin-trash/`.

`freehand plugin remove NAME` also moves the folder to `~/.freehand/plugin-trash/` and clears the plugin's
`disabled` and settings entries in `config.json`; its data under `~/.freehand/plugin-data/<id>/` is kept. Archives
are limited to 32 MB compressed, 128 MB unpacked and 5000 entries; symbolic links, encrypted entries and paths
outside the archive are refused. In **Settings → Plugins**, choose a `.zip` and click **Install .zip**; **Remove**
asks for a second click ("Confirm remove").

## Manifest (`plugin.json`)

Every key is optional except `id` and `name`. The folder name must match `id` (lowercase letters, digits, `_`
and `-`, up to 40 characters).

| Key | Meaning |
| --- | --- |
| `id` | Plugin id; must match the folder name. |
| `name` | Display name shown in Settings → Plugins. |
| `version` | Version text shown beside the name (e.g. `1.0.0`). |
| `description`, `author`, `homepage` | Text shown on the plugin card. |
| `ui` | `{"script": "ui.js", "style": "ui.css"}`: page scripts loaded into the web and desktop page. |
| `commands` | `true`/`false` or a folder name (default `commands`): `*.md` slash commands. |
| `skills` | `true`/`false` or a folder name (default `skills`): `*/SKILL.md` Agent Skills. |
| `settings` | List of settings for the person: `{key, label, type, options, default, description}`. |
| `actions` | Object of `name -> {command, timeout_s}` run by page scripts or `freehand plugin call`. |
| `tools` | List of model tools: `{name, description, parameters, command, timeout_s}`. |
| `hooks` | Object of event -> command(s): `on_session_start`, `pre_bash`, `post_bash`, `post_turn`. |
| `mcp` | Object of MCP server name -> `{command, args, env}` or `{url, headers}`. |

`command` is either a command line string (quoted as the shell would need) or a list of arguments. Relative file
paths inside the plugin folder are resolved automatically, `{plugin}` is replaced with the plugin's absolute folder,
and a script named directly is started with the interpreter for its suffix: `.py` (Python), `.js`/`.mjs`/`.cjs`
(Node 22+, from `FREEHAND_NODE`, `PATH` or the desktop app's Electron), `.ps1` (PowerShell), `.cmd`/`.bat` (cmd)
and `.sh` (bash). Anything else runs as an executable.

## What a plugin can contribute

### Slash commands and skills

`commands/hello.md` becomes `/hello`; optional front matter sets its `description`:

```markdown
---
description: say hello in this plugin's style
---
Say hello to $ARGUMENTS warmly and briefly.
```

`skills/hello/SKILL.md` follows the Agent Skills format (`name`, `description` and optional
`disable-model-invocation: true`). Skills from plugins are listed for the model like the person's own skills; the
person's own command of the same name still wins over a plugin command.

### Page scripts (`ui.js` and `ui.css`)

When a plugin is enabled and valid, the web and desktop page loads its style and script from the same origin
(`/plugin-assets/<id>/...`) after Freehand's own scripts. A script registers itself:

```js
window.freehandPlugins.register({
  id: "hello",
  setup(ctx) {
    ctx.addStatusItem({
      id: "greeting",
      order: 100,                       // smaller is further left
      title: "Hello plugin",            // tooltip and accessible name
      async mount(node) { node.textContent = (await ctx.call("greet", {})).message; },
    });
    ctx.addPanel({
      id: "main",
      title: "Hello", titleZh: "问候",
      render(container, ctx) { /* build DOM inside container */ },
    });
    ctx.addSettingsCard({
      id: "custom",
      render(container, ctx) { /* custom controls under the plugin's settings form */ },
    });
  },
});
```

`ctx` offers:

| Member | Meaning |
| --- | --- |
| `ctx.id`, `ctx.name`, `ctx.version` | The plugin's identity. |
| `ctx.settings` | Current settings values (read-only copy; updated when settings are saved). |
| `ctx.call(action, args)` | Run one of the manifest's `actions`; returns its JSON reply. |
| `ctx.saveSettings(values)` | Save declared settings for this plugin; updates `ctx.settings` and emits `settings`. |
| `ctx.storage` | Per-plugin JSON state shared with actions and tools: `get`, `all`, `set`, `delete`, `clear`. |
| `ctx.addStatusItem({id, order, title, mount(node), update(node)})` | A small item in the composer's status bar; optional `update` runs again when the plugin list refreshes. |
| `ctx.addPanel({id, title, titleZh, render(container, ctx)})` | A tab in the side panel. |
| `ctx.addSettingsCard({id, render(container, ctx)})` | Extra settings UI on the plugin's card. |
| `ctx.on(event, handler)` | Subscribe to page events; returns an unsubscribe function. |
| `ctx.emit(event, detail)` | Emit a page event to other plugins. |
| `ctx.toast(message)` | Show a short notification. |
| `ctx.request(path, body)` | Call a same-origin `/api/...` endpoint (uses Freehand's auth headers). |

The page emits `ready` after plugin scripts load, `settings` (`{id, values}`) when settings are saved through
`ctx.saveSettings` or Settings → Plugins, and `plugins` (`{ids}`) after the plugin list is refreshed. It also
forwards these existing page events: `state` (the open conversation or workspace changed), `changes` (file changes
arrived), `session-created`, `read-change` and `storage`. A plugin can also inspect the page's `view` object or call
`/api/...` endpoints through `ctx.request`.

### Actions

An action is an external program with JSON on stdin and JSON or text on stdout:

```json
{
  "actions": {
    "greet": {"command": ["python", "actions/greet.py"], "timeout_s": 10}
  }
}
```

The request on stdin is:

```json
{"plugin": "hello", "action": "greet", "tool": null, "args": {"name": "Windows"},
 "cwd": "D:\work", "session": "", "settings": {"greeting": "Hello"}}
```

Environment variables `FREEHAND_PLUGIN_ID`, `FREEHAND_PLUGIN_DIR`, `FREEHAND_PLUGIN_DATA`, `FREEHAND_PLUGIN_STATE`
(the plugin's `state.json`), `FREEHAND_HOME` and `FREEHAND_PLUGIN_SETTINGS` (JSON) are set for the process. If stdout parses as a JSON object it is returned as-is;
other text comes back as `{"text": "..."}`. A non-zero exit or timeout is an error (`timeout_s` defaults to 30,
max 600 seconds). `ctx.call` posts to `/api/plugins/call`; from a terminal use
`freehand plugin call NAME ACTION '{"key": "value"}'`.

### Model tools

Setting `tools` adds functions to the model's tool list **only while the person has the plugin installed and
enabled**; with no plugins, Freehand's tools are unchanged (`bash`, and `request_input` where it applies).

```json
{
  "tools": [{
    "name": "weather_lookup",
    "description": "Look up the weather for a city.",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]},
    "command": ["node", "tools/weather.js"],
    "timeout_s": 60
  }]
}
```

Names are lowercase letters, digits and `_` (2–40 characters) and cannot be `bash` or `request_user_input`. The
request JSON has `tool` and `args`; stdout is what the model sees (stderr and a non-zero exit status are appended
when present). A tool failure never stops the turn. JSON Schema `parameters` is passed to the model as written.

### Hooks

```json
{"hooks": {"post_turn": [{"command": "node \"{plugin}/hooks/notify.js\"", "timeout_s": 10}]}}
```

Hooks use Freehand's existing hook system (`pre_bash` can block a command; other events are observational). User
plugins only — a repository's hooks are never loaded. `{plugin}` becomes the plugin's folder.


### MCP servers

```json
{"mcp": {"my-server": {"command": "npx", "args": ["-y", "my-mcp-server"], "env": {"ROOT": "{plugin}"}}}}
```

The server appears in `freehand mcp list` and in the model's MCP note alongside `mcp_servers` from `config.json`;
a server the person configured under the same name wins. User plugins only.

### Settings

```json
{
  "settings": [
    {"key": "greeting", "label": "Greeting", "type": "string", "default": "Hello"},
    {"key": "loud", "label": "Loud", "type": "boolean", "default": false},
    {"key": "count", "label": "Count", "type": "number", "default": 3},
    {"key": "mode", "label": "Mode", "type": "select", "options": ["calm", "bright"], "default": "calm"},
    {"key": "note", "label": "Note", "type": "text", "description": "Longer text."}
  ]
}
```

Types are `string`, `text`, `boolean`, `number` and `select` (with `options`). Values are stored in
`config.json` under `"plugins": {"settings": {"<id>": {...}}}` and are available to actions and tools in the
request JSON and `FREEHAND_PLUGIN_SETTINGS`, to hooks in the environment (`FREEHAND_PLUGIN_SETTINGS`) and to page
scripts as `ctx.settings`. Saving settings updates `ctx.settings` immediately and emits the `settings` event.

### Storage

Each plugin has one JSON object at `~/.freehand/plugin-data/<id>/state.json` that its page script, actions and
tools share. Page scripts use `ctx.storage`:

| Call | Meaning |
| --- | --- |
| `await ctx.storage.get(key)` | The stored value, or `undefined`. |
| `await ctx.storage.all()` | A copy of every key. |
| `await ctx.storage.set(key, value)` | Store one JSON value. |
| `await ctx.storage.delete(key)` | Remove one key. |
| `await ctx.storage.clear()` | Remove every key. |

Keys are 1–64 letters, digits, `_`, `-`, `.` or `:`; a plugin may keep up to 200 keys and 256 KB of serialized
state. Updates are atomic and available only while the plugin is installed and enabled. Actions and tools receive
the file's path as `FREEHAND_PLUGIN_STATE` and may read or write it directly (under the same lock file, `state.lock`,
if they run alongside the page), so a long-running job can persist progress that `ctx.storage.get` reads back.

## Enabling, disabling and config

`config.json` gains one optional object:

```json
{
  "plugins": {
    "disabled": ["hello"],
    "settings": {"hello": {"greeting": "Hi"}}
  }
}
```

`freehand plugin enable NAME` / `disable NAME` and the toggle in **Settings → Plugins** edit `disabled`. Disabled
or invalid plugins contribute nothing. Page scripts require a page reload after enabling or disabling; backend
contributions are re-read on every call or new session.

## Project plugins

A trusted folder's `.freehand/plugins/<id>/` may add slash commands and skills, just like its `.freehand/commands`
and `.freehand/skills`. Its `ui`, `tools`, `actions`, `hooks` and `mcp` are ignored (with a warning in Settings and
`freehand plugin list`); project files are never executed or added to the model's tools. The person can copy the
folder to `~/.freehand/plugins` to opt in. Untrusted folders contribute nothing.

## Trust and security

A plugin you install is full-trust code: its page script runs inside Freehand's page (with access to the page's
API calls and token), and its actions, tools and hooks run as your Windows user with your files and environment.
Only install plugins from people you trust, as with any browser extension or command-line tool. Freehand does not
sandbox plugin processes, does not load plugin code from untrusted folders, and never sends credentials to plugins
by itself (`FREEHAND_PLUGIN_SETTINGS` holds only the plugin's own declared settings). Do not write credentials or
`auth.json` contents into plugin logs or fixtures.

## CLI and HTTP reference

```text
freehand plugin list [--json]
freehand plugin new NAME [--dir FOLDER]
freehand plugin validate [PATH|NAME]
freehand plugin enable NAME
freehand plugin disable NAME
freehand plugin call NAME ACTION [JSON|-]
freehand plugin pack NAME [--out FILE]
freehand plugin install PATH [--replace]
freehand plugin remove NAME
```

The local server (behind the same sign-in as every other `/api/` route) exposes:

| Route | Body | Purpose |
| --- | --- | --- |
| `GET /api/plugins?cwd=...` | — | Everything Settings → Plugins shows. |
| `POST /api/plugins/toggle` | `{"id", "enabled", "cwd"?}` | Enable or disable one plugin. |
| `POST /api/plugins/settings` | `{"id", "values"}` | Validate and save declared settings. |
| `GET /api/plugins/storage?id=...` | — | One plugin's stored state (`{"id", "values"}`). |
| `POST /api/plugins/storage` | `{"id", "set"?, "remove"?, "clear"?}` | Apply one storage patch and return the new values. |
| `POST /api/plugins/call` | `{"id", "action", "args"?, "cwd"?, "session"?}` | Run an action. |
| `POST /api/plugins/new` | `{"name"}` | Create a starter plugin in `~/.freehand/plugins`. |
| `POST /api/plugins/install` | `{"path"?, "upload"?, "filename"?, "replace"?}` | Install a folder/zip path or a base64 zip upload. |
| `POST /api/plugins/remove` | `{"id"}` | Move an installed user plugin to `~/.freehand/plugin-trash/`. |
| `GET /plugin-assets/<id>/<path>` | — | Static files from an enabled user plugin (same-origin, host-checked). |

## Files

| Path | Contents |
| --- | --- |
| `src/freehand/runtime/plugins.py` | Stdlib/Python 3.9 validation, discovery, process runner and model tools. |
| `src/freehand/plugins.py` | Commands/skills/hooks/MCP, settings, actions, storage, pack/install/remove, template and API state. |
| `src/freehand/web/plugins.js`, `plugins.css` | Page loader, `window.freehandPlugins`, status items, panels. |
| `tests/test_plugins.py`, `tests/test_web_plugins.py` | Offline and real-browser coverage. |
