# iOS Safari contracts (load-bearing)

The kiosk runs as a home-screen PWA in iOS Safari. A handful of behaviors below are
**not optional polish** — each works around a specific iOS/WebKit quirk, and an iOS
update that changes the quirk can silently break capture, calls, or notifications
with no test to catch it. This file is the single place that explains *why* each one
exists, so a future edit doesn't "simplify" it into a regression.

Scope: iOS Safari only. None of this matters on desktop Chrome/Firefox.

## Media recording (`static/helpers.jsx`, `static/recording.jsx`)

- **MIME probe order** — `pickRecorderMime` tries `video/mp4` / `audio/mp4` first,
  then WebM/OGG. Safari's `MediaRecorder` supports only a narrow set and historically
  preferred fragmented MP4; desktop engines prefer WebM. Probing in this order yields
  a clip both ends can actually play. Covered by `__tests__/helpers.test.js`-style
  unit tests in `__tests__/pickRecorderMime` (probe order + "nothing supported" →
  `undefined`).
- **720p, 16:9 — never a square frame** — `enterCameraMode` requests
  `1280×720 @ ≤30fps`. A square (e.g. 1280²) capture forces a per-frame crop/scale
  that overloads Safari's hardware encoder and **stalls it ~20s in**: the video track
  freezes while audio keeps going (frozen-video / continuing-audio on playback). A
  native 16:9 frame is a light load.
- **Bitrate caps (~2 Mbps video, 128 kbps audio)** — `startRecorder` sets
  `videoBitsPerSecond`/`audioBitsPerSecond`. An uncapped hardware-encoder bitrate is
  the other half of the ~20s stall. Safari may ignore these, which is why the server
  keeps a generous `MAX_UPLOAD_BYTES` rather than relying on them.
- **Timeslice `start(1000)`** — emit a fragment every second instead of buffering the
  whole recording in memory until `stop()`. The unbounded single-blob buffer is the
  third contributor to the stall; periodic flushes keep memory bounded. `stopRecorder`
  concatenates the chunks.
- **Duration cap is the real limit** — `MAX_RECORDING_SECONDS` (120s) is the binding
  limit on a clip; the kiosk auto-stops and sends at the cap. The server byte ceiling
  is just a sanity guard. Elapsed time is measured off `performance.now()` (monotonic),
  not by accumulating ticks, so a throttled background tab doesn't drift the counter.
- **Warm voice stream** — the first `getUserMedia({audio:true})` costs ~1s on iOS, so
  `voiceStream` is kept warm between quick retries and released after a successful send.

## Gallery rendering (`static/media.jsx`)

- **Lazy `<img>` photo tiles; client-captured video posters** — photo tiles are
  `<img loading="lazy">`. Video tiles show a first-frame thumbnail captured on the
  client (`captureVideoPoster` in `static/media.jsx`): a hidden `<video>` is decoded,
  one frame is drawn to a canvas, and the resulting JPEG is cached in-memory for the
  session — no server-side thumbnail storage. Both are deferred until the tile nears
  the viewport (native lazy-load for images, `IntersectionObserver` for video
  posters), so a cold boot doesn't fetch/decode every item at once across the
  byte-capped library, and no `<video>` decoder is held per tile.
  iOS reliability: the temp `<video>` is `muted` + `playsInline` and attached to the
  DOM **hidden** (Safari decodes a frame far more reliably for an in-DOM element than
  a detached one); we wait for `loadeddata` → seek to ~0.1s → `seeked` before drawing,
  with an 8s timeout that falls back to the gradient. (The earlier inline
  `<video src=…#t=0.1>` poster — where the `#t=0.1` fragment forced a first-frame
  paint — is no longer used in the grid.)

## Calls / WebRTC (`static/backend.jsx`)

- **getUserMedia inside a user gesture** — `joinRoom`/`acquireMedia` are invoked from
  a tap; iOS blocks mic/camera acquisition outside a gesture. Audio-only fallback is
  handled if the camera is unavailable.
- **WS lost on PWA suspend** — iOS suspends a backgrounded PWA and drops the
  WebSocket without a clean close. The client runs an app-level heartbeat (ping ~5s,
  treat ~12s of silence as half-open → reconnect) and refetches the media library on
  resume (`visibilitychange`/`focus`) because `media.new` envelopes are missed while
  suspended.

## Notifications / wake (`static/app.jsx`, `static/sw.js`)

- **AudioContext priming in a gesture** — the incoming-call ring tone needs
  `AudioContext.resume()` called inside a user gesture (`touchstart`/`pointerdown`/
  `keydown`), so `KioskAlerts` primes audio on first interaction.
- **Wake lock retried on visibility** — `navigator.wakeLock.request('screen')` throws
  when the page isn't visible on iOS, so it's re-acquired on `visibilitychange`.
- **No Background Sync** — iOS PWAs don't support the Background Sync API, so the
  upload queue (`static/uploadQueue.jsx`) drains only while the app is foregrounded
  (on enqueue, app start, `online`, foreground, and `/healthz` flips). Captures are
  persisted to IndexedDB before the first attempt so nothing is lost meanwhile.
- **High-priority APNs for the kiosk** — kiosk pushes set `apns-priority: 10` +
  `apns-push-type: alert` + `Urgency: high` (`app/push.py`) to pierce Single App
  Mode's notification suppression.
