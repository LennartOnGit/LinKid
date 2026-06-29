"""LinKid storage admin CLI.

Invoke via the bin/linkid-admin wrapper, which runs this module inside the
linkid-app container:

    bin/linkid-admin <command> [args]                 # local docker exec
    LINKID_HOST=<host> bin/linkid-admin <command>     # remote via SSH

Commands:
    list                          show every media row with size, sender, caption
    backup [DEST]                 VACUUM the DB into a timestamped .sqlite snapshot
                                  (DEST is a dir or file path; default /data/backups/).
                                  NB: only the SQLite DB is copied — /data/media blobs
                                  must be copied separately (e.g. rsync /data/media).
    purge [--yes] [--dry-run]     delete all media rows + blobs (needs --yes when non-interactive;
                                  --dry-run reports the count without deleting)
    delete-recent N               delete the N most-recently-added rows
    delete-oldest N               delete the N oldest rows
    evict                         delete oldest rows until total <= cap
    cap-get                       show current cap + current usage
    cap-set MB                    set the cap (megabytes; persisted in `kv`)
    devices                       list paired devices
    revoke ID                     revoke a paired device by id
    pair ROLE [label]             create a single-use pairing link (kiosk|parent)
    mkdevice ROLE [label]         mint a device token directly (for config profiles)
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

import aiosqlite

from .config import get_settings
from .storage import MIN_CAP_BYTES, MediaStore


def fmt_bytes(n: int) -> str:
    x = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if x < 1024:
            return f"{x:6.1f} {unit}"
        x /= 1024
    return f"{x:.1f} PB"


def fmt_ts(ts: Optional[int]) -> str:
    """Render a Unix epoch (seconds) as a short local datetime; '-' when None."""
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")


_LIST_LIMIT = 10000


async def cmd_list(store: MediaStore) -> None:
    rows = await store.recent(limit=_LIST_LIMIT)
    print(f"  {'id':10}  {'type':5}  {'sender':6}  {'size':>10}  {'when':>11}  caption")
    print(f"  {'-'*10}  {'-'*5}  {'-'*6}  {'-'*10}  {'-'*11}  {'-'*30}")
    for r in rows:
        print(f"  {r.id[:10]:10}  {r.media_type.value:5}  {(r.sender or '-'):6}  {fmt_bytes(r.size_bytes):>10}  {fmt_ts(r.ts):>11}  {r.caption or ''}")
    cap = await store.get_cap_bytes()
    # Total over the whole library, not just the printed page.
    total = await store.total_bytes()
    print()
    if len(rows) >= _LIST_LIMIT:
        print(f"  (showing newest {_LIST_LIMIT} rows; totals below cover all)")
    print(f"  shown: {len(rows)}")
    print(f"  size : {fmt_bytes(total)}")
    print(f"  cap  : {fmt_bytes(cap)}  ({total / cap * 100 if cap else 0:.1f}% used)")


async def cmd_backup(db_path: Path, dest: Optional[str]) -> int:
    """Snapshot the SQLite DB via `VACUUM INTO` to a timestamped file.

    Opens its OWN read-only-ish connection to the live DB_PATH (independent of
    the app's connection) so the snapshot reflects a consistent transaction.
    VACUUM INTO is WAL-safe: it reads a single consistent snapshot of the DB —
    including pages still in the -wal file — and writes a fresh, fully-compacted
    copy with no side -wal/-shm files. The live DB is never modified.

    `dest` may be a directory (a timestamped filename is generated inside it) or
    an explicit file path. Defaults to /data/backups/. Only the DB is copied;
    the /data/media blobs are NOT included and must be copied separately.
    """
    if not db_path.exists():
        print(f"no database at {db_path}", file=sys.stderr)
        return 1

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    default_name = f"linkid-{stamp}.sqlite"
    if dest is None:
        out = Path("/data/backups") / default_name
    else:
        p = Path(dest)
        # Treat as a directory if it exists as one or ends with a separator.
        if p.is_dir() or dest.endswith(("/", "\\")):
            out = p / default_name
        else:
            out = p
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        print(f"refusing to overwrite existing file: {out}", file=sys.stderr)
        return 1

    # Fresh connection to the live DB; VACUUM INTO needs WAL mode active to read
    # the -wal pages. The target path is bound as a parameter (it can contain
    # arbitrary characters and must not be interpolated into SQL).
    conn = await aiosqlite.connect(db_path)
    try:
        await conn.execute("PRAGMA journal_mode=WAL")
        async with conn.execute("SELECT COUNT(*) FROM media") as cur:
            (media_count,) = await cur.fetchone()
        await conn.execute("VACUUM INTO ?", (str(out),))
        await conn.commit()
    finally:
        await conn.close()

    size = out.stat().st_size
    print(f"backup written: {out}")
    print(f"  size       : {fmt_bytes(size)}")
    print(f"  media rows : {media_count}")
    print("NOTE: this snapshot contains only the SQLite DB.")
    print("      The /data/media blobs are NOT included — copy them separately")
    print("      (e.g. rsync -a /data/media <backup-location>).")
    return 0


async def cmd_purge(store: MediaStore, assume_yes: bool, dry_run: bool = False) -> int:
    # Count up front so the operator sees exactly what's at stake before the
    # (irreversible) deletion — both for the dry run and the confirmation prompt.
    ids = await store.all_media_ids()
    count = len(ids)

    if dry_run:
        print(f"[dry-run] would purge {count} media file(s); nothing deleted")
        return 0

    # Irreversible: require --yes, or an interactive y/N when stdin is a TTY.
    # Under `docker exec` (no TTY) --yes is mandatory.
    if not assume_yes:
        if not sys.stdin.isatty():
            print(
                f"purge deletes ALL {count} media file(s) (rows + blobs) and cannot "
                "be undone; re-run with --yes to confirm (or --dry-run to preview)",
                file=sys.stderr,
            )
            return 1
        try:
            reply = input(
                f"purge ALL {count} media file(s)? this cannot be undone [y/N] "
            )
        except EOFError:
            reply = ""
        if reply.strip().lower() not in ("y", "yes"):
            print("aborted", file=sys.stderr)
            return 1
    n = await store.delete_many(ids)
    print(f"purged {n} files")
    return 0


async def cmd_delete_n(store: MediaStore, n: int, oldest: bool) -> int:
    if n <= 0:
        print("N must be a positive integer", file=sys.stderr)
        return 1
    rows = await (store.oldest(n) if oldest else store.recent(limit=n))
    removed = await store.delete_many([r.id for r in rows])
    direction = "oldest" if oldest else "newest"
    print(f"deleted {removed} {direction} files")
    return 0


async def cmd_cap_get(store: MediaStore) -> None:
    cap = await store.get_cap_bytes()
    total = await store.total_bytes()
    pct = (total / cap * 100) if cap else 0
    print(f"cap : {fmt_bytes(cap)}  ({cap} bytes)")
    print(f"used: {fmt_bytes(total)}  ({total} bytes)")
    print(f"     {pct:.1f}% of cap")


async def cmd_cap_set(store: MediaStore, mb: float) -> int:
    n = int(mb * 1024 * 1024)
    # A sub-floor cap would make enforce_cap evict the whole library, so refuse it.
    if n < MIN_CAP_BYTES:
        floor_mb = MIN_CAP_BYTES / (1024 * 1024)
        print(
            f"cap must be at least {floor_mb:g} MB "
            f"(got {mb:g} MB); refusing to set a destructive cap",
            file=sys.stderr,
        )
        return 1
    await store.set_cap_bytes(n)
    print(f"cap set to {fmt_bytes(n)}  ({n} bytes)")
    return 0


async def cmd_evict(store: MediaStore) -> None:
    cap = await store.get_cap_bytes()
    before = await store.total_bytes()
    n = await store.evict_oldest_until(cap)
    after = await store.total_bytes()
    print(f"evicted {n} files; usage {fmt_bytes(before)} → {fmt_bytes(after)} (cap {fmt_bytes(cap)})")


async def cmd_devices(store: MediaStore) -> None:
    rows = await store.list_devices()
    if not rows:
        print("no paired devices")
        return
    print(f"  {'id':32}  {'role':6}  {'last seen':>12}  label")
    print(f"  {'-'*32}  {'-'*6}  {'-'*12}  {'-'*20}")
    for r in rows:
        print(f"  {r['id']:32}  {r['role']:6}  {fmt_ts(r['last_seen_at']):>12}  {r['label'] or ''}")
    print(f"\n  {len(rows)} device(s)")


async def cmd_revoke(store: MediaStore, device_id: str) -> int:
    ok = await store.revoke_device(device_id)
    if not ok:
        print(f"no such device: {device_id}", file=sys.stderr)
        return 1
    print(f"revoked {device_id}")
    return 0


async def cmd_pair(store: MediaStore, role: str, label_parts: list[str]) -> int:
    if role not in ("kiosk", "parent"):
        print("role must be 'kiosk' or 'parent'", file=sys.stderr)
        return 1
    label = " ".join(label_parts).strip() or None
    code = await store.create_pairing_code(role, label)
    base = get_settings().PUBLIC_BASE_URL.rstrip("/")
    suffix = f" ({label})" if label else ""
    print(f"pairing link (single-use, 15 min) for a {role} device{suffix}:")
    print(f"  {base}/pair?code={code}")
    print("Open it ON the device being paired, then Add to Home Screen.")
    return 0


async def cmd_mkdevice(store: MediaStore, role: str, label_parts: list[str]) -> int:
    """Mint a device token directly — for baking into a config-profile Web Clip URL (?dt=)."""
    if role not in ("kiosk", "parent"):
        print("role must be 'kiosk' or 'parent'", file=sys.stderr)
        return 1
    label = " ".join(label_parts).strip() or None
    device_id, token = await store.create_device(role, label)
    base = get_settings().PUBLIC_BASE_URL.rstrip("/")
    print(f"device id:    {device_id}")
    print(f"device token: {token}")
    print(f"call URL:     {base}/call?role={role}&dt={token}")
    print(f"revoke with:  linkid-admin revoke {device_id}")
    print("Bake the token into a config-profile Web Clip URL as ?dt=<token>.")
    return 0


async def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="linkid-admin", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list all media rows")
    p_backup = sub.add_parser("backup", help="VACUUM the DB into a timestamped snapshot")
    p_backup.add_argument(
        "dest", nargs="?", default=None,
        help="output dir or file path (default /data/backups/); media blobs are NOT included",
    )
    p_purge = sub.add_parser("purge", help="delete all media + blobs")
    p_purge.add_argument(
        "--yes", action="store_true",
        help="confirm destructive purge (required when stdin is not a TTY)",
    )
    p_purge.add_argument(
        "--dry-run", action="store_true",
        help="report how many files would be purged without deleting anything",
    )
    p_recent = sub.add_parser("delete-recent", help="delete N most-recent files")
    p_recent.add_argument("n", type=int)
    p_oldest = sub.add_parser("delete-oldest", help="delete N oldest files")
    p_oldest.add_argument("n", type=int)
    sub.add_parser("evict", help="evict oldest files until under cap")
    sub.add_parser("cap-get", help="show cap + usage")
    p_cap = sub.add_parser("cap-set", help="set cap (in MB)")
    p_cap.add_argument("mb", type=float)
    sub.add_parser("devices", help="list paired devices")
    p_rev = sub.add_parser("revoke", help="revoke a device by id")
    p_rev.add_argument("device_id")
    p_pair = sub.add_parser("pair", help="create a pairing link: pair <kiosk|parent> [label]")
    p_pair.add_argument("role")
    p_pair.add_argument("label", nargs="*")
    p_mk = sub.add_parser("mkdevice", help="mint a device token directly (for config profiles)")
    p_mk.add_argument("role")
    p_mk.add_argument("label", nargs="*")
    args = p.parse_args(argv)

    settings = get_settings()
    store = MediaStore(settings.DB_PATH, settings.MEDIA_DIR)
    await store.init()
    rc = 0
    try:
        if args.cmd == "list":           await cmd_list(store)
        elif args.cmd == "backup":       rc = await cmd_backup(settings.DB_PATH, args.dest)
        elif args.cmd == "purge":        rc = await cmd_purge(store, args.yes, args.dry_run)
        elif args.cmd == "delete-recent": rc = await cmd_delete_n(store, args.n, oldest=False)
        elif args.cmd == "delete-oldest": rc = await cmd_delete_n(store, args.n, oldest=True)
        elif args.cmd == "evict":        await cmd_evict(store)
        elif args.cmd == "cap-get":      await cmd_cap_get(store)
        elif args.cmd == "cap-set":      rc = await cmd_cap_set(store, args.mb)
        elif args.cmd == "devices":      await cmd_devices(store)
        elif args.cmd == "revoke":       rc = await cmd_revoke(store, args.device_id)
        elif args.cmd == "pair":         rc = await cmd_pair(store, args.role, args.label)
        elif args.cmd == "mkdevice":     rc = await cmd_mkdevice(store, args.role, args.label)
    finally:
        await store.close()
    return rc


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
