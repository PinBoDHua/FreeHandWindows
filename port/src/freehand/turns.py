"""Keep the message index and the file checkpoint inside the accepted turn's session lock."""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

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
        self.started = True
        owner.fresh = False
        record = {"id": entry["message_id"], "pictures": entry.get("pictures", []), "items": at,
                  "commit": None, "text": self.text[:4000], "time": time.time()}
        records = owner.messages() + [record]
        owner.save_messages(records)
        result: list[str | None] = []
        label = (self.text.strip().splitlines() or [""])[0][:80]
        ready = snaps.checkpoint_async(label, result.append, lock=getattr(owner, "snap_lock", None))
        owner._last_snap = agent.tools_gate = ready
        tools = agent.meta["tool_calls"]
        skipped = False
        try:
            if self.accepted:
                self.accepted(entry)
            yield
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
                        if result and result[0]:
                            snaps.discard(result[0])
                    except (OSError, SnapshotError) as exc:
                        snaps.disabled = f"Could not discard the interrupted checkpoint: {exc}"
                    finally:
                        done.set()

                if ready.is_set():
                    discard()
                else:
                    threading.Thread(target=discard, name="freehand-discard-snapshot", daemon=True).start()
            else:
                ready.wait()
                if result and result[0]:
                    commit = result[0]
                    try:
                        end = snaps.finish(commit)
                    except (OSError, SnapshotError) as exc:
                        snaps.disabled = f"Could not save the end of the turn: {exc}"
                        end = None
                    record["commit"] = commit
                    owner.save_messages(records)
                    report = getattr(owner, "report_changes", None)
                    if end and report:
                        try:
                            report(commit, end)
                        except (OSError, SnapshotError):
                            pass  # A missing journal summary must not invalidate a completed turn.
