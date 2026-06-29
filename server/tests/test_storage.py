"""Storage-layer tests: reactions idempotency/concurrency, single-pass
eviction, init idempotency, and the mime fallback.
"""
import asyncio
import io

import pytest

from app.models import MediaType
from app.storage import MIN_CAP_BYTES, MediaStore, UploadTooLarge, ext_for_mime

from tests._helpers import make_blob


async def _add_media(store: MediaStore, data: bytes = b"x", mime="image/jpeg",
                     mt=MediaType.photo, sender=None):
    media_id, filename = await make_blob(store,data, mime)
    return await store.record(media_id, mt, mime, filename, caption=None, sender=sender)


# ---------------- mime fallback ----------------

def test_ext_for_mime_known():
    assert ext_for_mime("image/jpeg") == "jpg"
    assert ext_for_mime("video/mp4") == "mp4"


def test_ext_for_mime_fallback_uses_mimetypes_not_bin():
    # An audio variant not in MIME_TO_EXT should resolve via the stdlib
    # registry rather than collapsing to .bin.
    assert ext_for_mime("audio/aac") == "aac"


def test_ext_for_mime_unknown_is_bin():
    assert ext_for_mime("application/x-totally-made-up") == "bin"


# ---------------- reactions: idempotency + concurrency ----------------

async def test_reaction_idempotent(store):
    row = await _add_media(store)
    assert await store.add_reaction_with_role(row.id, "❤️", "parent") is True
    # Same (emoji, role) again → no-op.
    assert await store.add_reaction_with_role(row.id, "❤️", "parent") is False
    reactions = await store.list_reactions(row.id)
    assert reactions == [{"emoji": "❤️", "role": "parent"}]


async def test_reaction_same_emoji_different_roles(store):
    row = await _add_media(store)
    await store.add_reaction_with_role(row.id, "❤️", "parent")
    await store.add_reaction_with_role(row.id, "❤️", "kiosk")
    reactions = await store.list_reactions(row.id)
    pairs = {(r["emoji"], r["role"]) for r in reactions}
    assert pairs == {("❤️", "parent"), ("❤️", "kiosk")}


async def test_reaction_missing_media_returns_false(store):
    assert await store.add_reaction_with_role("nope", "❤️", "parent") is False


async def test_reaction_rejects_overlong_emoji(store):
    row = await _add_media(store)
    # An arbitrary unbounded "emoji" must not be persisted via any path.
    assert await store.add_reaction_with_role(row.id, "x" * 100, "parent") is False
    assert await store.list_reactions(row.id) == []


async def test_reaction_concurrent_no_lost_writes(store):
    """The normalized table + INSERT OR IGNORE keeps concurrent taps safe: 50
    concurrent taps of the same (emoji, role) collapse to exactly one row, and
    distinct emojis all land."""
    row = await _add_media(store)
    emojis = ["❤️", "🤩", "🤣", "👍"]
    tasks = []
    for _ in range(50):
        for e in emojis:
            tasks.append(store.add_reaction_with_role(row.id, e, "parent"))
    results = await asyncio.gather(*tasks)
    # Exactly one True per distinct emoji.
    assert sum(1 for r in results if r) == len(emojis)
    reactions = await store.list_reactions(row.id)
    assert {r["emoji"] for r in reactions} == set(emojis)
    assert len(reactions) == len(emojis)


# ---------------- single-pass eviction ----------------

async def test_eviction_single_pass(store):
    # Five 100-byte items, oldest first.
    rows = []
    for i in range(5):
        r = await _add_media(store, data=b"a" * 100, sender=None)
        # Force distinct, increasing timestamps so ORDER BY ts is deterministic.
        await store.conn.execute("UPDATE media SET ts = ? WHERE id = ?", (1000 + i, r.id))
        await store.conn.commit()
        rows.append(r)
    assert await store.total_bytes() == 500
    # Cap at 250 bytes → must drop the 3 oldest, leaving 2 (200 bytes).
    removed = await store.evict_oldest_until(250)
    assert removed == 3
    assert await store.total_bytes() == 200
    remaining = {r.id for r in await store.recent(50)}
    assert remaining == {rows[3].id, rows[4].id}


