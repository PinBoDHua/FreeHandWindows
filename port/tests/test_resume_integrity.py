import io
import threading

import pytest
from rich.console import Console

from freehand import cli, hooks, inputs, session, tui, ui


def test_resume_selects_saved_folder_before_hooks_shell_and_files(tmp_path, monkeypatch):
    a = tmp_path / "项目 A"
    a.mkdir()
    session.set_trust(a, True)
    d = session.create(a, interactive=True)
    calls = []
    monkeypatch.setattr(hooks, "attach", lambda agent, directory, cwd: calls.append(cwd))
    monkeypatch.setattr(inputs, "run_shell", lambda cmd, cwd, limit: (0, calls.append(cwd) or "ok"))
    app = ui.Interactive(d, tmp_path, console=Console(file=io.StringIO()))
    app.shell("!!echo ok")
    assert calls == [a, a]
    assert app.cwd == app.renderer.workdir == app.snaps.workdir == a
    other = session.create(tmp_path, interactive=True)
    app.open(other)
    assert calls[-1] == app.cwd == tmp_path
    a.rename(tmp_path / "moved")
    with pytest.raises(FileNotFoundError):
        app.open(d)
    assert app.dir == other and app.cwd == tmp_path and not a.exists()


@pytest.mark.parametrize("switch,with_id", [("--fork", True), ("--fork", False), ("--fork-session", True)])
def test_print_forks_before_submitting(tmp_path, monkeypatch, switch, with_id):
    monkeypatch.chdir(tmp_path)
    source = session.create(tmp_path, interactive=True)
    (source / "log").mkdir(exist_ok=True)
    (source / "messages.json").write_text('[{"time": 1}]')
    paths = ("log/journal.jsonl", "transcript.json", "snapshots.json")
    before = dict(zip(paths, (b"", b'{"items":[]}', b"[]")))
    for name, body in before.items():
        (source / name).write_bytes(body)
    targets = []

    def run(directory, **kwargs):
        targets.append(directory)
        for name in paths:
            (directory / name).write_bytes(b"updated")
        return 0, "ok"

    monkeypatch.setattr(ui, "run_headless", run)
    args = ["--resume", source.name] if with_id else ["-c"]
    assert cli.main(["-p", "follow up", switch, *args]) == 0
    assert {name: (source / name).read_bytes() for name in paths} == before
    assert len(targets) == 1 and targets[0] != source


def test_cli_fork_does_not_copy_an_in_progress_turn(tmp_path):
    from freehand.runtime.agent import Agent
    source = session.create(tmp_path, interactive=True)
    with Agent(source)._session_lock():
        with pytest.raises(RuntimeError):
            session.fork(source)
    assert list(session.sessions_dir().iterdir()) == [source]


def test_history_jump_and_background_print_finish_in_either_order(monkeypatch):
    log = tui.ScreenLog()
    console = Console(file=log, width=50)
    output = tui.LogConsole(console, log)
    barrier = threading.Barrier(2, timeout=3)
    mark, marks = log.mark, log.marks

    def printing():
        barrier.wait()
        return mark()

    def jumping():
        barrier.wait()
        return marks()

    monkeypatch.setattr(log, "mark", printing)
    monkeypatch.setattr(log, "marks", jumping)
    threads = [threading.Thread(target=console.print, args=("printed",), daemon=True),
               threading.Thread(target=log.to_mark, args=(-1,), daemon=True)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2)
    assert not any(thread.is_alive() for thread in threads)
    monkeypatch.setattr(log, "mark", mark)
    output.reflow(40)
    assert "printed" in "".join(log.lines)
