const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const [executable, ...args] = process.argv.slice(2);
const temp = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-smoke-result-"));
const reportPath = path.join(temp, "ready.json");
try {
  const result = spawnSync(executable ? path.resolve(executable) : require("electron"), executable ? args : ["."], {
    env: { ...process.env, FREEHAND_DESKTOP_SMOKE: "1", FREEHAND_DESKTOP_SMOKE_REPORT: reportPath,
      FREEHAND_DESKTOP_SMOKE_PROFILE: path.join(temp, "profile") },
    encoding: "utf8",
    windowsHide: true,
    timeout: 120_000,
  });
  if (result.stderr) process.stderr.write(result.stderr);
  if (result.error) throw result.error;
  if (result.status !== 0 || !fs.existsSync(reportPath)) throw new Error("Desktop smoke did not report a ready page.");
  process.stdout.write(fs.readFileSync(reportPath, "utf8") + "\n");
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
} finally {
  // The background CLI acknowledges shutdown before Windows releases its web.log handle.
  fs.rmSync(temp, { recursive: true, force: true, maxRetries: 14, retryDelay: 100 });
}
