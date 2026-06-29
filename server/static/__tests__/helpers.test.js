import { describe, it, expect } from 'vitest';
import { uuid, authHeaders } from '../helpers.jsx';

describe('uuid', () => {
  it('returns a v4-shaped string', () => {
    expect(uuid()).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i,
    );
  });
  it('is unique across many calls (idempotency keys must not collide)', () => {
    const seen = new Set();
    for (let i = 0; i < 1000; i++) seen.add(uuid());
    expect(seen.size).toBe(1000);
  });
});

describe('authHeaders', () => {
  it('adds a Bearer header when a token is present', () => {
    expect(authHeaders('abc')).toEqual({ Authorization: 'Bearer abc' });
  });
  it('omits Authorization when the token is falsy (cookie-auth path)', () => {
    // A literal "Bearer null" would shadow the session cookie and 401.
    expect(authHeaders(null)).toEqual({});
    expect(authHeaders('')).toEqual({});
  });
  it('merges extra headers without dropping them', () => {
    expect(authHeaders('t', { 'Content-Type': 'application/json' })).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer t',
    });
  });
});
