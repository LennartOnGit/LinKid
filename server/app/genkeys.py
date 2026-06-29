"""Standalone secret generator for first-time setup.

Run with:  python -m app.genkeys

Prints paste-ready `.env` lines for the three secrets a fresh deployment needs:
a coturn static-auth secret and a VAPID (Web Push) keypair. `scripts/setup.sh`
captures this output and splices it into `.env`.

IMPORTANT — this module must stay importable BEFORE `.env` is populated. It
deliberately imports ONLY the stdlib and `cryptography`, never `app.config`,
`app.main`, or anything that calls `get_settings()`: the settings validators
reject an empty / "replace-me" COTURN_STATIC_AUTH_SECRET, so importing them here
would crash the very command meant to generate that secret.

VAPID key format: RAW url-safe base64, unpadded — the 32-byte private scalar and
the 65-byte uncompressed P-256 public point. This is what the browser expects as
`applicationServerKey` (static/app.jsx urlBase64ToUint8Array) and what
pywebpush's `vapid_private_key` accepts. Do NOT emit PEM/DER here: the public key
would no longer be a valid applicationServerKey and push subscriptions break.
"""
import base64
import secrets

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec


def _b64url(raw: bytes) -> str:
    """url-safe base64 without padding (the VAPID / applicationServerKey form)."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def generate_vapid_keypair() -> tuple[str, str]:
    """Return (public_key, private_key) as raw url-safe base64 strings."""
    key = ec.generate_private_key(ec.SECP256R1())
    private_raw = key.private_numbers().private_value.to_bytes(32, "big")
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.X962,
        serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url(public_raw), _b64url(private_raw)


def generate() -> dict[str, str]:
    """Generate all first-run secrets as a dict of env-var name -> value."""
    public_key, private_key = generate_vapid_keypair()
    return {
        "COTURN_STATIC_AUTH_SECRET": secrets.token_hex(32),
        "VAPID_PUBLIC_KEY": public_key,
        "VAPID_PRIVATE_KEY": private_key,
    }


def main() -> None:
    # stdout is pure KEY=VALUE lines so setup.sh can parse it directly.
    for name, value in generate().items():
        print(f"{name}={value}")


if __name__ == "__main__":
    main()
