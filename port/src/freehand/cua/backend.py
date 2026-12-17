"""Native Windows Computer Use backend behind the `cua` API and `cua_run_code` programs."""
from __future__ import annotations

import ctypes
import math
import os
import re
import time
from pathlib import Path
from typing import Any

from freehand.cua import winapi
from freehand.cua.errors import CuaError, coded
from freehand.cua.preview import PreviewPublisher
from freehand.cua.uia import UiaClient

TREE_LINE = re.compile(r"^\s*(\S+)\s+\[([^\]]+)\]")
MAX_TEXT_CHARS = 200_000
ACTION_SCHEMAS: dict[str, dict[str, Any]] = {
    "Invoke.Invoke": {"type": "object", "properties": {}},
    "Toggle.Toggle": {"type": "object", "properties": {}},
    "Value.SetValue": {"type": "object", "properties": {"value": {}}, "required": ["value"]},
    "ExpandCollapse.Expand": {"type": "object", "properties": {}},
    "ExpandCollapse.Collapse": {"type": "object", "properties": {}},
    "SelectionItem.Select": {"type": "object", "properties": {}},
    "SelectionItem.AddToSelection": {"type": "object", "properties": {}},
    "SelectionItem.RemoveFromSelection": {"type": "object", "properties": {}},
    "Scroll.SetScrollPercent": {"type": "object", "properties": {
        "horizontalPercent": {"type": "number"}, "verticalPercent": {"type": "number"}}},
    "Scroll.Scroll": {"type": "object", "properties": {
        "horizontalAmount": {"type": "string"}, "verticalAmount": {"type": "string"}},
        "required": ["horizontalAmount", "verticalAmount"]},
    "RangeValue.SetValue": {"type": "object", "properties": {"value": {"type": "number"}},
                            "required": ["value"]},
    "Window.SetWindowVisualState": {"type": "string", "enum": ["Normal", "Minimized", "Maximized"]},
    "Window.Close": {"type": "object", "properties": {}},
    "Transform.Move": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
                       "required": ["x", "y"]},
    "Transform.Resize": {"type": "object", "properties": {
        "width": {"type": "number"}, "height": {"type": "number"}}, "required": ["width", "height"]},
    "Transform.Rotate": {"type": "number"},
    "LegacyIAccessible.DoDefaultAction": {"type": "object", "properties": {}},
}
APP_METHODS = {"getWindows", "getWindow", "launch", "activate", "show"}
WINDOW_METHODS = {
    "getAccessibilityTree", "getScreenshot", "show", "activate", "getActionSchema", "listActions", "invoke",
    "performAction", "setValue", "selectText", "click", "mouseMove", "toggleMouse", "scroll", "drag",
    "typeText", "paste", "pressKey", "sendKeyEvent",
}


def _display_name(exe: str) -> str:
    return Path(exe).stem or exe


def _handle_ref(handle_id: str, kind: str, **extra: Any) -> dict[str, Any]:
    return {"__freehand_handle__": handle_id, "kind": kind, **extra}


