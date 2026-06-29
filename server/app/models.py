from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field


class Role(str, Enum):
    kiosk = "kiosk"
    parent = "parent"
    server = "server"


class MediaType(str, Enum):
    photo = "photo"
    video = "video"
    audio = "audio"


# Honor a declared content-type only if it matches the family; else coerce to a
# safe default so an upload can't be served as an executable type.
_ALLOWED_MIME: dict[MediaType, set[str]] = {
    MediaType.photo: {"image/jpeg", "image/png", "image/gif", "image/webp"},
    MediaType.video: {"video/mp4", "video/webm", "video/quicktime"},
    MediaType.audio: {
        "audio/mp4", "audio/mpeg", "audio/ogg", "audio/webm",
        "audio/wav", "audio/x-wav", "audio/aac",
    },
}
_DEFAULT_MIME: dict[MediaType, str] = {
    MediaType.photo: "image/jpeg",
    MediaType.video: "video/mp4",
    MediaType.audio: "audio/mp4",
}


def safe_mime(media_type: MediaType, declared: Optional[str]) -> str:
    base = (declared or "").split(";")[0].strip().lower()
    if base in _ALLOWED_MIME[media_type]:
        return base
    return _DEFAULT_MIME[media_type]


# Universal signaling envelope. `from` is reserved in Python.
class Envelope(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    type: str
    from_: Role = Field(alias="from")
    to: Role
    callId: Optional[str] = None
    payload: dict[str, Any] = Field(default_factory=dict)
