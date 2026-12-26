"""What the person types: slash-command and @file completion, image paths in a message, and `!command`."""
from __future__ import annotations

import codecs
import contextlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Iterable

from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory

from freehand import attachments, session
from freehand.file_index import PathMatches, git_files
from freehand.runtime import host
from freehand.runtime.agent import truncate_middle

SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache", ".pytest_cache", "dist", "build",
             ".tox", ".next", "target"}
MAX_FILES = 20000
# Written by tools, never by a person: left out of @ suggestions even where nothing ignores them (no .gitignore).
GENERATED = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|node_modules)/"
                       r"|\.py[co]$|\.DS_Store$")
# Unquoted, a path runs to the first space a shell would split it at. No-break spaces are not such a space: macOS
# names screenshots "Screenshot 2026-11-03 at 11.27.37\u202fAM.png", and a terminal escapes the plain spaces of a
# dragged-in file but not that one. Windows keeps backslashes (folder separators); POSIX lets a backslash escape
# the next character, which is how a dragged file's spaces arrive.
IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp)", re.I)
_UNQUOTED_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp)(?=$|[\s,.;:)!?])", re.I)
if os.name == "nt":
    # A Windows backslash separates folders and escapes only a following plain space or tab.
    _BARRIER_RE = re.compile(r"[\r\n]|['\"]|(?<!\\)(?:(?!\u00a0|\u202f)\s)")
else:
    _BARRIER_RE = re.compile(r"\n|(?<!\\)(?:['\"]|(?:(?!\u00a0|\u202f)\s))")
_WS_RE = re.compile(r"[^\S\u00a0\u202f]+")
_IMAGE_TRAILERS = frozenset(",.;:)!?")


def _unescape_shell(raw: str) -> str:
    """The filename a terminal wrote with shell escapes. On POSIX every backslash escapes the next character; on
    Windows a backslash usually separates folders, and only a backslash-space (a dragged file's space) escapes."""
    if os.name != "nt":
        return re.sub(r"\(.)", r"\1", raw)
    return re.sub(r"\\([ '\"])", r"\1", raw)


def _path_step(text: str, i: int, end: int) -> int:
    """Where the unquoted path character at *i* leads, or -1 at a barrier. On Windows a backslash usually separates
    folders and escapes only a following space or tab; on POSIX it escapes the next character."""
    c = text[i]
    if c == "\\":
        if i + 1 < end and (os.name != "nt" or text[i + 1] in " \t"):
            return i + 2
        return i + 1 if os.name == "nt" else -1
    if c in ("'", '"') or (c.isspace() and c not in ("\u00a0", "\u202f")):
        return -1
    return i + 1


def _iter_image_candidates(text: str) -> Iterable[tuple[str, bool]]:
    """Scan image paths in O(n) while keeping left-to-right quoted and unquoted matching exact."""
    if not IMAGE_EXT_RE.search(text):
        return
    n = len(text)
    pos = 0
    next_q = {"'": text.find("'"), '"': text.find('"')}
    next_ext = _UNQUOTED_EXT_RE.search(text)
    seg_start = seg_end = 0
    best: list[int] | None = None

    def advance_q(quote: str, at: int) -> int:
        q = next_q[quote]
        if q != -1 and q < at:
            q = text.find(quote, at)
            next_q[quote] = q
        return q

    def next_any_q(at: int, limit: int) -> int:
        q_pos = limit
        for quote in ("'", '"'):
            q = advance_q(quote, at)
            if q != -1 and q < q_pos:
                q_pos = q
        return q_pos

    while pos < n:
        ch = text[pos]
        if ch in ("'", '"'):
            close = advance_q(ch, pos + 1)
            if close - pos >= 6:
                ext = IMAGE_EXT_RE.search(text, max(pos + 2, close - 5), close)
                if ext and ext.end() == close:
                    yield text[pos + 1:close], False
                    pos = close + 1
                    continue
            pos += 1
            continue
        if ch.isspace() and ch not in "\u00a0\u202f":
            ws = _WS_RE.match(text, pos)
            pos = ws.end() if ws else pos + 1
            continue
        if next_ext is not None and next_ext.start() < pos:
            next_ext = _UNQUOTED_EXT_RE.search(text, pos)
        if next_ext is None:
            pos = next_any_q(pos, n)
            continue
        if pos >= seg_end:
            seg_start = pos
            barrier = _BARRIER_RE.search(text, pos)
            seg_end = barrier.start() if barrier else n
            best = None
        if next_ext.start() >= seg_end:
            pos = next_any_q(pos, seg_end)
            if pos == seg_end and pos < n and text[pos] not in ("'", '"'):
                pos += 1
            continue
        if best is None:
            # Inside a barrier-free segment, each unquoted step advances by 1 char or 2 chars (\x).
            # A reverse pass computes the rightmost reachable valid extension from every position once.
            best = [0] * (seg_end - seg_start + 1)
            for ext in IMAGE_EXT_RE.finditer(text, seg_start, seg_end):
                e = ext.end()
                if e == n or text[e].isspace() or text[e] in _IMAGE_TRAILERS:
                    best[ext.start() - seg_start] = e
            for i in range(seg_end - 1, seg_start - 1, -1):
                nxt = _path_step(text, i, seg_end)
                if nxt != -1 and best[nxt - seg_start] > best[i - seg_start]:
                    best[i - seg_start] = best[nxt - seg_start]
        nxt = _path_step(text, pos, seg_end)
        end = best[nxt - seg_start] if nxt != -1 else 0
        if end:
            yield text[pos:end], True
            pos = end
            continue
        pos += 1


