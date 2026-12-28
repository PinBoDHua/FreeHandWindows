// Mirror browser preferences to the authenticated local service. A new HTTP port is not a new person.
(() => {
  const nativeGet = Storage.prototype.getItem, nativeSet = Storage.prototype.setItem;
  const nativeRemove = Storage.prototype.removeItem;
  const known = (key) => key.startsWith("freehand.") || ["folded", "next", "noside"].includes(key);
  const dictionary = new Set(["freehand.drafts", "freehand.draftImages", "freehand.draftFiles", "freehand.seen"]);
  const attachments = ["freehand.draftImages", "freehand.draftFiles"];
  const saved = window.freehandSavedState || {};
  const scope = window.freehandStorageScope;
  // A port can be reused by a service with a different home, including between two desktop launches.
  const prefix = scope ? `fh:${scope}:` : "";
  const storageKey = (key) => prefix && (dictionary.has(key) || key === "freehand.lastSession") ? prefix + key : key;
  const localKey = (name) => {
    const key = prefix && name.startsWith(prefix) ? name.slice(prefix.length) : name;
    return storageKey(key) === name ? key : "";
  };
  const values = { ...saved };
  let pending = {}, timer = 0, flight = null, sending = null, lastError = "", backupError = "", seq = 0;
  let draftRevision = 0;
  const backupWrites = new Set();
  let unacknowledged = null, cleanupRetry = null;
  const client = crypto.randomUUID();
  const returns = new Map();  // return ID -> session, retained across failed draft saves
  const imported = new Set(), received = new Set();
  const storageError = () => lastError || backupError;
  const report = () => window.dispatchEvent(new CustomEvent("freehand-storage", { detail: storageError() }));
  const enqueue = (key, value, old) => {
    if (!known(key) || old === value) return;
    if (dictionary.has(key)) {
      try {
        const before = JSON.parse(old || "{}"), after = JSON.parse(value || "{}");
        const delta = pending[key] || {};
        for (const name of new Set([...Object.keys(before), ...Object.keys(after)])) {
          if (JSON.stringify(before[name]) !== JSON.stringify(after[name])) delta[name] = after[name] ?? null;
        }
        if (!Object.keys(delta).length) return;
        pending[key] = delta;
      } catch { pending[key] = value; }
    } else pending[key] = value;
    draftRevision += 1;
    const backup = window.freehandDesktop?.saveUIState?.({ [key]: pending[key] }, scope);
    if (backup) {
      const tracked = backup.catch(() => { backupError = "Desktop recovery backup could not be saved."; report(); });
      backupWrites.add(tracked);
      void tracked.then(() => backupWrites.delete(tracked));
    }
    clearTimeout(timer);
    timer = setTimeout(() => flush(), 150);
  };
  const merge = (older, newer) => {
    const result = { ...older };
    for (const [key, value] of Object.entries(newer)) {
      result[key] = dictionary.has(key) && value && typeof value === "object" && result[key]
        ? { ...result[key], ...value } : value;
    }
    return result;
  };
  function batches(changes) {
    // A large image patch must never prevent a title, preference or text draft from reaching the service.
    const small = { ...changes }, parts = [];
    for (const field of attachments) {
      if (!(field in small)) continue;
      const values = small[field];
      if (values && typeof values === "object") {
        for (const [id, value] of Object.entries(values)) parts.push({ [field]: { [id]: value } });
      } else parts.push({ [field]: values });
      delete small[field];
    }
    if (Object.keys(small).length) parts.unshift(small);
    return parts;
  }
  async function acknowledge(changes, sent) {
    if (sent !== seq) return; // a newer pagehide save already includes the older in-flight patch
    const batch = merge(unacknowledged || {}, changes);
    unacknowledged = batch;
    try {
      await window.freehandDesktop?.ackUIState?.(batch, scope);
      if (unacknowledged === batch) {
        unacknowledged = null;
        if (sent === seq) backupError = "";
      }
    } catch {
      if (sent === seq && unacknowledged === batch) {
        backupError = "Changes are saved. The desktop recovery backup could not be cleared.";
      }
    }
  }
  async function flush(leaving = false) {
    clearTimeout(timer);
    if (flight && leaving !== true) { const ok = await flight; return ok ? flush() : false; }
    // Unloading cannot wait for an older request. Its higher revision covers that request too, in case it dies.
    if (flight && leaving === true) pending = merge(sending, pending);
    if (!Object.keys(pending).length && !returns.size) return !lastError;
    const changes = pending;
    sending = changes;
    pending = {};
    const sent = ++seq;
    const receipts = returns.size ? Object.fromEntries(returns) : undefined;
    const sync = async (batch) => {
      const abort = new AbortController();
      const timeout = setTimeout(() => abort.abort(), 15000);
      try {
        const field = Object.keys(batch)[0];
        if (attachments.includes(field) && new Blob([JSON.stringify(batch[field])]).size > 48_000_000) {
          throw new Error("Draft attachments exceed 48 MB. Remove some attachments to save the rest.");
        }
        const body = JSON.stringify({ changes: batch, client, seq: sent, scope, returns: receipts });
        const response = await fetch("/api/workbench/state", { method: "POST",
          headers: { "Content-Type": "application/json", ...window.freehandAuthHeaders() }, body,
          signal: abort.signal, priority: "high",
          // keepalive has a shared byte quota, not a JavaScript character limit (notably for Chinese drafts).
          keepalive: leaving === true && new Blob([body]).size < 50000 });
        if (!response.ok) throw new Error((await response.json()).error || "Draft storage unavailable");
        for (const id of Object.keys(receipts || {})) {
          returns.delete(id);
          try { localStorage.removeItem(`draftReturn:${id}`); } catch { /* storage disabled */ }
        }
        return batch;
      } catch (error) {
        // A pagehide save supersedes the older one; its late failure must not resurrect stale drafts or warnings.
        if (sent === seq) {
          pending = merge(batch, pending);
          const why = error.name === "AbortError" ? "the local service did not respond" : error.message;
          lastError = "Changes have not synced to the local service: " + why
            + ". Retrying automatically; keep this window open or export your draft.";
        }
      } finally { clearTimeout(timeout); }
    };
    const request = (async () => {
      lastError = "";
      // pagehide cannot wait for the first response before submitting the remaining keepalive requests.
      const parts = batches(changes);
      if (!parts.length && receipts) parts.push({});   // only receipts to confirm: still send them
      const saved = (await Promise.all(parts.map(sync))).filter(Boolean).reduce(merge, {});
      if (Object.keys(saved).length) await acknowledge(saved, sent);
      if (sent === seq) report();
      return !lastError;
    })();
    flight = request;
    await request;
    if (flight === request) { flight = null; sending = null; }
    return !lastError;
  }
  async function ensureSaved() {
    while (true) {
      const revision = draftRevision;
      if (!(await flush())) {
        const changes = merge(sending || {}, pending);
        if (!window.freehandDesktop?.saveUIState || !Object.keys(changes).length) return false;
        // A service restart changes the origin. Persist the current patch in the desktop recovery file first.
        try {
          await window.freehandDesktop.saveUIState(changes, scope);
        } catch {
          backupError = "Desktop recovery backup could not be saved.";
          report();
          return false;
        }
      }
      if (draftRevision === revision) return true;
    }
  }
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localKey(localStorage.key(i) || "");
      if (known(key) && !(key in saved)) {
        imported.add(key);
        values[key] = nativeGet.call(localStorage, storageKey(key));
        enqueue(key, values[key], null);
      }
    }
    for (const [key, value] of Object.entries(saved)) {
      try { nativeSet.call(localStorage, storageKey(key), value); } catch { /* large attachments live on the server */ }
    }
  } catch { /* memory + the server also work when browser storage is disabled */ }
  Storage.prototype.getItem = function(key) {
    if (this === localStorage && known(String(key))) return values[key] ?? nativeGet.call(this, storageKey(key));
    return nativeGet.call(this, key);
  };
  Storage.prototype.setItem = function(key, value) {
    key = String(key); value = String(value);
    if (this === localStorage && known(key)) {
      const old = values[key] ?? nativeGet.call(this, storageKey(key));
      values[key] = value;
      enqueue(key, value, old);
      try { nativeSet.call(this, storageKey(key), value); } catch { /* server remains the durable copy */ }
    } else nativeSet.call(this, key, value);
  };
  Storage.prototype.removeItem = function(key) {
    if (this === localStorage && known(key)) { enqueue(key, null, values[key]); delete values[key]; }
    nativeRemove.call(this, this === localStorage ? storageKey(key) : key);
  };
  addEventListener("storage", (event) => {
    const key = localKey(event.key || "");
    if (known(key)) {
      imported.delete(key);
      if (dictionary.has(key)) received.add(key);
      if (event.newValue === null) delete values[key]; else values[key] = event.newValue;
    }
  });
  addEventListener("pagehide", () => { window.saveDrafts?.(); flush(true); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) flush(); });
  addEventListener("online", () => flush());
  setInterval(() => {
    if (lastError) { void flush(); return; }
    if (unacknowledged && !cleanupRetry && !flight && !Object.keys(pending).length) {
      cleanupRetry = acknowledge(unacknowledged, seq).finally(() => { cleanupRetry = null; report(); });
    }
  }, 5000);
  // On reload after a failed save, text and images can come from different stores. Only skip the parts
  // actually imported from this browser's copy. Equal text in an unrelated draft is not a receipt.
  function importedReturn(id, key, sid, current) {
    if (!id) return false;
    try {
      if (!JSON.parse(localStorage.getItem(`draftReturn:${id}`) || "[]").includes(key)) return false;
      if (imported.has(key)) return true;
      if (!sid || !received.has(key)) return false;
      const value = JSON.parse(values[key] || "{}")[sid];
      // Stored draft images omit their tab-local URL; live composer images have it restored on display.
      const currentValue = key === "freehand.draftImages" && Array.isArray(current)
        ? current.map(({ url, ...rest }) => rest) : current;
      return value !== undefined && JSON.stringify(value) === JSON.stringify(currentValue);
    } catch { return false; }
  }
  function ackReturns(sid, ids, draft) {
    // A storage event can make the restored draft look unchanged while the other tab's save is
    // still in flight. Persist our copy with the receipt even if the other tab never finishes.
    for (const [key, value] of Object.entries(draft)) {
      if (value.length && received.has(key) && !Object.hasOwn(pending[key] || {}, sid)) {
        enqueue(key, JSON.stringify({ [sid]: value }), null);
      }
    }
    for (const id of ids) returns.set(id, sid);
    try {
      const keys = ["freehand.drafts", "freehand.draftImages"].filter((key) =>
        values[key] && nativeGet.call(localStorage, storageKey(key)) === values[key]);
      for (const id of ids) localStorage.setItem(`draftReturn:${id}`, JSON.stringify(keys));
    } catch { /* The service still holds the return if browser storage is disabled. */ }
    void flush();
  }
  window.freehandStorage = {
    flush, ensureSaved, localKey, ackReturns, importedReturn,
    backupReady: () => Promise.all(backupWrites), get error() { return storageError(); },
  };
})();
