"""Small shared test helpers."""
import io


async def make_blob(store, data: bytes, mime: str) -> tuple[str, str]:
    """Persist an in-memory blob through the streaming write path and return
    (media_id, filename). The +1 makes the byte cap a no-op for these small,
    fully-in-memory test payloads.
    """
    media_id, filename, _ = await store.stream_save(io.BytesIO(data), mime, len(data) + 1)
    return media_id, filename
