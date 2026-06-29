import { describe, it, expect } from 'vitest';
import {
  EMPTY_SNAP, decideRoomTransition, shouldDriveOffer,
  reconnectDelay, cidOk, wasCaller, reloadAllowedInPhase,
} from '../callMachine.js';

const snap = (o) => ({ ...EMPTY_SNAP, ...o });

describe('decideRoomTransition', () => {
  it('rings the kiosk on an incoming snapshot (ring screen + affordance)', () => {
    const d = decideRoomTransition({
      prev: EMPTY_SNAP, snap: snap({ incoming: true }),
      inRoom: false, phase: 'idle', role: 'kiosk',
    });
    expect(d.incomingRing).toBe(true);
    expect(d.ringPhase).toBe('incoming');
  });

  it('does NOT put the parent into the kiosk ring phase (only the affordance)', () => {
    const d = decideRoomTransition({
      prev: EMPTY_SNAP, snap: snap({ incoming: true }),
      inRoom: false, phase: 'idle', role: 'parent',
    });
    expect(d.incomingRing).toBe(true);
    expect(d.ringPhase).toBe(null);
  });

  it('does not re-ring while already connected', () => {
    const d = decideRoomTransition({
      prev: EMPTY_SNAP, snap: snap({ incoming: true }),
      inRoom: false, phase: 'connected', role: 'kiosk',
    });
    expect(d.ringPhase).toBe(null);
  });

  it('flags the room as closed when a member sees active=false', () => {
    const d = decideRoomTransition({
      prev: snap({ active: true, peerPresent: true }),
      snap: snap({ active: false }),
      inRoom: true, phase: 'connected', role: 'kiosk',
    });
    expect(d.closed).toBe(true);
  });

  it('negotiates when the peer is present and connected', () => {
    const d = decideRoomTransition({
      prev: EMPTY_SNAP,
      snap: snap({ active: true, peerPresent: true, peerConnected: true }),
      inRoom: true, phase: 'calling', role: 'kiosk',
    });
    expect(d.action).toBe('negotiate');
    expect(d.peerOnline).toBe(true);
    expect(d.nextPhase).toBe(null); // not returning from "waiting"
  });

  it('flips waiting -> calling when the peer returns, then negotiates', () => {
    const d = decideRoomTransition({
      prev: snap({ active: true, peerPresent: false }),
      snap: snap({ active: true, peerPresent: true, peerConnected: true }),
      inRoom: true, phase: 'waiting', role: 'parent',
    });
    expect(d.action).toBe('negotiate');
    expect(d.nextPhase).toBe('calling');
  });

  it('treats a present-but-disconnected peer as a blip (keep the PC)', () => {
    const d = decideRoomTransition({
      prev: snap({ active: true, peerPresent: true, peerConnected: true }),
      snap: snap({ active: true, peerPresent: true, peerConnected: false }),
      inRoom: true, phase: 'connected', role: 'parent',
    });
    expect(d.action).toBe('blip');
    expect(d.peerOnline).toBe(false);
  });

  it('resets-but-keeps-room and shows waiting when the peer willfully leaves', () => {
    const d = decideRoomTransition({
      prev: snap({ active: true, peerPresent: true, peerConnected: true }),
      snap: snap({ active: true, peerPresent: false }),
      inRoom: true, phase: 'connected', role: 'parent',
    });
    expect(d.action).toBe('resetKeepRoom');
    expect(d.nextPhase).toBe('waiting');
  });

  it('does nothing when the peer was already absent (no spurious transition)', () => {
    const d = decideRoomTransition({
      prev: snap({ active: true, peerPresent: false }),
      snap: snap({ active: true, peerPresent: false }),
      inRoom: true, phase: 'calling', role: 'parent',
    });
    expect(d.action).toBe(null);
    expect(d.nextPhase).toBe(null);
  });

  it('peerOnline is exactly peerPresent && peerConnected', () => {
    const mk = (peerPresent, peerConnected) => decideRoomTransition({
      prev: EMPTY_SNAP,
      snap: snap({ active: true, peerPresent, peerConnected }),
      inRoom: true, phase: 'calling', role: 'kiosk',
    }).peerOnline;
    expect(mk(true, true)).toBe(true);
    expect(mk(true, false)).toBe(false);
    expect(mk(false, false)).toBe(false);
  });
});

describe('shouldDriveOffer', () => {
  const base = { inRoom: true, peerPresent: true, polite: false, connectionState: 'new' };
  it('is false on the polite side (parent never drives the offer)', () => {
    expect(shouldDriveOffer({ ...base, polite: true })).toBe(false);
  });
  it('is false when not fully in a call', () => {
    expect(shouldDriveOffer({ ...base, inRoom: false })).toBe(false);
    expect(shouldDriveOffer({ ...base, peerPresent: false })).toBe(false);
  });
  it('is false when a connection is already up or forming', () => {
    expect(shouldDriveOffer({ ...base, connectionState: 'connected' })).toBe(false);
    expect(shouldDriveOffer({ ...base, connectionState: 'connecting' })).toBe(false);
  });
  it('is true for the impolite side when the media path needs (re)establishing', () => {
    for (const st of ['new', 'disconnected', 'failed', null]) {
      expect(shouldDriveOffer({ ...base, connectionState: st })).toBe(true);
    }
  });
});

describe('reconnectDelay', () => {
  it('is exponential and monotonic up to the cap', () => {
    const seq = [0, 1, 2, 3, 4].map((a) => reconnectDelay(a, 0));
    expect(seq).toEqual([1000, 2000, 4000, 8000, 16000]);
  });
  it('caps at 30s', () => {
    expect(reconnectDelay(5, 0)).toBe(30000);
    expect(reconnectDelay(20, 0)).toBe(30000);
  });
  it('adds the injected jitter (bounded)', () => {
    expect(reconnectDelay(0, 499)).toBe(1499);
    const d = reconnectDelay(0, 250);
    expect(d).toBeGreaterThanOrEqual(1000);
    expect(d).toBeLessThan(1500);
  });
});

describe('cidOk', () => {
  it('allows when either id is null (no room.state seen yet)', () => {
    expect(cidOk(null, 'abc')).toBe(true);
    expect(cidOk('abc', null)).toBe(true);
    expect(cidOk(null, null)).toBe(true);
  });
  it('allows a matching id', () => {
    expect(cidOk('abc', 'abc')).toBe(true);
  });
  it('drops an explicit mismatch (stale tab from a previous call)', () => {
    expect(cidOk('abc', 'xyz')).toBe(false);
  });
});

describe('wasCaller', () => {
  it('is true only for the dialing/waiting caller', () => {
    expect(wasCaller('calling')).toBe(true);
    expect(wasCaller('waiting')).toBe(true);
  });
  it('is false for a rung-but-ignored or idle party', () => {
    for (const p of ['idle', 'incoming', 'connected', 'declined']) {
      expect(wasCaller(p)).toBe(false);
    }
  });
});

describe('reloadAllowedInPhase', () => {
  it('allows a deferred reload only between calls', () => {
    expect(reloadAllowedInPhase('idle')).toBe(true);
    expect(reloadAllowedInPhase('declined')).toBe(true);
    for (const p of ['calling', 'incoming', 'connected', 'waiting']) {
      expect(reloadAllowedInPhase(p)).toBe(false);
    }
  });
});
