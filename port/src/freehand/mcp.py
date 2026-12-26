"""MCP servers, reached from the command line: `freehand mcp tools <server>`, `freehand mcp call <server> <tool>`.

Freehand gives the model one tool, bash, and that does not change here. A session whose person has set up MCP
servers is told their names and these two commands in its first message; the model lists a server's tools when it
wants them and calls one like any other command. No tool schema is in the context until the model asks for it.

Servers are named under "mcp_servers" in ~/.freehand/config.json:

    {"mcp_servers": {"files": {"command": "npx", "args": ["-y", "some-mcp-server"], "env": {"TOKEN": "${MY_TOKEN}"}},
                     "docs":  {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}}}

A server with "command" is started for each call and spoken to over its standard input and output; one with "url" is
spoken to over HTTP (the streamable HTTP transport: a POST per message, answered as JSON or as an event stream).
`${NAME}` in env and headers is taken from the environment, so no secret has to be in the file. A repository cannot
add servers: like every setting, they are the person's own.

Standard library only. This client asks for tools and nothing else: a server's own requests (sampling, roots,
elicitation) are answered "not supported".
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import ntpath
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any

from freehand import __version__, mcp_oauth
from freehand.runtime import auth, host, pylaunch

PROTOCOL = "2025-06-18"
TIMEOUT_S = 120.0
DAEMON_IDLE_S = 300.0
MAX_TIMEOUT_S = 86400.0
_SAFE_EXT = re.compile(r"^[a-z0-9]{1,10}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would re-send the configured headers to whatever address a redirect names; a redirect is an error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class McpError(Exception):
    """What went wrong with a server, in words for whoever ran the command."""

    def __init__(self, message: str, spec: dict[str, Any] | None = None, status: int | None = None,
                 challenge: str = "") -> None:
        super().__init__(redact_diagnostics(message, spec))
        self.status = status                         # the HTTP status, when that is what went wrong
        self.challenge = challenge                   # a 401's WWW-Authenticate header


class McpTimeout(McpError):
    pass


def expand(value: Any) -> str:
    """`${NAME}` from the environment; a name that is not set becomes nothing."""
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), str(value))


def servers(settings: dict[str, Any]) -> dict[str, dict[str, Any]]:
    found = settings.get("mcp_servers")
    out = {str(k): v for k, v in found.items()
           if isinstance(v, dict) and (v.get("command") or v.get("url"))} if isinstance(found, dict) else {}
    from freehand import plugins
    for name, spec in plugins.mcp_servers(settings).items():
        out.setdefault(name, spec)
    return out


def _seconds(value: Any, default: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= MAX_TIMEOUT_S:
        return float(value)
    return float(default)


def server_timeout(spec: dict[str, Any], default: float = TIMEOUT_S) -> float:
    """How long one tool call waits by default: the server's configured ``timeout`` in seconds, else *default*."""
    return _seconds(spec.get("timeout"), default)


def idle_timeout(spec: dict[str, Any], default: float = DAEMON_IDLE_S) -> float:
    """How long a persistent daemon stays alive without a caller: the server's ``idle_s``, else *default*."""
    return _seconds(spec.get("idle_s"), default)


def describe(spec: dict[str, Any]) -> str:
    args = [str(item) for item in spec.get("args") or []]
    if "cua" in args and "serve" in args and "url" not in spec:
        return "freehand cua"
    if spec.get("url"):
        try:
            parsed = urllib.parse.urlsplit(str(spec["url"]))
            if parsed.scheme in ("http", "https") and parsed.hostname:
                host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
                port = f":{parsed.port}" if parsed.port else ""
                return f"{parsed.scheme}://{host}{port}"
        except ValueError:
            pass
        return "HTTP server"
    return ntpath.basename(str(spec["command"]))


