/* callMachine.js — pure call-state decisions for backend.jsx.

   No browser globals, React, or JSX: every function takes explicit inputs and
   returns a plain value, so it's unit-testable (see __tests__/callMachine.test.js).
   backend.jsx owns the side effects; this module only decides. */

// The roomless/idle snapshot shape — mirrors the server's _empty_room_snapshot.
export const EMPTY_SNAP = { active: false, incoming: false, peerPresent: false, peerConnected: false };

// Decide what a fresh room.state snapshot means, diffing it against the previous
// one plus our membership (`inRoom`), `phase`, and `role`. Returns a plain
// decision; the caller performs the effects.
//   incomingRing -> setCallIncoming(...)
//   ringPhase    -> setPhase('incoming') when truthy (kiosk ring screen)
//   closed       -> the room closed under us; caller runs its close handler
//   peerOnline   -> setPeerOnline(...) (only meaningful when a participant)
//   action       -> 'negotiate' | 'blip' | 'resetKeepRoom' | null
//   nextPhase    -> phase to set alongside the action ('calling' on resume,
//                   'waiting' when the peer willfully left), or null
export function decideRoomTransition({ prev, snap, inRoom, phase, role }) {
  const incomingRing = !!(snap.incoming && !inRoom);
  const ringPhase =
    (snap.incoming && !inRoom && phase !== 'connected' && role === 'kiosk')
      ? 'incoming' : null;
  if (!inRoom) {
    return { incomingRing, ringPhase, closed: false, peerOnline: undefined, action: null, nextPhase: null };
  }
  if (!snap.active) {
    // Server dropped the room under us (e.g. the peer hung up while we were gone).
    return { incomingRing, ringPhase, closed: true, peerOnline: undefined, action: null, nextPhase: null };
  }
  const peerOnline = snap.peerPresent && snap.peerConnected;
  let action = null;
  let nextPhase = null;
  if (snap.peerPresent) {
    if (snap.peerConnected) {
      action = 'negotiate';                              // peer here + reachable
      if (phase === 'waiting') nextPhase = 'calling';    // returning from "waiting"
    } else {
      action = 'blip';                                   // member, socket dropped
    }
  } else if (prev.peerPresent) {
    action = 'resetKeepRoom';                            // peer willfully left
    nextPhase = 'waiting';
  }
  return { incomingRing, ringPhase, closed: false, peerOnline, action, nextPhase };
}

// Should the impolite (kiosk) side drive an offer now? False on the polite side,
// when not fully in a call, or when a connection is already up/forming (so
// event-driven snapshots can't churn out redundant offers — 'disconnected' /
// 'failed' / 'new' / null all pass through).
export function shouldDriveOffer({ inRoom, peerPresent, polite, connectionState }) {
  if (!inRoom || !peerPresent || polite) return false;
  return connectionState !== 'connected' && connectionState !== 'connecting';
}

// Exponential WS reconnect backoff, capped at 30s; jitter is injected by the
// caller (e.g. Math.random()*500) so this stays pure and testable.
export function reconnectDelay(attempt, jitter = 0) {
  return Math.min(30000, 1000 * Math.pow(2, attempt)) + jitter;
}

// Accept signaling unless the call ids explicitly mismatch (a stale tab replaying
// a previous call's offer/ice). A null on either side (no room.state seen yet) is
// allowed; only an explicit mismatch is dropped.
export function cidOk(localCid, incomingCid) {
  return localCid == null || incomingCid == null || incomingCid === localCid;
}

// On room.closed, only a caller who was dialing/waiting gets terminal feedback; a
// rung-but-ignored party (incoming) or an already-idle one resets quietly.
export function wasCaller(phase) {
  return phase === 'calling' || phase === 'waiting';
}

// A deferred (post-redeploy) reload may only apply between calls.
export function reloadAllowedInPhase(phase) {
  return phase === 'idle' || phase === 'declined';
}
