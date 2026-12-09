const { spawnSync } = require("node:child_process");
const path = require("node:path");

const [executable, ...args] = process.argv.slice(2);
const result = spawnSync(executable ? path.resolve(executable) : require("electron"), executable ? args : ["."], {
  env: { ...process.env, FREEHAND_DESKTOP_SMOKE: "1" },
  encoding: "utf8",
  windowsHide: true,
  timeout: 120_000,
});
if (result.stdout) process.stdout.write(result.stdout);
if (result.stderr) process.stderr.write(result.stderr);
if (result.error) console.error(result.error.message);
process.exit(result.status ?? 1);
