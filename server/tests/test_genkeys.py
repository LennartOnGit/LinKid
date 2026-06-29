"""Lock the unpadded-base64 invariant for app.genkeys.

scripts/setup.sh's .env ingestion silently corrupts any value containing a
trailing '=' (a padded base64 char), so the VAPID keys MUST be emitted as
UNPADDED url-safe base64. genkeys is unpadded today, but nothing fails loudly
if a future edit drops the `rstrip(b"=")` in _b64url. These tests are that
loud failure: they assert no '=' ever appears, and that the values still
decode to the correct raw P-256 lengths.
"""
import base64

from app import genkeys

# The exact three env-var names a fresh deployment needs.
_EXPECTED_KEYS = {
    "COTURN_STATIC_AUTH_SECRET",
    "VAPID_PUBLIC_KEY",
    "VAPID_PRIVATE_KEY",
}


def _decode_b64url_unpadded(value: str) -> bytes:
    """Re-pad an unpadded url-safe base64 string and decode it.

    Re-padding here proves the value is decodable *despite* being unpadded
    (i.e. the missing '=' chars are exactly what we stripped, not corruption).
    """
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def test_generate_returns_exactly_the_three_keys():
    secrets = genkeys.generate()
    assert set(secrets) == _EXPECTED_KEYS, (
        f"generate() must return exactly {_EXPECTED_KEYS}, got {set(secrets)}"
    )


def test_no_value_contains_equals_sign():
    secrets = genkeys.generate()
    for name, value in secrets.items():
        assert "=" not in value, (
            f"{name} contains '=' which scripts/setup.sh's .env ingestion "
            f"silently corrupts; values must be UNPADDED base64. Got: {value!r}"
        )


def test_vapid_public_key_decodes_to_uncompressed_p256_point():
    secrets = genkeys.generate()
    raw = _decode_b64url_unpadded(secrets["VAPID_PUBLIC_KEY"])
    assert len(raw) == 65, (
        f"VAPID_PUBLIC_KEY must decode to 65 bytes (uncompressed P-256 point), "
        f"got {len(raw)}"
    )
    assert raw[0] == 0x04, (
        f"VAPID_PUBLIC_KEY must start with 0x04 (uncompressed point marker), "
        f"got {raw[0]:#04x}"
    )


def test_vapid_private_key_decodes_to_32_byte_scalar():
    secrets = genkeys.generate()
    raw = _decode_b64url_unpadded(secrets["VAPID_PRIVATE_KEY"])
    assert len(raw) == 32, (
        f"VAPID_PRIVATE_KEY must decode to 32 bytes (P-256 private scalar), "
        f"got {len(raw)}"
    )


def test_generate_vapid_keypair_shape():
    result = genkeys.generate_vapid_keypair()
    assert isinstance(result, tuple)
    assert len(result) == 2
    public, private = result
    assert isinstance(public, str) and public, "public key must be a non-empty str"
    assert isinstance(private, str) and private, "private key must be a non-empty str"


def test_no_padding_across_many_iterations():
    # base64 padding depends on input length; the VAPID inputs are fixed-length
    # so padding is deterministic, but the coturn secret and the raw key bytes
    # vary per run. Loop to catch any rare padded-output regression.
    for i in range(50):
        secrets = genkeys.generate()
        for name, value in secrets.items():
            assert "=" not in value, (
                f"iteration {i}: {name} contains '=' (padded base64); "
                f"values must stay UNPADDED. Got: {value!r}"
            )
