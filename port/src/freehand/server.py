"""`freehand web`: the sessions of this machine in a browser window, and what the desktop app shows.

A small HTTP server on the loopback interface, standard library only. It serves the page in web/ and a JSON API over
the same sessions the terminal interface uses (control.py runs them), with one stream of events per session
(server-sent events).

Whoever can call this API can run commands as you, so three things keep it to the person who started it:
- it listens on 127.0.0.1 only;
- every request needs the token made at startup. The address `freehand web` opens carries it once; the page keeps
  it in this origin's storage and sends it with each request. URLs the browser loads itself (images, PDFs,
  EventSource, downloads and the UI bootstrap) use short-lived, path-scoped tickets instead of the token;
- the Host header must be this server's own, so a foreign name that was pointed at 127.0.0.1 (DNS rebinding) is
  refused, and a request that changes something must come from this server's own page (Origin).
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import csv
import hmac
import json
import os
import queue
import re
import secrets
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import Counter, OrderedDict
from collections.abc import Iterator
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from pathlib import Path
from typing import Any, BinaryIO, Callable, Literal

from freehand import (__version__, attachments, builtins as builtin_catalog, connections, export, mcp,
                      modelicons, plugins, session, session_search, snapshots, studio, supervisor, ui, usercommands,
                      workbench)
from freehand.control import IMAGES_MAX, WATCH_EVERY_S, ControlError, Controller, history
from freehand.file_index import PathMatches, git_files
from freehand.file_response import CHUNK_SIZE, open_regular_file, send_file
from freehand.html_preview import HTML_FILES, HTMLPreviews
from freehand.runtime import auth, host, providers
from freehand.runtime.agent import Resume, image_mime, plan_signs
from freehand.workbench import TEXT_PREVIEW_MAX

WEB = Path(__file__).resolve().parent / "web"
TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
# every file of the page, by the address it is asked for at, read once: the page a server hands out is the one it
# was started with, so an update on disk does not pair a new page with the old API until the server restarts
STATIC = {"/" + ("" if p.name == "index.html" else p.name): (p.read_bytes(), TYPES[p.suffix])
          for p in sorted(WEB.iterdir()) if p.suffix in TYPES}
def themed(page: bytes) -> bytes:
    """The page with the chosen theme already on it: the opening animation and the first paint come before the
    script that asks for the settings, and would otherwise be in the system's colours."""
    try:
        theme = session.load_settings().get("web_theme") or "dark"
    except Exception:  # noqa: BLE001 - keep the default when settings cannot be read
        theme = "dark"
    if theme not in ("light", "dark"):
        return page
    return page.replace(b'<html lang="en">', b'<html lang="en" data-theme="' + theme.encode() + b'">', 1)


PING_S = 15.0                  # a comment line this often keeps an idle event stream open through proxies and sleeps
TICKET_TTL_S = 1800.0          # a short-lived, path-scoped ticket for URLs that cannot carry an Authorization header
TICKET_ROUTES = frozenset({"images", "queued-images", "file", "pdf", "events", "cua-preview"})
BODY_MAX = 64_000_000          # a message may carry a few images
IMAGE_MAX = attachments.OUTPUT_MAX       # prepared attachments and local file previews
FILES_MAX = 20000              # files looked through for an @ mention
FILES_TTL = 3.0                # reuse a project scan while the person is typing a file name
# what the page may change in config.json, and the values each takes (None: back to the default)
CONTROLLER_CACHE_MAX = 32
GIT_ROOT_TTL_S = 30.0                   # a folder becoming (or leaving) a repository is noticed within this
MAX_LISTED = 60                                   # projects in the sidebar, and sessions sent for each, at first
# the page's own slash commands: a command file or skill of the same name does not take their place
PAGE_COMMANDS = ("new", "model", "effort", "diff", "undo", "rewind", "context", "rename", "export", "copy", "mcp",
                 "skills", "login", "settings", "help", "pin", "archive", "add-dir", "remove-dir")
SETTINGS = {"show_thinking": (None, "titles", "full", "off"), "web_theme": (None, "system", "light", "dark"),
            "notify": (None, "bell", "system", "off"), "progress_updates": (None, False, True),
            "next_question": (None, False, True), "computer_preview": (None, False, True),
            "computer_animations": (None, False, True), "computer_allow_system_input": (None, False, True)}
CUA_PREVIEW_MAX_AGE_S = 15.0
KEYS = {name: (f"{spec['label']} API key", spec["provider"], spec["api_key_env"])
        for name, spec in session.SERVICES.items() if spec.get("api_key_env")}


def cua_preview_files(sid: str) -> tuple[Path, Path]:
    """The session's Computer Use preview metadata and frame paths, refusing traversal and unknown sessions."""
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", sid):
        raise ApiError(400, "Invalid session id.")
    root = session.sessions_dir() / sid
    try:
        if root.is_symlink() or not root.resolve().is_relative_to(session.sessions_dir().resolve()):
            raise ApiError(400, "Invalid session id.")
    except OSError:
        raise ApiError(404, "No such session.") from None
    if not root.is_dir():
        raise ApiError(404, "No such session.")
    return root / "cua" / "preview.json", root / "cua" / "preview.png"


def sidebar_limits(value: Any) -> dict[str, int]:
    """The recent lists cannot show more rows than the first page of the overview."""
    if not isinstance(value, dict):
        return {}
    return {key: n for key, n in value.items() if key in ("conversations", "sessions", "projects")
            and type(n) is int and 1 <= n <= MAX_LISTED}


class ApiError(Exception):
    def __init__(self, status: int, message: str, code: str = "error", **extra: Any) -> None:
        super().__init__(message)
        self.status, self.payload = status, {"error": message, "code": code, **extra}


# A reply may point at a document, not launch a program. Unknown types can still be revealed or downloaded.
PREVIEW_FILES = {".pdf", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".tif", ".tiff", ".bmp", ".heic"}
OPEN_FILES = PREVIEW_FILES | {".txt", ".md", ".csv", ".tsv", ".json", ".log", ".rtf", ".docx", ".xlsx", ".pptx",
                              ".odt", ".ods", ".odp", ".svg"}
EDITOR_FILES = {".txt", ".md", ".markdown", ".json", ".jsonl", ".log", ".csv", ".tsv", ".yaml", ".yml", ".toml",
                ".ini", ".cfg", ".xml", ".svg", ".css", ".scss", ".less", ".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx",
                ".py", ".pyi", ".rb", ".go", ".rs", ".java", ".c", ".h", ".cpp", ".hpp", ".cs", ".swift", ".kt",
                ".sh", ".bash", ".zsh", ".sql", ".r", ".vue", ".svelte"} | HTML_FILES
DOWNLOAD_MAX = 100_000_000
PDF_MAX = 30_000_000
FILE_LINE_SUFFIX = re.compile(r"(?::[0-9]+(?:[:-][0-9]+)?|#L[0-9]+(?:-L[0-9]+)?)$")


def file_location(path: Path) -> dict[str, str]:
    return {"path": str(path), "name": path.name,
            "reveal_label": "Show in Finder" if sys.platform == "darwin" else "Show in folder"}


