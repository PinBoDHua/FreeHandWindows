'use strict';
// Persistent TypeScript/JavaScript program runner for FreeHand's native Computer Use backend.
// Speaks JSON lines with the Python MCP server: run requests, RPC calls into the Win32 backend, results and images.
const readline = require('node:readline');
const util = require('node:util');

let stripTypeScriptTypes = null;
try {
  ({ stripTypeScriptTypes } = require('node:module'));
} catch (_error) { /* JavaScript-only runtime */ }

const pending = new Map();
let rpcSeq = 0;
let currentRun = null;

function send(message) {
  process.stdout.write(JSON.stringify(message) + '\n');
}

function rpc(handle, method, args) {
  return new Promise((resolve, reject) => {
    const id = ++rpcSeq;
    pending.set(id, { resolve, reject });
    send({ type: 'rpc', id, handle: handle || null, method, args: Array.isArray(args) ? args : [] });
  });
}

function rpcFailed(message) {
  const error = new Error(String(message || 'computer use request failed'));
  const match = /^([A-Z][A-Z_]+):\s*(.*)$/s.exec(error.message);
  if (match) {
    error.code = match[1];
    error.message = match[2];
  }
  return error;
}

class ImageHandle {
  constructor(info) {
    this.attachmentId = info.attachmentId || '';
    this.path = info.path || '';
    this.width = info.width || 0;
    this.height = info.height || 0;
    Object.defineProperty(this, '__freehand_image__', { value: this.attachmentId, enumerable: false });
  }
}

class AppHandle {
  constructor(info) {
    this.__id = info.__freehand_handle__;
    this.appHandle = info.appHandle || this.__id;
    this.__kind = 'app';
  }
  getWindows() { return rpc(this.__id, 'getWindows', []); }
  async getWindow(windowId) { return makeHandle(await rpc(this.__id, 'getWindow', [windowId])); }
  launch() { return rpc(this.__id, 'launch', []); }
  activate() { return rpc(this.__id, 'activate', []); }
  show() { return rpc(this.__id, 'show', []); }
}

class WindowHandle {
  constructor(info) {
    this.__id = info.__freehand_handle__;
    this.windowId = info.windowId || '';
    this.__kind = 'window';
  }
  getAccessibilityTree(options) { return rpc(this.__id, 'getAccessibilityTree', [options]); }
  async getScreenshot() { return makeHandle(await rpc(this.__id, 'getScreenshot', [])); }
  show() { return rpc(this.__id, 'show', []); }
  activate() { return rpc(this.__id, 'activate', []); }
  getActionSchema(action) { return rpc(this.__id, 'getActionSchema', [action]); }
  listActions(elementId) { return rpc(this.__id, 'listActions', [elementId]); }
  invoke(elementId) { return rpc(this.__id, 'invoke', [elementId]); }
  performAction(elementId, action, argument) {
    // JS callers may omit an optional argument or pass the single direct parameter of the action schema.
    if (argument !== undefined && argument !== null && typeof argument === 'object' && !Array.isArray(argument)
        && Object.keys(argument).length === 1 && Object.prototype.hasOwnProperty.call(argument, 'value')
        && String(action).split('.')[0] === 'Value') {
      return rpc(this.__id, 'performAction', [elementId, action, argument.value]);
    }
    return rpc(this.__id, 'performAction', [elementId, action, argument]);
  }
  setValue(elementId, value) { return rpc(this.__id, 'setValue', [elementId, value]); }
  selectText(elementId, text, options) { return rpc(this.__id, 'selectText', [elementId, text, options || {}]); }
  click(target, options) { return rpc(this.__id, 'click', [target, options || {}]); }
  mouseMove(target, options) { return rpc(this.__id, 'mouseMove', [target, options || {}]); }
  toggleMouse(button, direction) { return rpc(this.__id, 'toggleMouse', [button, direction]); }
  scroll(options) { return rpc(this.__id, 'scroll', [options || {}]); }
  drag(from, to, options) { return rpc(this.__id, 'drag', [from, to, options || {}]); }
  typeText(text) { return rpc(this.__id, 'typeText', [text, {}]); }
  paste(text, options) { return rpc(this.__id, 'paste', [text, options || {}]); }
  pressKey(key, modifiers) { return rpc(this.__id, 'pressKey', [key, modifiers || []]); }
  sendKeyEvent(key, direction) { return rpc(this.__id, 'sendKeyEvent', [key, direction]); }
}

