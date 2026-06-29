import asyncio
import errno
import hashlib
import hmac
import logging
import mimetypes
import os
import secrets
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional

import aiosqlite

from .models import MediaType

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS media (
  id              TEXT PRIMARY KEY,
  media_type      TEXT NOT NULL,
  mime            TEXT NOT NULL,
  filename        TEXT NOT NULL,
  caption         TEXT,
  ts              INTEGER NOT NULL,
  tg_chat_id      INTEGER,
  tg_message_id   INTEGER,
  sender          TEXT,
  size_bytes      INTEGER NOT NULL DEFAULT 0,
  -- Client-generated idempotency key for kiosk upload retries; NULL elsewhere.
  client_id       TEXT
);
CREATE INDEX IF NOT EXISTS idx_media_ts ON media(ts DESC);

CREATE TABLE IF NOT EXISTS kv (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subscription (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  role        TEXT NOT NULL,
  endpoint    TEXT NOT NULL UNIQUE,
  p256dh      TEXT NOT NULL,
  auth        TEXT NOT NULL,
  ua          TEXT,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_push_role ON push_subscription(role);

CREATE TABLE IF NOT EXISTS media_seen (
  media_id    TEXT NOT NULL,
  role        TEXT NOT NULL,
  ts          INTEGER NOT NULL,
  PRIMARY KEY (media_id, role)
);
CREATE INDEX IF NOT EXISTS idx_media_seen_role ON media_seen(role);

-- One row per (media, role, emoji); role='' for unknown, mapped to None on read.
CREATE TABLE IF NOT EXISTS reaction (
  media_id    TEXT NOT NULL,
  role        TEXT NOT NULL DEFAULT '',
  emoji       TEXT NOT NULL,
  ts          INTEGER NOT NULL,
  PRIMARY KEY (media_id, role, emoji)
);
CREATE INDEX IF NOT EXISTS idx_reaction_media ON reaction(media_id, ts);

-- Per-device pairing; only sha256(secret) stored. Revoke = delete the row.
CREATE TABLE IF NOT EXISTS device (
  id           TEXT PRIMARY KEY,
  secret_hash  TEXT NOT NULL,
  role         TEXT NOT NULL,
  label        TEXT,
  created_at   INTEGER NOT NULL,
  last_seen_at INTEGER
);

-- Short-TTL codes exchanged for a device token; consumed (deleted) on first use.
CREATE TABLE IF NOT EXISTS pairing_code (
  code        TEXT PRIMARY KEY,
  role        TEXT NOT NULL,
  label       TEXT,
  expires_at  INTEGER NOT NULL
);
"""

CAP_KEY = "media_cap_bytes"
# Set once in _migrate() after a successful schema setup. Its presence marks the
# DB as initialized so sweep_orphan_files() can distinguish a legitimately empty
# media table (e.g. post-purge) from a missing/uninitialized DB.
SCHEMA_READY_KEY = "schema_ready"
DEFAULT_CAP_BYTES = 1024 * 1024 * 1024  # 1 GB
# Floor for the persisted cap; a cap of 0 or less would make enforce_cap() evict
# the entire library. set_cap_bytes() clamps to this.
MIN_CAP_BYTES = 1024 * 1024  # 1 MB

ROLES = ("parent", "kiosk")

# Max code points for a stored reaction emoji; generous for ZWJ/skin-tone sequences.
MAX_REACTION_EMOJI_LEN = 64

# Chunk size for streaming uploads to disk (see MediaStore.stream_save).
_STREAM_CHUNK = 64 * 1024


class UploadTooLarge(Exception):
    """Raised when an upload exceeds the byte limit; the API layer maps it to HTTP 413."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"upload exceeds {limit} bytes")


MIME_TO_EXT = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}


def ext_for_mime(mime: str) -> str:
    """Best-effort extension for a MIME type; falls back to stdlib mimetypes then 'bin'."""
    key = mime.lower()
    if key in MIME_TO_EXT:
        return MIME_TO_EXT[key]
    guessed = mimetypes.guess_extension(key)
    if guessed:
        return guessed.lstrip(".")
    return "bin"


def _scan_unreferenced(media_dir: Path, known: set[str]) -> list[Path]:
    """Blocking dir scan (run via asyncio.to_thread): on-disk files with no DB row."""
    orphans: list[Path] = []
    try:
        entries = list(os.scandir(media_dir))
    except OSError:
        return orphans
    for e in entries:
        try:
            if e.is_file() and e.name not in known:
                orphans.append(Path(e.path))
        except OSError:
            continue
    return orphans


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so a rename into it is durable after power loss.
    Best-effort: some platforms refuse to open a dir for fsync, so errors are swallowed."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _unlink_all(paths: list[Path]) -> int:
    n = 0
    for p in paths:
        try:
            p.unlink()
            n += 1
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("could not unlink orphan file %s", p)
    return n


def _unlink_temp_files(media_dir: Path) -> int:
    """Delete leftover temp files (*.tmp, including .incoming-*.tmp); never legitimate
    blobs, so safe to remove even on an empty DB. Blocking; run via asyncio.to_thread."""
    n = 0
    try:
        entries = list(os.scandir(media_dir))
    except OSError:
        return 0
    for e in entries:
        try:
            if e.is_file() and e.name.endswith(".tmp"):
                os.unlink(e.path)
                n += 1
        except OSError:
            continue
    return n


@dataclass(slots=True)
class MediaRow:
    id: str
    media_type: MediaType
    mime: str
    filename: str
    caption: Optional[str]
    ts: int
    tg_chat_id: Optional[int] = None
    tg_message_id: Optional[int] = None
    sender: Optional[str] = None
    size_bytes: int = 0

    @classmethod
    def from_row(cls, row: aiosqlite.Row) -> "MediaRow":
        return cls(
            id=row["id"],
            media_type=MediaType(row["media_type"]),
            mime=row["mime"],
            filename=row["filename"],
            caption=row["caption"],
            ts=row["ts"],
            tg_chat_id=row["tg_chat_id"],
            tg_message_id=row["tg_message_id"],
            sender=row["sender"],
            size_bytes=row["size_bytes"],
        )


def media_summary(
    row: MediaRow, base_url: str,
    seen_roles: Optional[set[str]] = None,
    reactions: Optional[list[dict]] = None,
) -> dict:
    """Wire shape for a media item; shared by the REST gallery and the media.new WS broadcast."""
    seen_roles = seen_roles or set()
    return {
        "mediaId": row.id,
        "mediaType": row.media_type.value,
        "mime": row.mime,
        "url": f"{base_url}/media/{row.id}",
        "caption": row.caption,
        "ts": row.ts,
        "reactions": reactions or [],
        "sender": row.sender,
        "seenByKiosk": "kiosk" in seen_roles,
        "seenByParent": "parent" in seen_roles,
    }


PAIRING_CODE_TTL_SECONDS = 15 * 60  # 15 minutes


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@dataclass(slots=True)
class Device:
    """Authenticated device; only sha256(secret) is stored, never the secret itself."""
    id: str
    role: str
    label: Optional[str] = None


class MediaStore:
    def __init__(self, db_path: Path, media_dir: Path) -> None:
        self.db_path = db_path
        self.media_dir = media_dir
        # Single connection; the write lock guards multi-statement transactions.
        # Reads run on the same connection and need no lock.
        self._conn: Optional[aiosqlite.Connection] = None
        self._write_lock = asyncio.Lock()

    async def init(self) -> None:
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        """ALTER existing tables for columns/indexes that SCHEMA (CREATE IF NOT
        EXISTS) won't add to a pre-existing table."""
        async with self._conn.execute("PRAGMA table_info(media)") as cur:
            cols = {r["name"] for r in await cur.fetchall()}
        if "client_id" not in cols:
            await self._conn.execute("ALTER TABLE media ADD COLUMN client_id TEXT")
        await self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_media_client_id "
            "ON media(client_id) WHERE client_id IS NOT NULL"
        )
        # Dedup guard for redelivered Telegram updates: a partial UNIQUE index on
        # (tg_chat_id, tg_message_id). Telegram ids are only meaningful when both
        # are set, hence the WHERE clause. Create it only when no existing
        # duplicates would make CREATE UNIQUE INDEX fail; the telegram_bot
        # pre-check is the primary defense, so skipping the index on a dirty DB
        # is safe (and logged) rather than fatal.
        async with self._conn.execute(
            "SELECT COUNT(*) AS dupes FROM ("
            "  SELECT 1 FROM media"
            "  WHERE tg_chat_id IS NOT NULL AND tg_message_id IS NOT NULL"
            "  GROUP BY tg_chat_id, tg_message_id HAVING COUNT(*) > 1"
            ")"
        ) as cur:
            dupes = (await cur.fetchone())["dupes"]
        if dupes:
            log.warning(
                "skipping idx_media_tg_message: %d duplicate (tg_chat_id, "
                "tg_message_id) group(s) already exist", dupes,
            )
        else:
            await self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_media_tg_message "
                "ON media(tg_chat_id, tg_message_id) "
                "WHERE tg_chat_id IS NOT NULL AND tg_message_id IS NOT NULL"
            )
        # Init sentinel: marks the DB as fully set up. Committed by init()'s
        # commit(). sweep_orphan_files() keys off this to run the blob scan even
        # when the media table is empty (post-purge), skipping only when unset.
        await self._conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, '1') ON CONFLICT(k) DO NOTHING",
            (SCHEMA_READY_KEY,),
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "MediaStore not initialized"
        return self._conn

    @asynccontextmanager
    async def _transaction(self):
        async with self._write_lock:
            try:
                yield self._conn
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                raise

    def path_for(self, filename: str) -> Path:
        return self.media_dir / filename

    @staticmethod
    def _stream_to_tmp(src: BinaryIO, tmp: Path, target: Path, limit: int) -> int:
        """Copy `src` to a `.tmp` sibling in bounded chunks, enforcing `limit` as
        we go, then atomically rename into `target`. Returns bytes written (0 →
        the body was empty; nothing is left on disk). Raises UploadTooLarge —
        after removing the partial tmp — if `src` exceeds `limit`. Blocking; run
        via asyncio.to_thread."""
        try:
            src.seek(0)  # multipart leaves the spool at EOF after parsing
        except (OSError, ValueError):
            pass
        total = 0
        try:
            with open(tmp, "wb") as out:
                while True:
                    chunk = src.read(_STREAM_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise UploadTooLarge(limit)
                    out.write(chunk)
                if total > 0:
                    # fsync data to disk before the rename so a crash can't leave a
                    # committed media row pointing at a truncated blob.
                    out.flush()
                    os.fsync(out.fileno())
            if total == 0:
                tmp.unlink(missing_ok=True)
                return 0
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        # fsync the dir so the rename (directory entry) itself is durable.
        _fsync_dir(target.parent)
        return total

    async def stream_save(
        self, src: BinaryIO, mime: str, limit: int,
    ) -> tuple[str, str, int]:
        """Stream an uploaded blob (any binary file-like, e.g. UploadFile.file)
        to disk in bounded chunks, enforcing `limit` without ever holding the
        whole body in memory. Returns (media_id, filename, size_bytes); size 0
        means the body was empty and nothing was persisted. Raises UploadTooLarge
        if the body exceeds `limit`, leaving no partial file behind."""
        media_id = uuid.uuid4().hex
        filename = f"{media_id}.{ext_for_mime(mime)}"
        target = self.path_for(filename)
        tmp = target.with_name(target.name + ".tmp")
        size = await asyncio.to_thread(self._stream_to_tmp, src, tmp, target, limit)
        return media_id, filename, size

    @staticmethod
    def _adopt(src_path: Path, target: Path, limit: int) -> int:
        """Atomically rename an already-written file from `src_path` into `target`
        (same filesystem). Returns the size; raises UploadTooLarge if it exceeds
        `limit`; returns 0 for an empty file. On the reject/empty branches the file
        is left at `src_path`. Blocking; run via asyncio.to_thread."""
        size = src_path.stat().st_size
        if size > limit:
            raise UploadTooLarge(limit)
        if size == 0:
            return 0
        # fsync the source data to disk before the rename so a crash can't keep the
        # committed row while the blob is truncated.
        fd = os.open(src_path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.replace(src_path, target)
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise
            # src is on a different filesystem than the media dir, so a rename
            # can't move it atomically. Copy into the target fs under a temp
            # name, fsync the copy, then rename within that fs (atomic) and make
            # the directory entry durable before dropping the source.
            staging = target.with_name(target.name + ".xdev.tmp")
            try:
                shutil.copy2(src_path, staging)
                fd = os.open(staging, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
                os.replace(staging, target)
            except BaseException:
                try:
                    staging.unlink()
                except OSError:
                    pass
                raise
            # fsync the dir so the rename (directory entry) itself is durable
            # before we remove the source.
            _fsync_dir(target.parent)
            os.unlink(src_path)
            return size
        # fsync the dir so the rename (directory entry) itself is durable.
        _fsync_dir(target.parent)
        return size

    async def adopt_file(self, src_path: Path, mime: str, limit: int) -> tuple[str, str, int]:
        """Adopt an already-on-disk file into the media dir under a fresh media id
        via a single rename. The source must be on the media-dir filesystem for the
        move to be atomic. Returns (media_id, filename, size); size 0 means the file
        was empty and nothing was moved. Raises UploadTooLarge (source left in place)
        if it exceeds `limit`. On-disk counterpart to stream_save."""
        media_id = uuid.uuid4().hex
        filename = f"{media_id}.{ext_for_mime(mime)}"
        target = self.path_for(filename)
        size = await asyncio.to_thread(self._adopt, src_path, target, limit)
        return media_id, filename, size

    async def remove_blob(self, filename: str) -> None:
        """Discard an on-disk blob that has no DB row (e.g. the loser of a client_id dedupe race)."""
        await asyncio.to_thread(_unlink_all, [self.path_for(filename)])

    async def record(
        self,
        media_id: str,
        media_type: MediaType,
        mime: str,
        filename: str,
        caption: Optional[str],
        ts: Optional[int] = None,
        sender: Optional[str] = None,
        size_bytes: Optional[int] = None,
        client_id: Optional[str] = None,
    ) -> MediaRow:
        ts = ts or int(time.time())
        if size_bytes is None:
            try:
                size_bytes = await asyncio.to_thread(
                    lambda: self.path_for(filename).stat().st_size
                )
            except OSError:
                size_bytes = 0
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO media (id, media_type, mime, filename, caption, ts, sender, size_bytes, client_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (media_id, media_type.value, mime, filename, caption, ts, sender, size_bytes, client_id),
            )
            if sender in ROLES:
                await conn.execute(
                    "INSERT OR IGNORE INTO media_seen (media_id, role, ts) VALUES (?, ?, ?)",
                    (media_id, sender, ts),
                )
        # Enforce cap immediately on insert; protect_id prevents evicting the just-inserted row.
        await self.enforce_cap(protect_id=media_id)
        return MediaRow(
            id=media_id,
            media_type=media_type,
            mime=mime,
            filename=filename,
            caption=caption,
            ts=ts,
            sender=sender,
            size_bytes=size_bytes,
        )

    async def mark_seen(self, media_id: str, role: str) -> bool:
        """Returns True iff the seen row was newly inserted; no-op for unknown media."""
        if role not in ROLES:
            return False
        # Existence check folded into the insert so a concurrent delete can't leave
        # an orphan media_seen row.
        async with self._transaction() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO media_seen (media_id, role, ts) "
                "SELECT ?, ?, ? WHERE EXISTS (SELECT 1 FROM media WHERE id = ?)",
                (media_id, role, int(time.time()), media_id),
            )
            changed = cur.rowcount > 0
        return changed

    async def seen_map(self, media_ids: list[str]) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {mid: set() for mid in media_ids}
        if not media_ids:
            return out
        placeholders = ",".join("?" * len(media_ids))
        sql = f"SELECT media_id, role FROM media_seen WHERE media_id IN ({placeholders})"
        async with self.conn.execute(sql, tuple(media_ids)) as cur:
            async for row in cur:
                out.setdefault(row["media_id"], set()).add(row["role"])
        return out

    async def seen_roles(self, media_id: str) -> set[str]:
        async with self.conn.execute(
            "SELECT role FROM media_seen WHERE media_id = ?", (media_id,),
        ) as cur:
            rows = await cur.fetchall()
        return {r["role"] for r in rows}

    async def _delete_rows(self, ids: tuple[str, ...]) -> None:
        if not ids:
            return
        placeholders = ",".join("?" * len(ids))
        async with self._transaction() as conn:
            await conn.execute(f"DELETE FROM media WHERE id IN ({placeholders})", ids)
            await conn.execute(f"DELETE FROM media_seen WHERE media_id IN ({placeholders})", ids)
            await conn.execute(f"DELETE FROM reaction WHERE media_id IN ({placeholders})", ids)

    async def delete(self, media_id: str) -> bool:
        row = await self.get(media_id)
        if row is None:
            return False
        # Row first, blob second: a crash in between leaves an orphan file
        # (swept at startup), never a row pointing at a missing blob.
        await self._delete_rows((media_id,))
        _unlink_all([self.path_for(row.filename)])
        return True

    async def total_bytes(self) -> int:
        async with self.conn.execute(
            "SELECT COALESCE(SUM(size_bytes), 0) AS total FROM media"
        ) as cur:
            row = await cur.fetchone()
        return int(row["total"]) if row else 0

    async def evict_oldest_until(
        self, target_bytes: int, protect_id: Optional[str] = None,
    ) -> int:
        """Evict oldest rows until total_bytes <= target_bytes; protect_id is never evicted.

        The read and cursor walk run outside _write_lock (only _delete_rows takes
        it), so a concurrent write can over/undershoot the cap by one item; the next
        enforce_cap() corrects it."""
        total = await self.total_bytes()
        if total <= target_bytes:
            return 0
        to_remove: list[tuple[str, str]] = []  # (id, filename)
        async with self.conn.execute(
            "SELECT id, filename, size_bytes FROM media ORDER BY ts ASC"
        ) as cur:
            async for r in cur:
                if total <= target_bytes:
                    break
                if protect_id is not None and r["id"] == protect_id:
                    continue
                to_remove.append((r["id"], r["filename"]))
                total -= int(r["size_bytes"] or 0)
        if not to_remove:
            return 0
        # Rows first, blobs second: a crash in between leaves orphan files
        # (swept at startup), never rows pointing at missing blobs.
        await self._delete_rows(tuple(_id for _id, _ in to_remove))
        await asyncio.to_thread(
            _unlink_all, [self.path_for(fn) for _, fn in to_remove]
        )
        return len(to_remove)

    async def enforce_cap(self, protect_id: Optional[str] = None) -> int:
        """The single eviction entrypoint: evict oldest rows until total bytes fit the
        cap. Called on every insert (record) and by the safety-net loop (main.py)."""
        cap = await self.get_cap_bytes()
        return await self.evict_oldest_until(cap, protect_id=protect_id)

    async def sweep_orphan_files(self) -> int:
        """Startup cleanup: delete on-disk blobs with no DB row. Runs at startup
        only, when nothing is in flight.

        The full-blob sweep runs whenever the init sentinel (SCHEMA_READY_KEY) is
        present, regardless of media row count, so a legitimately empty table
        (e.g. post-purge) still has its orphan blobs removed. It is skipped only
        when the DB is uninitialized (sentinel absent), so a missing/empty DB
        can't mistake an intact media dir for all-orphans. Temp files (*.tmp) are
        swept unconditionally."""
        removed = await asyncio.to_thread(_unlink_temp_files, self.media_dir)
        if await self.get_kv(SCHEMA_READY_KEY):
            async with self.conn.execute("SELECT filename FROM media") as cur:
                rows = await cur.fetchall()
            known = {r["filename"] for r in rows}
            orphans = await asyncio.to_thread(_scan_unreferenced, self.media_dir, known)
            removed += await asyncio.to_thread(_unlink_all, orphans)
        if removed:
            log.info("sweep_orphan_files: removed %d orphaned file(s) at startup", removed)
        return removed

    async def get_cap_bytes(self) -> int:
        v = await self.get_kv(CAP_KEY)
        try:
            return int(v) if v else DEFAULT_CAP_BYTES
        except ValueError:
            return DEFAULT_CAP_BYTES

    async def set_cap_bytes(self, n: int) -> None:
        # Clamp to MIN_CAP_BYTES so a 0/negative cap can't wipe the library.
        await self.set_kv(CAP_KEY, str(max(int(n), MIN_CAP_BYTES)))

    async def get(self, media_id: str) -> Optional[MediaRow]:
        async with self.conn.execute(
            "SELECT * FROM media WHERE id = ?", (media_id,)
        ) as cur:
            row = await cur.fetchone()
        return MediaRow.from_row(row) if row else None

    async def get_by_client_id(self, client_id: str) -> Optional[MediaRow]:
        """Look up an upload by its client-generated idempotency key."""
        async with self.conn.execute(
            "SELECT * FROM media WHERE client_id = ?", (client_id,)
        ) as cur:
            row = await cur.fetchone()
        return MediaRow.from_row(row) if row else None

    async def latest(self) -> Optional[MediaRow]:
        async with self.conn.execute(
            "SELECT * FROM media ORDER BY ts DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        return MediaRow.from_row(row) if row else None

    async def recent(self, limit: int | None = None) -> list[MediaRow]:
        """Newest-first. limit=None returns the whole library (bounded by the byte cap)."""
        if limit is None:
            sql, params = "SELECT * FROM media ORDER BY ts DESC", ()
        else:
            sql, params = "SELECT * FROM media ORDER BY ts DESC LIMIT ?", (limit,)
        async with self.conn.execute(sql, params) as cur:
            rows = await cur.fetchall()
        return [MediaRow.from_row(r) for r in rows]

    async def oldest(self, limit: int) -> list[MediaRow]:
        async with self.conn.execute(
            "SELECT * FROM media ORDER BY ts ASC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [MediaRow.from_row(r) for r in rows]

    async def all_media_ids(self) -> list[str]:
        async with self.conn.execute("SELECT id FROM media") as cur:
            return [r["id"] for r in await cur.fetchall()]

    async def delete_many(self, media_ids: list[str]) -> int:
        """Bulk-delete rows then blobs; returns count removed. Rows first so a crash
        leaves orphan files (swept at startup), never rows pointing at missing blobs."""
        if not media_ids:
            return 0
        placeholders = ",".join("?" * len(media_ids))
        async with self.conn.execute(
            f"SELECT id, filename FROM media WHERE id IN ({placeholders})",
            tuple(media_ids),
        ) as cur:
            rows = await cur.fetchall()
        if not rows:
            return 0
        await self._delete_rows(tuple(r["id"] for r in rows))
        await asyncio.to_thread(
            _unlink_all, [self.path_for(r["filename"]) for r in rows]
        )
        return len(rows)

    async def get_kv(self, key: str) -> Optional[str]:
        async with self.conn.execute("SELECT v FROM kv WHERE k = ?", (key,)) as cur:
            row = await cur.fetchone()
        return row["v"] if row else None

    async def upsert_push_subscription(
        self, role: str, endpoint: str, p256dh: str, auth: str, ua: Optional[str] = None,
    ) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO push_subscription (role, endpoint, p256dh, auth, ua, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(endpoint) DO UPDATE SET "
                "  role = excluded.role, p256dh = excluded.p256dh, auth = excluded.auth, ua = excluded.ua",
                (role, endpoint, p256dh, auth, ua, int(time.time())),
            )

    async def delete_push_subscription(self, endpoint: str, role: Optional[str] = None) -> None:
        # role=None deletes by endpoint alone (dead-endpoint pruning); a role scopes
        # the delete so one role can't drop another's subscription.
        async with self._transaction() as conn:
            if role is None:
                await conn.execute(
                    "DELETE FROM push_subscription WHERE endpoint = ?", (endpoint,),
                )
            else:
                await conn.execute(
                    "DELETE FROM push_subscription WHERE endpoint = ? AND role = ?",
                    (endpoint, role),
                )

    async def list_push_subscriptions(self, role: Optional[str] = None) -> list[dict]:
        if role is None:
            sql = "SELECT role, endpoint, p256dh, auth FROM push_subscription"
            args: tuple = ()
        else:
            sql = "SELECT role, endpoint, p256dh, auth FROM push_subscription WHERE role = ?"
            args = (role,)
        async with self.conn.execute(sql, args) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def set_kv(self, key: str, value: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO kv (k, v) VALUES (?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                (key, value),
            )

    async def get_by_tg_message(self, chat_id: int, message_id: int) -> Optional[MediaRow]:
        async with self.conn.execute(
            "SELECT * FROM media WHERE tg_chat_id = ? AND tg_message_id = ?",
            (chat_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        return MediaRow.from_row(row) if row else None

    async def add_reaction_with_role(
        self, media_id: str, emoji: str, role: Optional[str],
        ts: Optional[int] = None,
    ) -> bool:
        """Idempotently add (emoji, role); returns True iff newly inserted."""
        ts = ts or int(time.time())
        if not emoji or len(emoji) > MAX_REACTION_EMOJI_LEN:
            return False
        # Existence check folded into the insert so a concurrent delete can't leave
        # an orphan reaction row.
        async with self._transaction() as conn:
            cur = await conn.execute(
                "INSERT OR IGNORE INTO reaction (media_id, role, emoji, ts) "
                "SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM media WHERE id = ?)",
                (media_id, role or "", emoji, ts, media_id),
            )
            changed = cur.rowcount > 0
        return changed

    async def remove_reaction(
        self, media_id: str, emoji: str, role: Optional[str],
    ) -> bool:
        """Returns True iff a reaction row was deleted."""
        async with self._transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM reaction WHERE media_id = ? AND role = ? AND emoji = ?",
                (media_id, role or "", emoji),
            )
            changed = cur.rowcount > 0
        return changed

    async def list_reactions(self, media_id: str) -> list[dict]:
        """Returns [{"emoji": ..., "role": ...}, ...] oldest-first; empty role stored as '' maps to None."""
        async with self.conn.execute(
            "SELECT role, emoji FROM reaction WHERE media_id = ? ORDER BY ts ASC, rowid ASC",
            (media_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [{"emoji": r["emoji"], "role": (r["role"] or None)} for r in rows]

    async def reactions_map(self, media_ids: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {mid: [] for mid in media_ids}
        if not media_ids:
            return out
        placeholders = ",".join("?" * len(media_ids))
        sql = (
            f"SELECT media_id, role, emoji FROM reaction "
            f"WHERE media_id IN ({placeholders}) ORDER BY ts ASC, rowid ASC"
        )
        async with self.conn.execute(sql, tuple(media_ids)) as cur:
            async for row in cur:
                out.setdefault(row["media_id"], []).append(
                    {"emoji": row["emoji"], "role": (row["role"] or None)}
                )
        return out

    async def set_tg_message(self, media_id: str, chat_id: int, message_id: int) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE media SET tg_chat_id = ?, tg_message_id = ? WHERE id = ?",
                (chat_id, message_id, media_id),
            )

    # ---------------- devices (per-device pairing) ----------------

    async def create_device(self, role: str, label: Optional[str] = None) -> tuple[str, str]:
        """Create a paired device; returns (device_id, full_token) — token returned once, only hash stored."""
        if role not in ROLES:
            raise ValueError(role)
        device_id = uuid.uuid4().hex
        secret = secrets.token_urlsafe(32)
        async with self._transaction() as conn:
            await conn.execute(
                "INSERT INTO device (id, secret_hash, role, label, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (device_id, _hash_secret(secret), role, label, int(time.time())),
            )
        return device_id, f"{device_id}.{secret}"

    async def verify_device(self, token: Optional[str]) -> Optional[Device]:
        """Return Device for a valid token, else None."""
        if not token or "." not in token:
            return None
        device_id, secret = token.split(".", 1)
        async with self.conn.execute(
            "SELECT id, secret_hash, role, label FROM device WHERE id = ?", (device_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            return None
        if not hmac.compare_digest(_hash_secret(secret), row["secret_hash"]):
            return None
        return Device(id=row["id"], role=row["role"], label=row["label"])

    async def device_exists(self, device_id: str) -> bool:
        async with self.conn.execute(
            "SELECT 1 FROM device WHERE id = ? LIMIT 1", (device_id,)
        ) as cur:
            return await cur.fetchone() is not None

    async def touch_device(self, device_id: str) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE device SET last_seen_at = ? WHERE id = ?",
                (int(time.time()), device_id),
            )

    async def list_devices(self) -> list[dict]:
        async with self.conn.execute(
            "SELECT id, role, label, created_at, last_seen_at FROM device ORDER BY created_at"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def revoke_device(self, device_id: str) -> bool:
        async with self._transaction() as conn:
            cur = await conn.execute("DELETE FROM device WHERE id = ?", (device_id,))
            changed = cur.rowcount > 0
        return changed

    async def count_devices(self, role: Optional[str] = None) -> int:
        if role is None:
            sql, args = "SELECT COUNT(*) AS n FROM device", ()
        else:
            sql, args = "SELECT COUNT(*) AS n FROM device WHERE role = ?", (role,)
        async with self.conn.execute(sql, args) as cur:
            row = await cur.fetchone()
        return int(row["n"]) if row else 0

    # ---------------- pairing codes ----------------

    async def create_pairing_code(
        self, role: str, label: Optional[str] = None,
        ttl_seconds: int = PAIRING_CODE_TTL_SECONDS,
    ) -> str:
        if role not in ROLES:
            raise ValueError(role)
        code = secrets.token_urlsafe(16)
        now = int(time.time())
        async with self._transaction() as conn:
            # Lazy GC: prune expired codes on mint.
            await conn.execute("DELETE FROM pairing_code WHERE expires_at < ?", (now,))
            await conn.execute(
                "INSERT INTO pairing_code (code, role, label, expires_at) VALUES (?, ?, ?, ?)",
                (code, role, label, now + ttl_seconds),
            )
        return code

    async def consume_pairing_code(self, code: str) -> Optional[tuple[str, Optional[str]]]:
        """Validate and single-use-consume a pairing code; returns (role, label) or None."""
        now = int(time.time())
        async with self._transaction() as conn:
            async with conn.execute(
                "SELECT role, label, expires_at FROM pairing_code WHERE code = ?", (code,)
            ) as cur:
                row = await cur.fetchone()
            if row is None:
                return None
            await conn.execute("DELETE FROM pairing_code WHERE code = ?", (code,))
        if int(row["expires_at"]) < now:
            return None
        return (row["role"], row["label"])
