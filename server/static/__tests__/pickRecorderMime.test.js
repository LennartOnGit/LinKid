import { describe, it, expect, afterEach } from 'vitest';
import { pickRecorderMime } from '../helpers.jsx';

// pickRecorderMime probes the global MediaRecorder.isTypeSupported. Node has no
// MediaRecorder, so stub it per-test and restore after. This pins the iOS-critical
// probe order (mp4 first) documented in docs/IOS_NOTES.md.

const real = globalThis.MediaRecorder;
afterEach(() => {
  if (real === undefined) delete globalThis.MediaRecorder;
  else globalThis.MediaRecorder = real;
});

function stubSupported(supported) {
  globalThis.MediaRecorder = { isTypeSupported: (t) => supported.includes(t) };
}

describe('pickRecorderMime', () => {
  it('returns undefined when MediaRecorder is unavailable', () => {
    delete globalThis.MediaRecorder;
    expect(pickRecorderMime('video')).toBeUndefined();
    expect(pickRecorderMime('audio')).toBeUndefined();
  });

  it('returns undefined when nothing in the probe list is supported', () => {
    stubSupported([]);
    expect(pickRecorderMime('video')).toBeUndefined();
    expect(pickRecorderMime('audio')).toBeUndefined();
  });

  it('prefers mp4 for video when supported (iOS/Safari path)', () => {
    stubSupported(['video/mp4', 'video/webm']);
    expect(pickRecorderMime('video')).toBe('video/mp4');
  });

  it('falls through to webm for video when mp4 is unsupported', () => {
    stubSupported(['video/webm;codecs=vp8,opus', 'video/webm']);
    expect(pickRecorderMime('video')).toBe('video/webm;codecs=vp8,opus');
  });

  it('prefers mp4 for audio when supported', () => {
    stubSupported(['audio/mp4', 'audio/webm']);
    expect(pickRecorderMime('audio')).toBe('audio/mp4');
  });

  it('falls through to ogg/opus for audio as a last resort', () => {
    stubSupported(['audio/ogg;codecs=opus']);
    expect(pickRecorderMime('audio')).toBe('audio/ogg;codecs=opus');
  });
});
