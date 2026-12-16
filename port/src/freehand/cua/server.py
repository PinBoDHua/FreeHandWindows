"""FreeHand's native Computer Use MCP stdio server: `freehand cua serve`."""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from freehand import __version__
from freehand.cua.api_reference import API_REFERENCE, INSTRUCTIONS, RUN_CODE_DESCRIPTION
from freehand.cua.backend import Backend
from freehand.cua.errors import CuaError

RUNNER = Path(__file__).resolve().with_name("runner.js")
CREATE_NO_WINDOW = 0x08000000
MAX_OUTPUT_CHARS = 120_000
DEFAULT_TIMEOUT_MS = 120_000
MAX_TIMEOUT_MS = 600_000

TOOLS = [
    {
        "name": "cua_get_api_reference",
        "title": "Computer use API reference",
        "description": (
            "Return the complete `cua` API reference every cua_run_code program must follow: methods, signatures "
            "and operating rules. Call it before the first cua_run_code program of a conversation, and again "
            "whenever the reference is no longer in your context or a program fails on an unknown `cua` method. "
            "It only reads: nothing on the desktop or in the program environment changes."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
    {
        "name": "cua_run_code",
        "title": "Computer use program",
        "description": RUN_CODE_DESCRIPTION,
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "The TypeScript program to execute."},
                "description": {"type": "string", "description": (
                    "Clear, concise description of what this program does in active voice, 5-10 words (shown in "
                    "the UI)."
                )},
                "timeoutMs": {"type": "number", "description": (
                    "Positive elapsed-time budget in milliseconds. Default 120000; capped at 600000."
                )},
            },
            "required": ["code", "description"],
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
                        "openWorldHint": True},
    },
    {
        "name": "cua_reset",
        "title": "Reset computer use program",
        "description": (
            "Discard this connection's cua_run_code program environment: stop its runner process, release held "
            "keys and mouse buttons, and drop retained variables, imports, application and window objects."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True,
                        "openWorldHint": False},
    },
]


def find_node() -> tuple[str, dict[str, str]] | None:
    """Node 22+ for cua_run_code: FREEHAND_NODE, PATH, or the Electron binary of the FreeHand desktop app."""
    explicit = os.environ.get("FREEHAND_NODE")
    candidates: list[tuple[str, bool]] = []
    if explicit:
        candidates.append((explicit, False))
    on_path = shutil.which("node") or shutil.which("node.exe")
    if on_path:
        candidates.append((on_path, False))
    desktop = os.environ.get("FREEHAND_DESKTOP_EXE")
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
        key = os.path.normcase(str(Path(path).resolve())) if Path(path).exists() else os.path.normcase(path)
        if not path or key in seen:
            continue
        seen.add(key)
        if not Path(path).is_file():
            continue
        env = {**os.environ, "NODE_NO_WARNINGS": "1"}
        if electron:
            env["ELECTRON_RUN_AS_NODE"] = "1"
        try:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = CREATE_NO_WINDOW
            result = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=10,
                                    env=env, **kwargs)
        except (OSError, subprocess.SubprocessError):
            continue
        version = result.stdout.strip()
        match = re.match(r"v?(\d+)\.(\d+)\.(\d+)", version) if result.returncode == 0 else None
        if match and int(match.group(1)) >= 22:
            return path, ({"ELECTRON_RUN_AS_NODE": "1", "NODE_NO_WARNINGS": "1"} if electron
                          else {"NODE_NO_WARNINGS": "1"})
    return None