async def test_eviction_noop_when_under_cap(store):
    await _add_media(store, data=b"a" * 10)
    assert await store.evict_oldest_until(1_000_000) == 0


async def test_eviction_removes_files(store):
    r = await _add_media(store, data=b"a" * 100)
    path = store.path_for(r.filename)
    assert path.exists()
    await store.evict_oldest_until(0)
    assert not path.exists()


async def test_eviction_streams_and_stops_early(store):
    # 20 items; evicting to a small target must drop exactly the oldest N and
    # keep the newest, regardless of the streaming/early-stop logic.
    rows = []
    for i in range(20):
        r = await _add_media(store, data=b"a" * 100)
        await store.conn.execute("UPDATE media SET ts = ? WHERE id = ?", (1000 + i, r.id))
        await store.conn.commit()
        rows.append(r)
    removed = await store.evict_oldest_until(300)  # keep the newest 3 (300 bytes)
    assert removed == 17
    surviving = {r.id for r in await store.recent(50)}
    assert surviving == {rows[17].id, rows[18].id, rows[19].id}
    assert await store.total_bytes() == 300


async def test_set_cap_bytes_floors_at_min(store):
    # A destructive cap (0 or negative) would make enforce_cap() evict the whole
    # library, so set_cap_bytes must clamp it up to MIN_CAP_BYTES on persist.
    await store.set_cap_bytes(0)
    assert await store.get_cap_bytes() == MIN_CAP_BYTES
    await store.set_cap_bytes(-1)
    assert await store.get_cap_bytes() == MIN_CAP_BYTES


async def test_record_enforces_cap_on_insert(store):
    # set_cap_bytes floors at MIN_CAP_BYTES (a destructive sub-1 MB cap can't be
    # persisted), so exercise insert-time enforcement at the floor with blobs
    # that overflow it.
    await store.set_cap_bytes(MIN_CAP_BYTES)
    blob = 256 * 1024  # 256 KiB; six of them = 1.5 MiB > the 1 MiB cap
    for _ in range(6):
        await _add_media(store, data=b"a" * blob)
    # Insert-time enforcement keeps us at/under the cap without the monitor.
    assert await store.total_bytes() <= MIN_CAP_BYTES


async def test_record_never_evicts_the_just_inserted_row(store):
    # Cap smaller than a single blob: the upload must still survive its own
    # insert (we never delete the row we just acknowledged + are about to
    # broadcast), even though that leaves us over cap. The cap floors at
    # MIN_CAP_BYTES, so use a blob larger than that floor.
    await store.set_cap_bytes(MIN_CAP_BYTES)
    r = await _add_media(store, data=b"a" * (2 * MIN_CAP_BYTES))
    assert await store.get(r.id) is not None
    assert store.path_for(r.filename).exists()


async def test_evict_respects_protect_id(store):
    rows = []
    for i in range(3):
        r = await _add_media(store, data=b"a" * 100)
        await store.conn.execute("UPDATE media SET ts = ? WHERE id = ?", (1000 + i, r.id))
        await store.conn.commit()
        rows.append(r)
    # Evict down to 100 but protect the OLDEST — normally first to go.
    removed = await store.evict_oldest_until(100, protect_id=rows[0].id)
    assert removed == 2
    assert await store.get(rows[0].id) is not None        # protected survives
    assert await store.get(rows[1].id) is None
    assert await store.get(rows[2].id) is None
    assert await store.total_bytes() == 100


