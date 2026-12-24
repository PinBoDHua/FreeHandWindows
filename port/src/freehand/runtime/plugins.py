"""Plugins the runtime understands: the tools a person's installed plugins add to the model, and the external
process runner that actions and tools share.

A plugin is a folder under $FREEHAND_HOME/plugins (default ~/.freehand/plugins) with a plugin.json manifest. Only
the person's own plugins can add tools; a repository's .freehand/plugins is restricted by freehand/plugins.py to
commands and skills, so a repository cannot widen the model's tools or run code by itself.

Standard library only, Python 3.9+: agent.py imports this module and the runtime is copied into task containers.
"""
from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    from . import host
except ImportError:                    # top-level, as the Python 3.9 import check loads it
    import host  # type: ignore

PLUGIN_FILE = "plugin.json"
ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{1,39}")
ACTION_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
SETTING_KEY_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
SERVER_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
RESERVED_TOOLS = frozenset({"bash", "request_user_input"})
HOOK_EVENTS = ("on_session_start", "pre_bash", "post_bash", "post_turn")
SETTING_TYPES = ("string", "text", "boolean", "number", "select")
SCRIPT_RUNTIMES = {
    ".py": "python", ".js": "node", ".mjs": "node", ".cjs": "node",
    ".ps1": "powershell", ".cmd": "cmd", ".bat": "cmd", ".sh": "bash",
}
DEFAULT_TOOL_TIMEOUT_S = 60.0
DEFAULT_ACTION_TIMEOUT_S = 30.0
MAX_TIMEOUT_S = 600.0
MAX_OUTPUT_BYTES = 100_000
STATE_FILE = "state.json"
STATE_LOCK_FILE = "state.lock"
STATE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}")
STATE_MAX_KEYS = 200
STATE_MAX_BYTES = 256 * 1024


class PluginRunError(Exception):
    """A plugin command could not run, timed out, or its runner could not be started."""


class PluginStateError(ValueError):
    """A plugin's stored state could not be read or updated as asked."""


def home() -> Path:
    """$FREEHAND_HOME (default ~/.freehand), where the person's own plugins and their settings live."""
    return Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))


def plugins_dir() -> Path:
    return home() / "plugins"


def data_dir(plugin_id: str) -> Path:
    """A folder a plugin may use for its own files; created on first use."""
    return home() / "plugin-data" / plugin_id


def _valid_state_id(plugin_id: str) -> None:
    if not isinstance(plugin_id, str) or not ID_RE.fullmatch(plugin_id):
        raise PluginStateError("invalid plugin id")


def state_path(plugin_id: str) -> Path:
    """The JSON object a plugin's page script, actions and tools share under its data folder."""
    _valid_state_id(plugin_id)
    return data_dir(plugin_id) / STATE_FILE


def load_state(plugin_id: str) -> dict[str, Any]:
    """The plugin's stored key/value state; missing or unreadable files read as an empty object."""
    _valid_state_id(plugin_id)
    try:
        target = state_path(plugin_id)
        if target.stat().st_size > STATE_MAX_BYTES * 4:
            return {}
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _checked_key(key: Any) -> str:
    if not isinstance(key, str) or not STATE_KEY_RE.fullmatch(key):
        raise PluginStateError(
            f"storage key {key!r} must be letters, digits, '_', '-', '.' or ':' (1-64 characters).")
    return key