def existing(raw: str, cwd: Path) -> Path | None:
    """The file *raw* names, relative to *cwd* unless absolute; a typed or copied screenshot name with a plain space
    before AM/PM also finds the file macOS wrote with a narrow no-break space there, and the other way round."""
    if os.name == "nt" and re.match(r"^/[A-Za-z]/", raw):       # a Git Bash path: /c/Users/... -> C:/Users/...
        raw = raw[1].upper() + ":" + raw[2:]
    # Offline shares can fail an existence check, and a pasted ~name need not name a local user.
    with contextlib.suppress(OSError, RuntimeError, ValueError):
        path = Path(raw).expanduser()
        path = path if path.is_absolute() else cwd / path
        if path.is_file():
            return path
        for a, b in ((" ", "\u202f"), ("\u202f", " ")):
            other = Path(re.sub(a + r"(?=[AP]M\.\w+$)", b, str(path)))
            if other != path and other.is_file():
                return other
    return None


def _image_file(raw: str, cwd: Path, *, shell_escaped: bool) -> Path | None:
    """Try the literal filename first: backslashes may be part of a POSIX name or a Windows path separator."""
    path = existing(raw, cwd)
    if path is not None:
        return path
    windows_path = PureWindowsPath(raw).is_absolute()
    # WSL needs the original drive or UNC spelling, including the backslashes.
    if shell_escaped and (os.name == "nt" or not windows_path):
        unescaped = _unescape_shell(raw)
        if unescaped != raw:
            path = existing(unescaped, cwd)
            if path is not None:
                return path
    if windows_path:
        # Terminal can paste Windows paths into WSL unchanged; wslpath knows the actual drive and UNC mounts.
        if sys.platform != "linux":
            return None
        try:
            out = subprocess.run(["wslpath", "-a", "-u", raw], capture_output=True, text=True, timeout=2)
        except (OSError, subprocess.SubprocessError):
            return None
        translated = out.stdout.rstrip("\r\n")
        if out.returncode == 0 and Path(translated).is_absolute():
            return existing(translated, cwd)
        return None
    return None


