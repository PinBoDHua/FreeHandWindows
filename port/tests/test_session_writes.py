"""Saving a session in one thread must not break a page's read of it in another (Windows sharing errors)."""
import json
import threading
import time
from pathlib import Path

from freehand import session
from freehand.runtime.agent import Agent


def test_reading_session_metadata_while_it_is_replaced_never_raises(tmp_path):
    d = tmp_path / "session"
    (d / ".state").mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({"id": d.name, "title": "start", "cwd": str(tmp_path),
                                               "created": time.time()}))
    (d / ".state" / "meta.json").write_text(json.dumps({"turn": 0}))
    (d / "messages.json").write_text(json.dumps([{"items": 0, "commit": None, "text": "hi",
                                                 "time": time.time()}]))
    stop, errors = threading.Event(), []

    def writer():
        number = 0
        while not stop.is_set():
            number += 1
            session._atomic_write_json(d / "session.json", {
                "id": d.name, "title": f"t{number}", "cwd": str(tmp_path), "created": time.time()})
            session._atomic_write_json(d / ".state" / "meta.json", {"turn": number})

    def reader():
        try:
            while not stop.is_set():
                session.info(d)
        except BaseException as exc:       # noqa: BLE001 - the assertion reports it
            errors.append(exc)

    threads = [threading.Thread(target=writer) for _ in range(2)]
    threads += [threading.Thread(target=reader) for _ in range(6)]
    for thread in threads:
        thread.start()
    time.sleep(2.0)
    stop.set()
    for thread in threads:
        thread.join(10)
    assert not errors, errors[:3]
    assert session.info(d)["title"].startswith("t")


def test_updating_session_json_keeps_a_field_written_meanwhile(tmp_path):
    d = tmp_path / "s"
    (d / ".state").mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({"title": "old", "cwd": str(tmp_path)}))
    session.update_session_json(d, title="new")
    session.update_session_json(d, acp_mcp_names=["bound"])
    data = json.loads((d / "session.json").read_text(encoding="utf-8"))
    assert data == {"title": "new", "cwd": str(tmp_path), "acp_mcp_names": ["bound"]}



def test_sync_restores_one_verified_session_snapshot(tmp_path, monkeypatch):
    reader, writer = Agent(tmp_path), Agent(tmp_path)
    first = [writer.provider.user([{"type": "input_text", "text": "first"}])]
    second = [writer.provider.user([{"type": "input_text", "text": "second"}])]
    writer.items = first
    writer.meta["turn"] = 1
    writer.save_transcript()
    writer.save_meta()
    first_digest = writer.transcript_sha
    read_bytes, reads = Path.read_bytes, 0

    def publish_while_syncing(path):
        nonlocal reads
        raw = read_bytes(path)
        if path == tmp_path / "transcript.json":
            reads += 1
            if reads == 1:
                writer.items = second
                writer.meta["turn"] = 2
                writer.save_transcript()
                writer.save_meta()
        return raw

    monkeypatch.setattr(Path, "read_bytes", publish_while_syncing)
    assert reader.sync()
    assert reads == 1
    assert reader.transcript_sha == first_digest
    assert reader.meta["turn"] == 1 and reader.items == first

    assert reader.sync()
    assert reads == 2
    assert reader.transcript_sha == writer.transcript_sha
    assert reader.meta["turn"] == 2 and reader.items == second
