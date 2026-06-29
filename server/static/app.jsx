/* app.jsx — WebSocket/WebRTC/media pipeline; routes render by role. */

import { CallApp } from './callapp.jsx';
import { KioskApp } from './kiosk.jsx';
import { PERSON, adaptMedia } from './media.jsx';
import { makeBackend } from './backend.jsx';
import { authHeaders } from './helpers.jsx';
import { syncMediaCache, cacheMediaItems, requestPersistentStorage } from './mediaCache.jsx';
import { MAX_RECORDING_SECONDS, useElapsedSeconds } from './recording.jsx';

(() => {
  const qs = new URLSearchParams(location.search);
  const role = qs.get('role');
  const dt = qs.get('dt');
  // The parent call-join token rides the URL fragment (#ct=…), never the query, to
  // keep it out of Telegram link previews, history, Referer, and the access log.
  // Strip the hash after reading so a shared/screenshotted URL bar can't expose it.
  let ct = null;
  if (location.hash && location.hash.length > 1) {
    ct = new URLSearchParams(location.hash.slice(1)).get('ct');
    if (ct) {
      try { history.replaceState(null, '', location.pathname + location.search); } catch {}
    }
  }
  // ct = ephemeral call-join token (fragment); dt = paired device token;
  // ?token= = fallback; else the /call httpOnly session cookie.
  const token = ct || dt || qs.get('token');
  // Call-join session (parent opened a Telegram "Join" link, #ct=). The token is
  // short-lived, so an auth failure means "link expired", not "device needs re-pairing".
  const isCallLink = !!ct;

  function fatal(msg) {
    const r = document.getElementById('root');
    if (!r) return;
    r.textContent = '';
    // PRE-LITERATE KIOSK: only the parent setup surface may show diagnostic prose.
    // Any other role gets a wordless icon; the aria-label keeps a screen-reader cue.
    if (role !== 'parent') {
      const icon = document.createElement('div');
      icon.className = 'screen';
      icon.style.cssText = 'display:flex;align-items:center;justify-content:center;font-size:52px';
      icon.setAttribute('role', 'img');
      icon.setAttribute('aria-label', msg);
      // aria-hidden on the glyph so the emoji name isn't announced twice.
      const glyph = document.createElement('span');
      glyph.setAttribute('aria-hidden', 'true');
      glyph.textContent = '🧩';
      icon.appendChild(glyph);
      r.appendChild(icon);
      return;
    }
    const div = document.createElement('div');
    div.className = 'fatal';
    // textContent, never innerHTML.
    div.textContent = msg;
    r.appendChild(div);
  }
  if (!role || (role !== 'kiosk' && role !== 'parent')) {
    return fatal('Missing or invalid ?role=kiosk|parent in the URL.');
  }

  const selfPerson   = role === 'parent' ? PERSON.Parent : PERSON.Kid;
  const remotePerson = role === 'parent' ? PERSON.Kid    : PERSON.Parent;

  // Dynamic manifest link so each role installs a distinct PWA icon.
  (function injectManifest() {
    const link = document.createElement('link');
    link.rel = 'manifest';
    let href = `/manifest.webmanifest?role=${encodeURIComponent(role)}`;
    // Embed dt so Add-to-Home-Screen start_url authenticates this device.
    if (dt) href += `&dt=${encodeURIComponent(dt)}`;
    link.href = href;
    document.head.appendChild(link);
  })();

  function urlBase64ToUint8Array(b64) {
    const padding = '='.repeat((4 - b64.length % 4) % 4);
    const base64 = (b64 + padding).replace(/-/g, '+').replace(/_/g, '/');
    const raw = atob(base64);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  const PushClient = {
    supported() {
      return 'serviceWorker' in navigator
          && 'PushManager' in window
          && 'Notification' in window;
    },
    async registerSW() {
      if (!('serviceWorker' in navigator)) return null;
      try {
        const reg = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
        return reg;
      } catch (e) {
        console.warn('[linkid] SW register failed', e);
        return null;
      }
    },
    async getPublicKey() {
      const r = await fetch('/push/vapid-public-key', {
        headers: authHeaders(token),
      });
      if (!r.ok) throw new Error('vapid key fetch failed');
      const j = await r.json();
      return j.publicKey;
    },
    // True when the subscription was minted against `pubB64` (the current server
    // VAPID key). A mismatch means the key rotated and we must re-subscribe.
    subscriptionMatchesKey(sub, pubB64) {
      try {
        const want = urlBase64ToUint8Array(pubB64);
        const have = new Uint8Array(sub.options && sub.options.applicationServerKey);
        if (!have.length || have.length !== want.length) return false;
        for (let i = 0; i < want.length; i++) if (have[i] !== want[i]) return false;
        return true;
      } catch { return false; }
    },
    async ensureSubscribed() {
      if (!this.supported()) return { state: 'unsupported' };
      const perm = Notification.permission;
      if (perm === 'denied') return { state: 'denied' };
      const reg = await navigator.serviceWorker.ready;
      let sub = await reg.pushManager.getSubscription();
      if (sub) {
        // Re-mint if the server's VAPID key rotated out from under this sub;
        // otherwise the server can't sign pushes for it and they silently fail.
        // A transient key-fetch failure falls through to re-POSTing the existing
        // sub unchanged, never an error state.
        let pub = null;
        try { pub = await this.getPublicKey(); } catch (e) { console.warn('[linkid] vapid key check skipped', e); }
        if (pub && !this.subscriptionMatchesKey(sub, pub)) {
          try { await sub.unsubscribe(); } catch {}
          sub = await reg.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: urlBase64ToUint8Array(pub),
          });
        }
        await this.postSubscription(sub);
        return { state: 'subscribed' };
      }
      if (perm !== 'granted') return { state: 'default' };
      const pub = await this.getPublicKey();
      if (!pub) return { state: 'no-vapid' };
      sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(pub),
      });
      await this.postSubscription(sub);
      return { state: 'subscribed' };
    },
    async requestAndSubscribe() {
      // Must be called from a user gesture (iOS requirement).
      const reg = await navigator.serviceWorker.ready;
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') return { state: perm };
      const pub = await this.getPublicKey();
      if (!pub) return { state: 'no-vapid' };
      const sub = await reg.pushManager.subscribe({
        userVisibleOnly: true,
        applicationServerKey: urlBase64ToUint8Array(pub),
      });
      await this.postSubscription(sub);
      return { state: 'subscribed' };
    },
    async postSubscription(subscription) {
      try {
        await fetch('/push/subscribe', {
          method: 'POST',
          headers: authHeaders(token, { 'Content-Type': 'application/json' }),
          body: JSON.stringify({ role, subscription: subscription.toJSON() }),
        });
      } catch (e) { console.warn('[linkid] /push/subscribe', e); }
    },
  };

  // KioskAlerts: wake lock + audio ring + vibrate on incoming calls.
  const KioskAlerts = (() => {
    let audioCtx = null;
    let audioPrimed = false;
    let ringTimer = null;
    let vibrateTimer = null;
    let wakeLock = null;
    let wakeLockSupported = typeof navigator !== 'undefined' && 'wakeLock' in navigator;

    function ensureCtx() {
      if (audioCtx) return audioCtx;
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return null;
      try { audioCtx = new Ctx(); } catch (e) { console.warn('[linkid] AudioContext failed', e); }
      return audioCtx;
    }

    function primeAudio() {
      const ctx = ensureCtx();
      if (!ctx) return;
      // iOS requires AudioContext.resume() inside a user gesture; called from touchstart.
      if (ctx.state === 'suspended') ctx.resume().catch(() => {});
      audioPrimed = true;
    }

    function playRingPulse() {
      const ctx = audioCtx;
      if (!ctx || ctx.state !== 'running') return;
      const now = ctx.currentTime;
      const tones = [
        { freq: 784, start: 0,    dur: 0.22 },
        { freq: 1046, start: 0.26, dur: 0.22 },
      ];
      for (const t of tones) {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = 'sine';
        osc.frequency.value = t.freq;
        osc.connect(gain); gain.connect(ctx.destination);
        gain.gain.setValueAtTime(0, now + t.start);
        gain.gain.linearRampToValueAtTime(0.32, now + t.start + 0.015);
        gain.gain.linearRampToValueAtTime(0.32, now + t.start + t.dur - 0.04);
        gain.gain.linearRampToValueAtTime(0, now + t.start + t.dur);
        osc.start(now + t.start);
        osc.stop(now + t.start + t.dur + 0.02);
      }
    }

    function startRinging() {
      if (ringTimer) return;
      playRingPulse();
      ringTimer = setInterval(playRingPulse, 1300);
      if (typeof navigator !== 'undefined' && navigator.vibrate) {
        navigator.vibrate([300, 180, 300, 180, 300]);
        vibrateTimer = setInterval(() => {
          try { navigator.vibrate([300, 180, 300, 180, 300]); } catch {}
        }, 1500);
      }
    }

    function stopRinging() {
      if (ringTimer) { clearInterval(ringTimer); ringTimer = null; }
      if (vibrateTimer) { clearInterval(vibrateTimer); vibrateTimer = null; }
      if (typeof navigator !== 'undefined' && navigator.vibrate) {
        try { navigator.vibrate(0); } catch {}
      }
    }

    async function acquireWakeLock() {
      if (!wakeLockSupported || wakeLock) return;
      try {
        wakeLock = await navigator.wakeLock.request('screen');
        wakeLock.addEventListener('release', () => { wakeLock = null; });
        console.log('[linkid] wake lock acquired');
      } catch (e) {
        // iOS throws when page isn't visible; retried on visibilitychange.
        console.log('[linkid] wake lock not acquired:', e && e.message);
      }
    }

    function attachPrimers() {
      const once = { once: true, passive: true };
      const fn = () => primeAudio();
      document.addEventListener('touchstart', fn, once);
      document.addEventListener('pointerdown', fn, once);
      document.addEventListener('keydown', fn, once);
    }

    let started = false;
    return {
      start() {
        // Idempotent: a second start() is a no-op.
        if (started) return;
        started = true;
        attachPrimers();
        acquireWakeLock();
        document.addEventListener('visibilitychange', () => {
          if (document.visibilityState === 'visible') acquireWakeLock();
        });
      },
      startRinging, stopRinging,
      primed() { return audioPrimed; },
    };
  })();

  // Shared layout for the full-screen status screens (replaced / call-ended / re-pair).
  const CENTERED_SCREEN = {
    display: 'flex', flexDirection: 'column', alignItems: 'center',
    justifyContent: 'center', gap: 16, textAlign: 'center', padding: 24,
  };

  function App() {
    const [call, setCall] = React.useState('idle'); // idle | calling | incoming | connected | declined
    const [mode, setMode] = React.useState('video');
    const [micOn, setMic] = React.useState(true);
    const [camOn, setCam] = React.useState(true);
    const [recording, setRecording] = React.useState(false);
    const recSec = useElapsedSeconds(recording);   // shared ticker (see recording.jsx)
    const recordStartRef = React.useRef(0); // wall-clock start; sub-3s holds are discarded
    const [floats, setFloats] = React.useState([]);
    const [mediaItems, setMediaItems] = React.useState([]);
    const [peerOnline, setPeerOnline] = React.useState(false);
    // True when the peer is waiting in the call room and we haven't joined yet —
    // drives the parent's "Join call" vs "Call" affordance.
    const [callIncoming, setCallIncoming] = React.useState(false);
    // Device network (navigator.onLine), not WebSocket state; server reachability is the /healthz poll below.
    const [netOnline, setNetOnline] = React.useState(
      typeof navigator !== 'undefined' ? navigator.onLine : true,
    );
    React.useEffect(() => {
      const update = () => setNetOnline(navigator.onLine);
      update();
      window.addEventListener('online', update);
      window.addEventListener('offline', update);
      return () => {
        window.removeEventListener('online', update);
        window.removeEventListener('offline', update);
      };
    }, []);
    const [declineReason, setDeclineReason] = React.useState(null); // 'no_mic' | 'no_answer' | 'declined'
    const [serverOnline, setServerOnline] = React.useState(false);  // /healthz poll
    const [pcConnected, setPcConnected] = React.useState(false);    // WebRTC PC state, separate from call phase
    React.useEffect(() => {
      let alive = true;
      const ping = async () => {
        try {
          const r = await fetch('/healthz', { cache: 'no-store' });
          if (alive) setServerOnline(r.ok);
        } catch { if (alive) setServerOnline(false); }
      };
      ping();
      const iv = setInterval(ping, 10000);
      return () => { alive = false; clearInterval(iv); };
    }, []);
    const [localStream, setLocalStream] = React.useState(null);
    const [remoteStream, setRemoteStream] = React.useState(null);
    const [cameraStream, setCameraStream] = React.useState(null);

    const floatSeqRef = React.useRef(0);
    const addFloat = React.useCallback((emoji) => {
      const k = ++floatSeqRef.current;
      const x = 24 + Math.random() * (role === 'parent' ? 280 : 220);
      setFloats((arr) => [...arr, { key: k, emoji, x }]);
      setTimeout(() => setFloats((arr) => arr.filter((f) => f.key !== k)), 2400);
    }, []);

    const addMedia = React.useCallback((rawItem) => {
      // Only the kiosk keeps an offline gallery cache; the parent's call page has
      // no gallery and its call-join token can't read /media.
      if (role === 'kiosk') cacheMediaItems([rawItem], token);
      setMediaItems((arr) => {
        const adapted = adaptMedia(rawItem, role);
        // Uncapped here; the 15-min mergeLibrary refetch reconciles against the
        // byte-capped server library, pruning anything evicted.
        return [adapted, ...arr.filter((m) => m.id !== adapted.id)];
      });
    }, []);

    const updateMediaReactions = React.useCallback((mediaId, reactions) => {
      setMediaItems((arr) => arr.map((m) =>
        m.id === mediaId ? { ...m, reactions } : m
      ));
    }, []);

    const setMediaSeen = React.useCallback((mediaId) => {
      setMediaItems((arr) => arr.map((m) =>
        m.id === mediaId && !m.seen ? { ...m, seen: true } : m
      ));
    }, []);

    // Server sends close code 4000 when a newer same-role session takes over.
    const [replaced, setReplaced] = React.useState(false);
    // Set when the server rejects this device's credential (401 / WS 4401) — e.g.
    // an install still presenting a retired token. Shows a re-pair prompt.
    const [authError, setAuthError] = React.useState(false);
    // A parent call link is single-use: once its connected call ends, the tab is
    // spent (terminal screen + best-effort auto-close). Kiosk tabs never set this.
    const [callEnded, setCallEnded] = React.useState(false);

    const backendRef = React.useRef(null);
    if (!backendRef.current) {
      backendRef.current = makeBackend({
        setCall, setMode, setLocalStream, setRemoteStream, setCameraStream,
        setPeerOnline, setPcConnected,
        addFloat, addMedia, updateMediaReactions, setMediaSeen,
        setReplaced, setDeclineReason, setAuthError, setCallIncoming,
      }, { role, token });
    }
    const backend = backendRef.current;

    // Drain queued kiosk uploads when the server is reachable again. The healthz
    // flip catches "LAN up but WAN was down", which the window 'online' event misses.
    React.useEffect(() => {
      if (serverOnline) backend.kickUploads();
    }, [serverOnline]);

    // Weak-signal banner: any unhealthy transport while connected (reconnect +
    // ICE-restart handle the recovery; this is just the indicator).
    const weakSignal = call === 'connected' && (!pcConnected || !netOnline || !serverOnline);
    const weakReason = !pcConnected ? 'peer' : !netOnline ? 'network' : !serverOnline ? 'server' : null;

    // Media-health backstop: the server tracks only WebSocket presence, not the
    // RTCPeerConnection, so a call where peer + transports are up but the PC never
    // connects (or dies) would hang forever. Grace, then end cleanly so the user can
    // re-call. Not armed on !netOnline/!serverOnline (those recover via reconnect).
    //
    // The grace is anchored on wall-clock via stuckSinceRef, not on a per-flip
    // setTimeout: peer-presence flicker (peerOnline blipping false→true) would
    // otherwise keep tearing down and rearming the timer so it never elapsed. The
    // ref is stamped once when the call first goes active-but-!pcConnected and is
    // cleared only on a pcConnected recovery or when the call ends. A steady 1s
    // interval — kept alive across flicker because it depends only on callActive —
    // fires endCall() once the wall-clock grace has truly elapsed AND all of peer,
    // net, and server are currently up.
    const callActive = call === 'connected' || call === 'calling';
    const stuckSinceRef = React.useRef(null);
    const stuckFiredRef = React.useRef(false);
    // Read flicker-prone presence live inside the interval so toggles don't rebuild it.
    const presenceRef = React.useRef({ peerOnline, netOnline, serverOnline });
    presenceRef.current = { peerOnline, netOnline, serverOnline };

    // Stamp/clear the wall-clock anchor. Clearing on pcConnected recovery or call
    // end resets both the anchor and the one-shot guard.
    if (callActive && !pcConnected) {
      if (stuckSinceRef.current == null) stuckSinceRef.current = Date.now();
    } else {
      stuckSinceRef.current = null;
      stuckFiredRef.current = false;
    }

    React.useEffect(() => {
      if (!callActive) return;
      const graceMs = 1000 * (
        (window.LINKID_RUNTIME_CONFIG && window.LINKID_RUNTIME_CONFIG.call
         && window.LINKID_RUNTIME_CONFIG.call.reconnectGraceSeconds) || 45
      );
      const iv = setInterval(() => {
        const since = stuckSinceRef.current;
        if (since == null || stuckFiredRef.current) return;
        const { peerOnline: p, netOnline: n, serverOnline: s } = presenceRef.current;
        if (Date.now() - since >= graceMs && p && n && s) {
          stuckFiredRef.current = true;
          console.warn('[linkid] media path stuck %ss; ending call', graceMs / 1000);
          backend.endCall();
        }
      }, 1000);
      return () => clearInterval(iv);
    }, [callActive]);

    // Ending a connected call retires this tab (terminal screen + best-effort
    // self-close). Only on connected→idle — a cancelled ring or no-answer keeps the
    // retry affordance. Tab-scoped: the call-join token stays valid until it expires.
    const prevPhaseRef = React.useRef(call);
    React.useEffect(() => {
      const prev = prevPhaseRef.current;
      prevPhaseRef.current = call;
      if (isCallLink && prev === 'connected' && call === 'idle') {
        setCallEnded(true);
        try { window.close(); } catch {}
      }
    }, [call]);

    // Merge a library snapshot, preserving optimistic seen=true and this device's
    // optimistic reactions so a refetch racing the round-trip doesn't flicker them away.
    const mergeLibrary = React.useCallback((rawItems) => {
      const fresh = rawItems.map((m) => adaptMedia(m, role));
      setMediaItems((prev) => {
        const prevById = new Map(prev.map((m) => [m.id, m]));
        return fresh.map((f) => {
          const old = prevById.get(f.id);
          if (!old) return f;
          let merged = f;
          if (old.seen && !f.seen) merged = { ...merged, seen: true };
          // Re-add only this device's own optimistic reactions the fresh row doesn't
          // yet carry. The other role's reactions come authoritatively from the fetch,
          // so a peer's Telegram removal can't be resurrected by this merge.
          const ownPending = (old.reactions || []).filter((r) => r.role === role);
          if (ownPending.length) {
            const freshRx = merged.reactions || [];
            const have = new Set(freshRx.map((r) => r.emoji + '|' + r.role));
            const extra = ownPending.filter((r) => !have.has(r.emoji + '|' + r.role));
            if (extra.length) merged = { ...merged, reactions: [...freshRx, ...extra] };
          }
          return merged;
        });
      });
    }, []);

    React.useEffect(() => {
      backend.start();
      // Gallery prefetch + persistent caching is kiosk-only; the parent's call link
      // has no gallery and must not pin the media library onto its device.
      if (role === 'kiosk') {
        requestPersistentStorage();
        backend.fetchMediaLibrary().then((items) => {
          mergeLibrary(items);
          syncMediaCache(items, token, { reconcile: true });
        });
      }
      return () => backend.stop();
    }, []);

    // Refetch library on resume: iOS Safari PWAs lose WS when suspended, dropping media.new envelopes.
    React.useEffect(() => {
      if (role !== 'kiosk') return;   // parent has no gallery to refresh or reconcile
      let inFlight = false;
      const refetch = async () => {
        if (inFlight) return;
        inFlight = true;
        try {
          const items = await backend.fetchMediaLibrary();
          mergeLibrary(items);
          // Not awaited: passes serialize internally and must not hold inFlight.
          syncMediaCache(items, token, { reconcile: true });
        } catch (e) {
          console.warn('[linkid] resume refetch failed', e);
        } finally {
          inFlight = false;
        }
      };
      const onVisibility = () => {
        if (document.visibilityState === 'visible') refetch();
      };
      document.addEventListener('visibilitychange', onVisibility);
      // Some browsers fire focus without visibilitychange; inFlight guard deduplicates.
      window.addEventListener('focus', refetch);
      // The kiosk stays open all day: a slow interval keeps the library fresh
      // and runs the cache reconcile pass even without visibility changes.
      const iv = setInterval(refetch, 15 * 60 * 1000);
      return () => {
        document.removeEventListener('visibilitychange', onVisibility);
        window.removeEventListener('focus', refetch);
        clearInterval(iv);
      };
    }, [mergeLibrary]);

    React.useEffect(() => {
      if (recording && recSec >= MAX_RECORDING_SECONDS) {
        setRecording(false);
        backend.sendVoiceRecording();
      }
    }, [recording, recSec]);

    // On screen-off/unload: finalize + send any in-progress recording (don't drop
    // the kid's media), then release the mic so the iOS indicator clears.
    // sendVoiceRecording keeps the blob.size>0 guard and releases the stream itself.
    React.useEffect(() => {
      if (role !== 'kiosk') return;
      function abortVoice() {
        if (recording) {
          // sendVoiceRecording finalizes, sends, and releases the stream itself.
          // Don't also call releaseVoiceStream here: it would stop the recorder and
          // tear down the source track while stopRecorder is still flushing, which
          // truncates the blob on iOS. Release only when nothing is in flight.
          backend.sendVoiceRecording();
          setRecording(false);
        } else {
          backend.releaseVoiceStream();
        }
      }
      function onVisibility() { if (document.hidden) abortVoice(); }
      document.addEventListener('visibilitychange', onVisibility);
      window.addEventListener('pagehide', abortVoice);
      return () => {
        document.removeEventListener('visibilitychange', onVisibility);
        window.removeEventListener('pagehide', abortVoice);
      };
    }, [recording]);

    React.useEffect(() => {
      if (role !== 'kiosk') return;
      KioskAlerts.start();
    }, []);
    React.useEffect(() => {
      if (role !== 'kiosk') return;
      if (call === 'incoming') KioskAlerts.startRinging();
      else KioskAlerts.stopRinging();
    }, [call]);

    const [pushState, setPushState] = React.useState('unknown');
    React.useEffect(() => {
      // Parent is notified via Telegram, never web-push; only the kiosk subscribes.
      if (role !== 'kiosk') { setPushState('unsupported'); return; }
      if (!PushClient.supported()) { setPushState('unsupported'); return; }
      (async () => {
        await PushClient.registerSW();
        try {
          const r = await PushClient.ensureSubscribed();
          setPushState(r.state);
        } catch (e) {
          console.warn('[linkid] ensureSubscribed', e);
          setPushState('error');
        }
      })();
    }, []);

    const enablePush = React.useCallback(async () => {
      try {
        const r = await PushClient.requestAndSubscribe();
        setPushState(r.state);
      } catch (e) {
        console.warn('[linkid] enablePush', e);
        setPushState('error');
      }
    }, []);

    // ?open=<mediaId> on boot opens the lightbox; SW posts notification.click while foregrounded.
    const [openMediaId, setOpenMediaId] = React.useState(() => {
      const v = qs.get('open');
      return v || null;
    });

    React.useEffect(() => {
      if (!('serviceWorker' in navigator)) return;
      function onMsg(e) {
        const m = e.data;
        if (!m || m.type !== 'notification.click') return;
        const intent = m.intent || {};
        if (intent.openMedia) setOpenMediaId(intent.openMedia);
      }
      navigator.serviceWorker.addEventListener('message', onMsg);
      return () => navigator.serviceWorker.removeEventListener('message', onMsg);
    }, []);

    // Strip ?open= after consumption so a refresh doesn't reopen the same media.
    React.useEffect(() => {
      if (!openMediaId) return;
      const u = new URL(window.location.href);
      if (u.searchParams.has('open')) {
        u.searchParams.delete('open');
        window.history.replaceState({}, '', u.pathname + (u.search ? u.search : '') + u.hash);
      }
    }, [openMediaId]);

    const clearOpenMediaId = React.useCallback(() => setOpenMediaId(null), []);

    const handleSetMic = React.useCallback((v) => { setMic(v); backend.setLocalAudio(v); }, []);
    const handleSetCam = React.useCallback((v) => { setCam(v); backend.setLocalVideo(v); }, []);

    const onReact = React.useCallback((emoji, mediaId) => {
      addFloat(emoji);
      backend.sendReaction(emoji, mediaId);
      if (!mediaId) return;
      // Optimistic update — server's media.reactions broadcast will replace this later.
      setMediaItems((arr) => arr.map((m) => {
        if (m.id !== mediaId) return m;
        const reactions = m.reactions || [];
        const exists = reactions.some((r) => r.emoji === emoji && r.role === role);
        if (exists) return m;
        return { ...m, reactions: [...reactions, { emoji, role }] };
      }));
    }, [addFloat]);

    React.useEffect(() => {
      if (call === 'idle') { setMic(true); setCam(true); }
    }, [call]);

    const onMarkSeen = React.useCallback((mediaId) => {
      backend.markSeen(mediaId);
    }, []);

    if (replaced) {
      // PRE-LITERATE KIOSK: the parent surface keeps the worded explanation; the
      // kiosk shows a wordless icon plus an icon-only "take over here" button so the
      // child can still reclaim the session (tap = reload) without any readable text.
      return role === 'kiosk' ? (
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} role="img" aria-label="Opened somewhere else"><span aria-hidden>🪟</span></div>
          <button className="btn btn-primary" style={{ height: 64, width: 64, padding: 0, fontSize: 30 }} aria-label="Use it here instead" onClick={() => location.reload()}>
            <span aria-hidden>↩️</span>
          </button>
        </div>
      ) : (
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} aria-hidden>🪟</div>
          <div style={{ fontSize: 18, fontWeight: 700 }}>Opened somewhere else</div>
          <div style={{ fontSize: 14, color: 'var(--muted)', maxWidth: 280 }}>
            LinKid is now active on a newer tab or device. Only one can be connected at a time.
          </div>
          <button className="btn btn-primary" style={{ height: 48, padding: '0 22px' }} onClick={() => location.reload()}>
            Use it here instead
          </button>
        </div>
      );
    }

    if (callEnded) {
      return (
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} aria-hidden>✅</div>
          <div style={{ fontSize: 18, fontWeight: 700 }}>Call ended</div>
          <div style={{ fontSize: 14, color: 'var(--muted)', maxWidth: 300 }}>
            You can close this tab. To start another call, tap <b>📞 Call</b> in your LinKid Telegram chat.
          </div>
        </div>
      );
    }

    if (authError) {
      return isCallLink ? (
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} aria-hidden>⏳</div>
          <div style={{ fontSize: 18, fontWeight: 700 }}>This call link expired</div>
          <div style={{ fontSize: 14, color: 'var(--muted)', maxWidth: 300 }}>
            Call links are only valid for a few minutes. Tap <b>📞 Call</b> in your
            LinKid Telegram chat to get a fresh one.
          </div>
        </div>
      ) : role === 'kiosk' ? (
        // PRE-LITERATE KIOSK: a retired/revoked kiosk device token lands here. The
        // child cannot read or act on the re-pair instructions (the parent re-pairs
        // out-of-band via the LinKid bot), so the kiosk shows only a wordless icon.
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} role="img" aria-label="This device needs re-pairing"><span aria-hidden>🔑</span></div>
        </div>
      ) : (
        <div className="screen" style={CENTERED_SCREEN}>
          <div style={{ fontSize: 52 }} aria-hidden>🔑</div>
          <div style={{ fontSize: 18, fontWeight: 700 }}>This device needs re-pairing</div>
          <div style={{ fontSize: 14, color: 'var(--muted)', maxWidth: 300 }}>
            Its access token is no longer valid. Ask the LinKid bot for a fresh{' '}
            <b>/pair {role}</b> link, open it on this device, then re-add it to the Home Screen.
          </div>
        </div>
      );
    }

    const sharedProps = {
      phase: call, mode, micOn, camOn, callIncoming,
      setMic: handleSetMic, setCam: handleSetCam,
      onReact,
      floats, localStream, remoteStream, mediaItems,
      peerOnline, netOnline, serverOnline,
      weakSignal, weakReason, declineReason,
      selfPerson, remotePerson,
      pushState, onEnablePush: enablePush,
      openMediaId, onOpenMediaConsumed: clearOpenMediaId,
      onMarkSeen,
    };

    if (role === 'parent') {
      return (
        <CallApp
          {...sharedProps}
          onJoin={(m) => backend.joinRoom(m || mode)}
          onHangup={() => backend.endCall()}
          onFlipCamera={() => backend.flipCamera()}
        />
      );
    }

    return (
      <KioskApp
        {...sharedProps}
        recording={recording}
        recordSeconds={recSec}
        cameraStream={cameraStream}
        onAnswer={() => backend.answerCall()}
        onDecline={() => backend.declineCall()}
        onHangup={() => backend.endCall()}
        onCancel={() => backend.endCall()}
        onChallengeCall={() => backend.placeCall(mode)}
        onEnterCamera={() => backend.enterCameraMode()}
        onExitCamera={() => backend.exitCameraMode()}
        onTakePhoto={() => backend.capturePhoto()}
        onStartVideo={() => backend.startVideoRecording()}
        onStopVideo={() => backend.stopVideoRecording()}
        onAbortVideo={() => backend.abortVideoRecording()}
        onDiscardVideo={() => backend.discardVideoRecording()}
        maxRecordingSeconds={MAX_RECORDING_SECONDS}
        onStartRecord={async () => {
          await backend.startVoiceRecording();
          recordStartRef.current = Date.now();
          setRecording(true);
        }}
        onStopSend={async () => {
          setRecording(false);
          // Discard holds < 3s (accidental taps).
          const heldMs = Date.now() - (recordStartRef.current || 0);
          if (heldMs < 3000) { backend.cancelVoiceRecording(); return; }
          await backend.sendVoiceRecording();
        }}
      />
    );
  }

  const root = ReactDOM.createRoot(document.getElementById('root'));
  root.render(<App />);
})();
