/* backend.jsx — WS signaling + WebRTC + media/push HTTP adapter. */

import { authHeaders, startRecorder, stopRecorder } from './helpers.jsx';
import { makeUploadQueue } from './uploadQueue.jsx';
import { MAX_RECORDING_SECONDS } from './recording.jsx';
import {
  EMPTY_SNAP, decideRoomTransition, reconnectDelay,
  shouldDriveOffer as shouldDriveOfferPure, cidOk as cidOkPure,
  wasCaller, reloadAllowedInPhase,
} from './callMachine.js';

export function makeBackend(handlers, ctx) {
    const { role } = ctx;
    let token = ctx.token;  // reassigned by room.state's sliding token refresh
    const {
      setCall, setMode, setLocalStream, setRemoteStream, setCameraStream,
      setPeerOnline, setPcConnected,
      addFloat, addMedia, updateMediaReactions, setMediaSeen,
      setReplaced, setDeclineReason, setAuthError, setCallIncoming,
    } = handlers;

    // Outbound queue: kiosk recordings persist locally until uploaded, so a
    // flaky network can't lose them. Parent role has no capture pipeline.
    const uploadQueue = role === 'kiosk'
      ? makeUploadQueue({
          getToken: () => token,  // live binding — picks up room.state's sliding token refresh
          onAuthError: () => setAuthError && setAuthError(true),
        })
      : null;

    let ws = null;
    let reconnectAttempt = 0;
    let reconnectTimer = null;
    let heartbeatTimer = null;   // periodic ping on an otherwise-idle socket
    let iceRecoverTimer = null;  // grace before forcing an ICE restart on 'disconnected'
    let lastInbound = 0;         // last time any ws frame arrived (heartbeat liveness)
    let stopped = false;
    let iceServers = [];
    let iceExpiresAt = 0;  // unix seconds; TURN creds are time-limited (see /config)
    let pc = null;
    let localStream = null;
    let pendingIce = [];
    let remoteDescSet = false;
    let inRoom = false;       // joined the call room (vs idle)
    let peerPresent = false;  // the other party is a committed member (survives a blip)
    let negotiating = false;  // guard: one offer in flight (impolite side)
    let answering = false;    // guard: one offer-answer in flight (polite side)
    let pendingOffer = null;  // newest offer that arrived while answering; re-processed (newest-wins)
    // Last room.state snapshot, diffed on each update to derive transitions (peer
    // joined/left/blipped). The idle shape mirrors the server's _empty_room_snapshot.
    const emptySnap = () => ({ ...EMPTY_SNAP });
    let lastSnap = emptySnap();
    // Per-call id from room.state; stamped on outgoing offer/answer/ice and checked
    // on incoming, so a stale tab's leftover signaling is dropped, not applied.
    let callId = null;
    let currentMode = 'video';
    // Perfect-negotiation glare: impolite peer keeps its outgoing call, polite peer yields; parent is polite.
    const polite = (role === 'parent');
    // Heartbeat + recovery timings — small and fixed (2-user app).
    const HEARTBEAT_MS = 5000;       // ping cadence on an idle socket
    const HEARTBEAT_DEAD_MS = 12000; // no inbound for this long → half-open → reconnect
    const ICE_RECOVER_MS = 5000;     // 'disconnected' grace before a proactive ICE restart
    let cameraStream = null;
    let videoRecorder = null;
    let voiceStream = null;
    let voiceRecorder = null;
    // Wall-clock duration caps. The UI's counter-driven cap (recSec/vidSec ticker)
    // stops counting when the tab is backgrounded/throttled, so a recording started
    // and then suspended past MAX_RECORDING_SECONDS never auto-stops. These timers
    // fire on real elapsed time regardless of throttling. Each is armed at recorder
    // start and made idempotent with the UI cap via a fired-once guard: whichever
    // path runs first clears the timer/guard, so the blob is finalized + sent once.
    let videoCapTimer = null;
    let voiceCapTimer = null;
    function clearVideoCap() { if (videoCapTimer) { clearTimeout(videoCapTimer); videoCapTimer = null; } }
    function clearVoiceCap() { if (voiceCapTimer) { clearTimeout(voiceCapTimer); voiceCapTimer = null; } }
    // Defer reload until call ends so a redeployment doesn't yank the kid mid-conversation.
    let bootVersion = null;
    let pendingReload = false;
    // Call phase: 'idle'|'calling'|'incoming'|'connected'|'declined'|'waiting',
    // mirrored into React via setCall. setPhase is the sole writer, so reading
    // `phase` directly always gives the live value.
    let phase = 'idle';
    function setPhase(next) { phase = next; setCall(next); }
    // Bound auto-reloads so a flapping server or bad bundle can't reload-loop a
    // locked kiosk; sessionStorage stamps track the budget, after which we keep
    // the current build.
    const RELOAD_LOG_KEY = 'linkid_reloads';
    const RELOAD_MAX = 3;
    const RELOAD_WINDOW_MS = 120000;
    function recentReloads() {
      try {
        const arr = JSON.parse(sessionStorage.getItem(RELOAD_LOG_KEY) || '[]');
        const cutoff = Date.now() - RELOAD_WINDOW_MS;
        return Array.isArray(arr) ? arr.filter((t) => t > cutoff) : [];
      } catch { return []; }
    }
    function noteReload(stamps) {
      try { sessionStorage.setItem(RELOAD_LOG_KEY, JSON.stringify([...stamps, Date.now()])); } catch {}
    }
    function maybeApplyReload() {
      if (!pendingReload) return;
      if (!reloadAllowedInPhase(phase)) return;
      pendingReload = false;
      const recent = recentReloads();
      if (recent.length >= RELOAD_MAX) {
        console.warn('[linkid] auto-reload suppressed: %d reloads within %ds', recent.length, RELOAD_WINDOW_MS / 1000);
        return;
      }
      noteReload(recent);
      console.log('[linkid] applying deferred reload');
      setTimeout(() => { try { location.reload(); } catch {} }, 400);
    }

    const wsUrl = () => {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      let u = `${proto}://${location.host}/ws?role=${role}`;
      if (token) u += `&token=${encodeURIComponent(token)}`;  // else: session-cookie auth (parent browser)
      return u;
    };

    function send(partial) {
      if (!ws || ws.readyState !== WebSocket.OPEN) return;
      let payload = partial.payload || {};
      // Tag WebRTC signaling with the current call id so the peer can drop a stale
      // tab's leftover offer/answer/ice from a previous call.
      if (partial.type === 'call.offer' || partial.type === 'call.answer' || partial.type === 'call.ice') {
        payload = { ...payload, cid: callId };
      }
      ws.send(JSON.stringify({
        type: partial.type,
        from: role,
        to: partial.to || (role === 'kiosk' ? 'parent' : 'kiosk'),
        payload,
      }));
    }

    async function fetchConfig() {
      try {
        const r = await fetch('/config', { headers: authHeaders(token) });
        if (!r.ok) throw new Error('config ' + r.status);
        const j = await r.json();
        iceServers = j.iceServers || [];
        iceExpiresAt = j.expiresAt || 0;
      } catch (e) { console.warn('[linkid] /config failed', e); }
    }

    // TURN credentials are short-lived while a kiosk PWA stays open for days.
    // Refetch when we have none or the credential is within 5 min of expiry, else
    // a relayed call (symmetric NAT) fails on a stale credential.
    async function ensureIce() {
      const now = Math.floor(Date.now() / 1000);
      if (!iceServers.length || !iceExpiresAt || iceExpiresAt - now < 300) {
        await fetchConfig();
      }
    }

    async function fetchMediaLibrary() {
      try {
        const r = await fetch('/media/recent', { headers: authHeaders(token) });
        if (r.status === 401) {
          // Credential rejected (e.g. a revoked token). Surface it instead of
          // silently showing an empty library.
          setAuthError && setAuthError(true);
          return [];
        }
        if (!r.ok) throw new Error('media/recent ' + r.status);
        const j = await r.json();
        setAuthError && setAuthError(false);
        return j.items || [];
      } catch (e) { console.warn('[linkid] media/recent failed', e); return []; }
    }

    function connectWS() {
      if (stopped) return;
      if (ws && ws.readyState !== WebSocket.CLOSED) return;
      ws = new WebSocket(wsUrl());
      ws.onopen = () => {
        reconnectAttempt = 0;
        startHeartbeat();
        send({ type: 'hello', to: 'server', payload: { role } });
      };
      ws.onclose = (ev) => {
        stopHeartbeat();
        setPeerOnline(false);
        // 4000: server replaced this socket (another tab/device opened same role) — stop to avoid ping-pong.
        if (ev && ev.code === 4000) {
          stopped = true;
          setReplaced && setReplaced(true);
          return;
        }
        // 4401 (auth rejected) / 4403 (origin or role mismatch): reconnecting
        // can't fix either, so stop instead of storming the endpoint.
        if (ev && (ev.code === 4401 || ev.code === 4403)) {
          stopped = true;
          if (ev.code === 4401) setAuthError && setAuthError(true);
          else console.warn('[linkid] ws rejected (4403 origin/role mismatch); not reconnecting');
          return;
        }
        scheduleReconnect();
      };
      ws.onerror = (e) => console.warn('[linkid] ws error', e);
      ws.onmessage = (ev) => {
        let m; try { m = JSON.parse(ev.data); } catch { return; }
        // handleEnvelope is async + fire-and-forget; catch so a throw inside a
        // handler doesn't surface as an unhandled rejection.
        handleEnvelope(m).catch((e) => console.warn('[linkid] envelope handler failed', e));
      };
    }

    function scheduleReconnect() {
      if (stopped || reconnectTimer) return;
      const delay = reconnectDelay(reconnectAttempt, Math.random() * 500);
      reconnectAttempt += 1;
      reconnectTimer = setTimeout(() => { reconnectTimer = null; connectWS(); }, delay);
    }

    // Reconnect promptly instead of idling through the backoff; the fresh room.state
    // then drives ICE recovery (kiosk re-offers with an ICE restart). On a network
    // change a still-"open" socket is likely stale, so dropOpen closes it (onclose
    // reconnects). On tab refocus, only act if there's no live socket, to avoid
    // blipping a healthy call.
    function reconnectNow(dropOpen) {
      if (stopped) return;
      reconnectAttempt = 0;
      if (ws && ws.readyState !== WebSocket.CLOSED) {
        if (dropOpen) { try { ws.close(); } catch {} }  // onclose → reconnect (attempt=0 → ~1s)
        return;
      }
      if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
      connectWS();
    }
    function onOnline() { reconnectNow(true); }   // network changed: drop a stale socket
    function onVisibleReconnect() {
      if (document.visibilityState === 'visible') reconnectNow(false);
    }

    function startHeartbeat() {
      stopHeartbeat();
      lastInbound = Date.now();
      heartbeatTimer = setInterval(() => {
        if (!ws || ws.readyState !== WebSocket.OPEN) return;
        // No inbound frame for HEARTBEAT_DEAD_MS means the socket is half-open
        // (a network switch the browser never surfaced). Drop it so onclose
        // reconnects, instead of waiting out the TCP timeout.
        if (Date.now() - lastInbound > HEARTBEAT_DEAD_MS) {
          console.warn('[linkid] ws heartbeat timeout; dropping half-open socket');
          try { ws.close(); } catch {}
          return;
        }
        send({ type: 'ping', to: 'server' });
      }, HEARTBEAT_MS);
    }
    function stopHeartbeat() {
      if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
    }
    function clearIceRecover() {
      if (iceRecoverTimer) { clearTimeout(iceRecoverTimer); iceRecoverTimer = null; }
    }

    function presence(p) {
      if (!p) return;
      const peer = role === 'kiosk' ? 'parent' : 'kiosk';
      setPeerOnline(!!(peer === 'kiosk' ? p.kioskOnline : p.parentOnline));
    }

    function checkVersion(payload) {
      if (!payload || !payload.version) return;
      if (bootVersion === null) {
        bootVersion = payload.version;
        console.log('[linkid] running version', bootVersion);
        return;
      }
      if (payload.version !== bootVersion) {
        console.log(
          '[linkid] server redeployed (%s → %s); reload pending',
          bootVersion, payload.version,
        );
        pendingReload = true;
        maybeApplyReload();
      }
    }

    async function handleEnvelope(m) {
      lastInbound = Date.now();   // any frame proves the socket is still alive
      if (m.type === 'welcome') checkVersion(m.payload);
      switch (m.type) {
        case 'pong':           break;  // heartbeat ack (liveness recorded above)
        case 'welcome':
        case 'presence':       presence(m.payload); break;
        case 'media.new':      if (m.payload) addMedia(m.payload); break;
        case 'media.reactions':if (m.payload && m.payload.mediaId) updateMediaReactions(m.payload.mediaId, m.payload.reactions || []); break;
        case 'media.seen':     if (m.payload && m.payload.mediaId && m.payload.role === role) setMediaSeen(m.payload.mediaId); break;
        case 'reaction':       if (m.payload && m.payload.emoji) addFloat(m.payload.emoji); break;
        case 'room.state':     await onRoomState(m); break;
        case 'room.closed':    onRoomClosed(m); break;
        case 'call.offer':     if (inRoom && cidOk(m)) await onRemoteOffer(m); break;
        case 'call.answer':    if (inRoom && cidOk(m)) await onRemoteAnswer(m); break;
        case 'call.ice':       if (inRoom && cidOk(m)) await onRemoteIce(m); break;
        default: console.log('[linkid] ignored', m.type);
      }
    }

    function ensurePeer() {
      if (pc) return pc;
      pc = new RTCPeerConnection({ iceServers });
      pc.onicecandidate = (e) => {
        if (e.candidate) send({ type: 'call.ice', payload: { candidate: e.candidate.toJSON() } });
      };
      pc.ontrack = (e) => {
        if (e.streams && e.streams[0]) setRemoteStream(e.streams[0]);
      };
      pc.onconnectionstatechange = () => {
        const s = pc.connectionState;
        if (s === 'connected') {
          clearIceRecover();
          setPhase('connected');
          setPcConnected(true);
        }
        else if (s === 'disconnected') {
          // ICE may self-heal; arm a short grace, then drive a restart (impolite
          // side) rather than waiting ~15s for 'failed'.
          setPcConnected(false);
          clearIceRecover();
          iceRecoverTimer = setTimeout(() => {
            iceRecoverTimer = null;
            if (shouldDriveOffer()) sendOffer();   // still down after grace → restart
          }, ICE_RECOVER_MS);
        }
        else if (s === 'failed') {
          // Media path died, but the room persists: the impolite (kiosk) side
          // drives an ICE restart; the polite side waits for the new offer.
          clearIceRecover();
          setPcConnected(false);
          if (shouldDriveOffer()) sendOffer();
        }
        else if (s === 'closed') {
          clearIceRecover();
        }
      };
      return pc;
    }

    async function acquireMedia(mode) {
      if (localStream) {
        // Only reuse the cached stream when it satisfies the requested mode.
        // A video request must not be served by an audio-only cached stream.
        const needsVideo = mode !== 'audio';
        const hasVideo = localStream.getVideoTracks().length > 0;
        if (!needsVideo || hasVideo) return localStream;
        // Cached stream lacks video but video was requested: tear it down and
        // re-acquire below with video constraints.
        localStream.getTracks().forEach((t) => t.stop());
        localStream = null; setLocalStream(null);
      }
      const constraints = mode === 'audio'
        ? { audio: true, video: false }
        : { audio: true, video: { facingMode: 'user', width: { ideal: 640 }, height: { ideal: 480 } } };
      try {
        localStream = await navigator.mediaDevices.getUserMedia(constraints);
      } catch (e) {
        console.warn('[linkid] getUserMedia failed, retrying audio-only', e);
        localStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        currentMode = 'audio'; setMode('audio');
      }
      setLocalStream(localStream);
      return localStream;
    }

    async function addTracksToPeer() {
      const peer = ensurePeer();
      const stream = await acquireMedia(currentMode);
      stream.getTracks().forEach((t) => {
        if (!peer.getSenders().some((s) => s.track && s.track.kind === t.kind)) {
          peer.addTrack(t, stream);
        }
      });
    }

    // Close the kiosk's 'linkid-call' ring notification (no-op for the parent) so a
    // ring tile never lingers past the call.
    function dismissCallNotification() {
      try {
        navigator.serviceWorker.ready
          .then((r) => r.getNotifications({ tag: 'linkid-call' }))
          .then((ns) => ns.forEach((n) => n.close()))
          .catch(() => {});
      } catch {}
    }

    async function joinRoom(mode) {
      currentMode = mode || currentMode || 'video';
      setMode(currentMode);
      // Acquire mic/cam before joining (iOS requires the user gesture the caller is
      // in). acquireMedia falls back to audio-only; if even that throws, surface it
      // rather than joining with no media.
      try {
        await ensureIce();
        await acquireMedia(currentMode);
      } catch (e) {
        console.warn('[linkid] cannot join — no usable mic/camera', e);
        showDeclined('no_mic');
        return;
      }
      inRoom = true; peerPresent = false;
      lastSnap = emptySnap();
      dismissCallNotification();                        // answered → clear the ring tile
      setPhase('calling');   // "connecting / waiting for peer" visual
      send({ type: 'room.join', to: 'server', payload: { mode: currentMode } });
    }

    function leaveRoom() {
      if (inRoom) send({ type: 'room.leave', to: 'server', payload: {} });
      inRoom = false; peerPresent = false;
      cleanupCall(); setPhase('idle');
      maybeApplyReload();
    }

    // Public call API mapped onto room operations (kiosk + parent share these).
    async function placeCall(mode) { await joinRoom(mode); }
    async function answerCall() { await joinRoom(currentMode); }   // kiosk answers a ring
    function declineCall() {
      // Explicitly refuse an incoming ring so the server ends the room and the
      // caller resolves now. Harmless pre-join: room.decline no-ops with no room.
      send({ type: 'room.decline', to: 'server', payload: {} });
      setPhase('idle');
      maybeApplyReload();   // back to idle → re-evaluate a deferred reload
    }
    function endCall() { leaveRoom(); }

    function cleanupCall() {
      clearIceRecover();
      if (pc) { try { pc.close(); } catch {} pc = null; }
      if (localStream) { localStream.getTracks().forEach((t) => t.stop()); localStream = null; }
      setLocalStream(null);
      setRemoteStream(null);
      lastSnap = emptySnap();
      callId = null;
      pendingIce = []; remoteDescSet = false;
      negotiating = false; answering = false;
      pendingOffer = null;
    }

    function showDeclined(reason) {
      setDeclineReason(reason || 'declined');
      setPhase('declined');
      // Detach pc handlers before closing so connectionstatechange='closed' doesn't overwrite 'declined'.
      if (pc) {
        try { pc.onconnectionstatechange = null; pc.onicecandidate = null; pc.ontrack = null; }
        catch {}
      }
      cleanupCall();
      setTimeout(() => {
        // Only clear if still declined; a new incoming call meanwhile would have
        // moved `phase`, so leave it alone.
        if (phase === 'declined') setPhase('idle');
        setDeclineReason(null);
        maybeApplyReload();
      }, 2500);
    }
    // Diff this room.state snapshot against the last to drive UI + WebRTC negotiation.
    // `peerPresent` is membership (survives a blip); `peerConnected` is the peer's
    // live socket — a willful leave flips the former, a blip the latter.
    async function onRoomState(m) {
      const p = m.payload || {};
      if (p.token) token = p.token;                       // sliding refresh for reconnects
      if (p.cid) callId = p.cid;                          // adopt this call's id
      // Adopt mode only from a call snapshot (active or incoming); an idle snapshot
      // carries no authoritative mode and would flip a just-ended audio call to video.
      if ((p.active || p.incoming) && (p.mode === 'audio' || p.mode === 'video')) {
        currentMode = p.mode; setMode(p.mode);
      }
      const prev = lastSnap;
      const snap = {
        active: !!p.active, incoming: !!p.incoming,
        peerPresent: !!p.peerPresent, peerConnected: !!p.peerConnected,
      };
      lastSnap = snap;

      // Decide what changed (pure — see callMachine.js); apply the effects here.
      const d = decideRoomTransition({ prev, snap, inRoom, phase, role });
      // Incoming affordance: the kiosk shows its ring screen; the parent's call
      // page uses the flag to label its button "Answer".
      if (setCallIncoming) setCallIncoming(d.incomingRing);
      if (d.ringPhase) setPhase(d.ringPhase);

      if (!inRoom) return;
      // The room closed under us (e.g. the peer hung up while we were briefly
      // offline). Unwedge to idle.
      if (d.closed) { onRoomClosed({ payload: { reason: 'ended' } }); return; }

      // "peer online" = committed membership AND a live socket, so the watchdog
      // doesn't arm while we wait for an answer from a peer who hasn't joined yet.
      peerPresent = snap.peerPresent;
      setPeerOnline(d.peerOnline);

      if (d.action === 'negotiate') {
        // Peer here + reachable; (re)negotiate if our media isn't up. On a return
        // from "waiting", flip back to the connecting visual first.
        if (d.nextPhase) setPhase(d.nextPhase);
        await maybeStartNegotiation();
      } else if (d.action === 'blip') {
        // Member, but its socket dropped — keep the PC for a quick resume; weak signal.
        setPcConnected(false);
      } else if (d.action === 'resetKeepRoom') {
        // Peer willfully left. Keep our room + media so a mis-tap can rejoin and
        // resume; the server's no-answer timer closes the room if nobody returns.
        resetPeerKeepRoom();
        if (d.nextPhase) setPhase(d.nextPhase);
      }
    }

    // Tear down only the peer connection for a clean rejoin, keeping localStream
    // and room membership so the call resumes when the peer returns.
    function resetPeerKeepRoom() {
      clearIceRecover();
      if (pc) {
        try { pc.onconnectionstatechange = null; pc.onicecandidate = null; pc.ontrack = null; pc.close(); } catch {}
        pc = null;
      }
      setRemoteStream(null);
      setPcConnected(false);
      remoteDescSet = false; pendingIce = []; negotiating = false; answering = false;
    }

    function onRoomClosed(m) {
      const reason = (m && m.payload && m.payload.reason) || '';
      inRoom = false; peerPresent = false;
      lastSnap = emptySnap();
      dismissCallNotification();                        // call over → clear any ring tile
      if (setCallIncoming) setCallIncoming(false);
      // Only the caller who was waiting gets terminal feedback; a rung-but-ignored
      // party or an already-idle one resets quietly.
      const caller = wasCaller(phase);
      if (reason === 'no_answer' && caller) {
        showDeclined('no_answer');
      } else if (reason === 'declined' && caller) {
        showDeclined('declined');
      } else {
        cleanupCall(); setPhase('idle');
        maybeApplyReload();   // normal hang-up (reason 'ended') → re-evaluate a deferred reload
      }
    }

    // Should the impolite (kiosk) side drive an offer now? Used by both the
    // snapshot-driven and media-failure paths. (Logic in callMachine.js.)
    function shouldDriveOffer() {
      return shouldDriveOfferPure({
        inRoom, peerPresent, polite, connectionState: pc && pc.connectionState,
      });
    }

    async function maybeStartNegotiation() {
      if (!inRoom || !peerPresent) return;
      if (polite) {
        // parent (polite): get tracks onto the PC so we're ready to answer.
        try { await addTracksToPeer(); }
        catch (e) { console.warn('[linkid] addTracks (polite) failed', e); }
        return;
      }
      if (shouldDriveOffer()) await sendOffer();   // kiosk (impolite) drives
    }

    async function sendOffer() {
      if (negotiating) return;
      negotiating = true;
      try {
        await ensureIce();
        await addTracksToPeer();
        const peer = ensurePeer();
        // ensureIce() may have refetched fresh TURN creds into `iceServers`, but the
        // pc was built with the old array. Re-point it so an ICE-restart gathers relay
        // candidates with valid credentials (a long call can outlive the TURN TTL).
        if (pc) { try { pc.setConfiguration({ iceServers }); } catch {} }
        // remoteDescSet means we already had a session → this is a reconnect: ICE-restart.
        const offer = await peer.createOffer(remoteDescSet ? { iceRestart: true } : undefined);
        await peer.setLocalDescription(offer);
        send({ type: 'call.offer', payload: { sdp: offer.sdp } });
      } catch (e) {
        console.warn('[linkid] sendOffer failed', e);
      } finally {
        negotiating = false;
      }
    }

    async function consumeRemoteOffer(sdp) {
      // Reentrancy guard: WS frames are fire-and-forget, so a second offer during a
      // flap could interleave at an await and throw InvalidStateError mid-sequence.
      // Instead of dropping the second offer, stash the newest sdp and re-process it
      // once the in-flight answer completes (newest-wins). The finally block re-drives
      // it, but only one re-entry: the guard blocks nested calls, so depth stays ≤2.
      if (answering) { pendingOffer = sdp; return; }
      answering = true;
      try {
        const peer = ensurePeer();
        await addTracksToPeer();
        await peer.setRemoteDescription({ type: 'offer', sdp });
        remoteDescSet = true;
        await flushPendingIce();
        const ans = await peer.createAnswer();
        await peer.setLocalDescription(ans);
        send({ type: 'call.answer', payload: { sdp: ans.sdp } });
      } finally {
        answering = false;
        // A newer offer arrived mid-flight: process it now (newest-wins). Clear first
        // so the guard above is open for the recursive call and we never loop on a
        // stale value.
        if (pendingOffer !== null) {
          const next = pendingOffer;
          pendingOffer = null;
          await consumeRemoteOffer(next);
        }
      }
    }

    // Drop signaling from a different call (a stale tab replaying old offer/ice).
    function cidOk(m) {
      const c = m && m.payload && m.payload.cid;
      return cidOkPure(callId, c);
    }

    async function onRemoteOffer(m) {
      if (!inRoom || !m.payload) return;
      await consumeRemoteOffer(m.payload.sdp);
    }
    async function onRemoteAnswer(m) {
      if (!pc) return;
      await pc.setRemoteDescription({ type: 'answer', sdp: m.payload.sdp });
      remoteDescSet = true;
      await flushPendingIce();
    }
    // Buffer ICE candidates that race ahead of setRemoteDescription; drain once it lands.
    async function flushPendingIce() {
      if (!pc) return;
      const queued = pendingIce;
      pendingIce = [];
      for (const c of queued) {
        try { await pc.addIceCandidate(c); }
        catch (e) { console.warn('[linkid] addIceCandidate (flushed) err', e); }
      }
    }
    async function onRemoteIce(m) {
      const cand = m.payload && m.payload.candidate;
      if (!cand) return;
      if (!pc || !remoteDescSet) { pendingIce.push(cand); return; }
      try { await pc.addIceCandidate(cand); }
      catch (e) { console.warn('[linkid] addIceCandidate err', e); }
    }

    function setLocalAudio(on) {
      if (!localStream) return;
      localStream.getAudioTracks().forEach((t) => (t.enabled = on));
    }
    function setLocalVideo(on) {
      if (!localStream) return;
      localStream.getVideoTracks().forEach((t) => (t.enabled = on));
    }

    let callFacing = 'user';
    async function flipCamera() {
      if (!pc || !localStream) return;
      const want = callFacing === 'user' ? 'environment' : 'user';
      let cam;
      try {
        cam = await navigator.mediaDevices.getUserMedia({
          audio: false,
          video: { facingMode: { ideal: want } },
        });
      } catch (e) {
        console.warn('[linkid] flipCamera getUserMedia failed', e);
        return;
      }
      const newTrack = cam.getVideoTracks()[0];
      if (!newTrack) {
        // Stop the camera we just opened so the iOS recording indicator clears.
        cam.getTracks().forEach((t) => t.stop());
        return;
      }
      // replaceTrack needs no renegotiation; on failure, stop the new track and leave the existing stream intact.
      let swapped = false;
      for (const sender of pc.getSenders()) {
        if (sender.track && sender.track.kind === 'video') {
          try { await sender.replaceTrack(newTrack); swapped = true; }
          catch (e) { console.warn('[linkid] replaceTrack failed', e); }
        }
      }
      if (!swapped) {
        newTrack.stop();
        return;
      }
      // New MediaStream reference so React's setLocalStream triggers a re-bind.
      const audio = localStream.getAudioTracks();
      localStream.getVideoTracks().forEach((t) => t.stop());
      localStream = new MediaStream([...audio, newTrack]);
      setLocalStream(localStream);
      callFacing = want;
    }

    function sendReaction(emoji, mediaId) {
      send({ type: 'reaction', to: 'server',
             payload: { emoji, mediaId: mediaId || '', ts: Math.floor(Date.now() / 1000) } });
    }

    async function markSeen(mediaId) {
      if (!mediaId) return;
      setMediaSeen(mediaId); // optimistic
      try {
        await fetch('/media/seen', {
          method: 'POST',
          headers: authHeaders(token, { 'Content-Type': 'application/json' }),
          body: JSON.stringify({ mediaId, role }),
        });
      } catch (e) {
        console.warn('[linkid] /media/seen', e);
      }
    }

    // ---- kiosk capture pipeline ----
    async function enterCameraMode() {
      if (cameraStream) return cameraStream;
      try {
        cameraStream = await navigator.mediaDevices.getUserMedia({
          // Standard 720p 16:9 at ≤30fps: a square frame forces a per-frame
          // crop/scale that overloads iOS Safari's encoder and stalls it ~20s in
          // (video freezes, audio continues). The player scales whatever comes back.
          video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 }, frameRate: { ideal: 30, max: 30 } },
          audio: true,
        });
      } catch (e) {
        console.warn('[linkid] camera open failed', e);
        try {
          cameraStream = await navigator.mediaDevices.getUserMedia({
            video: { facingMode: 'environment' },
          });
        } catch (e2) {
          console.warn('[linkid] camera fallback failed', e2);
          cameraStream = null;
        }
      }
      setCameraStream(cameraStream);
      return cameraStream;
    }

    function exitCameraMode() {
      clearVideoCap();
      if (videoRecorder) { try { videoRecorder.recorder.stop(); } catch {} videoRecorder = null; }
      if (cameraStream) {
        cameraStream.getTracks().forEach((t) => t.stop());
        cameraStream = null;
        setCameraStream(null);
      }
    }

    async function capturePhoto() {
      const stream = cameraStream || await enterCameraMode();
      if (!stream) return;
      const tracks = stream.getVideoTracks();
      if (!tracks.length) return;
      // Prefer ImageCapture; fall back to canvas-from-video.
      let blob = null;
      if (typeof ImageCapture !== 'undefined') {
        try {
          const ic = new ImageCapture(tracks[0]);
          blob = await ic.takePhoto();
        } catch (e) { console.warn('[linkid] ImageCapture failed', e); }
      }
      if (!blob) {
        const v = document.createElement('video');
        v.srcObject = stream; v.muted = true; v.playsInline = true;
        await v.play();
        await new Promise((r) => setTimeout(r, 80)); // wait for first frame
        const w = v.videoWidth || 640, h = v.videoHeight || 480;
        const canvas = document.createElement('canvas');
        canvas.width = w; canvas.height = h;
        canvas.getContext('2d').drawImage(v, 0, 0, w, h);
        v.pause();
        v.srcObject = null;
        blob = await new Promise((r) => canvas.toBlob(r, 'image/jpeg', 0.85));
      }
      if (blob) await uploadKioskMedia(blob, 'photo');
    }

    async function startVideoRecording() {
      const stream = cameraStream || await enterCameraMode();
      if (!stream) return;
      try { videoRecorder = startRecorder(stream, 'video'); }
      catch (e) { console.warn('[linkid] video recorder failed', e); videoRecorder = null; return; }
      // Wall-clock cap: finalize + enqueue even if the tab was backgrounded past the
      // UI ticker's reach. stopVideoRecording clears the timer, so this fires at most
      // once and never races the counter-driven cap.
      clearVideoCap();
      videoCapTimer = setTimeout(() => {
        videoCapTimer = null;
        if (videoRecorder) stopVideoRecording();
      }, MAX_RECORDING_SECONDS * 1000);
    }

    async function stopVideoRecording() {
      clearVideoCap();
      if (!videoRecorder) return;
      const blob = await stopRecorder(videoRecorder);
      videoRecorder = null;
      if (blob && blob.size > 0) await uploadKioskMedia(blob, 'video');
    }

    function abortVideoRecording() {
      clearVideoCap();
      if (videoRecorder) { try { videoRecorder.recorder.stop(); } catch {} videoRecorder = null; }
      exitCameraMode();
    }

    function discardVideoRecording() {
      // Stop without uploading; keep camera open so the kid can retry immediately.
      clearVideoCap();
      if (videoRecorder) { try { videoRecorder.recorder.stop(); } catch {} videoRecorder = null; }
    }

    async function startVoiceRecording() {
      // Keep voiceStream warm: iOS Safari's first getUserMedia({audio:true}) costs ~1s.
      try {
        if (!voiceStream || voiceStream.getAudioTracks().some((t) => t.readyState !== 'live')) {
          if (voiceStream) {
            voiceStream.getTracks().forEach((t) => t.stop());
            voiceStream = null;
          }
          voiceStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        }
        voiceRecorder = startRecorder(voiceStream, 'audio');
      } catch (e) {
        console.warn('[linkid] voice recorder open failed', e);
        if (voiceStream) { voiceStream.getTracks().forEach((t) => t.stop()); voiceStream = null; }
        voiceRecorder = null;
        return;
      }
      // Wall-clock cap: finalize + send even if the tab was backgrounded past the UI
      // ticker's reach. sendVoiceRecording clears the timer, so this fires at most once
      // and never races the counter-driven cap.
      clearVoiceCap();
      voiceCapTimer = setTimeout(() => {
        voiceCapTimer = null;
        if (voiceRecorder) sendVoiceRecording();
      }, MAX_RECORDING_SECONDS * 1000);
    }

    async function sendVoiceRecording() {
      clearVoiceCap();
      if (!voiceRecorder) return;
      const blob = await stopRecorder(voiceRecorder);
      voiceRecorder = null;
      if (blob && blob.size > 0) await uploadKioskMedia(blob, 'audio');
      // Release the mic after a successful send; cold start on the next press is acceptable.
      if (voiceStream) {
        voiceStream.getTracks().forEach((t) => t.stop());
        voiceStream = null;
      }
    }

    function cancelVoiceRecording() {
      clearVoiceCap();
      if (voiceRecorder) { try { voiceRecorder.recorder.stop(); } catch {} voiceRecorder = null; }
      // voiceStream stays warm intentionally — sub-3s discards are the retry case.
    }

    function releaseVoiceStream() {
      clearVoiceCap();
      if (voiceRecorder) { try { voiceRecorder.recorder.stop(); } catch {} voiceRecorder = null; }
      if (voiceStream) {
        voiceStream.getTracks().forEach((t) => t.stop());
        voiceStream = null;
      }
    }

    async function uploadKioskMedia(blob, mediaType) {
      const ext = { photo: 'jpg', video: 'mp4', audio: 'm4a' }[mediaType] || 'bin';
      const filename = `kiosk-${Date.now()}.${ext}`;
      if (uploadQueue) {
        // Persisted before the first attempt; drained when the network allows.
        await uploadQueue.enqueue({ blob, mediaType, filename });
        return;
      }
      const fd = new FormData();
      fd.append('file', blob, filename);
      fd.append('mediaType', mediaType);
      try {
        const r = await fetch('/kiosk/upload', {
          method: 'POST',
          headers: authHeaders(token),
          body: fd,
        });
        if (!r.ok) console.warn('[linkid] /kiosk/upload', r.status);
      } catch (e) { console.warn('[linkid] /kiosk/upload error', e); }
    }

    return {
      async start() {
        stopped = false;
        if (uploadQueue) uploadQueue.init(); // drain leftovers from last session
        // Reconnect the instant the network returns or the tab refocuses, rather
        // than idling through the WS backoff.
        window.addEventListener('online', onOnline);
        document.addEventListener('visibilitychange', onVisibleReconnect);
        await fetchConfig();
        connectWS();
      },
      stop()       {
        stopped = true;
        if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
        stopHeartbeat(); clearIceRecover();
        window.removeEventListener('online', onOnline);
        document.removeEventListener('visibilitychange', onVisibleReconnect);
        if (uploadQueue) uploadQueue.stop();
        if (ws) ws.close();
        cleanupCall(); exitCameraMode(); releaseVoiceStream(); setPhase('idle');
      },
      kickUploads() { if (uploadQueue) uploadQueue.kick(); },
      fetchMediaLibrary,
      placeCall, answerCall, declineCall, endCall, joinRoom, leaveRoom,
      setLocalAudio, setLocalVideo, flipCamera,
      sendReaction, markSeen,
      enterCameraMode, exitCameraMode,
      capturePhoto, startVideoRecording, stopVideoRecording,
      abortVideoRecording, discardVideoRecording,
      startVoiceRecording, sendVoiceRecording, cancelVoiceRecording,
      releaseVoiceStream,
    };
  }
