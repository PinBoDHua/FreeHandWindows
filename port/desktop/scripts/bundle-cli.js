#!/usr/bin/env node
// Build the CLI that ships inside the desktop app, on any platform. PyInstaller needs a Python that it supports, so
// Use a native interpreter for each packaged target, including Windows ARM64.
const { spawnSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const python = process.platform === "win32" && process.arch === "arm64" ? "3.13" : "3.12";
const dist = path.join(root, "desktop", "runtime");
const work = path.join(root, "desktop", ".pyinstaller");
fs.rmSync(dist, { recursive: true, force: true });
fs.rmSync(work, { recursive: true, force: true });

// A wheel cached for this directory can predate source edits without a version bump.
const args = [
  "run", "--no-project", "--python", python, "--with-editable", ".", "--with", "pyinstaller", "pyinstaller",
  "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", dist, "--workpath", work, "--specpath", work,
  "--collect-all", "freehand", "--collect-all", "anthropic",
  "--collect-all", "prompt_toolkit", "--collect-all", "rich",
  "--hidden-import", "freehand.terminal_child", "--hidden-import", "freehand.__main__",
  path.join(root, "desktop", "bundle_entry.py"),
];
const build = spawnSync(process.platform === "win32" ? "uv.exe" : "uv", args, { cwd: root, stdio: "inherit" });
if (build.error) { console.error(build.error.message); process.exit(1); }
if (build.status !== 0) process.exit(build.status ?? 1);

const executable = path.join(dist, "freehand", process.platform === "win32" ? "freehand.exe" : "freehand");
const webAsset = path.join("freehand", "web", "panels.js");
const sourceAsset = fs.readFileSync(path.join(root, "src", webAsset));
const bundledAsset = fs.readFileSync(path.join(path.dirname(executable), "_internal", webAsset));
if (!sourceAsset.equals(bundledAsset)) {
  console.error("The bundled web assets do not match the current Freehand checkout.");
  process.exit(1);
}
const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-build-"));
const verify = spawnSync(executable, ["--version"], { env: { ...process.env, FREEHAND_HOME: home }, stdio: "inherit" });
fs.rmSync(home, { recursive: true, force: true });
if (verify.error) { console.error(verify.error.message); process.exit(1); }
if (verify.status === 0 && process.platform === "win32") {
  fs.writeFileSync(path.join(path.dirname(executable), "build-id"), randomUUID(), "utf8");
}
process.exit(verify.status ?? 1);
