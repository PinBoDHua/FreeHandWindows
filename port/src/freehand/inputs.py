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

from freehand.file_index import PathMatches, git_files
from freehand.file_response import open_regular_file
from freehand.runtime import host
from freehand.runtime.agent import image_mime, image_part, truncate_middle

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
_UNQUOTED_TITLE = (r"(?:[^\s'\"\\]|[\u00a0\u202f]|\\.)+" if os.name != "nt"
                  else r"(?:[^\s'\"]|\\[ \t]|[\u00a0\u202f])+")
IMAGE_SUFFIX = re.compile(r"\.(?:png|jpe?g|gif|webp)", re.I)
IMAGE_RE = re.compile(r"""'([^']+?\.(?:png|jpe?g|gif|webp))'|"([^"]+?\.(?:png|jpe?g|gif|webp))"|"""
                      rf"""({_UNQUOTED_TITLE}\.(?:png|jpe?g|gif|webp))(?=$|[\s,.;:)!?])""", re.I)


def _unescape_shell(raw: str) -> str:
    """The filename a terminal wrote with shell escapes. On POSIX every backslash escapes the next character; on
    Windows a backslash usually separates folders, and only a backslash-space (a dragged file's space) escapes."""
    if os.name != "nt":
        return re.sub(r"\\(.)", r"\1", raw)
    return re.sub(r"\\([ '\"])", r"\1", raw)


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
    otherwise a walk that skips hidden and dependency directories. Refreshed at most every 15 seconds."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: list[str] = []
        self._paths = PathMatches((), terminal=True)
        self._expires = 0.0

    def list(self) -> list[str]:
        if time.monotonic() >= self._expires:
            self.files = self._scan()
            # the folders the files are in, as "src/" ("look at @src/" is asked as often as about one file)
            dirs = {f.rsplit("/", i)[0] + "/" for f in self.files for i in range(1, f.count("/") + 1)}
            self._paths = PathMatches([*self.files, *dirs], terminal=True)
            self._expires = time.monotonic() + 15
        return self.files

    def _scan(self) -> list[str]:
        names = git_files(self.root, MAX_FILES, timeout=5, skip=GENERATED)
        if names is not None:
            return names
        found: list[str] = []
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
            rel = os.path.relpath(dirpath, self.root).replace(os.sep, "/")
            for name in filenames:
                path = name if rel == "." else f"{rel}/{name}"
                if not GENERATED.search(path):
                    found.append(path)
                    if len(found) >= MAX_FILES:
                        return found
        return found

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


def read_image_file(path: Path, max_bytes: int) -> bytes:
    """Validate the open file and return the same bounded bytes that will be attached."""
    try:
        with open_regular_file(path.resolve(strict=True)) as (stream, size):
            if size > max_bytes:
                raise ValueError("too large")
            data = stream.read(size + 1)
    except (OSError, RuntimeError):
        raise ValueError("could not be read") from None
    if len(data) != size:
        raise ValueError("file changed while reading")
    if not image_mime(data):
        raise ValueError("not a valid image")
    return data


def image_files(text: str, cwd: Path, max_bytes: int) -> tuple[list[tuple[Path, bytes]], list[str]]:
    """Find named images without encoding a copy of every attachment while composing the message."""
    # Avoid trying a whole path pattern at every character of a long paste without image filenames.
    if not IMAGE_SUFFIX.search(text):
        return [], []
    images: list[tuple[Path, bytes]] = []
    problems: list[str] = []
    seen: set[Path] = set()
    for match in IMAGE_RE.finditer(text):
        raw = match.group(1) or match.group(2) or match.group(3)
        path = _image_file(raw, cwd, shell_escaped=match.group(3) is not None)
        if path is None or path in seen:
            continue
        seen.add(path)
        try:
            images.append((path, read_image_file(path, max_bytes)))
        except ValueError as exc:
            problems.append(f"{path} was not attached ({exc})")
    return images, problems


def find_images(text: str, cwd: Path,
                max_bytes: int = 4_000_000) -> tuple[list[tuple[Path, dict[str, Any]]], list[str]]:
    """Return named images as input_image parts, plus notes for files that could not be attached."""
    images, problems = image_files(text, cwd, max_bytes)
    return [(path, part) for path, data in images if (part := image_part(data))], problems


def clipboard_image(max_bytes: int = 4_000_000) -> bytes | None:
    """The image on the clipboard as PNG bytes, or None. macOS reads it with osascript (PNG, or TIFF converted with
    sips); Linux with wl-paste on Wayland or xclip on X11."""
    try:
        if sys.platform == "win32":
            return _windows_clipboard_image(max_bytes)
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
                        return read_image_file(Path(path), max_bytes)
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


def _windows_clipboard_image(max_bytes: int) -> bytes | None:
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
                return read_image_file(path, max_bytes)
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


def run_shell(command: str, cwd: Path, max_chars: int = 40000,
              started: Any = None, output: list[bytes] | None = None,
              cancel: threading.Event | None = None) -> tuple[int, str]:
    """Run the person's own `!command` in their shell environment. Returns (exit code, output, middle-truncated).
    *started* is given the process, so that it can be stopped (the page's Esc); it runs in a group of its own, so
    stopping it stops what it started too. *output* gets the output as it comes, for the screen to show it live.
    *cancel* is set by a stop from another thread: the wait ends at once even when a descendant keeps the output pipe
    open (Git Bash's `sleep` survives `taskkill /T` often enough to matter)."""
    capture = _ShellOutput(max_chars, host.shell_output_encoding(), output, windows=os.name == "nt")
    proc = subprocess.Popen(host.shell_command(command), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, **host.group_kwargs())
    if started:
        started(proc)
    done = threading.Event()
    lock = threading.Lock()

    def drain() -> None:
        assert proc.stdout is not None
        try:
            with proc.stdout:
                while not done.is_set():
                    chunk = proc.stdout.read1(65536)
                    if not chunk:
                        break
                    with lock:
                        if done.is_set():
                            break
                        capture.write(chunk)
        except (OSError, ValueError):
            pass
        finally:
            done.set()

    threading.Thread(target=drain, name="freehand-shell-reader", daemon=True).start()
    try:
        while not done.wait(0.1):
            if cancel is not None and cancel.is_set():
                break
        if cancel is not None and cancel.is_set():
            done.set()
            stop_shell(proc)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=5)
        else:
            proc.wait()                           # the command ended; a background child it left waits as before
    except BaseException:                         # Ctrl-C in the terminal: the command goes with it
        done.set()
        stop_shell(proc)
        raise
    with lock:
        return proc.returncode, capture.finish()


def shown_so_far(chunks: list[bytes], limit: int = LIVE_TAIL_BYTES) -> str:
    """The end of what a running command has written, as text, for its live tail: a line a progress bar redraws
    with carriage returns as it now stands."""
    text = b"".join(chunks[-200:])[-limit:].decode(host.shell_output_encoding(), "replace").replace("\r\n", "\n")
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.split("\n"))


def stop_shell(proc: Any) -> None:
    # Windows' taskkill without /F only asks a console program to close, which `sleep` does not do; a stopped
    # command must stop now (the terminal shows it as stopped, not after its own delay).
    if os.name == "nt":
        host.kill_tree(proc)
    else:
        host.terminate_tree(proc)
