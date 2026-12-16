"""Persistent Windows UI Automation worker over a PowerShell child process (standard library only)."""
from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Any

from freehand.cua.errors import CuaError, coded

SCRIPT = Path(__file__).resolve().with_name("uia.ps1")
CREATE_NO_WINDOW = 0x08000000


def _powershell() -> str | None:
    if os.name != "nt":
        return None
    root = Path(os.environ.get("SystemRoot") or r"C:\Windows")
    candidate = root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    return shutil.which("powershell") or shutil.which("pwsh")


class UiaClient:
    """One PowerShell process keeps UIAutomationClient loaded and the element snapshot cache warm."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout
        self.proc: subprocess.Popen[bytes] | None = None
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.errors: deque[str] = deque(maxlen=20)
        self.lock = threading.Lock()

    def _start(self) -> None:
        exe = _powershell()
        if not exe or not SCRIPT.is_file():
            raise coded("UNSUPPORTED", "Windows UI Automation is unavailable on this computer")
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            self.proc = subprocess.Popen(
                [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(SCRIPT)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, **kwargs)
        except OSError as exc:
            raise coded("UNSUPPORTED", f"Could not start Windows UI Automation ({exc})") from None
        self.inbox = queue.Queue()
        self.errors.clear()
        threading.Thread(target=self._read, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._drain, args=(self.proc,), daemon=True).start()

    def _read(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                self.inbox.put(json.loads(line))
            except ValueError:
                self.errors.append(line[:500])
        self.inbox.put(None)

    def _drain(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                self.errors.append(text[:500])

    def call(self, op: str, timeout: float | None = None, **fields: Any) -> dict[str, Any]:
        with self.lock:
            if self.proc is None or self.proc.poll() is not None:
                self.close()
                self._start()
            assert self.proc is not None and self.proc.stdin is not None
            payload = json.dumps({"op": op, **fields}, ensure_ascii=False) + "\n"
            try:
                self.proc.stdin.write(payload.encode("utf-8"))
                self.proc.stdin.flush()
            except OSError:
                self.close()
                raise coded("UIA_ERROR", "The UI Automation helper stopped before the request was sent") from None
            limit = self.timeout if timeout is None else timeout
            try:
                reply = self.inbox.get(timeout=limit)
            except queue.Empty:
                self.close()
                raise coded("UIA_TIMEOUT", f"UI Automation did not answer within {limit:g} seconds") from None
            if reply is None:
                tail = " | ".join(list(self.errors)[-3:])
                self.close()
                raise coded("UIA_ERROR", "The UI Automation helper stopped" + (f": {tail}" if tail else ""))
            if not isinstance(reply, dict) or not reply.get("ok"):
                message = str(reply.get("error") if isinstance(reply, dict) else "invalid UI Automation reply")
                raise CuaError(message)
            return reply

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(1.0)
            except subprocess.TimeoutExpired:
                pass
