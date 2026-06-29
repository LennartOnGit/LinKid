import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import { classifyUploadResult, makeUploadQueue } from '../uploadQueue.jsx';

describe('classifyUploadResult', () => {
  it('treats any 2xx as a successful send (the only outcome that removes an item)', () => {
    for (const s of [200, 201, 202, 204]) expect(classifyUploadResult(s)).toBe('sent');
  });
  it('treats 401 as re-auth: keep everything, prompt re-pair', () => {
    expect(classifyUploadResult(401)).toBe('reauth');
  });
  it('NEVER drops — 4xx and 5xx alike are kept for retry', () => {
    // "Media is never dropped": a capture leaves the queue only on a 2xx success.
    for (const s of [400, 403, 404, 408, 413, 422, 429, 500, 502, 503]) {
      expect(classifyUploadResult(s)).toBe('retry');
    }
  });
});

// makeUploadQueue drives uploads through fetch('/kiosk/upload'); stub the global
// fetch per-test and restore after. The node test env has NO indexedDB, so every
// enqueue hits the in-memory memFallback path; never-drop is observed via fetch's
// call log + the onAuthError callback.
const realFetch = globalThis.fetch;
const realWindow = globalThis.window;
const realDocument = globalThis.document;
// q.stop() (and init) call window/document.removeEventListener; the node test env
// has neither, so provide no-op listener stubs and restore the originals after.
const noopEvents = { addEventListener() {}, removeEventListener() {} };
beforeEach(() => {
  if (realWindow === undefined) globalThis.window = noopEvents;
  if (realDocument === undefined) globalThis.document = noopEvents;
});
afterEach(() => {
  if (realFetch === undefined) delete globalThis.fetch;
  else globalThis.fetch = realFetch;
  if (realWindow === undefined) delete globalThis.window;
  else globalThis.window = realWindow;
  if (realDocument === undefined) delete globalThis.document;
  else globalThis.document = realDocument;
});

// Stub fetch to return a fixed status and log each /kiosk/upload call. Resolves
// like a real fetch so drain's `await uploadItem` proceeds to classification.
function stubFetch(status) {
  const calls = [];
  globalThis.fetch = (url) => {
    calls.push(url);
    return Promise.resolve({ status });
  };
  return calls;
}

// drain() is fire-and-forget off kick(); let its awaited microtasks (the IDB
// rejection + the stubbed fetch) settle before asserting.
const tick = () => new Promise((r) => setTimeout(r, 0));

function makeBlob() {
  return new Blob(['x'], { type: 'video/mp4' });
}

describe('makeUploadQueue never-drop (in-memory fallback, no indexedDB)', () => {
  it('retains and re-attempts an item while fetch returns 500', async () => {
    const calls = stubFetch(500);
    const q = makeUploadQueue({ token: 't' });
    try {
      // enqueue -> persist rejects (no IDB) -> memFallback + kick -> one drain pass.
      await q.enqueue({ blob: makeBlob(), mediaType: 'video', filename: 'a.mp4' });
      await tick();
      expect(calls.length).toBe(1); // attempted once, got 500

      // A 500 is 'retry' — item stays in memFallback. A later kick re-attempts it
      // (still uploaded = retained, not dropped).
      q.kick();
      await tick();
      expect(calls.length).toBe(2); // re-attempted = still in the queue
    } finally {
      q.stop(); // cancel the backoff timer armed by the failed pass
    }
  });

  it('removes an item only after a 2xx (no re-attempt once sent)', async () => {
    const calls = stubFetch(200);
    const q = makeUploadQueue({ token: 't' });
    try {
      await q.enqueue({ blob: makeBlob(), mediaType: 'video', filename: 'a.mp4' });
      await tick();
      expect(calls.length).toBe(1); // uploaded, 200 -> removed from memFallback

      // A subsequent kick finds nothing left: removed-only-on-2xx.
      q.kick();
      await tick();
      expect(calls.length).toBe(1); // no re-attempt — the item is gone
    } finally {
      q.stop();
    }
  });

  it('fires onAuthError on 401 and drops nothing', async () => {
    const calls = stubFetch(401);
    let authErrors = 0;
    const q = makeUploadQueue({ token: 't', onAuthError: () => { authErrors += 1; } });
    try {
      await q.enqueue({ blob: makeBlob(), mediaType: 'video', filename: 'a.mp4' });
      await tick();
      expect(calls.length).toBe(1);
      expect(authErrors).toBe(1); // 401 -> reauth: prompt re-pair

      // Nothing was dropped: after re-pairing, a kick that now succeeds (200)
      // re-attempts the still-queued item.
      globalThis.fetch = (url) => { calls.push(url); return Promise.resolve({ status: 200 }); };
      q.kick();
      await tick();
      expect(calls.length).toBe(2); // the 401'd item was retained and retried
    } finally {
      q.stop();
    }
  });
});
