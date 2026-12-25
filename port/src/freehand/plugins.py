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

import base64
import contextlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote

from freehand import session
from freehand.runtime import auth, host, plugins as _rt

CONTENT_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp", ".json": "application/json; charset=utf-8",
                 ".woff2": "font/woff2"}
ASSET_MAX_BYTES = 2 * 1024 * 1024
COMMAND_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
HOOK_TIMEOUT_S = 15.0
HOOK_MAX_TIMEOUT_S = 120.0
PLUGIN_ARCHIVE_MAX_BYTES = 32 * 1024 * 1024
PLUGIN_UNPACKED_MAX_BYTES = 128 * 1024 * 1024
PLUGIN_ARCHIVE_MAX_ENTRIES = 5000
PLUGIN_SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", ".pytest_cache"}
PLUGIN_SKIP_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
PLUGIN_SKIP_SUFFIXES = {".pyc", ".pyo"}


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


def _has_plugin_folder(root: Path) -> bool:
    try:
        return root.is_dir() and any(child.is_dir() for child in root.iterdir())
    except OSError:
        return False


def discover(cwd: Path | None = None, project: bool = True) -> list[dict[str, Any]]:
    """Installed plugins, the person's first and then the current project's, with validation and warnings."""
    dirs = project_dirs(cwd, project)
    # Avoid reading config.json when there is nothing to discover (and keep skill scans from touching other files).
    if not any(_has_plugin_folder(folder) for folder in (user_dir(), *dirs)):
        return []
    records = _rt.discover(dirs)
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


def _trash_path(plugin_id: str) -> Path:
    root = auth.home() / "plugin-trash"
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PluginError(f"Could not create {root}: {exc}") from None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = root / f"{plugin_id}-{stamp}"
    counter = 2
    while candidate.exists():
        candidate = root / f"{plugin_id}-{stamp}-{counter}"
        counter += 1
    return candidate


def _skip_name(name: str) -> bool:
    return name in PLUGIN_SKIP_FILES or Path(name).suffix.lower() in PLUGIN_SKIP_SUFFIXES


def _copy_ignore(folder: str, names: list[str]) -> set[str]:
    return {name for name in names if name in PLUGIN_SKIP_DIRS or _skip_name(name)}


def _plugin_root(base: Path, source: str) -> Path:
    if (base / "plugin.json").is_file():
        return base
    try:
        children = sorted(child for child in base.iterdir() if child.is_dir() and child.name != "__MACOSX")
    except OSError as exc:
        raise PluginError(f"Could not read the {source}: {exc}") from None
    candidates = [child for child in children if (child / "plugin.json").is_file()]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise PluginError(f"The {source} has more than one folder with plugin.json; install one plugin at a time.")
    raise PluginError(f"No plugin.json was found at the root of the {source} or in a single top-level folder.")


def _archive_extract(archive: Path, dest: Path) -> None:
    try:
        bundle = zipfile.ZipFile(archive)
    except (OSError, zipfile.BadZipFile) as exc:
        raise PluginError(f"Could not open the plugin archive: {exc}") from None
    total = 0
    with bundle:
        infos = bundle.infolist()
        if len(infos) > PLUGIN_ARCHIVE_MAX_ENTRIES:
            raise PluginError(f"The plugin archive has more than {PLUGIN_ARCHIVE_MAX_ENTRIES} entries.")
        for info in infos:
            name = info.filename.replace("\\", "/")
            if info.flag_bits & 0x1:
                raise PluginError("Encrypted plugin archives are not supported.")
            if stat.S_ISLNK(info.external_attr >> 16):
                raise PluginError("The plugin archive contains a symbolic link; zip plain files instead.")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name) or "\x00" in name:
                raise PluginError(f"The plugin archive contains an absolute path: {info.filename}")
            parts = [part for part in name.split("/") if part not in ("", ".")]
            if not parts:
                continue
            if any(part == ".." for part in parts):
                raise PluginError(f"The plugin archive contains a path outside its folder: {info.filename}")
            if parts[0] == "__MACOSX":
                continue
            target = dest.joinpath(*parts)
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with bundle.open(info) as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > PLUGIN_UNPACKED_MAX_BYTES:
                            limit = PLUGIN_UNPACKED_MAX_BYTES // (1024 * 1024)
                            raise PluginError(f"The plugin archive unpacks to more than {limit} MB.")
                        output.write(chunk)
            except PluginError:
                raise
            except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
                raise PluginError(f"Could not unpack {info.filename}: {exc}") from None


