"""Keep the message index and the file checkpoint inside the accepted turn's session lock."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from freehand import session
from freehand.runtime import host
from freehand.runtime.agent import Cancelled
from freehand.snapshots import SnapshotError


class Turn:
    def __init__(self, owner: Any, text: str, accepted: Callable[[dict[str, Any]], None] | None = None, *,
                 wait_text: bool = False):
        self.owner, self.text, self.accepted, self.wait_text = owner, text, accepted, wait_text
        self.started = False
        self.gate: Any = None

    @contextmanager
    def __call__(self, at: int, entry: dict[str, Any] | None) -> Iterator[None]:
        owner = self.owner
        agent, snaps = owner.agent, owner.snaps
        lock = owner.lock
        directory = owner.dir
        self.started = True
        owner.fresh = False

        def read_messages() -> list[dict[str, Any]]:
            try:
                return json.loads(host.read_text_retry(directory / "messages.json"))
            except (FileNotFoundError, ValueError):
                return []

        def save_messages(records: list[dict[str, Any]]) -> None:
            session.save_messages(directory, records)

        record = (None if entry is None else
                  {"id": entry["message_id"], "pictures": entry.get("pictures", []), "items": at,
                   "commit": None, "text": self.text[:4000], "time": time.time()})
        slot = -1
        if record is not None:
            with lock:
                records = read_messages()
                slot = len(records)
                save_messages(records + [record])
        label = (self.text.strip().splitlines() or [""])[0][:80]
        state: dict[str, Any] = {}

        def save_commit(commit: str) -> None:
            if record is None:              # a retried call is a file boundary, not a new rewindable message
                return
            records = read_messages()
            # Never write a late checkpoint's commit onto a later message at the same place.
            if slot < len(records) and records[slot].get("id") == record["id"] \
                    and records[slot].get("commit") != commit:
                records[slot]["commit"] = commit
                save_messages(records)

        def finish_end(commit: str) -> None:
            try:
                snaps.finish(commit, commit)
            except (OSError, SnapshotError) as exc:
                snaps.disabled = f"Could not save the end of the turn: {exc}"

        def record_done(commit: str | None) -> None:
            # Writes wait for the session lock: a fast text reply can finish its checkpoint after submit returns.
            with lock:
                state["commit"] = commit

        def settle_after(previous_settled: threading.Event | None, settled: threading.Event) -> None:
            if previous_settled is None or previous_settled.is_set():
                settled.set()
                return

            def wait_previous() -> None:
                previous_settled.wait()
                settled.set()

            threading.Thread(target=wait_previous, name="freehand-settle-snapshot", daemon=True).start()

        def finish_text_commit() -> None:
            with lock:
                commit = state.get("commit")
                if commit:
                    save_commit(commit)
            if commit:
                finish_end(commit)

        def finalize_text(ready: threading.Event, previous_settled: threading.Event | None,
                          settled: threading.Event, guard: contextlib.ExitStack) -> None:
            try:
                ready.done.wait()
                if previous_settled is not None:
                    previous_settled.wait()
                # The checkpoint lock keeps a deletion from racing the metadata write; the session lock keeps
                # undo, rewind and another Freehand from seeing the reply as done until its commit is recorded.
                with guard:
                    commit = None
                    if directory.is_dir():
                        with host.FileLock(host.session_lock_path(directory)):
                            if directory.is_dir():
                                with lock:
                                    commit = state.get("commit")
                                    if commit:
                                        save_commit(commit)
                    if commit:
                        finish_end(commit)
            except (OSError, SnapshotError) as exc:
                snaps.disabled = f"Could not save the end of the turn: {exc}"
            finally:
                settled.set()

        # Consecutive replies may finish before their checkpoints. Keep checkpoints in order without delaying
        # the next model call; commands still wait for their own checkpoint.
        previous = getattr(owner, "_last_checkpoint", None)
        previous_settled = getattr(owner, "_last_snap", None)
        ready = snaps.checkpoint_async(label, record_done, lock=getattr(owner, "snap_lock", None), after=previous)
        self.gate = ready
        owner._last_checkpoint = ready.done
        owner._last_snap = ready.done
        agent.tools_gate = ready
        tools = agent.meta["tool_calls"]
        skipped = False
        completed = False
        try:
            if self.accepted:
                self.accepted(entry)
            yield
            completed = True
        except (Cancelled, KeyboardInterrupt):
            # No command can have passed an unfinished gate. Don't wait on a slow initial scan to stop.
            skipped = not ready.done.is_set() or agent.meta["tool_calls"] == tools
            raise
        finally:
            agent.tools_gate = None
            if skipped:
                done = threading.Event()
                settled = threading.Event()
                owner._last_checkpoint, owner._last_snap = done, settled

                def discard() -> None:
                    try:
                        ready.done.wait()
                        commit = state.get("commit")
                        if commit:
                            snaps.discard(commit)
                    except (OSError, SnapshotError) as exc:
                        snaps.disabled = f"Could not discard the interrupted checkpoint: {exc}"
                    finally:
                        done.set()
                        settle_after(previous_settled, settled)

                if ready.done.is_set():
                    discard()
                else:
                    threading.Thread(target=discard, name="freehand-discard-snapshot", daemon=True).start()
            elif not completed or self.wait_text or agent.meta["tool_calls"] > tools:
                ready.done.wait()
                with lock:
                    commit = state.get("commit")
                    if commit:
                        save_commit(commit)
                if commit:
                    try:
                        end = snaps.finish(commit)
                    except (OSError, SnapshotError) as exc:
                        snaps.disabled = f"Could not save the end of the turn: {exc}"
                        end = None
                    report = getattr(owner, "report_changes", None)
                    if end and report:
                        try:
                            report(commit, end)
                        except (OSError, SnapshotError):
                            pass  # A missing journal summary must not invalidate a completed turn.
                settled = threading.Event()
                owner._last_snap = settled
                settle_after(previous_settled, settled)
            else:
                # No command ran, so later edits are never this turn's: its checkpoint ends at its own tree.
                settled = threading.Event()
                with lock:
                    commit = state.get("commit")
                    if commit:
                        save_commit(commit)
                    deferred = commit is None and not ready.done.is_set()
                    owner._last_snap = settled
                if deferred:
                    # A background checkpoint finishes its metadata under the session lock, before undo/rewind,
                    # another process, or a deletion can see it as done. Reserve its checkpoint lock now so a
                    # deletion cannot slip in before the background thread gets its first timeslice.
                    guard = contextlib.ExitStack()
                    guard.enter_context(session.checkpointing(directory))
                    try:
                        threading.Thread(target=finalize_text, args=(ready, previous_settled, settled, guard),
                                         name="freehand-finish-snapshot", daemon=True).start()
                    except BaseException:
                        guard.close()
                        settled.set()
                        raise
                else:
                    ready.done.wait()
                    if commit:
                        finish_end(commit)
                    settle_after(previous_settled, settled)
