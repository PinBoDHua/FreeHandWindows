"""Studio role thinking-level defaults, max effort support and migration of older state files."""
from __future__ import annotations

import json

import pytest

from freehand import studio
import test_server


@pytest.fixture()
def client(tmp_path):
    c = test_server.Client(tmp_path)
    yield c
    c.close()


def test_role_default_efforts_and_max_effort(client, tmp_path):
    sup = client.hub.studio
    models = sup.state["settings"]["models"]
    assert models["lead"]["effort"] == "max"
    assert models["worker"]["effort"] == "high" and models["group_lead"]["effort"] == "high"
    assert models["supervisor"]["effort"] == "low" and models["secretary"]["effort"] == "low"
    assert models["pm"]["effort"] == "low" and models["subagent"]["effort"] == "low"
    assert sup._role_config("lead", str(tmp_path))["reasoning_effort"] == "max"
    assert sup._worker_overrides(str(tmp_path))["reasoning_effort"] == "high"

    # max (and xhigh) are real preferences now, not silently clamped to high
    assert sup.act({"action": "prefs", "models": {
        "lead": {"effort": "high"}, "worker": {"effort": "max"}, "subagent": {"effort": "xhigh"},
        "supervisor": {"effort": "low"}}})["ok"] is True
    assert sup._role_config("lead", str(tmp_path))["reasoning_effort"] == "high"
    assert sup._worker_overrides(str(tmp_path))["reasoning_effort"] == "max"
    assert sup._role_config("subagent", str(tmp_path))["reasoning_effort"] == "xhigh"
    assert client.hub.supervisor.state["prefs"]["effort"] == "low"
    assert sup.act({"action": "prefs", "models": {
        "supervisor": {"effort": "max"}}})["ok"] is True
    assert client.hub.supervisor.state["prefs"]["effort"] == "max"
    state = client.request("/api/studio/state")[1]
    assert state["settings"]["models"]["worker"]["effort"] == "max"
    assert state["models"]["supervisor"]["effort"] == "max"

    # invalid levels are ignored (the stored effort stays)
    assert sup.act({"action": "prefs", "models": {"lead": {"effort": "broken"}}})["ok"] is True
    assert sup.state["settings"]["models"]["lead"]["effort"] == "high"


def test_loading_an_old_state_migrates_all_low_roles_to_tuned_defaults(client):
    sup = client.hub.studio
    old = sup._default_state()
    old["version"] = 1
    for role in studio.ROLES:
        old["settings"]["models"][role] = {"connection": "", "model": "", "effort": "low"}
    old["settings"]["models"]["supervisor"] = {"connection": "abc", "model": "m", "effort": "high"}
    old["settings"]["models"]["lead"] = {"connection": "other", "model": "m-lead", "effort": "low"}
    sup.dir.mkdir(parents=True, exist_ok=True)
    (sup.dir / "state.json").write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    fresh = studio.Studio(client.hub)
    models = fresh.state["settings"]["models"]
    assert models["worker"]["effort"] == "high" and models["group_lead"]["effort"] == "high"
    assert models["secretary"]["effort"] == "low" and models["pm"]["effort"] == "low"
    assert models["subagent"]["effort"] == "low"
    # an explicit connection/model choice is kept as the person made it
    assert models["lead"]["effort"] == "low" and models["lead"]["model"] == "m-lead"
    assert models["supervisor"]["effort"] == "high"


def test_group_chat_uses_the_group_lead_model_strategy(client, tmp_path):
    sup = client.hub.studio
    assert sup.act({"action": "prefs", "models": {
        "group_lead": {"connection": "", "model": "group-model", "effort": "medium"}}})["ok"] is True
    seen = []

    def fake_run(role, system, content, tools, handler, kind, cancel, on_progress=None):
        cfg = sup._role_config(role, str(tmp_path))
        seen.append((role, cfg["model"], cfg["reasoning_effort"]))
        return "ok", "群聊回复", ""

    sup._llm_run = fake_run
    sup._run_group_lead("g1", "大家看一下")
    assert seen == [("group_lead", "group-model", "medium")]
    assert any(m.get("from") == "lead" and m.get("text") == "群聊回复" for m in sup.state["group"])
