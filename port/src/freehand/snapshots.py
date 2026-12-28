"""Per-turn snapshots of the working directory, for /undo.

Every folder worked in has one private git repository under ~/.freehand/snapshots/, shared by all its sessions: its
work tree is the folder, and before every turn the current files are committed there; /undo compares that
checkpoint with the files now and restores what the turn changed. A session only keeps the list of its own
checkpoints (snapshots.json), so a second session in a folder adds what changed, not another copy of everything.
In a git repository the private one borrows the project's object store (objects/info/alternates): files the project
has committed are already there and are not stored again. Nothing is ever written
to the project's own repository, index or branches. Files the project's .gitignore excludes are not snapshotted (and
so not restored); a checkpoint lists them, so that undo does not take one for a new file once the rules change.
Sessions from before this keep their own <session>/snapshots.git.
"""
from __future__ import annotations

import contextlib
import difflib
import hashlib
import itertools
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path, PurePath, PurePosixPath
from typing import Any, BinaryIO, Iterator

from freehand import gitpaths, safepath, session
from freehand.runtime import host
from freehand.runtime.agent import write_json
from freehand.session import StalePreview

TIMEOUT_S = 30
# How long a first command waits for the files' snapshot before it runs without one. Starting git and walking a
# folder take longer on Windows: with two seconds a folder of a few files sometimes got no snapshot there.
TOOL_WAIT_BY_SYSTEM = {True: 5.0, False: 2.0}            # keyed by "is this Windows"
TOOL_WAIT_S = TOOL_WAIT_BY_SYSTEM[host.IS_WINDOWS]
SKIPPED = "File snapshot timed out. File changes from this turn cannot be undone."
# Left out of snapshots: a file larger than this (data, media, archives: rarely what a turn edits, and copying them
# into every session cost seconds before the first model call and hundreds of megabytes per session), and what
# can be made again. A file once left out stays out for the session, so undo never mistakes it for a new file.
MAX_FILE_BYTES = 1024 * 1024
ALWAYS_LEFT_OUT = ["node_modules/", ".venv/", "venv/", "__pycache__/", "*.pyc", ".mypy_cache/", ".pytest_cache/",
                   ".ruff_cache/", ".tox/", ".DS_Store"]
GIT_OPTIONS = ("-c", "core.quotePath=false", "-c", "core.autocrlf=false")   # paths as they are: 说明.md, not "\350…"
LEFT_OUT = "left out: "                          # the last line of a checkpoint's message, before a JSON list of paths
IDENTITY = ["-c", "user.name=freehand", "-c", "user.email=freehand@localhost", "-c", "commit.gpgsign=false"]


MISSING_END = ("This checkpoint has no recorded turn end. The turn may have been interrupted, "
               "the snapshot may have failed, or it predates end tracking. File authorship is unknown. "
               "Review the diff and restore individual changes in Git to avoid overwriting later edits.")


class SnapshotError(Exception):
    pass


class SnapshotTimeout(SnapshotError):
    pass


class SnapshotConflict(SnapshotError):
    """Someone changed the same lines a turn changed. Nothing was restored; force=True overwrites *paths*."""

    def __init__(self, paths: list[str], review: str) -> None:
        self.paths = paths
        self.review = review
        shown = ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
        super().__init__(f"{shown} changed after the agent edited {'them' if len(paths) > 1 else 'it'}, in the same "
                         "places. Nothing was restored, so those changes are kept.")


class SnapshotBlocked(SnapshotError):
    """Files that could not be put back afterwards sit where a file is to return. Nothing was restored, forced or
    not: the person moves *paths* away first."""

    def __init__(self, paths: list[str]) -> None:
        self.paths = paths
        shown = ", ".join(paths[:10]) + (f" and {len(paths) - 10} more" if len(paths) > 10 else "")
        many = len(paths) > 1
        super().__init__(f"{shown} {'are' if many else 'is'} in the way of {'files' if many else 'a file'} the agent "
                         f"removed, and {'hold' if many else 'holds'} files that could not be put back afterwards. "
                         f"Nothing was restored. Move {'them' if many else 'it'} somewhere else, then try again.")


def store_for(workdir: Path) -> Path:
    """The folder's snapshot repository, shared by every session that works in it."""
    try:
        from freehand.runtime.auth import home
        root = home()
    except ImportError:                              # pragma: no cover  (the runtime copied without its package)
        root = Path.home() / ".freehand"
    key = hashlib.sha256(str(workdir.resolve()).encode("utf-8")).hexdigest()[:16]
    return root / "snapshots" / f"{workdir.resolve().name or 'root'}-{key}"


def ignores_case(folder: Path) -> bool:
    """Whether names in *folder* ignore case, as on a Windows drive in WSL. An entry with a letter in its name tells
    (the same file under the name with its case swapped); the folder's own name speaks for its parent, as a fallback."""
    try:
        entries = list(itertools.islice(folder.iterdir(), 200))
    except OSError:
        return False
    for path in [*entries, folder]:
        swapped = path.name.swapcase()
        if swapped == path.name:
            continue
        try:
            own = os.lstat(path)
        except OSError:
            continue
        try:
            other = os.lstat(path.with_name(swapped))
        except OSError:
            return False
        return (own.st_dev, own.st_ino) == (other.st_dev, other.st_ino)
    return False


def _at_root(folder: PurePath) -> bool:
    return folder.is_absolute() and folder.parent == folder


class CheckpointGate:
    """The worker starts with the model. Only the first command starts the extra wait budget."""

    def __init__(self, snapshots: Snapshots, then: Any) -> None:
        self.snapshots = snapshots
        self.then = then
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.deadline: float | None = None
        self.expired = False
        self.recorded = False

    def wait(self, timeout: float | None = None) -> bool:
        if timeout is None:                          # an indefinite wait, as on a plain event
            return self.done.wait()
        # The agent polls so Stop still works. Parallel calls and repeated polls share one deadline.
        with self.lock:
            if self.deadline is None:
                self.deadline = time.monotonic() + TOOL_WAIT_S
            deadline = self.deadline
        if self.done.wait(min(timeout, max(0, deadline - time.monotonic()))):
            return True
        if time.monotonic() < deadline:
            return False
        with self.lock:
            if not self.recorded:
                self.expired = True
                self.snapshots.disabled = SKIPPED
                self.finish(None)
        return True

    def finish(self, commit: str | None) -> None:
        self.recorded = True
        try:
            self.then(commit)
        finally:
            if self.expired:  # A timed-out command must not wait for the worker to unwind.
                self.done.set()