def update_state(plugin_id: str, *, set_values: "dict[str, Any] | None" = None,
                 remove: "list[str] | None" = None, clear: Any = False) -> dict[str, Any]:
    """Apply one atomic patch (clear, then remove, then set) to state.json and return the new values."""
    _valid_state_id(plugin_id)
    if set_values is not None and not isinstance(set_values, dict):
        raise PluginStateError("set must be an object of key -> JSON value.")
    if not isinstance(clear, bool):
        raise PluginStateError("clear must be true or false.")
    if remove is not None and not isinstance(remove, list):
        raise PluginStateError("remove must be a list of keys.")
    additions = {_checked_key(key): value for key, value in (set_values or {}).items()}
    removals = [_checked_key(key) for key in (remove or [])]
    folder = data_dir(plugin_id)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with host.FileLock(folder / STATE_LOCK_FILE):
            values = {} if clear else load_state(plugin_id)
            values.update(additions)
            for key in removals:
                values.pop(key, None)
            if len(values) > STATE_MAX_KEYS:
                raise PluginStateError(f"plugin state is limited to {STATE_MAX_KEYS} keys.")
            try:
                raw = json.dumps(values, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise PluginStateError(f"plugin state must be JSON: {exc}") from None
            if len(raw.encode("utf-8")) > STATE_MAX_BYTES:
                raise PluginStateError(f"plugin state is limited to {STATE_MAX_BYTES // 1024} KB.")
            fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=str(folder))
            try:
                with os.fdopen(fd, "w", encoding="utf-8", newline=chr(10)) as handle:
                    handle.write(raw)
                host.replace_file(tmp, folder / STATE_FILE, timeout=2.0)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
    except OSError as exc:
        raise PluginStateError(f"could not save plugin state: {exc}") from None
    return values