# ---- transports --------------------------------------------------------------------------------------------------- #
_REDACTIONS = [
    (re.compile(r"https?://[^\s\"'<>;]+", re.I), "[URL]"),
    (re.compile(r"""(?i)(["']?[\w-]*(?:api[_-]?key|token|secret|password|passwd|authorization)["']?\s*[:=]\s*)"""
                r"""(?:"(?:\\.|[^"\\])*"|'[^']*')"""), r"\1…"),
    (re.compile(r"(?i)\b([\w-]+[_-](?:token|secret|password|passwd|key))(\s*[=:]\s*)[^\s'\";,]+"), r"\1\2…"),
    (re.compile(r"(?i)(--(?:api[_-]?key|token|secret|password|passwd)\s+)\S+"), r"\1…"),
    # Private keys in full, before their header line is matched by the header rule.
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "[private key redacted]"),
    (re.compile(r"(?i)\b((?:proxy-)?authorization)\s*:\s*[^\r\n]+"), r"\1: …"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 …"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|secret|password|"
                r"passwd|token)\b(\s*[=:]\s*)([^\s'\";,]+)"), r"\1\2…"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|"
                r"sk-(?:proj-|live-)?[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16})"), "…"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "…"),
    (re.compile(r"(://)[^/\s@]+@"), r"\1…@"),
    (re.compile(r"(?i)([?&](?:access_token|refresh_token|token|api[_-]?key|key|secret|password|code)=)[^&\s]+"),
     r"\1…"),
]


def redact_diagnostics(text: str, spec: dict[str, Any] | None = None) -> str:
    """A server's stderr can hold credentials (many do print authorization headers on failure), and this text is
    shown to the person and to a model running `freehand mcp call`; redact the usual shapes before it is shown."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    if spec:
        value = str if spec.get("_literal") else expand
        private = [str(v) for v in spec.get("args") or []]
        for field in ("headers", "env"):
            private.extend(value(v) for v in (spec.get(field) or {}).values())
        for part in sorted(private, key=len, reverse=True):
            if len(part) >= 4:
                text = text.replace(part, "…")
    return text


class Stdio:
    """A server started as a process: one JSON message per line, in and out."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        value = str if spec.get("_literal") else expand
        env = {**os.environ, **{str(k): value(v) for k, v in (spec.get("env") or {}).items()}}
        argv = [str(spec["command"]), *map(str, spec.get("args") or [])]
        try:
            argv[0] = host.resolve_program(argv[0], Path(spec["cwd"]) if spec.get("cwd") else None)
            self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         env=env, cwd=spec.get("cwd") or None, **host.group_kwargs())
        except (OSError, ValueError):
            # Arguments may contain credentials. Only identify the program in diagnostics.
            raise McpError(f"could not start `{describe(spec)}`") from None
        # A .cmd shim's real server is a grandchild; the job keeps it findable (and killable) however the shim exits.
        self.job = host.ProcessJob()
        self.job.assign(self.proc)
        self.inbox: queue.Queue[Any] = queue.Queue()
        self.errors: deque[str] = deque(maxlen=40)
        self._broken = False
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._drain, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            try:
                message = json.loads(line)
                if isinstance(message, dict):
                    self.inbox.put(message)
                else:
                    self.errors.append(line)
            except ValueError:                       # a server that prints something else on stdout: not a message
                self.errors.append(line)
        self._broken = True
        self.inbox.put(None)

    def _drain(self) -> None:
        assert self.proc.stderr is not None
        for raw in self.proc.stderr:
            self.errors.append(raw.decode("utf-8", "replace").rstrip())

    def said(self) -> str:
        tail = redact_diagnostics("\n".join(self.errors).strip(), self.spec)
        return f"; it said:\n{tail[-2000:]}" if tail else ""

    def alive(self) -> bool:
        return self.proc.poll() is None and not self._broken

    def send(self, message: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError):
            self._broken = True
            raise McpError("the server stopped" + self.said()) from None

    def receive(self, timeout: float) -> dict[str, Any]:
        try:
            message = self.inbox.get(timeout=timeout)
        except queue.Empty:
            raise McpError(f"no answer from the server in {timeout:g} seconds" + self.said()) from None
        if message is None:
            self.inbox.put(None)
            try:
                self.proc.wait(min(timeout, 0.1))
            except subprocess.TimeoutExpired:
                raise McpError("the server closed its output before replying" + self.said()) from None
            raise McpError(f"the server stopped (exit status {self.proc.returncode})" + self.said())
        return message

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.wait(3)
        except (OSError, subprocess.TimeoutExpired):
            pass
        # Closing the job also ends a grandchild left behind when the .cmd shim itself has already exited.
        self.job.close()
        host.kill_tree(self.proc)


class Http:
    """A server at a URL: each message is a POST; its answer is one JSON message, or an event stream of them."""

    def __init__(self, spec: dict[str, Any], name: str | None = None) -> None:
        self.url = str(spec["url"])
        self.name, self.spec = name, spec
        value = str if spec.get("_literal") else expand
        self.headers = {str(k): value(v) for k, v in (spec.get("headers") or {}).items()}
        # A header of the person's own wins; otherwise the token from `freehand mcp login` is used and renewed.
        self.oauth = bool(name) and not any(k.lower() == "authorization" for k in self.headers)
        self.sent: str | None = None                 # the OAuth token the last message went with
        self.session: str | None = None
        self.version: str | None = None
        self.inbox: deque[dict[str, Any]] = deque()
        self.timeout = TIMEOUT_S

    def send(self, message: dict[str, Any]) -> None:
        try:
            return self._post(message)
        except McpError as exc:
            if exc.status != 401 or not self.oauth:
                raise
            # No sign-in yet, or the token is refused: use another call's new token, renew it, or sign in (the
            # browser opens, and the link is printed for a terminal without one). Then the message goes once more.
            ask = bool(exc.challenge) and os.environ.get("FREEHAND_MCP_AUTOLOGIN") != "0"
            try:
                token = mcp_oauth.renew(str(self.name), self.url, self.spec, self.sent, exc.challenge,
                                        lambda text: print(text, file=sys.stderr, flush=True), signin=ask)
            except mcp_oauth.OAuthError as oauth_exc:
                raise McpError(f"{exc}\nSigning in failed: {oauth_exc}", self.spec, 401) from None
            if token:
                return self._post(message)
            raise McpError(f"{exc}\nThe server asks for a sign-in; run `freehand mcp login {self.name}`.",
                           self.spec, 401) from None

    def _post(self, message: dict[str, Any]) -> None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "User-Agent": f"freehand/{__version__}", **self.headers}
        self.sent = None
        if self.oauth:
            self.sent = mcp_oauth.access_token(str(self.name), self.url, self.spec)
            if self.sent:
                headers["Authorization"] = f"Bearer {self.sent}"
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        try:
            req = urllib.request.Request(self.url, data=json.dumps(message).encode(), headers=headers, method="POST")
            with _OPENER.open(req, timeout=self.timeout) as resp:
                self.session = resp.headers.get("Mcp-Session-Id") or self.session
                kind = (resp.headers.get("Content-Type") or "").split(";")[0].strip()
                if kind == "text/event-stream":
                    data: list[str] = []
                    wanted = message.get("id") if "method" in message else None
                    for raw in resp:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("data:"):
                            data.append(line[5:].lstrip())
                        elif not line and data:
                            self._take("\n".join(data))
                            data = []
                            if wanted is not None and any(m.get("id") == wanted and "method" not in m
                                                         and ("result" in m or "error" in m) for m in self.inbox):
                                break
                    if data:
                        self._take("\n".join(data))
                else:
                    body = resp.read()
                    if body.strip():
                        self._take(body.decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            challenge = mcp_oauth.bearer_challenge(exc.headers) if exc.headers is not None else ""
            exc.close()
            if exc.code in (301, 302, 303, 307, 308):
                where = (exc.headers.get("Location") if exc.headers else "") or "another address"
                raise McpError(f"the server redirected (HTTP {exc.code}) to {where}; redirects are not followed, "
                               "because the configured headers are for this address only. Check the complete "
                               "endpoint with the service provider before changing the server's url") from None
            raise McpError(f"the server answered HTTP {exc.code}", self.spec, exc.code, challenge) from None
        except (OSError, ValueError):
            raise McpError("could not reach the MCP server") from None

    def _take(self, text: str) -> None:
        try:
            parsed = json.loads(text)
        except ValueError:
            return
        self.inbox.extend(m for m in (parsed if isinstance(parsed, list) else [parsed]) if isinstance(m, dict))

    def receive(self, timeout: float) -> dict[str, Any]:
        if not self.inbox:
            raise McpError("the server's answer did not hold the reply that was asked for")
        return self.inbox.popleft()

    def close(self) -> None:
        pass


# ---- client ------------------------------------------------------------------------------------------------------- #
class Client:
    def __init__(self, name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> None:
        self.name, self.timeout, self.n = name, timeout, 0
        self.spec = spec
        self.transport: Any = Http(spec, name) if spec.get("url") else Stdio(spec)
        if isinstance(self.transport, Http):
            self.transport.timeout = timeout

    def __enter__(self) -> "Client":
        try:
            hello = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                                "clientInfo": {"name": "freehand", "version": __version__}})
            if isinstance(self.transport, Http):
                self.transport.version = str(hello.get("protocolVersion") or PROTOCOL)
            self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.transport.close()
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        self.transport.close()

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.n += 1
        wanted = self.n
        self.transport.send({"jsonrpc": "2.0", "id": wanted, "method": method,
                             **({"params": params} if params else {})})
        while True:
            message = self.transport.receive(self.timeout)
            if "method" in message:                  # the server's own request or notification, not our answer
                if "id" in message:
                    reply = ({"result": {}} if message["method"] == "ping" else
                             {"error": {"code": -32601, "message": "not supported by this client"}})
                    self.transport.send({"jsonrpc": "2.0", "id": message["id"], **reply})
                continue
            if message.get("id") != wanted:
                continue
            if message.get("error"):
                err = message["error"]
                raise McpError(str(err.get("message") if isinstance(err, dict) else err), self.spec)
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def tools(self) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        cursor = None
        cursors: set[str] = set()
        for _ in range(50):                          # pages; no real server has this many
            page = self.request("tools/list", {"cursor": cursor} if cursor else None)
            found += [t for t in page.get("tools") or [] if isinstance(t, dict) and t.get("name")]
            cursor = page.get("nextCursor")
            if not cursor:
                break
            if not isinstance(cursor, str) or cursor in cursors:
                raise McpError("the server returned an invalid or repeated tools/list cursor")
            cursors.add(cursor)
        else:
            raise McpError("the server's tool list exceeded 50 pages; the list is incomplete")
        return found

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.request("tools/call", {"name": tool, "arguments": arguments})


