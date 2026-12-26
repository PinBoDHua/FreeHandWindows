"""Token use over a period: Freehand sessions, and for comparison Codex and Claude Code from their local logs.

Codex: ~/.codex/sessions/**/rollout-*.jsonl, the last `token_count` event of each rollout (cumulative usage; input
includes cached). Claude Code: ~/.claude/projects/*/*.jsonl, assistant entries' `message.usage`, deduplicated by
message ID and request ID (input excludes cache reads and writes, which are added here). Costs are estimates at API
prices from the runtime's price table; models without a price are counted but not priced.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable

from freehand import session
from freehand.runtime.agent import cost_of, pricing_for


@dataclass
class Totals:
    sessions: set[str] = field(default_factory=set)
    calls: int = 0
    input: int = 0          # all input tokens, cached included
    cached: int = 0
    written: int = 0
    output: int = 0
    cost: float = 0.0
    unpriced: int = 0       # input tokens of models without a price

    def add(self, sid: str, model: str | None, calls: int, inp: int, cached: int, written: int, out: int,
            cost: float | None = None) -> None:
        self.sessions.add(sid)
        self.calls += calls
        self.input += inp
        self.cached += cached
        self.written += written
        self.output += out
        if cost is None:
            cost = estimate(model, inp, cached, written, out)
        if cost is None:
            self.unpriced += inp
        else:
            self.cost += cost


def estimate(model: str | None, inp: int, cached: int, written: int, out: int,
             pricing: dict[str, Any] | None = None) -> float | None:
    """USD for these tokens at the model's rates, applying its long-context tier above the threshold."""
    pr = pricing_for(model, pricing)
    return cost_of(pr, inp, cached, written, out) if pr else None


