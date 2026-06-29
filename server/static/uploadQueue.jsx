/* uploadQueue.jsx — outbound upload queue: recordings survive flaky network.

   Each capture is persisted to IndexedDB before the first upload attempt, so
   neither an offline kiosk nor iOS suspending the PWA mid-upload can lose it.
   A serial drain (oldest first) posts to /kiosk/upload whenever kicked: on
   enqueue, app start, the window 'online' event, foregrounding, and /healthz
   flips (wired in app.jsx). Retries resend the stored clientId, which the
   server dedupes on, so a lost response never duplicates media. The server
   stamps each clip at receipt, so a deferred upload lands at the time it
   finally arrives; the oldest-first drain preserves relative order.

   No Background Sync (unsupported on iOS PWAs): the queue drains while the app
   is in the foreground. */

import { uuid, authHeaders } from './helpers.jsx';

const DB_NAME = 'linkid-uploads';
const DB_VERSION = 1;
const STORE = 'queue';

const BACKOFF_BASE_MS = 30 * 1000;
const BACKOFF_MAX_MS = 5 * 60 * 1000;

/* Maps an upload HTTP status to an action. An item leaves the queue only on a 2xx
   ('sent'). 401 means the credential was retired ('reauth' → keep everything, prompt
   re-pair). Everything else ('retry'), 4xx included, is kept and retried under backoff
   so a once-only recording is never dropped. Pure + exported for tests. */
export function classifyUploadResult(status) {
  if (status >= 200 && status < 300) return 'sent';
  if (status === 401) return 'reauth';
  return 'retry';
}