def linked_file(c: Controller, raw: str, *, purpose: Literal["access", "menu", "reveal"] = "access") -> Path:
    """Use the session's actual cwd (also for No project), never the server's launch directory.

    Resolve symlinks before checking the same roots and registered Git worktrees used for reply images.
    A link in a reply is not permission to read or open unrelated files elsewhere on the machine.
    """
    if not isinstance(raw, str) or not raw or any(ord(ch) < 32 for ch in raw):
        raise ApiError(400, "That is not a local file path.")
    from_url = raw.lower().startswith("file:")
    if from_url:
        try:
            url = urllib.parse.urlsplit(raw)
        except ValueError:
            raise ApiError(400, "That is not a local file path.") from None
        if url.netloc.lower() not in ("", "localhost") or not url.path.startswith("/"):
            raise ApiError(400, "That is not a local file path.")
        raw = url.path
    names = [raw]
    # A reply can cite file.md:11, file.py:11:3 or file.py#L11-L15. Try the literal filename first.
    if match := FILE_LINE_SUFFIX.search(raw):
        target = raw[:match.start()]
        # An unqualified name with a colon could be a URL scheme or a drive-relative Windows path.
        if target and (match[0].startswith("#") or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9+-]*", target)):
            names.append(target)
    candidates = []
    for name in names:
        if not from_url:
            candidates.append(name)  # Real filenames can contain a literal %XX.
        candidates.append(urllib.parse.unquote(name))
    valid = False
    try:
        workdir = Path(c.agent.cfg.get("workdir") or c.cwd).expanduser().resolve()
        roots = {workdir, c.dir.resolve(), Path(tempfile.gettempdir()).resolve()}
        if os.name != "nt":
            roots.add(Path("/tmp").resolve())
        for name in dict.fromkeys(candidates):
            if os.name == "nt":
                if re.match(r"^/[a-zA-Z]:[/\\]", name):
                    name = name[1:]
                elif not from_url and re.match(r"^/[a-zA-Z]/", name):  # Git Bash absolute path
                    name = f"{name[1]}:{name[2:]}"
            drive = os.name == "nt" and bool(re.match(r"^[a-zA-Z]:[/\\]", name))
            if (name.startswith(("//", "\\")) or any(ord(ch) < 32 for ch in name)
                    or (not drive and re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", name))
                    or (os.name == "nt" and ":" in name[2 if drive else 0:])):
                continue
            valid = True
            path = Path(name).expanduser()
            # Keep only explicitly named locations: an absolute path or a path under the current user's home.
            own_home = name.startswith(("~/", "~" + os.sep))
            location = path if path.is_absolute() and (own_home or not name.startswith("~")) else None
            path = (path if path.is_absolute() else workdir / path).resolve()
            if (not any(path == r or r in path.parents for r in roots)
                    and not workbench.in_related_worktree(workdir, path)):
                # Never reveal a symlink target or return file metadata for an external menu.
                if purpose != "reveal" or path != location:
                    extra = {"location": file_location(path)} if purpose == "menu" and path == location else {}
                    raise ApiError(404, "This file is outside the session's working directory, its Git worktrees, "
                                   "and the session or temporary directories.", **extra)
            if path.is_file():
                return path
    except (OSError, ValueError, RuntimeError):
        raise ApiError(404, "This file could not be found or read.") from None
    if not valid:
        raise ApiError(400, "That is not a local file path.")
    raise ApiError(404, "This file no longer exists, or is not a regular file.")


def picture_path(d: Path, name: str, *, queued: bool = False) -> Path:
    if not export.PICTURE_NAME.fullmatch(name):
        raise ApiError(404, "No such image.")
    return export.picture_folder(d, queued=queued) / name


@contextlib.contextmanager
def open_image(path: Path, limit: int) -> Iterator[tuple[BinaryIO, int, str]]:
    try:
        with open_regular_file(path) as (stream, size):
            if size > limit:
                raise ApiError(413, f"The image is larger than {limit // 1_000_000} MB.")
            kind = image_mime(stream.read(12))
            if not kind:
                raise ApiError(404, "That is not a supported image.")
            stream.seek(0)
            yield stream, size, kind
    except (OSError, RuntimeError):
        raise ApiError(404, "This image could not be found or read.") from None


def read_image(path: Path, limit: int) -> tuple[bytes, str]:
    with open_image(path, limit) as (stream, size, kind):
        data = stream.read(size + 1)
        if len(data) != size:
            raise ApiError(409, "This image changed while it was being read. Try again.")
        return data, kind


def linked_file_info(path: Path) -> dict[str, Any]:
    # The executable bit is not meaningful on Windows; the extension allowlist still applies there.
    can_open = path.suffix.lower() in OPEN_FILES and (os.name == "nt" or not os.access(path, os.X_OK))
    return {**file_location(path), "can_open": can_open,
            "can_browse": path.suffix.lower() in HTML_FILES,
            "can_edit": path.suffix.lower() in EDITOR_FILES or path.name in ("Makefile", "Dockerfile"),
            "can_preview": can_open and sys.platform == "darwin" and path.suffix.lower() in PREVIEW_FILES}


def check_pdf(stream: BinaryIO, size: int, **extra: Any) -> None:
    if size > PDF_MAX:
        raise ApiError(413, "PDF preview is limited to 30 MB. Use Download or Open in app.", **extra)
    if stream.read(5) != b"%PDF-":
        raise ApiError(415, "This file does not look like a PDF.", **extra)


def file_preview(path: Path) -> dict[str, Any]:
    """Only data; executable documents are served separately by HTMLPreviews."""
    info = linked_file_info(path)
    suffix = path.suffix.lower()
    image = suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp"}
    if suffix in {".docx", ".xlsx", ".pptx", ".odt", ".ods", ".odp", ".zip"}:
        raise ApiError(415, "This document type has no inline preview. "
                       "Download it or open it with an app instead.", file=info)
    if suffix == ".pdf":
        try:
            with open_regular_file(path) as (stream, size):
                check_pdf(stream, size, file=info)
        except (OSError, RuntimeError):
            raise ApiError(404, "This file could not be found or read.") from None
        return {**info, "kind": "pdf", "size": size}
    limit = IMAGE_MAX if image else TEXT_PREVIEW_MAX
    try:
        with open_regular_file(path) as (stream, size):
            if size > limit:
                raise ApiError(413, f"This file is too large to preview (limit {limit // 1_000_000} MB). "
                               "Download it or open it with an app instead.", file=info)
            if image:
                return {**info, "kind": "image", "size": size}
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ApiError(413, "This file grew beyond the preview limit. Download it instead.", file=info)
        text = workbench.decode_preview_text(data)
    except ValueError:
        raise ApiError(415, "Preview supports UTF-8 and UTF-16 text with a byte order mark. "
                       "Download it or open it with an app instead.", file=info) from None
    except (OSError, RuntimeError):
        raise ApiError(404, "This file could not be found or read.") from None
    if suffix in (".csv", ".tsv"):
        try:
            return {**info, "kind": "csv", "size": len(data), **workbench.csv_preview(text, suffix)}
        except csv.Error:
            raise ApiError(415, "The CSV could not be parsed.", file=info) from None
    return {**info, "kind": "html" if info["can_browse"] else "text", "size": len(data), "text": text}


def linked_file_action(path: Path, action: str, *, browser_url: str = "", editor: str = "code",
                       cwd: Path | None = None) -> None:
    info = linked_file_info(path)
    if action not in ("open", "preview", "browser", "editor"):
        raise ApiError(400, "Unknown file action.")
    if action == "open" and not info["can_open"]:
        raise ApiError(415, "This type of file is not opened automatically. Use Show in folder or Download instead.")
    if action == "preview" and not info["can_preview"]:
        raise ApiError(415, "Preview is available for PDFs and images on macOS.")
    if action == "browser" and (not info["can_browse"] or not browser_url):
        raise ApiError(415, "Open in browser is available for HTML pages.")
    if action == "editor" and (not info["can_edit"] or editor not in ("code", "cursor", "windsurf", "zed")):
        raise ApiError(415, "Choose a supported editor and a text or code file.")
    run_file_command(path, action, browser_url=browser_url, editor=editor, cwd=cwd)


def run_file_command(path: Path, action: str, *, browser_url: str = "", editor: str = "code",
                     cwd: Path | None = None) -> None:
    target = browser_url if action == "browser" else str(path)
    if action == "editor":
        apps = {"code": "Visual Studio Code", "cursor": "Cursor", "windsurf": "Windsurf", "zed": "Zed"}
        if sys.platform == "win32":
            try:
                args = workbench.windows_editor_command(editor, path, cwd=cwd)
            except workbench.WorkbenchError as exc:
                raise ApiError(exc.status, str(exc)) from None
        else:
            # GUI installations on macOS need not install the optional shell command.
            try:
                args = (["/usr/bin/open", "-a", apps[editor], str(path)] if sys.platform == "darwin"
                        else [host.resolve_program(editor, cwd), str(path)])
            except OSError:
                raise ApiError(409, f"Could not find {apps[editor]}. Check that it is installed and on PATH.") from None
    elif sys.platform == "darwin":
        args = ["/usr/bin/open", *({"reveal": ["-R"], "preview": ["-a", "Preview"]}.get(action, [])), target]
    elif sys.platform == "win32":
        # One command line, as Explorer reads it: after "/select, " with a space it opens Documents instead.
        explorer = str(Path(os.environ.get("SystemRoot") or r"C:\Windows") / "explorer.exe")
        args = f'"{explorer}" /select,"{path}"' 
    else:
        args = ["xdg-open", str(path.parent) if action == "reveal" else target]
    try:
        if sys.platform == "win32" and action in ("open", "browser"):
            os.startfile(target)
            return
        # Paths are absolute, separate argv entries: spaces, quotes and shell syntax are just filename characters.
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=10)
        # explorer.exe exits with 1 even when it opened and selected the file; only other openers' status means failure.
        if result.returncode and not (sys.platform == "win32" and action == "reveal"):
            raise ApiError(409, "The system could not open this file. Check that a suitable application is installed.")
    except (OSError, subprocess.TimeoutExpired):
        raise ApiError(409, "The system could not open this file. Use Download or Copy path instead.") from None


class _MentionIndex:
    def __init__(self, cwd: Path, project: Path | None = None) -> None:
        self.cwd = cwd
        self.project = project
        self._lock = threading.Lock()
        self._roots: list[Path] = []
        self._cached: tuple[float, PathMatches] | None = None

    def _entries(self) -> PathMatches:
        # Overlapping keystrokes in this folder can share a scan without holding up other folders.
        roots = session.file_search_roots(self.cwd, self.project)
        with self._lock:
            if self._cached is not None and roots == self._roots and time.monotonic() < self._cached[0]:
                return self._cached[1]
            names: dict[Path, tuple[str, str]] = {}
            for root in roots:
                prefix = "" if root == self.cwd else root.name + "/"
                for name in self._scan() if root == self.cwd else self._scan_in(root):
                    name = name.replace(os.sep, "/")
                    shown = name if root == self.cwd else (root / name).as_posix()
                    names.setdefault(root / name, (shown, prefix + name))
            entries = PathMatches(names.values())
            self._roots = roots
            self._cached = time.monotonic() + FILES_TTL, entries
            return entries

    def _scan(self) -> list[str]:
        return self._scan_in(self.cwd)

    @staticmethod
    def _scan_in(root: Path) -> list[str]:
        files = git_files(root, FILES_MAX, timeout=10)
        if files is not None:
            return files
        names: list[str] = []
        for dirpath, dirs, found in os.walk(root):
            dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
            relative = os.path.relpath(dirpath, root)
            for name in found[:FILES_MAX - len(names)]:
                names.append(name if relative == "." else os.path.join(relative, name))
            if len(names) >= FILES_MAX:
                break
        return names

    def matches(self, q: str) -> list[str]:
        return self._entries().matches(q)


def project_names(paths: list[str], aliases: dict[str, str]) -> dict[str, str]:
    """Prefer a saved name, otherwise show just enough parent folders to distinguish the projects."""
    # Count even the renamed folders so editing one label doesn't change any of the others.
    parts = {p: Path(p).parts for p in paths}
    counts = Counter(folders[i:] for folders in parts.values() for i in range(len(folders)))
    names = {}
    for path, folders in parts.items():
        if aliases.get(path):
            names[path] = aliases[path]
            continue
        size = 1
        while size < len(folders) and counts[folders[-size:]] > 1:
            size += 1
        names[path] = Path(*folders[-size:]).as_posix()
    return names


def project_matches(name: str, path: str | None, needle: str) -> bool:
    return needle in name.casefold() or (path is not None and needle in Path(path).name.casefold())


def open_settings_file() -> None:
    path = session.settings_path()
    # Open even malformed settings for repair. Exclusive creation never overwrites a concurrent save.
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write("{}\n")
    except FileExistsError:
        pass
    except OSError:
        raise ApiError(409, "Could not create config.json. Check the settings folder permissions.") from None
    if not path.is_file():
        raise ApiError(409, "The settings path is not a regular file.")
    linked_file_action(path.resolve(), "open")


def _interactive(s: dict[str, Any]) -> bool:
    return bool(s.get("interactive"))