class ProgramRunner:
    """Owns the persistent Node worker and turns cua_run_code calls into MCP content."""

    def __init__(self, backend: Backend) -> None:
        self.backend = backend
        self.proc: subprocess.Popen[bytes] | None = None
        self.results: dict[int, dict[str, Any]] = {}
        self.result_cond = threading.Condition()
        self.write_lock = threading.Lock()
        self.rpc_lock = threading.Lock()
        self.errors: deque[str] = deque(maxlen=20)
        self.next_id = 0
        self.proc_env: dict[str, str] = {}

    def _start(self) -> None:
        found = find_node()
        if not found:
            raise CuaError("UNSUPPORTED: cua_run_code needs Node.js 22 or newer (or the FreeHand desktop app), "
                           "which provides the JavaScript runtime for Computer Use programs")
        path, extra_env = found
        env = {**os.environ, **extra_env}
        kwargs: dict[str, Any] = {}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        try:
            self.proc = subprocess.Popen(
                [path, str(RUNNER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                bufsize=0, env=env, **kwargs)
        except OSError as exc:
            raise CuaError(f"UNSUPPORTED: could not start the JavaScript runtime ({exc})") from None
        self.errors.clear()
        threading.Thread(target=self._read_stdout, args=(self.proc,), daemon=True).start()
        threading.Thread(target=self._read_stderr, args=(self.proc,), daemon=True).start()

    def _read_stdout(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.errors.append(line[:500])
                continue
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            if kind == "rpc":
                threading.Thread(target=self._handle_rpc, args=(proc, message), daemon=True).start()
            elif kind == "result":
                with self.result_cond:
                    self.results[int(message.get("id") or 0)] = message
                    self.result_cond.notify_all()
        with self.result_cond:
            self.result_cond.notify_all()

    def _read_stderr(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            text = raw.decode("utf-8", "replace").rstrip()
            if text:
                self.errors.append(text[:500])

    def _send(self, message: dict[str, Any]) -> None:
        proc = self.proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise CuaError("RUNNER_STOPPED: The Computer Use program runner is not running")
        data = (json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8")
        with self.write_lock:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
            except OSError:
                raise CuaError("RUNNER_STOPPED: The Computer Use program runner stopped") from None

    def _handle_rpc(self, proc: subprocess.Popen[bytes], message: dict[str, Any]) -> None:
        request_id = message.get("id")
        handle = message.get("handle")
        method = str(message.get("method") or "")
        args = message.get("args") if isinstance(message.get("args"), list) else []
        try:
            with self.rpc_lock:
                if handle:
                    result = self.backend.handle_call(str(handle), method, args)
                else:
                    result = self._global_call(method, args)
            reply = {"type": "rpc_reply", "id": request_id, "ok": True, "result": result}
        except CuaError as exc:
            reply = {"type": "rpc_reply", "id": request_id, "ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001
            reply = {"type": "rpc_reply", "id": request_id, "ok": False,
                     "error": f"COMPUTER_USE_ERROR: {exc.__class__.__name__}: {exc}"}
        if self.proc is not proc or proc.stdin is None:
            return
        with self.write_lock:
            try:
                proc.stdin.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                proc.stdin.flush()
            except OSError:
                pass

    def _global_call(self, method: str, args: list[Any]) -> Any:
        if method == "getCapabilities":
            return self.backend.capabilities()
        if method == "listApps":
            return self.backend.list_apps()
        if method == "findApps":
            return self.backend.find_apps(args[0] if args else None)
        if method == "getState":
            return self.backend.get_state()
        if method == "getApp":
            if not args:
                raise CuaError("INVALID_ARGUMENT: getApp(selector) needs an application id or exe path")
            return self.backend.get_app(args[0])
        raise CuaError(f"INVALID_ARGUMENT: unknown cua method {method!r}")

    def _kill(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(2.0)
            except subprocess.TimeoutExpired:
                pass
        with self.result_cond:
            self.result_cond.notify_all()

    def run_code(self, code: str, description: str, timeout_ms: int) -> dict[str, Any]:
        if self.proc is None or self.proc.poll() is not None:
            self._kill()
            self._start()
        self.next_id += 1
        request_id = self.next_id
        self._send({"type": "run", "id": request_id, "code": code, "description": description})
        deadline = time.monotonic() + timeout_ms / 1000.0 + 2.0
        with self.result_cond:
            while request_id not in self.results:
                if self.proc is None or self.proc.poll() is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.result_cond.wait(min(remaining, 0.5))
            result = self.results.pop(request_id, None)
        if result is None:
            tail = " | ".join(list(self.errors)[-3:])
            timed_out = time.monotonic() >= deadline - 0.5
            self._kill()
            self.backend.reset_state()
            if timed_out:
                return {"content": [{"type": "text", "text": (
                    f"code run timed out after {timeout_ms} ms; the program environment was reset. "
                    "Split long work into smaller cua_run_code calls.")}], "isError": True}
            return {"content": [{"type": "text", "text": (
                "code run failed: the program runner stopped before returning a result"
                + (f": {tail}" if tail else ""))}], "isError": True}
        return self._content(result)

    def _content(self, result: dict[str, Any]) -> dict[str, Any]:
        outputs = result.get("outputs") if isinstance(result.get("outputs"), list) else []
        text_parts: list[str] = []
        images: list[dict[str, Any]] = []
        for item in outputs:
            if not isinstance(item, dict):
                continue
            if item.get("type") == "image":
                stored = self.backend.image_png(str(item.get("attachmentId") or ""))
                if stored:
                    images.append({"type": "image", "mimeType": "image/png",
                                   "data": base64.b64encode(stored["png"]).decode("ascii")})
                continue
            if item.get("type") == "text":
                text_parts.append(str(item.get("text") or ""))
        text = "\n".join(part for part in text_parts if part != "")
        if len(text) > MAX_OUTPUT_CHARS:
            text = text[:MAX_OUTPUT_CHARS] + "\n...[output truncated]"
        if not bool(result.get("ok")):
            error = str(result.get("error") or "code run failed")
            body = (text + "\n" if text else "") + error
            return {"content": [{"type": "text", "text": body[:MAX_OUTPUT_CHARS]}], "isError": True}
        content: list[dict[str, Any]] = []
        if text:
            content.append({"type": "text", "text": text})
        elif not images:
            content.append({"type": "text", "text": "Program completed (no output)."})
        content.extend(images)
        return {"content": content, "isError": False}

    def reset(self) -> None:
        self._kill()
        with self.result_cond:
            self.results.clear()
        self.backend.reset_state()

    def close(self) -> None:
        self._kill()
        self.backend.close()


def _write(stream: Any, message: dict[str, Any]) -> None:
    stream.write((json.dumps(message, ensure_ascii=False) + "\n").encode("utf-8"))
    stream.flush()


def _tool_text(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def _call_tool(runner: ProgramRunner, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "cua_get_api_reference":
        return _tool_text(API_REFERENCE)
    if name == "cua_reset":
        runner.reset()
        return _tool_text("Computer Use program state was reset.")
    if name == "cua_run_code":
        code, description = arguments.get("code"), arguments.get("description")
        if not isinstance(code, str) or not code.strip():
            return _tool_text("invalid arguments: cua_run_code needs a non-empty `code` string", True)
        if not isinstance(description, str) or not description.strip():
            return _tool_text("invalid arguments: cua_run_code needs a `description` string", True)
        timeout = arguments.get("timeoutMs", DEFAULT_TIMEOUT_MS)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            return _tool_text("invalid arguments: timeoutMs must be a positive number", True)
        timeout_ms = int(min(float(timeout), MAX_TIMEOUT_MS))
        try:
            return runner.run_code(code, description, timeout_ms)
        except CuaError as exc:
            return _tool_text(str(exc), True)
    return _tool_text(f"Unknown tool: {name}", True)


def handle_message(runner: ProgramRunner, message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") if isinstance(message.get("params"), dict) else {}
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": str(params.get("protocolVersion") or "2025-06-18"),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "freehand_cua", "version": __version__},
            "instructions": INSTRUCTIONS,
        }}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": request_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        result = _call_tool(runner, name, arguments)
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    if method in ("notifications/initialized", "notifications/cancelled") or method is None:
        return None
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve() -> int:
    """Serve the native Computer Use tools over MCP stdio (the process FreeHand's MCP client starts)."""
    backend = Backend()
    runner = ProgramRunner(backend)
    input_stream = getattr(sys.stdin, "buffer", sys.stdin)
    output_stream = getattr(sys.stdout, "buffer", sys.stdout)
    try:
        for raw in input_stream:
            line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            reply = handle_message(runner, message)
            if reply is not None:
                _write(output_stream, reply)
    except KeyboardInterrupt:
        pass
    finally:
        runner.close()
    return 0


def probe() -> dict[str, Any]:
    """A one-shot capability check for `freehand cua probe` and `freehand doctor`."""
    backend = Backend()
    try:
        return {"capabilities": backend.capabilities(), "apps": backend.list_apps(),
                "runtime": find_node()[0] if find_node() else None}
    finally:
        backend.close()
