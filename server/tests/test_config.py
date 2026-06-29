"""Settings validator tests: bounds/placeholder guards, emoji-count padding,
and the TELEGRAM_PARENT_CHAT_ID sentinel (None unconfigured, 0 a valid parent).
"""
import pytest
from pydantic import ValidationError

from app.config import Settings

# Sentinel: passing a field as _OMIT drops it from the kwargs so we can exercise
# the "required field missing" / "unset default" paths.
_OMIT = object()

# Mirror conftest._make_settings's required-field set. MEDIA_DIR/DB_PATH are
# never touched on construction, so plain paths are fine (no tmp dir needed).
_REQUIRED = {
    "TELEGRAM_BOT_TOKEN": "123:abc",
    "TELEGRAM_PARENT_CHAT_ID": 4242,
    "COTURN_STATIC_AUTH_SECRET": "secret",
    "COTURN_HOST": "turn.test",
    "MEDIA_DIR": "/tmp/linkid-test/media",
    "DB_PATH": "/tmp/linkid-test/linkid.sqlite",
    "VAPID_PUBLIC_KEY": "pub",
    "VAPID_PRIVATE_KEY": "priv",
    "PUBLIC_BASE_URL": "https://test.example",
}


def _settings(**overrides) -> Settings:
    """Construct Settings with the required fields filled, bypassing any real
    .env. Override any field via kwargs; pass _OMIT to drop a field entirely."""
    fields = {**_REQUIRED, **overrides}
    fields = {k: v for k, v in fields.items() if v is not _OMIT}
    return Settings(_env_file=None, **fields)  # type: ignore[arg-type]


# ---------------- TURN_CRED_TTL_SECONDS bounds [300, 86400] ----------------

def test_turn_cred_ttl_below_floor_rejected():
    with pytest.raises(ValidationError):
        _settings(TURN_CRED_TTL_SECONDS=100)


def test_turn_cred_ttl_above_ceiling_rejected():
    with pytest.raises(ValidationError):
        _settings(TURN_CRED_TTL_SECONDS=100000)


def test_turn_cred_ttl_in_bounds_accepted():
    assert _settings(TURN_CRED_TTL_SECONDS=3600).TURN_CRED_TTL_SECONDS == 3600


# ---------------- COTURN_STATIC_AUTH_SECRET fail-closed ----------------

@pytest.mark.parametrize("bad", ["replace-me", "", "   "])
def test_coturn_secret_placeholder_or_blank_rejected(bad):
    with pytest.raises(ValidationError):
        _settings(COTURN_STATIC_AUTH_SECRET=bad)


# ---------------- REACTION_QUICK_EMOJIS degrades to exactly 4 ----------------

def test_reaction_quick_emojis_empty_pads_to_four():
    # An empty list must NOT crash startup; it pads from _DEFAULT_QUICK to 4.
    assert len(_settings(REACTION_QUICK_EMOJIS=[]).REACTION_QUICK_EMOJIS) == 4


def test_reaction_quick_emojis_one_pads_to_four():
    assert len(_settings(REACTION_QUICK_EMOJIS=["👍"]).REACTION_QUICK_EMOJIS) == 4


# ---------------- PUBLIC_BASE_URL is required ----------------

def test_missing_public_base_url_rejected():
    with pytest.raises(ValidationError):
        _settings(PUBLIC_BASE_URL=_OMIT)


# ---------------- TELEGRAM_PARENT_CHAT_ID: None unset, 0 configured ----------------

def test_telegram_parent_chat_id_unset_is_none():
    # Unset => None sentinel (unconfigured), enabling first-run pairing.
    assert _settings(TELEGRAM_PARENT_CHAT_ID=_OMIT).TELEGRAM_PARENT_CHAT_ID is None


def test_telegram_parent_chat_id_zero_is_accepted():
    # 0 is a valid configured parent chat id (reads gate on `is not None`).
    assert _settings(TELEGRAM_PARENT_CHAT_ID=0).TELEGRAM_PARENT_CHAT_ID == 0
