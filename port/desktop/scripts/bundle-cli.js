#!/usr/bin/env node
// Build the CLI with the locked Python environment for the target architecture.
const { spawnSync } = require("node:child_process");
const { createHash, randomUUID } = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const root = path.resolve(__dirname, "..", "..");
const windows = process.platform === "win32";
const python = windows && process.arch === "arm64" ? "3.13" : "3.12";
const dist = path.join(root, "desktop", "runtime");
const work = path.join(root, "desktop", ".pyinstaller");
const venv = path.join(work, "venv");
const interpreter = windows ? path.join(venv, "Scripts", "python.exe") : path.join(venv, "bin", "python");
const uv = windows ? "uv.exe" : "uv";
const env = { ...process.env, UV_PROJECT_ENVIRONMENT: venv };
// The package step consumes the signing credentials, including when npm dist is run locally.
for (const name of ["WIN_CSC_LINK", "WIN_CSC_KEY_PASSWORD", "CSC_LINK", "CSC_KEY_PASSWORD", "APPLE_API_KEY",
  "APPLE_API_KEY_ID", "APPLE_API_ISSUER", "APPLE_ID", "APPLE_APP_SPECIFIC_PASSWORD", "APPLE_TEAM_ID"]) delete env[name];
const source = path.join(root, "src");

function run(command, args, options = {}) {
  const result = spawnSync(command, args, { cwd: root, stdio: "inherit", env, ...options });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`${path.basename(command)} exited with status ${result.status}`);
  return result.stdout;
}

const capture = { encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] };
fs.rmSync(dist, { recursive: true, force: true });
fs.rmSync(work, { recursive: true, force: true });
run(uv, ["sync", "--locked", "--no-default-groups", "--group", "desktop-build", "--no-install-project",
  "--python", python]);
// Collect the checked-out source directly, including when an older Freehand wheel is in uv's cache.
run(interpreter, ["-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--name", "freehand",
  "--distpath", dist, "--workpath", work, "--specpath", work, "--paths", source,
  "--collect-all", "freehand", "--collect-all", "anthropic", "--collect-all", "prompt_toolkit", "--collect-all", "rich",
  "--hidden-import", "freehand.terminal_child", "--hidden-import", "freehand.__main__",
  path.join(root, "desktop", "bundle_entry.py")], { env: { ...env, PYTHONPATH: source } });

const runtime = path.join(dist, "freehand");
const executable = path.join(runtime, windows ? "freehand.exe" : "freehand");
const webAsset = path.join("freehand", "web", "panels.js");
if (!fs.readFileSync(path.join(source, webAsset)).equals(fs.readFileSync(path.join(runtime, "_internal", webAsset)))) {
  throw new Error("The bundled web assets do not match the current Freehand checkout.");
}
const home = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-build-"));
try {
  run(executable, ["--version"], { env: { ...env, FREEHAND_HOME: home } });
} finally {
  fs.rmSync(home, { recursive: true, force: true });
}
const packages = JSON.parse(run(uv, ["pip", "list", "--format", "json", "--python", interpreter], capture));
const manifest = { platform: process.platform, arch: process.arch,
  python: run(interpreter, ["--version"], capture).trim(),
  lockSha256: createHash("sha256").update(fs.readFileSync(path.join(root, "uv.lock"))).digest("hex"), packages };
fs.writeFileSync(path.join(runtime, "python-dependencies.json"), JSON.stringify(manifest, null, 2) + "\n");
if (windows) fs.writeFileSync(path.join(runtime, "build-id"), randomUUID(), "utf8");