async def test_record_uses_passed_size_without_stat(store):
    # When the caller supplies size_bytes, record trusts it and never stat()s —
    # prove it by passing a value that differs from the file on disk.
    media_id, filename = await make_blob(store,b"abc", "image/jpeg")
    row = await store.record(
        media_id, MediaType.photo, "image/jpeg", filename, caption=None,
        size_bytes=999,
    )
    assert row.size_bytes == 999
    assert await store.total_bytes() == 999


async def test_record_derives_size_when_omitted(store):
    # With no size_bytes, record derives it from the file.
    media_id, filename = await make_blob(store,b"a" * 42, "image/jpeg")
    row = await store.record(
        media_id, MediaType.photo, "image/jpeg", filename, caption=None,
    )
    assert row.size_bytes == 42


# ---------------- init idempotency ----------------

async def test_init_is_idempotent(settings):
    # Closing and re-initializing over an existing DB must not error or
    # duplicate — init() runs the idempotent CREATE TABLE IF NOT EXISTS schema.
    s1 = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await s1.init()
    row = await _add_media(s1)
    await s1.add_reaction_with_role(row.id, "❤️", "parent")
    await s1.close()

    s2 = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await s2.init()  # must not raise
    reactions = await s2.list_reactions(row.id)
    assert reactions == [{"emoji": "❤️", "role": "parent"}]
    await s2.close()


async def test_init_tolerates_extra_media_column(settings):
    # An existing deployment's `media` table can carry a NOT NULL `reactions`
    # column the current schema doesn't declare; record() (relies on its DEFAULT)
    # and from_row() (ignores it) must still work against such a table.
    import sqlite3
    conn = sqlite3.connect(settings.DB_PATH)
    conn.executescript(
        "CREATE TABLE media ("
        " id TEXT PRIMARY KEY, media_type TEXT NOT NULL, mime TEXT NOT NULL,"
        " filename TEXT NOT NULL, caption TEXT, ts INTEGER NOT NULL,"
        " reactions TEXT NOT NULL DEFAULT '[]',"
        " tg_chat_id INTEGER, tg_message_id INTEGER, sender TEXT,"
        " size_bytes INTEGER NOT NULL DEFAULT 0);"
        "CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);"
    )
    conn.execute(
        "INSERT INTO media (id, media_type, mime, filename, ts, reactions) "
        "VALUES ('old1', 'photo', 'image/jpeg', 'old1.jpg', 1000, '[]')"
    )
    conn.commit()
    conn.close()

    store = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await store.init()                       # must not raise on the extra column
    old = await store.get("old1")            # from_row ignores `reactions`
    assert old is not None and old.sender is None
    new = await _add_media(store)            # record() omits reactions; its DEFAULT fills it
    assert await store.get(new.id) is not None
    assert {r.id for r in await store.recent(50)} == {"old1", new.id}
    await store.close()


# ---------------- write-lock serializes across methods ----------------

async def test_concurrent_mixed_writes_are_consistent(store):
    """Hammer the shared connection with interleaved record/mark_seen/reaction
    across many media at once. The write lock must serialize each commit unit
    without losing writes or deadlocking (a deadlock would hang this test)."""
    async def one(i: int) -> str:
        mid, fn = await make_blob(store,f"data-{i}".encode(), "image/jpeg")
        await store.record(
            mid, MediaType.photo, "image/jpeg", fn, caption=None, sender="parent",
        )
        await store.mark_seen(mid, "kiosk")
        await store.add_reaction_with_role(mid, "❤️", "kiosk")
        return mid

    ids = await asyncio.gather(*[one(i) for i in range(25)])

    assert len(set(ids)) == 25
    assert len(await store.recent(limit=100)) == 25
    for mid in ids:
        # sender 'parent' auto-seen at record() + explicit 'kiosk' mark_seen.
        assert await store.seen_roles(mid) == {"parent", "kiosk"}
        assert await store.list_reactions(mid) == [{"emoji": "❤️", "role": "kiosk"}]