class Backend:
    """One MCP connection's computer-use session: selected apps/windows, observations and screenshots."""

    def __init__(self) -> None:
        winapi.configure_dpi()
        self.uia: UiaClient | None = None
        self.handles: dict[str, dict[str, Any]] = {}
        self.snapshot: dict[str, Any] | None = None
        self.observations: dict[int, dict[str, Any]] = {}
        self.images: dict[str, dict[str, Any]] = {}
        self.focus_targets: dict[int, int] = {}
        self.held_keys: list[tuple[int, int]] = []
        self.held_buttons: list[tuple[str, int]] = []
        self.next_id = 0
        self.preview = PreviewPublisher(self._preview_window_info)

    # ---- plumbing ------------------------------------------------------------------------------------------------- #
    def _new_handle(self, data: dict[str, Any]) -> str:
        self.next_id += 1
        hid = f"h{self.next_id}"
        self.handles[hid] = data
        return hid

    def _handle(self, hid: Any, kind: str) -> dict[str, Any]:
        data = self.handles.get(str(hid))
        if not data or data.get("kind") != kind:
            raise coded("STALE_HANDLE", "That application or window object is no longer valid; select it again")
        return data

    def _uia(self) -> UiaClient:
        if self.uia is None:
            self.uia = UiaClient()
        return self.uia

    def _require_windows(self) -> None:
        if not winapi.is_windows():
            raise coded("UNSUPPORTED", "The native Computer Use backend controls Windows desktops only")

    def _check_session(self) -> None:
        if winapi.is_session_locked():
            raise coded("SESSION_LOCKED", "The Windows desktop is locked; unlock it and continue")

    # ---- discovery ----------------------------------------------------------------------------------------------- #
    def list_apps(self) -> list[dict[str, Any]]:
        self._require_windows()
        grouped: dict[str, dict[str, Any]] = {}
        for win in winapi.list_top_windows():
            key = win["exe"].lower()
            entry = grouped.get(key)
            if entry is None:
                grouped[key] = {"id": win["exe"], "displayName": _display_name(win["exe"]), "identity": None,
                                "isRunning": True, "pid": win["pid"], "titles": [win["title"]]}
            else:
                if win["title"] not in entry["titles"]:
                    entry["titles"].append(win["title"])
        rows = sorted(grouped.values(), key=lambda a: (str(a["displayName"]).lower(), str(a["id"])))
        return [{k: v for k, v in row.items() if k != "titles"} for row in rows]

    def find_apps(self, query: Any) -> list[dict[str, Any]]:
        self._require_windows()
        if query is None:
            return self.list_apps()
        if not isinstance(query, str) or not query.strip():
            raise coded("INVALID_ARGUMENT", "findApps query must be a non-empty string or null")
        needle = query.strip().lower()
        rows = list(self.list_apps())
        if Path(query).is_file():
            exe = str(Path(query).resolve())
            if not any(row["id"].lower() == exe.lower() for row in rows):
                rows.append({"id": exe, "displayName": _display_name(exe), "identity": None, "isRunning": False})
        return [row for row in rows
                if needle in str(row["displayName"]).lower() or needle in str(row["id"]).lower()]

    def get_state(self) -> dict[str, Any]:
        return {"apps": self.list_apps(), "browsers": []}

    def capabilities(self) -> dict[str, Any]:
        if not winapi.is_windows():
            return {"platform": os.name, "permissions": {"accessibility": False, "screenRecording": False},
                    "appLevelAccessibility": False, "systemInput": False, "keyboard": [],
                    "sessionLocked": None, "methods": [], "coordinateSpace": "screenshot-pixels", "browser": False}
        return {
            "platform": "windows",
            "permissions": {"accessibility": True, "screenRecording": True},
            "appLevelAccessibility": False, "systemInput": self.preview.settings()["allow_system_input"],
            "keyboard": ["window"],
            "sessionLocked": winapi.is_session_locked(),
            "methods": ["getCapabilities", "listApps", "findApps", "getState", "getApp", "getWindows", "getWindow",
                        "show", "activate", "getAccessibilityTree", "getScreenshot", "getActionSchema",
                        "listActions", "invoke", "performAction", "setValue", "selectText", "mouseMove",
                        "toggleMouse", "click", "scroll", "drag", "typeText", "paste", "pressKey", "sendKeyEvent"],
            "coordinateSpace": "screenshot-pixels", "browser": False,
        }

    def app_windows(self, exe: str) -> list[dict[str, Any]]:
        return [w for w in winapi.list_top_windows() if w["exe"].lower() == exe.lower()]

    def get_app(self, selector: Any) -> dict[str, Any]:
        self._require_windows()
        self._check_session()
        if not isinstance(selector, str) or not selector.strip():
            raise coded("INVALID_ARGUMENT", "getApp needs an application id from listApps() or an .exe path")
        apps = {row["id"].lower(): row for row in self.list_apps()}
        exe = apps[selector.lower()]["id"] if selector.lower() in apps else None
        launched = False
        if exe is None and Path(selector).is_file():
            exe = str(Path(selector).resolve())
            if not self.app_windows(exe):
                if not winapi.launch_executable(exe):
                    raise coded("APP_NOT_FOUND", f"Could not launch {exe}")
                launched = True
                end = time.time() + 5.0
                while time.time() < end and not self.app_windows(exe):
                    time.sleep(0.2)
        if exe is None:
            raise coded("APP_NOT_FOUND", "No running application matches that id. Open the application first, or "
                                         "pass an absolute .exe path from findApps().")
        hid = self._new_handle({"kind": "app", "exe": exe, "windows": {}})
        return _handle_ref(hid, "app", appHandle=hid, launched=launched)

    def handle_call(self, hid: str, method: str, args: list[Any]) -> Any:
        data = self.handles.get(str(hid))
        if not data:
            raise coded("STALE_HANDLE", "That application or window object is no longer valid; select it again")
        kind = data.get("kind")
        allowed = APP_METHODS if kind == "app" else WINDOW_METHODS
        if method not in allowed:
            raise coded("INVALID_ARGUMENT", f"Unknown {kind} method {method!r}")
        if kind == "app":
            return self._app_call(hid, data, method, args)
        return self._window_call(hid, data, method, args)

    def _app_call(self, hid: str, data: dict[str, Any], method: str, args: list[Any]) -> Any:
        if method == "getWindows":
            return self._get_windows(data)
        if method == "getWindow":
            if not args or not isinstance(args[0], str):
                raise coded("INVALID_ARGUMENT", "getWindow(windowId) needs a string windowId")
            hwnd = self._validate_window(data, args[0])
            whid = self._new_handle({"kind": "window", "app": hid, "exe": data["exe"], "hwnd": hwnd,
                                     "windowId": str(hwnd)})
            return _handle_ref(whid, "window", windowId=str(hwnd))
        if method == "launch":
            if not self.app_windows(data["exe"]) and not winapi.launch_executable(data["exe"]):
                raise coded("APP_NOT_FOUND", "Could not launch the application")
            time.sleep(0.3)
            return {"dispatched": True, "foregroundChanged": True}
        if method in ("show", "activate"):
            target = self._default_window(data)
            return winapi.show_window(target) if method == "show" else winapi.activate_window(target)
        raise coded("INVALID_ARGUMENT", f"Unknown application method {method!r}")

    def _get_windows(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        rows = []
        for win in self.app_windows(data["exe"]):
            x, y, w, h = win["rect"]
            rows.append({"windowId": str(win["hwnd"]), "appName": _display_name(data["exe"]), "title": win["title"],
                         "bounds": {"x": x, "y": y, "width": w, "height": h}, "isOnScreen": win["on_screen"],
                         "onCurrentSpace": None})
        return rows

    def _validate_window(self, app: dict[str, Any], window_id: str) -> int:
        try:
            hwnd = int(window_id)
        except (TypeError, ValueError):
            raise coded("WINDOW_NOT_FOUND", "windowId must be the opaque id returned by app.getWindows()") from None
        for win in self.app_windows(app["exe"]):
            if win["hwnd"] == hwnd:
                return hwnd
        raise coded("WINDOW_NOT_FOUND", "That window no longer exists for the selected application")

    def _default_window(self, app: dict[str, Any]) -> int:
        wins = self.app_windows(app["exe"])
        if not wins:
            raise coded("WINDOW_NOT_FOUND", "The application has no open window")
        visible = [w for w in wins if w["on_screen"]]
        if len(visible) == 1:
            return visible[0]["hwnd"]
        if not visible and len(wins) == 1:
            return wins[0]["hwnd"]
        raise coded("AMBIGUOUS_WINDOW", "The application has several windows; select one with app.getWindow()")

    # ---- window state and observations --------------------------------------------------------------------------- #
    def _window_info(self, data: dict[str, Any]) -> dict[str, Any]:
        exe = str(data["exe"]).lower()
        hwnd = int(data["hwnd"])
        for win in winapi.list_top_windows():
            if win["hwnd"] == hwnd and win["exe"].lower() == exe:
                return win
        raise coded("WINDOW_NOT_FOUND", "That window no longer exists for the selected application")

    def _preview_window_info(self, data: dict[str, Any]) -> dict[str, Any]:
        """A cheap lookup for the preview: the hot path runs on every action and must not enumerate every window."""
        hwnd = int(data["hwnd"])
        rect = winapi.window_rect(hwnd)
        if rect[2] <= 0 or rect[3] <= 0:
            raise coded("WINDOW_NOT_FOUND", "That window no longer exists for the selected application")
        return {"hwnd": hwnd, "rect": rect, "title": winapi.window_text(hwnd)}

    def _app_state(self, data: dict[str, Any]) -> dict[str, Any]:
        return self.handles[str(data["app"])]

    def _snapshot(self, data: dict[str, Any]) -> dict[str, Any]:
        snap = self._app_state(data).get("snapshot")
        if not snap or snap.get("window") != int(data["hwnd"]):
            raise coded("STALE_SNAPSHOT", "Read getAccessibilityTree() for this window before using element ids")
        return snap

    def _validate_element(self, data: dict[str, Any], element_id: Any) -> str:
        if not isinstance(element_id, str) or not element_id:
            raise coded("INVALID_ARGUMENT", "elementId must be the opaque id from getAccessibilityTree()")
        snap = self._snapshot(data)
        if element_id not in snap["elements"]:
            raise coded("STALE_SNAPSHOT", "The element id is not in the current accessibility snapshot")
        return element_id

    def _uia_reply(self, op: str, data: dict[str, Any], **fields: Any) -> dict[str, Any]:
        return self._uia().call(op, hwnd=int(data["hwnd"]), **fields)

    def _tree(self, data: dict[str, Any], options: Any) -> str:
        self._check_session()
        opts = options if isinstance(options, dict) else {}
        payload: dict[str, Any] = {}
        for key in ("maxElements", "maxDepth"):
            if opts.get(key) is not None:
                if not isinstance(opts[key], (int, float)) or isinstance(opts[key], bool):
                    raise coded("INVALID_ARGUMENT", f"{key} must be a number")
                payload[key] = int(opts[key])
        reply = self._uia_reply("tree", data, **payload)
        text = str(reply.get("text") or "")
        if len(text) > MAX_TEXT_CHARS:
            text = text[:MAX_TEXT_CHARS] + "\n…[accessibility tree truncated by FreeHand]"
        ids = {m.group(1) for line in text.splitlines() if (m := TREE_LINE.match(line))}
        self._app_state(data)["snapshot"] = {"window": int(data["hwnd"]), "elements": ids}
        info = self._window_info(data)
        self.observations[int(data["hwnd"])] = {"kind": "tree", "rect": info["rect"]}
        self.preview.update(data, gesture="observe", capture=True)
        if reply.get("truncated"):
            text += f"\n…[tree truncated after {reply.get('count', len(ids))} elements; use maxElements/maxDepth]"
        return text

    def _element_rect(self, data: dict[str, Any], element_id: str) -> tuple[int, int, int, int]:
        info = self._uia_reply("info", data, elementId=element_id)
        bounds = info.get("bounds") or [0, 0, 0, 0]
        return tuple(int(v) for v in (list(bounds) + [0, 0, 0, 0])[:4])  # type: ignore[return-value]

    def _preview_element(self, data: dict[str, Any], element_id: str, gesture: str) -> None:
        try:
            ex, ey, ew, eh = self._element_rect(data, element_id)
            if ew > 0 and eh > 0:
                self.preview.update(data, (ex + ew // 2, ey + eh // 2), gesture)
        except Exception:  # noqa: BLE001 -- preview must never interrupt automation
            pass

    def _point_from_target(self, data: dict[str, Any], target: Any, options: dict[str, Any]) -> tuple[int, int]:
        hwnd = int(data["hwnd"])
        win = self._window_info(data)
        if win["iconic"]:
            raise coded("WINDOW_CHANGED", "The window is minimized; call window.show() or app.activate() first")
        x, y, width, height = win["rect"]
        relative = bool(options.get("relative", False))
        if isinstance(target, str):
            element_id = self._validate_element(data, target)
            ex, ey, ew, eh = self._element_rect(data, element_id)
            if ew <= 0 or eh <= 0:
                raise coded("ELEMENT_NOT_FOUND", "The element has no clickable bounds")
            return winapi.screen_to_client(hwnd, ex + ew // 2, ey + eh // 2)
        if not isinstance(target, (list, tuple)) or len(target) != 2:
            raise coded("INVALID_ARGUMENT", "target must be an element id or [x, y] pixel coordinates")
        px, py = target
        if isinstance(px, bool) or isinstance(py, bool) or not isinstance(px, (int, float)) \
                or not isinstance(py, (int, float)) or not (math.isfinite(px) and math.isfinite(py)):
            raise coded("INVALID_ARGUMENT", "coordinates must be finite numbers")
        obs = self.observations.get(hwnd)
        if relative:
            if not obs:
                raise coded("SCREENSHOT_REQUIRED", "Take a screenshot or read the accessibility tree first")
            ox, oy, ow, oh = obs["rect"]
            if (ow, oh) != (width, height):
                raise coded("WINDOW_CHANGED", "The window size changed; observe the window again")
            rx, ry = winapi.relative_point(ow, oh, int(px), int(py))
            return winapi.screen_to_client(hwnd, ox + int(round(rx)), oy + int(round(ry)))
        if not obs or obs.get("kind") != "screenshot":
            raise coded("SCREENSHOT_REQUIRED", "Observe the window with getScreenshot() before using pixel coordinates")
        ox, oy, ow, oh = obs["rect"]
        if (ow, oh) != (width, height):
            raise coded("WINDOW_CHANGED", "The window size changed; take a fresh screenshot")
        if not (0 <= px <= ow and 0 <= py <= oh):
            raise coded("INVALID_ARGUMENT", f"coordinates {px},{py} are outside the {ow}x{oh} screenshot")
        return winapi.screen_to_client(hwnd, ox + int(round(px)), oy + int(round(py)))

    # ---- window methods ------------------------------------------------------------------------------------------ #
    def _window_call(self, hid: str, data: dict[str, Any], method: str, args: list[Any]) -> Any:
        if method == "getAccessibilityTree":
            return self._tree(data, args[0] if args else None)
        if method == "getScreenshot":
            return self._screenshot(data)
        if method == "show":
            return winapi.show_window(int(data["hwnd"]))
        if method == "activate":
            return winapi.activate_window(int(data["hwnd"]))
        if method == "getActionSchema":
            if not args or not isinstance(args[0], str):
                raise coded("INVALID_ARGUMENT", "getActionSchema needs an action name such as Invoke.Invoke")
            schema = ACTION_SCHEMAS.get(args[0])
            if schema is None:
                raise coded("UNSUPPORTED", f"Unknown action {args[0]!r}")
            return schema
        if method == "listActions":
            element_id = self._validate_element(data, args[0] if args else None)
            reply = self._uia_reply("actions", data, elementId=element_id)
            actions = reply.get("actions") or []
            return [str(a) for a in actions] if isinstance(actions, list) else [str(actions)]
        if method == "invoke":
            element_id = self._validate_element(data, args[0] if args else None)
            self._check_session()
            self._preview_element(data, element_id, "invoke")
            reply = self._uia_reply("invoke", data, elementId=element_id)
            return {"dispatched": bool(reply.get("dispatched"))}
        if method == "performAction":
            if len(args) < 2 or not isinstance(args[1], str):
                raise coded("INVALID_ARGUMENT", "performAction(elementId, action, argument?) needs an action")
            element_id = self._validate_element(data, args[0])
            argument = args[2] if len(args) > 2 else None
            self._check_session()
            self._preview_element(data, element_id, "action")
            reply = self._uia_reply("perform_action", data, elementId=element_id, action=args[1],
                                    argument=argument)
            return {"dispatched": bool(reply.get("dispatched", True))}
        if method == "setValue":
            if len(args) < 2:
                raise coded("INVALID_ARGUMENT", "setValue(elementId, value) needs a value")
            element_id = self._validate_element(data, args[0])
            self._check_session()
            self._preview_element(data, element_id, "setValue")
            self._uia_reply("set_value", data, elementId=element_id, value=args[1])
            return {"dispatched": True}
        if method == "selectText":
            if len(args) < 2 or not isinstance(args[1], str):
                raise coded("INVALID_ARGUMENT", "selectText(elementId, text, options?) needs the text to select")
            element_id = self._validate_element(data, args[0])
            options = args[2] if len(args) > 2 and isinstance(args[2], dict) else {}
            self._check_session()
            self._preview_element(data, element_id, "select")
            self._uia_reply("select_text", data, elementId=element_id, text=args[1], options=options)
            return {"dispatched": True}
        if method == "click":
            return self._click(data, args)
        if method == "mouseMove":
            return self._mouse_move(data, args)
        if method == "toggleMouse":
            return self._toggle_mouse(data, args)
        if method == "scroll":
            return self._scroll(data, args)
        if method == "drag":
            return self._drag(data, args)
        if method == "typeText":
            return self._type_text(data, args)
        if method == "paste":
            return self._paste(data, args)
        if method == "pressKey":
            return self._press_key(data, args)
        if method == "sendKeyEvent":
            return self._send_key_event(data, args)
        raise coded("INVALID_ARGUMENT", f"Unknown window method {method!r}")

    def _screenshot(self, data: dict[str, Any]) -> dict[str, Any]:
        self._check_session()
        win = self._window_info(data)
        hwnd = int(data["hwnd"])
        capture = winapi.capture_window(hwnd)
        self.next_id += 1
        image_id = f"img{self.next_id}"
        self.images[image_id] = {"png": capture["png"], "width": capture["width"], "height": capture["height"]}
        self.observations[hwnd] = {"kind": "screenshot", "rect": win["rect"]}
        self.preview.update(data, gesture="screenshot", existing={"png": capture["png"]})
        return _handle_ref(image_id, "image", attachmentId=image_id, width=capture["width"],
                           height=capture["height"], path="")

    def image_png(self, image_id: str) -> dict[str, Any] | None:
        return self.images.get(image_id)

    @staticmethod
    def _options(args: list[Any], index: int) -> dict[str, Any]:
        opts = args[index] if len(args) > index and args[index] is not None else {}
        if not isinstance(opts, dict):
            raise coded("INVALID_ARGUMENT", "options must be an object")
        return opts

    @staticmethod
    def _button(options: dict[str, Any]) -> str:
        button = str(options.get("mouseButton") or options.get("button") or "left").lower()
        if button not in ("left", "right", "middle"):
            raise coded("INVALID_ARGUMENT", "mouseButton must be left, right or middle")
        return button

    @staticmethod
    def _modifiers(options: dict[str, Any]) -> list[str]:
        mods = options.get("modifiers")
        if mods is None:
            return []
        if not isinstance(mods, list):
            raise coded("INVALID_ARGUMENT", "modifiers must be an array")
        return [str(m) for m in mods]

    @staticmethod
    def _is_foreground(hwnd: int) -> bool:
        return winapi.foreground_window() == int(hwnd) and winapi.window_visible(hwnd)

    def _use_foreground(self, hwnd: int) -> bool:
        """Foreground SendInput is used only when the person allows system input and the window is foreground."""
        return self.preview.settings()["allow_system_input"] and self._is_foreground(hwnd)

    def _click(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if not args:
            raise coded("INVALID_ARGUMENT", "click(target, options?) needs a target")
        options = self._options(args, 1)
        button = self._button(options)
        count = options.get("clickCount", options.get("click_count", 1))
        if count not in (1, 2):
            raise coded("INVALID_ARGUMENT", "clickCount must be 1 or 2")
        modifiers = self._modifiers(options)
        hwnd = int(data["hwnd"])
        cx, cy = self._point_from_target(data, args[0], options)
        self._check_session()
        sx, sy = winapi.client_to_screen(hwnd, cx, cy)
        self.preview.update(data, (sx, sy), "click", extra={"count": int(count), "button": button})
        if self._use_foreground(hwnd):
            winapi.foreground_mouse_click(sx, sy, button, int(count), modifiers)
        else:
            point = winapi.child_at_client_point(hwnd, cx, cy)
            winapi.post_click(hwnd, cx, cy, button, int(count), modifiers, target_point=point)
            self.focus_targets[hwnd] = point[0]
        return {"dispatched": True, "foregroundChanged": None}

    def _mouse_move(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if not args:
            raise coded("INVALID_ARGUMENT", "mouseMove(target, options?) needs a target")
        options = self._options(args, 1)
        hwnd = int(data["hwnd"])
        cx, cy = self._point_from_target(data, args[0], options)
        self._check_session()
        sx, sy = winapi.client_to_screen(hwnd, cx, cy)
        self.preview.update(data, (sx, sy), "move")
        if self._use_foreground(hwnd):
            winapi.foreground_mouse_move(sx, sy)
            return {"dispatched": True, "foregroundChanged": None, "hoverRoute": "system-pointer",
                    "systemPointerMoved": True}
        winapi.post_mouse_move(hwnd, cx, cy, winapi.child_at_client_point(hwnd, cx, cy))
        return {"dispatched": True, "foregroundChanged": None, "hoverRoute": "window-message",
                "systemPointerMoved": False}

    def _toggle_mouse(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if len(args) < 2:
            raise coded("INVALID_ARGUMENT", "toggleMouse(button, direction) needs a button and direction")
        button, direction = str(args[0]).lower(), str(args[1]).lower()
        if direction not in ("down", "up"):
            raise coded("INVALID_ARGUMENT", "direction must be down or up")
        hwnd = int(data["hwnd"])
        if not self.preview.settings()["allow_system_input"]:
            raise coded("SYSTEM_INPUT_DISABLED", "System mouse input is disabled in Settings → Computer Use")
        if not self._is_foreground(hwnd):
            raise coded("FOREGROUND_REQUIRED", "toggleMouse needs the window in the foreground; call app.activate()")
        point = winapi.POINT()
        winapi.user32.GetCursorPos(ctypes.byref(point))
        found = winapi.user32.WindowFromPoint(point)
        root = int(winapi.user32.GetAncestor(found, winapi.GA_ROOT) or 0) if found else 0
        if root != hwnd:
            raise coded("WINDOW_OBSCURED", "The pointer is not over the selected window")
        self.preview.update(data, (point.x, point.y), "mouseDown" if direction == "down" else "mouseUp")
        winapi.foreground_mouse_button(button, direction == "down")
        if direction == "down":
            self.held_buttons.append((button, hwnd))
        else:
            self.held_buttons = [(b, h) for b, h in self.held_buttons if not (b == button and h == hwnd)]
        return {"dispatched": True, "foregroundChanged": None}

    def _scroll(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        options = self._options(args, 0)
        try:
            dx, dy = int(options.get("deltaLinesX", 0)), int(options.get("deltaLinesY", 0))
        except (TypeError, ValueError):
            raise coded("INVALID_ARGUMENT", "scroll deltas must be integers") from None
        if not (-10 <= dx <= 10 and -10 <= dy <= 10) or (dx == 0 and dy == 0):
            raise coded("INVALID_ARGUMENT", "scroll deltas must be integers from -10 to 10 with at least one nonzero")
        if "x" not in options or "y" not in options:
            raise coded("INVALID_ARGUMENT", "scroll needs x and y coordinates")
        point = [options["x"], options["y"]]
        hwnd = int(data["hwnd"])
        cx, cy = self._point_from_target(data, point, options)
        self._check_session()
        sx, sy = winapi.client_to_screen(hwnd, cx, cy)
        self.preview.update(data, (sx, sy), "scroll", extra={"dx": dx, "dy": dy})
        if self._use_foreground(hwnd):
            winapi.foreground_wheel(sx, sy, dx, dy)
        else:
            target = winapi.child_at_client_point(hwnd, cx, cy)[0]
            winapi.post_wheel(hwnd, cx, cy, dx, dy, target=target)
        return {"dispatched": True, "foregroundChanged": None}

    def _drag(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if len(args) < 2:
            raise coded("INVALID_ARGUMENT", "drag(from, to, options?) needs two [x, y] points")
        options = self._options(args, 2)
        button = self._button(options)
        hwnd = int(data["hwnd"])
        x1, y1 = self._point_from_target(data, args[0], options)
        x2, y2 = self._point_from_target(data, args[1], options)
        self._check_session()
        sx1, sy1 = winapi.client_to_screen(hwnd, x1, y1)
        sx2, sy2 = winapi.client_to_screen(hwnd, x2, y2)
        self.preview.update(data, (sx1, sy1), "drag", extra={"dx": sx2 - sx1, "dy": sy2 - sy1})
        if self._use_foreground(hwnd):
            winapi.foreground_mouse_move(sx1, sy1)
            winapi.foreground_mouse_button(button, True)
            for step in range(1, 9):
                winapi.foreground_mouse_move(sx1 + (sx2 - sx1) * step // 8, sy1 + (sy2 - sy1) * step // 8)
                time.sleep(0.01)
            winapi.foreground_mouse_button(button, False)
        else:
            p1 = winapi.child_at_client_point(hwnd, x1, y1)
            p2 = winapi.child_at_client_point(hwnd, x2, y2)
            winapi.post_mouse_move(hwnd, x1, y1, p1)
            winapi.post_mouse_button_at(hwnd, x1, y1, button, True, target_point=p1)
            for step in range(1, 9):
                mx, my = x1 + (x2 - x1) * step // 8, y1 + (y2 - y1) * step // 8
                winapi.post_mouse_move(hwnd, mx, my, winapi.child_at_client_point(hwnd, mx, my))
                time.sleep(0.01)
            winapi.post_mouse_button_at(hwnd, x2, y2, button, False, target_point=p2)
        self.preview.update(data, (sx2, sy2), "drag", extra={"dx": sx2 - sx1, "dy": sy2 - sy1})
        return {"dispatched": True, "foregroundChanged": None}

    def _type_text(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if not args or not isinstance(args[0], str):
            raise coded("INVALID_ARGUMENT", "typeText(text) needs a string")
        text = args[0]
        if len(text) > 100_000:
            raise coded("INVALID_ARGUMENT", "typeText text is too long; use paste() for large blocks")
        hwnd = int(data["hwnd"])
        self._check_session()
        self.preview.update(data, gesture="type")
        if self._use_foreground(hwnd):
            winapi.foreground_text(text)
        else:
            winapi.post_text(hwnd, text, target=self.focus_targets.get(hwnd))
        return {"dispatched": True, "foregroundChanged": None}

    def _paste(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if not args or not isinstance(args[0], str):
            raise coded("INVALID_ARGUMENT", "paste(text, options?) needs a string")
        text = args[0]
        hwnd = int(data["hwnd"])
        self._check_session()
        self.preview.update(data, gesture="paste")
        try:
            winapi.set_clipboard_text(text)
        except RuntimeError as exc:
            raise CuaError(str(exc)) from None
        if self._use_foreground(hwnd):
            winapi.foreground_key(0x56, ["ctrl"])
        else:
            try:
                target = self.focus_targets.get(hwnd)
                winapi.post_key(hwnd, 0x56, "down", ["ctrl"], target=target)
                winapi.post_key(hwnd, 0x56, "up", ["ctrl"], target=target)
            except winapi.InputError as exc:
                raise CuaError(str(exc)) from None
        return {"dispatched": True, "foregroundChanged": None}

    def _press_key(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if not args or not isinstance(args[0], str):
            raise coded("INVALID_ARGUMENT", "pressKey(key, modifiers?) needs a key name")
        hwnd = int(data["hwnd"])
        modifiers = args[1] if len(args) > 1 and args[1] is not None else []
        if not isinstance(modifiers, list):
            raise coded("INVALID_ARGUMENT", "modifiers must be an array")
        try:
            vk, extra = winapi.parse_key(args[0])
            mods = [str(m) for m in modifiers] + extra
            winapi._normalize_mods(mods)
        except winapi.InputError as exc:
            raise CuaError(str(exc)) from None
        self._check_session()
        self.preview.update(data, gesture="key", extra={"key": args[0]})
        if self._use_foreground(hwnd):
            winapi.foreground_key(vk, mods)
        else:
            target = self.focus_targets.get(hwnd)
            winapi.post_key(hwnd, vk, "down", mods, target=target)
            winapi.post_key(hwnd, vk, "up", mods, target=target)
        return {"dispatched": True, "foregroundChanged": None}

    def _send_key_event(self, data: dict[str, Any], args: list[Any]) -> dict[str, Any]:
        if len(args) < 2 or not isinstance(args[0], str) or str(args[1]).lower() not in ("down", "up"):
            raise coded("INVALID_ARGUMENT", "sendKeyEvent(key, direction) needs a key and down or up")
        key, direction = args[0], str(args[1]).lower()
        hwnd = int(data["hwnd"])
        try:
            vk, _extra = winapi.parse_key(key)
        except winapi.InputError as exc:
            raise CuaError(str(exc)) from None
        self._check_session()
        self.preview.update(data, gesture="key" + ("Down" if direction == "down" else "Up"),
                            extra={"key": key})
        if self._use_foreground(hwnd):
            winapi.foreground_key_event(vk, direction)
            mode = "foreground"
        else:
            winapi.post_key(hwnd, vk, direction, [], target=self.focus_targets.get(hwnd))
            mode = "background"
        if direction == "down":
            self.held_keys.append((hwnd, vk))
            self.held_keys = list(dict.fromkeys(self.held_keys))
            self._held_modes = getattr(self, "_held_modes", {})
            self._held_modes[(hwnd, vk)] = mode
        else:
            self.held_keys = [(h, k) for h, k in self.held_keys if not (h == hwnd and k == vk)]
        return {"dispatched": True, "foregroundChanged": None}

    # ---- teardown ------------------------------------------------------------------------------------------------ #
    def reset_state(self) -> None:
        if self.preview is not None:
            self.preview.close()
        for hwnd, vk in list(self.held_keys):
            try:
                mode = getattr(self, "_held_modes", {}).get((hwnd, vk), "background")
                if mode == "foreground":
                    winapi.foreground_key_event(vk, "up")
                else:
                    winapi.post_key(hwnd, vk, "up", [])
            except (OSError, RuntimeError):
                pass
        self.held_keys.clear()
        self._held_modes = {}
        for button, _hwnd in list(self.held_buttons):
            try:
                winapi.foreground_mouse_button(button, False)
            except (OSError, RuntimeError):
                pass
        self.held_buttons.clear()
        if self.uia is not None:
            self.uia.close()
            self.uia = None
        self.handles.clear()
        self.snapshot = None
        self.observations.clear()
        self.images.clear()
        self.focus_targets.clear()

    def close(self) -> None:
        self.reset_state()
