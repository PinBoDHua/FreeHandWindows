// A last-mile write-ahead copy for renderer changes made while the local HTTP service is unavailable.
const fs = require("node:fs");
const path = require("node:path");
const { setTimeout: delay } = require("node:timers/promises");
const files = fs.promises;
const LIMIT = 96_000_000;
const queues = new Map();
const allowed = (key) => key.startsWith("freehand.") || ["folded", "next", "noside"].includes(key);
const object = (value) => value && typeof value === "object" && !Array.isArray(value);

async function readDisk(file) {
  let entry;
  try { entry = await files.lstat(file, { bigint: true }); }
  catch (error) { if (error.code === "ENOENT") return {}; throw error; }
  if (!entry.isFile()) throw new Error("Draft recovery requires a regular file");
  const flags = fs.constants.O_RDONLY | (fs.constants.O_NOFOLLOW || 0) | (fs.constants.O_NONBLOCK || 0);
  const handle = await files.open(file, flags);
  try {
    const info = await handle.stat({ bigint: true });
    if (!info.isFile() || entry.dev !== info.dev || entry.ino !== info.ino) {
      throw new Error("Draft recovery file changed while opening it");
    }
    if (info.size > LIMIT) throw new Error("Draft recovery storage exceeds 96 MB");
    const buffer = Buffer.alloc(Number(info.size) + 1);
    let read = 0;
    while (read < buffer.length) {
      const { bytesRead } = await handle.read(buffer, read, buffer.length - read, read);
      if (!bytesRead) break;
      read += bytesRead;
    }
    if (read !== Number(info.size)) throw new Error("Draft recovery file changed while reading it");
    const data = JSON.parse(buffer.toString("utf8", 0, read));
    if (!object(data)) throw new Error("Invalid draft recovery file");
    return data;
  } finally { await handle.close(); }
}

async function write(file, data) {
  const encoded = JSON.stringify(data);
  if (Buffer.byteLength(encoded) > LIMIT) throw new Error("Draft recovery storage exceeds 96 MB");
  const parent = path.dirname(file);
  await files.mkdir(parent, { recursive: true });
  const staging = await files.mkdtemp(path.join(parent, ".draft-recovery-"));
  const temp = path.join(staging, "backup");
  try {
    const handle = await files.open(temp, "wx", 0o600);
    try { await handle.writeFile(encoded); await handle.sync(); }
    finally { await handle.close(); }
    for (let attempt = 0; ; attempt++) {
      try { await files.rename(temp, file); break; }
      catch (error) {
        // Windows antivirus or a reader can briefly hold the destination open.
        if (process.platform !== "win32" || attempt >= 5 || !["EPERM", "EACCES", "EBUSY"].includes(error.code)) {
          throw error;
        }
        await delay(50);
      }
    }
  } finally { await files.rm(staging, { recursive: true, force: true }).catch(() => {}); }
}

async function drain(file, queue) {
  while (queue.operations.length) {
    const batch = queue.operations.splice(0);
    try {
      const data = await readDisk(file);
      let dirty = false;
      for (const operation of batch) dirty = operation.apply(data) || dirty;
      if (dirty) await write(file, data);
      for (const operation of batch) operation.resolve();
    } catch (error) {
      for (const operation of batch) operation.reject(error);
    }
  }
  queues.delete(file);
}

function update(file, apply) {
  let queue = queues.get(file);
  if (!queue) {
    queue = { operations: [] };
    queues.set(file, queue);
    // Edits arriving in the same turn share one disk transaction and settle after it lands.
    queue.done = new Promise((resolve) => setImmediate(resolve)).then(() => drain(file, queue));
  }
  return new Promise((resolve, reject) => queue.operations.push({ apply, resolve, reject }));
}

async function read(file) {
  await settled(file);
  return readDisk(file);
}

async function settled(file) {
  await queues.get(file)?.done;
}

function patchEntries(changes) {
  if (!object(changes)) throw new Error("Invalid UI preference patch");
  const entries = Object.entries(changes);
  if (entries.length > 100 || entries.some(([key, value]) => !allowed(key) || key.length > 200
    || !(value === null || typeof value === "string" || object(value)))) throw new Error("Invalid UI preference patch");
  return entries;
}

async function save(file, changes) {
  const entries = patchEntries(changes);
  return update(file, (data) => {
    for (const [key, value] of entries) {
      data[key] = object(value) ? { ...(object(data[key]) ? data[key] : {}), ...value } : value;
    }
    return entries.length !== 0;
  });
}

async function ack(file, changes) {
  const entries = patchEntries(changes);
  return update(file, (data) => {
    let dirty = false;
    for (const [key, value] of entries) {
      if (object(value) && object(data[key])) {
        for (const [part, entry] of Object.entries(value)) {
          if (Object.hasOwn(data[key], part) && JSON.stringify(data[key][part]) === JSON.stringify(entry)) {
            delete data[key][part]; dirty = true;
          }
        }
        if (!Object.keys(data[key]).length) { delete data[key]; dirty = true; }
      } else if (Object.hasOwn(data, key) && data[key] === value) {
        delete data[key]; dirty = true;
      }
    }
    return dirty;
  });
}
module.exports = { read, save, ack, settled };