async def test_atomic_write_leaves_no_tmp_file(store):
    # Atomicity of the streaming write path (stream_save -> _stream_to_tmp): the
    # bytes land verbatim and the sibling .tmp used for the atomic rename is gone.
    mid, fn, _ = await store.stream_save(io.BytesIO(b"\xff\xd8payload"), "image/jpeg", limit=1024)
    target = store.path_for(fn)
    assert target.read_bytes() == b"\xff\xd8payload"
    assert not target.with_name(target.name + ".tmp").exists()


# ---------------- streaming upload to disk ----------------

async def test_stream_save_roundtrip(store):
    # The whole body lands on disk verbatim without being buffered in memory.
    payload = b"\xff\xd8streamed-bytes"
    media_id, filename, size = await store.stream_save(
        io.BytesIO(payload), "image/jpeg", limit=1024,
    )
    assert size == len(payload)
    assert filename.endswith(".jpg")
    assert store.path_for(filename).read_bytes() == payload


async def test_stream_save_rejects_oversize_and_leaves_no_file(store):
    # Overflow must abort cleanly: no partial blob, no lingering .tmp — that's
    # what makes a crashed/aborted upload safe to sweep rather than serve.
    before = {p.name for p in store.media_dir.iterdir()}
    with pytest.raises(UploadTooLarge):
        await store.stream_save(io.BytesIO(b"x" * 50), "image/jpeg", limit=10)
    assert {p.name for p in store.media_dir.iterdir()} == before


async def test_stream_save_empty_persists_nothing(store):
    _, filename, size = await store.stream_save(io.BytesIO(b""), "image/jpeg", limit=10)
    assert size == 0
    assert not store.path_for(filename).exists()


# ---------------- adopt an already-on-disk file (Telegram ingest path) ----------------

async def test_adopt_file_moves_in_place(store):
    # A single rename: the on-disk source is consumed (not re-read/copied) and the
    # bytes land verbatim under a fresh id.
    src = store.media_dir / ".incoming-roundtrip.tmp"
    src.write_bytes(b"\xff\xd8on-disk")
    media_id, filename, size = await store.adopt_file(src, "image/jpeg", limit=1024)
    assert size == len(b"\xff\xd8on-disk")
    assert filename.endswith(".jpg")
    assert store.path_for(filename).read_bytes() == b"\xff\xd8on-disk"
    assert not src.exists()  # moved, not copied


async def test_adopt_file_rejects_oversize_and_leaves_source(store):
    # Oversize raises and does NOT move the file; the caller (its tmp finally) owns
    # cleanup, so the source is left exactly where it was and nothing is adopted.
    src = store.media_dir / ".incoming-big.tmp"
    src.write_bytes(b"x" * 50)
    with pytest.raises(UploadTooLarge):
        await store.adopt_file(src, "image/jpeg", limit=10)
    assert {p.name for p in store.media_dir.iterdir()} == {".incoming-big.tmp"}


async def test_adopt_file_empty_leaves_source_and_persists_nothing(store):
    src = store.media_dir / ".incoming-empty.tmp"
    src.write_bytes(b"")
    _, filename, size = await store.adopt_file(src, "image/jpeg", limit=10)
    assert size == 0
    assert not store.path_for(filename).exists()  # nothing moved into place
    assert src.exists()                            # left for the caller to unlink


