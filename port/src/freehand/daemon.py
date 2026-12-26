"""The browser interface's server kept running in the background, for the desktop app.

Quitting the app (or closing its window) leaves the server, and every turn running in it, going; opening the app
again finds the server through ~/.freehand/web.json and shows the same page. The server ends by itself once nothing
has run in it and no page has been open for IDLE_S. A server of an older build is replaced when it is idle, and
kept (and used) while it is working, so an update never cuts a running turn.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any

from freehand.runtime import auth, host, pylaunch

# a server with nothing running and no page open this long ends (FREEHAND_WEB_IDLE_S: for tests)
IDLE_S = float(os.environ.get("FREEHAND_WEB_IDLE_S") or 600)
START_TIMEOUT_S = 40.0            # the desktop launcher stops waiting after 45 seconds
STOP_TIMEOUT_S = 10.0
STATE_MAX = 16_384


def state_path() -> Path:
    return auth.home() / "web.json"


def service_lock_path() -> Path:
    return state_path().with_name("web-service.lock")


def build_id() -> str:
    """What this installation's code is: changes with any file of the package, unlike the version number."""
    if os.environ.get("FREEHAND_WEB_BUILD"):          # for tests: two builds without two installations
        return os.environ["FREEHAND_WEB_BUILD"]
    frozen = getattr(sys, "frozen", False)
    if frozen and sys.platform == "win32":
        # The Windows builder stamps the entire runtime (installed or staged by the portable app).
        # Avoid scanning the bundle on every launch, including when its service is already running.
        try:
            build = Path(sys.executable).with_name("build-id").read_text(encoding="ascii")
            if re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", build):
                return build
        except (OSError, UnicodeError):
            pass
    root = Path(__file__).resolve().parent
    h = hashlib.sha256()
    if frozen:
        with open(sys.executable, "rb") as binary:
            for block in iter(lambda: binary.read(1_000_000), b""):
                h.update(block)
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts and p.suffix not in (".pyc",):
            h.update(str(p.relative_to(root)).encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:16]


def read_state() -> dict[str, Any] | None:
    try:
        with state_path().open("rb") as stream:
            raw = stream.read(STATE_MAX + 1)
        state = json.loads(raw) if len(raw) <= STATE_MAX else None
        return state if isinstance(state, dict) and _local_port(state) is not None else None
    except (FileNotFoundError, NotADirectoryError, ValueError, RecursionError):
        return None


def _local_port(state: dict[str, Any]) -> int | None:
    url = state.get("url")
    if isinstance(url, str):
        address = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})/\?token=([A-Za-z0-9_-]{1,128})", url)
        if address and address[2] == state.get("token") and 0 < (port := int(address[1])) <= 65535:
            return port
    return None


def _call(state: dict[str, Any], path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    port = _local_port(state)
    if port is None:
        raise ValueError("Invalid local service address.")
    # Connect directly: neither proxy settings nor HTTP redirects may route the bearer token elsewhere.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        connection.request("GET" if body is None else "POST", path, body=None if body is None else json.dumps(body),
                           headers={"Authorization": f"Bearer {state['token']}", "Content-Type": "application/json"})
        with connection.getresponse() as response:
            if not 200 <= response.status < 300:
                raise urllib.error.HTTPError(f"http://127.0.0.1:{port}{path}", response.status,
                                             response.reason, response.headers, None)
            raw = response.read(STATE_MAX + 1)
        data = json.loads(raw or b"{}") if len(raw) <= STATE_MAX else None
        if not isinstance(data, dict):
            raise ValueError("Invalid local service response.")
        return data
    finally:
        connection.close()


def ping(state: dict[str, Any]) -> dict[str, Any] | None:
    """The running server's answer (its build, whether it works), or None when nothing answers there."""
    try:
        return _call(state, "/api/ping")
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        return None


def ensure(cwd: Path) -> dict[str, Any]:
    """The address of a background server of this build, started when there is none. {"url", "version", "reused",
    "stale"}: stale when an older build is kept because something is running in it."""
    deadline = time.monotonic() + START_TIMEOUT_S
    lock = host.FileLock(state_path().with_name("web-start.lock"), blocking=False)
    while not lock.acquire():
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for the local service launcher.")
        time.sleep(0.1)
    try:
        return _ensure_locked(cwd, deadline)
    finally:
        lock.release()


