"""Live preview frames and virtual pointer state published for FreeHand's UI.

When a FreeHand session runs Computer Use, the native backend writes `preview.json` and `preview.png` under
`$FREEHAND_SESSION/cua/`. The web/desktop page polls the session's preview endpoint and draws a small window with
the target application's latest frame and a virtual pointer / action animation. The preview is optional and never
interrupts automation: capture or write failures are ignored.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from freehand.cua import winapi


def _display_name(exe: str) -> str:
    return Path(exe).stem or exe


def load_settings() -> dict[str, bool]:
    """Computer Use preferences from config.json; unset booleans default to enabled (like DSH)."""
    try:
        from freehand.runtime import auth
        path = auth.home() / "config.json"
    except Exception:  # noqa: BLE001
        path = Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand")) / "config.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    nested = data.get("computer_use") if isinstance(data.get("computer_use"), dict) else {}

    def flag(flat: str, inner: str) -> bool:
        value = data.get(flat, nested.get(inner))
        return True if value is None else bool(value)

    return {"preview": flag("computer_preview", "preview"),
            "animations": flag("computer_animations", "animations"),
            "allow_system_input": flag("computer_allow_system_input", "allow_system_input")}


def session_preview_dir() -> Path | None:
    """The caller session's preview directory; `freehand mcp call` records its session so a shared daemon follows it."""
    candidates: list[Path] = []
    try:
        from freehand.runtime import auth
        home = auth.home()
    except Exception:  # noqa: BLE001
        home = Path(os.environ.get("FREEHAND_HOME") or (Path.home() / ".freehand"))
    try:
        pointer = json.loads((home / "mcp" / "cua-session.json").read_text(encoding="utf-8"))
        if isinstance(pointer, dict) and isinstance(pointer.get("session"), str) and pointer["session"]:
            candidates.append(Path(pointer["session"]))
    except (OSError, ValueError):
        pass
    raw = os.environ.get("FREEHAND_SESSION") or os.environ.get("FREEHAND_CUA_SESSION")
    if raw:
        candidates.append(Path(raw))
    for root in candidates:
        if (root / "transcript.json").is_file():
            return root / "cua"
    return None


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


class PreviewPublisher:
    """Publishes the active target window's frame and pointer; starts a slow background refresh when used."""

    def __init__(self, window_info: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        self._window_info = window_info
        self.lock = threading.Lock()
        self._settings_at = 0.0
        self._settings: dict[str, bool] = {"preview": True, "animations": True, "allow_system_input": True}
        self.window: dict[str, Any] | None = None
        self.pointer: dict[str, Any] | None = None
        self.seq = 0
        self.frame = 0
        self.png: bytes | None = None
        self.captured_at = 0.0
        self.last_activity = 0.0
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None

    def settings(self) -> dict[str, bool]:
        now = time.monotonic()
        if self._settings_at and now - self._settings_at < 0.5:
            return self._settings
        self._settings = load_settings()
        self._settings_at = now
        return self._settings

    def _begin(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, name="cua-preview", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while not self.stop_event.wait(0.7):
            with self.lock:
                data = self.window
            if not data or not self.settings()["preview"] or time.time() - self.last_activity > 5.0:
                continue
            try:
                self.update(data, capture=True, refresh_only=True)
            except Exception:  # noqa: BLE001 -- preview must never interrupt automation
                continue

    def update(self, data: dict[str, Any], pointer: tuple[int, int] | None = None, gesture: str | None = None,
               *, extra: dict[str, Any] | None = None, capture: bool = False, force: bool = False,
               refresh_only: bool = False, existing: dict[str, Any] | None = None) -> None:
        settings = self.settings()
        if not settings["preview"]:
            return
        self.last_activity = time.time()
        directory = session_preview_dir()
        if directory is None:
            return
        self._begin()
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            return
        with self.lock:
            if not refresh_only or self.window is None:
                self.window = data
            target = self.window or data
            try:
                info = self._window_info(target) if target.get("hwnd") else None
            except Exception:  # noqa: BLE001
                info = None
            if info is None:
                return
            rect = info["rect"]
            pointer_info = self.pointer
            if pointer is not None or gesture is not None or pointer_info is None:
                if pointer is not None:
                    px = max(0, min(rect[2], int(round(pointer[0] - rect[0]))))
                    py = max(0, min(rect[3], int(round(pointer[1] - rect[1]))))
                elif pointer_info is not None:
                    px, py = int(pointer_info.get("x", rect[2] // 2)), int(pointer_info.get("y", rect[3] // 2))
                else:
                    px, py = rect[2] // 2, rect[3] // 2
                self.seq += 1
                pointer_info = {"x": px, "y": py, "gesture": gesture or "move", "at": time.time(),
                                "seq": self.seq, **(extra or {})}
                self.pointer = pointer_info
            if existing is not None:
                self.png = existing["png"]
                self.captured_at = time.time()
                self.frame += 1
            elif capture and (force or time.time() - self.captured_at > 0.25):
                try:
                    shot = winapi.capture_window(int(info["hwnd"]))
                    self.png = shot["png"]
                    self.captured_at = time.time()
                    self.frame += 1
                except (RuntimeError, OSError):
                    pass
            if self.png is None:
                return
            meta = {"active": True, "enabled": True, "app": _display_name(str(target.get("exe") or "")),
                    "title": info.get("title") or "", "windowId": str(info.get("hwnd") or ""),
                    "width": rect[2], "height": rect[3], "frame": self.frame, "updated": time.time(),
                    "animations": bool(settings["animations"]), "pointer": pointer_info}
            try:
                _atomic_write(directory / "preview.png", self.png)
                _atomic_write(directory / "preview.json",
                              json.dumps(meta, ensure_ascii=False).encode("utf-8"))
            except OSError:
                pass

    def close(self) -> None:
        self.stop_event.set()
        thread = self.thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(1.0)
        self.thread = None
        directory = session_preview_dir()
        if directory is not None:
            try:
                meta = directory / "preview.json"
                if meta.is_file():
                    data = json.loads(meta.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        data.update({"active": False, "updated": time.time()})
                        _atomic_write(meta, json.dumps(data, ensure_ascii=False).encode("utf-8"))
            except (OSError, ValueError):
                pass
        with self.lock:
            self.window = None
            self.pointer = None