async def test_adopt_file_falls_back_to_copy_on_cross_device(store, monkeypatch):
    # Simulate src on a different filesystem: the direct rename into the media dir
    # raises EXDEV, so _adopt must copy-into-target-fs then rename, fsync the dir,
    # and unlink the source. The bytes must still land verbatim under a fresh id.
    import errno as _errno
    import os as _os

    src = store.media_dir / ".incoming-xdev.tmp"
    payload = b"\xff\xd8cross-device-payload"
    src.write_bytes(payload)

    real_replace = _os.replace

    def fake_replace(a, b, *args, **kwargs):
        # Fail only the direct adopt rename (src -> final target); allow the
        # within-fs rename of the .xdev.tmp staging file to proceed.
        if _os.fspath(a) == _os.fspath(src):
            raise OSError(_errno.EXDEV, "Invalid cross-device link")
        return real_replace(a, b, *args, **kwargs)

    monkeypatch.setattr(_os, "replace", fake_replace)

    media_id, filename, size = await store.adopt_file(src, "image/jpeg", limit=1024)
    assert size == len(payload)
    assert filename.endswith(".jpg")
    assert store.path_for(filename).read_bytes() == payload
    assert not src.exists()  # source consumed after the copy fallback
    # no staging temp left behind
    assert not any(p.name.endswith(".xdev.tmp") for p in store.media_dir.iterdir())


async def test_adopt_file_reraises_non_exdev_oserror(store, monkeypatch):
    # A non-EXDEV rename failure must propagate unchanged (no copy fallback, source
    # left in place for the caller).
    import errno as _errno
    import os as _os

    src = store.media_dir / ".incoming-eacces.tmp"
    src.write_bytes(b"\xff\xd8data")

    def fake_replace(a, b, *args, **kwargs):
        raise OSError(_errno.EACCES, "Permission denied")

    monkeypatch.setattr(_os, "replace", fake_replace)

    with pytest.raises(OSError) as ei:
        await store.adopt_file(src, "image/jpeg", limit=1024)
    assert ei.value.errno == _errno.EACCES
    assert src.exists()  # untouched


# ---------------- reaction removal ----------------

async def test_remove_reaction(store):
    row = await _add_media(store, sender="kiosk")
    await store.add_reaction_with_role(row.id, "❤️", "parent")
    assert await store.list_reactions(row.id) == [{"emoji": "❤️", "role": "parent"}]
    assert await store.remove_reaction(row.id, "❤️", "parent") is True
    assert await store.list_reactions(row.id) == []
    # Removing again is a no-op.
    assert await store.remove_reaction(row.id, "❤️", "parent") is False


# ---------------- startup orphan-file sweep ----------------

async def test_sweep_orphan_files_removes_unreferenced(store):
    # On-disk blobs with no DB row (a crashed upload's leftover, a stray .tmp)
    # are removed; referenced files and their rows are left intact.
    kept = [await _add_media(store) for _ in range(3)]  # real files + rows
    orphan = store.media_dir / "deadbeef.jpg"
    orphan.write_bytes(b"junk")
    tmp = store.media_dir / "halfwrite.jpg.tmp"  # crashed _atomic_write partial
    tmp.write_bytes(b"partial")
    assert await store.sweep_orphan_files() == 2
    assert not orphan.exists() and not tmp.exists()
    for k in kept:
        assert store.path_for(k.filename).exists()  # referenced files untouched
        assert await store.get(k.id) is not None


async def test_sweep_orphan_files_skips_when_uninitialized(store):
    # Guard: if the DB is uninitialized (init sentinel absent, e.g. a
    # missing/unmounted DB), an intact media dir must NOT be mistaken for
    # all-orphans and wiped. Simulate that by clearing the sentinel.
    from app.storage import SCHEMA_READY_KEY

    async with store._transaction() as conn:
        await conn.execute("DELETE FROM kv WHERE k = ?", (SCHEMA_READY_KEY,))
    stray = store.media_dir / "leftover.jpg"
    stray.write_bytes(b"keep me")
    assert await store.sweep_orphan_files() == 0
    assert stray.exists()


