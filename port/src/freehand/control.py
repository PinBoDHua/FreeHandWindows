"""A session driven by a program instead of the terminal interface: the web and desktop interface (server.py).

A Controller owns one session's Agent. It runs each turn in a thread, as the terminal interface does (a snapshot of
the files first, the environment and instructions in front of the first message, messages typed meanwhile delivered at
the model's next step), and reports what happens as plain dicts to whoever listens. What has happened before is read
back from the journal with history(), in the same shapes.
"""
from __future__ import annotations

import base64
import codecs
import contextlib
import json
import os
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterable, Iterator
from itertools import count
from pathlib import Path
from typing import Any, Callable, NamedTuple

from freehand import attachments, export, hooks, inputs, questions, session, turns, ui
from freehand.runtime import host
from freehand.runtime.agent import Agent, Cancelled, Resume, SessionBusy, image_part
from freehand.runtime.compaction import estimate as estimate_tokens
from freehand.snapshots import SnapshotError, Snapshots
from freehand.suggestions import Suggestions

try:
    import fcntl
except ImportError:  # Windows: no session lock to look at, and so no turn of another process to follow
    fcntl = None  # type: ignore[assignment]

OUTPUT_MAX = 20000            # characters of a command's output sent to an interface; the whole is in the session
TAIL_EVERY_S = 0.2            # how often a running command's output file is read for the interface
WATCH_EVERY_S = 0.5           # how often the journal is looked at for what another Freehand process does
IMAGES_MAX = attachments.IMAGES_MAX


def returned_image(name: str, data: bytes) -> dict[str, Any]:
    """One recovered image as the composer takes it back: its base64 and a data URL to show at once."""
    return {"name": name, "data": base64.b64encode(data).decode("ascii"),
            "url": (image_part(data) or {}).get("image_url")}



def doing(event: dict[str, Any], was: dict[str, Any] | None) -> dict[str, Any] | None:
    """What a turn is at after *event*: thinking, writing, running a command (its first line) or another tool,
    retrying, compacting; None once it ended. Events that say nothing new keep *was*.

    *label* is the description of the turn's latest step, kept while the model thinks between steps, as the
    conversation's own live line keeps it: what Activity shows, so it says what the conversation says."""
    kind = event.get("type")
    label = {"label": was["label"]} if was and was.get("label") else {}
    if kind in ("model_call", "reasoning", "tool_end", "retry_end"):
        return was if kind == "reasoning" and was and was["kind"] == "thinking" else {"kind": "thinking", **label}
    if kind == "text":
        return was if was and was["kind"] == "writing" else {"kind": "writing", **label}
    if kind == "tool_start":
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        description = args.get("description")
        description = " ".join(description.split())[:120] if isinstance(description, str) else ""
        line = description or next((ln.strip() for ln in str(args.get("command") or "").splitlines() if ln.strip()), "")
        if description:
            label = {"label": description}
        return ({"kind": "command", "text": line[:160], **label} if event.get("name") == "bash"
                else {"kind": "tool", "text": str(event.get("name") or ""), **label})
    if kind == "retry":
        return {"kind": "retrying", **label}
    if kind == "compaction_start":
        return {"kind": "compacting", **label}
    if kind in ("turn_end", "idle", "interrupt"):
        return None
    return was

class ControlError(Exception):
    """Something the person has to know about before a turn can start; the message is for them, *detail* (what a
    tool said) for a bug report."""

    def __init__(self, message: str = "", detail: str = "") -> None:
        super().__init__(message)
        self.detail = detail


