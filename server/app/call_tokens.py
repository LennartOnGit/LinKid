"""Stateless call-join tokens (CJT).

A device-less, short-lived bearer credential the Telegram bot hands the parent so
they can join a call room without a paired device. The token is self-contained
(role + expiry, HMAC-signed): no rows to store, no reaper, no revocation list — it
simply stops verifying at `exp`.

Format: ``c1.<payload_b64url>.<sig_b64url>`` where payload is compact JSON
``{"r": role, "iat", "exp", "jti"}`` and sig is HMAC-SHA256 over the payload
segment. The ``c1.`` prefix disambiguates from per-device tokens (``id.secret``,
whose hex id never starts with ``c1.``), so one credential slot serves both.
"""
import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional

TOKEN_PREFIX = "c1."
_ROLES = ("parent", "kiosk")

_secret: Optional[bytes] = None


def configure(secret: str) -> None:
    """Install the signing key."""
    global _secret
    _secret = secret.encode() if isinstance(secret, str) else secret


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sign(payload_b64: str) -> str:
    if _secret is None:
        raise RuntimeError("call_tokens.configure() not called")
    return _b64e(hmac.new(_secret, payload_b64.encode(), hashlib.sha256).digest())


def mint(role: str, ttl_seconds: int) -> str:
    now = int(time.time())
    payload = {"r": role, "iat": now, "exp": now + ttl_seconds, "jti": secrets.token_urlsafe(6)}
    payload_b64 = _b64e(json.dumps(payload, separators=(",", ":")).encode())
    return f"{TOKEN_PREFIX}{payload_b64}.{_sign(payload_b64)}"


def verify(token: Optional[str]) -> Optional[str]:
    """Return the token's role if the signature is valid and it hasn't expired."""
    if _secret is None or not token or not token.startswith(TOKEN_PREFIX):
        return None
    body = token[len(TOKEN_PREFIX):]
    try:
        payload_b64, sig = body.split(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(_sign(payload_b64), sig):
        return None
    try:
        payload = json.loads(_b64d(payload_b64))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < int(time.time()):
        return None
    role = payload.get("r")
    return role if role in _ROLES else None