def _manifest_id(root: Path) -> str:
    try:
        data = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PluginError(f"plugin.json could not be read: {exc}") from None
    raw = data.get("id") if isinstance(data, dict) else None
    if not isinstance(raw, str) or not _rt.ID_RE.fullmatch(raw):
        raise PluginError("plugin.json id must be lowercase letters, digits, '_' or '-' (up to 40 characters).")
    return raw


def install(source: Path | str, *, replace: bool = False) -> dict[str, Any]:
    """Install a plugin folder or .zip into ~/.freehand/plugins, validating it before anything is replaced."""
    source_path = Path(source).expanduser()
    try:
        exists = source_path.exists()
    except OSError as exc:
        raise PluginError(f"Could not read {source_path}: {exc}") from None
    if not exists:
        raise PluginError(f"No such plugin folder or zip: {source_path}")
    try:
        with tempfile.TemporaryDirectory(prefix="freehand-plugin-") as tmp:
            work = Path(tmp)
            payload = work / "unpacked"
            if source_path.is_dir():
                root = _plugin_root(source_path, "folder")
                try:
                    shutil.copytree(root, payload, ignore=_copy_ignore)
                except OSError as exc:
                    raise PluginError(f"Could not copy the plugin folder: {exc}") from None
                root = payload
            else:
                payload.mkdir()
                _archive_extract(source_path, payload)
                root = _plugin_root(payload, "archive")
            plugin_id = _manifest_id(root)
            stage = work / plugin_id
            if root.resolve() != stage.resolve():
                shutil.move(str(root), str(stage))
            record = _rt.inspect_folder(stage, "user")
            if record is None:
                raise PluginError("The plugin source has no plugin.json.")
            if record["errors"]:
                raise PluginError(f"Plugin '{plugin_id}' is not valid: " + "; ".join(record["errors"]))
            base = user_dir()
            base.mkdir(parents=True, exist_ok=True)
            target = base / plugin_id
            if target.exists() and not replace:
                raise PluginError(f"Plugin '{plugin_id}' is already installed at {target}; "
                                  "use replace to overwrite it.")
            home = auth.home()
            home.mkdir(parents=True, exist_ok=True)
            sync = Path(tempfile.mkdtemp(prefix=".plugin-install-", dir=str(home)))
            try:
                staged = sync / plugin_id
                shutil.copytree(stage, staged)
                replaced = target.exists()
                backup: Path | None = None
                if replaced:
                    if target.is_symlink() or not target.is_dir():
                        raise PluginError(f"'{target}' exists and is not a plugin folder; move it away first.")
                    backup = _trash_path(plugin_id)
                    shutil.move(str(target), str(backup))
                try:
                    shutil.move(str(staged), str(target))
                except BaseException:
                    if backup is not None and not target.exists():
                        with contextlib.suppress(OSError):
                            shutil.move(str(backup), str(target))
                    raise
            finally:
                shutil.rmtree(sync, ignore_errors=True)
            return {"id": plugin_id, "path": str(target), "replaced": replaced}
    except OSError as exc:
        raise PluginError(f"Could not install the plugin: {exc}") from None

def install_upload(encoded: Any, *, filename: str = "", replace: bool = False) -> dict[str, Any]:
    """Install a plugin .zip uploaded by the page as base64 text."""
    if not isinstance(encoded, str) or not encoded.strip():
        raise PluginError("Choose a plugin .zip to install.")
    if Path(filename).suffix.lower() not in ("", ".zip"):
        raise PluginError("Upload a .zip plugin archive.")
    limit = PLUGIN_ARCHIVE_MAX_BYTES // (1024 * 1024)
    if len(encoded) > (PLUGIN_ARCHIVE_MAX_BYTES * 4) // 3 + 64:
        raise PluginError(f"Plugin archives are limited to {limit} MB.")
    try:
        raw = base64.b64decode(encoded.strip(), validate=True)
    except ValueError as exc:
        raise PluginError(f"The upload is not valid base64: {exc}") from None
    if len(raw) > PLUGIN_ARCHIVE_MAX_BYTES:
        raise PluginError(f"Plugin archives are limited to {limit} MB.")
    handle = tempfile.NamedTemporaryFile(prefix="freehand-plugin-", suffix=".zip", delete=False)
    try:
        with handle:
            handle.write(raw)
        return install(Path(handle.name), replace=replace)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(handle.name)


