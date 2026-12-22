"""Shared git commit resolution for release-runner."""

from __future__ import annotations

import re
from pathlib import Path

from release_runner.runner import Runner, run_git

COMMIT_INPUT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
GIT_TIMEOUT_SECONDS = 60.0
FETCH_ALL_BRANCHES_REFSPEC = "+refs/heads/*:refs/remotes/origin/*"


class CommitError(Exception):
    """Raised when a git commit input is invalid or cannot be found."""


def validate_commit_input(commit_input: str) -> str:
    """Validate that a commit argument is 7 to 40 hexadecimal characters."""
    if not isinstance(commit_input, str) or not COMMIT_INPUT_RE.fullmatch(commit_input):
        raise CommitError(
            f"Invalid commit {commit_input!r}: must be 7 to 40 hexadecimal characters."
        )
    return commit_input


def resolve_commit(
    runner: Runner,
    repo_path: Path,
    commit_input: str,
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> str:
    """Resolve a commit hash in ``repo_path``, fetching all origin branches if needed."""
    spec = f"{commit_input}^{{commit}}"
    res = run_git(
        runner,
        ["rev-parse", "--verify", "--quiet", spec],
        cwd=repo_path,
        timeout=timeout,
    )
    if not res.ok:
        run_git(
            runner,
            ["fetch", "--quiet", "origin", FETCH_ALL_BRANCHES_REFSPEC],
            cwd=repo_path,
            timeout=timeout,
        )
        res = run_git(
            runner,
            ["rev-parse", "--verify", "--quiet", spec],
            cwd=repo_path,
            timeout=timeout,
        )
    sha = res.stdout.strip().lower()
    if not res.ok or not SHA40_RE.fullmatch(sha):
        raise CommitError(f"Commit {commit_input} was not found. Push it first.")
    return sha