class Hub:
    """What one server process holds: the token, the folder it was started in, and the sessions it has open."""

    def __init__(self, cwd: Path) -> None:
        self.cwd = cwd.resolve()
        self.token = secrets.token_urlsafe(24)
        self.tickets: dict[str, tuple[str, float]] = {}
        self.controllers: OrderedDict[str, Controller] = OrderedDict()
        self.sidebar_index = session.SidebarIndex()
        self.search_index = session_search.Index(lambda: self.listed_sessions(_interactive))
        self.lock = threading.Lock()
        self._requests = threading.local()
        self._leases: Counter[Controller] = Counter()
        self._sequence = count()
        self._watch_stop = threading.Event()
        self._mentions = lru_cache(maxsize=4)(_MentionIndex)
        self._git_roots: dict[Path, tuple[float, Path | None, bool, bool]] = {}
        self._git_roots_lock = threading.Lock()
        self._signin_lock = threading.Lock()
        self.signin: dict[str, Any] = {}             # the ChatGPT sign-in under way, if any: its address, how it ended
        self.build = ""                              # set by a background server (daemon.py), for its client
        self.active = time.time()                    # the last request: a background server ends once idle
        self.workbench = workbench.Workbench(self)
        self.supervisor = supervisor.Supervisor(self)
        self.studio = studio.Studio(self)
        self.html_previews = HTMLPreviews()
        self.on_shutdown: Any = None                 # a background server: how /api/shutdown stops it

    def issue_ticket(self, scope: str, held: str = "") -> str:
        """A value for one GET scope, so an image/PDF/EventSource URL does not have to carry the session token.

        *held* is the ticket the page already has for this scope. While it is still good it is given more time
        rather than replaced, so the URLs the page built with it (an image not loaded yet, the event stream when it
        reconnects) stay good for as long as the page is open, and run out once it stops asking."""
        with self.lock:
            now = time.time()
            self.tickets = {value: item for value, item in self.tickets.items() if item[1] > now}
            ticket = held if held and self.tickets.get(held, ("", 0.0))[0] == scope else secrets.token_urlsafe(24)
            self.tickets[ticket] = (scope, now + TICKET_TTL_S)
        return ticket

    def ticket_allows(self, ticket: str, path: str) -> bool:
        with self.lock:
            item = self.tickets.get(ticket)
            if not item or item[1] <= time.time():
                self.tickets.pop(ticket, None)
                return False
            scope = item[0]
        if scope == "/api/workbench/bootstrap.js":
            return path == scope
        if scope.startswith("/api/sessions/") and scope.endswith("/") and path.startswith(scope):
            # A ticket that ends up in a copied image URL must not read the whole session.
            return path[len(scope):].split("/", 1)[0] in TICKET_ROUTES
        return False

    def busy(self) -> bool:
        with self.lock:
            return any(c.busy for c in self.controllers.values())

    def has_active_work(self) -> bool:
        return (self.busy() or self.snapshots_running() or self.supervisor.working()
                or self.studio.working() or self.workbench.terminals_running())

    def snapshots_running(self) -> bool:
        return any(c._last_snap is not None and not c._last_snap.is_set()
                   for c in self.loaded_controllers())

    def wait_snapshots(self, timeout: float | None = None) -> None:
        """Wait for text replies whose checkpoints are still finishing, e.g. before the server process ends."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for c in self.loaded_controllers():
            snap = c._last_snap
            if snap is None:
                continue
            wait = None if deadline is None else max(0.0, deadline - time.monotonic())
            snap.wait(wait)

    def idle_for(self) -> float:
        """How long nothing has run and no page has been open (0 while either)."""
        with self.lock:
            watched = any(c.listeners for c in self.controllers.values())
        if watched or self.has_active_work():
            self.active = time.time()
            return 0.0
        return time.time() - self.active

    def folder(self, raw: Any) -> Path:
        path = Path(str(raw)).expanduser() if raw else self.cwd
        if not path.exists():
            raise ApiError(400, f"{path} does not exist.")
        if not path.is_dir():
            raise ApiError(400, f"{path} is not a folder.")
        return path.resolve()

    def location(self, data: dict[str, Any]) -> Path | None:
        """An explicit No project selection is different from omitting cwd (the server's launch folder)."""
        if data.get("no_project") in (True, "1") or ("project" in data and data["project"] is None):
            return None
        return self.folder(data.get("cwd"))

    def file_search_location(self, data: dict[str, Any]) -> tuple[Path | None, Path | None]:
        """A worktree searches its own files but shares the extra folders selected for its project."""
        sid = data.get("session")
        if sid:
            c = self.controller(str(sid))
            project = session.project_path(session.info(c.dir))
            return c.cwd, Path(project) if project else None
        cwd = self.location(data)
        return cwd, cwd

    @contextlib.contextmanager
    def request(self) -> Iterator[None]:
        """Keep controllers available until the request, including any live event stream, is done with them."""
        held: set[Controller] = set()
        self._requests.controllers = held
        try:
            yield
        finally:
            del self._requests.controllers
            if held:
                with self.lock:
                    for controller in held:
                        self._leases[controller] -= 1
                        if not self._leases[controller]:
                            del self._leases[controller]
                    self._trim_controllers()

    def _trim_controllers(self, keep: Controller | None = None) -> None:
        if len(self.controllers) <= CONTROLLER_CACHE_MAX:
            return
        for sid, controller in list(self.controllers.items()):
            if controller is not keep and not self._leases[controller] and controller.evictable():
                controller.closed = True
                del self.controllers[sid]
                if len(self.controllers) <= CONTROLLER_CACHE_MAX:
                    break

    def loaded_controllers(self) -> list[Controller]:
        with self.lock:
            return list(self.controllers.values())

    def watch_sessions(self) -> None:
        while not self._watch_stop.wait(WATCH_EVERY_S):
            with self.lock:
                self._trim_controllers()
                watched = [c for c in self.controllers.values() if c.listeners]
            for controller in watched:
                controller.refresh()

    def controller(self, sid: str) -> Controller:
        if (not sid or sid == ".." or Path(sid).name != sid or "\0" in sid
                or (os.name == "nt" and (":" in sid or sid.endswith((" ", "."))))):
            raise ApiError(404, "No such session.")
        with self.lock:
            controller = self.controllers.get(sid)
            if controller is None:
                d = session.sessions_dir() / sid
                if not (d / "session.json").is_file():
                    raise ApiError(404, "No such session.")
                controller = self.controllers[sid] = Controller(d, Path(session.info(d).get("cwd") or self.cwd),
                                                                  sequence=self._sequence, user_input=True)
            self.controllers.move_to_end(sid)
            held = getattr(self._requests, "controllers", None)
            if held is not None and controller not in held:
                held.add(controller)
                self._leases[controller] += 1
            self._trim_controllers(keep=controller)
        controller.refresh()
        return controller

    def listed_sessions(self, include: Callable[[dict[str, Any]], bool] | None = None) -> list[dict[str, Any]]:
        # Activity and usage need all runs and their metadata. Sidebar lists need only matching summaries.
        found = self.sidebar_index.read(include) if include else session.all_sessions()
        if include:                         # the shared sidebar index is in folder order, not newest first
            found = sorted(found, key=lambda s: s["asked"], reverse=True)
        known = {s["id"] for s in found}
        with self.lock:                     # a first message being set up (snapshot, files) is not on disk yet
            starting = [c for c in self.controllers.values() if c.busy and c.dir.name not in known]
        if not starting:
            return found
        found = found.copy()
        for c in starting:
            s = session.info(c.dir, include=include)
            if s:
                found.append({**s, "asked": c.asked_at or s["asked"]})
        found.sort(key=lambda s: s["asked"], reverse=True)
        return found

    def git_root(self, folder: Path) -> Path | None:
        """The repository root of *folder*, cached briefly: every sidebar poll asks, and git is a process to start."""
        marker = (folder / ".git").exists()
        now = time.monotonic()
        with self._git_roots_lock:
            cached = self._git_roots.get(folder)
        if cached and cached[0] > now and cached[2] == marker:
            root = cached[1]
            if root is None or cached[3] == (root / ".git").exists():
                return root
        root = session.git_root(folder)
        root_marker = root is not None and (root / ".git").exists()
        with self._git_roots_lock:
            if len(self._git_roots) > 256:
                self._git_roots.clear()
            self._git_roots[folder] = (now + GIT_ROOT_TTL_S, root, marker, root_marker)
        return root

    def projects(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = (),
                 found: list[dict[str, Any]] | None = None,
                 settings: dict[str, Any] | None = None, *, sessions: bool = True) -> list[dict[str, Any]]:
        """The sidebar's projects, each a folder with its sessions: every folder an interactive session was started
        in and every folder added by hand, less the ones taken off the list. *cwd*, the folder being looked at, is
        always there. Folders with sessions come first, the one written to last at the top (a session that is working
        does not move it), then folders without a session yet. The first *limit* projects are listed, each with its
        first MAX_LISTED sessions, or all of them for a folder in *every* (the page asked for them); pinned sessions
        come first in their project, and archived ones are left out (search finds them)."""
        saved = (session.load_settings() if settings is None else settings).get("web_projects") or {}
        rows: dict[str, list[dict[str, Any]]] = {}
        if found is None:
            found = self.listed_sessions(lambda s: _interactive(s) and bool(session.project_path(s)))
        archived: dict[str, int] = {}
        for s in found:
            folder = session.project_path(s)
            if s.get("interactive") and folder:          # a worktree's conversations are listed under its project
                if s.get("archived"):
                    archived[folder] = archived.get(folder, 0) + 1
                    rows.setdefault(folder, [])
                    continue
                rows.setdefault(folder, []).append(s)
        fresh = [p for p in dict.fromkeys(([str(cwd)] if cwd else []) + list(reversed(saved.get("added") or [])))
                 if p not in rows and Path(p).is_dir()]
        hidden = set(saved.get("hidden") or []) - {str(cwd)}
        every = set(every)
        shown = [p for p in list(rows) + fresh if p not in hidden]
        names = project_names(shown, saved.get("names") or {})
        projects = []
        for p in shown[:max(limit, 1)]:
            listed = rows.get(p, [])
            project = {"path": p, "name": names[p], "missing": not Path(p).is_dir(),
                       "count": len(listed), "archived": archived.get(p, 0)}
            if sessions:
                listed.sort(key=lambda s: not s.get("pinned"))  # stable: pinned first, each part newest first
                page = listed if p in every else listed[:MAX_LISTED]
                project["sessions"] = [self.row(s, names) for s in page]
            projects.append(project)
        return projects

    def row(self, s: dict[str, Any], names: dict[str, str] | None = None) -> dict[str, Any]:
        """A session as the sidebar lists it."""
        c = self.controllers.get(s["id"])
        folder = session.project_path(s)
        project = names.get(folder) if names and folder else None
        return {"id": s["id"], "title": s.get("title") or "", "updated": s["updated"], "asked": s["asked"],
                "project": project or (Path(folder).name if folder else "No project"),
                "branch": (s.get("worktree") or {}).get("branch") or "",
                "calls": s.get("turns", 0), "busy": bool(c and (c.busy or c.elsewhere)),
                "question_count": sum(len(q["questions"]) for q in c.questions.snapshot()) if c else 0,
                "pinned": bool(s.get("pinned")), "archived": bool(s.get("archived"))}

    def flag(self, sid: str, name: str, on: bool) -> None:
        """Pin a session to the top of its project, or archive it out of the list (search still finds it). Kept in
        its session.json, as its title is."""
        c = self.controller(sid)
        session.update_session_json(c.dir, **{name: True if on else None})
        c.emit({"type": "flags", "state": c.state()})       # the other tabs

    def search(self, q: str, limit: int = 40, *,
               snapshot: session_search.Snapshot | None = None,
               names: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """Newest first, including archived sessions. Only show an excerpt for body-only matches."""
        needle = q.strip().lower()
        if not needle:
            return []
        found, lines = snapshot if snapshot is not None else self.search_index.lookup(needle, limit)
        # Hidden projects are absent from the project list, but their conversations are still searchable.
        aliases = (session.load_settings().get("web_projects") or {}).get("names") or {}
        names = {**aliases, **(names or {})}
        project_query = q.strip().casefold()
        hits = []
        for s in found:
            folder = session.project_path(s)
            project = names.get(folder) or (Path(folder).name if folder else "No project")
            line = ""
            if needle not in (s.get("title") or "").lower() and not project_matches(project, folder, project_query):
                line = lines.get(s["id"], "")
                if not line:
                    continue
            hits.append({**self.row(s, names), "line": line})
            if len(hits) >= limit:
                break
        return hits

    def list_project(self, raw: Any, listed: bool) -> str:
        """Put a folder on the sidebar's list of projects, or take it off. Its sessions are not touched."""
        path = str(self.folder(raw)) if listed else str(raw or "")
        if not path:
            raise ApiError(400, "Which folder?")
        with session.edit_settings() as settings:
            saved = settings.setdefault("web_projects", {})
            for key in ("added", "hidden"):
                saved[key] = [p for p in saved.get(key) or [] if p != path]
            saved["added" if listed else "hidden"].append(path)
        return path

    def rename_project(self, raw: Any, name: Any) -> None:
        """Only the sidebar settings change: a project's identity is still its folder."""
        if not isinstance(raw, str) or not raw.strip() or not isinstance(name, str):
            raise ApiError(400, "Provide a project path and name.")
        path = str(self.folder(raw))
        name = name.strip()
        with session.edit_settings() as settings:
            names = settings.setdefault("web_projects", {}).setdefault("names", {})
            if name:
                names[path] = name
            else:
                names.pop(path, None)

    def search_results(self, q: str, cwd: Path | None, snapshot: session_search.Snapshot) -> dict[str, Any]:
        needle = q.strip().casefold()
        if not needle:
            return {"hits": [], "projects": []}
        projects = self.projects(cwd, limit=10**6, found=snapshot[0], sessions=False)
        names = {p["path"]: p["name"] for p in projects}
        matches = [{"path": p["path"], "name": p["name"], "count": p["count"]}
                   for p in projects if not p["missing"] and project_matches(p["name"], p["path"], needle)]
        return {"hits": self.search(q, snapshot=snapshot, names=names), "projects": matches[:10]}

    def sidebar(self, query: dict[str, str]) -> dict[str, Any]:
        """Page one list independently of the polled overview. Filter before slicing, even for older titles."""
        kind = query.get("kind")
        needle = query.get("q", "").strip().casefold()
        if kind == "projects":
            rows = self.projects(self.location(query), limit=10**6, sessions=False)
            matches = [r for r in rows if project_matches(r["name"], r["path"], needle)] if needle else rows
        elif kind == "conversations" or (kind == "sessions" and query.get("path")):
            project = query["path"] if kind == "sessions" else None
            rows = self.listed_sessions(
                lambda s: _interactive(s) and not s.get("archived") and session.project_path(s) == project)
            rows.sort(key=lambda s: not s.get("pinned"))
            matches = [r for r in rows if needle in r["title"].casefold()] if needle else rows
        else:
            raise ApiError(400, "Choose a sidebar list.")
        offset = int(query["offset"]) if query.get("offset", "").isdecimal() else 0
        pages = int(query["pages"]) if query.get("pages", "").isdecimal() else 1
        page = matches[offset:offset + max(pages, 1) * MAX_LISTED]
        if kind != "projects":
            page = [self.row(s) for s in page]
        return {"rows": page, "total": len(rows), "matches": len(matches)}

    def overview(self, cwd: Path | None, limit: int = MAX_LISTED, every: Any = ()) -> dict[str, Any]:
        found = self.listed_sessions(_interactive)
        settings = session.load_settings()
        projects = self.projects(cwd, limit=10**6, every=every, found=found, settings=settings)
        names = {p["path"]: p["name"] for p in projects}
        loose = [s for s in found if s.get("interactive") and session.project_path(s) is None]
        archived = sum(bool(s.get("archived")) for s in loose)
        loose = sorted((s for s in loose if not s.get("archived")), key=lambda s: not s.get("pinned"))
        no_project = {"path": None, "name": "No project", "missing": False,
                      "sessions": [self.row(s) for s in (loose if None in every else loose[:MAX_LISTED])],
                      "count": len(loose), "archived": archived}
        # every pinned conversation, from any project or none, also above both lists: newest first, as found is
        pinned = [self.row(s, names) for s in found
                  if s.get("interactive") and s.get("pinned") and not s.get("archived")
                  and (session.project_path(s) is None or session.project_path(s) in names)]
        total, projects = len(projects), projects[:max(limit, 1)]
        rows = next((p["sessions"] for p in projects if p["path"] == str(cwd)), []) if cwd else no_project["sessions"]
        profiles = settings.get("connections")
        # An open conversation can still use a different connection from the new-session default.
        connection_names = ({cid: p["name"] for cid, p in profiles.items()
                             if isinstance(p, dict) and isinstance(p.get("name"), str)}
                            if isinstance(profiles, dict) else {})
        fresh = session.new_config(cwd or self.cwd, interactive=True, settings=settings)
        folder = cwd.resolve() if cwd else None
        git_root = self.git_root(folder) if folder else None
        project = str(git_root or folder) if folder else None
        return {"version": __version__, "message_modes": ["steer", "queue"],
                "cwd": str(cwd) if cwd else None, "no_project": no_project,
                "home": str(Path.home()), "sessions": rows,
                "image_input_max": attachments.INPUT_MAX, "image_max_bytes": attachments.budget(fresh),
                "model": fresh.get("model"), "reasoning_effort": fresh.get("reasoning_effort"),
                "models_scope": ui.models_scope(fresh), "service": ui.service_text(fresh),
                "connection": fresh.get("connection_id") or "current",
                "connection_names": connection_names,
                "projects": projects, "projects_total": total, "pinned": pinned,
                "project_name": names.get(str(cwd)),
                "sidebar_limits": sidebar_limits(settings.get("web_sidebar_limits")),
                "trust": session.project_trust(settings, project) if project else None, "project": project,
                "efforts": session.model_efforts(fresh), "default_efforts": list(ui.EFFORTS),
                "theme": settings.get("web_theme") or "dark",
                # not set, the page shows thoughts as text (the terminal, short of room, shows their titles); the
                # work of a turn is folded into one line either way
                "show_thinking": settings.get("show_thinking") or "full",
                "ready": self.ready(settings), "git": git_root is not None}

    def ready(self, settings: dict[str, Any]) -> bool:
        """Whether a new session would have something to sign its requests with."""
        cfg = {k: settings.get(k) for k in ("provider", "api_base", "api_key_env", "auth")}
        if settings.get("gateway"):
            return True
        if settings.get("active_connection"):
            from freehand import connections
            return connections.credential(settings)["ready"]
        return session.credentials_problem({k: v for k, v in cfg.items() if v is not None}) is None

    def credentials(self) -> list[dict[str, Any]]:
        """Every credential Freehand could use; never the credentials themselves."""
        store = auth.Store()
        acct = store.active() or {}
        signed_in = bool(acct.get("refresh_token"))
        rows = [{"id": "chatgpt", "label": "ChatGPT", "present": signed_in, "source": "sign-in" if signed_in else "",
                 "detail": str(acct.get("email") or acct.get("plan") or "") if signed_in else "", "primary": True}]
        rows[0]["name"] = "ChatGPT"
        from freehand.runtime import copilot
        ready = copilot.ready()
        rows.append({"id": "copilot", "name": "GitHub Copilot", "label": "GitHub Copilot",
                     "present": ready, "source": "sign-in" if ready else "",
                     "detail": copilot.cached_status().get("login", ""), "provider": providers.COPILOT,
                     "primary": True})
        saved = store.api_keys()
        for name, (label, prov, env) in KEYS.items():
            source = "environment" if os.environ.get(env) else "saved" if saved.get(env) else ""
            rows.append({"id": name, "label": label, "name": session.SERVICES[name]["label"], "present": bool(source),
                         "source": source, "detail": env, "provider": prov,
                         "primary": name in ("openai", "anthropic")})
        google = auth.google_problem() is None                  # Vertex AI: the Google Cloud sign-in, no key
        for name, spec in session.SERVICES.items():
            if spec.get("auth") == "google":
                rows.append({"id": name, "label": spec["label"], "name": spec["label"], "present": google,
                             "source": "sign-in" if google else "", "detail": "Google Cloud sign-in",
                             "provider": spec["provider"], "primary": False})
        return rows

    @staticmethod
    def current_service(s: dict[str, Any]) -> str | None:
        """Which row of credentials() new sessions use: None for a gateway or an endpoint of the person's own."""
        if s.get("gateway"):
            return None
        name = str(s.get("provider") or providers.RESPONSES)
        try:
            own = providers.get(name).api_base.rstrip("/")
        except Exception:                       # a provider this version does not know: not one of the rows
            return None
        base = str(s.get("api_base") or own).rstrip("/")
        if name == providers.COPILOT:
            return "copilot"
        if name == providers.RESPONSES and base == own:
            return "chatgpt" if plan_signs(s) else "openai"
        return session.service_of(name, base)

    def settings(self, cwd: Path | None) -> dict[str, Any]:
        """What the settings panel shows: credentials, the defaults of new sessions, MCP servers, skills."""
        from freehand import connections
        s = session.load_settings()
        user = session.user_file()
        return {"credentials": self.credentials(),
                "signin": {k: self.signin.get(k) for k in ("url", "error", "done", "code", "service")},
                "provider": s.get("provider") or providers.RESPONSES,
                "model": session.new_config(cwd or self.cwd, interactive=True).get("model"),
                "current": self.current_service(s),
                "gateway": bool(s.get("gateway")), "api_base": s.get("api_base"),
                "connection_name": (s.get("connections", {}).get(s.get("active_connection")) or {}).get("name"),
                "connection_credential": connections.credential(s),
                "values": {k: s.get(k) for k in SETTINGS},
                "mcp": [{"name": n, "target": mcp.describe(spec), "kind": "url" if spec.get("url") else "command"}
                        for n, spec in mcp.servers(s).items()],
                "mcp_builtin": builtin_catalog.mcp_catalog_view(mcp.servers(s)),
                "skills": session.skills(cwd or auth.home(), project=cwd is not None and session.trust(cwd) is True),
                "instructions": str(user) if user else None, "home": str(auth.home()), "version": __version__,
                "paths": {"config": str(session.settings_path()), "sessions": str(session.sessions_dir())}}

    def save_key(self, service: str, key: str, make_default: bool = False) -> None:
        """An API key typed into the page: kept in auth.json like `freehand login <service>` keeps it. The only
        credential there is (or when *make_default* is set) becomes what new sessions use."""
        if service not in KEYS or not key.strip():
            raise ApiError(400, "No key was given.")
        _, provider, env = KEYS[service]
        store = auth.Store()
        from freehand.runtime import copilot
        others = store.has_login() or copilot.ready() or any(providers.api_key(v[2]) for v in KEYS.values())
        preset = self.preset(service) if make_default or not others else None
        store.set_api_key(env, key.strip())
        if preset is not None:
            session.set_default_provider(provider, preset)

    def use_service(self, service: str) -> None:
        """Make an already-configured built-in service (or chatgpt) the default for new sessions."""
        if service == "copilot":
            session.set_default_provider(providers.COPILOT)
            return
        if service == "chatgpt":
            session.set_default_provider(providers.RESPONSES, self.preset(service))
            return
        if service not in KEYS:
            raise ApiError(400, f"Unknown service {service!r}.")
        session.set_default_provider(KEYS[service][1], self.preset(service))

    @staticmethod
    def preset(service: str) -> dict[str, Any]:
        """The settings that pick *service* out of the others on its provider. The sign-in and an OpenAI key share
        one provider, and auth says which of the two signs (without it the sign-in always would)."""
        if service == "chatgpt":
            return {"auth": "auto"}
        if service == "openai":
            return {"auth": "api_key"}
        try:
            return session.service_settings(service)
        except ValueError as exc:            # an Azure resource's name: asked for where a connection is added
            raise ApiError(400, f"{exc} Add it in Settings → Models.") from None

    def sign_out(self, service: str) -> None:
        store = auth.Store()
        if service in KEYS:
            store.set_api_key(KEYS[service][2], None)
        elif service == "copilot":
            from freehand.runtime import copilot
            try:
                copilot.invoke("logout")
            except copilot.CopilotError as exc:
                raise ApiError(400, str(exc)) from None
        elif service == "chatgpt":
            auth.logout(store)
        elif service == "codex":
            from freehand import codex, limits
            codex.logout(store)
            limits.forget("chatgpt")
        else:
            raise ApiError(400, "There is no such credential.")

    def sign_in_copilot(self, allow_plaintext: bool = False) -> dict[str, Any]:
        from freehand.runtime import copilot
        if not copilot.available():
            raise ApiError(400, copilot.install_hint())
        if not allow_plaintext:
            # Nothing is started: the page asks first, so that no device code is issued for a sign-in that the
            # runtime, its keychain turned off, could then only keep in a file the person never agreed to.
            return {"service": "copilot", "consent": str(copilot.storage()), "url": None, "code": None,
                    "error": None, "done": False}
        state: dict[str, Any] = {"url": None, "code": None, "error": None, "done": False, "service": "copilot"}
        ready = threading.Event()

        def notify(message: dict) -> None:
            if message.get("login"):
                state.update(message["login"])
                ready.set()

        def run() -> None:
            try:
                result = copilot.invoke("login", notify=notify, timeout=600, data={"allow_plaintext": True})
                if not result.get("authenticated"):
                    raise copilot.CopilotError("GitHub Copilot sign-in was not completed.")
                state["done"] = True
            except copilot.CopilotError as exc:
                state["error"] = str(exc)
            except Exception:
                state["error"] = "Could not sign in with GitHub Copilot. Check the SDK installation and network."
            finally:
                ready.set()
        with self._signin_lock:
            if self.signin.get("service") == "copilot" and not (self.signin.get("done") or self.signin.get("error")):
                return dict(self.signin)
            self.signin = state
        threading.Thread(target=run, name="freehand-copilot-signin", daemon=True).start()
        ready.wait(1)
        return dict(state)

    def sign_in(self) -> dict[str, Any]:
        """Start the ChatGPT sign-in: the browser part happens at the address returned, and settings() says when
        it is done."""
        state: dict[str, Any] = {"url": None, "error": None, "done": False}
        ready = threading.Event()

        def opened(url: str) -> None:
            state["url"] = url
            ready.set()

        def run() -> None:
            try:
                auth.login(auth.Store(), open_browser=opened, notify=lambda text: None)
                state["done"] = True
            except Exception as exc:  # noqa: BLE001  (AuthError, a port in use, no network: all are told to the person)
                state["error"] = str(exc) or exc.__class__.__name__
            ready.set()

        self.signin = state
        threading.Thread(target=run, name="freehand-signin", daemon=True).start()
        ready.wait(20)
        return {k: state.get(k) for k in ("url", "error", "done", "code", "service")}

    def sign_in_codex(self) -> dict[str, Any]:
        """Start the Codex quota sign-in (browser OAuth, else device code); settings() reports its address and code."""
        from freehand import codex, limits
        state: dict[str, Any] = {"url": None, "code": None, "error": None, "done": False, "service": "codex"}
        ready, stop = threading.Event(), threading.Event()

        def notify(message: dict) -> None:
            state.update({k: message.get(k) for k in ("url", "code")})
            ready.set()

        def run() -> None:
            try:
                codex.sign_in(auth.Store(), notify=notify, stop=stop)
                limits.forget("chatgpt")
                state["done"] = True
            except Exception as exc:  # noqa: BLE001  (a refused code, no network: all are told to the person)
                state["error"] = str(exc) or exc.__class__.__name__
            finally:
                ready.set()

        with self._signin_lock:
            if self.signin.get("service") == "codex" and not (self.signin.get("done") or self.signin.get("error")):
                return dict(self.signin)
            self.signin = state
        threading.Thread(target=run, name="freehand-codex-signin", daemon=True).start()
        ready.wait(20)
        return {k: state.get(k) for k in ("url", "error", "done", "code", "service")}

    def remove(self, sid: str) -> None:
        """Take a session out of the list. Its directory is moved to trash/ under Freehand's home, not deleted."""
        with self.workbench.lock:
            self._remove(sid)

    def _remove(self, sid: str) -> None:
        c = self.controller(sid)
        owned = [t for t in list(self.workbench.terminals.values()) if t.owner == sid]
        if any(t.process.poll() is None for t in owned):
            raise ApiError(409, "Close this conversation's integrated terminals before deleting it.")
        with c.lock:
            c.idle()
            if c.shell_proc is not None:
                raise ApiError(409, "Wait for the session's commands and snapshots to finish.")
            snap = c._last_snap
        if snap is not None:
            # A completed text reply can still be writing its checkpoint to the directory about to move; the
            # snapshot callback takes c.lock to record the reply, so wait without holding it.
            snap.wait()
        with c.lock:
            c.idle()
            if c.shell_proc is not None or (c._last_snap is not None and not c._last_snap.is_set()):
                raise ApiError(409, "Wait for the session's commands and snapshots to finish.")
            try:
                # another process may still be finishing a checkpoint
                session.trash(c.dir)
            except (OSError, RuntimeError) as exc:
                raise ApiError(409, f"Could not move this session to trash: {exc}") from None
            c.closed = True
        with self.lock:
            self.controllers.pop(sid, None)
        c.emit({"type": "deleted"})
        c.suggestions.cancel()
        for terminal in owned:
            terminal.close()
            self.workbench.terminals.pop(terminal.id, None)

    def files(self, cwd: Path, q: str, project: Path | None = None) -> list[str]:
        """Paths matching what was typed after an @, best first: git's own list where there is one."""
        with self.lock:
            index = self._mentions(cwd, project)
        return index.matches(q)

    def commands(self, cwd: Path | None, c: Controller | None) -> list[dict[str, str]]:
        """The slash commands that are messages (usercommands.py), for the page's `/` menu: the project's own only
        where the session (or, before there is one, the folder) is trusted, as for its skills."""
        project = (c.agent.cfg.get("project_instructions", True) is not False if c
                   else cwd is not None and session.trust(cwd) is True)
        return [{k: cmd[k] for k in ("name", "description", "kind")}
                for cmd in usercommands.available(c.cwd if c else cwd or auth.home(), project, PAGE_COMMANDS)]

    def expand(self, c: Controller, text: str) -> str:
        """A message that starts with the name of a command (`/review this`): the text it stands for. Anything else
        is sent as it was written."""
        if not text.lstrip().startswith("/"):
            return text
        project = c.agent.cfg.get("project_instructions", True) is not False
        return usercommands.expand(c.cwd, text, project, PAGE_COMMANDS) or text

    def pictures(self, c: Controller, names: Any, limit: int) -> list[tuple[str, bytes]]:
        """Images kept with the session, by name, to send again (a message tried again or edited)."""
        found = []
        for raw in (names if isinstance(names, list) else [])[:limit]:
            name = str(raw)
            data, _ = read_image(picture_path(c.dir, name), Controller.IMAGE_FILE_MAX)
            found.append((name, data))
        return found

    def create(self, cwd: Path | None, worktree: Any = None) -> Controller:
        """A new session in *cwd*, started as the terminal interface starts one: whether the folder's AGENTS.md and
        skills are loaded follows whether it is trusted, and a folder nobody has decided about is asked about first
        (code "needs_trust")."""
        if self.workbench.config_problem():
            raise ApiError(409, "Fix the invalid configuration in Service health before starting a conversation.")
        session.sync_catalog_later()                 # a server stays up for days; a start is not often enough
        if cwd is not None and session.trust(cwd) is None:
            raise ApiError(409, "Do you trust the files in this folder?", "needs_trust",
                           project=session.project_key(cwd))
        if worktree and cwd is not None:              # a branch and folder of its own, then the session in it
            if not isinstance(worktree, dict):
                raise ApiError(400, "Invalid worktree.")
            from freehand import gitflow
            base = str(worktree.get("base") or "")
            target = gitflow.new_worktree(cwd, worktree.get("branch"), base)
            d = session.create(target, interactive=True, worktree={"project": cwd, "branch": worktree["branch"],
                                                                   "base": base}, web=True)
        else:
            d = session.create(cwd, interactive=True, web=True)
        if str(cwd) in ((session.load_settings().get("web_projects") or {}).get("hidden") or []):
            self.list_project(cwd, True)              # worked in again: it is a project of the sidebar again
        return self.controller(d.name)


def unexpected(exc: Exception) -> dict[str, Any]:
    """A failure nobody planned for, said as one: what to do first, and the technical detail kept apart for a bug
    report rather than shown as the message."""
    return {"error": "Something went wrong in Freehand's local service. Try again; if it happens again, Service "
                     "health in Settings has diagnostics to copy.",
            "detail": f"{exc.__class__.__name__}: {exc}"[:2000], "code": "error"}


class Handler(BaseHTTPRequestHandler):
    server_version = "freehand"
    protocol_version = "HTTP/1.1"
    hub: Hub

    def log_message(self, *args: Any) -> None:     # the terminal that started the server stays quiet
        pass

    # ---- who is asking -------------------------------------------------------------------------------------------- #
    def own_origin(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def own_host(self) -> bool:
        """The Host header must be this server's own, before any static file is served too (DNS rebinding)."""
        return f"http://{self.headers.get('Host', '')}" in self.own_origin()

    def allowed(self, changing: bool, query: dict[str, str] | None = None, path: str = "") -> bool:
        if not self.own_host():
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in self.own_origin():
            return False
        if changing and (self.headers.get("Content-Type") or "").split(";")[0].strip() != "application/json":
            return False                              # a plain form posted from another page cannot be JSON
        if not changing and query:
            ticket = str(query.get("ticket") or "")
            if ticket and self.hub.ticket_allows(ticket, path):
                return True                           # EventSource, images, PDF frames and downloads cannot set headers
        given = ""
        bearer = self.headers.get("Authorization") or ""
        if bearer.startswith("Bearer "):
            given = bearer[7:]
        return hmac.compare_digest(given.encode(), self.hub.token.encode())

    # ---- replies -------------------------------------------------------------------------------------------------- #
    def _drain_body(self) -> None:
        """Read a bounded amount of a body the answer did not consume, so the close is a FIN rather than a reset that
        can reach the client before the answer (Windows resets a connection closed with unread input). Bounded and
        time-limited: a refused request need not be honest."""
        if getattr(self, "_body_read", False):
            return
        try:
            left = min(int(self.headers.get("Content-Length", "0")), 64 * 1024)
            deadline = time.monotonic() + 0.25
            while left > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(left)
                if not chunk:
                    break
                left -= len(chunk)
        except (OSError, ValueError):
            pass  # Invalid length, timeout or peer already gone. This connection will not be reused.

    def reply_headers(self, status: int, length: int, content_type: str,
                      headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.close_connection:                     # so the browser opens another for what it sends next
            self.send_header("Connection", "close")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def reply(self, status: int, body: bytes, content_type: str, headers: dict[str, str] | None = None) -> None:
        self.reply_headers(status, len(body), content_type, headers)
        self.wfile.write(body)

    def reply_file(self, path: Path, *, pdf: bool = False) -> None:
        if pdf:
            if path.suffix.lower() != ".pdf":
                raise ApiError(415, "Not a PDF.")
            kind = "application/pdf"
            headers = {"Content-Disposition": "inline", "Content-Security-Policy": "sandbox; frame-ancestors 'self'"}
        else:
            kind = "application/octet-stream"
            headers = {
                "Content-Disposition": "attachment; filename=download; filename*=UTF-8''"
                                       + urllib.parse.quote(path.name, safe=""),
                "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
            }
        try:
            with open_regular_file(path) as (stream, size):
                if pdf:
                    check_pdf(stream, size)
                elif size > DOWNLOAD_MAX:
                    raise ApiError(413, "This file is too large to download here. Use Show in folder instead.")
                send_file(self, stream, size, lambda status, length, ranges:
                          self.reply_headers(status, length, kind, {**headers, **ranges}))
        except (OSError, RuntimeError):
            raise ApiError(404, "This file could not be found or read.") from None

    def reply_image(self, path: Path) -> None:
        with open_image(path, Controller.IMAGE_FILE_MAX) as (stream, size, kind):
            send_file(self, stream, size, lambda status, length, headers:
                      self.reply_headers(status, length, kind, headers))

    def reply_export(self, folder: Path, markdown: bool) -> None:
        ext = "md" if markdown else "html"
        chunks = session.markdown_lines(folder) if markdown else export.html_chunks(folder)
        title = session.info(folder).get("title") or ""
        title = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]+', "", title)
        title = re.sub(r"[\s.]+", "-", title).strip("-_")[:80]
        plain = re.sub(r"[^A-Za-z0-9_-]+", "", title).strip("-_") or folder.name
        wide = urllib.parse.quote(f"freehand-{title or folder.name}.{ext}", safe="")
        headers = {"Content-Disposition": f'attachment; filename="freehand-{plain}.{ext}"; '
                                          f"filename*=UTF-8''{wide}", "Content-Security-Policy": "sandbox"}
        content_type = "text/markdown; charset=utf-8" if markdown else "text/html; charset=utf-8"
        separator = b""
        between = b"\n" if markdown else b""
        # Stage large exports on disk to send an exact Content-Length without keeping the whole response in memory.
        with tempfile.SpooledTemporaryFile(max_size=1_000_000, mode="w+b") as stream:
            for chunk in chunks:
                stream.write(separator + chunk.encode("utf-8"))
                separator = between
            size = stream.tell()
            stream.seek(0)
            try:
                self.reply_headers(200, size, content_type, headers)
                shutil.copyfileobj(stream, self.wfile, length=CHUNK_SIZE)
            except OSError:
                self.close_connection = True

    def json(self, payload: Any, status: int = 200) -> None:
        self.reply(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def body(self) -> dict[str, Any]:
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        try:
            n = int(raw_len)
        except ValueError:
            raise ApiError(400, "Invalid Content-Length header.") from None
        if n < 0:
            raise ApiError(400, "Invalid Content-Length header.")
        if n > BODY_MAX:
            raise ApiError(413, "The request is too large.")
        try:
            raw = self.rfile.read(n)
            self._body_read = True
            data = json.loads(raw or b"{}")
        except ValueError:
            raise ApiError(400, "The request body is not JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "The request body must be a JSON object.")
        return data

    # ---- routes --------------------------------------------------------------------------------------------------- #
    def do_GET(self) -> None:
        self.hub.active = time.time()
        url = urllib.parse.urlsplit(self.path)
        query = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        if not self.own_host():
            self.reply(403, b"Not this server's host.\n", "text/plain; charset=utf-8")
            return
        if url.path.startswith("/api/model-icons/") and url.path.endswith(".svg"):
            body = modelicons.svg(url.path[len("/api/model-icons/"):-4])
            if body is None:
                self.reply(404, b"No such icon.\n", "text/plain; charset=utf-8")
                return
            # Public brand assets; still behind Host so a rebound name cannot read them.
            self.reply(200, body, "image/svg+xml", {"Cache-Control": "max-age=604800",
                                                    "Content-Security-Policy": "sandbox; default-src 'none'; "
                                                                               "style-src 'unsafe-inline'"})
            return
        if url.path.startswith("/plugin-assets/"):
            parts = [urllib.parse.unquote(part) for part in url.path.split("/") if part]
            found = plugins.asset(parts[1], "/".join(parts[2:])) if len(parts) >= 3 else None
            if found is None:
                self.reply(404, b"No such plugin asset.\n", "text/plain; charset=utf-8")
                return
            self.reply(200, found[0], found[1], {"Cache-Control": "no-cache"})
            return
        if url.path in STATIC:
            if url.path == "/" and "token" in query:
                ok = hmac.compare_digest(query["token"].encode(), self.hub.token.encode())
                if not ok:
                    self.reply(403, b"This link is not valid for the running server.\n", "text/plain; charset=utf-8")
                    return
            data, kind = STATIC[url.path]
            if url.path == "/":
                data = themed(data)
            self.reply(200, data, kind, {
                "Content-Security-Policy": "default-src 'self'; img-src 'self' data: blob:; "
                                           "frame-src 'self' blob: http://localhost:* http://127.0.0.1:*; "
                                           "frame-ancestors 'none'"})
            return
        if not self.allowed(changing=False, query=query, path=url.path):
            self.reply(403, b"Open Freehand with the address `freehand web` printed; this one carries no sign-in.\n",
                       "text/plain; charset=utf-8")
            return
        try:
            with self.hub.request():
                self.get(url.path, query)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except ApiError as exc:
            self.json(exc.payload, exc.status)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)

    def get(self, path: str, query: dict[str, str]) -> None:
        hub = self.hub
        parts = [p for p in path.split("/") if p]
        if parts == ["api", "ticket"]:
            scope = str(query.get("scope") or "")
            if not (scope == "/api/workbench/bootstrap.js"
                    or re.fullmatch(r"/api/sessions/[A-Za-z0-9_.-]+/", scope)):
                raise ApiError(400, "That scope cannot receive a ticket.")
            self.json({"ticket": hub.issue_ticket(scope, str(query.get("held") or "")), "expires_in": TICKET_TTL_S})
        elif parts == ["api", "workbench", "bootstrap.js"]:
            values = json.dumps(workbench.workbench_state.read(), ensure_ascii=True).replace("<", "\\u003c")
            scope = json.dumps(workbench.workbench_state.scope())
            script = f"window.freehandSavedState={values};window.freehandStorageScope={scope};"
            self.reply(200, script.encode(), "text/javascript; charset=utf-8")
        elif len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            self.json(hub.workbench.get(parts[2], query))
        elif parts == ["api", "supervisor", "state"]:
            self.json(hub.supervisor.snapshot(query.get("since")))
        elif parts == ["api", "studio", "state"]:
            self.json(hub.studio.snapshot(query.get("since")))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pdf":
            self.reply_file(linked_file(hub.controller(parts[2]), query.get("path", "")), pdf=True)
        elif parts == ["api", "ping"]:              # desktop heartbeat and build replacement safety
            self.json({"build": hub.build, "version": __version__, "sandbox": host.sandbox_image(),
                       "busy": hub.has_active_work(), "pid": os.getpid()})
        elif parts == ["api", "state"]:
            limit = int(query["projects"]) if str(query.get("projects") or "").isdigit() else MAX_LISTED
            every = [p for p in str(query.get("all") or "").split("\n") if p]
            if query.get("all_no_project") == "1":
                every.append(None)
            self.json(hub.overview(hub.location(query), limit, every))
        elif parts == ["api", "models"]:              # before there is a session: what one started here could use
            cid = query.get("connection")
            if cid:                                   # another saved connection's models, grouped in the picker
                cfg = connections.picker_config(cid, hub.location(query) or hub.cwd)
            else:
                cfg = session.new_config(hub.location(query) or hub.cwd, interactive=True)
            try:
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif parts == ["api", "sidebar"]:
            self.json(hub.sidebar(query))
        elif parts == ["api", "archived"]:            # a project's archived sessions, which the list leaves out
            project = None if query.get("no_project") == "1" else str(query.get("path") or "")
            archived = hub.listed_sessions(lambda s: _interactive(s) and bool(s.get("archived"))
                                           and session.project_path(s) == project)
            self.json({"hits": [hub.row(s) for s in archived]})
        elif parts == ["api", "commands"]:
            sid = str(query.get("session") or "")
            self.json({"commands": hub.commands(hub.location(query), hub.controller(sid) if sid else None)})
        elif len(parts) >= 4 and parts[:2] == ["api", "sessions"] and parts[3] == "cua-preview":
            meta_path, png_path = cua_preview_files(parts[2])
            enabled = session.read_settings().get("computer_preview") is not False
            if len(parts) == 5 and parts[4] == "frame":
                if not enabled or not png_path.is_file():
                    raise ApiError(404, "No preview frame.")
                try:
                    if png_path.stat().st_size > 30_000_000:
                        raise ApiError(413, "The preview frame is too large.")
                    self.reply(200, png_path.read_bytes(), "image/png")
                except OSError:
                    raise ApiError(404, "No preview frame.") from None
            elif len(parts) == 4:
                data: Any = None
                try:
                    data = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    pass
                age = time.time() - float(data.get("updated") or 0) if isinstance(data, dict) else 0.0
                active = (enabled and isinstance(data, dict) and data.get("active") is True
                          and 0 <= age <= CUA_PREVIEW_MAX_AGE_S)
                self.json({**data, "active": True, "enabled": True, "has_frame": png_path.is_file()}
                          if active else {"active": False, "enabled": enabled})
            else:
                raise ApiError(404, "Not found.")
        elif parts == ["api", "plugins"]:
            self.json(plugins.state(hub.location(query)))
        elif parts == ["api", "plugins", "storage"]:
            try:
                self.json(plugins.storage(str(query.get("id") or "")))
            except plugins.PluginError as exc:
                raise ApiError(400, str(exc)) from None
        elif parts == ["api", "settings"]:
            self.json(hub.settings(hub.location(query)))
        elif parts == ["api", "search"]:
            q = str(query.get("q") or "")[:200]

            def disconnected() -> bool:
                # A superseded fetch may already have gone away while the shared index was warming up.
                readable, _, _ = select.select([self.connection], [], [], 0)
                return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)

            snapshot = hub.search_index.lookup(q.strip().lower(), cancelled=disconnected) if q.strip() else ([], {})
            self.json(hub.search_results(q, hub.location(query), snapshot))
        elif parts == ["api", "files"]:
            cwd, project = hub.file_search_location(query)
            self.json({"files": hub.files(cwd, query.get("q", ""), project) if cwd else []})
        elif parts == ["api", "additional-directories"]:
            _, project = hub.file_search_location(query)
            self.json({"directories": [str(p) for p in session.additional_directories(project)] if project else []})
        elif len(parts) == 4 and parts[:2] == ["api", "mcp"] and parts[3] == "tools":
            spec = mcp.servers(session.load_settings()).get(parts[2])
            if spec is None:
                raise ApiError(404, "No such MCP server.")
            try:
                with mcp.open_client(parts[2], spec, timeout=30) as client:
                    tools = client.tools()
            except mcp.McpError as exc:
                raise ApiError(502, f"{parts[2]}: {exc}") from None
            self.json({"tools": [{"name": t["name"], "description": str(t.get("description") or "").strip()[:400]}
                                 for t in tools]})
        elif len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            c = hub.controller(parts[2])
            mode = query.get("history")
            before = query.get("before", "") if mode in ("recent", "sent") else ""
            if before or mode == "sent":
                if not re.fullmatch(r"[0-9]{1,12}:[0-9]{1,20}", before):
                    raise ApiError(400, "Invalid history cursor.")
                page = c.history_index.page(c.dir, before, sent_only=mode == "sent")
            else:
                page = c.opening_history(recent=mode == "recent")
            if page is None:
                raise ApiError(409, "Conversation changed. Reopen it to see earlier messages.", "history_changed")
            if before:
                self.json(page)
                return
            self.json({"state": c.state(), **page,
                       "asset_ticket": hub.issue_ticket(f"/api/sessions/{parts[2]}/"),
                       "asset_ticket_expires_in": TICKET_TTL_S})
        elif len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] in ("images", "queued-images"):
            self.reply_image(picture_path(hub.controller(parts[2]).dir, parts[4], queued=parts[3] == "queued-images"))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "file":
            self.reply_image(linked_file(hub.controller(parts[2]), query.get("path", "")))
        elif (len(parts) == 4 and parts[:2] == ["api", "sessions"]
              and parts[3] in ("file-info", "file-preview", "download")):
            path = linked_file(hub.controller(parts[2]), query.get("path", ""),
                               purpose="menu" if parts[3] == "file-info" else "access")
            if parts[3] == "file-info":
                self.json(linked_file_info(path))
            elif parts[3] == "file-preview":
                info = file_preview(path)
                if info["kind"] == "html":
                    info["preview_url"] = hub.html_previews.url(path)
                self.json(info)
            else:
                self.reply_file(path)
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "changes":
            c = hub.controller(parts[2])
            sha = re.compile(r"[0-9a-f]{7,64}")
            for name in ("commit", "to"):
                if query.get(name) and not sha.fullmatch(query[name]):
                    raise ApiError(400, "That is not a checkpoint.")
            self.json(c.changes(query.get("commit"), query.get("to")))
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "rewind-preview":
            c = hub.controller(parts[2])
            preview = c.rewind_preview(int(query.get("n", -1)))
            try:
                hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
            except (ControlError, workbench.WorkbenchError):
                preview = {"version": preview["version"], "files": [],
                           "off": "Another conversation is working in this folder. "
                           "Only the conversation will be undone."}
            self.json(preview)
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "context":
            self.json(hub.controller(parts[2]).context())
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "export":
            self.reply_export(hub.controller(parts[2]).dir, query.get("format") == "md")
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "models":
            c = hub.controller(parts[2])
            try:
                cfg = c.agent.cfg.copy()
                self.json(ui.models_reply(cfg))
            except Exception as exc:  # noqa: BLE001  (no key, no network, a service without a model list)
                code, message = connections.discovery_error(exc)
                raise ApiError(502, message, code="discovery_" + code) from None
        elif len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "events":
            raw_after = self.headers.get("Last-Event-ID") or query.get("after")
            after = int(raw_after) if raw_after and raw_after.isdigit() else None
            self.events(hub.controller(parts[2]), after=after)
        else:
            raise ApiError(404, "Not found.")

    def events(self, c: Controller, after: int | None = None) -> None:
        """Server-sent events: the session's state first, then any missed buffered events (Last-Event-ID), then live."""
        inbox: queue.Queue[dict[str, Any]] = queue.Queue()
        with c.lock:
            missed = c.replay_after(after) if after is not None else None
            c.listeners.append(inbox.put)
            c.questions.watch(inbox.put)
            # A disconnect during replay must resume from the last delivered event, including before the first.
            hello_seq = after if missed else c.seq
            latest_seq = c.seq
        try:
            pending: list[dict[str, Any]] = [
                {"type": "hello", "resumed": missed is not None, "seq": hello_seq, "latest": latest_seq},
                *(missed or []),
            ]
            if after is not None and missed is None:
                # Subscribe first: even if more than a buffer of events arrives while we read, none can escape.
                snapshot = c.opening_history(recent=True)
                if snapshot is None:
                    raise ApiError(409, "Conversation changed. Reopen it to see new messages.", "history_changed")
                hello_seq = snapshot["seq"]
                pending[0].update(snapshot=snapshot, seq=hello_seq)
                del snapshot  # don't keep a history page alive for the lifetime of the connection
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            pending[0]["state"] = c.state()
            while True:
                if pending:
                    event: dict[str, Any] | None = pending.pop(0)
                else:
                    try:
                        event = inbox.get(timeout=PING_S)
                        if "seq" in event and event["seq"] <= hello_seq:  # already included in the replacement snapshot
                            continue
                    except queue.Empty:
                        event = None
                if event:
                    eid = f"id: {event['seq']}\n" if "seq" in event else ""
                    data = f"{eid}data: {json.dumps(event, ensure_ascii=False)}\n\n"
                else:
                    data = ": ping\n\n"
                self.wfile.write(data.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            with c.lock:
                c.questions.unwatch(inbox.put)
                if inbox.put in c.listeners:
                    c.listeners.remove(inbox.put)

    def do_POST(self) -> None:
        self.hub.active = time.time()
        self._body_read = False
        if not self.allowed(changing=True):
            # the body is not read: the connection cannot carry another request, which would start inside it
            self.close_connection = True
            self.json({"error": "This request did not come from Freehand's own page.", "code": "forbidden"}, 403)
            self._drain_body()
            return
        try:
            with self.hub.request():
                self.json(self.post([p for p in urllib.parse.urlsplit(self.path).path.split("/") if p], self.body()))
        except ApiError as exc:
            if exc.status in (400, 413):              # perhaps refused before the body was read: as above
                self.close_connection = True
            self.json(exc.payload, exc.status)
        except workbench.WorkbenchError as exc:
            self.json({"error": str(exc), "code": exc.code}, exc.status)
        except session.StalePreview as exc:
            self.json({"error": str(exc), "code": "stale_preview"}, 409)
        except (ControlError, session.SettingsError) as exc:
            self.json({"error": str(exc), "code": "refused", "detail": getattr(exc, "detail", "")}, 409)
        except Exception as exc:  # noqa: BLE001
            self.json(unexpected(exc), 500)
        self._drain_body()

    def post(self, parts: list[str], data: dict[str, Any]) -> dict[str, Any]:
        hub = self.hub
        if parts == ["api", "model-icons"]:          # the brand icons of model names, asked for in one batch
            asked = data.get("models") if isinstance(data.get("models"), list) else []
            names = [str(n)[:200] for n in asked[:1000] if n]
            return {"icons": modelicons.icons_for(names)}
        if len(parts) == 3 and parts[:2] == ["api", "workbench"]:
            try:
                return hub.workbench.post(parts[2], data)
            except ValueError as exc:
                if isinstance(exc, workbench.WorkbenchError):
                    raise
                raise workbench.WorkbenchError(str(exc)) from None
        if len(parts) == 3 and parts[:2] == ["api", "supervisor"]:
            try:
                if parts[2] == "chat":
                    return hub.supervisor.chat(data.get("text"))
                if parts[2] == "act":
                    return hub.supervisor.act(data)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            raise ApiError(404, "Not found.")
        if len(parts) == 3 and parts[:2] == ["api", "studio"]:
            try:
                if parts[2] == "chat":
                    return hub.studio.chat(data.get("text"))
                if parts[2] == "act":
                    return hub.studio.act(data)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            raise ApiError(404, "Not found.")
        if parts == ["api", "shutdown"]:             # a background server being replaced by a newer build
            if hub.on_shutdown is None:
                raise ApiError(404, "Not found.")
            if hub.has_active_work():
                raise ApiError(409, "Something is running here.")
            hub.on_shutdown()
            return {"ok": True}
        if parts == ["api", "trust"]:
            folder = hub.folder(data.get("cwd"))
            session.set_trust(folder, bool(data.get("trusted")))
            if data.get("trusted"):
                snapshots.warm_async(folder)
            return {"ok": True}
        if parts == ["api", "warm-snapshot"]:
            if data.get("cwd"):
                snapshots.warm_async(hub.folder(data["cwd"]))
            return {"ok": True}
        if parts == ["api", "sessions"]:
            return {"id": hub.create(hub.location(data), data.get("worktree")).dir.name}
        if parts == ["api", "projects", "rename"]:
            hub.rename_project(data.get("path"), data.get("name"))
            return {"ok": True}
        if parts == ["api", "projects"]:
            return {"path": hub.list_project(data.get("path"), not data.get("remove"))}
        if parts == ["api", "additional-directories"]:
            cwd, project = hub.file_search_location(data)
            if cwd is None or project is None:
                raise ApiError(400, "Open a project to manage additional folders.")
            raw, remove = data.get("path"), data.get("remove", False)
            if not isinstance(raw, str) or not isinstance(remove, bool):
                raise ApiError(400, "Which folder?")
            try:
                directories = session.set_additional_directory(project, cwd, raw, remove=remove)
            except ValueError as exc:
                raise ApiError(400, str(exc)) from None
            return {"directories": [str(p) for p in directories]}
        if len(parts) == 3 and parts[:2] == ["api", "plugins"]:
            try:
                if parts[2] == "toggle":
                    cwd = hub.file_search_location(data)[0] or hub.cwd
                    return plugins.toggle(str(data.get("id") or ""), data.get("enabled") is True, cwd)
                if parts[2] == "settings":
                    return plugins.save_settings(str(data.get("id") or ""), data.get("values"))
                if parts[2] == "storage":
                    return plugins.update_storage(str(data.get("id") or ""), set_values=data.get("set"),
                                                  remove=data.get("remove"), clear=data.get("clear", False))
                if parts[2] == "call":
                    sid = data.get("session") if isinstance(data.get("session"), str) else ""
                    if sid and not re.fullmatch(r"[A-Za-z0-9_.-]+", sid):
                        sid = ""
                    cwd = hub.file_search_location(data)[0] or hub.cwd
                    return plugins.call_action(str(data.get("id") or ""), str(data.get("action") or ""),
                                               data.get("args"), cwd=cwd, session_id=sid)
                if parts[2] == "new":
                    folder = plugins.create(str(data.get("name") or ""))
                    return {"id": folder.name, "path": str(folder)}
                if parts[2] == "install":
                    raw_upload = data.get("upload")
                    if isinstance(raw_upload, str) and raw_upload.strip():
                        return plugins.install_upload(raw_upload, filename=str(data.get("filename") or ""),
                                                      replace=data.get("replace") is True)
                    raw_path = data.get("path")
                    if not isinstance(raw_path, str) or not raw_path.strip():
                        raise plugins.PluginError("Choose a plugin .zip or give a path to a plugin folder or zip.")
                    return plugins.install(raw_path, replace=data.get("replace") is True)
                if parts[2] == "remove":
                    return plugins.remove(str(data.get("id") or ""))
            except plugins.PluginError as exc:
                raise ApiError(400, str(exc)) from None
            raise ApiError(404, "Not found.")
        if parts == ["api", "settings", "open"]:
            open_settings_file()
            return {"ok": True}
        if parts == ["api", "settings"]:
            key, value = str(data.get("key")), data.get("value")
            boolean_keys = ("progress_updates", "next_question", "computer_preview", "computer_animations",
                            "computer_allow_system_input")
            if (key not in SETTINGS or value not in SETTINGS[key]
                    or (key in boolean_keys and value is not None and type(value) is not bool)):
                raise ApiError(400, f"{key} cannot be set to that here.")
            if value is None:
                session.reset_setting(key)
            else:
                session.save_setting(key, value)
            return hub.settings(hub.location(data))
        if parts == ["api", "login"]:
            if data.get("service") == "codex":
                return {"signin": hub.sign_in_codex()}
            if data.get("service") == "chatgpt":
                return {"signin": hub.sign_in()}
            if data.get("service") == "copilot":
                return {"signin": hub.sign_in_copilot(data.get("allow_plaintext") is True)}
            hub.save_key(str(data.get("service")), str(data.get("key") or ""),
                         make_default=bool(data.get("default")))
            return hub.settings(hub.location(data))
        if parts == ["api", "provider"]:
            hub.use_service(str(data.get("service") or ""))
            return hub.settings(hub.location(data))
        if parts == ["api", "logout"]:
            hub.sign_out(str(data.get("service")))
            return hub.settings(hub.location(data))
        if parts == ["api", "mcp"]:
            name = str(data.get("name") or "")
            if data.get("remove"):
                session.save_setting_entry("mcp_servers", name, None)
                return hub.settings(hub.location(data))
            preset = data.get("builtin")
            if preset is not None:
                if not isinstance(preset, str) or builtin_catalog.mcp_preset(preset) is None:
                    raise ApiError(400, "Unknown built-in MCP server.")
                if not name:
                    name = builtin_catalog.mcp_preset(preset)["name"]
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                    raise ApiError(400, "A server's name is letters, digits, `_`, `.` and `-`.")
                session.save_setting_entry("mcp_servers", name, builtin_catalog.mcp_spec(preset))
                return hub.settings(hub.location(data))
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                raise ApiError(400, "A server's name is letters, digits, `_`, `.` and `-`.")
            if "command_line" in data or "pairs_line" in data:
                argv, pairs = workbench.parse_mcp(str(data.get("command_line") or ""),
                                                   str(data.get("pairs_line") or ""))
                data = {**data, "argv": argv, "pairs": pairs}
            pairs = {k: v for k, v in (data.get("pairs") or {}).items() if isinstance(k, str) and isinstance(v, str)}
            if str(data.get("url") or "").startswith(("http://", "https://")):
                spec: dict[str, Any] = {"url": str(data["url"]), **({"headers": pairs} if pairs else {})}
            elif isinstance(data.get("argv"), list) and data["argv"] and all(isinstance(a, str) for a in data["argv"]):
                spec = {"command": data["argv"][0], "args": data["argv"][1:], **({"env": pairs} if pairs else {})}
            else:
                raise ApiError(400, "Give the command that starts the server, or its http(s) address.")
            session.save_setting_entry("mcp_servers", name, spec)
            return hub.settings(hub.location(data))
        if len(parts) == 4 and parts[:2] == ["api", "sessions"]:
            c, action = hub.controller(parts[2]), parts[3]
            if action == "file-action":
                action = str(data.get("action", ""))
                if action == "reveal":
                    path = linked_file(c, data.get("path", ""), purpose="reveal")
                    run_file_command(path, "reveal")
                    return {"ok": True}
                path = linked_file(c, data.get("path", ""))
                url = hub.html_previews.url(path) if action == "browser" and path.suffix.lower() in HTML_FILES else ""
                linked_file_action(path, action, browser_url=url, editor=str(data.get("editor", "code")), cwd=c.cwd)
                return {"ok": True}
            if action == "resume":
                turn = data.get("turn")
                if type(turn) is not int:
                    raise ApiError(400, "Choose a failed request to retry.")
                return {"result": c.send(Resume(turn))}
            if action == "message":
                images = []
                uploads = data.get("images") or []
                if not isinstance(uploads, list):
                    raise ApiError(400, "Images must be a list of attachments.")
                for img in uploads[:IMAGES_MAX]:
                    if not isinstance(img, dict):
                        raise ApiError(400, "An image could not be read.")
                    name = str(img.get("name") or "image")
                    encoded = str(img.get("data") or "")
                    if len(encoded) > ((IMAGE_MAX + 2) // 3) * 4:
                        raise ApiError(413, f"{name} is larger than 4 MB.")
                    try:
                        raw = base64.b64decode(encoded, validate=True)
                    except (binascii.Error, ValueError):
                        raise ApiError(400, "An image could not be read.") from None
                    if len(raw) > IMAGE_MAX:
                        raise ApiError(413, f"{name} is larger than 4 MB.")
                    if not image_mime(raw):
                        raise ApiError(415, f"{name} is not a supported image.")
                    images.append((name, raw))
                images += hub.pictures(c, data.get("pictures"), IMAGES_MAX - len(images))
                mode = data.get("mode", "steer")
                if mode not in ("steer", "queue"):
                    raise ApiError(400, "Message mode must be steer or queue.")
                message_id = data.get("message_id", "")
                if not isinstance(message_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{0,64}", message_id):
                    raise ApiError(400, "Invalid message ID.")
                return {"result": c.send(hub.expand(c, str(data.get("text") or "")), images,
                                         mode=mode, message_id=message_id)}
            if action == "shell":
                return c.shell(str(data.get("command") or ""), share=data.get("share") is not False)
            if action in ("undo", "revert-files", "put-back"):
                hub.workbench.idle_folder(c.snaps.workdir)
                if action == "put-back":
                    return {**c.put_back(str(data["recovery"]) if "recovery" in data else None), "state": c.state()}
                expected = (str(data.get("commit")), str(data.get("to")))
                if not all(re.fullmatch(r"[0-9a-f]{40,64}", value) for value in expected):
                    raise session.StalePreview()
                if action == "undo":
                    return {**c.undo(expected=expected), "state": c.state()}
                paths = data.get("paths")
                if not (isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths)):
                    raise ApiError(400, "Choose the files to put back.")
                return c.revert_files(paths, expected=expected)
            if action == "rewind":
                c.idle()
                if data.get("what") in ("code", "both"):
                    try:
                        hub.workbench.idle_folder(Path(c.agent.cfg.get("workdir") or c.cwd))
                    except (ControlError, workbench.WorkbenchError):
                        raise ApiError(409, "Another conversation is working in this folder. "
                                       "Uncheck ‘Revert file changes’ to undo the conversation only, "
                                       "or stop that conversation first.", code="folder_busy") from None
                n = int(data.get("n", -1))
                asked = [e for e in history(c.dir) if e["type"] == "user" and e.get("n") == n]
                raw_version = data.get("version")
                version = raw_version if isinstance(raw_version, str) and raw_version else None
                done = c.rewind(n, str(data.get("what")), force=data.get("force") is True,
                                version=version, review=data.get("review"))
                # the message's images, for the input (or to send again): they stay in the session's folder
                pictures = asked[0].get("pictures", []) if asked and done["conversation"] else []
                return {**done, "pictures": pictures, "state": c.state(), "history": history(c.dir)}
            if action == "flag":
                name = str(data.get("name"))
                if name not in ("pinned", "archived"):
                    raise ApiError(400, "A session is pinned or archived.")
                hub.flag(parts[2], name, bool(data.get("on")))
                return {"state": c.state()}
            if action == "branch":
                return {"id": c.branch(int(data.get("n", -1))).name}
            if action == "delete":
                hub.remove(parts[2])
                return {"ok": True}
            if action == "interrupt":
                c.interrupt()
                return {"ok": True}
            if action == "question-draft":
                check, ids = data.get("check"), data.get("ids")
                if not isinstance(check, str) or not isinstance(ids, list) or not all(isinstance(k, str) for k in ids):
                    raise ControlError("Invalid question draft report.")
                c.questions.report_drafts(check, ids)
                return {"ok": True}
            if action == "answer":
                if "answers" not in data:
                    raise ControlError("An answer or explicit skip is required.")
                c.answer(str(data.get("id") or ""), data["answers"])
                return {"ok": True}
            if action == "unqueue":
                c.unqueue(str(data.get("text") or ""), queue_id=str(data.get("queue_id") or ""))
                return {"state": c.state()}
            if action == "suggestion":
                return c.suggest(str(data.get("turn") or ""), cancel=data.get("cancel") is True)
            if action == "config":
                c.configure(str(data.get("key")), data.get("value"), data.get("connection"))
                return {"state": c.state()}
            if action == "title":
                session.set_title(c.dir, " ".join(str(data.get("title") or "").split())[:200])
                c.emit({"type": "title", "title": c.state().get("title") or ""})   # the other tabs
                return {"state": c.state()}
        raise ApiError(404, "Not found.")


class _LoopbackServer(ThreadingHTTPServer):
    # Windows' SO_REUSEADDR lets a second process bind a port that is already in use: two `freehand web --port N`
    # would both start, and the second address would be answered by the first. Only POSIX needs the flag to rebind.
    allow_reuse_address = os.name != "nt"
    request_queue_size = 64  # Loading images, styles and a stream together exceeds the default backlog of 5.


def make_server(cwd: Path, port: int = 0) -> tuple[ThreadingHTTPServer, Hub]:
    hub = Hub(cwd)
    session.sync_catalog_later()
    handler = type("FreehandHandler", (Handler,), {"hub": hub})
    httpd = _LoopbackServer(("127.0.0.1", port), handler)
    httpd.daemon_threads = True
    close = httpd.server_close
    watcher = threading.Thread(target=hub.watch_sessions, name="freehand-watch", daemon=True)
    watcher.start()
    hub.search_index.warm()

    def close_workbench() -> None:
        hub._watch_stop.set()
        hub.supervisor.close()
        hub.studio.close()
        for controller in hub.loaded_controllers():
            controller.closed = True
            controller.suggestions.cancel()
        if hub.search_index.worker:
            hub.search_index.worker.join()
        hub.workbench.close()
        hub.html_previews.close()
        close()
        watcher.join(timeout=1)

    httpd.server_close = close_workbench
    return httpd, hub


def address(httpd: ThreadingHTTPServer, hub: Hub) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/?token={hub.token}"
