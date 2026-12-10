"""Read-only web documents on a separate loopback origin, never on the authenticated application origin."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import contextlib
import os
import secrets
import threading
from urllib.parse import quote, unquote, urlsplit

from freehand.file_response import open_regular_file, send_file


HTML_FILES = {".html", ".htm"}
TYPES = {".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".mjs": "text/javascript; charset=utf-8", ".json": "application/json",
         ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
         ".webp": "image/webp", ".svg": "image/svg+xml", ".ico": "image/x-icon", ".avif": "image/avif",
         ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
         ".mp4": "video/mp4", ".webm": "video/webm", ".mp3": "audio/mpeg", ".wav": "audio/wav"}
ASSET_MAX = 30_000_000


class _PreviewServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"          # Windows: a port already taken is a failure, not a shared one
    request_queue_size = 64                        # a preview page asks for its styles, scripts and images at once


class HTMLPreviews:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.roots: dict[str, Path] = {}
        self.httpd: ThreadingHTTPServer | None = None

    def url(self, path: Path) -> str:
        # Only the authenticated file endpoints mint a grant, after resolving the session's allowed roots.
        with self.lock:
            if self.httpd is None:
                handler = type("DocumentHandler", (PreviewHandler,), {"previews": self})
                self.httpd = _PreviewServer(("127.0.0.1", 0), handler)
                self.httpd.daemon_threads = True
                threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": .1}, daemon=True).start()
            root = path.parent
            grant = next((key for key, value in self.roots.items() if value == root), None)
            if grant is None:
                grant = secrets.token_urlsafe(24)
                if len(self.roots) >= 128:
                    self.roots.pop(next(iter(self.roots)))
                self.roots[grant] = root
            return f"http://127.0.0.1:{self.httpd.server_port}/{grant}/{quote(path.name, safe='')}"

    def close(self) -> None:
        with self.lock:
            httpd, self.httpd = self.httpd, None
            self.roots.clear()
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()


class PreviewHandler(BaseHTTPRequestHandler):
    previews: HTMLPreviews

    def log_message(self, *args: object) -> None:
        pass

    def response_headers(self, status: int, length: int, kind: str, grant: str = "",
                         headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        # The opaque sandbox can read its own static assets, including ES modules, but carries no app authority.
        self.send_header("Access-Control-Allow-Origin", "*")
        source = f"http://127.0.0.1:{self.server.server_port}/{grant}/" if grant else "'none'"
        self.send_header("Content-Security-Policy", "sandbox allow-scripts; default-src 'none'; "
                         f"script-src 'unsafe-inline' {source}; style-src 'unsafe-inline' {source}; "
                         f"img-src data: blob: {source}; font-src data: {source}; media-src {source}; "
                         f"connect-src {source}; base-uri 'none'; form-action 'none'; object-src 'none'")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()

    def respond(self, status: int, body: bytes, kind: str = "text/plain; charset=utf-8") -> None:
        self.response_headers(status, len(body), kind)
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
            self.respond(403, b"Not a local preview address.")
            return
        try:
            parts = unquote(urlsplit(self.path).path).split("/")
            grant = parts[1] if len(parts) > 2 else ""
            relative = parts[2:]
            with self.previews.lock:
                root = self.previews.roots.get(grant)
            # Hidden folders may hold credentials, not page assets. Recheck symlinks after files change on disk.
            if (root is None or not relative or any(not p or p.startswith(".") or "\\" in p
                                                    or (os.name == "nt" and ":" in p)
                                                    or any(ord(c) < 32 for c in p) for p in relative)):
                self.respond(404, b"Preview file not found.")
                return
            path = root.joinpath(*relative).resolve()
            kind = TYPES.get(path.suffix.lower())
            if (root not in path.parents or any(p.startswith(".") for p in path.relative_to(root).parts)
                    or kind is None):
                self.respond(404, b"Preview file not found.")
                return
            with open_regular_file(path) as (stream, size):
                if size > ASSET_MAX:
                    self.respond(413, b"This preview asset is too large.")
                    return
                send_file(self, stream, size, lambda status, length, headers:
                          self.response_headers(status, length, kind, grant, headers))
        except (OSError, ValueError, RuntimeError):
            self.respond(404, b"Preview file not found.")

    def _drain(self) -> None:
        """Consume a request body before closing, so Windows sends FIN rather than a reset that can beat the answer."""
        try:
            length = int((self.headers.get("Content-Length") or "0").strip())
        except ValueError:
            return
        if not 0 < length <= 1_000_000:
            return
        previous = self.connection.gettimeout()
        try:
            self.connection.settimeout(1.0)
            self.rfile.read(length)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                self.connection.settimeout(previous)

    def do_POST(self) -> None:
        self._drain()
        self.respond(501, b"Only GET is served here.")

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST
