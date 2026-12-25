"""Sharing an export must not bring back discarded messages or attachments."""
from __future__ import annotations

import base64
import json
import re

import pytest

from freehand import export, session
from freehand.runtime.agent import Agent


@pytest.mark.parametrize("separator", [" ", "\u2028", "\u2029", "\x85"])
def test_markdown_rewinds_before_rendering_even_with_unicode_separators(tmp_path, separator):
    d = session.create(tmp_path, interactive=True)
    a = Agent(d)
    a.journal("user", text="First")
    a.journal("user", text="Kept follow-up", queued=True)
    a.journal("user", text="Kept context", context_only=True)
    a.journal("user", text=f"Discard{separator}this")
    a.journal("assistant", text="Discarded answer")
    a.journal("user", text="Discarded follow-up", queued=True)
    a.journal("tool_call", tool="bash", args=json.dumps({"command": "echo Discarded"}))
    a.journal("rewind", users=1)
    a.journal("user", text="Discarded replacement")
    a.journal("rewind", users=1)
    a.journal("user", text="Final version")
    text = session.export_markdown(d)
    assert "Discard" not in text and "````console" not in text
    assert "Kept follow-up" in text and "Kept context" in text and "Final version" in text


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("branch", [False, True])
def test_html_uses_original_image_numbers_even_when_messages_share_a_timestamp(tmp_path, missing, branch):
    d = session.create(tmp_path, interactive=True)
    images = [b"\x89PNG\r\n\x1a\n" + bytes([i]) * 32 for i in range(4)]
    first = export.store_image(d, images[0])
    for data in images[1:3]:
        export.store_image(d, data)
    if missing:
        first.unlink()
    agent = Agent(d)
    agent.journal("user", text="First", images=1, ts=1)
    agent.journal("user", text="Discarded", images=2, ts=1)
    if branch:
        d = session.fork(d, rewind_users=1)
        agent = Agent(d)
    else:
        agent.journal("rewind", users=1)
    export.store_image(d, images[3])
    agent.journal("user", text="Replacement", images=1, ts=1)
    page = export.export_html(d)
    embedded = [base64.b64decode(data) for data in re.findall(r'src="data:image/png;base64,([^"]+)"', page)]
    assert "Discarded" not in page and "Replacement" in page
    assert embedded == ([images[3]] if missing else [images[0], images[3]])


def test_rewind_to_start_discards_all_previous_turns(tmp_path):
    d = session.create(tmp_path, interactive=True)
    agent = Agent(d)
    agent.journal("user", text="Discarded")
    agent.journal("assistant", text="Discarded answer")
    agent.journal("rewind", users=0)
    agent.journal("user", text="New conversation")
    for text in (session.export_markdown(d), export.export_html(d)):
        assert "Discarded" not in text and "New conversation" in text


def test_after_rewinds_accepts_old_records_missing_new_fields():
    events = [
        {"kind": "user", "text": "Old first"},
        {"kind": "assistant", "text": "Old answer"},
        {"kind": "user", "text": "Old second"},
        {"kind": "assistant", "text": "Old discarded answer"},
        {"kind": "rewind", "users": 1},
        {"kind": "user", "text": "Kept replacement"},
    ]
    assert [e["text"] for e in export.after_rewinds(events) if "text" in e] == [
        "Old first", "Old answer", "Kept replacement"]


def test_html_keeps_named_attachments_only_for_unrewound_messages(tmp_path):
    d = session.create(tmp_path, interactive=True)
    png = bytes([137, 80, 78, 71, 13, 10, 26, 10])
    images = [png + bytes([i]) * 32 for i in range(3)]
    names = [export.store_image(d, data).name for data in images]
    agent = Agent(d)
    agent.journal("user", text="Kept message", images=1, pictures=[names[0]], ts=1)
    agent.journal("user", text="Discarded message", images=1, pictures=[names[1]], ts=2)
    agent.journal("assistant", text="Discarded reply")
    agent.journal("rewind", users=1)
    agent.journal("user", text="Kept replacement", images=1, pictures=[names[2]], ts=3)
    page = export.export_html(d)
    assert "Discarded" not in page and "Kept message" in page and "Kept replacement" in page
    embedded = [base64.b64decode(data) for data in re.findall(r'src="data:image/png;base64,([^"]+)"', page)]
    assert embedded == [images[0], images[2]]
    markdown = session.export_markdown(d)
    assert "Discarded" not in markdown and "Kept message" in markdown and "Kept replacement" in markdown


def test_html_shows_what_the_person_sent_as_a_bubble_on_the_right_and_links_in_a_colour_of_the_theme(tmp_path):
    d = session.create(tmp_path, interactive=True)
    agent = Agent(d)
    agent.journal("user", text="Convert <this> file")
    agent.journal("assistant", text="See [the csv module](https://docs.python.org/3/library/csv.html).")
    agent.journal("user", text="And the tests", queued=True)
    page = export.export_html(d)
    assert '<div class="entry mine"><div class="you">Convert &lt;this&gt; file</div></div>' in page
    # the side it is on says whose it is; only a message sent while the model worked is still named
    assert [label for label in re.findall(r'<div class="label">([^<]*)</div>', page)] == ["Sent while the model worked"]
    rule = re.search(r"\n\.you \{([^}]*)\}", page).group(1)
    assert "max-width:80%" in rule and "border-left" not in rule
    assert ".mine { display:flex; flex-direction:column; align-items:flex-end; }" in page
    # a browser's own link blue cannot be read on the dark page, so each theme names its own
    assert "a { color:var(--link);" in page and len(re.findall(r"--link:#[0-9a-f]{6}", page)) == 2


def test_visible_texts_skips_tool_records_and_applies_rewinds(tmp_path):
    d = session.create(tmp_path, interactive=True)
    a = Agent(d)
    a.journal("user", text="<context>demo</context>\nFirst")
    a.journal("tool_call", tool="bash", args=json.dumps({"command": "echo hidden"}))
    a.journal("tool_result", tool="bash", output="hidden output " * 500)
    a.journal("assistant", text="First answer")
    a.journal("user", text="Discarded")
    a.journal("assistant", text="Discarded answer")
    a.journal("rewind", users=1)
    a.journal("user", text="Second")
    assert list(export.visible_texts(d)) == ["First", "First answer", "Second"]
