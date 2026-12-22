"""Unit tests for release_runner.stage_state."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from release_runner.stage_state import (
    QueueEntry,
    StageCurrent,
    StageLock,
    StageLockError,
    StageState,
    StageStateError,
    append_stage_log,
    drop_queued_commit,
    enqueue_commit,
    load_stage_state,
    log_file_path,
    remove_commits_from_queue,
    save_stage_state,
    state_file_path,
)

SHA_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA_B = "b2c3d4e5f60718293a4b5c6d7e8f901234567890"
SHA_B2 = "b2c3d4e599999999999999999999999999999999"


def test_load_missing_state_returns_empty_and_roundtrips_atomically(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    assert load_stage_state(state_dir) == StageState(version=1, current=None, queue=())

    state = StageState(
        version=1,
        current=StageCurrent(
            commit=SHA_A,
            label="auth-fix",
            state="waiting_for_check",
            started_at="2026-12-22T10:00:00Z",
            deployed_at="2026-12-22T10:12:00Z",
            server_commit=SHA_A,
            web_commit=SHA_A,
            checklist="/tmp/staging-auth-fix-2026-12-22.html",
            reviewed_at=None,
            note=None,
        ),
        queue=(QueueEntry(commit=SHA_B, label="next", queued_at="2026-12-22T10:15:00Z"),),
    )
    save_stage_state(state_dir, state)
    assert load_stage_state(state_dir) == state
    # No stray temp files left behind.
    assert [p.name for p in state_dir.iterdir()] == ["staging.json"]


@pytest.mark.parametrize(
    "raw_content",
    [
        "{not valid json",
        "[]",
        '{"version": 2, "current": null, "queue": []}',
        '{"version": 1, "current": {"commit": "abc", "label": "x", "state": "bogus"}, "queue": []}',
        '{"version": 1, "current": null, "queue": "not-a-list"}',
    ],
)
def test_malformed_state_file_raises_never_resets(tmp_path: Path, raw_content: str) -> None:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = state_file_path(state_dir)
    path.write_text(raw_content, encoding="utf-8")

    with pytest.raises(StageStateError):
        load_stage_state(state_dir)
    # File was not overwritten or reset.
    assert path.read_text(encoding="utf-8") == raw_content


def test_append_stage_log_writes_jsonl(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    append_stage_log(
        state_dir,
        event="staged",
        commit=SHA_A,
        timestamp="2026-12-22T10:12:00Z",
        server_commit=SHA_A,
        web_commit=SHA_A,
    )
    append_stage_log(
        state_dir,
        event="reviewed",
        commit=SHA_A,
        timestamp="2026-12-22T11:00:00Z",
        answer="ok",
        note="Looks good",
    )
    lines = log_file_path(state_dir).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    assert first["event"] == "staged"
    assert first["server_commit"] == SHA_A
    assert first["web_commit"] == SHA_A
    second = json.loads(lines[1])
    assert second["event"] == "reviewed"
    assert second["answer"] == "ok"
    assert second["note"] == "Looks good"


def test_enqueue_keeps_place_and_drop_handles_unique_missing_and_ambiguous() -> None:
    state = StageState()
    state, added1 = enqueue_commit(
        state, commit=SHA_A, label="first", queued_at="2026-12-22T10:00:00Z"
    )
    state, added2 = enqueue_commit(
        state, commit=SHA_B, label="second", queued_at="2026-12-22T10:01:00Z"
    )
    state, added_dup = enqueue_commit(
        state, commit=SHA_A, label="renamed", queued_at="2026-12-22T10:02:00Z"
    )
    assert added1 is True
    assert added2 is True
    assert added_dup is False
    assert [e.commit for e in state.queue] == [SHA_A, SHA_B]
    assert state.queue[0].label == "first"

    # Drop by 7-char prefix
    after_drop, removed = drop_queued_commit(state, SHA_A[:7])
    assert removed.commit == SHA_A
    assert [e.commit for e in after_drop.queue] == [SHA_B]

    # Not in queue
    with pytest.raises(StageStateError, match="not in the staging queue"):
        drop_queued_commit(after_drop, SHA_A[:8])

    # Ambiguous prefix
    ambig_state, _ = enqueue_commit(
        after_drop, commit=SHA_B2, label="b2", queued_at="2026-12-22T10:03:00Z"
    )
    with pytest.raises(StageStateError, match="multiple queued commits"):
        drop_queued_commit(ambig_state, SHA_B[:8])

    # Remove multiple commits
    cleared = remove_commits_from_queue(ambig_state, [SHA_B, SHA_B2])
    assert cleared.queue == ()


def test_stage_lock_blocks_second_holder_and_releases(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    with (
        StageLock(state_dir),
        pytest.raises(StageLockError, match="Another stage command is running"),
    ):
        StageLock(state_dir).acquire()

    # After context exit, lock can be acquired again.
    with StageLock(state_dir):
        pass


def test_state_dir_oserror_raises_stage_state_error(tmp_path: Path) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file", encoding="utf-8")
    bad_dir = blocker / "nested"

    with pytest.raises(StageStateError, match="Could not open staging lock file"):
        StageLock(bad_dir).acquire()
    with pytest.raises(StageStateError, match="Could not save staging state file"):
        save_stage_state(bad_dir, StageState())
    with pytest.raises(StageStateError, match="Could not write staging log"):
        append_stage_log(bad_dir, event="staged", commit=SHA_A)