function openDb() {
  return new Promise((resolve, reject) => {
    let req;
    try { req = indexedDB.open(DB_NAME, DB_VERSION); }
    catch (e) { reject(e); return; }
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE)) {
        db.createObjectStore(STORE, { keyPath: 'clientId' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
    req.onblocked = () => reject(new Error('indexeddb blocked'));
  });
}

/* One short-lived connection per operation: queue traffic is tiny, and not
   holding a connection avoids upgrade blocks and stale handles after iOS
   suspends the PWA. */
async function withStore(mode, fn) {
  const db = await openDb();
  try {
    return await new Promise((resolve, reject) => {
      const t = db.transaction(STORE, mode);
      const req = fn(t.objectStore(STORE));
      t.oncomplete = () => resolve(req ? req.result : undefined);
      t.onerror = () => reject(t.error);
      t.onabort = () => reject(t.error || new Error('tx aborted'));
    });
  } finally {
    try { db.close(); } catch {}
  }
}

export function makeUploadQueue({ token, getToken, onAuthError }) {
  // Resolve the credential lazily per request so a rotated token is picked up by
  // in-flight/retrying uploads; the captured token is the fallback when no
  // getToken is supplied.
  const resolveToken = typeof getToken === 'function' ? getToken : () => token;
  let draining = false;   // single-flight: one drain pass at a time
  let timer = null;
  let consecutiveFailedPasses = 0;
  let stopped = false;

  /* In-memory fallback for when IndexedDB is unavailable (quota/private-mode/
     corrupt). Items that can't be persisted live here, retried on the same
     triggers as the durable path and removed only on a 2xx. Best-effort: lost on
     reload, since IDB is the crash-safe store. */
  let memFallback = [];

  const persist = (item) => withStore('readwrite', (s) => s.put(item));
  const removeItem = (clientId) => withStore('readwrite', (s) => s.delete(clientId));

  /* Load only each queued item's metadata (clientId/enqueuedTs/attempts) via a
     cursor, never its Blob, so the multi-MB bodies are not all resident at once
     (getAll() would deserialize every Blob in one shot). The drain loop fetches
     each blob lazily via loadOne(). */
  const loadAllMeta = async () => {
    const db = await openDb();
    try {
      const metas = await new Promise((resolve, reject) => {
        const t = db.transaction(STORE, 'readonly');
        const out = [];
        const req = t.objectStore(STORE).openCursor();
        req.onsuccess = () => {
          const cur = req.result;
          if (!cur) return;
          const v = cur.value;
          out.push({ clientId: v.clientId, enqueuedTs: v.enqueuedTs, attempts: v.attempts || 0 });
          cur.continue();
        };
        t.oncomplete = () => resolve(out);
        t.onerror = () => reject(t.error);
        t.onabort = () => reject(t.error || new Error('tx aborted'));
      });
      return metas.sort((a, b) => a.enqueuedTs - b.enqueuedTs);
    } finally {
      try { db.close(); } catch {}
    }
  };
  // Fetch a single full record (incl. Blob) by id, just before its upload, so at
  // most one body is resident at a time. Returns undefined if it was meanwhile
  // removed (e.g. a concurrent 2xx).
  const loadOne = (clientId) => withStore('readonly', (s) => s.get(clientId));

  async function noteAttempt(item, err) {
    try {
      await persist({
        ...item,
        attempts: (item.attempts || 0) + 1,
        lastError: String(err),
        lastAttemptTs: Date.now(),
      });
    } catch {}
  }

  function uploadItem(item) {
    const fd = new FormData();
    fd.append('file', item.blob, item.filename);
    fd.append('mediaType', item.mediaType);
    fd.append('clientId', item.clientId);
    return fetch('/kiosk/upload', {
      method: 'POST',
      headers: authHeaders(resolveToken()),
      body: fd,
    });
  }

  function scheduleRetry() {
    if (stopped || timer) return;
    const delay = Math.min(
      BACKOFF_BASE_MS * Math.pow(2, consecutiveFailedPasses), BACKOFF_MAX_MS,
    );
    timer = setTimeout(() => { timer = null; drain(); }, delay);
  }

  function kick() {
    if (stopped) return;
    if (timer) { clearTimeout(timer); timer = null; }
    consecutiveFailedPasses = 0; // a kick means something changed — retry now
    drain();
  }

  async function drain() {
    if (draining || stopped) return;
    draining = true;
    let hadFailure = false;
    try {
      let metas;
      try { metas = await loadAllMeta(); }
      catch (e) {
        // IDB read failed: don't bail — memFallback may hold the only copy, so
        // fall through to drain it below.
        console.warn('[linkid] upload queue read failed', e);
        metas = [];
      }
      for (const meta of metas) {
        if (stopped) return;
        // Fetch the full record (incl. Blob) only now, so at most one body is resident.
        let item;
        try { item = await loadOne(meta.clientId); }
        catch (e) { hadFailure = true; continue; } // read glitch — retry next pass
        if (!item) continue; // removed since the metadata scan (e.g. concurrent 2xx)
        let r;
        try {
          r = await uploadItem(item);
        } catch (e) {
          // Network down: end the pass — later items can't fare better.
          hadFailure = true;
          await noteAttempt(item, (e && e.message) || e);
          return;
        }
        const outcome = classifyUploadResult(r.status);
        if (outcome === 'sent') {
          await removeItem(item.clientId);
          continue;
        }
        if (outcome === 'reauth') {
          // Credential retired/revoked: keep everything for after re-pairing.
          hadFailure = true;
          onAuthError && onAuthError();
          return;
        }
        // 'retry' — keep the item and move on to the next (no head-of-line block);
        // the pass retries later under backoff.
        hadFailure = true;
        await noteAttempt(item, 'http ' + r.status);
      }
      // In-memory fallback (IDB-unavailable path): same oldest-first, removed only
      // on a 2xx. Iterate over a snapshot so concurrent enqueues during an await
      // don't skip an index; mutate memFallback by clientId.
      for (const item of memFallback.slice()) {
        if (stopped) return;
        if (!memFallback.includes(item)) continue; // already drained/removed
        let r;
        try {
          r = await uploadItem(item);
        } catch (e) {
          // Network down: end the pass — later items can't fare better.
          hadFailure = true;
          item.attempts = (item.attempts || 0) + 1;
          item.lastError = String((e && e.message) || e);
          item.lastAttemptTs = Date.now();
          return;
        }
        const outcome = classifyUploadResult(r.status);
        if (outcome === 'sent') {
          memFallback = memFallback.filter((it) => it.clientId !== item.clientId);
          continue;
        }
        if (outcome === 'reauth') {
          hadFailure = true;
          onAuthError && onAuthError();
          return;
        }
        // 'retry' — keep in memFallback, record the attempt in-place (IDB is
        // broken, so noteAttempt can't persist), and move to the next.
        hadFailure = true;
        item.attempts = (item.attempts || 0) + 1;
        item.lastError = 'http ' + r.status;
        item.lastAttemptTs = Date.now();
      }
    } finally {
      draining = false;
      if (hadFailure && !stopped) {
        consecutiveFailedPasses += 1;
        scheduleRetry();
      } else if (!hadFailure) {
        consecutiveFailedPasses = 0;
      }
    }
  }

  async function enqueue({ blob, mediaType, filename }) {
    const item = {
      clientId: uuid(),
      blob,
      mediaType,
      filename,
      enqueuedTs: Date.now(),
      attempts: 0,
      lastError: null,
      lastAttemptTs: 0,
    };
    try {
      await persist(item); // persisted before the first attempt — crash-safe
    } catch (e) {
      // IndexedDB broken: keep the capture in the in-memory fallback, retried on
      // every trigger and removed only on a 2xx.
      console.warn('[linkid] upload queue persist failed; in-memory fallback', e);
      memFallback.push(item);
      kick();
      return;
    }
    kick();
  }

  function onOnline() { kick(); }
  function onVisibility() {
    if (document.visibilityState === 'visible') kick();
  }

  return {
    init() {
      stopped = false;
      window.addEventListener('online', onOnline);
      document.addEventListener('visibilitychange', onVisibility);
      kick(); // drain anything left over from a previous session
    },
    enqueue,
    kick,
    stop() {
      stopped = true;
      if (timer) { clearTimeout(timer); timer = null; }
      window.removeEventListener('online', onOnline);
      document.removeEventListener('visibilitychange', onVisibility);
    },
  };
}
