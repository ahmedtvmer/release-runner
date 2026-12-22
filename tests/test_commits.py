"""Unit tests for release_runner.commits."""

from __future__ import annotations

from pathlib import Path

import pytest

from release_runner.commits import (
    FETCH_ALL_BRANCHES_REFSPEC,
    CommitError,
    resolve_commit,
    validate_commit_input,
)
from release_runner.runner import CommandResult
from tests.fakes import FakeRunner

SHA_LOCAL = "111122223333444455556666777788889999aaaa"
SHA_FEATURE = "abcdef0123456789abcdef0123456789abcdef01"


def test_validate_commit_input_accepts_7_to_40_hex_and_rejects_bad() -> None:
    assert validate_commit_input("a1b2c3d") == "a1b2c3d"
    assert validate_commit_input(SHA_LOCAL) == SHA_LOCAL
    for bad in ("abc123", "zzzzzzz", "a1b2c3d4!", ""):
        with pytest.raises(CommitError, match="Invalid commit"):
            validate_commit_input(bad)


def test_resolve_commit_short_local_without_fetch(tmp_path: Path) -> None:
    repo = tmp_path / "MAYOS"

    def handler(argv: tuple[str, ...], cwd: Path | None, _t: float) -> CommandResult:
        assert cwd == repo
        if argv == ("git", "rev-parse", "--verify", "--quiet", "1111222^{commit}"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_LOCAL.upper()}\n")
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    assert resolve_commit(fake, repo, "1111222") == SHA_LOCAL
    assert len(fake.commands) == 1


def test_resolve_commit_fetches_all_origin_branches_for_feature_branch_commit(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "MAYOS-single-branch"
    fetched = [False]

    def handler(argv: tuple[str, ...], cwd: Path | None, _t: float) -> CommandResult:
        assert cwd == repo
        if argv == ("git", "rev-parse", "--verify", "--quiet", f"{SHA_FEATURE[:8]}^{{commit}}"):
            if not fetched[0]:
                return CommandResult(argv=argv, returncode=128, stderr="unknown revision")
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_FEATURE}\n")
        if argv == ("git", "fetch", "--quiet", "origin", FETCH_ALL_BRANCHES_REFSPEC):
            fetched[0] = True
            return CommandResult(argv=argv, returncode=0)
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    resolved = resolve_commit(fake, repo, SHA_FEATURE[:8])
    assert resolved == SHA_FEATURE
    assert [c.argv for c in fake.commands] == [
        ("git", "rev-parse", "--verify", "--quiet", f"{SHA_FEATURE[:8]}^{{commit}}"),
        ("git", "fetch", "--quiet", "origin", "+refs/heads/*:refs/remotes/origin/*"),
        ("git", "rev-parse", "--verify", "--quiet", f"{SHA_FEATURE[:8]}^{{commit}}"),
    ]


def test_resolve_commit_not_found_after_fetch_keeps_exact_error_text(tmp_path: Path) -> None:
    repo = tmp_path / "MAYOS"
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0)
            if argv[:2] == ("git", "fetch")
            else CommandResult(argv=argv, returncode=128)
        )
    )
    with pytest.raises(CommitError, match=r"^Commit deadbee was not found\. Push it first\.$"):
        resolve_commit(fake, repo, "deadbee")