def clip(text: str, limit: int = OUTPUT_MAX) -> str:
    if len(text) <= limit:
        return text
    return text[: limit // 2] + f"\n… {len(text) - limit:,} characters …\n" + text[-limit // 2:]


def edit_event(data: dict[str, Any], you: bool) -> dict[str, Any]:
    if data.get("viewed"):
        return {"type": "context_edit", "viewed": True, "note": ui.viewed_note(data["viewed"])}
    before, after = data.get("tokens_before"), data.get("tokens_after_est")
    return {"type": "context_edit", "you": you, "note": ui.edit_note(data),
            "tokens_before": before, "tokens_after": after}


class TurnStart(NamedTuple):
    offset: int
    line: int
    images: int
    preview: str = ""
    at: float = 0


class HistoryIndex:
    """Keep turn boundaries and a small parsed tail, never the (much larger) command outputs.

    Journal writes append, even a rewind. Image files from withdrawn messages still occupy their original slots.
    Older pages end at the next visible question, so a queued message and its work always travel together.
    """
    LINES = 420
    BYTES = 512 * 1024
    TURNS = 32

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.stamp: os.stat_result | None = None
        self.turns: list[TurnStart] = []
        self.tail: deque[tuple[int, dict[str, Any]]] = deque(maxlen=self.LINES)
        self.lines = self.images = 0

    def _extend(self, stream, stamp: os.stat_result) -> None:
        prev = self.stamp
        if prev and os.path.samestat(prev, stamp):
            if prev.st_size == stamp.st_size and prev.st_mtime_ns == stamp.st_mtime_ns:
                return
            if prev.st_size < stamp.st_size:
                stream.seek(prev.st_size)
        if not stream.tell():
            self.turns.clear()
            self.tail.clear()
            self.lines = self.images = 0
        self.stamp = None
        complete = True
        while (offset := stream.tell()) < stamp.st_size:
            raw = stream.readline(stamp.st_size - offset)
            if not raw:
                return
            if not raw.endswith(b"\n"):
                # A writer can still be finishing a record. Never cache that boundary.
                complete = False
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("kind") == "user":
                if not ev.get("queued") and not ev.get("context_only"):
                    preview = export.user_text(str(ev.get("text", "")))[:240]
                    self.turns.append(TurnStart(offset, self.lines, self.images, preview, ev.get("ts") or 0))
                self.images += int(ev.get("images") or 0)
            elif ev.get("kind") == "rewind":
                del self.turns[max(0, int(ev.get("users") or 0)):]
            self.lines += 1
            self.tail.append((offset, ev))
            while self.tail and stream.tell() - self.tail[0][0] > self.BYTES:
                self.tail.popleft()
        if complete:
            self.stamp = stamp

    def count(self, d: Path) -> int:
        """How many visible questions the journal has, extending the cached index only for appended records."""
        try:
            stream = (d / "log" / "journal.jsonl").open("rb")
        except FileNotFoundError:
            return 0
        with stream, self.lock:
            self._extend(stream, os.fstat(stream.fileno()))
            return len(self.turns)

    def page(self, d: Path, before: str = "", *, sent_only: bool = False) -> dict[str, Any] | None:
        try:
            stream = (d / "log" / "journal.jsonl").open("rb")
        except FileNotFoundError:
            return None if before else {"history": [], "older": None}
        with stream, self.lock:
            stamp = os.fstat(stream.fileno())
            self._extend(stream, stamp)
            end = len(self.turns)
            stop = TurnStart(stamp.st_size, self.lines, self.images)
            if before:
                end = int(before.split(":")[0])
                if not 0 < end < len(self.turns) or before != f"{end}:{self.turns[end].offset}":
                    return None  # the selected turn was rewound, not merely followed by more turns
                stop = self.turns[end]
            first = max(0, end - 1)
            while first > max(0, end - self.TURNS):
                prev = self.turns[first - 1]
                if stop.line - prev.line > self.LINES or stop.offset - prev.offset > self.BYTES:
                    break
                first -= 1
            start = self.turns[first] if first else TurnStart(0, 0, 0)
            previews = [] if before else [{"text": t.preview, "at": t.at} for t in self.turns[:first]]
            if self.tail and start.offset >= self.tail[0][0]:
                records = [ev for pos, ev in self.tail if start.offset <= pos < stop.offset]
            else:
                stream.seek(start.offset)
                records = []
                for raw in stream.read(stop.offset - start.offset).splitlines():
                    try:
                        records.append(json.loads(raw))
                    except ValueError:
                        continue
        older = f"{first}:{start.offset}" if first else None
        if sent_only:
            # The composer needs full messages, including queued ones, but not the work between them.
            inputs = (ev for ev in records if ev.get("kind") in ("user", "rewind"))
            sent = [e["text"] for e in export.timeline(d, inputs, first) if e["kind"] == "user"]
            return {"sent": sent, "older": older}
        return {"history": history(d, records, first, start.images), "previews": previews, "older": older}


def history(d: Path, records: list[dict[str, Any]] | None = None, first: int = 0,
            image_offset: int = 0) -> list[dict[str, Any]]:
    """The session so far as the events an interface shows, from its journal. "at" is when each happened, where the
    journal says: how long a turn took is read from it."""
    entries = export.timeline(d, records, first, with_pictures=True, image_offset=image_offset)
    return _history_events(entries, asked=first)


def _history_events(entries: Iterable[dict[str, Any]], *, asked: int = 0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for e in entries:
        k = e["kind"]
        if k == "user":
            entry = {"type": "user", "text": e["text"], "queued": bool(e.get("queued")), "images": e.get("images", 0),
                     "at": e.get("ts"), "pictures": [p.name for p in e.get("pictures", ())]}
            if e.get("message_id"):
                entry["message_id"] = e["message_id"]
            if not e.get("queued"):
                entry["n"] = asked               # which of the person's messages this is: what a rewind names
                asked += 1
            out.append(entry)
        elif k == "shared":
            out.append({"type": "shared", "text": clip(e["text"])})
        elif k == "assistant":
            out.append({"type": "assistant", "text": e["text"], "at": e.get("ts")})
        elif k == "reasoning":
            out.append({"type": "thought", "text": e["text"], "at": e.get("ts")})
        elif k == "finish":
            out.append({"type": "finish", "summary": e["summary"], "at": e.get("ts")})
        elif k == "edit":
            keys = ("tokens_before", "tokens_after_est", "before", "after", "viewed", "images_before", "images_after")
            out.append(edit_event({key: e.get(key) for key in keys}, bool(e.get("you"))))
        elif k in ("compaction", "compaction_failed"):
            out.append({"type": "compaction", "note": ui.compaction_note(e)})
        elif k == "interrupt":
            if out and out[-1]["type"] == "assistant":
                out[-1]["cut"] = True                    # what the model was writing when it was stopped
            out.append({"type": "interrupt", "at": e.get("ts")})
        elif k == "refusal":
            out.append({"type": "turn_end", "status": "stopped_refusal", "summary": ""})
        elif k == "turn_resume":
            out.append({"type": k, "at": e.get("ts")})
        elif k == "turn_end":
            out.append({"type": k, "status": e["status"], "summary": e["summary"], "at": e.get("ts"),
                        "turn": e.get("turn")})
        elif k == "changes":
            out.append({"type": "changes", "files": e["files"], "commit": e.get("commit"), "to": e.get("to")})
        elif k in ("bash", "apply_patch", "view_image", "request_user_input"):
            r = e.get("result") or {}
            args = e["args"] if "_truncated" not in e["args"] else {"command": e["args"]["_truncated"]}
            entry = {"type": "tool", "name": k, "args": args, "done": bool(r), "ok": True, "status": "",
                     "at": r.get("ts")}
            if k == "bash" and r:
                took = f"{float(r.get('duration_s') or 0):.1f}s"
                ok = r.get("exit_code") == 0 and not r.get("killed")
                entry.update(output=clip(export.bash_output(e).rstrip("\n")), ok=ok,
                             status=(f"killed after {took}" if r.get("killed") else took if ok
                                     else f"exit {r.get('exit_code')} · {took}"))
            elif k == "request_user_input" and r:
                entry["status"], entry["output"] = questions.receipt(r["result"])
                entry["answers"] = questions.answered(r["result"])
                entry["request"] = questions.pending_id(r["result"])
                entry["asked_at"] = e.get("called")          # the wait for an answer is not the model's work
            elif not r:
                entry.update(ok=False, status="stopped" if e.get("stopped") else "no result")
            out.append(entry)
    return out



def item_summary(item: Any) -> dict[str, Any]:
    """One item of the transcript for the context view: what it is, how big, and how it starts. The three APIs keep
    different shapes; this reads all of them."""
    size = len(json.dumps(item, ensure_ascii=False))
    kind, texts = "note", []
    if isinstance(item, dict):
        role, typ = item.get("role"), item.get("type")
        content = item.get("content")
        blocks = content if isinstance(content, list) else []
        types = {b.get("type") for b in blocks if isinstance(b, dict)}
        if typ == "reasoning" or types & {"thinking", "redacted_thinking"} and not types & {"text", "tool_use"}:
            kind = "reasoning"
        elif typ == "function_call" or role == "assistant" and (item.get("tool_calls") or "tool_use" in types):
            kind = "call"
        elif typ == "function_call_output" or role == "tool" or "tool_result" in types:
            kind = "result"
        elif role == "user":
            kind = "user"
        elif role == "assistant":
            kind = "assistant"
        if isinstance(content, str):
            texts.append(content)
        for b in blocks:
            if isinstance(b, dict):
                texts.append(str(b.get("text") or b.get("content") or (b.get("input") or {}).get("command") or ""))
        texts.append(str(item.get("output") or ""))
        texts += [str(part.get("text") or "") for part in item.get("summary") or [] if isinstance(part, dict)]
        if typ == "function_call":
            try:
                texts.append(str(json.loads(item.get("arguments") or "{}").get("command") or item.get("arguments")))
            except ValueError:
                texts.append(str(item.get("arguments")))
        for call in item.get("tool_calls") or []:
            texts.append(str((call.get("function") or {}).get("arguments") or ""))
    images = json.dumps(item).count('"input_image"') + json.dumps(item).count('"image"') if size < 5_000_000 else 0
    preview = " ".join(" ".join(t for t in texts if t).split())[:160]
    if kind == "user" and preview.startswith("[harness]"):
        kind = "note"
    return {"kind": kind, "chars": size, "preview": preview, "images": images}


said_item = ui.said_item


class Controller:
    def __init__(self, session_dir: Path, cwd: Path, sequence: Iterator[int] | None = None, *,
                 user_input: bool = False) -> None:
        self.dir, self.cwd = session_dir, cwd
        self.history_index = HistoryIndex()
        self.lock = threading.RLock()
        self.agent = Agent(session_dir)
        self.questions = questions.Questions(self.lock, self.questions_changed, self.send)
        if user_input:
            self.agent.user_input = self.questions
        self.agent.log_to_stderr = False
        self.agent.observer = self.observe
        self.agent.store_images = export.store_parts
        self.agent.input_id = self.input_id
        self._message_id = ""
        self._pending_images: dict[str, list[tuple[str, bytes]]] = {}
        self.agent.steerable = True                # someone types here: a message can steer a running response
        hooks.attach(self.agent, session_dir, cwd)
        resumed = bool(self.agent.start())
        self.fresh = not resumed or not self.agent.items
        self.snaps = Snapshots(session_dir, Path(self.agent.cfg.get("workdir") or cwd))
        self.listeners: list[Callable[[dict[str, Any]], Any]] = []
        self.busy = False
        self.stopping = False
        self._final_event: dict[str, Any] | None = None
        self.worker: threading.Thread | None = None
        self.queued: list[str] = []
        self.waiting: list[dict[str, Any]] = []
        self.deferred: list[tuple[str, list[tuple[str, bytes]]]] = []
        self.shell_proc: list[Any] | None = None       # the `!command` running, for Esc to stop
        self.shell_cancel: threading.Event | None = None
        self.pending: dict[str, Any] = {}       # settings chosen mid-turn take effect once it is over
        # Several file-revert notices can be visible at once. Never use the forced rewind's recovery slot.
        self._file_reverts: dict[str, tuple[str, list[str]]] = {}
        self.tail: threading.Event | None = None          # set to stop reading the running command's output
        self._last_snap: threading.Event | None = None    # latest background snapshot, awaited by undo/rewind/branch
        self._last_checkpoint: threading.Event | None = None    # raw checkpoint event, used to order checkpoints
        self._followup = False
        self.retry: dict[str, Any] | None = None
        self.doing: dict[str, Any] | None = None          # what a working turn is at now, for Activity to show
        self.transport_notice: dict[str, Any] | None = None
        self._sequence = sequence if sequence is not None else count()
        self.seq = self._replay_floor = next(self._sequence)
        self.buffer: deque[dict[str, Any]] = deque(maxlen=500)   # recent events for SSE Last-Event-ID replay
        # A tab can leave before a follow-up is returned. Keep it until the draft save succeeds.
        self.pending_returns: dict[str, dict[str, Any]] = {}
        self.titling = False
        self.title_worker: threading.Thread | None = None   # running only; titling also latches the one try
        self.asked_at = 0.0                               # when the person last sent a message that started a turn
        self._said, self._said_at = "", -1                # the reply being streamed, and the items before it
        self._reply_start = 0                             # journal offset before the current call
        # Another Freehand process (the terminal, a second server) may run a turn of this session: it holds the
        # session's lock, and what it does goes into the journal. A watcher follows it for the page.
        self.elsewhere = self.locked_elsewhere()
        self.elsewhere_since: float | None = None
        self.journal_size = self._journal_size()          # how much of the journal this process has accounted for
        self._rounds_fallback: tuple[int, int] | None = None
        self.closed = False
        self.mcp_names: list[str] | None = None
        self.mcp_refresh: str | None = None
        self.suggestions = Suggestions(self.dir / ".state" / "suggestion.json", self.publish_suggestion)
        try:
            marker = json.loads((self.dir / ".state" / "workbench.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            marker = {}
        self.suggestion_turn = (marker.get("turn_id") if isinstance(marker, dict)
                                and marker.get("outcome") in ("replied", "done") else None)

    def evictable(self) -> bool:
        """An idle controller can be reopened from disk once its in-memory work is settled."""
        return not (self.busy or self.listeners or self.shell_proc is not None or self.queued
                    or (self.title_worker is not None and self.title_worker.is_alive())
                    or self.pending or self.agent.notes or self.snaps.overwritten
                    or self.suggestions.saved.get("status") == "pending"
                    or (self.worker is not None and self.worker.is_alive())
                    or (self._last_snap is not None and not self._last_snap.is_set()))

    # ---- what listeners get --------------------------------------------------------------------------------------- #
    def emit(self, event: dict[str, Any]) -> None:
        if event.get("type") == "turn_end":
            self.suggestion_turn = uuid.uuid4().hex if event.get("status") in ("replied", "done") else None
            try:
                session._atomic_write_json(self.dir / ".state" / "workbench.json",
                                           {"outcome": event.get("status"), "time": time.time(),
                                            "turn_id": self.suggestion_turn,
                                            "summary": str(event.get("summary") or "")[:300]})
            except OSError:
                pass  # An optional inbox marker must not make an otherwise completed turn fail.
        with self.lock:
            kind = event.get("type")
            if kind == "retry":
                self.retry = dict(event)
            elif kind in ("model_call", "text", "reasoning", "tool_start", "retry_end", "turn_end",
                          "transport_fallback"):
                self.retry = None
            self.doing = doing(event, self.doing)
            if kind == "transport_fallback":
                self.transport_notice = dict(event)
            elif kind in ("model_call", "turn_end"):
                self.transport_notice = None
            if kind == "text":                        # with its number, for a page that opens between two of them
                self._said += event["delta"]
            elif kind == "turn_end":
                self._said = ""
            self.seq = next(self._sequence)
            event = {**event, "seq": self.seq}
            if kind == "returned":
                event["return_id"] = uuid.uuid4().hex
                self.pending_returns[event["return_id"]] = event
            if len(self.buffer) == self.buffer.maxlen:
                self._replay_floor = self.buffer[0]["seq"]
            self.buffer.append(event)
            listeners = list(self.listeners)
        for listener in listeners:
            try:
                listener(event)
            except Exception:  # noqa: BLE001  (an interface that went away must not stop the turn)
                pass

    def _reply_written(self, start: int, size: int) -> bool:
        # The agent appends to items before writing the assistant record. Only the latter is visible to history.
        if size <= start:
            return False
        with (self.dir / "log" / "journal.jsonl").open("rb") as stream:
            stream.seek(start)
            while stream.tell() < size:
                line = stream.readline(size - stream.tell())
                if not line:
                    break
                try:
                    if json.loads(line).get("kind") == "assistant":
                        return True
                except ValueError:
                    continue  # a partial record is not visible to history either
        return False

    def opening_history(self, recent: bool) -> dict[str, Any] | None:
        # A reply can move from the live buffer to the journal while a page is being read. Retry that handoff,
        # not every text delta, and never hold the stream lock during disk I/O.
        for _ in range(3):
            size = self._journal_size()
            page = self.history_index.page(self.dir) if recent else {"history": history(self.dir)}
            if page is None:
                return None
            with self.lock:
                said, start, seq = self._said, self._reply_start, self.seq
                returned = list(self.pending_returns.values())
            if said and self._reply_written(start, size):
                said = ""
            if size == self._journal_size():
                return {**page, "said": said, "seq": seq, "returned": returned}
        return None

    def replay_after(self, last_seq: int) -> list[dict[str, Any]] | None:
        """Events emitted after *last_seq* when still in the ring buffer, or None if the gap is too old."""
        with self.lock:
            if not self._replay_floor <= last_seq <= self.seq:
                return None
            return [ev for ev in self.buffer if ev["seq"] > last_seq]

    def state(self) -> dict[str, Any]:
        """What an interface shows around the conversation: the model, the context, the cost."""
        cfg, m = self.agent.cfg, self.agent.meta
        info = session.info(self.dir)
        with self.lock:
            queued, waiting = list(self.queued), list(self.waiting)
        return {"id": self.dir.name, "title": info.get("title") or "", "cwd": str(self.cwd), "busy": self.busy,
                "project": session.project_path(info), "stopping": self.stopping,
                "version": session.conversation_version(self.dir),
                "retry": self.retry, "transport_notice": self.transport_notice,
                "elsewhere": bool(self.elsewhere and not self.busy),
                "pinned": bool(info.get("pinned")), "archived": bool(info.get("archived")),
                "image_max_bytes": attachments.budget(cfg),
                "model": cfg.get("model"), "reasoning_effort": cfg.get("reasoning_effort"),
                "efforts": session.model_efforts(cfg, self.pending.get("model") or cfg.get("model")),
                "compaction": cfg.get("compaction"), "progress_updates": cfg.get("progress_updates") is True,
                "next_question": cfg.get("next_question") is True, "suggestion_turn": self.suggestion_turn,
                "provider": cfg.get("provider") or "openai-responses", "models_scope": ui.models_scope(cfg),
                # which saved connection it runs on: the picker keeps recent and favorite models per connection
                "connection": cfg.get("connection_id") or "current",
                "account": self.account(), "service": ui.service_text(cfg, str(m.get("auth") or "")),
                "context_tokens": m.get("last_context_tokens") or 0,
                "context_window": session.effective_context_window(self.agent),
                "context_share": ui.context_share(self.agent), "cost": ui.cost_text(self.agent, long=False),
                "model_calls": m.get("model_calls", 0), "stats": self.stats(),
                "since": self.asked_at if self.busy else self.elsewhere_since if self.elsewhere else None,
                "steer": bool(hasattr(self.agent.provider, "steerable") and self.agent.provider.steerable(self.agent)),
                "commands": m.get("bash_calls", 0), "items": len(self.agent.items),
                "undo_off": self.snaps.disabled, "queued": queued,
                "questions": self.questions.snapshot(),
                "queued_messages": waiting, "pending": dict(self.pending)}

    def rounds(self) -> int:
        """How many messages the person sent in the conversation, as the turn records keep them."""
        try:
            records = json.loads(host.read_text_retry(self.dir / "messages.json"))
            if isinstance(records, list):
                return len(records)
        except (OSError, ValueError):
            pass
        size = self._journal_size()
        if self._rounds_fallback and self._rounds_fallback[0] == size:
            return self._rounds_fallback[1]
        count = self.history_index.count(self.dir)
        self._rounds_fallback = (size, count)
        return count

    def stats(self) -> dict[str, Any]:
        """The footer's counters: rounds and steps, timings, token use and context fill."""
        m = self.agent.meta
        input_tokens = int(m.get("input_tokens") or 0)
        cached_tokens = int(m.get("cached_tokens") or 0)
        output_tokens = int(m.get("output_tokens") or 0)
        model_time = float(m.get("model_latency_s") or 0.0)
        tool_time = float(m.get("tool_latency_s") or 0.0)
        ttft_total = float(m.get("first_token_s") or 0.0)
        ttft_calls = int(m.get("ttft_calls") or 0)
        ttft_avg = ttft_total / ttft_calls if ttft_calls else 0.0
        generating = model_time - ttft_total if ttft_calls else model_time
        if generating <= 0:                      # non-streaming replies: the whole reply is generation time
            generating = model_time
        tps = output_tokens / generating if generating > 0 else 0.0
        return {
            "rounds": self.rounds(),
            "steps": int(m.get("model_calls") or 0),
            "model_time_s": round(model_time, 3),
            "tool_time_s": round(tool_time, 3),
            "ttft_avg_s": round(ttft_avg, 3),
            "ttft_calls": ttft_calls,
            "tps": round(tps, 1),
            "input_tokens": input_tokens,
            "cached_tokens": cached_tokens,
            "cache_write_tokens": int(m.get("cache_write_tokens") or 0),
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cache_hit": cached_tokens / input_tokens if input_tokens else None,
            "context_tokens": int(m.get("last_context_tokens") or 0),
            "context_window": session.effective_context_window(self.agent),
            "context_share": ui.context_share(self.agent),
        }

    def questions_changed(self) -> None:
        self.emit({"type": "questions_changed", "state": self.state()})

    def answer(self, key: str, answers: list[str] | None) -> None:
        with self.lock:
            if self.stopping:
                raise ControlError("This turn is stopping.")
            try:
                self.questions.answer(key, answers)
            except ValueError as exc:
                raise ControlError(str(exc)) from None

    def invalidate_suggestion(self, *, persist: bool = True) -> None:
        self.suggestions.cancel()
        self.suggestion_turn = None
        if not persist:
            return
        path = self.dir / ".state" / "workbench.json"
        try:
            marker = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(marker, dict):
                return
            marker.pop("turn_id", None)
            session._atomic_write_json(path, marker)
        except (OSError, ValueError):
            pass

    def suggest(self, turn: str, *, cancel: bool = False) -> dict[str, Any]:
        with self.lock:
            if not turn or turn != self.suggestion_turn:
                return {"turn": turn, "status": "stale", "text": ""}
            if cancel:
                self.suggestions.cancel(turn)
                return {"turn": turn, "status": "cancelled", "text": ""}
            if self.closed or self.busy or self.elsewhere or self.agent.cfg.get("next_question") is not True:
                return {"turn": turn, "status": "disabled", "text": ""}
            return self.suggestions.request(turn, self.agent.cfg, history(self.dir))

    def publish_suggestion(self, result: dict[str, Any]) -> None:
        with self.lock:
            if (not self.closed and not self.busy and result["turn"] == self.suggestion_turn
                    and self.agent.cfg.get("next_question") is True):
                self.emit({"type": "suggestion", **result})

    def account(self) -> str:
        """How this session signs its requests, in the page's words: the terminal's commands are not where a person
        in the browser signs in, and a service of its own address that needs no key is not "not signed in"."""
        text = ui.plan_text(self.agent)
        if session.credentials_problem(self.agent.cfg) is None and (text.startswith("Not signed in")
                                                                     or text.endswith(("no API key", ui.NAME_A_KEY))):
            return f"Using {self.agent.cfg.get('api_base') or 'the configured service'}"
        return (text.replace("/login, or set", "sign in under Settings, or set")
                .replace("no key: freehand login anthropic", "no key: add one under Settings"))

    # ---- another process at work on this session ------------------------------------------------------------------ #
    def _journal_size(self) -> int:
        try:
            return (self.dir / "log" / "journal.jsonl").stat().st_size
        except OSError:
            return 0

    def locked_elsewhere(self) -> bool:
        """Whether another Freehand process runs a turn of this session now: it holds the session's lock. Looked at
        with a shared lock let go at once, and only when there is reason to (see refresh), since the other process
        could not take the lock in the moment this one holds it."""
        if self.busy:
            return False
        from freehand.runtime import host
        return host.is_locked(host.session_lock_path(self.dir))

    def mine(self) -> None:
        """What this process wrote to the journal is not another's work."""
        self.journal_size = self._journal_size()

    def refresh(self) -> None:
        """Follow another process's turn and take up its transcript when it releases the session lock."""
        with self.lock:
            if self.busy or self.closed:
                return
            size = self._journal_size()
            was = self.elsewhere
            unchanged = size == self.journal_size and not self.agent.config_changed()
            if unchanged and not was:
                return
            now = self.locked_elsewhere()
            if unchanged and now == was:
                return
            try:
                # Only pages listening to events need the history replayed; a plain request just syncs its state.
                shown = history(self.dir) if self.listeners else None
                if not now:
                    with self.agent._session_lock():
                        self.agent.sync()
            except (OSError, ValueError, SessionBusy):
                return
            self.invalidate_suggestion(persist=False)
            self.journal_size = size
            self.elsewhere = now
            self.fresh = self.fresh and not self.agent.items
            asks = [e for e in shown if e["type"] == "user" and not e.get("queued")] if shown is not None else []
            self.elsewhere_since = ((asks[-1].get("at") if asks else None) or time.time()) if now else None
            if shown is not None:
                self.emit({"type": "external", "state": self.state(), "history": shown, "done": was and not now})

    def observe(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "model_call":
            start = self._journal_size()
            with self.lock:
                self._said, self._said_at = "", len(self.agent.items)
                self._reply_start = start
            self.emit({"type": "model_call", "turn": data.get("turn"), "stats": self.stats()})
        elif kind == "stream":
            if self.retry:
                self.emit({"type": "retry_end"})
            event, d = data["event"], data["data"]
            if event == "response.output_text.delta":
                self.emit({"type": "text", "delta": d.get("delta", "")})
            elif event == "response.reasoning_summary_text.delta":
                self.emit({"type": "reasoning", "delta": d.get("delta", "")})
            elif event in ("response.output_item.done", "response.completed", "response.reasoning_summary_part.done"):
                self.emit({"type": "block_end"})
        elif kind == "tool_start":
            self.emit({"type": "tool_start", "name": data["name"], "args": data["args"], "stats": self.stats()})
            if data["name"] == "bash":
                self.follow_output(data.get("encoding"))
        elif kind == "tool_end":
            if self.tail:
                self.tail.set()
            output, ok, status = str(data["result"]), True, ""
            event: dict[str, Any] = {"type": "tool_end", "name": data["name"]}
            if data["name"] == "bash":
                output, ok, status = ui.bash_parts(output)
            elif data["name"] == "request_user_input":
                event["answers"] = questions.answered(output)
                event["request"] = questions.pending_id(output)
                status, output = questions.receipt(output)
                ok = bool(status)
            self.emit({**event, "output": clip(output), "ok": ok, "status": status, "stats": self.stats()})
        elif kind in ("compaction_start", "turn_resume"):
            self.emit({"type": kind})
        elif kind in ("compaction", "compaction_failed"):
            self.emit({"type": "compaction", "note": ui.compaction_note(data), "state": self.state()})
        elif kind == "transcript_edit":
            self.emit({**edit_event(data, data.get("when") == "between turns"), "state": self.state()})
        elif kind == "delivered":
            text = str(data.get("text", ""))
            with self.lock:
                entry = self.forget_waiting(text, "steer")
                pictures = data.get("pictures", [])
            self.emit({"type": "user", "text": text, "queued": True,
                       "message_id": data.get("message_id"),
                       "queue_id": entry.get("id") if entry else None, "images": len(pictures), "pictures": pictures})
        elif kind == "retry":
            self._said = ""                               # the call streams the whole reply again
            self.emit({"type": "retry", **data})
        elif kind == "transport_fallback":
            self._said = ""
            self.emit({"type": kind, **data})

    def follow_output(self, encoding: str | None = None) -> None:
        """While a command runs, pass on what it prints. The runtime writes a command's output to a file of its own
        as it comes; that file is read here, so the runtime does not have to know anybody is watching."""
        encoding = encoding or host.shell_output_encoding()
        out_dir = self.agent.out_dir
        try:
            before = set(os.listdir(out_dir))
        except OSError:
            return
        stop = self.tail = threading.Event()

        def read() -> None:
            path, sent, skipped = None, 0, False
            decoder = codecs.getincrementaldecoder(encoding)("replace")
            while sent < OUTPUT_MAX:
                done = stop.wait(TAIL_EVERY_S)
                if path is None:
                    try:
                        new = sorted(set(os.listdir(out_dir)) - before)
                    except OSError:
                        new = []
                    path = out_dir / new[-1] if new else None
                if path is not None:
                    try:
                        with open(path, "rb") as f:
                            f.seek(decoder_pos[0])
                            raw = f.read(OUTPUT_MAX * 4)
                    except OSError:
                        raw = b""
                    decoder_pos[0] += len(raw)
                    text = decoder.decode(raw)
                    if not skipped and "\n" in text:       # the file's first line is the command itself
                        text, skipped = text.split("\n", 1)[1], True
                    elif not skipped:
                        text = ""
                    if text and not done:
                        sent += len(text)
                        self.emit({"type": "tool_output", "delta": text})
                if done:
                    return

        decoder_pos = [0]
        threading.Thread(target=read, name="freehand-tail", daemon=True).start()

    # ---- turns ---------------------------------------------------------------------------------------------------- #
    def input_id(self, text: str, queued: bool) -> str | None:
        with self.lock:
            if not queued:
                return self._message_id
            return next((e["id"] for e in self.waiting if e["text"] == text and e["mode"] == "steer"), None)

    def send(self, text: str | Resume, images: list[tuple[str, bytes]] | None = None, mode: str = "steer",
             message_id: str = "") -> str:
        """Start a turn, steer the running one, or defer a separate turn until it finishes.
        Returns "started" or "queued". Raises ControlError when there is nothing to sign a request with."""
        if mode not in ("steer", "queue"):
            raise ControlError("Message mode must be steer or queue.")
        if isinstance(text, str):
            text = text.strip()
            if not text and not images:
                raise ControlError("The message is empty.")
            text = text or "(see the image)"
            message_id = message_id or uuid.uuid4().hex
        with self.lock:
            if self.closed or not self.dir.is_dir():
                raise ControlError("This session is closed.")
            if isinstance(text, Resume):
                self.idle()  # A second click must never be queued as user input.
                self.agent.sync()
                if not self.agent.can_resume(text.turn):
                    raise ControlError("This failed request is no longer current.")
            elif self.busy:
                if self._message_id == message_id or any(e["id"] == message_id for e in self.waiting):
                    raise ControlError("This message is already pending.")
                parts = [image_part(data) for _, data in images or []]
                attachments = [{"name": name, "picture": export.store_image(self.dir, data, queued=True).name}
                               for name, data in images or []]
                self.queued.append(text)
                self.waiting.append({"id": message_id, "text": text, "mode": mode, "images": attachments})
                self._pending_images[message_id] = list(images or [])
                if mode == "queue":
                    self.deferred.append((text, list(images or [])))
                else:
                    self.agent.queue_message(text, [p for p in parts if p])
                self.emit({"type": "queue_changed", "state": self.state()})
                return "queued"
            if self.locked_elsewhere():
                self.elsewhere = True
                raise ControlError("The model is working on this session in another Freehand window or terminal. "
                                   "Your message stays in the input: send it once that turn is done.")
            problem = session.credentials_problem(self.agent.cfg)
            if problem:
                raise ControlError(problem)
            self.invalidate_suggestion()
            self.agent.reset_cancel()
            self._message_id = message_id
            self.stopping = False
            self.busy = True
            self.asked_at = time.time()
        self.worker = threading.Thread(target=self.work, args=(text, images or []), name="freehand-turn", daemon=True)
        self.worker.start()
        return "started"

    def forget_waiting(self, text: str, mode: str, latest: bool = False) -> dict[str, Any] | None:
        """Delivery and withdrawal must not consume an identical message queued in the other mode."""
        indices = range(len(self.waiting) - 1, -1, -1) if latest else range(len(self.waiting))
        entry = next((self.waiting.pop(i) for i in indices
                      if self.waiting[i]["text"] == text and self.waiting[i]["mode"] == mode), None)
        if entry is not None and text in self.queued:
            self.queued.remove(text)
            self._pending_images.pop(entry["id"], None)
        return entry

    def unqueue(self, text: str, queue_id: str = "") -> None:
        """An ID identifies a particular follow-up even when several have identical text."""
        with self.lock:
            entry = next((e for e in self.waiting if e["id"] == queue_id), None) if queue_id else None
            if queue_id and entry is None:
                raise ControlError("The model has read it already.")
            if entry is not None:
                text = entry["text"]
            if entry is None or entry["mode"] == "queue":
                deferred = [e for e in self.waiting if e["mode"] == "queue"]
                index = next((i for i in range(len(self.deferred) - 1, -1, -1)
                              if (deferred[i]["id"] == queue_id if queue_id else self.deferred[i][0] == text)), None)
                if index is not None:
                    del self.deferred[index]
                    removed = deferred[index] if index < len(deferred) else None
                    if removed:
                        self.waiting.remove(removed)
                        self._pending_images.pop(removed["id"], None)
                    self.queued.remove(text)
                    self.questions.reopen(text)             # an answer goes back to its question, not to the input
                    self.emit({"type": "unqueued", "text": text, "queue_id": removed["id"] if removed else None,
                               "state": self.state()})
                    return
            if entry is not None:
                matches = [e for e in self.waiting if e["mode"] == "steer" and e["text"] == text]
                if matches[-1] is not entry:
                    raise ControlError("Take back the newest matching message first.")
            if text not in self.queued or not self.agent.unqueue(text):
                raise ControlError("The model has read it already.")
            removed = self.forget_waiting(text, "steer", latest=True)
            self.questions.reopen(text)
            self.emit({"type": "unqueued", "text": text, "queue_id": removed["id"] if removed else None,
                       "state": self.state()})

    def name(self) -> None:
        """The session's name, from its first exchange, when the person has not given it one."""
        title = session.auto_title(self.dir)
        if title:
            self.emit({"type": "title", "title": title})

    def asked(self) -> list[dict[str, Any]]:
        """The messages the person sent as turns (not the ones delivered mid-turn), oldest first."""
        return [e for e in export.timeline(self.dir) if e["kind"] == "user" and not e.get("queued")]

    def asked_count(self) -> int:
        """How many messages the person sent as turns, without rebuilding the timeline."""
        return export.asked_count(self.dir)

    def work(self, text: str | Resume, images: list[tuple[str, bytes]]) -> None:
        finished = False
        try:
            self._followup = False
            message: str | Resume | None = text
            while message:
                if not self.turn(message, images):
                    break
                with self.lock:
                    # Apply the choice before taking a follow-up so a failed switch can return it unsent.
                    changed = bool(self.pending)
                    if changed:
                        problem = self.apply_pending()
                        if problem:
                            finished = True
                            self._finish_work(problem)
                            return
                    leftovers = self.agent.take_pending(limit=1)
                    message, parts = leftovers[0] if leftovers else (None, [])
                    mode = "steer"
                    images = [("image", base64.b64decode(p["image_url"].split(",", 1)[1])) for p in parts]
                    if message is None and self.deferred:
                        message, images = self.deferred.pop(0)
                        mode = "queue"
                    if message:
                        self._followup = True
                        entry = self.forget_waiting(message, mode)
                        self._message_id = entry["id"] if entry else ""
                        if changed:
                            self.emit({"type": "queue_changed", "state": self.state()})
                    else:
                        # No gap for a reply to queue after the last drain but before becoming idle.
                        finished = True
                        self._finish_work()
                        return
        finally:
            if not finished:
                with self.lock:
                    self._finish_work()

    def return_waiting(self) -> None:
        """Return unsent browser messages to the composer in order; shared `!` output stays for the next call."""
        # Withdrawal takes the newest match, so walk backwards and restore the original order in the draft.
        unsent: deque[tuple[str, list[dict[str, Any]]]] = deque()
        for entry in reversed(self.waiting):
            if entry["mode"] == "queue":
                if not self.deferred:  # Stop already returned the follow-ups.
                    continue
                text, files = self.deferred.pop()
                images = [returned_image(name, data) for name, data in files]
            else:
                text = entry["text"]
                parts = self.agent.withdraw_pending(text)
                if parts is None:
                    continue
                images = [{"name": im["name"], "data": part["image_url"].split(",", 1)[1], "url": part["image_url"]}
                          for im, part in zip(entry["images"], parts)]
            unsent.appendleft((text, images))
        if unsent:
            self.emit({"type": "returned", "texts": [text for text, _ in unsent],
                       "images": [im for _, images in unsent for im in images]})

    def _finish_work(self, problem: str | None = None) -> None:
        if self.tail:
            self.tail.set()
        if self.stopping:
            self.questions.clear()
        self.mine()
        self.busy = False
        self.stopping = False
        final = self._final_event
        if final and final["status"] == "interrupted":
            # Drain both inboxes in the same critical section as the transition to idle.
            pending = [text for text, _ in self.agent.take_pending()]
            pending.extend(text for text, _ in self.deferred)
            if self.waiting or pending:
                pictures = [returned_image(name, data)
                            for e in self.waiting for name, data in self._pending_images.get(e["id"], [])]
                final.setdefault("not_sent", []).extend(pending)
                final.setdefault("give_back", []).extend(self.queued)
                final.setdefault("returned_images", []).extend(pictures)
        else:
            self.return_waiting()
        self._pending_images.clear()
        self._message_id = ""
        self.queued.clear()
        self.waiting.clear()
        self.deferred.clear()
        problem = problem or self.apply_pending()
        # Both "Stopped" and "Try again" allow an immediate rewind. Finish cleanup before either appears.
        final, self._final_event = self._final_event, None
        if final is not None:
            self.retry = self.transport_notice = None
        state = self.state()
        if final is not None:
            self.emit({**final, "state": state})
        self.emit({"type": "idle", "state": state, **({"problem": problem} if problem else {})})

    def apply_pending(self) -> str | None:
        """The model or effort chosen while the turn ran, set now that it is over (what could not be, said)."""
        pending, self.pending = self.pending, {}
        connection = pending.pop("connection", None)
        for key, value in sorted(pending.items(), key=lambda kv: kv[0] != "model"):    # the effort is the model's
            if key == "reasoning_effort":
                value = session.fit_effort(value, session.model_efforts(self.agent.cfg))
            try:
                self.configure(key, value, connection if key == "model" else None, between_turns=True)
            except ControlError as exc:
                return str(exc)
        return None

    def turn(self, text: str | Resume, images: list[tuple[str, bytes]]) -> bool:
        resuming = isinstance(text, Resume)
        asked = text if isinstance(text, str) else "Try again"

        def accepted(entry: dict[str, Any]) -> None:
            self.mcp_refresh = None
            event = {"type": "user", "text": asked, **entry, "n": self.asked_count() - 1}
            if self._followup:
                event["queue_id"] = entry["message_id"]
            self.emit(event)

        def prepare() -> str:
            if self.fresh and not self.agent.items:
                trusted = self.agent.cfg.get("project_instructions", True) is not False
                return session.context_block(self.cwd, project=trusted, mcp_names=self.mcp_names) + text
            if self.mcp_refresh is not None:
                return self.mcp_refresh + "\n\n" + text
            return text

        turn = turns.Turn(self, asked, None if resuming else accepted)
        parts = [p for _, data in images if (p := image_part(data))]
        t0 = time.time()
        kept: dict[str, Any] | None = None

        def stopped() -> None:
            # Run by submit() while it still holds the session lock: saved after that, this could replace the turn
            # another window had started meanwhile.
            # The part of a reply on screen when it was stopped stays in the conversation, for the model too: what
            # the person read and answers is what the model goes on from. A call that had ended put its own there.
            nonlocal kept
            cut = self._said.strip() if len(self.agent.items) == self._said_at else ""
            kept = said_item(self.agent.provider.name, cut) if cut else None
            if kept:
                self.agent.journal("assistant", text=cut)
            self.agent.interrupted()
            if kept:
                self.agent.items.append(kept)
                self.agent.save_transcript()
                self.agent.save_meta()

        status = ""

        def unsent() -> dict[str, Any]:
            if turn.started or resuming:
                return {}
            return {"not_sent": [asked], "give_back": [asked],
                    "returned_images": [returned_image(name, data) for name, data in images]}
        try:
            status, summary = self.agent.submit(text, parts, clear_cancel=False, on_cancel=stopped, on_accept=turn,
                                                prepare=prepare)
        except (Cancelled, KeyboardInterrupt):
            self._said = ""
            self._final_event = {"type": "turn_end", "status": "interrupted", "summary": "",
                                 "kept": bool(kept), **unsent()}
            return False
        except SessionBusy:
            self.elsewhere = True
            self._final_event = {"type": "turn_end", "status": "error", **unsent(),
                                 "summary": "The model is working on this session in another Freehand window "
                                            "or terminal; your message was not sent."}
            return False
        except Exception as exc:  # noqa: BLE001
            self._final_event = {"type": "turn_end", "status": "error", "summary": repr(exc), **unsent()}
            return False
        finally:
            self.questions.finish_turn(status in ("replied", "done"))
        elapsed_s = round(time.time() - t0, 1)
        warning = self.snaps.disabled if turn.gate is not None and turn.gate.expired else None
        event = {"type": "turn_end", "status": status, "turn": self.agent.meta["turn"],
                 "summary": summary if status != "replied" else "",
                 "elapsed_s": elapsed_s, "snapshot_warning": warning}
        if status == "error":
            self._final_event = event
        else:
            self.emit(event)
        hooks.run_event("post_turn", {"session": self.dir.name, "cwd": str(self.cwd), "status": status,
                                      "elapsed_s": elapsed_s}, cwd=self.cwd, blocking=False)
        if status in ("replied", "done") and not self.titling and session.auto_titles():
            self.titling = True                           # one try per session opened: a failed one is not repeated
            self.title_worker = threading.Thread(target=self.name, name="freehand-title", daemon=True)
            self.title_worker.start()
        return status in ("replied", "done")

    def report_changes(self, commit: str | None, end: str | None = None) -> None:
        """After a turn: which files it changed, kept in the journal so the conversation shows it again later."""
        if not commit or self.snaps.disabled:
            return
        found = self.snaps.diff(commit, end or self.snaps.finish(commit), max_chars=0)
        if found["files"]:
            self.agent.journal("changes", files=found["files"][:200], commit=commit, to=found["to"])
            self.emit({"type": "changes", "files": found["files"][:200], "commit": commit, "to": found["to"]})

    def messages(self) -> list[dict[str, Any]]:
        try:
            return json.loads(host.read_text_retry(self.dir / "messages.json"))
        except (FileNotFoundError, ValueError):
            return []

    def save_messages(self, records: list[dict[str, Any]]) -> None:
        """messages.json, as the terminal interface keeps it: what a rewind and an undo go back to."""
        session.save_messages(self.dir, records)

    def interrupt(self) -> None:
        with self.lock:
            shell = None if self.shell_proc is None else list(self.shell_proc)
            if self.shell_cancel is not None:
                self.shell_cancel.set()
        if shell is not None:
            if shell:
                inputs.stop_shell(shell[0])
            return
        with self.lock:
            if not self.busy:
                return
            first = not self.stopping
            self.stopping = True
            self.questions.clear()
        if first:
            self.emit({"type": "stopping"})
        self.agent.cancel()

    def _wait_snapshot(self) -> None:
        while True:
            snap = self._last_snap
            if snap is None:
                return
            snap.wait()
            if snap is self._last_snap:
                return

    def idle(self) -> None:
        if self.busy:
            raise ControlError("This waits until the model is done.")

    # ---- the person's own commands -------------------------------------------------------------------------------- #
    def shell(self, command: str, share: bool = True) -> dict[str, Any]:
        """`!command`: run in the person's shell, in the working directory; the model gets the output with the next
        message unless *share* is off. The words the model reads are the terminal interface's."""
        command = command.strip()
        if not command:
            raise ControlError("There is no command.")
        box: list[Any] = []
        cancel = threading.Event()
        with self.lock:
            if self.shell_proc is not None:
                raise ControlError("A shell command is already running. Stop it before starting another.")
            self.invalidate_suggestion()
            self.shell_proc, self.shell_cancel = box, cancel

        def started(proc: Any) -> None:
            with self.lock:
                box.append(proc)
            if cancel.is_set():
                inputs.stop_shell(proc)

        try:
            self.emit({"type": "shell_start", "command": command})
            rc, output = inputs.run_shell(command, self.cwd, int(self.agent.cfg.get("tool_output_max_chars") or 40000),
                                          started=started, cancel=cancel)
        finally:
            with self.lock:
                self.shell_proc = self.shell_cancel = None
        if box and cancel.is_set() and box[0].returncode is not None:
            output += "\n[stopped]"
        if share:
            shared = f"I ran this command myself:\n$ {command}\n{output.rstrip()}\n[exit {rc}]"
            with self.lock:
                if self.busy:
                    self.agent.queue_message(shared)
                else:
                    try:
                        self.agent.add_user_context(shared)
                    except SessionBusy:
                        # another window runs a turn of this session: its transcript is not this one's to write now
                        share, self.elsewhere = False, True
                    else:
                        self.mine()
        event = {"type": "shell", "command": command, "rc": rc, "output": clip(output.rstrip("\n")), "shared": share}
        self.emit(event)
        return event

    def changes(self, commit: str | None = None, to: str | None = None) -> dict[str, Any]:
        """A diff of the working directory: between two checkpoints of a turn, or (with neither) since the person's
        last message, which is what undo() would put back."""
        self._wait_snapshot()
        if self.snaps.disabled:
            return {"off": self.snaps.disabled, "files": [], "patch": "", "label": ""}
        label = ""
        if commit is None:
            entries = self.snaps.entries()
            if not entries:
                return {"files": [], "patch": "", "label": ""}
            commit, label = entries[-1]["commit"], entries[-1]["label"]
        try:
            return {**self.snaps.diff(commit, to), "label": label}
        except SnapshotError as exc:
            raise ControlError("The saved checkpoint for these changes could not be read, so they cannot be shown "
                               "here. The Git panel still shows the folder's uncommitted changes.",
                               detail=str(exc)) from None

    @contextlib.contextmanager
    def _edit(self, files: bool = False, version: str | None = None) -> Iterator[None]:
        self.idle()
        try:
            while True:
                self._wait_snapshot()
                with self.lock:
                    self.idle()
                    if self.closed:
                        raise ControlError("This session is closed.")
                    snap = self._last_snap
                    if snap is not None and not snap.is_set():
                        continue                    # a new reply's checkpoint started while we waited
                    with session.edit(self.agent, restore=self.snaps.workdir if files else None, version=version):
                        yield
                    return
        except SessionBusy as exc:
            raise ControlError(str(exc)) from None
        except SnapshotError as exc:
            raise ControlError(f"The files could not be restored: {exc}") from None

    def undo(self, *, expected: tuple[str, str] | None = None) -> dict[str, Any]:
        return self._restore_files(None, expected)

    def revert_files(self, paths: list[str], *, expected: tuple[str, str]) -> dict[str, Any]:
        """Unlike undo, restore the entire selected files, including any edits made after the turn."""
        with self._edit(files=True):
            if self.snaps.disabled:
                raise ControlError(self.snaps.disabled)
            entries = self.snaps.entries()
            if not entries or entries[-1]["commit"] != expected[0]:
                raise session.StalePreview()
            last = entries[-1]
            before, done = self.snaps.restore_selected(last["commit"], paths, expected=expected[1])
            self.invalidate_suggestion()
            recovery = None
            if done:
                recovery = before
                self._file_reverts[before] = (last["commit"], [p for _, p in done])
                if len(self._file_reverts) > 16:
                    del self._file_reverts[next(iter(self._file_reverts))]
                files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
                self.agent.notes.append(f"[harness] the user undid the file changes made since their message "
                                        f"“{last['label']}”; these files are back to their earlier state: {files}.")
            return {"label": last["label"], "files": [{"status": s, "path": p} for s, p in done],
                    "recovery": recovery}

    def _restore_files(self, paths: list[str] | None, expected: tuple[str, str] | None) -> dict[str, Any]:
        with self._edit(files=True):
            if self.snaps.disabled:
                raise ControlError(self.snaps.disabled)
            entries = self.snaps.entries()
            if expected and (not entries or entries[-1]["commit"] != expected[0]):
                raise session.StalePreview()
            if not entries:
                raise ControlError("Nothing to undo in this session.")
            last = entries[-1]
            if paths is None:
                last, done = self.snaps.undo(require_end=True, expected=expected) or (last, [])
            else:
                assert expected
                done = self.snaps.restore_paths(last["commit"], paths, expected=expected[1])
            self.invalidate_suggestion()
            if done:
                files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
                self.agent.notes.append(f"[harness] the user undid the file changes made since their message "
                                        f"“{last['label']}”; these files are back to their earlier state: {files}.")
            return {"label": last["label"], "files": [{"status": s, "path": p} for s, p in done]}

    def cut_point(self, record: dict[str, Any] | None, text: str, nth: int) -> int | None:
        """Where the transcript goes back to: before the message's item. None when a context edit took it out."""
        items, snippet = self.agent.items, text.strip()[:200]
        found = [i for i, item in enumerate(items) if snippet and snippet in ui.user_item_text(item)]
        if record is not None:
            at = int(record.get("items") or 0)
            if any(at <= i <= at + 2 for i in found):
                return at
        return found[min(nth, len(found) - 1)] if found else None

    def rewind_preview(self, n: int) -> dict[str, Any]:
        self.idle()
        version = session.conversation_version(self.dir)
        count, records = self.asked_count(), self.messages()
        if not 0 <= n < count:
            raise ControlError("There is no such message to go back to.")
        at = n - (count - len(records))
        record = records[at] if 0 <= at < len(records) else None
        if self._last_snap is not None and not self._last_snap.is_set():
            return {"version": version, "files": [],
                    "off": "The file checkpoint is still being saved. Only the conversation will be undone."}
        if (self.snaps.disabled or not record or not record.get("commit")
                or not self.snaps.has_checkpoint(record["commit"])):
            return {"version": version, "files": [],
                    "off": self.snaps.disabled or "No saved file checkpoint for this message."}
        try:
            files, review = self.snaps.review_restore_to(record["commit"])
            return {"version": version, "files": files, "review": review}
        except SnapshotError as exc:
            return {"version": version, "files": [], "off": str(exc)}

    def rewind(self, n: int, what: str, force: bool = False, *, version: str | None = None,
               review: str | None = None) -> dict[str, Any]:
        with self._edit(what in ("code", "both"), version):
            return self._rewind(n, what, force, review)

    def _rewind(self, n: int, what: str, force: bool, review: str | None) -> dict[str, Any]:
        """Back to before the person's message number *n*: the "conversation", the "code", or "both". Returns the
        message's text, for the input, and the files whose changes by someone else *force* overwrote (put_back()
        restores them). The notes to the model are the terminal interface's."""
        shown = self.asked()
        if not 0 <= n < len(shown) or what not in ("conversation", "code", "both"):
            raise ControlError("There is no such message to go back to.")
        records = self.messages()
        offset = len(shown) - len(records)                 # records line up with the newest messages
        record = records[n - offset] if 0 <= n - offset < len(records) else None
        firsts = [(e["text"].strip().splitlines() or [""])[0] for e in shown]
        text = shown[n]["text"]
        cut = self.cut_point(record, text, sum(1 for f in firsts[:n] if f == firsts[n]))
        code, talk = what in ("code", "both"), what in ("conversation", "both")
        if talk and cut is None:
            raise ControlError("A context edit took this message out of the transcript; only the files can go back.")
        changes: list[tuple[str, str]] = []
        overwritten: list[str] = []
        if (record and record.get("commit") and not self.snaps.disabled
                and self.snaps.has_checkpoint(record["commit"])):
            if code:
                changes = self.snaps.restore_to(record["commit"], require_end=True, force=force, review=review)
                overwritten = self.snaps.overwritten[1] if self.snaps.overwritten else []
            else:
                with contextlib.suppress(SnapshotError):
                    changes = self.snaps.changes_since(record["commit"])
        elif code and (force or review is not None):
            raise session.StalePreview()
        elif code and not talk:
            raise ControlError("The files have not changed since this message.")
        self.invalidate_suggestion()
        more = f" and {len(changes) - 20} more" if len(changes) > 20 else ""
        listing = ", ".join(p for _, p in changes[:20]) + more
        if talk and cut is not None:
            with self.lock:
                self.agent.cut_items(cut)
                self.agent.save_transcript()
                self.questions.clear()
                self.agent.meta.update(status="idle", finish_summary=None)
                self.agent.journal("rewind", users=n)
                self.agent.save_meta()
                self.mine()
            self.save_messages(records[:max(n - offset, 0)])
            self.fresh = self.fresh or cut == 0
            if not code and changes:
                self.agent.notes.append("[harness] the user rewound the conversation to before one of their messages; "
                                        f"the files kept the changes made after it: {listing}.")
        elif code and changes:
            self.agent.notes.append(f"[harness] the user put the files back as they were before their message "
                                    f"“{firsts[n][:80]}”: {listing}.")
        return {"text": text if talk else "", "files": len(changes) if code else 0, "conversation": talk,
                "overwritten": overwritten}

    def put_back(self, recovery: str | None = None) -> dict[str, Any]:
        """Put back changes replaced by a single-file revert or forced rewind."""
        with self._edit(files=True):
            anchor = None
            if recovery is not None:
                if recovery not in self._file_reverts:
                    raise ControlError("This file recovery is no longer available.")
                before = recovery
                anchor, paths = self._file_reverts[recovery]
            elif self.snaps.overwritten:
                before, paths = self.snaps.overwritten
            else:
                raise ControlError("There are no overwritten changes to put back.")
            if recovery is not None:
                _, done = self.snaps.restore_selected(before, paths, anchor=anchor)
            else:
                done = self.snaps.restore_paths(before, paths)
            if recovery is not None:
                self._file_reverts.pop(recovery, None)
            else:
                self.snaps.overwritten = None
            self.invalidate_suggestion()
            if done:
                files = ", ".join(p for _, p in done[:20]) + (f" and {len(done) - 20} more" if len(done) > 20 else "")
                self.agent.notes.append(f"[harness] the user put back their own changes to these files: {files}.")
            return {"files": [{"status": s, "path": p} for s, p in done]}

    def branch(self, n: int) -> Path:
        with self._edit():
            return self._branch(n)

    def _branch(self, n: int) -> Path:
        """A new session holding this one up to the end of the turn the person's message number *n* started: the
        transcript, the journal it is shown from, the images and the file snapshots. This session is left as it is,
        and so are the files in the folder: both sessions work on them."""
        shown = self.asked()
        if not 0 <= n < len(shown):
            raise ControlError("There is no such reply to branch from.")
        records = self.messages()
        offset = len(shown) - len(records)                 # records line up with the newest messages
        items, kept = list(self.agent.items), records[:max(n + 1 - offset, 0)]
        if n + 1 < len(shown):                             # a reply before the last: cut before the next message
            nxt = n + 1
            record = records[nxt - offset] if 0 <= nxt - offset < len(records) else None
            firsts = [(e["text"].strip().splitlines() or [""])[0] for e in shown]
            cut = self.cut_point(record, shown[nxt]["text"], sum(1 for f in firsts[:nxt] if f == firsts[nxt]))
            if cut is None:
                raise ControlError("A context edit took the next message out of the transcript, so the conversation "
                                   "cannot be cut after this reply.")
            items = items[:cut]
        return session.fork_locked(self.dir, items, kept, rewind_users=n + 1 if n + 1 < len(shown) else None)

    IMAGE_FILE_MAX = 20_000_000

    def context(self) -> dict[str, Any]:
        """The transcript the model edits, item by item, for looking at: nothing here changes it."""
        rows = [item_summary(item) for item in self.agent.items]
        total = sum(r["chars"] for r in rows) or 1
        tokens = self.agent.meta.get("last_context_tokens") or 0
        for r in rows:                               # the API counts tokens for the whole; an item gets its share
            r["tokens"] = round(tokens * r["chars"] / total) if tokens else round(r["chars"] / 4)
        weights = {"system": estimate_tokens(self.agent.prompt), "tools": estimate_tokens(self.agent.tools),
                   "messages": estimate_tokens(self.agent.items)}
        known = sum(weights.values())
        whole = tokens or known
        if known:
            system = round(whole * weights["system"] / known)
            tools = round(whole * weights["tools"] / known)
            messages = max(0, whole - system - tools)
        else:
            system = tools = messages = 0
        return {"items": rows, "tokens": tokens, "window": session.effective_context_window(self.agent),
                "parts": {"system": system, "tools": tools, "messages": messages},
                "path": str(self.dir / "transcript.json")}

    def move(self, connection: Any, model: Any) -> None:
        """Continue this conversation on *model* of another saved connection."""
        from freehand import connections
        from freehand.workbench import WorkbenchError
        if not isinstance(model, str) or not model:
            raise ControlError("model cannot be set here.")
        try:
            changes, removed = connections.session_route(
                connection, model, Path(self.agent.cfg.get("workdir") or self.cwd),
                self.agent.cfg.get("reasoning_effort"))
            with session.edit(self.agent):
                connections.move_session(self.agent, changes, removed)
        except (WorkbenchError, SessionBusy, ValueError) as exc:
            raise ControlError(str(exc)) from None
        connections.write_session_route(self.dir / "config.json", changes, removed)
        self.mine()                                  # the move is journaled

    def configure(self, key: str, value: Any, connection: Any = None, *, between_turns: bool = False) -> None:
        """The model or the reasoning effort of this session (and, like /model, of new ones). Chosen while the model
        works, it is set when the turn is over: a turn does not change model halfway. A model of another saved
        *connection* moves this conversation there; the default for new conversations stays what it was."""
        if key != "model" or connection == (self.agent.cfg.get("connection_id") or "current"):
            connection = None
        if key == "reasoning_effort":
            model = self.pending.get("model") or self.agent.cfg.get("model")
            offered = session.model_efforts(self.agent.cfg, model)
            if value not in offered:
                raise ControlError(f"{model} takes the effort {ui.efforts_text(offered)}." if offered
                                   else f"The reasoning effort of {model} cannot be set.")
        if key in ("progress_updates", "next_question"):
            if type(value) is not bool:
                raise ControlError(f"{key} must be true or false.")
        elif key == "compaction":
            from freehand.runtime.compaction import validate
            try:
                value = validate(value)
            except ValueError as exc:
                raise ControlError(str(exc)) from None
        elif key not in ("model", "reasoning_effort") or not isinstance(value, str) or not value:
            raise ControlError(f"{key} cannot be set here.")
        with self.lock:
            if self.busy and not between_turns:
                self.pending[key] = value
                if key == "model":                   # the connection belongs to the model chosen last
                    self.pending.pop("connection", None)
                    if connection:
                        self.pending["connection"] = connection
                return
            self.suggestions.cancel()
            if connection:
                self.move(connection, value)
                return
            try:
                session.configure_session(self.agent, key, value)
            except (ValueError, SessionBusy, OSError) as exc:
                raise ControlError(str(exc)) from None
            self.mine()                              # a switch of API is journaled
