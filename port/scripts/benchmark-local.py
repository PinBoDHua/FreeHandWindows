"""Offline desktop hot paths on Windows, macOS and Linux.

Run with `uv run --no-sync python scripts/benchmark-local.py --browser` from a dev environment. Use `--source`
to measure a different source tree with the same workload, or `--cli` for a bundled Freehand executable. Browser
samples use the selected source tree's terminal renderer and need Chrome (or FREEHAND_CHROME). Times are milliseconds.
"""
from __future__ import annotations

import argparse
import json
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


def request(state: dict, route: str, body: bytes | None = None) -> dict:
    url = urlsplit(state["url"])
    req = urllib.request.Request(f"http://{url.netloc}{route}", data=body,
                                 headers={"Authorization": f"Bearer {state['token']}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as response:
        return json.load(response)


def measure_backend(source: Path, cli: Path | None, samples: int) -> dict[str, list[float]]:
    results: dict[str, list[float]] = {k: [] for k in ("service_cold", "service_warm", "sidebar", "git_summary")}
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
                for key, path in (("sidebar", "/api/state?" + urlencode({"cwd": str(project)})),
                                  ("git_summary", "/api/workbench/git-summary?"
                                   + urlencode({"folder": str(project), "pr": "0"}))):
                    request(state, path)  # warm the process and its caches before timing a repeated refresh
                    start = time.perf_counter()
                    data = request(state, path)
                    results[key].append((time.perf_counter() - start) * 1000)
                    if key == "sidebar":
                        assert data["projects"][0]["count"] == SESSION_COUNT
                    else:
                        assert data["upstream"] == "origin/main"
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
    return results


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--cli", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--browser", action="store_true")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    source = args.source.resolve()
    if not (source / "src/freehand/__init__.py").is_file():
        parser.error("--source must point to the directory containing src/freehand")
    results = measure_backend(source, args.cli.resolve() if args.cli else None, args.samples)
    if args.browser:
        results["terminal_20_frames"] = measure_terminal(source, args.samples)
    print(json.dumps({"platform": platform.platform(), "driver_python": platform.python_version(),
                      "sessions": SESSION_COUNT, "metrics_ms": {
                          key: {"median": round(statistics.median(values), 2),
                                "samples": [round(value, 2) for value in values]}
                          for key, values in results.items()}}, indent=2))


if __name__ == "__main__":
    main()
