"""Single-process guard. LinKid assumes exactly one worker (in-memory Hub
presence, in-process Telegram poller, one SQLite connection); a second process
must fail fast rather than split-brain. Exclusive fcntl advisory lock, Unix-only,
auto-released when the process dies."""
from __future__ import annotations

import fcntl
import logging
from pathlib import Path
from typing import IO

log = logging.getLogger(__name__)


def acquire_single_process_lock(db_path: Path) -> IO:
    """Take an exclusive non-blocking lock on <db>.lock; keep the returned handle
    open for the process lifetime. Raises RuntimeError if another process holds it."""
    lock_path = db_path.with_name(db_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        fh.close()
        raise RuntimeError(
            f"another LinKid process already holds {lock_path}. LinKid is "
            "single-process-only (in-memory presence, in-process Telegram "
            "poller, single SQLite connection) — run exactly one worker; do "
            "NOT use uvicorn --workers > 1 or multiple replicas."
        ) from e
    log.info("acquired single-process lock %s", lock_path)
    return fh


def release_single_process_lock(fh: IO) -> None:
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        fh.close()
