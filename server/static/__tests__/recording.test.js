import { describe, it, expect } from 'vitest';
import { MAX_RECORDING_SECONDS, elapsedSeconds } from '../recording.jsx';

describe('elapsedSeconds', () => {
  it('returns whole seconds elapsed between two timestamps', () => {
    expect(elapsedSeconds(1000, 4000)).toBe(3);       // 3000 ms
    expect(elapsedSeconds(0, 120_000)).toBe(120);     // exactly the cap boundary
  });
  it('floors sub-second remainders (the cap fires on the whole second)', () => {
    expect(elapsedSeconds(0, 119_999)).toBe(119);
    expect(elapsedSeconds(0, 120_001)).toBe(120);
  });
  it('never returns negative if the clock appears to go backward', () => {
    expect(elapsedSeconds(5000, 1000)).toBe(0);
  });
  it('reaches the cap exactly at MAX_RECORDING_SECONDS of real elapsed time', () => {
    // This is the value the auto-stop effects compare against; the cap is driven by
    // real elapsed time (monotonic clock), not a tick count, so it can't drift past.
    const startMs = 10_000;
    expect(elapsedSeconds(startMs, startMs + MAX_RECORDING_SECONDS * 1000))
      .toBe(MAX_RECORDING_SECONDS);
  });
});
