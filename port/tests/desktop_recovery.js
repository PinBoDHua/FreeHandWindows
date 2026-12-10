"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs"), os = require("node:os"), path = require("node:path");
const recovery = require("../desktop/recovery");
const root = fs.mkdtempSync(path.join(os.tmpdir(), "freehand-recovery-test-"));
const file = path.join(root, "recovery.json");

async function check() {
  const rename = fs.promises.rename;
  let writes = 0;
  fs.promises.rename = async (...args) => { writes++; return rename(...args); };
  try {
    const oldTemp = file + ".tmp";
    fs.writeFileSync(oldTemp, "another file");
    const operations = [recovery.save(file, { "freehand.drafts": { a: "first", b: "other" } }),
      ...Array.from({ length: 80 }, (_, n) => recovery.save(file, { "freehand.drafts": { a: String(n) } })),
      recovery.save(file, { "freehand.sideWidth": "300" }),
      recovery.ack(file, { "freehand.drafts": { a: "first", b: "other" }, "freehand.sideWidth": "300" })];
    assert.deepEqual(await recovery.read(file), { "freehand.drafts": { a: "79" } });
    await Promise.all(operations);
    assert.equal(writes, 1, "a burst of edits and acknowledgements should publish only once");
    assert.equal(fs.readFileSync(oldTemp, "utf8"), "another file");
    await recovery.ack(file, { "freehand.drafts": { a: "first" } });
    assert.equal(writes, 1, "an old acknowledgement requires no disk write");
    await recovery.ack(file, { "freehand.drafts": { a: "79" } });
    assert.deepEqual(await recovery.read(file), {});
    await assert.rejects(recovery.save(file, { credentials: "forbidden" }), /Invalid UI preference/);
    await assert.rejects(recovery.save(file, { "freehand.sideWidth": 42 }), /Invalid UI preference/);
    if (process.platform !== "win32") assert.equal(fs.statSync(file).mode & 0o777, 0o600);

    if (process.platform === "win32") {
      let attempts = 0;
      fs.promises.rename = async (...args) => {
        if (++attempts < 3) throw Object.assign(new Error("sharing violation"), { code: "EBUSY" });
        return rename(...args);
      };
      await recovery.save(file, { "freehand.drafts": { a: "saved after a sharing violation" } });
      assert.equal(attempts, 3);
    }
    const before = fs.readFileSync(file);
    fs.promises.rename = async () => { throw Object.assign(new Error("disk blocked"), { code: "ENOSPC" }); };
    await assert.rejects(recovery.save(file, { "freehand.drafts": { a: "unwritten" } }), /disk blocked/);
    assert.deepEqual(fs.readFileSync(file), before);
    assert.ok(!fs.readdirSync(root).some((name) => name.startsWith(".draft-recovery-")));
    fs.promises.rename = rename;

    fs.writeFileSync(file, "{incomplete");
    await assert.rejects(recovery.read(file), SyntaxError);
    await assert.rejects(recovery.save(file, { "freehand.sideWidth": "350" }), SyntaxError);
    assert.equal(fs.readFileSync(file, "utf8"), "{incomplete");
    fs.truncateSync(file, 96_000_001);
    await assert.rejects(recovery.read(file), /exceeds 96 MB/);
    const linked = path.join(root, "linked.json");
    const target = path.join(root, "fixture");
    fs.mkdirSync(target);
    fs.symlinkSync(target, linked, process.platform === "win32" ? "junction" : "dir");
    await assert.rejects(recovery.read(linked), /regular file/);
    await assert.rejects(recovery.save(linked, { "freehand.sideWidth": "350" }), /regular file/);
    assert.deepEqual(fs.readdirSync(target), []);
  } finally {
    fs.promises.rename = rename;
    fs.rmSync(root, { recursive: true, force: true });
  }
}
check().catch((error) => { console.error(error); process.exitCode = 1; });
