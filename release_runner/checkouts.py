"""Shared git checkout helpers, script output tail printing, and live polling."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from release_runner.commits import GIT_TIMEOUT_SECONDS, CommitError, resolve_commit
from release_runner.runner import CommandResult, Runner, run_git
from release_runner.status import HTTP_TIMEOUT_SECONDS, commits_match, fetch_commit
from release_runner.test_queue import Clock

CHECKOUT_GIT_TIMEOUT_SECONDS = 300.0
LIVE_CHECK_TIMEOUT_SECONDS = 60.0
LIVE_CHECK_INTERVAL_SECONDS = 5.0
FAILURE_TAIL_LINES = 20


class CheckoutError(Exception):
    """Raised when inspecting or detaching a git checkout fails."""


@dataclass(frozen=True)
class CheckoutSnapshot:
    """Recorded branch or detached commit of a clean checkout before moving it."""

    path: Path
    branch: str | None
    sha: str | None

    def describe(self) -> str:
        if self.branch is not None:
            return f"branch '{self.branch}'"
        return f"detached commit {self.sha}"


def unique_checkout_paths(*paths: Path) -> list[Path]:
    """Return unique checkout paths in order, deduplicated by resolved path."""
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            unique.append(path)
    return unique


def inspect_checkout(
    runner: Runner,
    path: Path,
    *,
    timeout: float = CHECKOUT_GIT_TIMEOUT_SECONDS,
) -> CheckoutSnapshot:
    """Verify ``path`` is clean and record its current branch or detached commit."""
    status_res = run_git(
        runner,
        ["status", "--porcelain"],
        cwd=path,
        timeout=timeout,
    )
    if not status_res.ok:
        detail = status_res.stderr.strip() or f"git status exited with code {status_res.returncode}"
        raise CheckoutError(f"Could not check git status in {path}: {detail}")
    if status_res.stdout.strip():
        raise CheckoutError(f"Checkout {path} has uncommitted changes.")

    sym_res = run_git(
        runner,
        ["symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=path,
        timeout=timeout,
    )
    if sym_res.ok and sym_res.stdout.strip():
        return CheckoutSnapshot(path=path, branch=sym_res.stdout.strip(), sha=None)

    head_res = run_git(
        runner,
        ["rev-parse", "--verify", "--quiet", "HEAD"],
        cwd=path,
        timeout=timeout,
    )
    if head_res.ok and head_res.stdout.strip():
        return CheckoutSnapshot(path=path, branch=None, sha=head_res.stdout.strip())

    raise CheckoutError(f"Could not determine current branch or commit in {path}.")


def detach_checkout(
    runner: Runner,
    path: Path,
    sha: str,
    *,
    timeout: float = CHECKOUT_GIT_TIMEOUT_SECONDS,
    before_checkout: Callable[[], None] | None = None,
) -> None:
    """Ensure ``sha`` exists in ``path`` and detach HEAD to it."""
    try:
        resolve_commit(runner, path, sha, timeout=timeout)
    except CommitError as exc:
        raise CheckoutError(str(exc)) from exc
    if before_checkout is not None:
        before_checkout()
    co_res = run_git(
        runner,
        ["checkout", "--quiet", "--detach", sha],
        cwd=path,
        timeout=timeout,
    )
    if not co_res.ok:
        detail = co_res.stderr.strip() or f"git checkout exited with {co_res.returncode}"
        raise CheckoutError(f"Could not detach {path} to {sha[:8]}: {detail}")


def restore_checkout(
    runner: Runner,
    snapshot: CheckoutSnapshot,
    *,
    timeout: float = CHECKOUT_GIT_TIMEOUT_SECONDS,
) -> None:
    """Put ``snapshot.path`` back to its previous branch or detached commit."""
    if snapshot.branch is not None:
        args = ["checkout", "--quiet", "--force", snapshot.branch]
    else:
        assert snapshot.sha is not None
        args = ["checkout", "--quiet", "--force", "--detach", snapshot.sha]

    res = run_git(runner, args, cwd=snapshot.path, timeout=timeout)
    if not res.ok:
        detail = res.stderr.strip() or f"git checkout exited with code {res.returncode}"
        print(
            f"WARNING: Could not restore checkout {snapshot.path} to {snapshot.describe()}: "
            f"{detail}",
            file=sys.stderr,
            flush=True,
        )

    post_status = run_git(
        runner,
        ["status", "--porcelain"],
        cwd=snapshot.path,
        timeout=timeout,
    )
    if post_status.ok:
        untracked = [
            line[3:].strip()
            for line in post_status.stdout.splitlines()
            if line.startswith("?? ")
        ]
        if untracked:
            print(
                f"WARNING: Untracked file(s) left in {snapshot.path} (not deleted): "
                f"{', '.join(untracked)}",
                file=sys.stderr,
                flush=True,
            )


def is_ancestor(runner: Runner, repo_path: Path, older_sha: str, newer_sha: str) -> bool:
    """Return True when ``older_sha`` is an ancestor of (or equal to) ``newer_sha``."""
    res = run_git(
        runner,
        ["merge-base", "--is-ancestor", older_sha, newer_sha],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return res.returncode == 0 and not res.timed_out


def print_script_failure_tail(
    res: CommandResult,
    *,
    max_lines: int = FAILURE_TAIL_LINES,
) -> None:
    """Print the last lines of stderr (or stdout) from a failed command."""
    raw = res.stderr if res.stderr.strip() else res.stdout
    lines = raw.splitlines()
    if not lines:
        return
    tail = lines[-max_lines:]
    print("Last lines of output:", file=sys.stderr, flush=True)
    for line in tail:
        print(f"  {line}", file=sys.stderr, flush=True)


def poll_server_commit(
    runner: Runner,
    url: str,
    sha: str,
    clock: Clock,
    *,
    timeout: float = LIVE_CHECK_TIMEOUT_SECONDS,
    interval: float = LIVE_CHECK_INTERVAL_SECONDS,
) -> str | None:
    """Poll ``url`` until it reports ``sha`` or ``timeout`` expires."""
    start = clock.monotonic()
    while True:
        live = fetch_commit(runner, url)
        if commits_match(live, sha) is True:
            return live
        if (clock.monotonic() - start) >= timeout:
            return None
        clock.sleep(interval)


def check_web_build_once(
    runner: Runner,
    web_url: str,
    expected_api_url: str,
    sha: str,
) -> tuple[str | None, bool]:
    """Fetch ``{web_url}/app/build.json?v={sha}`` once and verify commit and API URL."""
    url = f"{web_url.rstrip('/')}/app/build.json?v={sha}"
    expected_api = expected_api_url.rstrip("/")
    response = runner.http_get(url, timeout=HTTP_TIMEOUT_SECONDS)
    if not response.ok:
        return None, False
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError:
        return None, False
    if not isinstance(payload, dict):
        return None, False
    commit = payload.get("commit")
    api_base_url = payload.get("api_base_url")
    if (
        isinstance(commit, str)
        and commits_match(commit.strip(), sha) is True
        and isinstance(api_base_url, str)
        and api_base_url.strip().rstrip("/") == expected_api
    ):
        return commit.strip(), bool(payload.get("dirty") is True)
    return None, False


def poll_web_build(
    runner: Runner,
    web_url: str,
    expected_api_url: str,
    sha: str,
    clock: Clock,
    *,
    timeout: float = LIVE_CHECK_TIMEOUT_SECONDS,
    interval: float = LIVE_CHECK_INTERVAL_SECONDS,
) -> tuple[str | None, bool]:
    """Poll ``build.json`` until it reports ``sha`` and ``expected_api_url``."""
    start = clock.monotonic()
    while True:
        commit, dirty = check_web_build_once(runner, web_url, expected_api_url, sha)
        if commit is not None:
            return commit, dirty
        if (clock.monotonic() - start) >= timeout:
            return None, False
        clock.sleep(interval)
