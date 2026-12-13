"""CLI session selection and model overrides shared by interactive and print mode."""
import json
import sys

import pytest

from freehand import cli, session, ui
from freehand.runtime import agent, providers


@pytest.mark.parametrize("interactive", [False, True])
def test_resume_recalculates_model_settings_without_changing_defaults(tmp_path, monkeypatch, interactive):
    monkeypatch.chdir(tmp_path)
    session.save_setting("gateway", {"api_base": "https://example.invalid/v1"})
    session.save_setting("model", "previous")
    model = "gemini-2.5-pro"
    session.save_setting("model_options", {model: {"max_output_tokens": 501}})
    directory = session.create(tmp_path, interactive=True)
    before = session.read_settings()
    monkeypatch.setattr(session, "model_efforts", lambda cfg, model=None: ["low", "medium"])
    monkeypatch.setattr(session, "credentials_problem", lambda cfg: None)
    seen = []

    def record(runner):
        seen.append((runner.cfg.copy(), runner.provider.name))
        return 0

    def submit(runner, *args, **kwargs):
        record(runner)
        return "replied", "ok"

    monkeypatch.setattr(ui.Interactive, "run", lambda app: record(app.agent))
    monkeypatch.setattr(agent.Agent, "submit", submit)
    monkeypatch.setattr(sys, "stdin", type("TTY", (), {"isatty": lambda self: True})())
    args = ["--resume", directory.name, "--model", model, "--effort", "high"]
    assert cli.main(args if interactive else args + ["-p", "continue"]) == 0
    (config, provider), = seen
    assert provider == config["provider"] == providers.CHAT
    assert config["context_window"] == session.context_window(model) and config["context_window"]
    assert config["max_output_tokens"] == 501 and config["reasoning_effort"] == "medium"
    assert json.loads((directory / "config.json").read_text())["model"] == model
    assert session.read_settings() == before


def test_resume_picker_and_print_continue_include_the_same_latest_session(tmp_path, monkeypatch):
    for interactive, asked in ((True, 1), (False, 2)):
        directory = session.create(tmp_path, interactive=interactive)
        (directory / "messages.json").write_text(json.dumps([{"time": asked}]))
    opened = []
    monkeypatch.setattr(ui, "run_headless", lambda d, **kw: (opened.append(d) or 0, "ok"))
    assert cli.run_print("continue", tmp_path, {}, cont=True) == 0
    assert [cli.pick_session(tmp_path, None, latest=True)] == opened == [directory]
    app = ui.Interactive(session.create(tmp_path, interactive=True), tmp_path)
    choices = []
    monkeypatch.setattr(ui, "session_rows", lambda found, **kw: choices.extend(s["path"] for s in found))
    monkeypatch.setattr(app, "select", lambda *args, **kw: None)
    app.resume()
    assert choices[0] == directory