function makeHandle(value) {
  if (!value || typeof value !== 'object' || typeof value.__freehand_handle__ !== 'string') return value;
  if (value.kind === 'app') return new AppHandle(value);
  if (value.kind === 'window') return new WindowHandle(value);
  if (value.kind === 'image') return new ImageHandle(value);
  return value;
}

const cua = {
  async getCapabilities() { return rpc(null, 'getCapabilities', []); },
  async listApps() { return rpc(null, 'listApps', []); },
  async findApps(query) { return rpc(null, 'findApps', [query === undefined ? null : query]); },
  async getState() { return rpc(null, 'getState', []); },
  async getApp(selector) { return makeHandle(await rpc(null, 'getApp', [selector])); },
};

function scanDeclarations(code) {
  const names = [];
  const add = (name) => { if (name && !names.includes(name)) names.push(name); };
  const idStart = (ch) => /[A-Za-z_$]/.test(ch || '');
  const idPart = (ch) => /[A-Za-z0-9_$]/.test(ch || '');
  let i = 0, depth = 0;
  while (i < code.length) {
    const ch = code[i];
    if (ch === '/' && code[i + 1] === '/') {
      const end = code.indexOf('\n', i + 2);
      i = end < 0 ? code.length : end;
      continue;
    }
    if (ch === '/' && code[i + 1] === '*') {
      const end = code.indexOf('*/', i + 2);
      i = end < 0 ? code.length : end + 2;
      continue;
    }
    if (ch === '"' || ch === "'" || ch === '`') {
      const quote = ch;
      i++;
      while (i < code.length) {
        if (code[i] === '\\') { i += 2; continue; }
        if (code[i] === quote) { i++; break; }
        i++;
      }
      continue;
    }
    if (ch === '(' || ch === '[' || ch === '{') { depth++; i++; continue; }
    if (ch === ')' || ch === ']' || ch === '}') { depth = Math.max(0, depth - 1); i++; continue; }
    if (depth === 0 && idStart(ch)) {
      let j = i + 1;
      while (j < code.length && idPart(code[j])) j++;
      const word = code.slice(i, j);
      if (word === 'const' || word === 'let' || word === 'var' || word === 'function' || word === 'class') {
        let k = j;
        while (k < code.length && /\s/.test(code[k])) k++;
        if (word === 'function' || word === 'class') {
          if (idStart(code[k])) {
            let m = k + 1;
            while (m < code.length && idPart(code[m])) m++;
            add(code.slice(k, m));
          }
        } else if (idStart(code[k])) {
          let m = k + 1;
          while (m < code.length && idPart(code[m])) m++;
          add(code.slice(k, m));
        } else if (code[k] === '{' || code[k] === '[') {
          let d = 0, m = k;
          while (m < code.length) {
            const current = code[m];
            if (current === '{' || current === '[' || current === '(') d++;
            else if (current === '}' || current === ']' || current === ')') {
              d--;
              if (d === 0) break;
            } else if (idStart(current)) {
              let n = m + 1;
              while (n < code.length && idPart(code[n])) n++;
              let t = n;
              while (t < code.length && /\s/.test(code[t])) t++;
              if (code[t] !== ':') add(code.slice(m, n));
              m = n;
              continue;
            }
            m++;
          }
        }
        i = j;
        continue;
      }
      if (word === 'async') {
        let k = j;
        while (k < code.length && /\s/.test(code[k])) k++;
        if (code.startsWith('function', k)) {
          let m = k + 8;
          while (m < code.length && /\s/.test(code[m])) m++;
          if (idStart(code[m])) {
            let e = m + 1;
            while (e < code.length && idPart(code[e])) e++;
            add(code.slice(m, e));
          }
        }
      }
      i = j;
      continue;
    }
    i++;
  }
  return names;
}

