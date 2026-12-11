"""Offline desktop hot paths on Windows, macOS and Linux.

Run with `uv run --no-sync python scripts/benchmark-local.py --browser` from a dev environment. Use `--source`
to measure a different source tree with the same workload, or `--cli` for a bundled Freehand executable. Browser
samples need Chrome (or FREEHAND_CHROME). Add `--desktop` for the development Electron app.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SESSION_COUNT = 600
HISTORY_TURNS = 1500
DIRECTORY_ENTRIES = 10_000
PAGE_SIZE = 120
LONG_SESSION = "benchmark-0000"


def prepare(project: Path, home: Path) -> None:
    for args in (["init", "-b", "main"], ["-c", "user.name=Benchmark", "-c", "user.email=bench@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Benchmark"],
                 ["remote", "add", "origin", "https://example.invalid/bench/project.git"],
                 ["update-ref", "refs/remotes/origin/main", "HEAD"], ["branch", "--set-upstream-to=origin/main"]):
        subprocess.run(["git", *args], cwd=project, capture_output=True, check=True)
    for i in range(SESSION_COUNT):
        folder = home / "sessions" / f"benchmark-{i:04d}"
        (folder / ".state").mkdir(parents=True)
        for name, data in (("session.json", {"id": folder.name, "cwd": str(project), "interactive": True,
                                              "title": f"Conversation {i}"}),
                           (".state/meta.json", {"turn": 1}), ("messages.json", [{"time": i + 1}])):
            (folder / name).write_text(json.dumps(data), encoding="utf-8")
    # Keep the Git summary workload independent of the directory listing workload.
    (project / ".git" / "info" / "exclude").write_text("/large/\n", encoding="utf-8")
    files = project / "large"
    files.mkdir()
    for i in range(DIRECTORY_ENTRIES):
        (files / f"file-{i:05}.txt").write_bytes(b"fixture\n")
    log = home / "sessions" / LONG_SESSION / "log"
    log.mkdir()
    with (log / "journal.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
        for i in range(HISTORY_TURNS):
            for event in ({"kind": "user", "text": f"Review item {i}", "ts": 3 * i},
                          {"kind": "assistant", "text": "File review with a summary. " * 20, "ts": 3 * i + 1},
                          {"kind": "turn_end", "status": "done", "ts": 3 * i + 2}):
                stream.write(json.dumps(event) + "\n")


def request(state: dict, route: str, body: bytes | None = None) -> dict:
    url = urlsplit(state["url"])
    req = urllib.request.Request(f"http://{url.netloc}{route}", data=body,
                                 headers={"Authorization": f"Bearer {state['token']}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def process_rss_mib(pid: int) -> float:
    if sys.platform == "win32":
        command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                   f"(Get-Process -Id {pid}).WorkingSet64"]
        units = 1024 ** 2
    else:
        command = ["ps", "-o", "rss=", "-p", str(pid)]
        units = 1024
    return int(subprocess.check_output(command, timeout=10)) / units


def measure_backend(source: Path, cli: Path | None, samples: int) -> tuple[dict, dict]:
    names = ("service_cold", "service_warm", "sidebar", "git_summary", "long_session_recent",
             "directory_first_page", "directory_next_page")
    results: dict[str, list[float]] = {key: [] for key in names}
    memory: dict[str, list[float]] = {"service_idle": []}
    command = [str(cli)] if cli else [sys.executable, "-m", "freehand"]
    with tempfile.TemporaryDirectory(prefix="freehand-perf-") as tmp:
        root = Path(tmp).resolve()
        project, home = root / "project", root / "fixture"
        project.mkdir()
        prepare(project, home)
        env = {**os.environ, "PYTHONPATH": str(source / "src"), "FREEHAND_WEB_IDLE_S": "60"}
        env.pop("FREEHAND_WEB_BUILD", None)
        for i in range(samples):
            current = root / f"run-{i}"
            home.rename(current)
            env["FREEHAND_HOME"] = str(current)
            state_file = current / "web.json"
            try:
                for key in ("service_cold", "service_warm"):
                    start = time.perf_counter()
                    reply = subprocess.run([*command, "web", "--background"], cwd=project, env=env, check=True,
                                           capture_output=True, text=True, timeout=50)
                    results[key].append((time.perf_counter() - start) * 1000)
                    assert json.loads(reply.stdout)["reused"] == (key == "service_warm")
                state = json.loads(state_file.read_text(encoding="utf-8"))
                memory["service_idle"].append(process_rss_mib(int(state["pid"])))

                def timed(key, route):
                    start = time.perf_counter()
                    data = request(state, route)
                    results[key].append((time.perf_counter() - start) * 1000)
                    return data

                for key, path in (("sidebar", "/api/state?" + urlencode({"cwd": str(project)})),
                                  ("git_summary", "/api/workbench/git-summary?"
                                   + urlencode({"folder": str(project), "pr": "0"}))):
                    request(state, path)  # warm the process and its caches before timing a repeated refresh
                    data = timed(key, path)
                    if key == "sidebar":
                        assert data["projects"][0]["count"] == SESSION_COUNT
                    else:
                        assert data["upstream"] == "origin/main"
                history = timed("long_session_recent", f"/api/sessions/{LONG_SESSION}?history_turns=24")
                assert history["older_history"] and sum(e["type"] == "user" for e in history["history"]) == 24
                directory = "/api/workbench/files?" + urlencode({"session": LONG_SESSION, "path": "large",
                                                                  "limit": PAGE_SIZE})
                first = timed("directory_first_page", directory)
                assert len(first["items"]) == PAGE_SIZE and first["next"]
                second = timed("directory_next_page", directory + "&" + urlencode({"after": first["next"]}))
                assert len(second["items"]) == PAGE_SIZE and first["items"][-1]["name"] < second["items"][0]["name"]
            finally:
                if state_file.exists():
                    request(json.loads(state_file.read_text(encoding="utf-8")), "/api/shutdown", b"{}")
                # The state is unlinked before the child closes its inherited log handle on Windows.
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if not state_file.exists():
                        try:
                            (current / "web.log").unlink(missing_ok=True)
                            break
                        except PermissionError:
                            pass
                    time.sleep(0.025)
                current.rename(home)
    return results, memory


def measure_terminal(source: Path, samples: int) -> list[float]:
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]
    from test_web_e2e import CDPPage, _find_chrome

    chrome = _find_chrome()
    if not chrome:
        raise SystemExit("Install Chrome or set FREEHAND_CHROME to use --browser.")
    page = CDPPage(chrome)
    try:
        page.eval((source / "src/freehand/web/terminal.js").read_text(encoding="utf-8"))
        return page.eval(r"""(() => {
          const { Screen, render } = FreehandTerminal;
          const screen = new Screen(30, 120);
          const node = document.createElement('div');
          node.style.cssText = 'height:360px;overflow:auto;white-space:pre;font:13px monospace';
          document.body.append(node);
          const line = '\x1b[32mPASS\x1b[0m terminal output with spaces and 中文\r\n';
          screen.write(line.repeat(3100));
          render(screen, node);
          const values = [];
          for (let sample = 0; sample <= SAMPLES; ++sample) {
            const start = performance.now();
            for (let batch = 0; batch < 20; ++batch) {
              screen.write(line.repeat(10));
              render(screen, node);
            }
            if (sample) values.push(performance.now() - start);
          }
          return values;
        })()""".replace("SAMPLES", str(samples)))
    finally:
        page.close()


def measure_desktop(source: Path, electron: Path | None, samples: int) -> tuple[list[float], list[float]]:
    ready, memory = [], []
    command = ["node", "scripts/smoke.js"]
    if sys.platform.startswith("linux") and os.environ.get("CI"):
        # Ubuntu's hosted runner restricts Chromium user namespaces. This is an isolated smoke profile.
        if electron is None:
            installed = subprocess.check_output(["node", "-p", "require('electron')"], cwd=source / "desktop",
                                                text=True, timeout=30)
            electron = Path(installed.strip())
        command += [str(electron), "--no-sandbox", "."]
    elif electron:
        command += [str(electron), "."]
    env = {**os.environ, "FREEHAND_DESKTOP_SMOKE_METRICS": "1"}
    env.pop("FREEHAND_BIN", None)
    for _ in range(samples):
        result = subprocess.check_output(command, cwd=source / "desktop", env=env, timeout=120)
        report = json.loads(result)
        ready.append(report["readyMs"])
        memory.append(report["electronRssKiB"] / 1024)
    return ready, memory


def summarize(metrics: dict[str, list[float]]) -> dict:
    return {key: {"median": round(statistics.median(values), 2),
                  "p95": round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 2),
                  "samples": [round(value, 2) for value in values]} for key, values in metrics.items()}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--desktop", action="store_true", help="measure the Electron development app")
    parser.add_argument("--electron", type=Path, help="optional path to a local Electron executable")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    source = args.source.resolve()
    if not (source / "src/freehand/__init__.py").is_file():
        parser.error("--source must point to the directory containing src/freehand")
    results, memory = measure_backend(source, args.cli.resolve() if args.cli else None, args.samples)
    if args.browser:
        results["terminal_20_frames"] = measure_terminal(source, args.samples)
    if args.desktop or args.electron:
        exe = args.electron.resolve() if args.electron else None
        results["desktop_ready"], memory["electron_idle_total"] = measure_desktop(source, exe, args.samples)
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=source, capture_output=True, text=True, timeout=5)
    print(json.dumps({"platform": platform.platform(), "machine": platform.machine(),
                      "processor": platform.processor(), "logical_cpus": os.cpu_count(),
                      "driver_python": platform.python_version(), "source_commit": revision.stdout.strip() or None,
                      "backend_build": "bundled" if args.cli else "source", "samples": args.samples,
                      "desktop_smoke_sandbox": not (sys.platform.startswith("linux") and bool(os.environ.get("CI"))),
                      "sessions": SESSION_COUNT, "history_turns": HISTORY_TURNS, "directory_entries": DIRECTORY_ENTRIES,
                      "metrics_ms": summarize(results), "rss_mib": summarize(memory)}, indent=2))


if __name__ == "__main__":
    main()