class FileIndex:
    """The project's files for @ completion: `git ls-files` (tracked and untracked, not ignored) in a repository,
    otherwise a walk that skips hidden and dependency directories. Refreshed on folder changes or after 15 seconds."""

    def __init__(self, root: Path, *, project: Path | None = None) -> None:
        self.root = root
        self.project = project
        self.roots: list[Path] = []
        self.files: list[str] = []
        self.dirs: list[str] = []
        self._paths = PathMatches((), terminal=True)
        self._expires = 0.0

    def list(self) -> list[str]:
        roots = session.file_search_roots(self.root, self.project)
        if roots != self.roots or time.monotonic() >= self._expires:
            files, dirs = {}, {}
            for root in roots:
                prefix = "" if root == self.root else root.name + "/"
                for name in self._scan() if root == self.root else self._scan_in(root):
                    path = root / name
                    files.setdefault(path, (name if root == self.root else path.as_posix(), prefix + name))
                    # Only offer parents within this search root, even for an absolute path in an added folder.
                    for i in range(1, name.count("/") + 1):
                        parent = name.rsplit("/", i)[0]
                        folder = root / parent
                        shown = (parent if root == self.root else folder.as_posix()) + "/"
                        dirs.setdefault(folder, (shown, prefix + parent + "/"))
                if root != self.root:
                    dirs.setdefault(root, (root.as_posix().rstrip("/") + "/", prefix))
            self.files = [shown for shown, _ in files.values()]
            self.dirs = sorted(shown for shown, _ in dirs.values())
            self._paths = PathMatches([*files.values(), *dirs.values()], terminal=True)
            self.roots, self._expires = roots, time.monotonic() + 15
        return self.files

    @staticmethod
    def _scan_in(root: Path) -> list[str]:
        names = git_files(root, MAX_FILES, timeout=5, skip=GENERATED)
        if names is not None:
            return names
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
            for name in filenames:
                path = name if rel == "." else f"{rel}/{name}"
                if not GENERATED.search(path):
                    found.append(path)
                    if len(found) >= MAX_FILES:
                        return found
        return found

    def _scan(self) -> list[str]:
        return self._scan_in(self.root)

    def matches(self, query: str, limit: int = 30) -> list[str]:
        self.list()
        return self._paths.matches(query, limit)


class ProjectHistory(FileHistory):
    """What was sent, from every folder, in one file (FileHistory's format, each entry's comment line naming the
    folder it was sent from): ↑ and Ctrl-R go through this folder's messages first, newest first, then the rest."""

    def __init__(self, filename: str, cwd: Path) -> None:
        self.cwd = str(cwd)
        super().__init__(filename)

    def load_history_strings(self) -> Iterable[str]:
        here: list[str] = []
        elsewhere: list[str] = []
        lines: list[str] = []
        where = ""

        def add() -> None:
            if lines:
                (here if where == self.cwd else elsewhere).append("\n".join(lines))

        if os.path.exists(self.filename):
            with open(self.filename, "rb") as f:
                for raw in f:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if line.startswith("+"):
                        lines.append(line[1:])
                        continue
                    add()
                    lines = []
                    if line.startswith("# "):
                        where = line[2:].split(" · ", 1)[1].strip() if " · " in line else ""
            add()
        return list(reversed(here)) + list(reversed(elsewhere))          # newest first: this folder's are newer

    def store_string(self, string: str) -> None:
        import datetime
        with open(self.filename, "ab") as f:
            f.write(f"\n# {datetime.datetime.now()} · {self.cwd}\n".encode("utf-8", errors="replace"))
            for line in string.split("\n"):
                f.write(f"+{line}\n".encode("utf-8", errors="replace"))


class InputCompleter(Completer):
    def __init__(self, commands: Iterable[str], files: FileIndex) -> None:
        self.commands = sorted(commands)
        self.files = files

    def get_completions(self, document: Any, complete_event: Any) -> Iterable[Completion]:
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            for cmd in self.commands:
                if cmd.startswith(text):
                    yield Completion(cmd, start_position=-len(text))
            return
        word = text.split()[-1] if text and not text[-1].isspace() else ""
        if word.startswith("@"):
            for path in self.files.matches(word[1:]):
                yield Completion("@" + path, start_position=-len(word), display=path)


def find_images(text: str, cwd: Path, max_bytes: int = attachments.OUTPUT_MAX, *,
                remaining: int = attachments.IMAGES_MAX) -> tuple[list[tuple[Path, bytes]], list[str]]:
    """Return the prepared bytes, so sending never reopens the unoptimized file."""
    images: list[tuple[Path, bytes]] = []
    problems: list[str] = []
    seen: set[Path] = set()
    for raw, shell_escaped in _iter_image_candidates(text):
        path = _image_file(raw, cwd, shell_escaped=shell_escaped)
        if path is None or path in seen:
            continue
        seen.add(path)
        if len(images) >= remaining:
            problems.append(f"Only {attachments.IMAGES_MAX} images can be attached per message.")
            break
        try:
            images.append((path, attachments.prepare(attachments.read(path), max_bytes)))
        except ValueError as exc:
            problems.append(f"{path} was not attached ({exc})")
    return images, problems


