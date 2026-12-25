"""A session's history from its journal, for the resume replay and the HTML export.

The journal records everything that happened, including what the model later cut from its own context. Attached
images are stored in the session's images/ directory in the order they were sent; each user entry says how many it
carried.
"""
from __future__ import annotations

import base64
import html
import json
import re
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from freehand import __version__, session
from freehand.file_response import open_regular_file
from freehand.runtime.agent import image_mime

MAX_OUTPUT_LINES = 400
PICTURE_NAME = re.compile(r"[0-9]{4,}\.(?:png|jpg|gif|webp|bin)")
EXPORT_IMAGE_MAX = 8_000_000
HTML_EXPORT_POLICY = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'"


def _journal_lines(d: Path) -> Iterator[bytes]:
    # Only LF separates JSONL records. Unicode line separators can be part of the message being rewound.
    try:
        stream = (d / "log" / "journal.jsonl").open("rb")
    except FileNotFoundError:
        return
    with stream:
        yield from stream


def journal(d: Path) -> Iterator[dict[str, Any]]:
    for raw in _journal_lines(d):
        try:
            event = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def _args(raw: str, known: dict[str, Any] | None = None) -> dict[str, Any]:
    """A tool call's arguments from the journal. Before 0.1 the journal kept only the first 3000 characters of their
    JSON (with non-ASCII escaped, so a few hundred characters of Chinese); such a call is found whole in transcript.json
    when it is still there (`known`), otherwise its first string value is read as far as it goes ("_partial")."""
    try:
        args = json.loads(raw or "{}")
        return args if isinstance(args, dict) else {}
    except ValueError:
        pass
    if known and raw in known:
        return known[raw]
    m = re.match(r'\{"(\w+)": "', raw)
    if m:
        body = raw[m.end():]
        for cut in range(0, 8):                       # back off past a half-written escape at the cut
            try:
                return {m.group(1): json.loads('"' + body[:len(body) - cut] + '"'), "_partial": True}
            except ValueError:
                continue
    return {"_truncated": raw}


def user_text(text: str) -> str:
    """A message as the person wrote it: without the project context Freehand put before the first one (only there;
    a "</context>" inside a pasted text stays)."""
    if text.startswith("<context>"):
        text = text.split("</context>", 1)[1] if "</context>" in text else ""
    return text.strip()


OLD_TEXT_CUT = 4000                                    # before 0.1 the journal kept this many characters of a reply


