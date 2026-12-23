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


def test_extended_fields_round_trip_and_old_lines_load(tmp_path: Path) -> None:
    log_path = tmp_path / "releases.jsonl"
    old_line = (
        '{"commit":"old1111","tickets":["#10"],"approval_text":"ok",'
        '"approval_time":"2026-12-19T10:00:00Z","started_at":"2026-12-19T10:01:00Z",'
        '"ended_at":"2026-12-19T10:06:00Z","result":"succeeded","rollback":false}\n'
    )
    log_path.write_text(old_line, encoding="utf-8")

    new_entry = ReleaseEntry(
        commit="2" * 40,
        tickets=("#1115",),
        approval_text="approved",
        approval_time="2026-12-23T10:00:00Z",
        started_at="2026-12-23T10:00:00Z",
        ended_at="2026-12-23T10:08:00Z",
        result="released",
        rollback=False,
        previous_server_commit="1" * 40,
        previous_web_commit="1" * 40,
        server_commit="2" * 40,
        web_commit="2" * 40,
        reason=None,
    )
    append_entry(log_path, new_entry)

    entries = read_entries(log_path)
    assert len(entries) == 2
    assert entries[0].commit == "old1111"
    assert entries[0].previous_server_commit is None
    assert entries[0].reason is None
    assert entries[1] == new_entry