def clipboard_image() -> bytes | None:
    """The image on the clipboard as PNG bytes, or None. macOS reads it with osascript (PNG, or TIFF converted with
    sips); Linux with wl-paste on Wayland or xclip on X11."""
    try:
        if sys.platform == "win32":
            return _windows_clipboard_image()
        if sys.platform == "darwin":
            with tempfile.TemporaryDirectory() as tmp:
                for cls, name in (("PNGf", "clip.png"), ("TIFF", "clip.tiff")):
                    path = os.path.join(tmp, name)
                    script = (f'set f to (open for access POSIX file "{path}" with write permission)\n'
                              f'try\nwrite (the clipboard as «class {cls}») to f\nend try\nclose access f')
                    subprocess.run(["osascript", "-e", script], capture_output=True, timeout=5)
                    if os.path.getsize(path) if os.path.exists(path) else 0:
                        if cls == "TIFF":
                            png = os.path.join(tmp, "clip.png")
                            subprocess.run(["sips", "-s", "format", "png", path, "--out", png], capture_output=True,
                                           timeout=10)
                            path = png
                        return attachments.read(Path(path))
            return None
        if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-paste"):
            types = subprocess.run(["wl-paste", "--list-types"], capture_output=True, text=True, timeout=5).stdout
            if "image/png" in types.split():
                return subprocess.run(["wl-paste", "--type", "image/png"],
                                      capture_output=True, timeout=5).stdout or None
        if shutil.which("xclip"):
            targets = subprocess.run(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"], capture_output=True,
                                     text=True, timeout=5).stdout
            if "image/png" in targets.split():
                return subprocess.run(["xclip", "-selection", "clipboard", "-t", "image/png", "-o"],
                                      capture_output=True, timeout=5).stdout or None
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def _windows_clipboard_image() -> bytes | None:
    """The clipboard's bitmap, saved as PNG by Windows PowerShell (the clipboard is a Win32 STA API, which the
    PowerShell host already is)."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "clip.png"
        quoted = str(path).replace("'", "''")
        script = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                  "$img = [System.Windows.Forms.Clipboard]::GetImage(); "
                  f"if ($img -ne $null) {{ $img.Save('{quoted}', [System.Drawing.Imaging.ImageFormat]::Png) }}")
        for executable in (host.powershell_path(windows_only=True), host.path_executable("pwsh")):
            if not executable:
                continue
            try:
                subprocess.run([executable, "-NoLogo", "-NoProfile", "-STA", "-Command", script],
                               capture_output=True, timeout=15,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except (OSError, subprocess.SubprocessError):
                continue
            if path.is_file():
                return attachments.read(path)
    return None


def image_path(text: str, cwd: Path) -> Path | None:
    """The image file that *text* names, when the whole text is one path (a file dragged into the terminal)."""
    raw = text.strip()
    quoted = len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "'\""
    if quoted:
        raw = raw[1:-1]
    if "\n" in raw or not re.search(r"\.(png|jpe?g|gif|webp)$", raw, re.I):
        return None
    return _image_file(raw, cwd, shell_escaped=not quoted)


LIVE_TAIL_BYTES = 200_000


class _ShellOutput:
    """Keep the same head, tail and character count as truncating the fully decoded output."""

    def __init__(self, limit: int, encoding: str, live: list[bytes] | None, *, windows: bool) -> None:
        self.limit = limit
        self.decoder = codecs.getincrementaldecoder(encoding)("replace")
        self.windows = windows
        self.pending_cr = ""
        self.live = live
        self.live_size = sum(map(len, live or []))
        self.text = io.StringIO()
        self.omitted = 0

    def write(self, chunk: bytes, *, final: bool = False) -> None:
        if self.live is not None and chunk:
            self.live.append(chunk)
            self.live_size += len(chunk)
            while len(self.live) > 200 or self.live_size - len(self.live[0]) >= LIVE_TAIL_BYTES:
                self.live_size -= len(self.live.pop(0))
        text = self.decoder.decode(chunk, final=final)
        if self.windows:
            # CRLF and multibyte characters can straddle separate pipe reads.
            text = self.pending_cr + text
            self.pending_cr = ""
            if not final and text.endswith("\r"):
                self.pending_cr, text = "\r", text[:-1]
            text = text.replace("\r\n", "\n")
        self.text.write(text)
        # Compact in batches so a stream of tiny writes doesn't copy the entire tail on each write.
        if self.limit > 0 and self.text.tell() > 2 * self.limit:
            current = self.text.getvalue()
            head = self.limit // 2
            self.omitted += len(current) - self.limit
            self.text = io.StringIO()
            self.text.write(current[:head])
            self.text.write(current[-(self.limit - head):])

    def finish(self) -> str:
        self.write(b"", final=True)
        return truncate_middle(self.text.getvalue(), self.limit, None, omitted=self.omitted)


def _output_streams() -> tuple[Any, Any]:
    """A write handle for a child and a separate read handle for its output, deleted when both close."""
    fd, name = tempfile.mkstemp(prefix="freehand-shell-")
    if os.name == "nt":
        os.close(fd)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_TEMPORARY", 0) | getattr(os, "O_BINARY", 0)
        write = os.fdopen(os.open(name, flags), "wb")
        read = os.fdopen(os.open(name, flags), "rb")
        return write, read
    read = open(name, "rb")
    os.unlink(name)
    return os.fdopen(fd, "wb"), read


def run_shell(command: str, cwd: Path, max_chars: int = 40000,
              started: Any = None, output: list[bytes] | None = None,
              cancel: threading.Event | None = None) -> tuple[int, str]:
    """Run the person's own `!command` in their shell environment. Returns (exit code, output, middle-truncated).
    *started* is given the process, so that it can be stopped (the page's Esc); it runs in a group of its own, so
    stopping it stops what it started too. *output* gets the output as it comes, for the screen to show it live.
    *cancel* is set by a stop from another thread: the wait ends at once even when a descendant keeps the output open
    (Git Bash's `sleep` survives `taskkill /T` often enough to matter). Output goes to a file, not a pipe, so a
    background child that inherits the shell's stdout cannot keep `!command` waiting for EOF."""
    capture = _ShellOutput(max_chars, host.shell_output_encoding(), output, windows=os.name == "nt")
    write, read = _output_streams()
    try:
        proc = subprocess.Popen(host.shell_command(command), cwd=cwd, stdout=write, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, **host.group_kwargs())
    except BaseException:
        write.close()
        read.close()
        raise
    write.close()
    if started:
        started(proc)
    read_pos = 0

    def pump(final: bool = False) -> None:
        nonlocal read_pos
        rounds = 0
        while final or rounds < 16:
            rounds += 1
            read.seek(read_pos)
            chunk = read.read(65536)
            if not chunk:
                return
            read_pos += len(chunk)
            capture.write(chunk)

    try:
        while True:
            pump()
            if proc.poll() is not None:
                proc.wait()
                pump(final=True)
                break
            if cancel is not None and cancel.is_set():
                stop_shell(proc)
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        proc.wait(timeout=5)
                pump(final=True)
                break
            time.sleep(0.05)
    except BaseException:                         # Ctrl-C in the terminal: the command goes with it
        stop_shell(proc)
        raise
    finally:
        with contextlib.suppress(OSError, ValueError):
            read.close()
    rc = proc.returncode if proc.returncode is not None else (proc.wait() or 0)
    return rc, capture.finish()


def shown_so_far(chunks: list[bytes], limit: int = LIVE_TAIL_BYTES) -> str:
    """The end of what a running command has written, as text, for its live tail: a line a progress bar redraws
    with carriage returns as it now stands."""
    text = b"".join(chunks[-200:])[-limit:].decode(host.shell_output_encoding(), "replace").replace("\r\n", "\n")
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


def stop_shell(proc: Any) -> None:
    proc.stopped_by_person = True                 # Windows ends it with exit code 1, which says nothing: see stopped()
    # Windows' taskkill without /F only asks a console program to close, which `sleep` does not do; a stopped
    # command must stop now (the terminal shows it as stopped, not after its own delay).
    if os.name == "nt":
        host.kill_tree(proc)
    else:
        host.terminate_tree(proc)


def stopped(proc: Any) -> bool:
    """Whether the person's command ended because it was stopped: a signal on POSIX, stop_shell() on Windows."""
    return proc.returncode is not None and (proc.returncode < 0 or getattr(proc, "stopped_by_person", False))