function inspect(...values) {
  if (!currentRun) return;
  for (const value of values) {
    if (value && typeof value === 'object' && typeof value.__freehand_image__ === 'string') {
      currentRun.outputs.push({ type: 'text', text:
        `CuaScreenshot { width: ${value.width}, height: ${value.height}, attachmentId: '${value.attachmentId}' }` });
      currentRun.outputs.push({ type: 'image', attachmentId: value.attachmentId,
        width: value.width, height: value.height });
    } else if (typeof value === 'string') {
      currentRun.outputs.push({ type: 'text', text: value });
    } else {
      currentRun.outputs.push({ type: 'text', text: util.inspect(value, {
        depth: 6, breakLength: 100, colors: false, maxArrayLength: 100, maxStringLength: 20000 }) });
    }
  }
}

function formatError(error) {
  if (!error) return 'unknown error';
  const text = error.stack || String(error);
  return text.split('\n').slice(0, 8).join('\n');
}

function execute(message) {
  return new Promise((resolve) => {
    let source = String(message.code === undefined ? '' : message.code);
    if (stripTypeScriptTypes) {
      try {
        source = stripTypeScriptTypes(source, { mode: 'strip' });
      } catch (error) {
        resolve({ type: 'result', id: message.id, ok: false,
          error: 'code run failed (TypeScript): ' + formatError(error) });
        return;
      }
    }
    const names = scanDeclarations(source);
    const footer = names.map((name) =>
      `try { globalThis[${JSON.stringify(name)}] = ${name}; } catch (__freehandError) {}`).join('\n');
    const wrapped = '"use strict";\nreturn (async () => {\n' + source + '\n;\n' + footer + '\n})()';
    const run = { id: message.id, outputs: [] };
    currentRun = run;
    let fn;
    try {
      fn = new Function(wrapped);
    } catch (error) {
      if (currentRun === run) currentRun = null;
      resolve({ type: 'result', id: message.id, ok: false, error: 'code run failed (syntax): ' + formatError(error) });
      return;
    }
    Promise.resolve().then(fn).then(() => {
      if (currentRun === run) currentRun = null;
      resolve({ type: 'result', id: message.id, ok: true, outputs: run.outputs });
    }, (error) => {
      if (currentRun === run) currentRun = null;
      resolve({ type: 'result', id: message.id, ok: false, outputs: run.outputs,
        error: 'code run failed: ' + formatError(error) });
    });
  });
}

globalThis.cua = cua;
globalThis.inspect = inspect;
for (const name of ['log', 'info', 'debug']) console[name] = (...args) => inspect(...args);
for (const name of ['warn', 'error', 'trace']) {
  console[name] = (...args) => process.stderr.write(util.format(...args) + '\n');
}
process.on('unhandledRejection', (error) => {
  process.stderr.write('unhandled rejection: ' + formatError(error) + '\n');
});

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
let chain = Promise.resolve();
rl.on('line', (line) => {
  if (!line.trim()) return;
  let message;
  try { message = JSON.parse(line); } catch (_error) { return; }
  if (message.type === 'rpc_reply') {
    const item = pending.get(message.id);
    if (!item) return;
    pending.delete(message.id);
    if (message.ok) item.resolve(message.result);
    else item.reject(rpcFailed(message.error));
    return;
  }
  if (message.type === 'run') {
    chain = chain.then(() => execute(message)).then((result) => { send(result); });
  }
});
rl.on('close', () => { process.exit(0); });