def _daemon_identity(name: str, spec: dict[str, Any]) -> tuple[str, str]:
    """The safe name and signature that identify one persistent server's state (they follow its command)."""
    sig = hashlib.sha256(json.dumps({
        "command": spec.get("command"), "args": spec.get("args") or [],
        "cwd": spec.get("cwd"), "env": {str(k): expand(v) for k, v in sorted((spec.get("env") or {}).items())},
    }, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:20], sig


def _socket_path(name: str, spec: dict[str, Any]) -> Path:
    """Stable Unix socket path for a persistent stdio server (changes when its command, args or env change)."""
    short, sig = _daemon_identity(name, spec)
    root = auth.home() / "mcp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Unix socket paths are limited (~104 bytes on macOS), so keep the basename short.
    path = root / f"{short}-{sig}.sock"
    if len(os.fsencode(path)) > 96:
        path = Path(tempfile.gettempdir()) / f"fh-mcp-{os.getuid() if hasattr(os, 'getuid') else 0}-{sig}.sock"
    return path


def _daemon_state_path(name: str, spec: dict[str, Any]) -> Path:
    """Where a Windows daemon publishes its loopback port and token: under the account's own home."""
    short, sig = _daemon_identity(name, spec)
    root = auth.home() / "mcp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root / f"{short}-{sig}.json"


def _daemon_log_path(name: str, spec: dict[str, Any]) -> Path:
    """What a daemon that could not start wrote: the reason, kept for the next command that starts it."""
    short, sig = _daemon_identity(name, spec)
    root = auth.home() / "mcp"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root / f"{short}-{sig}.log"


def _log_tail(path: Path, lines: int = 5) -> str:
    try:
        tail = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-lines:]
    except OSError:
        return ""
    return ": " + " | ".join(tail) if tail else ""


