import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


logger = logging.getLogger(__name__)

_DEFAULT_QUICK = ["❤️", "🤩", "🤣", "👍"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    TELEGRAM_BOT_TOKEN: str
    TELEGRAM_PARENT_CHAT_ID: Optional[int] = None
    # Allowlist of chat ids the bot will accept; prevents strangers from hijacking delivery. JSON array or comma-separated ints.
    TELEGRAM_ALLOWED_CHAT_IDS: Annotated[list[int], NoDecode] = []
    # Fail-closed; flip true ONLY for first-run pairing — bot adopts first chat then re-locks. Leave false in steady state.
    TELEGRAM_FIRST_RUN_PAIRING: bool = False
    KID_NAME: str = "Kid"

    MEDIA_DIR: Path = Path("/data/media")
    DB_PATH: Path = Path("/data/linkid.sqlite")

    COTURN_REALM: str = "linkid.lan"
    COTURN_STATIC_AUTH_SECRET: str
    # Must resolve for every client (public IP for VPS; split-horizon LAN address for self-hosted).
    COTURN_HOST: str
    COTURN_PORT: int = 3478

    # Required (no default): drives the WS cross-origin check, Telegram call-link
    # generation, secure-cookie decisions, and media URLs.
    PUBLIC_BASE_URL: str

    # Per-blob sanity ceiling that only stops a runaway/corrupt upload. Keep it
    # under the app container's mem_limit: Telegram ingest buffers one whole file
    # in RAM. Mirror this limit at the reverse proxy (Caddyfile request_body).
    MAX_UPLOAD_BYTES: int = Field(
        default=256 * 1024 * 1024, ge=1024 * 1024, le=2 * 1024 * 1024 * 1024
    )

    LOG_LEVEL: str = "INFO"

    # TTL of a minted TURN credential; the 5 min floor outlives the client's refresh margin.
    TURN_CRED_TTL_SECONDS: int = Field(default=6 * 3600, ge=300, le=86400)

    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_SUBJECT: str = "mailto:admin@example.com"

    # MUST be exactly 4 — the lightbox layout is fixed to that count. JSON array or comma-separated list.
    REACTION_QUICK_EMOJIS: Annotated[list[str], NoDecode] = _DEFAULT_QUICK

    @field_validator("REACTION_QUICK_EMOJIS", mode="before")
    @classmethod
    def _parse_emoji_list(cls, v):
        if isinstance(v, list):
            return v
        if not isinstance(v, str):
            return v
        s = v.strip()
        if not s:
            return []
        if s.startswith("["):
            parsed = json.loads(s)
            # Drop empty/whitespace entries so JSON and comma inputs normalize identically.
            return [e.strip() for e in parsed if isinstance(e, str) and e.strip()]
        return [e.strip() for e in s.split(",") if e.strip()]

    @field_validator("COTURN_STATIC_AUTH_SECRET", mode="after")
    @classmethod
    def _reject_weak_turn_secret(cls, v):
        # HMAC key for TURN long-term credentials; refuse the placeholder or an
        # empty value so a forgotten secret fails closed instead of minting guessable creds.
        s = (v or "").strip()
        if not s or s == "replace-me":
            raise ValueError(
                "COTURN_STATIC_AUTH_SECRET is unset or still the placeholder; "
                "set it to a strong random value in the .env file."
            )
        return v

    @field_validator("TELEGRAM_ALLOWED_CHAT_IDS", mode="before")
    @classmethod
    def _parse_chat_ids(cls, v):
        if isinstance(v, list):
            return [int(x) for x in v]
        if not isinstance(v, str):
            return v
        s = v.strip()
        if not s:
            return []
        if s.startswith("["):
            return [int(x) for x in json.loads(s)]
        return [int(e.strip()) for e in s.split(",") if e.strip()]

    @field_validator("REACTION_QUICK_EMOJIS", mode="after")
    @classmethod
    def _check_quick_size(cls, v):
        # The lightbox layout needs exactly 4 quick-react emojis. A miscount
        # degrades rather than crashing: keep the first 4, padding from
        # _DEFAULT_QUICK (skipping duplicates) so the bar is always full.
        if len(v) == 4:
            return v
        fixed = list(v[:4])
        for e in _DEFAULT_QUICK:
            if len(fixed) >= 4:
                break
            if e not in fixed:
                fixed.append(e)
        logger.warning(
            "REACTION_QUICK_EMOJIS must contain exactly 4 emojis (got %d: %r); "
            "using %r instead. Edit the .env file to silence this.",
            len(v), v, fixed,
        )
        return fixed

    # How long an in-call media path may stay dead (peer present, WS healthy, but
    # the RTCPeerConnection isn't connected) before the client ends the call.
    CALL_RECONNECT_GRACE_SECONDS: int = Field(default=45, ge=1, le=300)

    # Call-room lifetimes: collapse when both sockets are gone; close when one
    # side waits alone for a peer that never (re)joins (also bounds an unanswered ring).
    ROOM_EMPTY_COLLAPSE_SECONDS: int = Field(default=45, ge=5, le=600)
    ROOM_LONE_SECONDS: int = Field(default=90, ge=10, le=600)
    # Reap a WS we haven't heard a frame from in this long, so a half-open socket
    # can't read as online. Clients ping ~5s and self-drop at 12s, so the floor is
    # ≥12 (≥2 missed pings): a single lost heartbeat must never trigger a reap.
    WS_IDLE_REAP_SECONDS: int = Field(default=15, ge=12, le=120)
    # Lifetime of a stateless call-join token (the parent's Telegram link).
    CALL_TOKEN_TTL_SECONDS: int = Field(default=900, ge=60, le=86400)
    # Window for coalescing repeated Telegram reaction messages into a single "Nx" edit.
    REACTION_COALESCE_WINDOW_SECONDS: float = Field(default=60.0, ge=0, le=3600)
    CAP_MONITOR_INTERVAL_SECONDS: int = Field(default=3600, ge=30, le=86400)
    # Polling lag for socket reaping when a device is revoked via admin CLI.
    DEVICE_MAINTENANCE_INTERVAL_SECONDS: int = Field(default=20, ge=5, le=3600)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