def _ensure_locked(cwd: Path, deadline: float) -> dict[str, Any]:
    from freehand import __version__
    build = build_id()
    sandbox = host.sandbox_image()
    wrong_mode = "The local service is still using a different command isolation mode. Finish its work and retry."
    state = read_state()
    answer = ping(state) if state else None
    if answer is not None:
        reused = {"url": state["url"], "version": answer.get("version"), "reused": True, "stale": True}
        same_mode = answer.get("sandbox", "") == sandbox
        if answer.get("build") == build and same_mode:
            return {**reused, "version": __version__, "stale": False}
        if answer.get("busy"):
            if not same_mode:
                raise RuntimeError(wrong_mode)
            return reused
        # Older servers can exit before the shutdown response finishes arriving.
        try:                                              # idle and out of date: replaced
            _call(state, "/api/shutdown", {})
        except urllib.error.HTTPError as exc:
            if exc.code != 409:
                raise
            # A task started after the ping: keep tracking this server rather than starting a second one.
            if not same_mode:
                raise RuntimeError(wrong_mode) from exc
            return reused
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            pass
        end = min(deadline, time.monotonic() + STOP_TIMEOUT_S)
        while ping(state) is not None:
            if time.monotonic() >= end:
                if not same_mode:
                    raise RuntimeError(wrong_mode)
                return reused
            time.sleep(0.1)
    # The previous socket may close just before its owner removes web.json and releases the lifetime lock.
    while host.is_locked(service_lock_path()):
        try:
            current = read_state()
        except PermissionError:
            # A retiring server on Windows can still hold the state file. The lifetime lock says one exists:
            # wait for it to be readable or released, never launch another.
            if not host.IS_WINDOWS or time.monotonic() + 0.1 >= deadline:
                raise
            time.sleep(0.1)
            continue
        if current and (answer is None or current != state):
            reply = ping(current)
            if reply is not None:
                if reply.get("sandbox", "") != sandbox:
                    raise RuntimeError(wrong_mode)
                return {"url": current["url"], "version": reply.get("version"), "reused": True,
                        "stale": reply.get("build") != build}
        if time.monotonic() >= deadline:
            raise RuntimeError("The local service is still starting or stopping.")
        time.sleep(0.1)
    if time.monotonic() >= deadline:
        raise RuntimeError("Timed out preparing the local service.")
    log_path = auth.home() / "web.log"
    try:
        if log_path.exists() and log_path.stat().st_size > 5_000_000:
            os.replace(log_path, auth.home() / "web.log.1")
    except OSError:
        pass
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab") as log:
        log_start = os.fstat(log.fileno()).st_size
        command = ([sys.executable, "web", "--daemon"] if getattr(sys, "frozen", False)
                   else pylaunch.module_command("freehand", "web", "--daemon"))
        process = subprocess.Popen(command, cwd=str(cwd), stdin=subprocess.DEVNULL, env=pylaunch.child_env(),
                                   stdout=log, stderr=log, **host.group_kwargs())
    while time.monotonic() < deadline:
        try:
            state = read_state()
        except PermissionError:
            # On Windows a retiring server can still hold the state file. Only wait after launch:
            # an inaccessible file before launch must never be taken as permission to start another server.
            if not host.IS_WINDOWS or time.monotonic() + 0.1 >= deadline:
                raise
            time.sleep(0.1)
            continue
        reply = ping(state) if state and state.get("build") == build else None
        if reply is not None and reply.get("sandbox", "") == sandbox:
            return {"url": state["url"], "version": __version__, "reused": False, "stale": False}
        result = process.poll()
        if result is not None and (result != 0 or not host.is_locked(service_lock_path())):
            break
        time.sleep(0.1)
    message = "the background server did not start"
    if process.returncode is not None:
        message += f" (exit status {process.returncode})"
    try:
        with log_path.open("rb") as log:
            log.seek(max(log_start, os.fstat(log.fileno()).st_size - 4096))
            tail = log.read(4096).decode("utf-8", errors="replace").strip().splitlines()[-5:]
        if tail:
            message += ": " + " | ".join(tail)
    except OSError:
        pass
    raise RuntimeError(f"{message}; see {log_path}")


def _remove_own_state(path: Path, tmp: Path) -> None:
    for attempt in range(40):
        current = read_state()
        if not current or current.get("pid") != os.getpid():
            return
        if not host.IS_WINDOWS:
            path.unlink(missing_ok=True)
            return
        # An open handle can leave a deleted name inaccessible on Windows. Retire the published name
        # before unlinking. If a reader blocked the rename, recheck ownership before trying again.
        try:
            path.replace(tmp)
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt == 39:
                raise
            time.sleep(0.025)
        else:
            tmp.unlink(missing_ok=True)
            return


def serve(cwd: Path) -> int:
    """Run as the background server: say where in web.json (readable by this account only), end when idle."""
    lock = host.FileLock(service_lock_path(), blocking=False)
    if not lock.acquire():
        return 0
    try:
        return _serve_locked(cwd)
    finally:
        lock.release()


def _serve_locked(cwd: Path) -> int:
    from freehand import __version__, server
    httpd, hub = server.make_server(cwd, 0)
    build = build_id()
    hub.build = build
    state = {"url": server.address(httpd, hub), "token": hub.token, "pid": os.getpid(), "build": build,
             "version": __version__, "started": time.time()}
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(state))
        f.flush()
        os.fsync(f.fileno())
    host.replace_file(tmp, path)
    os.chmod(path, 0o600)

    def watch() -> None:
        while True:
            time.sleep(min(30.0, IDLE_S / 4))
            if hub.idle_for() >= IDLE_S:
                httpd.shutdown()
                return
    threading.Thread(target=watch, name="freehand-idle", daemon=True).start()
    hub.on_shutdown = lambda: threading.Thread(target=httpd.shutdown, daemon=True).start()
    import signal
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown, daemon=True).start())
    try:
        httpd.serve_forever()
    finally:
        for c in hub.loaded_controllers():         # stop what is running so every transcript is left closed
            c.interrupt()
        for c in hub.loaded_controllers():
            if c.worker:
                c.worker.join(15)
        hub.wait_snapshots(15)                     # a finished text reply may still be writing its checkpoint
        httpd.server_close()
        _remove_own_state(path, tmp)
    return 0
