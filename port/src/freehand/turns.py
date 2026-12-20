"""Keep the message index and the file checkpoint inside the accepted turn's session lock."""
from __future__ import annotations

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
    def __init__(self, owner: Any, text: str, accepted: Callable[[dict[str, Any]], None] | None = None):
        self.owner, self.text, self.accepted = owner, text, accepted
        self.started = False

    @contextmanager
    def __call__(self, at: int, entry: dict[str, Any]) -> Iterator[None]:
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

        record = {"id": entry["message_id"], "pictures": entry.get("pictures", []), "items": at,
                  "commit": None, "text": self.text[:4000], "time": time.time()}
        with lock:
            records = read_messages()
            slot = len(records)
            save_messages(records + [record])
        label = (self.text.strip().splitlines() or [""])[0][:80]
        state: dict[str, Any] = {}

        def save_commit(commit: str) -> None:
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
            finish = None
            with lock:
                state["commit"] = commit
                if commit and state.get("finished_text"):
                    save_commit(commit)
                    finish = commit
            if finish:
                finish_end(finish)

        def finish_text() -> None:
            # No command ran, so later edits are never this turn's: its checkpoint ends at its own tree.
            with lock:
                state["finished_text"] = True
                commit = state.get("commit")
                if commit:
                    save_commit(commit)
            if commit:
                finish_end(commit)

        # Consecutive replies may finish before their checkpoints. Keep checkpoints in order without delaying
        # the next model call; commands still wait for their own checkpoint.
        previous = owner._last_snap
        ready = snaps.checkpoint_async(label, record_done, lock=getattr(owner, "snap_lock", None), after=previous)
        owner._last_snap = agent.tools_gate = ready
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
            skipped = not ready.is_set() or agent.meta["tool_calls"] == tools
            raise
        finally:
            agent.tools_gate = None
            if skipped:
                done = owner._last_snap = threading.Event()

                def discard() -> None:
                    try:
                        ready.wait()
                        commit = state.get("commit")
                        if commit:
                            snaps.discard(commit)
                    except (OSError, SnapshotError) as exc:
                        snaps.disabled = f"Could not discard the interrupted checkpoint: {exc}"
                    finally:
                        done.set()

                if ready.is_set():
                    discard()
                else:
                    threading.Thread(target=discard, name="freehand-discard-snapshot", daemon=True).start()
            elif not completed or agent.meta["tool_calls"] > tools:
                ready.wait()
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
            else:
                finish_text()