def warm_async(workdir: Path) -> threading.Thread:
    """Prepare only a cold shared store. Opening a project must not create a session or an undo point."""
    def run() -> None:
        try:
            store = Snapshots(None, workdir)
            # Never scan Freehand's private state, even when a parent of FREEHAND_HOME is trusted.
            home = store.git_dir.parent.parent.resolve()
            if store.disabled:
                return
            if home.is_relative_to(workdir.resolve()) or workdir.resolve().is_relative_to(home):
                return
            if (store.git_dir / "HEAD").exists() or session.trust(workdir) is not True:
                return
            try:
                with store._locked(blocking=False):
                    # A terminal, another tab or the actual first turn may already have started the scan.
                    if not (store.git_dir / "HEAD").exists():
                        store._stage(warm=True)
            except (OSError, SnapshotError):
                pass
        except (OSError, SnapshotError, session.SettingsError):
            pass  # Optional: the first turn always makes its own attempt.

    thread = threading.Thread(target=run, name="freehand-snapshot-warm", daemon=True)
    thread.start()
    return thread


class Snapshots:
    def __init__(self, session_dir: Path | None, workdir: Path) -> None:
        own = session_dir / "snapshots.git" if session_dir is not None else None
        self.git_dir = own if own is not None and (own / "HEAD").exists() else store_for(workdir)
        self.index = session_dir / "snapshots.json" if session_dir is not None else None
        self.workdir = workdir
        self.disabled: str | None = None
        self._permanent_disabled = False
        self._worker = threading.local()
        self._consecutive_timeouts = 0
        self._left_out_at: dict[str, set[str]] = {}
        self.overwritten: tuple[str, list[str]] | None = None   # (commit of the files before, paths) after force
        self._replacement: dict[str, Any] = {}
        self.lock = threading.RLock()                # a diff asked for from another thread while a turn checkpoints
        self._held = 0                               # how deep this process is inside the file lock
        self._ignore_case: bool | None = None
        resolved = workdir.resolve()
        if _at_root(resolved) or resolved == Path.home().resolve():
            self.disabled = f"undo is off when working directly in {workdir}"
            self._permanent_disabled = True

    def _clear_stale_index_lock(self) -> None:
        try:
            (self.git_dir / "index.lock").unlink(missing_ok=True)
        except OSError:
            pass

    @contextlib.contextmanager
    def _locked(self, *, blocking: bool = True) -> Any:
        """One git at a time in the repository: across threads (the lock) and across processes (a file lock, as the
        terminal and the browser may work in the same folder at once)."""
        with self.lock:
            if self._held:
                self._held += 1
                try:
                    yield
                finally:
                    self._held -= 1
                return
            self.git_dir.mkdir(parents=True, exist_ok=True)
            with host.FileLock(self.git_dir / "freehand.lock", blocking=blocking):
                self._held = 1
                try:
                    self._clear_stale_index_lock()
                    yield
                finally:
                    self._held = 0

    def _command(self, *args: str) -> list[str]:
        # The repository sits on FREEHAND_HOME's file system. Where the work tree's ignores case and that one does
        # not (a Windows drive in WSL), git must compare names as the work tree does: otherwise a case-only rename
        # looks like a new file beside the old one, and undo deletes the only copy. Given on every call, so
        # repositories made before this are covered too.
        if self._ignore_case is None:
            self._ignore_case = ignores_case(self.workdir)
        case = ["-c", "core.ignorecase=true"] if self._ignore_case else []
        storage = ["-c", "core.looseCompression=1", "-c", "core.fsyncMethod=batch"] if host.IS_WINDOWS else []
        return host.git_command(*GIT_OPTIONS, *case, *storage, f"--git-dir={self.git_dir}",
                                f"--work-tree={self.workdir}", *IDENTITY, *args, cwd=self.workdir)

    def _batches(self, command: list[str], paths: list[str]) -> list[list[str]]:
        try:
            return [command + group for group in gitpaths.batches(self._command(*command), paths)]
        except gitpaths.TooLong as exc:
            raise SnapshotError(str(exc)) from None

    def _checkout_plan(self, commit: str, paths: list[str]) -> list[list[str]]:
        # Validate every batch before the first deletion, including the longer :(literal) form.
        return self._batches(["--literal-pathspecs", "checkout", commit, "--"], paths)

    def _check_expired(self) -> None:
        gate = getattr(self._worker, "gate", None)
        if gate and gate.expired:
            raise SnapshotTimeout(SKIPPED)

    def _git(self, *args: str, check: bool = True, stream: BinaryIO | None = None, warm: bool = False) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        if warm:
            env["GIT_INDEX_FILE"] = str(self.git_dir.resolve() / "warm-index")
        with self._locked():
            self._check_expired()
            try:
                command = self._command(*args)
                out = subprocess.run(
                    command,
                    cwd=self.workdir, capture_output=True, encoding="utf-8", errors="replace", timeout=TIMEOUT_S,
                    env=env, stdin=stream if stream is not None else subprocess.DEVNULL)
            except FileNotFoundError:
                self._permanent_disabled = True
                raise SnapshotError("git is not installed") from None
            except subprocess.TimeoutExpired:
                self._clear_stale_index_lock()
                raise SnapshotTimeout(f"snapshot took longer than {TIMEOUT_S}s (too many files?)") from None
        if check and out.returncode != 0:
            raise SnapshotError((out.stderr or out.stdout).strip()[:500])
        return out.stdout

    def entries(self) -> list[dict[str, Any]]:
        try:
            return json.loads(host.read_text_retry(self.index))
        except (FileNotFoundError, ValueError):
            return []

    def has_checkpoint(self, commit: str) -> bool:
        """Whether *commit* is still one of this session's checkpoints (an undo drops it)."""
        return any(entry.get("commit") == commit for entry in self.entries())

    # The message record can outlive the checkpoint after an undo. Treating an unknown commit as "restore
    # everything since it" would bypass the conflict check and overwrite later edits.
    def _checkpoint_index(self, commit: str, entries: list[dict[str, Any]]) -> int:
        at = next((i for i, entry in enumerate(entries) if entry.get("commit") == commit), None)
        if at is None:
            raise SnapshotError("That file checkpoint is no longer in this session; only the conversation can go back.")
        return at

    def _save(self, entries: list[dict[str, Any]]) -> None:
        # Through a temporary file: an interrupted write must not leave a truncated index that reads as no
        # checkpoints at all (which silently drops the file history of every turn). write_json also retries the
        # replace while another process reads the file on Windows.
        write_json(self.index, entries)

    def _commit(self, message: str, list_left_out: bool = False) -> str:
        return self._capture(message, list_left_out=list_left_out)

    def _capture(self, message: str | None = None, *, warm: bool = False, list_left_out: bool = False) -> str:
        """Stage in the private index. Only turn starts need a unique commit, even for identical files."""
        with self._locked():
            self._check_expired()
            initial = not (self.git_dir / "HEAD").exists()
            if initial:
                self._git("init", "-q")
                (self.git_dir / "info").mkdir(exist_ok=True)
                with open(self.git_dir / "info" / "exclude", "a", encoding="utf-8", newline="\n") as f:
                    f.write("\n".join(ALWAYS_LEFT_OUT) + "\n")
                (self.git_dir / "workdir").write_text(str(self.workdir.resolve()) + "\n",
                                                      encoding="utf-8", newline="\n")
                self._borrow_objects()
            self._exclude_freehand_files()
            pending = None
            if not warm and (self.git_dir / "warm-index").is_file():
                pending = self._reuse_index()
            skip, files = self._skipped_paths(warm, pending)
            if message is not None and list_left_out:
                message += f"\n\n{LEFT_OUT}{json.dumps(self._ignored() + skip)}"
            # A nested repository with no commit yet cannot be a gitlink, and `add -A` fails on it (which turned undo
            # off). It is skipped only until it has a commit, so the restore check still sees it then.
            if (message is not None and initial and not warm and pending is None and host.IS_WINDOWS
                    and len(files) >= 128
                    and not (self.git_dir / "objects" / "info" / "alternates").exists()
                    and all(Path(p).name.lower() != ".gitattributes" for p in files)
                    and self._pack_first_snapshot(message, files)):
                return self._git("rev-parse", "HEAD").strip()
            self._git("add", "-A", "--", ".", *(f":(exclude,literal){p.rstrip('/')}" for p in skip), warm=warm)
            if message is None:
                return self._git("write-tree", warm=warm).strip()
            self._git("commit", "-q", "--allow-empty", "--no-verify", "-m", message)
            return self._git("rev-parse", "HEAD").strip()

    def _stage(self, *, warm: bool = False) -> None:
        """Stage the working folder in the private index without making a commit."""
        self._capture(None, warm=warm)

    def _ignored(self) -> list[str]:
        """The ignored files, and as "name/" the folders ignored as a whole. Unlike `ls-files --directory`, this does
        not name a folder that only happens to hold nothing but ignored files: a turn may add others there."""
        rows = self._git("status", "--porcelain", "-z", "--no-renames", "--untracked-files=all", "--ignored=matching",
                         "--ignore-submodules=all").split("\0")
        return [row[3:] for row in rows if row.startswith("!! ")]

    def _left_out(self, commit: str) -> set[str]:
        """What was there at checkpoint *commit* but not saved in it; empty for a checkpoint from before this list."""
        if commit not in self._left_out_at:
            last = self._git("show", "-s", "--format=%B", commit).strip().rpartition("\n")[2]
            self._left_out_at[commit] = set(json.loads(last[len(LEFT_OUT):]) if last.startswith(LEFT_OUT) else [])
        return self._left_out_at[commit]

    def _was_left_out(self, commit: str, path: str) -> bool:
        """Whether *path*, absent from checkpoint *commit*, may be older than it. The rules that ignored it can change
        during the turn (an edited .gitignore, another branch); it then looks like a file the turn added."""
        left_out = self._left_out(commit)
        return path in left_out or any(f"{folder}/" in left_out for folder in PurePosixPath(path).parents)

    def _reuse_index(self) -> str | None:
        # Git add refreshes edited files itself. Only newly ignored or oversized files must leave the index.
        cached = self.git_dir / "warm-index"
        try:
            pending = self._git("ls-files", "--modified", "--others", "--exclude-standard", "-z", warm=True)
            ignored = self._git("ls-files", "--cached", "--ignored", "--exclude-standard", "-z", warm=True)
            if ignored:
                for batch in self._batches(["update-index", "--force-remove", "--"], ignored.split("\0")[:-1]):
                    self._git(*batch, warm=True)
            cached.replace(self.git_dir / "index")
            return pending
        except (SnapshotError, OSError):
            cached.unlink(missing_ok=True)
            self._check_expired()
            return None

    def _pack_first_snapshot(self, message: str, files: list[str]) -> bool:
        """Import ordinary files in one pack instead of creating a loose object per file on Windows."""
        branch = self._git("symbolic-ref", "HEAD").strip()
        body = message.encode("utf-8")
        checked_directories = {self.workdir}
        with tempfile.TemporaryFile() as stream:
            stream.write(f"commit {branch}\ncommitter freehand <freehand@localhost> {int(time.time())} +0000\n"
                         f"data {len(body)}\n".encode())
            stream.write(body + b"\n")
            for path in files:
                file = self.workdir / path
                try:
                    for parent in file.parents:
                        if parent in checked_directories:
                            break
                        if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            return False
                        checked_directories.add(parent)
                    mode = file.lstat()
                    if not stat.S_ISREG(mode.st_mode) or mode.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        return False
                    with file.open("rb") as source:
                        content = source.read(MAX_FILE_BYTES + 1)
                except OSError:
                    return False
                if len(content) > MAX_FILE_BYTES:
                    return False
                quoted = json.dumps(path, ensure_ascii=False)
                stream.write(f"M 100644 inline {quoted}\ndata {len(content)}\n".encode())
                stream.write(content + b"\n")
            stream.write(b"\ndone\n")
            stream.seek(0)
            # Preserve the exact bytes subsequent checkpoints will see in this private repository.
            self._git("config", "core.autocrlf", "false")
            self._git("-c", "fastimport.unpackLimit=0", "fast-import", "--quiet", "--done", stream=stream)
            self._git("read-tree", "HEAD")
        return True

    def _freehand_paths_in_workdir(self) -> list[str]:
        """Freehand's own folders when they are inside the working directory, as gitignore-style patterns.

        A working directory that contains the snapshot store would otherwise snapshot the store itself: every
        checkpoint stores the previous checkpoint's objects, and the repository grows without bound (and each
        checkpoint copies it again). Files Freehand keeps are never part of what a person edits."""
        try:
            from freehand.runtime.auth import home
        except ImportError:                          # pragma: no cover  (the runtime copied without its package)
            home = None
        patterns = []
        for folder in (home() if home else None, self.git_dir):
            if folder is None:
                continue
            try:
                relative = folder.resolve().relative_to(self.workdir.resolve())
            except (ValueError, OSError):
                continue
            if str(relative) in (".", ""):
                continue
            pattern = f"/{relative.as_posix().rstrip('/')}/"
            if pattern not in patterns:
                patterns.append(pattern)
        return patterns

    def _exclude_freehand_files(self) -> None:
        patterns = self._freehand_paths_in_workdir()
        if not patterns:
            return
        path = self.git_dir / "info" / "exclude"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            known = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            known = []
        missing = [p for p in patterns if p not in known]
        if missing:
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write("\n".join(missing) + "\n")

    def _borrow_objects(self) -> None:
        """In a git repository: read the project's objects instead of storing a copy (never written to)."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        try:
            command = host.git_command(*GIT_OPTIONS, "rev-parse", "--git-common-dir", cwd=self.workdir)
            out = subprocess.run(command, cwd=self.workdir, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=TIMEOUT_S, env=env, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return
        common = out.stdout.strip() if out.returncode == 0 else ""
        objects = (self.workdir / common).resolve() / "objects" if common else None
        if objects and objects.is_dir() and objects.resolve() != (self.git_dir / "objects").resolve():
            (self.git_dir / "objects" / "info").mkdir(parents=True, exist_ok=True)
            (self.git_dir / "objects" / "info" / "alternates").write_text(
                str(objects) + "\n", encoding="utf-8", newline="\n")

    def _has_commit(self, path: str) -> bool:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        folder = self.workdir / path
        try:
            command = host.git_command(*GIT_OPTIONS, "rev-parse", "--verify", "-q", "HEAD", cwd=folder)
            return subprocess.run(command, cwd=folder,
                                  capture_output=True, timeout=TIMEOUT_S, env=env,
                                  stdin=subprocess.DEVNULL).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    def _skipped_paths(self, warm: bool, pending: str | None) -> tuple[list[str], list[str]]:
        """Only a real turn may permanently exclude a large file; it might shrink before the first send.
        Returns the paths to leave out (untracked nested repositories and large files) and the remaining small
        untracked file paths for a first pack."""
        big, nested, groups = [], [], {}
        raw = pending if pending is not None else self._git("ls-files", "--others", "--exclude-standard", "-z")
        for path in raw.split("\0"):
            self._check_expired()
            if path.endswith("/"):
                nested.append(path)
            elif path:
                groups.setdefault(Path(path).parent, []).append(path)
        for parent, paths in groups.items():
            if host.IS_WINDOWS and len(paths) >= 8:
                # On Windows the directory enumeration has size information for ordinary files.
                wanted = {Path(path).name: path for path in paths}
                try:
                    with os.scandir(self.workdir / parent) as items:
                        for item in items:
                            path = wanted.get(item.name)
                            if path and item.stat().st_size > MAX_FILE_BYTES:
                                big.append(path)
                except OSError:
                    pass
                else:
                    continue
            for path in paths:
                try:
                    if (self.workdir / path).stat().st_size > MAX_FILE_BYTES and path not in big:
                        big.append(path)
                except OSError:
                    continue
        self._check_expired()
        # An unborn nested repository cannot be a gitlink. Skip it only until it has a commit.
        unborn = [p for p in nested if not self._has_commit(p)]
        if warm:
            return unborn + big, []
        if big:
            if pending is not None:
                # A file staged during warm-up may have grown past the limit while the user was typing.
                for batch in self._batches(["update-index", "--force-remove", "--"], big):
                    self._git(*batch)
            with open(self.git_dir / "info" / "exclude", "a", encoding="utf-8", newline="\n") as f:
                f.write("".join("/" + _literal(p) + "\n" for p in big))
        self.left_out = getattr(self, "left_out", 0) + len(big)
        large = set(big)
        files = [path for paths in groups.values() for path in paths if path not in large] \
            if pending is None and not nested else []
        return unborn, files

    def checkpoint_async(self, label: str, then: Any, lock: Any = None, *,
                         after: threading.Event | None = None) -> CheckpointGate:
        """checkpoint() in a thread of its own, so a turn's first model call does not wait for it; *then* gets the
        commit. The gate's done event is set once both are done: the agent runs no command before
        (Agent.tools_gate), and a first command waits at most TOOL_WAIT_S for the scan."""
        gate = CheckpointGate(self, then)
        # Reserve before scheduling: a reply can finish even before the worker gets its first timeslice.
        guard = contextlib.ExitStack()
        # Deletion needs the exclusive lock. Wake waiters only after the shared lock is released (LIFO).
        guard.callback(gate.done.set)
        guard.enter_context(session.checkpointing(self.index.parent))

        def run() -> None:
            with guard:
                self._worker.gate = gate
                commit = None
                try:
                    if after is not None:
                        after.wait()
                    with lock if lock is not None else contextlib.nullcontext():
                        if not gate.expired:
                            commit = self.checkpoint(label)
                finally:
                    with gate.lock:
                        if not gate.recorded:
                            gate.finish(commit)

        try:
            threading.Thread(target=run, name="freehand-snapshot", daemon=True).start()
        except BaseException:
            guard.close()
            raise
        return gate

    def checkpoint(self, label: str) -> str | None:
        """Record the files as they are before a turn. Returns the commit, or None when undo is unavailable."""
        if self._permanent_disabled:
            return None
        gate = getattr(self._worker, "gate", None)
        try:
            with self._locked():
                commit = self._commit(f"before: {label[:200]}", list_left_out=True)
                entries = self.entries()
                # Do not race a cancelled turn into the undo history. Never take this lock during the file scan.
                with gate.lock if gate else contextlib.nullcontext():
                    if gate and gate.expired:
                        return None
                    entry = {"commit": commit, "label": label[:200], "time": time.time(),
                             "owner": self.index.parent.name}
                    # Remember an existing writer even if it crashes before recording the end of its turn.
                    active = [other["commit"] for other in self._other_turns(active_only=True)
                              if not other.get("end")]
                    if active:
                        entry["overlap"] = active
                    entries.append(entry)
                    self._save(entries)
                    self._consecutive_timeouts = 0
                    self.disabled = None
                    if gate:
                        gate.finish(commit)
        except (OSError, SnapshotError) as exc:
            with gate.lock if gate else contextlib.nullcontext():
                if gate and gate.expired:
                    return None
                self._consecutive_timeouts = (self._consecutive_timeouts + 1
                                              if isinstance(exc, SnapshotTimeout) else 0)
                if self._consecutive_timeouts >= 2:
                    self._permanent_disabled = True
                reason = "for this session" if self._permanent_disabled else "until the next checkpoint succeeds"
                self.disabled = f"undo is off {reason}: {exc}"
            return None
        return commit

    def discard(self, commit: str) -> None:
        """A stopped scan may finish after a newer turn has already begun."""
        with self._locked():
            entries = self.entries()
            kept = [e for e in entries if e.get("commit") != commit or e.get("end")]
            if len(kept) != len(entries):
                self._save(kept)

    def drop(self, commit: str) -> bool:
        """Forget one checkpoint, under the lock so a checkpoint another process adds meanwhile is not lost."""
        with self._locked():
            entries = self.entries()
            kept = [entry for entry in entries if entry.get("commit") != commit]
            if len(kept) == len(entries):
                return False
            self._save(kept)
            return True

    def _keep_tree(self, tree: str) -> None:
        # Git GC cannot see snapshots.json. Only durable boundaries and overwrite backups need a ref.
        self._git("update-ref", f"refs/freehand/trees/{tree}", tree)

    def finish(self, commit: str, end: str | None = None) -> str:
        """Freeze the first end boundary even when reporting changes is retried."""
        with self._locked():
            entries = self.entries()
            for entry in reversed(entries):
                if entry["commit"] == commit:
                    if entry.get("end"):
                        return entry["end"]
                    end = end or self._capture()
                    self._keep_tree(end)
                    entry.update(end=end, end_time=time.time())
                    self._save(entries)
                    return end
            raise SnapshotError("This checkpoint was discarded before the turn ended.")

    def _other_turns(self, *, active_only: bool = False) -> Iterator[dict[str, Any]]:
        for index in self.index.parent.parent.glob("*/snapshots.json"):
            if index == self.index:
                continue
            if active_only and not host.is_locked(host.session_lock_path(index.parent)):
                continue
            try:
                cfg = json.loads(host.read_text_retry(index.parent / "config.json"))
                if not isinstance(cfg, dict) or Path(cfg.get("workdir") or "/").resolve() != self.workdir.resolve():
                    continue
                others = json.loads(host.read_text_retry(index))
            except (OSError, ValueError, TypeError):
                continue
            if isinstance(others, list):
                for other in others:
                    if isinstance(other, dict) and other.get("owner") == index.parent.name and other.get("commit"):
                        yield other

    def plan(self, entries: list[dict[str, Any]]) -> tuple[str, list[tuple[str, str, Any, str]]] | None:
        """What going back before *entries* (oldest first) does to each file they changed, as (path, how, result,
        source). The turns' own edits are taken back newest first, as `git revert` would, so what changed between
        and after them stays. *how*: "restore" (no one else touched it), "kept" (taken back around someone else's
        change), "conflict" (someone changed the same lines; *result* is then the file before the first turn),
        "blocked" (files that an overwrite could not give back sit where the file is to return).
        *result*: (mode, object) from commit *source*, merged bytes, or None (no file). Also returns the tree of
        the files now. None for older checkpoints without an end boundary."""
        if not entries or not all(e.get("end") for e in entries):
            return None  # Older snapshots have no end boundary; their original semantics are retained.
        if any(e.get("owner", self.index.parent.name) != self.index.parent.name for e in entries):
            raise SnapshotError("File checkpoints inherited from a parent conversation are read-only.")
        first, last = entries[0], entries[-1]
        # Checkpoints can overlap across processes. A whole-folder snapshot cannot establish authorship then.
        owned_commits = {e["commit"] for e in entries}
        active = {commit for e in entries for commit in e.get("overlap", [])}
        for other in self._other_turns():
            if other["commit"] in owned_commits:
                continue
            start = other.get("time", 0)
            # An abandoned checkpoint is not an infinite interval. Its own undo still requires a known end.
            end = other.get("end_time", start)
            if other["commit"] in active or (start < last["end_time"] and end > first["time"]):
                raise SnapshotError("Another session overlapped this turn in the same folder. Authorship is "
                                    "ambiguous; review the diff and restore individual changes in Git, or use "
                                    "separate worktrees for parallel work.")
        now = self._capture()
        owned = sorted({p for e in entries for _, p in self._pairs(self._git(
            "diff", "--name-status", "--no-renames", "-z", e["commit"], e["end"]))})
        trees = {c: self._tree(c, owned) for c in {now, *(e[k] for e in entries for k in ("commit", "end"))}}
        out = []
        for path in owned:
            result: Any = trees[now].get(path)
            how, source = "restore", now
            for entry in reversed(entries):
                before, after = trees[entry["commit"]].get(path), trees[entry["end"]].get(path)
                if before == after or before is None and self._was_left_out(entry["commit"], path):
                    continue
                if result == after:
                    result, source = before, entry["commit"]
                    continue
                merged = self._merge(result, after, before)
                if merged is None:
                    how, source = "conflict", first["commit"]
                    result = trees[source].get(path)
                    break
                result, how = merged, "kept"
            unchanged = (result == trees[now].get(path) or isinstance(result, bytes)
                         and result == self._text(trees[now].get(path)))
            if not unchanged:
                out.append((path, how, result, source))
        # A folder, or a file left out of snapshots, can sit where a file is to come back. The tree does not list it,
        # so the comparison above takes the path for empty; putting the file back would delete it.
        removed = [self.workdir / path for path, _, result, _ in out if result is None]
        out = [(path, self._in_the_way(self.workdir, self.workdir / path, removed) or how, result, source)
               if result is not None and path not in trees[now] else (path, how, result, source)
               for path, how, result, source in out]
        return now, out

    @staticmethod
    def _in_the_way(root: Path, target: Path, removed: list[Path]) -> str | None:
        """What *target* is to a file coming back there: "conflict" for an empty folder, which an overwrite loses
        nothing by deleting; "blocked" when it is or holds a file not among those being removed anyway, since the
        files put back after an overwrite are those of the tree, and these are not in it under that path."""
        if not os.path.lexists(target):
            return None
        try:
            safepath.check_within(root, target)
        except safepath.OutsideRoot:
            return "conflict"                   # a link on the way: the restore refuses that itself, and says so
        if target.is_dir() and not host.is_link(target):
            found = [Path(folder) / name for folder, dirs, files in os.walk(target)
                     for name in files + [d for d in dirs if host.is_link(Path(folder) / d)]]
            if not found:
                return "conflict"
        else:
            found = [target]
        going = set()
        for path in removed:
            try:
                info = os.lstat(path)
            except OSError:
                continue
            going.add((info.st_dev, info.st_ino))
        # By file identity, so that undoing a rename in case only, where case is ignored, is not a conflict.
        return "blocked" if any((info.st_dev, info.st_ino) not in going for info in map(os.lstat, found)) else None

    def _tree(self, commit: str, paths: list[str]) -> dict[str, tuple[str, str]]:
        """path -> (mode, object id) in *commit*, for those of *paths* it has."""
        wanted, found = set(paths), {}
        for args in self._batches(["--literal-pathspecs", "ls-tree", "-r", "-z", "--full-tree", commit, "--"], paths):
            rows = self._git(*args)
            for row in rows.split("\0"):
                meta, _, path = row.partition("\t")
                if path in wanted:
                    mode, _, oid = meta.split(" ")
                    found[path] = (mode, oid)
        return found

    def _blob(self, oid: str) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        command = host.git_command(*GIT_OPTIONS, f"--git-dir={self.git_dir}", "cat-file", "blob", oid, cwd=self.workdir)
        out = subprocess.run(command, capture_output=True, stdin=subprocess.DEVNULL, timeout=TIMEOUT_S, env=env)
        if out.returncode != 0:
            raise SnapshotError(out.stderr.decode("utf-8", "replace").strip()[:500])
        return out.stdout

    def _text(self, version: Any) -> bytes | None:
        """A version's bytes when lines can be merged: not absent, binary, a link or a nested repository."""
        if isinstance(version, tuple):
            version = self._blob(version[1]) if version[0] in ("100644", "100755") else None
        return version if isinstance(version, bytes) and b"\0" not in version else None

    def _merge(self, ours: Any, base: Any, theirs: Any) -> bytes | None:
        """*ours* with the change from *base* to *theirs* applied, or None when they overlap."""
        texts = [self._text(v) for v in (ours, base, theirs)]
        if any(t is None for t in texts):
            return None
        with tempfile.TemporaryDirectory(prefix="freehand-merge-") as tmp:
            names = []
            for name, data in zip(("current", "turn-end", "turn-start"), texts):
                (Path(tmp) / name).write_bytes(data)
                names.append(str(Path(tmp) / name))
            try:
                command = host.git_command(*GIT_OPTIONS, "merge-file", "-p", *names, cwd=self.workdir)
                out = subprocess.run(command, capture_output=True, timeout=TIMEOUT_S, stdin=subprocess.DEVNULL)
            except (OSError, subprocess.SubprocessError):
                return None
        return out.stdout if out.returncode == 0 else None

    def changes_since(self, commit: str, now: str | None = None) -> list[tuple[str, str]]:
        """(status, path) for every file that differs between *commit* and the files now: A added, M modified,
        D deleted since the checkpoint. A file the checkpoint left out is not one that was added."""
        return [(status, path) for status, path in self._changes(commit, now or self._capture())
                if status != "A" or not self._was_left_out(commit, path)]

    def _changes(self, commit: str, now: str) -> list[tuple[str, str]]:
        return self._pairs(self._git("diff", "--name-status", "--no-renames", "-z", commit, now))

    def diff(self, commit: str, to: str | None = None, max_chars: int = 400_000, path: str = "",
             paths: list[str] | None = None) -> dict[str, Any]:
        """What changed between *commit* and *to* (the files now when None): each file with its status and line
        counts, and the unified diff (cut at *max_chars*). *path* narrows it to a file or a folder."""
        spec = ["--", *(f":(literal){p}" for p in ([path] if path else paths or []))]
        with self._locked():
            to = to or self._capture()
            status = dict(reversed(pair) for pair in self._pairs(
                self._git("diff", "--name-status", "--no-renames", "-z", commit, to, *spec)))
            # Git Bash often writes LF into a CRLF checkout. Show the edited lines, not a rewrite of the file.
            # If ignoring CR would hide a changed file entirely, keep the exact diff instead.
            for options in (("--ignore-cr-at-eol",), ()):
                stats = self._git("diff", "--numstat", "--no-renames", "-z", *options, commit, to, *spec)
                if stats.count("\0") == len(status):
                    break
            files = []
            for row in stats.split("\0"):
                added, _, rest = row.partition("\t")
                deleted, _, path = rest.partition("\t")
                if path:
                    files.append({"path": path, "status": status.get(path, "M"), "binary": added == "-",
                                  "added": int(added) if added.isdigit() else 0,
                                  "deleted": int(deleted) if deleted.isdigit() else 0})
            patch = (self._git("diff", "--no-renames", "--no-color", "--no-ext-diff", "--unified=3", *options,
                               commit, to, *spec) if max_chars else "")
        cut = len(patch) > max_chars
        return {"commit": commit, "to": to, "files": files, "patch": patch[:max_chars], "cut": cut}

    @staticmethod
    def _pairs(out: str) -> list[tuple[str, str]]:
        parts = [p for p in out.split("\0") if p]
        return [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]

    def undo(self, require_end: bool = False, force: bool = False, *, review: str | None = None,
             expected: tuple[str, str] | None = None) -> tuple[dict[str, Any], list[tuple[str, str]]] | None:
        """Take back the last turn's edits and drop its checkpoint. Returns (checkpoint, changes), or None."""
        with self._locked():
            entries = self.entries()
            if expected and (not entries or expected[0] != entries[-1]["commit"]):
                raise StalePreview()
            if not entries:
                return None
            last = entries[-1]
            planned = self.plan([last])
            if require_end and planned is None:
                raise SnapshotError(MISSING_END)
            changes = (self._restore(last["commit"]) if planned is None else
                       self._apply(*planned, [last], force, review, expected[1] if expected else None))
            self._save(entries[:-1])
        return last, changes

    def preview_restore_to(self, commit: str) -> list[dict[str, Any]]:
        return self.review_restore_to(commit)[0]

    def review_restore_to(self, commit: str) -> tuple[list[dict[str, Any]], str]:
        """What rewinding to *commit* would do to each file, without doing it: its status and line counts, and
        whether someone else's change in it is "kept" or in "conflict" with the turns' own edits."""
        with self._locked():
            entries = self.entries()
            at = self._checkpoint_index(commit, entries)
            planned = self.plan(entries[at:])
            if planned is None:
                raise SnapshotError(MISSING_END)
            now, steps = planned
            current = self._tree(now, [path for path, *_ in steps])
            blocked = {path for path, how, _, _ in steps if how == "blocked"}
            self._check_restore([(_status(current.get(path), result), path) for path, _, result, _ in steps
                                 if path not in blocked])
            stats: dict[str, dict[str, Any]] = {}
            for source in {source for _, how, result, source in steps if not isinstance(result, bytes)}:
                paths = [path for path, _, result, s in steps if s == source and not isinstance(result, bytes)]
                stats.update({f["path"]: f for f in self.diff(now, source, max_chars=0, paths=paths)["files"]})
            files = []
            for path, how, result, _ in steps:
                row = {"path": path, "status": _status(current.get(path), result), "kept": how == "kept",
                       "conflict": how in ("conflict", "blocked"), "binary": False, "added": 0, "deleted": 0}
                if isinstance(result, bytes):
                    old = self._text(current.get(path)) or b""
                    row.update(zip(("added", "deleted"), _counts(old, result)))
                elif path in stats:
                    row.update({k: stats[path][k] for k in ("binary", "added", "deleted")})
                files.append(row)
            return files, self._review(entries[at:], steps, current)

    @staticmethod
    def _review(entries: list[dict[str, Any]], steps: list[tuple[str, str, Any, str]],
                current: dict[str, Any]) -> str:
        # New private commits can describe identical files. Bind the decision to contents and turn boundaries.
        versions = [(path, how, current.get(path)) for path, how, _, _ in steps]
        return hashlib.sha256(json.dumps([entries, versions], sort_keys=True).encode()).hexdigest()

    def restore_to(self, commit: str, require_end: bool = False, force: bool = False,
                   *, review: str | None = None) -> list[tuple[str, str]]:
        """Rewind: take back the edits of the turns from *commit* on, which and the later checkpoints are dropped.
        A change someone else made to the same lines stops it (SnapshotConflict) unless *force*; the files as they
        were are then in `overwritten` for restore_paths()."""
        with self._locked():
            entries = self.entries()
            at = self._checkpoint_index(commit, entries)
            planned = self.plan(entries[at:])
            if require_end and planned is None:
                raise SnapshotError(MISSING_END)
            changes = (self._restore(commit) if planned is None else
                       self._apply(*planned, entries[at:], force, review))
            self._save(entries[:at])
        return changes

    def _apply(self, now: str, steps: list[tuple[str, str, Any, str]], entries: list[dict[str, Any]],
               force: bool, review: str | None, expected: str | None = None) -> list[tuple[str, str]]:
        blocked = [path for path, how, _, _ in steps if how == "blocked"]
        if blocked:
            raise SnapshotBlocked(blocked)
        if expected is not None and (not expected or self._changes(expected, now)):
            raise StalePreview()
        current = self._tree(now, [path for path, *_ in steps])
        revision = self._review(entries, steps, current)
        conflicts = [path for path, how, _, _ in steps if how == "conflict"]
        changes = [(_status(current.get(path), result), path) for path, _, result, _ in steps]
        # Checking the disk paths comes before a stale preview: a link on the way would carry a forced restore out
        # of the working folder, and that is refused regardless of the confirmation token.
        self._check_restore(changes)
        if (force or review is not None) and review != revision:
            raise StalePreview()
        if conflicts and not force:
            raise SnapshotConflict(conflicts, revision)
        by_source: dict[str, list[str]] = {}
        for path, _, result, source in steps:
            if result is not None and not isinstance(result, bytes):
                by_source.setdefault(source, []).append(path)
        plan = [args for source, paths in by_source.items() for args in self._checkout_plan(source, paths)]
        if conflicts:
            self._keep_tree(now)
        self._prepare_paths(changes)
        for path, _, result, _ in steps:
            if isinstance(result, bytes):
                safepath.write_bytes(self.workdir, self.workdir / path, result)
        for args in plan:
            self._git(*args)
        # The files as they were, should the person want back what the overwrite replaced.
        self.overwritten = (now, conflicts) if conflicts else None
        self._replacement = {p: result for p, how, result, _ in steps if how == "conflict" and result}
        return changes

    def restore_paths(self, commit: str, paths: list[str], *, expected: str | None = None) -> list[tuple[str, str]]:
        """Put back only *paths*, of the files that changed since *commit*; the checkpoint stays."""
        return self.restore_selected(commit, paths, expected=expected)[1]

    def restore_selected(self, commit: str, paths: list[str], *, expected: str | None = None,
                         anchor: str | None = None) -> tuple[str, list[tuple[str, str]]]:
        """Return the pre-restore snapshot too, so recovery can use exactly the version we checked."""
        wanted = set(paths)
        with self._locked():
            now = self._capture()
            if expected is not None:
                entries = self.entries()
                if not entries or entries[-1]["commit"] != commit or not expected:
                    raise StalePreview()
                owner = self.index.parent.name
                if not entries[-1].get("end"):
                    raise SnapshotError(MISSING_END)
                if entries[-1].get("owner", owner) != owner:
                    raise SnapshotError("Only completed turns from this conversation can restore files.")
                if self._tree(expected, paths) != self._tree(now, paths):
                    raise StalePreview()
            if anchor is not None and self._tree(anchor, paths) != self._tree(now, paths):
                raise SnapshotError("The selected files changed. Review the latest changes and try again.")
            if self.overwritten == (commit, paths) and self._tree(now, paths) != self._replacement:
                raise StalePreview()
            # A file the checkpoint left out is not one this turn added: changing .gitignore must not delete it.
            changes = [(status, path) for status, path in self._changes(commit, now)
                       if path in wanted and (status != "A" or not self._was_left_out(commit, path))]
            done = self._restore(commit, changes)
            if done:
                self._keep_tree(now)
            return now, done

    def restore(self, commit: str) -> list[tuple[str, str]]:
        """Put back every file that changed since *commit*. Returns those changes."""
        with self._locked():
            return self._restore(commit)

    def _check_restore(self, changes: list[tuple[str, str]]) -> None:
        """Verify the entire disk footprint before removing anything. Git omits ignored files and empty folders."""
        removals = {self.workdir / name for status, name in changes if status == "A"}
        parents = {p for target in removals for p in target.parents}

        def inspect(path: Path) -> int:
            try:
                info = path.lstat()
            except (FileNotFoundError, NotADirectoryError):
                return 0
            if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return stat.S_IFLNK
            return info.st_mode

        def refuse(path: Path) -> None:
            name = path.relative_to(self.workdir).as_posix()
            raise SnapshotError(f"Cannot replace {name}: it is outside the reviewed changes. "
                                "No files were changed; checkpoints were kept.")

        def check(directory: Path) -> None:
            try:
                (directory / ".git").lstat()
            except (FileNotFoundError, NotADirectoryError):
                return
            path = directory.relative_to(self.workdir).as_posix()
            raise SnapshotError(f"Cannot restore files: nested Git repository at {path}. "
                                "The checkpoint does not contain its files or history. "
                                "No files were changed; checkpoints were kept. "
                                "Restore other files individually or use Git for this repository.")

        def unreadable(error: OSError) -> None:
            raise error

        checked: set[Path] = set()
        for _, path in changes:
            target = self.workdir / path
            # Every path is checked before anything changes: a link on the way would carry the restore out of
            # the working folder, so the whole restore is refused rather than done in part.
            try:
                safepath.check_within(self.workdir, target)
            except safepath.OutsideRoot:
                raise SnapshotError(f"Cannot restore files: {path} is reached through a link or lies outside "
                                    f"{self.workdir}. No files were changed; checkpoints were kept.") from None
        try:
            for status, path in changes:
                target = self.workdir / path
                # Old file paths can now be inside a repository, even when that repository is not selected.
                for parent in reversed(target.relative_to(self.workdir).parents):
                    parent = self.workdir / parent
                    if parent == self.workdir or parent in checked:
                        continue
                    mode = inspect(parent)
                    if mode and not stat.S_ISDIR(mode) and parent not in removals:
                        refuse(parent)
                    check(parent)
                    checked.add(parent)
                mode = inspect(target)
                if stat.S_ISDIR(mode):
                    extra = None
                    for directory, dirs, files in os.walk(target, onerror=unreadable, followlinks=False):
                        folder = Path(directory)
                        check(folder)
                        for name in dirs[:]:
                            child = folder / name
                            if not stat.S_ISDIR(inspect(child)):
                                dirs.remove(name)
                                files.append(name)
                            elif child not in parents:
                                extra = child
                        for name in files:
                            if folder / name not in removals:
                                refuse(folder / name)
                    if extra:
                        refuse(extra)
                elif mode and status == "D":
                    refuse(target)
        except OSError as exc:
            raise SnapshotError(f"Cannot check restore paths: {exc}. "
                                "No files were changed; checkpoints were kept.") from None

    def _remove(self, path: str) -> None:
        target = self.workdir / path
        try:
            try:
                safepath.remove(self.workdir, target)
            except PermissionError:
                if os.name != "nt" or safepath.is_link(target) or target.is_dir():
                    raise
                target.chmod(stat.S_IWRITE)
                safepath.remove(self.workdir, target)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SnapshotError(f"Cannot remove {path} while undoing: {exc}") from None
        parent = target.parent
        while (parent != self.workdir and not safepath.is_link(parent) and parent.is_dir()
               and not any(parent.iterdir())):
            parent.rmdir()
            parent = parent.parent

    def _prepare_paths(self, changes: list[tuple[str, str]]) -> None:
        # Remove named children before writing a file in place of their directory. Never recursively delete a tree.
        for status, path in changes:
            if status == "A":
                self._remove(path)
        for status, path in changes:
            target = self.workdir / path
            if status != "A" and target.is_dir() and not safepath.is_link(target):
                try:
                    target.rmdir()
                except OSError as exc:
                    raise SnapshotError(f"Cannot replace directory {path}: {exc}") from None

    def _checkout(self, commit: str, paths: list[str]) -> None:
        for args in self._checkout_plan(commit, paths):
            self._git(*args)

    def _restore(self, commit: str, changes: list[tuple[str, str]] | None = None) -> list[tuple[str, str]]:
        selected = changes is not None
        if changes is None:
            changes = self.changes_since(commit)
        self._check_restore(changes)
        if selected:
            for status, path in changes:
                target = self.workdir / path
                if not safepath.is_link(target) and target.is_dir():
                    raise SnapshotError(f"Cannot restore {path}: a folder is in the way. No files were changed.")
                if status == "D" and os.path.lexists(target):
                    raise SnapshotError(f"Cannot restore {path}: the current file is not in the snapshot.")
        plan = self._checkout_plan(commit, [path for status, path in changes if status != "A"])
        self._prepare_paths(changes)
        for args in plan:
            self._git(*args)
        return changes


def _status(now: Any, result: Any) -> str:
    """As changes_since() says it: A (the file is there now, and goes), D (it is not, and comes back), M."""
    return "D" if now is None else "A" if result is None else "M"


def _counts(old: bytes, new: bytes) -> tuple[int, int]:
    added = deleted = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(),
                                                      autojunk=False).get_opcodes():
        deleted += (i2 - i1) if op in ("replace", "delete") else 0
        added += (j2 - j1) if op in ("replace", "insert") else 0
    return added, deleted


def _literal(path: str) -> str:
    """A path as a gitignore pattern that matches only itself."""
    out = "".join("\\" + ch if ch in "*?[]\\!#" else ch for ch in path)
    return out[:-1] + "\\ " if out.endswith(" ") else out