def _read_daemon_state(name: str, spec: dict[str, Any]) -> dict[str, Any] | None:
    try:
        state = json.loads(_daemon_state_path(name, spec).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and state.get("url") and state.get("token") else None


def _write_daemon_state(path: Path, state: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
        handle.flush()
        os.fsync(handle.fileno())
    host.replace_file(tmp, path)
    with contextlib.suppress(OSError):             # Windows has ACLs, not POSIX mode bits
        os.chmod(path, 0o600)


def _sock_call(sock_path: Path | str, payload: dict[str, Any], timeout: float, token: str = "") -> dict[str, Any]:
    if isinstance(timeout, bool) or not (0 < timeout < float("inf")):
        raise McpError("timeout must be a positive finite number")
    address = str(sock_path)
    buf = bytearray()
    try:
        with contextlib.ExitStack() as stack:
            if address.startswith("tcp://"):
                server, _, port = address[6:].partition(":")
                s = stack.enter_context(socket.create_connection((server, int(port)), timeout=timeout))
                payload = {**payload, "token": token}
            else:
                s = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                s.settimeout(timeout)
                s.connect(address)
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            s.shutdown(socket.SHUT_WR)
            while chunk := s.recv(65536):
                buf.extend(chunk)
    except TimeoutError:
        raise McpTimeout(f"no answer from the server in {timeout:g} seconds") from None
    except OSError as exc:
        raise McpError(f"the persistent MCP proxy could not be reached ({exc.strerror or exc})") from None
    raw = buf.decode("utf-8", "replace").strip()
    if not raw:
        raise McpError("the persistent MCP proxy closed without answering")
    try:
        data = json.loads(raw)
    except ValueError:
        raise McpError("the persistent MCP proxy returned an invalid reply") from None
    if not isinstance(data, dict):
        raise McpError("the persistent MCP proxy returned an invalid reply")
    if data.get("error"):
        raise McpError(str(data["error"]))
    return data


def _client_alive(client: Client) -> bool:
    return client.transport.alive() if isinstance(client.transport, Stdio) else True


def _proxy_timeout(req: dict[str, Any]) -> float:
    timeout = req.get("timeout")
    if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and 0 < timeout < float("inf"):
        return float(timeout)
    return TIMEOUT_S


def _socket_id(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _unlink_socket(path: Path, ident: tuple[int, int] | None) -> None:
    # Match device and inode so a dying daemon or racing client never removes a fresh daemon's socket.
    if ident is not None and _socket_id(path) == ident:
        path.unlink(missing_ok=True)


def serve_daemon(name: str, spec: dict[str, Any], idle_s: float | None = None) -> int:
    """Keep one stdio MCP server alive until nothing has called it for *idle_s* (or the spec's ``idle_s``) seconds."""
    if idle_s is None:
        idle_s = idle_timeout(spec)
    if hasattr(socket, "AF_UNIX"):
        return _serve_unix_daemon(name, spec, idle_s)
    return _serve_tcp_daemon(name, spec, idle_s)


def _serve_unix_daemon(name: str, spec: dict[str, Any], idle_s: float) -> int:
    """A daemon behind a 0600 Unix socket: only this account can open it."""
    sock_path = _socket_path(name, spec)
    # Held while serving, so that calls made at the same time do not each leave a server running.
    lease = host.FileLock(auth.home() / "mcp" / f"{sock_path.stem}.lock", blocking=False)
    if not lease.acquire():
        return 0
    sock_path.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock_id: tuple[int, int] | None = None
    old_umask = os.umask(0o177)
    try:
        srv.bind(str(sock_path))
        sock_id = _socket_id(sock_path)
        os.chmod(sock_path, 0o600)
    finally:
        os.umask(old_umask)
    srv.listen(128)                    # calls wait here while another one runs
    srv.settimeout(1.0)
    lock = threading.Lock()
    last_active = time.time()

    def _release_socket() -> None:
        try:
            srv.close()
        except OSError:
            pass
        _unlink_socket(sock_path, sock_id)
        lease.release()

    try:
        with Client(name, {**spec, "persistent": False}) as client:
            while time.time() - last_active < idle_s and _client_alive(client):
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                last_active = time.time()
                with conn:
                    conn.settimeout(TIMEOUT_S)
                    buf = b""
                    while not buf.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                    try:
                        req = json.loads(buf.decode("utf-8", "replace") or "{}")
                        op = req.get("op")
                        with lock:
                            client.timeout = _proxy_timeout(req)
                            if op == "ping":
                                reply: dict[str, Any] = (
                                    {"ok": True} if _client_alive(client) else {"error": "the server stopped"}
                                )
                            elif op == "tools":
                                reply = {"tools": client.tools()}
                            elif op == "call":
                                reply = {"result": client.call(str(req.get("tool") or ""),
                                                               dict(req.get("arguments") or {}))}
                            elif op == "stop":
                                _release_socket()
                                conn.sendall(b'{"ok":true}\n')
                                break
                            else:
                                reply = {"error": f"unknown op {op!r}"}
                    except Exception as exc:  # noqa: BLE001
                        reply = {"error": str(exc) or exc.__class__.__name__}
                    dead = not _client_alive(client)
                    if dead:
                        # Release the path before replying so the next call starts a fresh daemon right away.
                        _release_socket()
                    try:
                        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                    if dead:
                        break
                last_active = time.time()
            _release_socket()          # closing the client can take seconds; a new call must not wait for this server
    finally:
        _release_socket()
    return 0


def _serve_tcp_daemon(name: str, spec: dict[str, Any], idle_s: float) -> int:
    """A daemon behind a loopback port: Windows Python has no AF_UNIX, so a random token in a 0600 state file
    under the account's home stands in for the socket's file permissions."""
    state_path = _daemon_state_path(name, spec)
    lease = host.FileLock(state_path.with_suffix(".lock"), blocking=False)
    if not lease.acquire():
        return 0                                   # this server's daemon is already running
    token = secrets.token_hex(24)
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lock = threading.Lock()
    last_active = time.time()

    def release_proxy() -> None:
        srv.close()
        try:
            current = _read_daemon_state(name, spec)
            if current and current.get("token") == token:
                state_path.unlink(missing_ok=True)
        finally:
            lease.release()

    try:
        srv.bind(("127.0.0.1", 0))
        srv.listen(128)
        srv.settimeout(1.0)
        _write_daemon_state(state_path, {"url": f"tcp://127.0.0.1:{srv.getsockname()[1]}", "token": token,
                                         "pid": os.getpid(), "started": time.time()})
        with Client(name, {**spec, "persistent": False}) as client:
            while time.time() - last_active < idle_s and _client_alive(client):
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                last_active = time.time()
                stop = False
                with conn:
                    conn.settimeout(TIMEOUT_S)
                    buf = b""
                    while not buf.endswith(b"\n"):
                        chunk = conn.recv(65536)
                        if not chunk:
                            break
                        buf += chunk
                    try:
                        req = json.loads(buf.decode("utf-8", "replace") or "{}")
                        op = req.get("op")
                        if req.get("token") != token:
                            reply: dict[str, Any] = {"error": "the persistent server rejected the token"}
                        else:
                            with lock:
                                client.timeout = _proxy_timeout(req)
                                if op == "ping":
                                    reply = {"ok": True} if _client_alive(client) else {"error": "the server stopped"}
                                elif op == "tools":
                                    reply = {"tools": client.tools()}
                                elif op == "call":
                                    reply = {"result": client.call(str(req.get("tool") or ""),
                                                                   dict(req.get("arguments") or {}))}
                                elif op == "stop":
                                    reply, stop = {"ok": True}, True
                                else:
                                    reply = {"error": f"unknown op {op!r}"}
                    except Exception as exc:  # noqa: BLE001
                        reply = {"error": str(exc) or exc.__class__.__name__}
                    dead = not _client_alive(client)
                    if stop or dead:
                        # A caller can start a replacement as soon as it receives this reply.
                        release_proxy()
                    try:
                        conn.sendall((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                    except OSError:
                        pass
                last_active = time.time()
                if stop or dead:
                    break
            release_proxy()        # closing the client can take seconds; a new call must not wait for this server
    finally:
        release_proxy()
    return 0


class PersistentClient:
    """Talks to a persistent stdio MCP daemon (starting it on demand); same interface as Client."""

    def __init__(self, name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> None:
        self.name, self.spec, self.timeout = name, spec, timeout
        self.unix = hasattr(socket, "AF_UNIX")
        self.sock = _socket_path(name, spec) if self.unix else None
        self.state = None if self.unix else _daemon_state_path(name, spec)

    def _address(self) -> tuple[str, str]:
        """Where the daemon is listening, and the token it expects."""
        if self.unix:
            return str(self.sock), ""
        state = json.loads(self.state.read_text(encoding="utf-8"))
        return str(state["url"]), str(state.get("token") or "")

    def _ping(self, timeout: float = 2.0) -> bool:
        try:
            address, token = self._address()
            _sock_call(address, {"op": "ping"}, timeout=timeout, token=token)
            return True
        except (OSError, ValueError, KeyError, McpError):
            return False

    def _answers(self) -> bool:
        try:
            address, token = self._address()
            _sock_call(address, {"op": "ping"}, timeout=2.0, token=token)
        except McpTimeout:
            return True                # busy with another call or still starting; a stopped one refuses the connection
        except (OSError, ValueError, KeyError, McpError):
            return False
        return True

    def _ensure(self) -> None:
        if self._answers():
            return
        # The desktop app's bundled CLI is a frozen binary that takes Freehand's arguments, not Python's -m.
        log_path = _daemon_log_path(self.name, self.spec)
        try:
            if log_path.exists() and log_path.stat().st_size > 1_000_000:
                os.replace(log_path, log_path.with_suffix(".log.1"))
        except OSError:
            pass
        command = ([sys.executable, "mcp", "_daemon", self.name] if getattr(sys, "frozen", False)
                   else pylaunch.module_command("freehand", "mcp", "_daemon", self.name))
        with open(log_path, "ab") as log:              # why it failed to start is the next command's first question
            subprocess.Popen(command, env=pylaunch.child_env(), stdin=subprocess.DEVNULL, stdout=log,
                             stderr=log, **host.group_kwargs())
        deadline = time.time() + min(15.0, self.timeout)
        while time.time() < deadline:
            if self._answers():
                return
            time.sleep(0.05)
        raise McpError("the persistent server did not start in time" + _log_tail(log_path))

    def __enter__(self) -> "PersistentClient":
        self._ensure()
        return self

    def __exit__(self, *exc: Any) -> None:
        pass

    def tools(self) -> list[dict[str, Any]]:
        address, token = self._address()
        payload = {"op": "tools", "timeout": self.timeout}
        return list(_sock_call(address, payload, self.timeout, token=token).get("tools") or [])

    def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        address, token = self._address()
        payload = {"op": "call", "tool": tool, "arguments": arguments, "timeout": self.timeout}
        return dict(_sock_call(address, payload, self.timeout, token=token).get("result") or {})


def stop_daemon(name: str, spec: dict[str, Any], timeout: float = 2.0) -> bool:
    """Ask a running persistent server to exit; False when none answers."""
    try:
        if hasattr(socket, "AF_UNIX"):
            path = _socket_path(name, spec)
            if not path.exists():
                return False
            _sock_call(path, {"op": "stop"}, timeout=timeout)
        else:
            state = _read_daemon_state(name, spec)
            if state is None:
                return False
            _sock_call(state["url"], {"op": "stop"}, timeout=timeout, token=str(state.get("token") or ""))
        return True
    except (OSError, ValueError, KeyError, McpError):
        return False


def open_client(name: str, spec: dict[str, Any], timeout: float = TIMEOUT_S) -> Any:
    """Use PersistentClient when *spec* opts into persistent stdio mode, else a fresh Client."""
    if "_acp_socket" in spec:
        from freehand.acp_mcp import Remote
        return Remote(name, spec, timeout)
    if spec.get("persistent") and not spec.get("url"):
        return PersistentClient(name, spec, timeout=timeout)
    return Client(name, spec, timeout=timeout)


def result_text(result: dict[str, Any], save_dir: Path | None = None) -> str:
    """A tool's result as text: its text parts, and for anything else (an image, a resource) where it was saved or
    what it is."""
    import base64
    out: list[str] = []
    for part in result.get("content") or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            out.append(str(part.get("text", "")))
        elif kind in ("image", "audio") and part.get("data"):
            mime = str(part.get("mimeType") or "application/octet-stream")
            subtype = mime.split("/", 1)[1] if "/" in mime else mime
            raw_ext = subtype.split("+", 1)[0].split(";", 1)[0].strip().lower()
            ext = raw_ext if _SAFE_EXT.fullmatch(raw_ext) else "bin"
            folder = save_dir or Path(tempfile.mkdtemp(prefix="freehand-mcp-"))
            path = folder / f"{kind}-{len(out) + 1}.{ext}"
            try:
                path.write_bytes(base64.b64decode(part["data"]))
                out.append(f"[{kind} ({mime}) saved to {path}]")
            except (OSError, ValueError) as exc:
                out.append(f"[{kind} ({mime}) could not be saved: {exc}]")
        elif kind == "resource" and isinstance(part.get("resource"), dict):
            res = part["resource"]
            out.append(str(res.get("text")) if res.get("text") is not None else f"[resource {res.get('uri')}]")
        elif kind == "resource_link":
            out.append(f"[resource {part.get('uri')}]")
        else:
            out.append(json.dumps(part, ensure_ascii=False))
    if not out and result.get("structuredContent") is not None:
        out.append(json.dumps(result["structuredContent"], ensure_ascii=False, indent=1))
    text = "\n".join(out)
    return redact_diagnostics(text) if result.get("isError") else text


def note(names: list[str], command: str) -> str:
    """What a session's first message says about the servers: their names, and how bash reaches them."""
    return ("<mcp_servers>\nMCP servers the person has set up, reached from bash: "
            f"`{command} tools <server>` lists a server's tools, `{command} tools <server> <tool>` shows one with its "
            f"input schema, and `{command} call <server> <tool> '<JSON arguments>'` calls it.\n"
            + "\n".join(f"- {n}" for n in names) + "\n</mcp_servers>")
