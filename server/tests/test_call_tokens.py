"""Stateless call-join token: mint/verify, expiry, tamper, disambiguation."""
from app import call_tokens


def test_mint_verify_roundtrip():
    call_tokens.configure("secret-A")
    tok = call_tokens.mint("parent", 900)
    assert tok.startswith("c1.")
    assert call_tokens.verify(tok) == "parent"


def test_expired_token_rejected():
    call_tokens.configure("secret-A")
    assert call_tokens.verify(call_tokens.mint("parent", -1)) is None


def test_tampered_signature_rejected():
    call_tokens.configure("secret-A")
    prefix, payload, sig = call_tokens.mint("parent", 900).split(".")
    bad_sig = sig[:-1] + ("A" if sig[-1] != "A" else "B")
    assert call_tokens.verify(f"{prefix}.{payload}.{bad_sig}") is None


def test_wrong_secret_rejected():
    call_tokens.configure("secret-A")
    tok = call_tokens.mint("parent", 900)
    call_tokens.configure("secret-B")
    assert call_tokens.verify(tok) is None
    call_tokens.configure("secret-A")


def test_device_token_shape_is_not_a_call_token():
    call_tokens.configure("secret-A")
    # A per-device token ("id.secret", hex id) must not be mistaken for a CJT.
    assert call_tokens.verify("deadbeefdeadbeef.some-secret") is None
    assert call_tokens.verify(None) is None
    assert call_tokens.verify("") is None


def test_unconfigured_returns_none():
    call_tokens.configure("secret-A")
    tok = call_tokens.mint("parent", 900)
    call_tokens._secret = None  # simulate not-yet-configured
    assert call_tokens.verify(tok) is None
    call_tokens.configure("secret-A")