def remove(plugin_id: str) -> dict[str, Any]:
    """Move one installed user plugin folder to ~/.freehand/plugin-trash and forget its config entries."""
    if not isinstance(plugin_id, str) or not _rt.ID_RE.fullmatch(plugin_id):
        raise PluginError("No such plugin.")
    folder = user_dir() / plugin_id
    try:
        if folder.is_symlink() or not folder.is_dir() or not (folder / "plugin.json").is_file():
            raise PluginError(f"No plugin named '{plugin_id}'.")
    except OSError as exc:
        raise PluginError(f"Could not read the plugin folder: {exc}") from None
    dest = _trash_path(plugin_id)
    try:
        shutil.move(str(folder), str(dest))
    except OSError as exc:
        raise PluginError(f"Could not remove plugin '{plugin_id}': {exc}") from None
    try:
        with session.edit_settings() as data:
            cfg = dict(data.get("plugins")) if isinstance(data.get("plugins"), dict) else {}
            raw = cfg.get("disabled")
            if isinstance(raw, list):
                cfg["disabled"] = [item for item in raw if item != plugin_id]
            stored = cfg.get("settings")
            if isinstance(stored, dict):
                kept = dict(stored)
                kept.pop(plugin_id, None)
                cfg["settings"] = kept
            data["plugins"] = cfg
    except BaseException:
        with contextlib.suppress(OSError):
            shutil.move(str(dest), str(folder))
        raise
    return {"id": plugin_id, "path": str(folder), "trash": str(dest)}


def _pack_name(plugin_id: str, version: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", version).strip("._-")
    return f"{plugin_id}-{clean}.zip" if clean else f"{plugin_id}.zip"


def _pack_files(folder: Path) -> list[Path]:
    files: list[Path] = []
    for root, dirs, names in os.walk(folder, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in PLUGIN_SKIP_DIRS)
        for name in sorted(names):
            if _skip_name(name):
                continue
            path = Path(root) / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                continue
            files.append(path)
    return files


def pack(plugin_id: str, out: Path | str | None = None, cwd: Path | None = None) -> Path:
    """Zip one installed user plugin, with its id as the archive's top-level folder, for sharing."""
    record = next((item for item in user_records() if item["id"] == plugin_id), None)
    if record is None:
        raise PluginError(f"No plugin named '{plugin_id}'.")
    if record["errors"]:
        raise PluginError(f"Plugin '{plugin_id}' has errors; run `freehand plugin validate {plugin_id}` first: "
                          + record["errors"][0])
    folder = Path(record["path"])
    destination = Path(out).expanduser() if out else None
    if destination is None:
        destination = (Path(cwd) if cwd else Path.cwd()) / _pack_name(plugin_id, record["version"])
    elif destination.is_dir():
        destination = destination / _pack_name(plugin_id, record["version"])
    destination = destination.resolve()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise PluginError(f"Could not create {destination.parent}: {exc}") from None
    files = [path for path in _pack_files(folder) if path.resolve() != destination]
    fd, temp_name = tempfile.mkstemp(prefix=".plugin-pack-", suffix=".zip", dir=str(destination.parent))
    os.close(fd)
    try:
        with zipfile.ZipFile(temp_name, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as bundle:
            for path in files:
                arcname = f"{plugin_id}/{path.relative_to(folder).as_posix()}"
                bundle.write(path, arcname)
        host.replace_file(temp_name, destination, timeout=2.0)
    except (OSError, ValueError) as exc:
        raise PluginError(f"Could not pack plugin '{plugin_id}': {exc}") from None
    finally:
        with contextlib.suppress(OSError):
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    return destination
