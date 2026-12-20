"""Tests for release_runner.release_log."""

from __future__ import annotations

from pathlib import Path

import pytest

from release_runner.release_log import (
    ReleaseEntry,
    ReleaseLogError,
    append_entry,
    read_entries,
    read_last_entry,
)


def test_missing_log_returns_empty(tmp_path: Path) -> None:
    log_path = tmp_path / "state" / "releases.jsonl"
    assert read_entries(log_path) == []
    assert read_last_entry(log_path) is None


def test_append_and_read_round_trip(tmp_path: Path) -> None:
    log_path = tmp_path / "nested" / "releases.jsonl"
    first = ReleaseEntry(
        commit="abc1234",
        tickets=("#1101", "#1102"),
        approval_text="yes, ship it",
        approval_time="2026-12-20T10:00:00Z",
        started_at="2026-12-20T10:01:00Z",
        ended_at="2026-12-20T10:06:00Z",
        result="succeeded",
        rollback=False,
    )
    second = ReleaseEntry(
        commit="def5678",
        tickets=("#1103",),
        approval_text="approved for def5678",
        approval_time="2026-12-20T14:00:00Z",
        started_at="2026-12-20T14:02:00Z",
        ended_at="2026-12-20T14:09:00Z",
        result="rolled_back",
        rollback=True,
    )

    append_entry(log_path, first)
    append_entry(log_path, second)

    entries = read_entries(log_path)
    assert entries == [first, second]
    assert read_last_entry(log_path) == second


def test_corrupt_json_raises_release_log_error(tmp_path: Path) -> None:
    log_path = tmp_path / "releases.jsonl"
    log_path.write_text("{not valid json}\n", encoding="utf-8")
    with pytest.raises(ReleaseLogError, match="Invalid JSON"):
        read_entries(log_path)


def test_missing_commit_raises_release_log_error(tmp_path: Path) -> None:
    log_path = tmp_path / "releases.jsonl"
    log_path.write_text('{"result": "succeeded"}\n', encoding="utf-8")
    with pytest.raises(ReleaseLogError, match="commit"):
        read_entries(log_path)
