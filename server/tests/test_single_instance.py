"""Single-process lock."""
import pytest

from app.single_instance import (
    acquire_single_process_lock,
    release_single_process_lock,
)


def test_lock_blocks_a_second_holder(tmp_path):
    db = tmp_path / "linkid.sqlite"
    h1 = acquire_single_process_lock(db)
    try:
        with pytest.raises(RuntimeError):
            acquire_single_process_lock(db)
    finally:
        release_single_process_lock(h1)


def test_lock_reacquirable_after_release(tmp_path):
    db = tmp_path / "linkid.sqlite"
    h1 = acquire_single_process_lock(db)
    release_single_process_lock(h1)
    # Freed on release, so a fresh acquire succeeds.
    h2 = acquire_single_process_lock(db)
    release_single_process_lock(h2)
