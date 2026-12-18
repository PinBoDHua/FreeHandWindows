"""The footer's session statistics: rounds, steps, timings, token use and context parts."""
from __future__ import annotations

import pytest

from freehand import session
from fakes import FakeResponses, call, say
from repl_driver import wait_until
from test_server import Client


@pytest.fixture()
def project(tmp_path):
    c = Client(tmp_path / "project")
    yield c
    c.close()


def test_stats_follow_a_turn_and_live_events(tmp_path, project):
    srv = FakeResponses([[call("bash", 1, command="echo hi")], [say("All done.")]])
    try:
        session.save_setting("api_base", srv.url)
        session.set_trust(project.hub.cwd, True)
        status, made = project.request("/api/sessions", {})
        assert status == 200
        sid = made["id"]
        seen = []
        project.events(sid, seen)
        assert project.request(f"/api/sessions/{sid}/message", {"text": "run it"}) == (200, {"result": "started"})
        wait_until(lambda: any(e["type"] == "idle" for e in seen), what="the turn to end")
    finally:
        srv.close()

    controller = project.hub.controller(sid)
    state = controller.state()
    stats = state["stats"]
    assert stats["rounds"] == 1 and stats["steps"] == 2
    assert stats["input_tokens"] == 2001 and stats["cached_tokens"] == 1800
    assert stats["output_tokens"] == 100 and stats["total_tokens"] == 2101
    assert stats["cache_hit"] == pytest.approx(1800 / 2001)
    assert stats["ttft_calls"] == 2
    assert stats["model_time_s"] > 0 and stats["tool_time_s"] >= 0
    assert stats["context_tokens"] == 1001
    assert stats["context_window"] == state["context_window"]
    assert stats["context_share"] == state["context_share"]
    starts = [e for e in seen if e["type"] == "tool_start"]
    ends = [e for e in seen if e["type"] == "tool_end"]
    assert starts and starts[0]["stats"]["rounds"] == 1 and starts[0]["stats"]["steps"] == 1
    assert starts[0]["stats"]["input_tokens"] == 1000
    assert ends and ends[0]["stats"]["steps"] == 1 and ends[0]["stats"]["tool_time_s"] >= 0
    assert next(e for e in seen if e["type"] == "model_call")["stats"]["rounds"] == 1
    status, ctx = project.request(f"/api/sessions/{sid}/context")
    assert status == 200 and ctx["tokens"] == stats["context_tokens"]
    parts = ctx["parts"]
    assert set(parts) == {"system", "tools", "messages"}
    assert sum(parts.values()) == ctx["tokens"]
    assert all(isinstance(v, int) and v > 0 for v in parts.values())


def create(project):
    session.set_trust(project.hub.cwd, True)
    status, made = project.request("/api/sessions", {})
    assert status == 200, made
    return made["id"]


def test_speed_uses_generation_time_and_legacy_meta_defaults(project):
    sid = create(project)
    controller = project.hub.controller(sid)
    m = controller.agent.meta
    m.update(model_latency_s=100.0, first_token_s=20.0, ttft_calls=2, tool_latency_s=14.7,
             model_calls=4, input_tokens=1000, cached_tokens=900, output_tokens=800,
             last_context_tokens=500, cache_write_tokens=0)
    controller.agent.cfg["context_window"] = 1000
    stats = controller.stats()
    assert stats["ttft_avg_s"] == 10.0 and stats["tps"] == 10.0
    assert stats["model_time_s"] == 100.0 and stats["tool_time_s"] == 14.7
    assert stats["cache_hit"] == 0.9 and stats["total_tokens"] == 1800
    assert stats["context_window"] == 1000 and stats["context_share"] == 0.5
    m.update(first_token_s=100.0, ttft_calls=1)           # a non-streaming reply has no generation gap
    assert controller.stats()["tps"] == 8.0
    m.pop("first_token_s")
    m.pop("ttft_calls")
    stats = controller.stats()
    assert stats["ttft_avg_s"] == 0.0 and stats["tps"] == 8.0


def test_existing_session_without_a_cached_window_uses_the_model_family(project):
    sid = create(project)
    controller = project.hub.controller(sid)
    controller.agent.cfg.update(model="deepseek-v4.1-flash-1214", context_window=None)
    controller.agent.meta["last_context_tokens"] = 262_144
    state, stats = controller.state(), controller.stats()
    assert state["context_window"] == stats["context_window"] == 1_048_576
    assert state["context_share"] == stats["context_share"] == 0.25
    data = controller.context()
    assert data["window"] == 1_048_576 and sum(data["parts"].values()) == 262_144


def test_context_parts_scale_to_the_last_request(project):
    sid = create(project)
    controller = project.hub.controller(sid)
    controller.agent.items = [{"role": "user", "content": [{"type": "input_text", "text": "word " * 200}]}]
    controller.agent.meta["last_context_tokens"] = 500
    data = controller.context()
    parts = data["parts"]
    assert sum(parts.values()) == 500 and all(v > 0 for v in parts.values())
    controller.agent.meta["last_context_tokens"] = 0
    data = controller.context()
    assert data["tokens"] == 0 and sum(data["parts"].values()) > 0
