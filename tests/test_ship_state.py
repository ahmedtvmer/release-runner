"""Unit tests for release_runner.ship_state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from release_runner.ship_state import (
    SHIP_LOCK_FILE,
    ShipLockError,
    ShipLocks,
    ShipPreview,
    ShipState,
    ShipStateError,
    delete_ship_preview,
    load_ship_preview,
    load_ship_state,
    rehearsal_log_path,
    save_ship_preview,
    save_ship_state,
    ship_preview_path,
    ship_state_path,
)
from release_runner.stage_state import StageLock

SHA_OLD = "1" * 40
SHA_NEW = "2" * 40


def test_ship_state_missing_and_round_trip(tmp_path: Path) -> None:
    assert load_ship_state(tmp_path) is None

    state = ShipState(
        operation="ship",
        commit=SHA_NEW,
        phase="web",
        started_at="2026-12-23T10:00:00Z",
        previous_server_commit=SHA_OLD,
        previous_web_commit=SHA_OLD,
        old_schema=12,
        new_schema=13,
        target_web_commit=SHA_NEW,
        script_commit=SHA_NEW,
        approval_text="looks good",
        approval_time="2026-12-23T10:00:00Z",
        tickets=("#1115",),
        job_id="20261223-100000-pull-1a2b",
    )
    save_ship_state(tmp_path, state)
    assert ship_state_path(tmp_path).exists()
    assert load_ship_state(tmp_path) == state


def test_ship_state_rejects_malformed_json_and_bad_phase(tmp_path: Path) -> None:
    ship_state_path(tmp_path).write_text("{not-json", encoding="utf-8")
    with pytest.raises(ShipStateError, match="Malformed JSON"):
        load_ship_state(tmp_path)

    bad = {
        "version": 1,
        "operation": "ship",
        "commit": SHA_NEW,
        "phase": "bogus",
        "started_at": "2026-12-23T10:00:00Z",
        "previous_server_commit": SHA_OLD,
        "previous_web_commit": SHA_OLD,
        "old_schema": 10,
        "new_schema": 10,
    }
    ship_state_path(tmp_path).write_text(json.dumps(bad), encoding="utf-8")
    with pytest.raises(ShipStateError, match="invalid phase"):
        load_ship_state(tmp_path)


def test_ship_preview_round_trip_and_delete(tmp_path: Path) -> None:
    assert load_ship_preview(tmp_path) is None

    preview = ShipPreview(
        commit=SHA_NEW,
        prod_server_commit=SHA_OLD,
        prod_web_commit=SHA_OLD,
        old_schema=10,
        new_schema=10,
        created_at="2026-12-23T09:55:00Z",
    )
    save_ship_preview(tmp_path, preview)
    assert ship_preview_path(tmp_path).exists()
    assert load_ship_preview(tmp_path) == preview

    delete_ship_preview(tmp_path)
    assert not ship_preview_path(tmp_path).exists()
    assert load_ship_preview(tmp_path) is None


def test_ship_locks_block_concurrent_ship_and_stage(tmp_path: Path) -> None:
    # Holding ship.lock blocks ShipLocks with the expected message.
    held_ship = StageLock(tmp_path, filename=SHIP_LOCK_FILE, busy_message="held")
    held_ship.acquire()
    try:
        with pytest.raises(ShipLockError, match="Another ship or rollback command is running"):
            ShipLocks(tmp_path).acquire()
    finally:
        held_ship.release()

    # Holding staging.lock blocks ShipLocks and releases ship.lock cleanly.
    held_stage = StageLock(tmp_path)
    held_stage.acquire()
    try:
        with pytest.raises(ShipLockError, match="Another stage command is running"):
            ShipLocks(tmp_path).acquire()
        # ship.lock was released when staging.lock failed, so it can be acquired now.
        probe_ship = StageLock(tmp_path, filename=SHIP_LOCK_FILE)
        probe_ship.acquire()
        probe_ship.release()
    finally:
        held_stage.release()

    # Context manager acquires and releases both cleanly.
    with ShipLocks(tmp_path):
        pass


def test_rehearsal_log_path_is_next_to_release_log(tmp_path: Path) -> None:
    rel = tmp_path / "state" / "releases.jsonl"
    assert rehearsal_log_path(rel) == tmp_path / "state" / "rehearsals.jsonl"
