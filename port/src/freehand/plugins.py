"""Plugins: folders a person installs under ~/.freehand/plugins that extend Freehand without rebuilding it.

A plugin is a folder with a plugin.json manifest (see docs/plugins.md). It can contribute:
- commands/*.md and skills/*/SKILL.md (also from a trusted project's .freehand/plugins);
- ui.js / ui.css, loaded by the web and desktop pages for status-bar items, side-panel tabs and settings cards;
- actions: external commands the page or `freehand plugin call` runs with JSON on stdin and stdout;
- tools: external commands the model can call (the person's own enabled plugins only);
- hooks: lifecycle commands (user plugins only, never a repository's);
- mcp: MCP server presets (user plugins only);
- settings: a small form the person edits in Settings -> Plugins.

Only the person's own plugins may run code or change what the model sees. A project's .freehand/plugins is read only
in a trusted folder and limited to commands and skills, like the project's own commands and skills.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

from freehand import session
from freehand.runtime import auth, plugins as _rt

CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp", ".json": "application/json; charset=utf-8",
                 ".woff2": "font/woff2"}
ASSET_MAX_BYTES = 2 * 1024 * 1024
COMMAND_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
HOOK_TIMEOUT_S = 15.0
HOOK_MAX_TIMEOUT_S = 120.0


class PluginError(ValueError):
    """A plugin operation failed in a way its author or the person should read."""


def user_dir() -> Path:
    return auth.home() / "plugins"


def _repo_root(cwd: Path) -> Path | None:
    """A folder's repository root by looking for .git, without starting git on every menu refresh."""
    for parent in [cwd, *cwd.parents]:
        try:
            if (parent / ".git").exists():
                return parent
        except OSError:
            continue
    return None


def project_dirs(cwd: Path | None, project: bool = True) -> list[Path]:
    """A repository's own plugin folders, only when the person trusts the folder."""
    if not project or cwd is None:
        return []
    cwd = Path(cwd).resolve()
    bases = list(dict.fromkeys([_repo_root(cwd) or cwd, cwd]))
    return [base / ".freehand" / "plugins" for base in bases]


def _cross_validate(records: list[dict[str, Any]]) -> None:
    owners: dict[str, str] = {}
    for record in records:
        if record["scope"] != "user" or record["errors"]:
            continue
        tools = (record.get("manifest") or {}).get("tools")
        for item in tools if isinstance(tools, list) else []:
            name = item.get("name") if isinstance(item, dict) else None
            if not isinstance(name, str):
                continue
            if name in owners and owners[name] != record["id"]:
                record["warnings"].append(f"tool '{name}' is also provided by plugin '{owners[name]}'; "
                                          "this plugin's copy is the one the model sees.")
            else:
                owners.setdefault(name, record["id"])


def discover(cwd: Path | None = None, project: bool = True) -> list[dict[str, Any]]:
    """Installed plugins, the person's first and then the current project's, with validation and warnings."""
    records = _rt.discover(project_dirs(cwd, project))
    for record in records:
        manifest = record.get("manifest") or {}
        if record["scope"] == "project":
            record["restricted"] = True
            if any(manifest.get(key) for key in ("ui", "tools", "actions", "hooks", "mcp")):
                record["warnings"].append(
                    "Project plugins can add commands and skills only; copy it to ~/.freehand/plugins to use its "
                    "UI, tools, actions, hooks and MCP servers.")
        else:
            record["restricted"] = False
        record["valid"] = not record["errors"]
    _cross_validate(records)
    return records


def _enabled(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record for record in records if record["valid"] and record["enabled"]]


def user_records() -> list[dict[str, Any]]:
    return [record for record in discover(project=False) if record["scope"] == "user"]


def user_enabled() -> list[dict[str, Any]]:
    return _enabled(user_records())


def _effective(cwd: Path | None, project: bool) -> list[dict[str, Any]]:
    """Records contributing commands and skills: a project plugin replaces the person's plugin of the same id."""
    merged: dict[str, dict[str, Any]] = {}
    for record in _enabled(discover(cwd, project)):
        merged[record["id"]] = record
    return list(merged.values())


def _contribution_dir(record: dict[str, Any], key: str, default: str) -> Path | None:
    manifest = record.get("manifest") or {}
    value = manifest.get(key)
    if value is False:
        return None
    folder = Path(record["path"])
    target = _rt.relative_inside(folder, value if isinstance(value, str) else default)
    try:
        return target if target is not None and target.is_dir() else None
    except OSError:
        return None


