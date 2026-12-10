"""One malformed metadata file must not prevent other saved sessions from being listed."""
from __future__ import annotations

import json
import os

import pytest

from freehand import session


@pytest.mark.parametrize("bad", [None, [], "broken", 42])
def test_invalid_session_record_is_skipped_without_hiding_healthy_sessions(tmp_path, bad):
    healthy = session.create(tmp_path, interactive=True)
    session.set_title(healthy, "Healthy")
    (healthy / "messages.json").write_text('[{"time": 1, "text": "hello"}]')
    broken = session.sessions_dir() / "broken"
    broken.mkdir()
    (broken / "session.json").write_text(json.dumps(bad))
    assert [item["id"] for item in session.all_sessions()] == [healthy.name]


@pytest.mark.parametrize("bad", [None, [], "broken", 42])
def test_invalid_runtime_metadata_keeps_the_session_available(tmp_path, bad):
    saved = session.create(tmp_path, interactive=True)
    session.set_title(saved, "Saved")
    (saved / "messages.json").write_text('[{"time": 1, "text": "hello"}]')
    (saved / ".state").mkdir(exist_ok=True)
    (saved / ".state" / "meta.json").write_text(json.dumps(bad))
    item = session.info(saved)
    assert item["title"] == "Saved"
    assert item["meta"] == {}
    assert item["has_messages"] is True


def test_bare_list_transcript_keeps_title_and_forks(tmp_path):
    saved = session.create(tmp_path, interactive=True)
    (saved / "messages.json").write_text('[{"time": 1, "text": "hello"}]')
    (saved / "transcript.json").write_text(
        json.dumps([{"role": "user", "content": "hello from a bare list"}])
    )

    assert session.first_user_text(saved) == "hello from a bare list"
    rows = session.all_sessions()
    assert [r["id"] for r in rows] == [saved.name]
    assert rows[0]["title"] == "hello from a bare list"

    branch = session.fork(saved)
    assert json.loads((branch / "transcript.json").read_text()) == {
        "items": [{"role": "user", "content": "hello from a bare list"}]
    }


def test_listing_refreshes_replaced_records_and_does_not_share_mutable_metadata(tmp_path):
    saved = session.create(tmp_path, interactive=True)
    session.set_title(saved, "Initial")
    meta = saved / ".state" / "meta.json"
    meta.parent.mkdir(exist_ok=True)
    meta.write_text('{"turn": 1, "nested": {"value": 1}}')
    record, = session.all_sessions()
    record["meta"]["nested"]["value"] = 0
    assert session.info(saved)["meta"]["nested"]["value"] == 1

    session.set_title(saved, "Renamed")
    modified = meta.stat().st_mtime_ns
    replacement = meta.with_suffix(".tmp")
    replacement.write_text('{"turn": 2, "nested": {"value": 1}}')
    os.utime(replacement, ns=(modified, modified))
    replacement.replace(meta)
    record, = session.for_cwd(tmp_path)
    assert (record["title"], record["turns"]) == ("Renamed", 2)
    meta.unlink()
    assert session.all_sessions() == []


@pytest.mark.parametrize(
    "bad_transcript",
    [
        None,
        {"items": 5},
        {"items": [1]},
        [{"role": "user", "content": 123}],
    ],
)
def test_malformed_transcript_shape_does_not_crash_listing_or_fork(tmp_path, bad_transcript):
    saved = session.create(tmp_path, interactive=True)
    (saved / "messages.json").write_text('[{"time": 1, "text": "hello"}]')
    (saved / "transcript.json").write_text(json.dumps(bad_transcript))

    assert session.first_user_text(saved) == ""
    rows = session.all_sessions()
    assert [r["id"] for r in rows] == [saved.name]
    assert rows[0]["title"] == ""

    branch = session.fork(saved)
    expected_items = (
        [{"role": "user", "content": 123}]
        if isinstance(bad_transcript, list)
        else []
    )
    assert json.loads((branch / "transcript.json").read_text()) == {"items": expected_items}