def load_config() -> dict[str, Any]:
    try:
        data = json.loads((home() / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def disabled_ids(config: dict[str, Any] | None = None) -> set[str]:
    cfg = load_config() if config is None else config
    section = cfg.get("plugins")
    raw = section.get("disabled") if isinstance(section, dict) else None
    return {item for item in raw if isinstance(item, str)} if isinstance(raw, list) else set()


def relative_inside(folder: Path, raw: Any) -> Path | None:
    """*raw* as a path inside *folder*, or None when it is absolute, empty, or climbs out."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip().replace("\\", "/")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None
    return folder.joinpath(*parts)


def coerce_setting(spec: dict[str, Any], value: Any) -> Any:
    """One setting value as its declared type, falling back to the schema's default."""
    kind = spec.get("type", "string")
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        return str(value).strip().lower() in ("1", "true", "yes", "on")
    if kind == "number":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return value
        try:
            number = float(value)
        except (TypeError, ValueError):
            return spec.get("default", 0)
        return int(number) if number.is_integer() else number
    if kind == "select":
        options = [str(option) for option in spec.get("options") or []]
        text = str(value)
        if text in options:
            return text
        default = str(spec.get("default", ""))
        return default if default in options else (options[0] if options else "")
    if value is None:
        return spec.get("default", "")
    return str(value)


def _default_for(kind: str) -> Any:
    return {"string": "", "text": "", "boolean": False, "number": 0, "select": ""}.get(kind, "")


def settings_schema(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """The manifest's valid settings declarations, normalized; invalid entries are left out."""
    raw = manifest.get("settings")
    out: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        key = item.get("key")
        if not isinstance(key, str) or not SETTING_KEY_RE.fullmatch(key):
            continue
        kind = item.get("type", "string")
        if kind not in SETTING_TYPES:
            continue
        spec: dict[str, Any] = {"key": key, "type": kind, "label": str(item.get("label") or key)}
        if kind == "select":
            options = [str(option) for option in item.get("options") or []
                       if isinstance(option, (str, int, float)) and not isinstance(option, bool)]
            if not options:
                continue
            spec["options"] = options
        if isinstance(item.get("description"), str):
            spec["description"] = item["description"]
        raw_default = item.get("default", _default_for(kind))
        if kind == "select" and str(raw_default) not in spec.get("options", []):
            raw_default = spec["options"][0]
        spec["default"] = coerce_setting(spec, raw_default)
        out.append(spec)
    return out


def settings_values(plugin_id: str, manifest: dict[str, Any],
                    config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Declared defaults overlaid with the person's saved values for one plugin."""
    cfg = load_config() if config is None else config
    section = cfg.get("plugins") if isinstance(cfg.get("plugins"), dict) else {}
    stored = section.get("settings") if isinstance(section.get("settings"), dict) else {}
    saved = stored.get(plugin_id) if isinstance(stored.get(plugin_id), dict) else {}
    values: dict[str, Any] = {}
    for spec in settings_schema(manifest):
        key = spec["key"]
        values[key] = coerce_setting(spec, saved[key] if key in saved else spec["default"])
    return values


def _positive_seconds(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def command_tokens(command: Any) -> list[str] | None:
    """The argv a manifest command names, or None when it is not a command string or a list of strings."""
    if isinstance(command, str) and command.strip():
        try:
            argv = host.split_command(command)
        except ValueError:
            return None
        return argv if argv and argv[0] else None
    if isinstance(command, list) and command and all(isinstance(item, str) for item in command) and command[0]:
        return list(command)
    return None


def validation_errors(data: Any, folder: Path | None = None) -> list[str]:
    """What is wrong with one plugin.json, in words for its author; empty when it is usable."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["plugin.json must be one JSON object."]
    pid = data.get("id")
    if not isinstance(pid, str) or not ID_RE.fullmatch(pid):
        errors.append("id must be lowercase letters, digits, '_' or '-' (up to 40 characters).")
    elif folder is not None and ID_RE.fullmatch(folder.name) and pid != folder.name:
        errors.append(f"id '{pid}' does not match the folder name '{folder.name}'.")
    if not isinstance(data.get("name"), str) or not data["name"].strip():
        errors.append("name is required.")
    for key in ("version", "description", "author", "homepage"):
        if key in data and not isinstance(data[key], str):
            errors.append(f"{key} must be text.")

    ui = data.get("ui")
    if ui is not None:
        if not isinstance(ui, dict):
            errors.append("ui must be an object with a script and/or style file.")
        elif not any(isinstance(ui.get(field), str) and ui[field].strip() for field in ("script", "style")):
            errors.append("ui needs a script or a style.")
        else:
            for field in ("script", "style"):
                rel = ui.get(field)
                if rel is None:
                    continue
                target = relative_inside(folder, rel) if folder is not None else (
                    Path(rel) if relative_inside(Path("."), rel) is not None else None)
                if target is None:
                    errors.append(f"ui.{field} must be a path inside the plugin folder.")
                elif folder is not None and not target.is_file():
                    errors.append(f"ui.{field} does not exist: {rel}")

    tools = data.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            errors.append("tools must be a list of {name, description, parameters, command}.")
        else:
            seen: set[str] = set()
            for index, item in enumerate(tools):
                at = f"tools[{index}]"
                if not isinstance(item, dict):
                    errors.append(f"{at} must be an object.")
                    continue
                name = item.get("name")
                if not isinstance(name, str) or not TOOL_NAME_RE.fullmatch(name):
                    errors.append(f"{at}.name must be lowercase letters, digits and '_' (2-40 characters).")
                elif name in RESERVED_TOOLS:
                    errors.append(f"{at}.name '{name}' is reserved.")
                elif name in seen:
                    errors.append(f"{at}.name '{name}' appears more than once.")
                else:
                    seen.add(name)
                if not isinstance(item.get("description"), str) or not item["description"].strip():
                    errors.append(f"{at}.description is required.")
                if "parameters" in item and not isinstance(item["parameters"], dict):
                    errors.append(f"{at}.parameters must be a JSON Schema object.")
                if command_tokens(item.get("command")) is None:
                    errors.append(f"{at}.command must be a command string or a list of arguments.")
                if "timeout_s" in item and not _positive_seconds(item["timeout_s"]):
                    errors.append(f"{at}.timeout_s must be a positive number of seconds.")

    actions = data.get("actions")
    if actions is not None:
        if not isinstance(actions, dict):
            errors.append("actions must be an object of name -> {command, timeout_s}.")
        else:
            for name, item in actions.items():
                at = f"actions.{name}"
                if not isinstance(name, str) or not ACTION_RE.fullmatch(name):
                    errors.append(f"{at}: action names are lowercase letters, digits, '_' or '-'.")
                    continue
                spec = item if isinstance(item, dict) else {"command": item}
                if command_tokens(spec.get("command")) is None:
                    errors.append(f"{at}.command must be a command string or a list of arguments.")
                if "timeout_s" in spec and not _positive_seconds(spec["timeout_s"]):
                    errors.append(f"{at}.timeout_s must be a positive number of seconds.")

    raw_settings = data.get("settings")
    if raw_settings is not None:
        if not isinstance(raw_settings, list):
            errors.append("settings must be a list of {key, type, label, options, default}.")
        else:
            keys: set[str] = set()
            for index, item in enumerate(raw_settings):
                at = f"settings[{index}]"
                if not isinstance(item, dict):
                    errors.append(f"{at} must be an object.")
                    continue
                key = item.get("key")
                if not isinstance(key, str) or not SETTING_KEY_RE.fullmatch(key):
                    errors.append(f"{at}.key must be lowercase letters, digits, '_' or '-' (up to 40 characters).")
                elif key in keys:
                    errors.append(f"{at}.key '{key}' appears more than once.")
                else:
                    keys.add(key)
                kind = item.get("type", "string")
                if kind not in SETTING_TYPES:
                    errors.append(f"{at}.type must be one of {', '.join(SETTING_TYPES)}.")
                elif kind == "select":
                    options = item.get("options")
                    clean = [str(option) for option in options or []
                             if isinstance(option, (str, int, float)) and not isinstance(option, bool)] \
                        if isinstance(options, list) else []
                    if not clean:
                        errors.append(f"{at}.options must be a non-empty list for a select setting.")
                    elif "default" in item and str(item["default"]) not in clean:
                        errors.append(f"{at}.default must be one of its options.")

    hooks = data.get("hooks")
    if hooks is not None:
        if not isinstance(hooks, dict):
            errors.append("hooks must be an object of event -> commands.")
        else:
            for event, entries in hooks.items():
                if event not in HOOK_EVENTS:
                    errors.append(f"hooks.{event}: event must be one of {', '.join(HOOK_EVENTS)}.")
                    continue
                items = entries if isinstance(entries, list) else [entries]
                for index, entry in enumerate(items):
                    at = f"hooks.{event}[{index}]"
                    if isinstance(entry, str):
                        if not entry.strip():
                            errors.append(f"{at} must not be empty.")
                    elif isinstance(entry, dict):
                        if not isinstance(entry.get("command"), str) or not entry["command"].strip():
                            errors.append(f"{at}.command is required.")
                        if "timeout_s" in entry and not _positive_seconds(entry["timeout_s"]):
                            errors.append(f"{at}.timeout_s must be a positive number of seconds.")
                    else:
                        errors.append(f"{at} must be a command string or an object with command and timeout_s.")

    servers = data.get("mcp")
    if servers is not None:
        if not isinstance(servers, dict):
            errors.append("mcp must be an object of name -> {command, args} or {url}.")
        else:
            for name, spec in servers.items():
                if not isinstance(name, str) or not SERVER_NAME_RE.fullmatch(name):
                    errors.append(f"mcp.{name}: server names are letters, digits, '_', '.' and '-'.")
                if not isinstance(spec, dict) or not (isinstance(spec.get("command"), str)
                                                      or isinstance(spec.get("url"), str)):
                    errors.append(f"mcp.{name} needs a command or a url.")
                elif "args" in spec and not (isinstance(spec["args"], list)
                                             and all(isinstance(arg, str) for arg in spec["args"])):
                    errors.append(f"mcp.{name}.args must be a list of strings.")

    for key in ("commands", "skills"):
        value = data.get(key)
        if value is None or isinstance(value, bool):
            continue
        if not isinstance(value, str) or relative_inside(Path("."), value) is None:
            errors.append(f"{key} must be true/false or a path inside the plugin folder.")
    return errors


def inspect_folder(folder: Path, scope: str = "user", disabled: set[str] | None = None) -> dict[str, Any] | None:
    """One plugin folder as a record, or None when it has no plugin.json. Errors are kept on the record."""
    folder = Path(folder)
    manifest_path = folder / PLUGIN_FILE
    if not manifest_path.is_file():
        return None
    errors: list[str] = []
    manifest: dict[str, Any] = {}
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        errors.append(f"plugin.json could not be read: {exc}")
    else:
        try:
            data = json.loads(raw_text)
        except ValueError as exc:
            errors.append(f"plugin.json is not valid JSON: {exc}")
        else:
            if isinstance(data, dict):
                manifest = data
                errors.extend(validation_errors(data, folder))
            else:
                errors.append("plugin.json must be one JSON object.")
    raw_id = manifest.get("id")
    pid = raw_id if isinstance(raw_id, str) and ID_RE.fullmatch(raw_id) else folder.name
    disabled_set = disabled if disabled is not None else disabled_ids()
    return {
        "id": pid, "name": str(manifest.get("name") or pid),
        "version": str(manifest.get("version") or ""), "description": str(manifest.get("description") or ""),
        "author": str(manifest.get("author") or ""), "homepage": str(manifest.get("homepage") or ""),
        "path": str(folder.resolve()), "scope": scope, "enabled": pid not in disabled_set,
        "manifest": manifest, "errors": errors, "warnings": [], "restricted": scope == "project",
        "valid": not errors,
    }


def discover(project_dirs: "list[Path] | tuple[Path, ...]" = ()) -> list[dict[str, Any]]:
    """Every plugin folder under the person's plugins directory, then each *project_dirs* entry in order."""
    disabled = disabled_ids()
    roots: list[tuple[Path, str]] = [(plugins_dir(), "user")]
    roots.extend((Path(folder), "project") for folder in project_dirs if folder is not None)
    records: list[dict[str, Any]] = []
    for root, scope in roots:
        try:
            children = sorted(child for child in root.iterdir() if child.is_dir()) if root.is_dir() else []
        except OSError:
            children = []
        for folder in children:
            try:
                record = inspect_folder(folder, scope, disabled)
            except OSError:
                continue
            if record is not None and ID_RE.fullmatch(str(record.get("id") or "")):
                records.append(record)
    return records


def _find_node(explicit: str, desktop: str) -> tuple[str, dict[str, str]] | None:
    candidates: list[tuple[str, bool]] = []
    if explicit:
        candidates.append((explicit, False))
    on_path = shutil.which("node") or shutil.which("node.exe")
    if on_path:
        candidates.append((on_path, False))
    if desktop:
        candidates.append((desktop, True))
    try:
        exe = Path(sys.executable).resolve()
        own = os.path.normcase(str(exe))
        for parent in list(exe.parents)[:4]:
            for name in ("Freehand.exe", "Freehand"):
                candidate = parent / name
                if candidate.is_file() and os.path.normcase(str(candidate.resolve())) != own:
                    candidates.append((str(candidate), True))
    except OSError:
        pass
    seen: set[str] = set()
    for path, electron in candidates:
        try:
            exists = Path(path).is_file()
            key = os.path.normcase(str(Path(path).resolve())) if exists else os.path.normcase(path)
        except OSError:
            continue
        if not path or key in seen or not exists:
            continue
        seen.add(key)
        env = {"NODE_NO_WARNINGS": "1"}
        if electron:
            env["ELECTRON_RUN_AS_NODE"] = "1"
        try:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10,
                                    env={**os.environ, **env}, **kwargs)
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", result.stdout.strip()) if result.returncode == 0 else None
        if match and int(match.group(1)) >= 22:
            return path, env
    return None


@functools.lru_cache(maxsize=8)
def _cached_node(explicit: str, desktop: str) -> tuple[str, dict[str, str]] | None:
    return _find_node(explicit, desktop)


def find_node() -> tuple[str, dict[str, str]] | None:
    """Node 22+ for plugin scripts: FREEHAND_NODE, PATH, or the Electron binary of the desktop app."""
    return _cached_node(os.environ.get("FREEHAND_NODE", ""), os.environ.get("FREEHAND_DESKTOP_EXE", ""))


def _resolve_executable(token: str, folder: Path, argv: list[str]) -> tuple[list[str], dict[str, str]]:
    """The argv and extra environment for one command whose first token is *token* or a script in *folder*."""
    candidate: Path | None = None
    if Path(token).is_absolute():
        candidate = Path(token) if Path(token).is_file() else None
    else:
        try:
            inside = folder / token
            if inside.is_file():
                candidate = inside
        except OSError:
            candidate = None
    suffix = candidate.suffix.lower() if candidate is not None else Path(token).suffix.lower()
    runtime = SCRIPT_RUNTIMES.get(suffix)
    named_script = "/" not in token and "\\" not in token and not token.startswith(".")
    if runtime and (candidate is not None or named_script):
        script = str(candidate) if candidate is not None else token
        if runtime == "node":
            found = find_node()
            if found:
                return [found[0], script, *argv[1:]], dict(found[1])
            return ["node", script, *argv[1:]], {}
        if runtime == "python":
            if not shutil.which("python") and not shutil.which("python3") and not getattr(sys, "frozen", False):
                return [sys.executable, script, *argv[1:]], {}
            return ["python", script, *argv[1:]], {}
        if runtime == "powershell":
            exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            return [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, *argv[1:]], {}
        if runtime == "cmd":
            if os.name == "nt":
                return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", script, *argv[1:]], {}
            return [script, *argv[1:]], {}
        if runtime == "bash":
            return [shutil.which("bash") or "bash", script, *argv[1:]], {}
    if token in ("node", "node.exe"):
        found = find_node()
        if found:
            return [found[0], *argv[1:]], dict(found[1])
    if token in ("python", "python3") and not shutil.which(token) and not getattr(sys, "frozen", False):
        return [sys.executable, *argv[1:]], {}
    return [token, *argv[1:]], {}


def normalize_command(command: Any, folder: Path) -> tuple[list[str], dict[str, str]] | None:
    """*command* as argv (with the runtime's environment additions), or None when it is not usable."""
    argv = command_tokens(command)
    if argv is None:
        return None
    folder = Path(folder).resolve()
    expanded: list[str] = []
    for index, token in enumerate(argv):
        token = token.replace("{plugin}", str(folder))
        if index > 0 and not Path(token).is_absolute() and not token.startswith("-"):
            try:
                relative = folder / token
                if relative.is_file():
                    token = str(relative)
            except OSError:
                pass
        expanded.append(token)
    if not expanded or not expanded[0]:
        return None
    return _resolve_executable(expanded[0], folder, expanded)


def _read_output(stream: Any) -> str:
    try:
        stream.seek(0)
        data = stream.read(MAX_OUTPUT_BYTES + 1)
    except OSError:
        return ""
    text = data[:MAX_OUTPUT_BYTES].decode("utf-8", "replace").strip()
    return text + "\n[output truncated]" if len(data) > MAX_OUTPUT_BYTES else text


def run_external(record: dict[str, Any], command: Any, payload: Any, *, cwd: "Path | str | None" = None,
                 timeout_s: float = DEFAULT_ACTION_TIMEOUT_S, action: str | None = None,
                 tool: str | None = None, session_id: str = "",
                 config: dict[str, Any] | None = None) -> tuple[int, str, str]:
    """Run one plugin command with a JSON request on stdin; returns (exit code, stdout, stderr)."""
    folder = Path(record["path"])
    prepared = normalize_command(command, folder)
    if prepared is None:
        raise PluginRunError("the command is not valid")
    argv, extra_env = prepared
    cfg = load_config() if config is None else config
    plugin_id = str(record["id"])
    settings = settings_values(plugin_id, record.get("manifest") or {}, cfg)
    request = {"plugin": plugin_id, "action": action, "tool": tool, "args": payload,
               "cwd": str(cwd or ""), "session": session_id, "settings": settings}
    body = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")
    data = data_dir(plugin_id)
    with contextlib.suppress(OSError):
        data.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, **extra_env,
           "FREEHAND_PLUGIN_ID": plugin_id,
           "FREEHAND_PLUGIN_DIR": str(folder),
           "FREEHAND_PLUGIN_DATA": str(data),
           "FREEHAND_PLUGIN_STATE": str(data / STATE_FILE),
           "FREEHAND_HOME": str(home()),
           "FREEHAND_PLUGIN_SETTINGS": json.dumps(settings, ensure_ascii=False)}
    timeout = max(1.0, min(float(timeout_s or DEFAULT_ACTION_TIMEOUT_S), MAX_TIMEOUT_S))
    workdir = str(cwd) if cwd and Path(cwd).is_dir() else None
    # Temporary files, not pipes: a background process a plugin starts must not hold the call until its timeout.
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        stdin.write(body)
        stdin.seek(0)
        try:
            proc = subprocess.Popen(argv, stdin=stdin, stdout=stdout, stderr=stderr, cwd=workdir, env=env,
                                    **host.group_kwargs())
        except OSError as exc:
            raise PluginRunError(f"could not start {argv[0]} ({exc})") from None
        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            host.kill_tree(proc)
            with contextlib.suppress(subprocess.TimeoutExpired, OSError):
                proc.wait(timeout=5)
            raise PluginRunError(f"timed out after {timeout:g}s") from None
        except BaseException:
            host.kill_tree(proc)
            raise
        return returncode, _read_output(stdout), _read_output(stderr)


def _tool_entries() -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen: set[str] = set(RESERVED_TOOLS)
    for record in discover():
        if record.get("scope") != "user" or record.get("errors") or not record.get("enabled"):
            continue
        tools = (record.get("manifest") or {}).get("tools")
        if not isinstance(tools, list):
            continue
        for item in tools:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str) or name in seen:
                continue
            seen.add(name)
            entries.append({"record": record, "tool": item, "name": name})
    return entries


def tool_specs() -> list[dict[str, Any]]:
    """Function-tool specs for every tool an enabled plugin adds; empty when no plugin does."""
    specs: list[dict[str, Any]] = []
    for entry in _tool_entries():
        item = entry["tool"]
        parameters = item.get("parameters")
        if not isinstance(parameters, dict):
            parameters = {"type": "object", "properties": {}}
        specs.append({"type": "function", "name": entry["name"],
                      "description": str(item.get("description") or ""), "parameters": parameters})
    return specs


def tool_names() -> list[str]:
    return [entry["name"] for entry in _tool_entries()]


def has_tool(name: str) -> bool:
    return any(entry["name"] == name for entry in _tool_entries())


def run_tool(name: str, args: Any, cwd: "Path | str | None" = None, session_id: str = "") -> str:
    """Run one plugin tool and return what the model sees: its output, with the exit status when it failed."""
    entry = next((candidate for candidate in _tool_entries() if candidate["name"] == name), None)
    if entry is None:
        return f"unknown tool {name}"
    timeout = entry["tool"].get("timeout_s", DEFAULT_TOOL_TIMEOUT_S)
    if not _positive_seconds(timeout):
        timeout = DEFAULT_TOOL_TIMEOUT_S
    payload = args if isinstance(args, dict) else {}
    try:
        code, out, err = run_external(entry["record"], entry["tool"].get("command"), payload, cwd=cwd,
                                      timeout_s=float(timeout), tool=name, session_id=session_id)
    except PluginRunError as exc:
        return f"{name}: the tool call failed ({exc})"
    parts: list[str] = []
    if out:
        parts.append(out)
    if err:
        parts.append(err if not out else f"[stderr]\n{err}")
    if code != 0:
        parts.append(f"[exit status {code}]")
    return "\n".join(parts) if parts else "(no output)"