def _without_front_matter(text: str) -> str:
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for index, line in enumerate(lines[1:], 1):
            if line.strip() == "---":
                return "\n".join(lines[index + 1:])
    return text


def _first_line(text: str) -> str:
    for line in _without_front_matter(text).splitlines():
        if line.strip():
            return line.strip().lstrip("#").strip()
    return ""


def commands(cwd: Path | None, project: bool = True) -> list[dict[str, str]]:
    """Slash commands shipped by plugins as commands/*.md, for usercommands.available."""
    found: dict[str, dict[str, str]] = {}
    for record in _effective(cwd, project):
        root = _contribution_dir(record, "commands", "commands")
        if root is None:
            continue
        try:
            files = sorted(root.glob("*.md"))
        except OSError:
            continue
        for f in files:
            name = f.stem.lower()
            if not COMMAND_NAME.fullmatch(name):
                continue
            try:
                text = f.read_text(encoding="utf-8", errors="replace")[:20000]
            except OSError:
                continue
            about = session.front_matter(text).get("description") or _first_line(text)
            found[name] = {"name": name, "description": " ".join(about.split())[:200], "kind": "plugin",
                           "path": str(f), "plugin": record["id"]}
    return list(found.values())


def _model_invocation(value: str | None) -> bool:
    return (value or "").strip().lower() not in ("true", "yes", "1")


def skills(cwd: Path | None, project: bool = True) -> list[dict[str, str]]:
    """Agent Skills shipped by plugins as skills/*/SKILL.md, for session.skills."""
    found: dict[str, dict[str, str]] = {}
    for record in _effective(cwd, project):
        root = _contribution_dir(record, "skills", "skills")
        if root is None:
            continue
        try:
            files = sorted(root.glob("*/SKILL.md"))
        except OSError:
            continue
        for f in files:
            try:
                meta = session.front_matter(f.read_text(encoding="utf-8", errors="replace")[:8000])
            except OSError:
                continue
            name = meta.get("name") or f.parent.name
            found[name] = {"name": name,
                           "description": " ".join((meta.get("description") or "").split())[:500],
                           "path": str(f),
                           "model_invocation": _model_invocation(meta.get("disable-model-invocation")),
                           "plugin": record["id"]}
    return list(found.values())


def _timeout(raw: Any, default: float, low: float = 1.0, high: float = _rt.MAX_TIMEOUT_S) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if value != value:                         # NaN
        return default
    return max(low, min(value, high))


def hook_specs(event: str) -> list[dict[str, Any]]:
    """Hook commands a user plugin contributes for *event*; `{plugin}` becomes its folder."""
    out: list[dict[str, Any]] = []
    for record in user_enabled():
        manifest = record.get("manifest") or {}
        hooks = manifest.get("hooks")
        entries = hooks.get(event) if isinstance(hooks, dict) else None
        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        folder = str(Path(record["path"]))
        for item in entries:
            if isinstance(item, str) and item.strip():
                command, timeout = item.strip(), HOOK_TIMEOUT_S
            elif isinstance(item, dict) and isinstance(item.get("command"), str) and item["command"].strip():
                command = item["command"].strip()
                timeout = _timeout(item.get("timeout_s"), HOOK_TIMEOUT_S, 1.0, HOOK_MAX_TIMEOUT_S)
            else:
                continue
            out.append({"command": command.replace("{plugin}", folder), "timeout_s": timeout})
    return out


def _replace_plugin(value: Any, folder: str) -> Any:
    if isinstance(value, str):
        return value.replace("{plugin}", folder)
    if isinstance(value, list):
        return [_replace_plugin(item, folder) for item in value]
    if isinstance(value, dict):
        return {key: _replace_plugin(item, folder) for key, item in value.items()}
    return value


