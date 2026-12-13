"""Saving a session in one thread must not break a page's read of it in another (Windows sharing errors)."""
import json
import threading
import time
from pathlib import Path

import pytest

from fake_providers import FakeAnthropic, text
from fakes import FakeResponses, say
from freehand import control, session, ui
from freehand.runtime.agent import Agent


def test_two_windows_send_to_the_new_provider_with_its_own_format(tmp_path, monkeypatch):
    monkeypatch.setenv("GW", "fixture")
    gpt, claude = FakeResponses([[say("one")], [say("three")]]), FakeAnthropic([[text("two")]])
    try:
        session.write_settings({"gateway": {"api_base": gpt.url + "/v1", "anthropic_api_base": claude.url,
                                             "api_key_env": "GW"}, "model": "gpt-first"})
        d = session.create(tmp_path, interactive=True)
        first, second = control.Controller(d, tmp_path), control.Controller(d, tmp_path)
        assert first.agent.submit("first") == ("replied", "one")
        second.configure("model", "claude-new")
        assert first.agent.submit("second") == ("replied", "two")
        first.configure("model", "gpt-last")
        assert second.agent.submit("third") == ("replied", "three")
    finally:
        gpt.close()
        claude.close()
    assert [r["model"] for r in gpt.requests] == ["gpt-first", "gpt-last"]
    assert [r["model"] for r in claude.requests] == ["claude-new"]
    assert "add it as an image block to" in claude.requests[0]["system"]
    messages = json.dumps(claude.requests[0]["messages"])
    assert "input_text" not in messages and "first" in messages and "second" in messages
    assert "two" in json.dumps(gpt.requests[-1]["input"])
    assert "add it as an input_image part to" in gpt.requests[-1]["instructions"]


def test_config_sync_in_an_empty_session_and_across_unchanged_transcripts(tmp_path):
    session.save_setting("gateway", {"api_base": "https://gateway.example/v1"})
    d = session.create(tmp_path, interactive=True)
    first, second = control.Controller(d, tmp_path), control.Controller(d, tmp_path)
    second.configure("model", "claude-first")
    assert not (d / "transcript.json").exists()
    assert first.agent.sync() and first.agent.provider.name == "anthropic"
    first.agent.add_user_context("shared")
    assert second.agent.sync() and second.agent.items == first.agent.items
    before = (d / "transcript.json").read_bytes()
    terminal = object.__new__(ui.Interactive)
    terminal.agent, terminal.dir, terminal.overrides = first.agent, d, {}
    terminal.set_config("model", "claude-new")
    assert (d / "transcript.json").read_bytes() == before
    second.refresh()
    assert second.agent.cfg["model"] == "claude-new"
    assert not second.agent.sync()


def test_config_change_cannot_convert_a_session_that_is_being_written(tmp_path):
    session.save_setting("gateway", {"api_base": "https://gateway.example/v1"})
    d = session.create(tmp_path, interactive=True)
    controller = control.Controller(d, tmp_path)
    controller.agent.add_user_context("keep")
    before = [(d / name).read_bytes() for name in ("config.json", "transcript.json")]
    with Agent(d)._session_lock(), pytest.raises(control.ControlError):
        controller.configure("model", "claude-next")
    assert before == [(d / name).read_bytes() for name in ("config.json", "transcript.json")]


def test_failed_api_conversion_keeps_both_the_previous_format_and_settings(tmp_path, monkeypatch):
    session.save_setting("gateway", {"api_base": "https://gateway.example/v1"})
    d = session.create(tmp_path, interactive=True)
    controller = control.Controller(d, tmp_path)
    controller.agent.add_user_context("keep")
    paths = [d / name for name in ("config.json", "transcript.json", ".state/transcript.last_good.json",
                                   ".state/meta.json")]
    before = [p.read_bytes() for p in paths]

    def fail():
        raise OSError("disk full")

    monkeypatch.setattr(controller.agent, "save_meta", fail)
    with pytest.raises(control.ControlError, match="disk full"):
        controller.configure("model", "claude-next")
    assert before == [p.read_bytes() for p in paths]
    assert controller.agent.provider.name == "openai-responses"
    assert controller.agent.items == json.loads(before[1])["items"]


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
