/* LinKid service worker — push notifications + intent routing + offline media
   cache (gallery blobs) + offline app-shell cache (cold boot with no network).
   Lives at root scope (/sw.js) so it can control /call. */

const FALLBACK_CACHE = 'linkid-fallback-v1';
const SPLASH_URL = '/static/splash.html';

// Gallery blob cache. Not versioned with deploys (the activate cleanup
// whitelists it): cached media survives SW updates and only leaves the device
// when the server-side library drops the id, which the page (mediaCache.jsx)
// reconciles against /media/manifest. Bump the name only if the stored format
// changes.
const MEDIA_CACHE = 'linkid-media-v1';
// Blob ids are uuid4 hex — never matches /media/recent|latest|manifest|seen.
const MEDIA_PATH_RE = /^\/media\/[0-9a-f]{32}$/;

// App-shell cache: the /call document, its ?v=-busted /static assets, and the
// last /media/recent list — everything needed to cold-boot the gallery with no
// network. Warmed as the page loads online (no build-time manifest); also
// whitelisted in activate so it survives SW updates. One online load is needed
// before the first offline boot works.
const SHELL_CACHE = 'linkid-shell-v2';
const STATIC_PATH_RE = /^\/static\//;
const LIBRARY_PATH = '/media/recent';

self.addEventListener('install', (e) => {
  // Pre-cache the splash for cold boots where /call loads before Wi-Fi is up.
  e.waitUntil(
    caches.open(FALLBACK_CACHE)
      .then((cache) => cache.add(SPLASH_URL))
      .catch((err) => console.warn('[linkid-sw] splash precache failed', err))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil((async () => {
    // Drop stale caches from prior SW versions — but never the media/shell ones.
    const keys = await caches.keys();
    await Promise.all(
      keys.filter((k) => k !== FALLBACK_CACHE && k !== MEDIA_CACHE && k !== SHELL_CACHE)
        .map((k) => caches.delete(k))
    );
    await self.clients.claim();
  })());
});

/* Cache-first for media blobs: a given /media/{id} is immutable, so a cached
   copy is always valid and gallery media keeps working offline. */
async function mediaResponse(req, url) {
  const cache = await caches.open(MEDIA_CACHE);
  // origin+pathname strips ?dt=/?token= so all auth variants share one entry.
  const key = url.origin + url.pathname;
  const cached = await cache.match(key);
  if (cached) return rangedResponse(req, cached);
  let resp;
  try {
    resp = await fetch(req); // original credentials (cookie/Bearer) pass through
  } catch {
    return new Response('', { status: 503, statusText: 'offline' });
  }
  // Cache complete 200s only: a Range miss returns the network's 206 untouched
  // (Cache.put rejects partials anyway), and errors must not poison the cache.
  if (resp.status === 200) {
    try { await cache.put(key, resp.clone()); }
    catch (err) { console.warn('[linkid-sw] media cache put failed', err); }
  }
  return resp;
}

/* iOS <video>/<audio> fetch with Range headers (the opening request is often
   bytes=0-1) and refuse to play when a ranged request gets a plain 200, so a
   cached full body must be sliced into a 206. Blob.slice is lazy and
   disk-backed — no full copy of a large video per seek. */
async function rangedResponse(req, cached) {
  const header = req.headers.get('range');
  if (!header) return cached;
  const m = /^bytes=(\d*)-(\d*)$/.exec(header.trim());
  // Multi-range or malformed: a full 200 is a legal response to any Range.
  if (!m || (!m[1] && !m[2])) return cached;
  const blob = await cached.blob();
  const size = blob.size;
  let start, end;
  if (!m[1]) {           // suffix form bytes=-N: the final N bytes
    start = Math.max(0, size - Number(m[2]));
    end = size - 1;
  } else {
    start = Number(m[1]);
    end = m[2] ? Math.min(Number(m[2]), size - 1) : size - 1;
  }
  if (start >= size || start > end) {
    return new Response(null, {
      status: 416,
      statusText: 'Range Not Satisfiable',
      headers: { 'Content-Range': `bytes */${size}` },
    });
  }
  const part = blob.slice(start, end + 1);
  return new Response(part, {
    status: 206,
    statusText: 'Partial Content',
    headers: {
      'Content-Type': cached.headers.get('Content-Type') || 'application/octet-stream',
      'Content-Range': `bytes ${start}-${end}/${size}`,
      'Content-Length': String(part.size),
      'Accept-Ranges': 'bytes',
    },
  });
}

/* /call navigation: network-first so an online kiosk always gets a fresh
   document (and a fresh CSP nonce), caching each good copy; offline, serve the
   last cached document, falling back to the splash only if nothing is cached
   yet (first-ever boot). Keyed without the query so one entry serves every
   launch — role/dt are read from the live URL by app.jsx, not the cached body.
   The per-request nonce is reused across offline boots, which is acceptable on
   a VPN-only single-kiosk deployment. */
async function callShellResponse(req, url) {
  const cache = await caches.open(SHELL_CACHE);
  const key = url.origin + url.pathname;
  try {
    const resp = await fetch(req);
    if (resp && resp.status === 200) {
      try { await cache.put(key, resp.clone()); }
      catch (err) { console.warn('[linkid-sw] shell cache put failed', err); }
    }
    return resp;
  } catch {
    const cached = await cache.match(key);
    if (cached) return cached;
    const splash = await caches.match(SPLASH_URL);
    if (splash) return splash;
    return new Response('offline', { status: 503, statusText: 'offline' });
  }
}

/* Most /static/** assets are ?v=-busted, so a given URL is immutable: cache-first
   serves them offline. A deploy bumps ?v=; the new document requests new URLs that
   miss and fetch fresh, and we prune the prior build's entries for the same asset.

   Exception: a few /static assets use fixed, un-versioned URLs — the PWA manifest
   icons and this SW's own push icon/badge (icon-192.png) — where cache-first would
   strand a redeployed icon forever. Those (no ?v= in the query) are served
   stale-while-revalidate: return the cached copy instantly (and offline), but
   kick off a background re-fetch so a redeployed icon is picked up next load. */
async function staticResponse(req) {
  const cache = await caches.open(SHELL_CACHE);
  const cached = await cache.match(req); // request URL incl. ?v= is the key
  if (cached) {
    if (!isVersionedAsset(req.url)) {
      // Un-versioned: refresh the cached copy in the background, never blocking
      // the instant cached response and never letting a fetch error surface.
      revalidateStaticAsset(cache, req);
    }
    return cached;
  }
  let resp;
  try { resp = await fetch(req); }
  catch { return new Response('', { status: 503, statusText: 'offline' }); }
  if (resp.status === 200) {
    try { await cache.put(req, resp.clone()); }
    catch (err) { console.warn('[linkid-sw] static cache put failed', err); }
    pruneOldAssetVersions(cache, req.url).catch(() => {}); // best-effort, never blocks
  }
  return resp;
}

/* True when the asset URL carries a cache-busting query (?v=...). Such URLs are
   immutable per build and safe to serve cache-first forever; URLs without one
   (manifest icons, push icon/badge) need revalidation to ever see a redeploy. */
function isVersionedAsset(rawUrl) {
  try { return new URL(rawUrl).search !== ''; } catch { return false; }
}

/* Background half of stale-while-revalidate for un-versioned /static assets:
   re-fetch and overwrite the cached entry under the SAME (queryless) key so the
   next load serves the redeployed bytes. Best-effort and self-contained — any
   network/cache failure leaves the existing cached copy untouched (still served
   offline). Never awaited by the caller and never rejects. */
function revalidateStaticAsset(cache, req) {
  // cache:'no-cache' forces a conditional revalidation against the origin rather
  // than the HTTP cache, so a redeployed icon at the same URL is actually seen.
  fetch(req, { cache: 'no-cache' })
    .then((resp) => {
      if (resp && resp.status === 200) return cache.put(req, resp.clone());
    })
    .catch(() => {}); // offline or fetch error: keep the cached copy
}

/* Keep ~1 entry per /static asset path: after caching a freshly-deployed ?v=,
   drop any cached entries for the SAME pathname with a DIFFERENT ?v=. Without
   this every deploy leaves the previous build's assets in SHELL_CACHE forever.
   Best-effort and self-contained — a prune failure must never affect serving. */
async function pruneOldAssetVersions(cache, freshUrl) {
  let fresh;
  try { fresh = new URL(freshUrl); } catch { return; }
  const keys = await cache.keys();
  await Promise.all(keys.map(async (k) => {
    let u;
    try { u = new URL(k.url); } catch { return; }
    if (u.pathname === fresh.pathname && u.search !== fresh.search) {
      try { await cache.delete(k); } catch {}
    }
  }));
}

/* /media/recent: network-first (the list's reactions/seen change), falling back
   to the last cached list so the gallery renders offline. A 503 on a cold miss
   lets fetchMediaLibrary() degrade to an empty library exactly as a real
   offline fetch would. */
async function libraryResponse(req) {
  const cache = await caches.open(SHELL_CACHE);
  try {
    const resp = await fetch(req);
    if (resp && resp.status === 200) {
      try { await cache.put(req, resp.clone()); }
      catch (err) { console.warn('[linkid-sw] library cache put failed', err); }
    }
    return resp;
  } catch {
    const cached = await cache.match(req);
    if (cached) return cached;
    return new Response('', { status: 503, statusText: 'offline' });
  }
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  let url;
  try { url = new URL(req.url); } catch { return; }
  const sameOrigin = url.origin === self.location.origin;

  // Top-level navigation to /call → app-shell (network-first, offline cache).
  if (req.mode === 'navigate' && sameOrigin && url.pathname === '/call') {
    e.respondWith(callShellResponse(req, url));
    return;
  }
  if (req.method !== 'GET' || !sameOrigin) return;

  if (MEDIA_PATH_RE.test(url.pathname)) {
    e.respondWith(mediaResponse(req, url));     // gallery blobs, cache-first
  } else if (STATIC_PATH_RE.test(url.pathname)) {
    e.respondWith(staticResponse(req));         // shell assets, cache-first
  } else if (url.pathname === LIBRARY_PATH) {
    e.respondWith(libraryResponse(req));        // gallery list, network-first
  }
  // everything else falls through to the network as usual
});