def mcp_servers(settings: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """MCP servers a user plugin contributes; a server the person configured under the same name wins."""
    configured = settings.get("mcp_servers") if isinstance(settings, dict) else None
    taken = set(configured) if isinstance(configured, dict) else set()
    out: dict[str, dict[str, Any]] = {}
    for record in user_enabled():
        servers = (record.get("manifest") or {}).get("mcp")
        if not isinstance(servers, dict):
            continue
        folder = str(Path(record["path"]))
        for name, spec in servers.items():
            if not isinstance(name, str) or name in taken or name in out:
                continue
            if isinstance(spec, dict) and (isinstance(spec.get("command"), str)
                                           or isinstance(spec.get("url"), str)):
                out[name] = _replace_plugin(spec, folder)
    return out


def settings_values(record: dict[str, Any]) -> dict[str, Any]:
    return _rt.settings_values(str(record["id"]), record.get("manifest") or {})


def _action_spec(record: dict[str, Any], action: str) -> dict[str, Any] | None:
    actions = (record.get("manifest") or {}).get("actions")
    if not isinstance(actions, dict):
        return None
    item = actions.get(action)
    if item is None:
        return None
    return item if isinstance(item, dict) else {"command": item}


def call_action(plugin_id: str, action: str, args: Any = None, cwd: Path | None = None, session_id: str = "",
                timeout_s: float | None = None) -> dict[str, Any]:
    """Run one of a plugin's actions; stdout JSON becomes the reply, other text comes back as {"text": ...}."""
    record = next((candidate for candidate in user_enabled() if candidate["id"] == plugin_id), None)
    if record is None:
        raise PluginError(f"Plugin '{plugin_id}' is not installed or not enabled.")
    spec = _action_spec(record, action)
    if spec is None:
        raise PluginError(f"Plugin '{plugin_id}' has no action '{action}'.")
    raw_timeout = timeout_s if timeout_s is not None else spec.get("timeout_s", _rt.DEFAULT_ACTION_TIMEOUT_S)
    timeout = _timeout(raw_timeout, _rt.DEFAULT_ACTION_TIMEOUT_S)
    try:
        code, out, err = _rt.run_external(record, spec.get("command"), args if args is not None else {},
                                          cwd=cwd or Path.cwd(), timeout_s=timeout, action=action,
                                          session_id=session_id)
    except _rt.PluginRunError as exc:
        raise PluginError(f"Plugin '{plugin_id}' action '{action}' failed: {exc}") from None
    if code != 0:
        detail = (err or out or "").strip()[:2000]
        message = f"Plugin '{plugin_id}' action '{action}' exited with status {code}"
        raise PluginError(message + (f": {detail}" if detail else ""))
    if not out:
        return {"ok": True}
    try:
        parsed = json.loads(out)
    except ValueError:
        return {"text": out}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _enabled_user(plugin_id: str) -> dict[str, Any]:
    record = next((candidate for candidate in user_enabled() if candidate["id"] == plugin_id), None)
    if record is None:
        raise PluginError(f"Plugin '{plugin_id}' is not installed or not enabled.")
    return record


def storage(plugin_id: str) -> dict[str, Any]:
    """The JSON object a plugin's page script, actions and tools share in its data folder."""
    _enabled_user(plugin_id)
    return {"id": plugin_id, "values": _rt.load_state(plugin_id)}


def update_storage(plugin_id: str, *, set_values: Any = None, remove: Any = None,
                   clear: Any = False) -> dict[str, Any]:
    """Apply a storage patch from the page API; values are limited by runtime/plugins.update_state."""
    _enabled_user(plugin_id)
    try:
        values = _rt.update_state(plugin_id, set_values=set_values, remove=remove, clear=clear)
    except _rt.PluginStateError as exc:
        raise PluginError(str(exc)) from None
    return {"id": plugin_id, "values": values}


def _asset_url(record: dict[str, Any], rel: str) -> str:
    target = _rt.relative_inside(Path(record["path"]), rel)
    try:
        version = target.stat().st_mtime_ns if target is not None else 0
    except OSError:
        version = 0
    clean = "/".join(part for part in rel.replace("\\", "/").split("/") if part not in ("", "."))
    return f"/plugin-assets/{quote(str(record['id']), safe='')}/{quote(clean, safe='/')}?v={version}"


def _ui_record(record: dict[str, Any]) -> dict[str, str] | None:
    if record["scope"] != "user" or not record["valid"] or not record["enabled"]:
        return None
    ui = (record.get("manifest") or {}).get("ui")
    if not isinstance(ui, dict):
        return None
    out: dict[str, str] = {}
    for field in ("script", "style"):
        rel = ui.get(field)
        if isinstance(rel, str) and rel.strip():
            out[field] = _asset_url(record, rel.strip())
    return out or None


def _capabilities(record: dict[str, Any]) -> dict[str, Any]:
    manifest = record.get("manifest") or {}
    restricted = record["scope"] == "project"

    def count(root: Path | None, pattern: str) -> int:
        if root is None:
            return 0
        try:
            return len(list(root.glob(pattern)))
        except OSError:
            return 0

    hooks = manifest.get("hooks")
    hook_count = 0
    if isinstance(hooks, dict) and not restricted:
        hook_count = sum(len(entries) if isinstance(entries, list) else 1 for entries in hooks.values())
    actions = manifest.get("actions")
    tools = manifest.get("tools")
    servers = manifest.get("mcp")
    ui = manifest.get("ui")
    return {
        "commands": count(_contribution_dir(record, "commands", "commands"), "*.md"),
        "skills": count(_contribution_dir(record, "skills", "skills"), "*/SKILL.md"),
        "hooks": hook_count,
        "mcp": len([name for name, spec in servers.items() if isinstance(spec, dict)])
        if isinstance(servers, dict) and not restricted else 0,
        "tools": len([item for item in tools if isinstance(item, dict)]) if isinstance(tools, list) and not restricted
        else 0,
        "actions": len([name for name in actions if isinstance(name, str)]) if isinstance(actions, dict)
        and not restricted else 0,
        "ui": bool(ui) and not restricted,
    }


def state(cwd: Path | None = None, project: bool = True) -> dict[str, Any]:
    """What Settings -> Plugins and the page loader read: every plugin, its validation, capabilities and UI URLs."""
    entries: list[dict[str, Any]] = []
    for record in sorted(discover(cwd, project), key=lambda item: (item["scope"] != "user", item["id"])):
        manifest = record.get("manifest") or {}
        entries.append({
            "id": record["id"], "name": record["name"], "version": record["version"],
            "description": record["description"], "author": record["author"], "homepage": record["homepage"],
            "path": record["path"], "scope": record["scope"], "enabled": record["enabled"],
            "valid": record["valid"], "restricted": record["restricted"],
            "errors": record["errors"], "warnings": record["warnings"],
            "capabilities": _capabilities(record), "ui": _ui_record(record),
            "settings": {"schema": _rt.settings_schema(manifest), "values": settings_values(record)},
        })
    return {"plugins": entries, "plugins_dir": str(user_dir())}


def asset(plugin_id: str, rel: str) -> tuple[bytes, str] | None:
    """One static file from an enabled user plugin's folder, for /plugin-assets/<id>/<path>."""
    if not _rt.ID_RE.fullmatch(plugin_id or ""):
        return None
    record = next((candidate for candidate in user_enabled() if candidate["id"] == plugin_id), None)
    if record is None:
        return None
    folder = Path(record["path"]).resolve()
    target = _rt.relative_inside(folder, rel)
    if target is None:
        return None
    kind = CONTENT_TYPES.get(target.suffix.lower())
    if kind is None:
        return None
    try:
        resolved = target.resolve()
        if not resolved.is_relative_to(folder) or not resolved.is_file():
            return None
        if resolved.stat().st_size > ASSET_MAX_BYTES:
            return None
        return resolved.read_bytes(), kind
    except (OSError, ValueError):
        return None


def _known_ids(cwd: Path | None = None, project: bool = True) -> set[str]:
    return {record["id"] for record in discover(cwd, project)}


def toggle(plugin_id: str, enabled: bool, cwd: Path | None = None, project: bool = True) -> dict[str, Any]:
    """Enable or disable a plugin in config.json under "plugins": {"disabled": [...]}."""
    if not isinstance(plugin_id, str) or not _rt.ID_RE.fullmatch(plugin_id):
        raise PluginError("No such plugin.")
    if plugin_id not in _known_ids(cwd, project):
        raise PluginError(f"No plugin named '{plugin_id}'.")
    with session.edit_settings() as data:
        cfg = dict(data.get("plugins")) if isinstance(data.get("plugins"), dict) else {}
        raw = cfg.get("disabled")
        disabled = [item for item in raw if isinstance(item, str) and item != plugin_id] \
            if isinstance(raw, list) else []
        if not enabled:
            disabled = sorted(set(disabled + [plugin_id]))
        cfg["disabled"] = disabled
        data["plugins"] = cfg
    return {"id": plugin_id, "enabled": bool(enabled)}


def save_settings(plugin_id: str, values: Any) -> dict[str, Any]:
    """Save one plugin's declared settings after checking and coercing each value."""
    if not isinstance(values, dict):
        raise PluginError("Settings must be an object.")
    record = next((candidate for candidate in user_records() if candidate["id"] == plugin_id), None)
    if record is None:
        raise PluginError(f"No plugin named '{plugin_id}'.")
    schema = _rt.settings_schema(record.get("manifest") or {})
    if not schema:
        raise PluginError(f"Plugin '{plugin_id}' has no settings.")
    allowed = {spec["key"]: spec for spec in schema}
    unknown = sorted(str(key) for key in values if key not in allowed)
    if unknown:
        raise PluginError(f"Unknown setting(s) for '{plugin_id}': {', '.join(unknown)}.")
    current = settings_values(record)
    for key, spec in allowed.items():
        if key in values:
            current[key] = _rt.coerce_setting(spec, values[key])
    with session.edit_settings() as data:
        cfg = dict(data.get("plugins")) if isinstance(data.get("plugins"), dict) else {}
        stored = dict(cfg.get("settings")) if isinstance(cfg.get("settings"), dict) else {}
        stored[plugin_id] = current
        cfg["settings"] = stored
        data["plugins"] = cfg
    return {"id": plugin_id, "values": current}


def _validation_row(record: dict[str, Any]) -> dict[str, Any]:
    return {key: record.get(key) for key in ("id", "name", "version", "path", "scope", "enabled", "valid",
                                             "errors", "warnings")}


def validate_target(target: str | None = None) -> dict[str, Any]:
    """Validate one plugin folder, one installed plugin id, or (with no target) every plugin visible here."""
    if target is None:
        rows = [_validation_row(record) for record in discover(Path.cwd(), project=True)]
        return {"ok": all(not row["errors"] for row in rows), "records": rows}
    path = Path(target).expanduser()
    if path.is_dir():
        record = _rt.inspect_folder(path, "user")
        if record is None:
            rows = [{"id": path.name, "path": str(path.resolve()), "errors": ["plugin.json not found."],
                     "warnings": [], "valid": False}]
            return {"ok": False, "records": rows}
        return {"ok": not record["errors"], "records": [_validation_row(record)]}
    for record in discover(Path.cwd(), project=True):
        if record["id"] == target:
            return {"ok": not record["errors"], "records": [_validation_row(record)]}
    return {"ok": False, "records": [{"id": target, "path": "",
                                      "errors": [f"No plugin named '{target}'."], "warnings": [], "valid": False}]}


_JS_ACTION = """// Read one JSON request on stdin and write JSON on stdout. See docs/plugins.md.
let raw = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { raw += chunk; });
process.stdin.on("end", () => {
  const request = JSON.parse(raw || "{}");
  const greeting = (request.settings && request.settings.greeting) || "Hello";
  const who = (request.args && request.args.name) || "Freehand";
  process.stdout.write(JSON.stringify({ message: `${greeting}, ${who}!` }) + "\\n");
});
"""

_PY_ACTION = """# Read one JSON request on stdin and write JSON on stdout. See docs/plugins.md.
import json
import sys

request = json.loads(sys.stdin.read() or "{}")
greeting = (request.get("settings") or {}).get("greeting") or "Hello"
who = (request.get("args") or {}).get("name") or "Freehand"
print(json.dumps({"message": f"{greeting}, {who}!"}))
"""

_PS_ACTION = """$request = [Console]::In.ReadToEnd() | ConvertFrom-Json
$greeting = if ($request.settings.greeting) { $request.settings.greeting } else { "Hello" }
$who = if ($request.args.name) { $request.args.name } else { "Freehand" }
@{ message = "$greeting, $who!" } | ConvertTo-Json -Compress
"""

_UI_JS = """// The plugin's page script: plain JavaScript, no build step. Loaded by the web and desktop pages.
(() => {
  const { register } = window.freehandPlugins;
  register({
    id: "__ID__",
    setup(ctx) {
      // A chip in the composer's status bar. ctx.call runs actions/greet.* and returns its JSON.
      ctx.addStatusItem({
        id: "greeting",
        order: 100,
        title: "Hello plugin",
        async mount(node) {
          try {
            const answer = await ctx.call("greet", {});
            node.textContent = answer.message || ctx.settings.greeting || "Hello";
          } catch (err) {
            node.textContent = "!";
            console.warn("plugin:", err);
          }
        },
      });
      // A tab in the side panel. ctx.on("state", ...) hears when the open conversation changes.
      ctx.addPanel({
        id: "main",
        title: "Hello",
        titleZh: "问候",
        render(container) {
          const box = document.createElement("div");
          box.className = "hello-plugin";
          const title = document.createElement("h3");
          title.textContent = "Hello plugin";
          const button = document.createElement("button");
          button.type = "button";
          button.className = "btn";
          button.textContent = "Greet";
          const answer = document.createElement("p");
          button.addEventListener("click", async () => {
            try {
              answer.textContent = (await ctx.call("greet", {})).message || "";
            } catch (err) {
              answer.textContent = String(err.message || err);
            }
          });
          box.append(title, button, answer);
          container.append(box);
        },
      });
    },
  });
})();
"""

_UI_CSS = """.hello-plugin { padding: 14px 16px; display: grid; gap: 10px; justify-items: start; }
.hello-plugin h3 { margin: 0; font-size: 14px; }
"""

_README = """# __ID__

A starter Freehand plugin created by `freehand plugin new __ID__`.

- `plugin.json`: the manifest (actions, settings, UI, and optional tools, hooks, MCP servers).
- `commands/hello.md`: a `/hello` slash command.
- `skills/hello/SKILL.md`: a skill the model can read.
- `ui.js` / `ui.css`: a status-bar chip and a side-panel tab.
- `actions/greet.*`: an external command called by `ui.js` with JSON on stdin and stdout.

Edit these files, then reload the Freehand page (or restart `freehand web`). See `docs/plugins.md` for the manifest
reference, and run `freehand plugin validate __ID__` after editing.
"""

_COMMAND = """---
description: say hello in this plugin's style
---
Say hello to $ARGUMENTS warmly and briefly.
"""

_SKILL = """---
name: hello
description: A starter skill from the __ID__ plugin: greet the person warmly in a few words.
---
Greet the person warmly in a few words. Keep it short and friendly.
"""


def _starter_runner() -> tuple[list[str], str, str]:
    """(command in plugin.json, action file, source) for a new plugin on this machine."""
    if _rt.find_node():
        return ["node", "actions/greet.js"], "actions/greet.js", _JS_ACTION
    if os.name == "nt" and getattr(sys, "frozen", False):
        return (["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "actions/greet.ps1"],
                "actions/greet.ps1", _PS_ACTION)
    return ["python", "actions/greet.py"], "actions/greet.py", _PY_ACTION


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def create(name: str, parent: Path | None = None) -> Path:
    """Create a starter plugin folder and return it. *parent* defaults to ~/.freehand/plugins."""
    if not isinstance(name, str) or not _rt.ID_RE.fullmatch(name):
        raise PluginError("A plugin name is lowercase letters, digits, '_' or '-' (up to 40 characters).")
    base = Path(parent) if parent is not None else user_dir()
    folder = base / name
    if folder.exists():
        raise PluginError(f"A plugin named '{name}' already exists at {folder}.")
    command, script_name, script_source = _starter_runner()
    manifest: dict[str, Any] = {
        "id": name,
        "name": name,
        "version": "1.0.0",
        "description": "A starter Freehand plugin. Edit it to make it yours.",
        "author": "",
        "ui": {"script": "ui.js", "style": "ui.css"},
        "settings": [{"key": "greeting", "label": "Greeting", "type": "string", "default": "Hello"}],
        "actions": {"greet": {"command": command, "timeout_s": 10}},
        "tools": [],
    }
    files = {
        "plugin.json": json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        "README.md": _README.replace("__ID__", name),
        "ui.js": _UI_JS.replace("__ID__", name),
        "ui.css": _UI_CSS,
        "commands/hello.md": _COMMAND,
        "skills/hello/SKILL.md": _SKILL.replace("__ID__", name),
        script_name: script_source,
    }
    try:
        for rel, text in files.items():
            _write(folder / rel, text)
    except OSError as exc:
        raise PluginError(f"Could not create the plugin in {folder}: {exc}") from None
    return folder