async def test_sweep_orphan_files_removes_temp_even_when_uninitialized(store):
    # A leaked .incoming-*.tmp (crash mid-download) is never a legitimate blob,
    # so it's swept even when the DB is uninitialized and the blob sweep is
    # skipped — while a non-temp stray file is still preserved.
    from app.storage import SCHEMA_READY_KEY

    async with store._transaction() as conn:
        await conn.execute("DELETE FROM kv WHERE k = ?", (SCHEMA_READY_KEY,))
    tmp = store.media_dir / ".incoming-deadbeef.tmp"
    tmp.write_bytes(b"partial")
    stray = store.media_dir / "leftover.jpg"
    stray.write_bytes(b"keep me")
    assert await store.sweep_orphan_files() == 1
    assert not tmp.exists()
    assert stray.exists()


async def test_sweep_orphan_files_removes_orphans_when_table_empty_but_initialized(store):
    # Post-purge case: every media row has been deleted but the DB is fully
    # initialized (sentinel present). Leftover blobs are now true orphans and
    # must be swept, even though the media table is empty.
    from app.storage import SCHEMA_READY_KEY

    # Add then delete media to leave the table empty with the sentinel intact.
    items = [await _add_media(store) for _ in range(2)]
    for it in items:
        await store.delete(it.id)
    assert await store.total_bytes() == 0
    assert await store.get_kv(SCHEMA_READY_KEY) == "1"

    orphan = store.media_dir / "deadbeef.jpg"
    orphan.write_bytes(b"junk")
    tmp = store.media_dir / "halfwrite.jpg.tmp"
    tmp.write_bytes(b"partial")

    assert await store.sweep_orphan_files() == 2
    assert not orphan.exists()
    assert not tmp.exists()


# ---------------- write atomicity + single-connection reads ----------------

async def test_read_after_write_on_single_connection(store):
    # One connection serves both reads and writes; a committed write is
    # immediately visible to the next read.
    await store.set_kv("iso-probe", "v1")
    assert await store.get_kv("iso-probe") == "v1"
    await store.set_kv("iso-probe", "v2")
    assert await store.get_kv("iso-probe") == "v2"


async def test_transaction_rolls_back_on_error(store):
    # A write unit that raises mid-way persists nothing — no half-applied state.
    with pytest.raises(RuntimeError):
        async with store._transaction() as conn:
            await conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("ghost", "x"))
            raise RuntimeError("boom")
    assert await store.get_kv("ghost") is None


async def test_failed_write_unit_not_flushed_by_next_writer(store):
    # The original hazard: a failed unit leaves an uncommitted statement that the
    # NEXT writer's commit flushes. With per-unit rollback that can't happen.
    with pytest.raises(RuntimeError):
        async with store._transaction() as conn:
            await conn.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("ghost", "x"))
            raise RuntimeError("boom")
    await store.set_kv("real", "y")              # an unrelated later writer commits
    assert await store.get_kv("ghost") is None   # not resurrected
    assert await store.get_kv("real") == "y"


async def test_compound_delete_is_atomic(store):
    # _delete_rows removes the media row and its reaction/seen children as one
    # unit; a reader never sees the media gone but its children lingering.
    row = await _add_media(store, sender="kiosk")
    await store.add_reaction_with_role(row.id, "❤️", "parent")
    await store.mark_seen(row.id, "parent")
    await store.delete(row.id)
    assert await store.get(row.id) is None
    assert await store.list_reactions(row.id) == []
    assert await store.seen_roles(row.id) == set()


# ---------------- admin bulk-delete helpers ----------------

async def test_delete_many_removes_rows_and_blobs(store):
    rows = [await _add_media(store, data=bytes([i]) * 4) for i in range(5)]
    ids = [r.id for r in rows]
    paths = [store.path_for(r.filename) for r in rows]
    assert all(p.exists() for p in paths)
    removed = await store.delete_many(ids[:3])
    assert removed == 3
    assert not any(p.exists() for p in paths[:3])   # blobs gone
    assert all(p.exists() for p in paths[3:])       # the rest untouched
    assert {r.id for r in await store.recent(limit=50)} == set(ids[3:])
    assert await store.delete_many([]) == 0          # no-op on empty


