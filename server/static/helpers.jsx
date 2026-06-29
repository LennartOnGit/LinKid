/* helpers.jsx — pure utilities shared across the bundle. */

// Fallback quick-reaction emojis when window.LINKID_RUNTIME_CONFIG is absent.
// Keep in sync with the server default (_DEFAULT_QUICK in config.py).
export const DEFAULT_QUICK_REACTIONS = ['❤️', '🤩', '🤣', '👍'];

export function uuid() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      try { return crypto.randomUUID(); } catch {}
    }
    const b = new Uint8Array(16);
    (crypto || window.msCrypto).getRandomValues(b);
    b[6] = (b[6] & 0x0f) | 0x40;
    b[8] = (b[8] & 0x3f) | 0x80;
    const h = []; for (let i = 0; i < 16; i++) h.push(b[i].toString(16).padStart(2, '0'));
    return `${h.slice(0,4).join('')}-${h.slice(4,6).join('')}-${h.slice(6,8).join('')}-${h.slice(8,10).join('')}-${h.slice(10,16).join('')}`;
  }

// Send Authorization only when a token is present; a token-free open (push
// reopen / relaunch) authenticates via the httpOnly session cookie instead.
// A literal `Bearer null` would shadow that cookie and 401.
export function authHeaders(token, extra) {
    const h = extra ? { ...extra } : {};
    if (token) h.Authorization = 'Bearer ' + token;
    return h;
  }

export function pickRecorderMime(kind) {
    // Safari/iOS supports only a limited MediaRecorder set; probe in order.
    // iOS recorder contracts are documented in docs/IOS_NOTES.md.
    const candidates = kind === 'video'
      ? ['video/mp4', 'video/mp4;codecs=avc1', 'video/webm;codecs=vp8,opus', 'video/webm']
      : ['audio/mp4', 'audio/mp4;codecs=mp4a.40.2', 'audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus'];
    for (const c of candidates) {
      if (typeof MediaRecorder !== 'undefined' && MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(c)) return c;
    }
    return undefined;
  }

export function startRecorder(stream, kind) {
    const mime = pickRecorderMime(kind);
    // Best-effort encoder bounds (Safari/iOS may ignore them). The modest ~2 Mbps
    // video rate also avoids the iOS Safari MediaRecorder stall an uncapped
    // hardware-encoder bitrate can trigger (frozen video, continuing audio).
    const opts = mime ? { mimeType: mime } : {};
    if (kind === 'video') opts.videoBitsPerSecond = 2_000_000;
    opts.audioBitsPerSecond = 128_000;
    const recorder = new MediaRecorder(stream, opts);
    const chunks = [];
    recorder.ondataavailable = (e) => { if (e.data && e.data.size > 0) chunks.push(e.data); };
    // Timeslice: emit a fragment every second to keep memory bounded rather than
    // buffering the whole recording until stop(). stopRecorder concatenates the
    // accumulated chunks into one Blob.
    recorder.start(1000);
    return { recorder, chunks };
  }

export function stopRecorder(state) {
    // Assemble a Blob from whatever timesliced chunks were captured, even when the
    // recorder errors or is already 'inactive' (the iOS encoder stall). Reject only
    // when nothing was captured. state.chunks is mutated in place by ondataavailable.
    return new Promise((resolve, reject) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        const chunks = state.chunks || [];
        if (!chunks.length) { reject(new Error('no media captured')); return; }
        const type = state.recorder.mimeType || (chunks[0] && chunks[0].type) || 'application/octet-stream';
        resolve(new Blob(chunks, { type }));
      };
      state.recorder.onstop = finish;
      state.recorder.onerror = finish; // salvage the chunks captured before the stall
      try {
        if (state.recorder.state !== 'inactive') state.recorder.stop();
        else finish(); // already stopped (e.g. encoder died): assemble what we have
      } catch (e) {
        // stop() threw (InvalidStateError on an already-inactive encoder): salvage.
        finish();
      }
    });
  }