def _known_calls(d: Path) -> dict[str, Any]:
    """Tool calls and replies still in transcript.json, keyed the way the old journal cut them, to restore them."""
    try:
        data = json.loads((d / "transcript.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, Any] = {}
    for it in (data.get("items") if isinstance(data, dict) else data) or []:
        if isinstance(it, dict) and it.get("role") == "assistant" and isinstance(it.get("content"), list):
            text = "".join(str(c.get("text") or "") for c in it["content"] if isinstance(c, dict))
            if len(text) > OLD_TEXT_CUT:
                out["text:" + text[:OLD_TEXT_CUT]] = text
        if isinstance(it, dict) and isinstance(it.get("arguments"), str):
            try:
                args = json.loads(it["arguments"])
            except ValueError:
                continue
            if isinstance(args, dict):
                out[json.dumps(args)[:3000]] = args
    return out


_KIND_FIRST = re.compile(rb'\A\s*\{\s*"kind"\s*:\s*"([^"\\]*)"')
_KIND_JOURNAL = re.compile(
    rb'\A\s*\{\s*"ts"\s*:\s*[^,}\s]+\s*,\s*(?:"turn"\s*:\s*[^,}\s]+\s*,\s*)?"kind"\s*:\s*"([^"\\]*)"')


def visible_texts(d: Path) -> Iterator[str]:
    """The person's and the model's messages as the timeline shows them, in order, after rewinds.

    Only those records are parsed; tool calls and their (often huge) output are skipped by reading the kind at the
    front of each journal line. Search reads every session this way, so one query must not parse 50MB of output."""
    entries: list[str] = []
    starts: list[int] = []
    known: dict[str, Any] | None = None
    wanted = (b"user", b"assistant", b"rewind")
    for raw in _journal_lines(d):
        m = _KIND_JOURNAL.match(raw) or _KIND_FIRST.match(raw)
        if m and m.group(1) not in wanted:
            continue
        try:
            ev = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("kind")
        if kind == "user":
            if ev.get("context_only"):
                continue
            text = user_text(str(ev.get("text", "")))
            if not ev.get("queued"):
                starts.append(len(entries))
            entries.append(text)
        elif kind == "assistant":
            text = str(ev.get("text", ""))
            if len(text) == OLD_TEXT_CUT:
                if known is None:
                    known = _known_calls(d)
                text = known.get("text:" + text) or text
            entries.append(text)
        elif kind == "rewind":
            n = max(0, int(ev.get("users") or 0))
            if n < len(starts):
                del entries[starts[n]:]
                del starts[n:]
    yield from entries


def asked_count(d: Path) -> int:
    """How many messages the person sent as turns, without rebuilding the timeline."""
    count = 0
    for raw in _journal_lines(d):
        # Skip huge tool/reply records without parsing them when their kind is written up front.
        m = _KIND_JOURNAL.match(raw) or _KIND_FIRST.match(raw)
        if m and m.group(1) not in (b"user", b"rewind"):
            continue
        try:
            ev = json.loads(raw.decode("utf-8"))
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        kind = ev.get("kind")
        if kind == "user":
            if not ev.get("context_only") and not ev.get("queued"):
                count += 1
        elif kind == "rewind":
            n = max(0, int(ev.get("users") or 0))
            if n < count:
                count = n
    return count


def after_rewinds(entries: Iterable[dict[str, Any]], first: int = 0) -> Iterator[dict[str, Any]]:
    """Apply the same turn boundaries to raw journal events and rendered timeline entries."""
    out: list[dict[str, Any]] = []
    starts: list[int] = []
    for e in entries:
        kind = e.get("kind")
        if kind == "rewind":
            n = max(0, int(e.get("users") or 0) - first)
            if n < len(starts):
                del out[starts[n]:]
                del starts[n:]
            continue
        if kind == "user" and not e.get("queued") and not e.get("context_only"):
            starts.append(len(out))
        out.append(e)
    yield from out


def timeline(d: Path, events: Iterable[dict[str, Any]] | None = None, first: int = 0,
             *, with_pictures: bool = False, image_offset: int = 0) -> Iterator[dict[str, Any]]:
    """Read the visible events. A rewind (Esc Esc) takes back everything from the message it went back before.

    A page starts at *first* visible questions and *image_offset* stored pictures. New journal entries name their
    images. Older entries keep their original offsets across rewinds.
    """
    picture_count = image_offset

    def numbered() -> Iterator[dict[str, Any]]:
        nonlocal picture_count
        for e in _timeline(d, journal(d) if events is None else events):
            if with_pictures and e["kind"] == "user" and e["images"] > 0:
                e["picture_start"] = picture_count
                picture_count += e["images"]
            yield e

    out = list(after_rewinds(numbered(), first))
    if picture_count != image_offset:
        stored = stored_images(d)
        named = {p.name: p for p in stored}
        numbered_files = {int(p.stem): p for p in stored if p.stem.isdecimal()}
        for e in out:
            start = e.pop("picture_start", None)
            if start is not None:
                names = e.pop("picture_names", None)
                if isinstance(names, list):
                    e["pictures"] = [named[n] for n in names if isinstance(n, str) and n in named]
                else:
                    # Bind by original file number: a missing file must not shift another message's attachment.
                    e["pictures"] = [numbered_files[i] for i in range(start + 1, start + 1 + e["images"])
                                     if i in numbered_files]
    yield from out


def _timeline(d: Path, events: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    pending: dict[str, Any] | None = None
    # Only old, clipped entries need a (potentially large) transcript to recover the missing text.
    known = None
    for ev in events:
        kind = ev.get("kind")
        if kind in ("user", "interrupt", "assistant", "rewind") and pending:   # a tool call that never got a result
            pending["stopped"] = kind == "interrupt"
            yield pending
            pending = None
        if kind == "user":
            text = str(ev.get("text", ""))
            if ev.get("context_only"):
                yield {"kind": "shared", "text": text}
            else:
                extra = {"picture_names": ev["pictures"]} if "pictures" in ev else {}
                if ev.get("message_id"):
                    extra["message_id"] = ev["message_id"]
                yield {"kind": "user", "text": user_text(text), "queued": bool(ev.get("queued")), **extra,
                       "images": int(ev.get("images") or 0), "ts": ev.get("ts")}
        elif kind == "assistant":
            text = str(ev.get("text", ""))
            if len(text) == OLD_TEXT_CUT and known is None:
                known = _known_calls(d)
            whole = known.get("text:" + text) if known and len(text) == OLD_TEXT_CUT else None
            yield {"kind": "assistant", "text": whole or text, "partial": len(text) == OLD_TEXT_CUT and not whole,
                   "ts": ev.get("ts")}
        elif kind == "tool_call":
            if pending:
                yield pending
            raw = str(ev.get("args") or "")
            args = _args(raw, known)
            if len(raw) == 3000 and known is None and ("_partial" in args or "_truncated" in args):
                known = _known_calls(d)
                args = _args(raw, known)
            if ev.get("tool") == "finish":          # sessions recorded while the model ended a task with finish
                pending = None
                yield {"kind": "finish", "summary": str(args.get("summary", "")), "partial": bool(args.get("_partial")),
                       "ts": ev.get("ts")}
            else:
                pending = {"kind": str(ev.get("tool")), "args": args, "result": None}
        elif kind == "tool_result":
            if pending and pending["kind"] == ev.get("tool"):
                pending["result"] = ev
                yield pending
                pending = None
        elif kind == "transcript_edit":
            yield {"kind": "edit", "you": ev.get("when") == "between turns", "before": ev.get("items_before"),
                   "after": ev.get("items_after"), "tokens_before": ev.get("tokens_before"),
                   "tokens_after_est": ev.get("tokens_after_est"), "images_before": ev.get("images_before"),
                   "images_after": ev.get("images_after"), "viewed": ev.get("viewed")}
        elif kind in ("compaction", "compaction_failed"):
            yield {"kind": kind, **{k: ev.get(k) for k in (
                "tokens_before", "estimated_tokens_after", "error", "archive")}}
        elif kind == "interrupt":
            yield {"kind": "interrupt", "ts": ev.get("ts")}
        elif kind == "reasoning":
            yield {"kind": "reasoning", "text": str(ev.get("text", "")), "ts": ev.get("ts")}
        elif kind == "changes":                      # the files a turn changed, as the web interface recorded them
            yield {"kind": "changes", "files": ev.get("files") or [], "commit": ev.get("commit"), "to": ev.get("to")}
        elif kind == "rewind":
            yield {"kind": "rewind", "users": ev.get("users")}
        elif kind == "refusal":
            yield {"kind": "refusal", "details": ev.get("details")}
        elif kind == "turn_end":
            yield {"kind": "turn_end", "status": ev.get("status"), "summary": ev.get("summary", ""),
                   "ts": ev.get("ts")}
        elif kind == "model_call":
            yield {"kind": "step", **{k: ev.get(k) for k in (
                "model", "input_tokens", "cached_tokens", "output_tokens")}}
    if pending:
        yield pending


def bash_output(entry: dict[str, Any]) -> str:
    """The command's full output from its output file, without the "$ command" line the file starts with."""
    result = entry.get("result") or {}
    try:
        text = Path(str(result.get("output"))).read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return ""
    command = entry["args"].get("command")
    prefix = f"$ {command}\n" if isinstance(command, str) else None
    return text[len(prefix):] if prefix and text.startswith(prefix) else text.split("\n", 1)[-1]


def picture_folder(d: Path, *, queued: bool = False) -> Path:
    root = d.resolve()
    return (root / ".state" / "queue" if queued else root) / "images"


def stored_images(d: Path) -> list[Path]:
    try:
        folder = picture_folder(d)
        if folder.resolve() != folder:
            return []
        return sorted((p for p in folder.iterdir() if PICTURE_NAME.fullmatch(p.name)),
                      key=lambda p: (int(p.stem), p.name))
    except (OSError, RuntimeError):
        return []


def store_parts(d: Path, parts: list[dict[str, Any]]) -> list[str]:
    saved: list[Path] = []
    try:
        for part in parts:
            saved.append(store_image(d, base64.b64decode(part["image_url"].split(",", 1)[1])))
        return [path.name for path in saved]
    except Exception:
        for path in saved:
            path.unlink(missing_ok=True)
        raise


def store_image(d: Path, data: bytes, *, queued: bool = False) -> Path:
    folder = picture_folder(d, queued=queued)
    if folder.resolve() != folder:
        raise OSError("The conversation's image folder is linked to another location.")
    folder.mkdir(parents=True, exist_ok=True)
    ext = {"image/png": ".png", "image/jpeg": ".jpg",
           "image/gif": ".gif", "image/webp": ".webp"}.get(image_mime(data), ".bin")
    number = max((int(p.stem) for p in folder.iterdir() if p.stem.isdecimal()), default=0) + 1
    # An absent file can still be referenced by name in history or by a pending retry.
    sequence = folder / ".sequence"
    if not queued:
        try:
            number = max(number, int(sequence.read_text(encoding="utf-8")) + 1)
        except FileNotFoundError:
            number = max(number, 1 + sum(int(e.get("images") or 0) for e in journal(d) if e.get("kind") == "user"))
    while True:
        path = folder / f"{number:04d}{ext}"
        try:
            with path.open("xb") as stream:
                stream.write(data)
        except FileExistsError:                         # another writer may have chosen this number meanwhile
            number += 1
            continue
        try:
            if not queued:
                session._atomic_write_json(sequence, number)
            return path
        except OSError:
            path.unlink(missing_ok=True)
            raise


# ---- HTML -------------------------------------------------------------------------------------------------------- #
CSS = """
:root { --bg:#ffffff; --fg:#1f2328; --dim:#6e7781; --card:#f6f8fa; --line:#d8dee4; --ok:#1a7f37;
  --err:#cf222e; --add:#dafbe1; --del:#ffebe9; --code:#eff1f3; --you:#eff1f3; --link:#0969da; }
@media (prefers-color-scheme: dark) { :root { --bg:#0d1117; --fg:#e6edf3; --dim:#8b949e; --card:#161b22; --line:#30363d;
  --ok:#4eba65; --err:#ff6b6b; --add:#12301d; --del:#3d1a20; --code:#1f242c; --you:#1f242c;
  --link:#58a6ff; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg); font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",
  Helvetica,Arial,sans-serif; }
main { max-width:880px; margin:0 auto; padding:40px 20px 80px; }
a { color:var(--link); text-underline-offset:2px; }
header h1 { font-size:24px; line-height:1.3; margin:0 0 8px; }
.meta { color:var(--dim); font-size:13px; }
.stats { display:flex; flex-wrap:wrap; gap:8px; margin:16px 0 32px; }
.stat { background:var(--card); border:1px solid var(--line); border-radius:8px; padding:6px 12px; font-size:13px; }
.stat b { display:block; font-size:16px; }
.entry { margin:18px 0; }
.mine { display:flex; flex-direction:column; align-items:flex-end; }
.you { max-width:80%; background:var(--you); border-radius:18px; padding:9px 15px; white-space:pre-wrap;
  overflow-wrap:anywhere; }
.you:empty { display:none; }
.mine img.att { max-width:80%; }
@media (max-width:600px) { .you, .mine img.att { max-width:92%; } }
.label { font-size:12px; color:var(--dim); text-transform:uppercase; letter-spacing:.04em; margin-bottom:4px; }
.reply > :first-child { margin-top:0; } .reply > :last-child { margin-bottom:0; }
.reply pre, pre.out { background:var(--code); border-radius:6px; padding:10px 12px; overflow-x:auto; font-size:13px;
  line-height:1.45; }
code { font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace; font-size:.92em; }
.reply :not(pre) > code { background:var(--code); padding:1px 5px; border-radius:4px; }
.reply table { border-collapse:collapse; } .reply td, .reply th { border:1px solid var(--line); padding:4px 10px; }
details.tool { border:1px solid var(--line); border-radius:8px; background:var(--card); }
details.tool > summary { cursor:pointer; padding:8px 12px; list-style:none; display:flex; gap:8px; align-items:baseline;
  font-size:14px; }
details.tool > summary::-webkit-details-marker { display:none; }
details.tool[open] > summary { border-bottom:1px solid var(--line); }
.dot { color:var(--ok); } .bad .dot { color:var(--err); }
.name { font-weight:600; } .arg { font-family:ui-monospace,Menlo,monospace; font-size:13px; overflow:hidden;
  text-overflow:ellipsis; white-space:nowrap; flex:1; min-width:0; }
.side { color:var(--dim); font-size:12px; white-space:nowrap; }
details.tool .body { padding:4px 12px 12px; }
pre.out { margin:8px 0 0; white-space:pre-wrap; overflow-wrap:anywhere; }
.diff { font-family:ui-monospace,Menlo,monospace; font-size:13px; line-height:1.45; overflow-x:auto; margin-top:8px; }
.diff div { white-space:pre; padding:0 8px; } .diff .a { background:var(--add); } .diff .d { background:var(--del); }
.diff .f { color:var(--dim); padding-top:6px; }
.note { color:var(--dim); font-size:13px; text-align:center; margin:22px 0; }
.note::before, .note::after { content:"—"; margin:0 8px; color:var(--line); }
.done { border-left:3px solid var(--ok); padding:2px 14px; }
img.att { max-width:100%; border-radius:6px; border:1px solid var(--line); margin-top:8px; display:block; }
footer { color:var(--dim); font-size:12px; margin-top:48px; text-align:center; }
"""


def _img(path: Path, *, stored: bool = False) -> str:
    try:
        with open_regular_file(path if stored else path.resolve()) as (stream, size):
            if size > EXPORT_IMAGE_MAX:
                return ""
            data = stream.read(size + 1)
    except (OSError, ValueError, RuntimeError):
        return ""
    mime = image_mime(data)
    if not mime or len(data) != size:
        return ""
    return (f'<img class="att" alt="{html.escape(path.name)}" '
            f'src="data:{mime};base64,{base64.b64encode(data).decode()}">')


def _tool(cls: str, name: str, arg: str, side: str, body: str, open_: bool = False) -> str:
    return (f'<details class="tool {cls}"{" open" if open_ else ""}><summary><span class="dot">●</span>'
            f'<span class="name">{html.escape(name)}</span><span class="arg">{html.escape(arg)}</span>'
            f'<span class="side">{html.escape(side)}</span></summary><div class="body">{body}</div></details>')


def _diff(patch: str) -> str:
    rows = []
    for line in patch.splitlines():
        if line in ("*** Begin Patch", "*** End Patch"):
            continue
        cls = "f" if line.startswith("***") or line.startswith("@@") else "a" if line.startswith("+") else \
            "d" if line.startswith("-") else ""
        rows.append(f'<div class="{cls}">{html.escape(line) or " "}</div>')
    return f'<div class="diff">{"".join(rows)}</div>'


def _html_entries(d: Path, cwd: Path) -> Iterator[str]:
    from markdown_it import MarkdownIt
    render = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable(["table", "strikethrough"]).render

    def rel(path: str) -> str:
        p = Path(path)
        return str(p.relative_to(cwd)) if p.is_absolute() and p.is_relative_to(cwd) else path

    for e in timeline(d, with_pictures=True):
        k = e["kind"]
        if k == "user":
            label = '<div class="label">Sent while the model worked</div>' if e.get("queued") else ""
            yield f'<div class="entry mine">{label}<div class="you">{html.escape(e["text"])}</div>'
            for picture in e.get("pictures", ()):
                yield _img(picture, stored=True)
            yield "</div>\n"
        elif k == "shared":
            yield ('<div class="entry"><div class="label">You · shared output</div><pre class="out">'
                   f'{html.escape(e["text"])}</pre></div>\n')
        elif k == "assistant":
            yield f'<div class="entry reply">{render(e["text"])}</div>\n'
        elif k == "bash":
            r = e.get("result") or {}
            command = str(e["args"].get("command") or e["args"].get("_truncated") or "")    # _truncated: unreadable
            ok = r.get("exit_code") == 0 and not r.get("killed")
            side = ("killed (timeout)" if r.get("killed") else f"exit {r.get('exit_code')}") + (
                f" · {r.get('duration_s')}s" if r.get("duration_s") is not None else "") if r else "interrupted"
            lines = bash_output(e).rstrip("\n").splitlines()
            if len(lines) > MAX_OUTPUT_LINES:
                half = MAX_OUTPUT_LINES // 2
                lines = lines[:half] + [f"… {len(lines) - MAX_OUTPUT_LINES} lines …"] + lines[-half:]
            body = (f'<pre class="out"><code>$ {html.escape(command)}</code></pre>'
                    + (f'<pre class="out">{html.escape(chr(10).join(lines))}</pre>' if lines else ""))
            arg = command.splitlines()[0] if command else ""
            yield '<div class="entry">' + _tool("" if ok else "bad", "Bash", arg, side, body) + "</div>\n"
        elif k == "apply_patch":
            r = e.get("result") or {}
            patch = str(e["args"].get("patch") or e["args"].get("_truncated") or "")
            files = r.get("files") or [ln.split(":", 1)[1].strip() for ln in patch.splitlines()
                                        if ln.startswith(("*** Update File:", "*** Add File:", "*** Delete File:"))]
            adds = sum(1 for ln in patch.splitlines() if ln.startswith("+"))
            dels = sum(1 for ln in patch.splitlines() if ln.startswith("-"))
            ok = r.get("ok", True) is not False
            body = _diff(patch) + ("" if ok else f'<pre class="out">{html.escape(str(r.get("error", "")))}</pre>')
            arg = ", ".join(rel(f) for f in files)
            yield '<div class="entry">' + _tool("" if ok else "bad", "Edit", arg, f"+{adds} −{dels}", body) + "</div>\n"
        elif k == "view_image":
            r = e.get("result") or {}
            path = Path(str(r.get("path") or e["args"].get("path") or ""))
            ok = r.get("ok", True) is not False
            body = _img(path) if ok else ""
            yield '<div class="entry">' + _tool("" if ok else "bad", "View", rel(str(path)), "", body) + "</div>\n"
        elif k == "finish":
            cut = '<p class="note">… the rest of this reply was not kept in the log</p>' if e.get("partial") else ""
            yield f'<div class="entry done reply">{render(e["summary"])}{cut}</div>\n'
        elif k == "edit" and e.get("viewed"):
            from freehand.ui import viewed_note
            yield '<div class="entry">' + _tool("", "View", viewed_note(e["viewed"]), "", "") + "</div>\n"
        elif k == "edit":
            who = "You edited the context" if e["you"] else "The model edited its context"
            from freehand.ui import edit_note
            yield f'<div class="note">✂ {who}: {html.escape(edit_note(e))}</div>\n'
        elif k in ("compaction", "compaction_failed"):
            from freehand.ui import compaction_note
            yield f'<div class="note">{html.escape(compaction_note(e))}</div>\n'
        elif k == "interrupt":
            yield '<div class="note">Interrupted</div>\n'
        elif k == "refusal":
            yield '<div class="note">The model declined to continue</div>\n'


def html_chunks(d: Path) -> Iterator[str]:
    s = session.info(d)
    meta = s.get("meta") or {}
    try:
        cfg = json.loads((d / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cfg = {}
    title = s.get("title") or d.name
    stats = []
    if meta:
        inp = int(meta.get("input_tokens") or 0)
        cached = f"{100 * int(meta.get('cached_tokens') or 0) / inp:.0f}%" if inp else "–"
        cost = (("≈" if meta.get("auth") == "chatgpt" else "") + f"${float(meta.get('cost_usd') or 0):.2f}"
                if meta.get("cost_known", True) else "unknown")
        stats = [("Model calls", str(meta.get("model_calls", 0))), ("Tool calls", str(meta.get("tool_calls", 0))),
                 ("Input tokens", f"{inp:,}"), ("Cached", cached),
                 ("Output tokens", f"{int(meta.get('output_tokens') or 0):,}"),
                 ("Cost at API prices" if meta.get("auth") == "chatgpt" else "Cost", cost),
                 ("Context edits", str(meta.get("transcript_edits", 0)))]
    started = str(s.get("created") or "").replace("T", " ")[:16]
    head = (f'<header><h1>{html.escape(title)}</h1><div class="meta">{html.escape(str(cfg.get("model") or ""))} · '
            f'{html.escape(str(cfg.get("reasoning_effort") or ""))} · {html.escape(str(s.get("cwd") or ""))} · '
            f'started {html.escape(str(started))}</div></header>'
            + '<div class="stats">' + "".join(f'<div class="stat"><b>{html.escape(v)}</b>{html.escape(k)}</div>'
                                              for k, v in stats) + "</div>")
    yield ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
           f'<meta http-equiv="Content-Security-Policy" content="{HTML_EXPORT_POLICY}">'
           '<meta name="referrer" content="no-referrer">'
           '<meta name="viewport" content="width=device-width, initial-scale=1">'
           f'<title>{html.escape(title)} · Freehand</title><style>{CSS}</style></head><body><main>{head}')
    yield from _html_entries(d, Path(str(s.get("cwd") or "/")))
    yield (f"<footer>Exported from Freehand {__version__} on {time.strftime('%Y-%m-%d %H:%M')} · session "
           f"{html.escape(d.name)}</footer></main></body></html>\n")


def export_html(d: Path) -> str:
    return "".join(html_chunks(d))