async def test_oldest_and_all_media_ids(store):
    a = await _add_media(store, mt=MediaType.photo)
    b = await _add_media(store, mt=MediaType.photo)
    c = await _add_media(store, mt=MediaType.photo)
    # ts is seconds and may collide, so assert by membership not strict order.
    assert {r.id for r in await store.oldest(2)} <= {a.id, b.id, c.id}
    assert len(await store.oldest(2)) == 2
    assert set(await store.all_media_ids()) == {a.id, b.id, c.id}


async def test_recent_none_returns_full_library_above_old_ceiling(store):
    # Seed more than 50 items. Explicit increasing ts makes
    # newest-first ordering deterministic (ts is seconds and would otherwise
    # collide — see test_oldest_and_all_media_ids above).
    ids = []
    for i in range(60):
        mid, fn = await make_blob(store,bytes([i % 256]), "image/jpeg")
        await store.record(mid, MediaType.photo, "image/jpeg", fn, caption=None, ts=1000 + i)
        ids.append(mid)

    full = await store.recent()                            # None ⇒ whole library
    assert [r.id for r in full] == list(reversed(ids))     # all 60, newest first

    # An explicit positive limit still pages.
    assert [r.id for r in await store.recent(limit=10)] == list(reversed(ids))[:10]


# ---------------- client_id: migration + upload idempotency key ----------------

async def test_migrate_adds_client_id_to_old_schema(settings):
    # A DB whose media table lacks client_id must be ALTERed in place by init();
    # rows with client ids then round-trip via the lookup.
    import sqlite3
    conn = sqlite3.connect(settings.DB_PATH)
    conn.executescript(
        "CREATE TABLE media ("
        " id TEXT PRIMARY KEY, media_type TEXT NOT NULL, mime TEXT NOT NULL,"
        " filename TEXT NOT NULL, caption TEXT, ts INTEGER NOT NULL,"
        " tg_chat_id INTEGER, tg_message_id INTEGER, sender TEXT,"
        " size_bytes INTEGER NOT NULL DEFAULT 0);"
    )
    conn.execute(
        "INSERT INTO media (id, media_type, mime, filename, ts) "
        "VALUES ('old1', 'photo', 'image/jpeg', 'old1.jpg', 1000)"
    )
    conn.commit()
    conn.close()

    store = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await store.init()                         # must ALTER client_id in, not raise
    assert await store.get("old1") is not None  # existing row intact (client_id NULL)
    assert await store.get_by_client_id("nope") is None
    media_id, filename = await make_blob(store,b"x", "image/jpeg")
    await store.record(
        media_id, MediaType.photo, "image/jpeg", filename, caption=None,
        client_id="abc-123-def",
    )
    hit = await store.get_by_client_id("abc-123-def")
    assert hit is not None and hit.id == media_id
    await store.close()


async def test_client_id_unique_but_nulls_unconstrained(store):
    # Duplicate client_id must trip the partial unique index; rows without one
    # (e.g. Telegram ingest) must not collide with each other.
    import sqlite3
    await _add_media(store)  # client_id NULL
    await _add_media(store)  # second NULL row — must not conflict
    m1, f1 = await make_blob(store,b"a", "image/jpeg")
    await store.record(
        m1, MediaType.photo, "image/jpeg", f1, caption=None, client_id="dup-key-1",
    )
    m2, f2 = await make_blob(store,b"b", "image/jpeg")
    with pytest.raises(sqlite3.IntegrityError):
        await store.record(
            m2, MediaType.photo, "image/jpeg", f2, caption=None, client_id="dup-key-1",
        )


async def test_remove_blob_unlinks_file_and_is_idempotent(store):
    media_id, filename = await make_blob(store,b"x", "image/jpeg")
    path = store.path_for(filename)
    assert path.exists()
    await store.remove_blob(filename)
    assert not path.exists()
    await store.remove_blob(filename)  # missing file is a no-op, not an error
