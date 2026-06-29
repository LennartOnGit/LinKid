/* mediaCache.jsx — inbound media cache: keeps gallery blobs available offline.

   The service worker (sw.js) serves GET /media/{id} cache-first out of
   MEDIA_CACHE; this module prefetches into that cache and reconciles against
   GET /media/manifest, deleting entries the server no longer lists.

   Passes are serialized on one promise chain so a prefetch and a reconcile never
   interleave. Reconciliation deletes only when the manifest fetch fully succeeds
   — offline must keep serving the cache. */

import { authHeaders } from './helpers.jsx';

const MEDIA_CACHE = 'linkid-media-v1'; // must match sw.js
const MEDIA_PATH_RE = /^\/media\/([0-9a-f]{32})$/;

let chain = Promise.resolve();

/* Best-effort: ask the browser not to evict our storage under pressure. */
export function requestPersistentStorage() {
  try {
    if (navigator.storage && navigator.storage.persist) {
      navigator.storage.persist().catch(() => {});
    }
  } catch {}
}

/* Cache the given items without reconciling — e.g. a single media.new push. */
export function cacheMediaItems(items, token) {
  return syncMediaCache(items, token, { reconcile: false });
}

/* Queue a cache pass: prefetch any uncached gallery items, then (optionally)
   reconcile deletions. Items are raw server rows ({mediaId, url, ...}). */
export function syncMediaCache(items, token, opts) {
  if (typeof caches === 'undefined') return Promise.resolve(); // non-secure context
  const reconcile = !!(opts && opts.reconcile);
  chain = chain
    .then(() => doPass(items || [], token, reconcile))
    .catch((e) => console.warn('[linkid] media cache pass failed', e));
  return chain;
}

function pathKeyFor(item) {
  // Relative pathname: a stable cache key (no auth query params, origin-independent)
  // that matches the SW's cache key.
  try {
    const p = new URL(item.url, location.origin).pathname;
    return MEDIA_PATH_RE.test(p) ? p : null;
  } catch { return null; }
}

async function doPass(items, token, reconcile) {
  const cache = await caches.open(MEDIA_CACHE);
  for (const item of items) {
    const key = pathKeyFor(item);
    if (!key) continue;
    if (await cache.match(key)) continue;
    let resp;
    try {
      resp = await fetch(key, { headers: authHeaders(token) });
    } catch {
      return; // offline — the next pass picks up where this one stopped
    }
    if (resp.status !== 200) continue;
    // The SW usually cached this very response while proxying the fetch; only
    // put if it's still missing, to avoid a second multi-MB disk write.
    if (!(await cache.match(key))) {
      try { await cache.put(key, resp); }
      catch (e) { console.warn('[linkid] media cache put failed', e); return; } // quota
    }
  }
  if (reconcile) await reconcilePass(cache, token);
}

/* "The pass": drop cached entries the server no longer lists. Only an HTTP 200
   with a well-formed id array may delete — offline, 401, or no valid manifest
   keep everything. An empty list is valid (admin purge) and clears. */
async function reconcilePass(cache, token) {
  let ids;
  try {
    const r = await fetch('/media/manifest', { headers: authHeaders(token) });
    if (!r.ok) return;
    const j = await r.json();
    if (!j || !Array.isArray(j.ids)) return;
    ids = new Set(j.ids);
  } catch { return; }
  const keys = await cache.keys();
  for (const req of keys) {
    let m = null;
    try { m = MEDIA_PATH_RE.exec(new URL(req.url).pathname); } catch { continue; }
    if (m && !ids.has(m[1])) {
      try { await cache.delete(req); } catch {}
    }
  }
}