self.addEventListener('push', (e) => {
  let data = { title: '🗣️🗣️', body: '', tag: 'linkid' };
  try { if (e.data) data = Object.assign(data, e.data.json()); } catch {}
  // A call that ended before it was answered (declined, or the no-answer timeout):
  // clear the ring tile so it doesn't reopen a dead call screen.
  if (data.kind === 'call.cancel') {
    e.waitUntil((async () => {
      const tag = data.tag || 'linkid-call';
      // iOS/WebKit treats userVisibleOnly:true as violated if a push handler
      // resolves without calling showNotification, and may substitute its own
      // generic "LinKid" tile (a text leak to the pre-literate child) and/or
      // degrade the subscription. So show a notification under the ring's tag
      // (collapses onto, rather than stacks on, the existing ring tile) and close
      // it in the same task — a silent cancel that leaves nothing on screen.
      try {
        await self.registration.showNotification('', { tag, silent: true });
      } catch (err) {
        console.warn('[linkid-sw] cancel placeholder show failed', err);
      }
      const ns = await self.registration.getNotifications({ tag });
      ns.forEach((n) => n.close());
    })());
    return;
  }
  e.waitUntil(
    self.registration.showNotification(data.title || '🗣️🗣️', {
      body: data.body || '',
      icon: '/static/icons/icon-192.png',
      badge: '/static/icons/icon-192.png',
      tag: data.tag || 'linkid',
      renotify: true,
      requireInteraction: !!data.requireInteraction,
      data: { intent: data.intent || null, kind: data.kind || null },
      vibrate: [300, 180, 300, 180, 300],
    })
  );
});

self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const intent = (e.notification.data && e.notification.data.intent) || {};
  const target = intent && intent.navigate ? intent.navigate : '/';
  e.waitUntil((async () => {
    // Only clients this SW controls can actually receive postMessage at the page's
    // navigator.serviceWorker 'message' handler (app.jsx), so they can self-open
    // the lightbox / answer the ring without any reload. includeUncontrolled is
    // omitted (defaults false) for exactly that reason.
    const wins = await self.clients.matchAll({ type: 'window' });
    for (const c of wins) {
      if (c.url.includes('/call')) {
        try { await c.focus(); } catch {}
        // A controlled /call page handles this intent itself. Do NOT c.navigate():
        // that forces a full reload, discarding live WebRTC/app state. Focus alone
        // resumes a suspended page, which then drains this message.
        try { c.postMessage({ type: 'notification.click', intent }); } catch {}
        return;
      }
    }
    // No controlled /call window to message — open one. The target carries
    // ?open=<id> so the freshly-loaded page still opens the right media.
    if (self.clients.openWindow) {
      await self.clients.openWindow(target);
    }
  })());
});