def _lines(path: Path) -> Iterable[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def _usage_key(s: dict[str, Any], model: str | None, pricing: dict[str, Any] | None) -> tuple[Any, ...]:
    journal = s["path"] / "log" / "journal.jsonl"
    try:
        st = journal.stat()
        stamp = (st.st_size, st.st_mtime_ns, getattr(st, "st_ino", 0))
    except OSError:
        stamp = ()
    meta = s.get("meta") or {}
    pack = lambda value: json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return (str(journal), stamp, pack(meta), str(model or ""), pack(pricing or {}), float(s.get("updated") or 0))


def session_usage(s: dict[str, Any], model: str | None,
                  pricing: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Get the calls made by this session, excluding any journal copied from its parent. Calls recorded before
    their model had a price are estimated from their tokens at today's rates."""
    cached = _session_usage_at(_usage_key(s, model, pricing))
    return [dict(record) for record in cached]


@lru_cache(maxsize=512)
def _session_usage_at(key: tuple[Any, ...]) -> tuple[dict[str, Any], ...]:
    # The key holds the journal's version and every input that shapes the result; the cache is checked before
    # reading the (possibly many megabytes) journal again.
    journal_text, _stamp, meta_json, model, pricing_json, updated = key
    meta = json.loads(meta_json) if meta_json else {}
    pricing = json.loads(pricing_json) if pricing_json else None
    inherited = meta.get("inherited_usage") or {}
    records, prices = [], {}
    try:
        with Path(journal_text).open("rb") as stream:
            stream.seek(int(inherited.get("journal_bytes") or 0))
            for line in stream:
                if b'"model_call"' not in line:
                    continue
                try:
                    event = json.loads(line)
                    if event.get("kind") != "model_call":
                        continue
                    name = event.get("request_model") or model
                    inp = int(event["input_tokens"])
                    cached = int(event.get("cached_tokens") or 0)
                    written = int(event.get("cache_write_tokens") or 0)
                    out = int(event["output_tokens"])
                    recorded = event.get("cost_usd")
                    if isinstance(recorded, (int, float)):
                        cost, known = float(recorded), True
                    else:
                        if name not in prices:
                            prices[name] = pricing_for(name, pricing)
                        pr = prices[name]
                        cost, known = (cost_of(pr, inp, cached, written, out), True) if pr else (0.0, False)
                    records.append({"model": name, "updated": float(event["ts"]), "calls": 1,
                                    "input": inp, "cached": cached, "written": written, "output": out,
                                    "cost": cost, "cost_known": known})
                except (KeyError, TypeError, ValueError, AttributeError):
                    continue
    except OSError:
        pass

    def own(key: str) -> int:
        return max(0, int(meta.get(key) or 0) - int(inherited.get(key) or 0))

    # Older installations may have only totals, or part of a journal. Count the unrecorded remainder once.
    missing = own("model_calls") - len(records)
    if missing > 0 or (not records and not inherited):
        def unrecorded(key: str, field: str) -> int:
            return max(0, own(key) - sum(r[field] for r in records))

        inp, cached = unrecorded("input_tokens", "input"), unrecorded("cached_tokens", "cached")
        written, out = unrecorded("cache_write_tokens", "written"), unrecorded("output_tokens", "output")
        billed = float(meta.get("cost_usd") or 0) - float(inherited.get("cost_usd") or 0)
        cost = max(0.0, billed - sum(r["cost"] for r in records))
        known = bool(meta.get("cost_known", True))
        if not known:
            pr = prices.get(model, pricing_for(model, pricing))
            if pr:
                cost, known = cost_of(pr, inp, cached, written, out), True
        records.append({"model": model, "updated": updated, "calls": max(0, missing),
                        "input": inp, "cached": cached, "written": written, "output": out,
                        "cost": cost, "cost_known": known})
    return tuple(records)


def freehand(since: float, by: dict[str, Totals]) -> None:
    for s in session.all_sessions():
        try:
            cfg = json.loads((s["path"] / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        if not isinstance(cfg, dict):
            cfg = {}
        model, pricing = cfg.get("model"), cfg.get("pricing_per_token")
        for record in session_usage(s, model, pricing):
            if record["updated"] < since:
                continue
            name = record["model"]
            by.setdefault(f"Freehand|{name}", Totals()).add(
                s["id"], name, record["calls"], record["input"], record["cached"], record["written"],
                record["output"], record["cost"] if record["cost_known"] else None)


def codex(since: float, by: dict[str, Totals], root: Path | None = None) -> None:
    root = root or Path.home() / ".codex" / "sessions"
    for path in root.glob("**/rollout-*.jsonl") if root.is_dir() else []:
        if path.stat().st_mtime < since:
            continue
        model, total, calls = None, None, 0
        for ev in _lines(path):
            payload = ev.get("payload") or {}
            if ev.get("type") == "turn_context" and payload.get("model"):
                model = payload["model"]
            elif ev.get("type") == "event_msg" and payload.get("type") == "token_count" and payload.get("info"):
                calls += 1
                total = payload["info"].get("total_token_usage") or total
        if total:
            by.setdefault(f"Codex|{model}", Totals()).add(
                path.stem, model, calls, int(total.get("input_tokens") or 0),
                int(total.get("cached_input_tokens") or 0),
                int(total.get("cache_write_input_tokens") or 0), int(total.get("output_tokens") or 0))


def claude_code(since: float, by: dict[str, Totals], root: Path | None = None) -> None:
    root = root or Path.home() / ".claude" / "projects"
    for path in root.glob("*/*.jsonl") if root.is_dir() else []:
        if path.stat().st_mtime < since:
            continue
        seen: set[tuple[Any, Any]] = set()
        for ev in _lines(path):
            msg = ev.get("message") or {}
            u = msg.get("usage")
            if ev.get("type") != "assistant" or not u:
                continue
            key = (msg.get("id"), ev.get("requestId"))
            if key in seen:
                continue
            seen.add(key)
            read, written = int(u.get("cache_read_input_tokens") or 0), int(u.get("cache_creation_input_tokens") or 0)
            model = msg.get("model")
            by.setdefault(f"Claude Code|{model}", Totals()).add(
                path.stem, model, 1, int(u.get("input_tokens") or 0) + read + written, read, written,
                int(u.get("output_tokens") or 0))


def collect(days: float) -> dict[str, Totals]:
    since = time.time() - days * 86400
    by: dict[str, Totals] = {}
    freehand(since, by)
    codex(since, by)
    claude_code(since, by)
    return by


def report(by: dict[str, Totals], by_model: bool) -> list[str]:
    groups: dict[str, Totals] = {}
    for key, t in by.items():
        tool, model = key.split("|", 1)
        name = f"{tool} · {model}" if by_model else tool
        g = groups.setdefault(name, Totals())
        g.sessions |= t.sessions
        for f in ("calls", "input", "cached", "written", "output", "cost", "unpriced"):
            setattr(g, f, getattr(g, f) + getattr(t, f))
    width = max([len(n) for n in groups] + [8])
    rows = [f"{'':{width}}  sessions   calls     input  cached    output  est. cost at API prices"]
    for name, g in sorted(groups.items(), key=lambda kv: -kv[1].input):
        cached = f"{100 * g.cached / g.input:.0f}%" if g.input else "-"
        cost = f"${g.cost:,.2f}" + (" + unpriced" if g.unpriced else "")
        rows.append(f"{name:{width}}  {len(g.sessions):>8}  {g.calls:>6}  {g.input / 1e6:>7.2f}M  {cached:>6}  "
                    f"{g.output / 1e6:>7.3f}M  {cost}")
    return rows
