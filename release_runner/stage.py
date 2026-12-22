"""Deploy a green commit to MAYOS staging, guard pending reviews, and manage the queue."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path

from release_runner.checklist import create_checklist, parse_tickets_arg
from release_runner.commits import (
    GIT_TIMEOUT_SECONDS,
    CommitError,
    resolve_commit,
    validate_commit_input,
)
from release_runner.config import (
    FORBIDDEN_STAGE_WEB_BRANCHES,
    STAGE_WEB_BRANCH_RE,
    Settings,
)
from release_runner.runner import (
    CommandResult,
    Runner,
    run_git,
    run_mayos_script,
)
from release_runner.stage_checks import check_stage_gate
from release_runner.stage_state import (
    StageCurrent,
    StageLock,
    StageLockError,
    StageState,
    StageStateError,
    append_stage_log,
    drop_queued_commit,
    enqueue_commit,
    load_stage_state,
    remove_commits_from_queue,
    save_stage_state,
    utc_now_iso,
)
from release_runner.status import (
    HTTP_TIMEOUT_SECONDS,
    SCRIPT_TIMEOUT_SECONDS,
    commits_match,
    fetch_commit,
    parse_staging_status,
)
from release_runner.test_queue import LABEL_RE, Clock, SystemClock

SERVER_DEPLOY_TIMEOUT_SECONDS = 1800.0
WEB_DEPLOY_TIMEOUT_SECONDS = 2400.0
STAGE_GIT_TIMEOUT_SECONDS = 300.0
LIVE_CHECK_TIMEOUT_SECONDS = 60.0
LIVE_CHECK_INTERVAL_SECONDS = 5.0
FAILURE_TAIL_LINES = 20


class StageError(Exception):
    """Refusal or bad input for ``release-runner stage`` (exit code 2)."""


@dataclass(frozen=True)
class _CheckoutSnapshot:
    path: Path
    branch: str | None
    sha: str | None

    def describe(self) -> str:
        if self.branch is not None:
            return f"branch '{self.branch}'"
        return f"detached commit {self.sha}"


def _validate_stage_settings(settings: Settings) -> tuple[Path, Path, Path]:
    if settings.stage_server_path is None:
        raise StageError("Missing required setting 'stage_server_path' in config.toml.")
    if settings.stage_web_path is None:
        raise StageError("Missing required setting 'stage_web_path' in config.toml.")
    if settings.checklist_dir is None:
        raise StageError("Missing required setting 'checklist_dir' in config.toml.")

    if settings.staging_api_url.rstrip("/") == settings.prod_api_url.rstrip("/"):
        raise StageError(
            "Refusing to stage: 'staging_api_url' equals 'prod_api_url'."
        )
    if settings.staging_web_url.rstrip("/") == settings.prod_web_url.rstrip("/"):
        raise StageError(
            "Refusing to stage: 'staging_web_url' equals 'prod_web_url'."
        )
    if (
        settings.stage_web_branch in FORBIDDEN_STAGE_WEB_BRANCHES
        or not STAGE_WEB_BRANCH_RE.fullmatch(settings.stage_web_branch)
    ):
        raise StageError(
            f"Refusing to stage: invalid 'stage_web_branch' {settings.stage_web_branch!r}."
        )
    return settings.stage_server_path, settings.stage_web_path, settings.checklist_dir


def _validate_label(label: str) -> str:
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise StageError(
            f"Invalid label {label!r}: must start with a letter or digit and use only "
            "letters, digits, '.', '_', or '-' (max 40 characters)."
        )
    return label


def _validate_commit(commit: str) -> str:
    try:
        return validate_commit_input(commit)
    except CommitError as exc:
        raise StageError(str(exc)) from exc


def _validate_tickets(raw: str | None) -> tuple[int, ...] | None:
    if raw is None:
        return None
    try:
        return parse_tickets_arg(raw)
    except ValueError as exc:
        raise StageError(str(exc)) from exc


def _unique_checkout_paths(server_path: Path, web_path: Path) -> list[Path]:
    if server_path.resolve() == web_path.resolve():
        return [server_path]
    return [server_path, web_path]


def _inspect_checkout(runner: Runner, path: Path) -> _CheckoutSnapshot:
    status_res = run_git(
        runner,
        ["status", "--porcelain"],
        cwd=path,
        timeout=STAGE_GIT_TIMEOUT_SECONDS,
    )
    if not status_res.ok:
        detail = status_res.stderr.strip() or f"git status exited with code {status_res.returncode}"
        raise StageError(f"Could not check git status in {path}: {detail}")
    if status_res.stdout.strip():
        raise StageError(f"Checkout {path} has uncommitted changes.")

    sym_res = run_git(
        runner,
        ["symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=path,
        timeout=STAGE_GIT_TIMEOUT_SECONDS,
    )
    if sym_res.ok and sym_res.stdout.strip():
        return _CheckoutSnapshot(path=path, branch=sym_res.stdout.strip(), sha=None)

    head_res = run_git(
        runner,
        ["rev-parse", "--verify", "--quiet", "HEAD"],
        cwd=path,
        timeout=STAGE_GIT_TIMEOUT_SECONDS,
    )
    if head_res.ok and head_res.stdout.strip():
        return _CheckoutSnapshot(path=path, branch=None, sha=head_res.stdout.strip())

    raise StageError(f"Could not determine current branch or commit in {path}.")


def _restore_checkout(runner: Runner, snapshot: _CheckoutSnapshot) -> None:
    if snapshot.branch is not None:
        args = ["checkout", "--quiet", "--force", snapshot.branch]
    else:
        assert snapshot.sha is not None
        args = ["checkout", "--quiet", "--force", "--detach", snapshot.sha]

    res = run_git(runner, args, cwd=snapshot.path, timeout=STAGE_GIT_TIMEOUT_SECONDS)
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
        timeout=STAGE_GIT_TIMEOUT_SECONDS,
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


def _is_ancestor(runner: Runner, repo_path: Path, older_sha: str, newer_sha: str) -> bool:
    res = run_git(
        runner,
        ["merge-base", "--is-ancestor", older_sha, newer_sha],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return res.returncode == 0 and not res.timed_out


def _print_script_failure_tail(res: CommandResult) -> None:
    raw = res.stderr if res.stderr.strip() else res.stdout
    lines = raw.splitlines()
    if not lines:
        return
    tail = lines[-FAILURE_TAIL_LINES:]
    print("Last lines of output:", file=sys.stderr, flush=True)
    for line in tail:
        print(f"  {line}", file=sys.stderr, flush=True)


def _poll_server_commit(
    runner: Runner,
    url: str,
    sha: str,
    clock: Clock,
) -> str | None:
    start = clock.monotonic()
    while True:
        live = fetch_commit(runner, url)
        if commits_match(live, sha) is True:
            return live
        if (clock.monotonic() - start) >= LIVE_CHECK_TIMEOUT_SECONDS:
            return None
        clock.sleep(LIVE_CHECK_INTERVAL_SECONDS)


def _poll_web_build(
    runner: Runner,
    settings: Settings,
    sha: str,
    clock: Clock,
) -> tuple[str | None, bool]:
    url = f"{settings.staging_web_url}/app/build.json?v={sha}"
    expected_api = settings.staging_api_url.rstrip("/")
    start = clock.monotonic()
    while True:
        response = runner.http_get(url, timeout=HTTP_TIMEOUT_SECONDS)
        if response.ok:
            try:
                payload = json.loads(response.body)
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict):
                commit = payload.get("commit")
                api_base_url = payload.get("api_base_url")
                if (
                    isinstance(commit, str)
                    and commits_match(commit.strip(), sha) is True
                    and isinstance(api_base_url, str)
                    and api_base_url.strip().rstrip("/") == expected_api
                ):
                    return commit.strip(), bool(payload.get("dirty") is True)
        if (clock.monotonic() - start) >= LIVE_CHECK_TIMEOUT_SECONDS:
            return None, False
        clock.sleep(LIVE_CHECK_INTERVAL_SECONDS)


def _format_live_half(
    commit: str | None,
    target_sha: str,
    *,
    is_off: bool = False,
) -> str:
    if commit is not None:
        tag = "(new)" if commits_match(commit, target_sha) is True else "(old)"
        return f"{commit[:8]} {tag}"
    if is_off:
        return "off"
    return "unknown"


def _handle_deploy_failure(
    settings: Settings,
    runner: Runner,
    *,
    server_path: Path,
    state: StageState,
    sha: str,
    label: str,
    started_at: str,
    failure_summary: str,
) -> int:
    live_server = fetch_commit(runner, f"{settings.staging_api_url}/readyz")
    live_web = fetch_commit(runner, f"{settings.staging_web_url}/app/build.json?v={sha}")

    server_is_off = False
    if live_server is None:
        st_res = run_mayos_script(
            runner,
            server_path,
            "deploy/deploy_server.sh",
            ["staging", "status"],
            timeout=SCRIPT_TIMEOUT_SECONDS,
        )
        if st_res.ok:
            st_state, _ = parse_staging_status(st_res.stdout)
            server_is_off = st_state == "off"

    is_split = (
        live_server is not None
        and live_web is not None
        and commits_match(live_server, live_web) is False
    )
    headline = f"Staging is split. {failure_summary}" if is_split else failure_summary
    print(headline, file=sys.stderr, flush=True)
    print(
        f"  server: {_format_live_half(live_server, sha, is_off=server_is_off)}",
        file=sys.stderr,
        flush=True,
    )
    print(
        f"  web:    {_format_live_half(live_web, sha)}",
        file=sys.stderr,
        flush=True,
    )

    failed_current = StageCurrent(
        commit=sha,
        label=label,
        state="failed",
        started_at=started_at,
        deployed_at=None,
        server_commit=live_server,
        web_commit=live_web,
        checklist=None,
        reviewed_at=None,
        note=None,
    )
    new_state = StageState(version=state.version, current=failed_current, queue=state.queue)
    try:
        save_stage_state(settings.stage_state_dir, new_state)
        append_stage_log(
            settings.stage_state_dir,
            event="failed",
            commit=sha,
            server_commit=live_server,
            web_commit=live_web,
        )
    except StageStateError as exc:
        print(
            f"WARNING: Could not save the staging record ({exc}). "
            f"True state: failed for {sha[:8]} "
            f"(server={live_server or 'unknown'}, web={live_web or 'unknown'}).",
            file=sys.stderr,
            flush=True,
        )
    return 1


def stage_commit(
    settings: Settings,
    runner: Runner,
    *,
    commit: str,
    label: str | None = None,
    tickets: str | None = None,
    clock: Clock | None = None,
    date_str: str | None = None,
) -> int:
    """Validate, check the green gate, guard state/queue, deploy, and write checklist."""
    server_path, web_path, _checklist_dir = _validate_stage_settings(settings)
    validated_commit = _validate_commit(commit)
    validated_tickets = _validate_tickets(tickets)
    if label is not None:
        _validate_label(label)

    try:
        sha = resolve_commit(runner, settings.mayos_path, validated_commit)
    except CommitError as exc:
        raise StageError(str(exc)) from exc

    # Gate runs before locking or queueing.
    gate = check_stage_gate(settings, runner, sha)
    for warning in gate.warnings:
        print(f"Warning: {warning}", file=sys.stderr, flush=True)
    for note in gate.notes:
        print(note, flush=True)
    if not gate.passed:
        lines = [f"Commit {sha[:8]} is not ready for staging:"]
        lines.extend(f"  - {item}" for item in gate.failures)
        raise StageError("\n".join(lines))

    active_clock = clock or SystemClock()

    try:
        lock = StageLock(settings.stage_state_dir)
        lock.acquire()
    except (StageLockError, StageStateError) as exc:
        raise StageError(str(exc)) from exc

    try:
        try:
            state = load_stage_state(settings.stage_state_dir)
        except StageStateError as exc:
            raise StageError(str(exc)) from exc

        if label is not None:
            resolved_label = label
        else:
            queued_match = next((entry for entry in state.queue if entry.commit == sha), None)
            resolved_label = queued_match.label if queued_match is not None else sha[:8]

        covered_queue_commits: list[str] = []

        if state.current is not None and state.current.state == "waiting_for_check":
            if state.current.commit != sha:
                updated, added = enqueue_commit(state, commit=sha, label=resolved_label)
                if added:
                    try:
                        save_stage_state(settings.stage_state_dir, updated)
                        append_stage_log(
                            settings.stage_state_dir,
                            event="queued",
                            commit=sha,
                            label=resolved_label,
                        )
                    except StageStateError as exc:
                        raise StageError(str(exc)) from exc
                since = state.current.deployed_at or state.current.started_at or "unknown time"
                status_word = "Queued" if added else "Already queued"
                print(
                    f"{status_word} {sha[:8]} ({resolved_label}). "
                    f"Staging is waiting for check on {state.current.commit[:8]} "
                    f"({state.current.label}) since {since}."
                )
                return 3
        else:
            if state.current is not None and state.current.state == "deploying":
                print(
                    f"Notice: an earlier stage command for {state.current.commit[:8]} was "
                    "interrupted while deploying. Continuing.",
                    flush=True,
                )

            if state.queue:
                in_queue_idx = next(
                    (i for i, entry in enumerate(state.queue) if entry.commit == sha),
                    None,
                )
                ahead = (
                    list(state.queue[:in_queue_idx])
                    if in_queue_idx is not None
                    else list(state.queue)
                )
                blocking = next(
                    (
                        entry
                        for entry in ahead
                        if not _is_ancestor(runner, settings.mayos_path, entry.commit, sha)
                    ),
                    None,
                )
                if blocking is not None:
                    updated, added = enqueue_commit(state, commit=sha, label=resolved_label)
                    if added:
                        try:
                            save_stage_state(settings.stage_state_dir, updated)
                            append_stage_log(
                                settings.stage_state_dir,
                                event="queued",
                                commit=sha,
                                label=resolved_label,
                            )
                        except StageStateError as exc:
                            raise StageError(str(exc)) from exc
                    status_word = "Queued" if added else "Already queued"
                    print(
                        f"{status_word} {sha[:8]} ({resolved_label}). "
                        f"Commit {blocking.commit[:8]} ({blocking.label}) goes first."
                    )
                    return 3
                covered_queue_commits = [entry.commit for entry in ahead]
                if in_queue_idx is not None:
                    covered_queue_commits.append(sha)

        # Inspect both checkouts for cleanliness BEFORE changing anything.
        checkout_paths = _unique_checkout_paths(server_path, web_path)
        snapshots = [_inspect_checkout(runner, path) for path in checkout_paths]

        moved_snapshots: list[_CheckoutSnapshot] = []
        deploying_saved = False
        started_at = utc_now_iso()
        try:
            for snap in snapshots:
                try:
                    resolve_commit(
                        runner,
                        snap.path,
                        sha,
                        timeout=STAGE_GIT_TIMEOUT_SECONDS,
                    )
                except CommitError as exc:
                    raise StageError(str(exc)) from exc
                moved_snapshots.append(snap)
                co_res = run_git(
                    runner,
                    ["checkout", "--quiet", "--detach", sha],
                    cwd=snap.path,
                    timeout=STAGE_GIT_TIMEOUT_SECONDS,
                )
                if not co_res.ok:
                    detail = (
                        co_res.stderr.strip() or f"git checkout exited with {co_res.returncode}"
                    )
                    raise StageError(f"Could not detach {snap.path} to {sha[:8]}: {detail}")

            deploying_current = StageCurrent(
                commit=sha,
                label=resolved_label,
                state="deploying",
                started_at=started_at,
            )
            state = StageState(version=state.version, current=deploying_current, queue=state.queue)
            try:
                save_stage_state(settings.stage_state_dir, state)
            except StageStateError as exc:
                raise StageError(str(exc)) from exc
            deploying_saved = True

            # Server half
            print("Deploying the staging server. This can take several minutes.", flush=True)
            srv_res = run_mayos_script(
                runner,
                server_path,
                "deploy/deploy_server.sh",
                ["staging", "up"],
                timeout=SERVER_DEPLOY_TIMEOUT_SECONDS,
            )
            if not srv_res.ok:
                _print_script_failure_tail(srv_res)
                return _handle_deploy_failure(
                    settings,
                    runner,
                    server_path=server_path,
                    state=state,
                    sha=sha,
                    label=resolved_label,
                    started_at=started_at,
                    failure_summary="The server deploy failed.",
                )

            print("Checking that the staging server is running the new commit...", flush=True)
            live_server_commit = _poll_server_commit(
                runner,
                f"{settings.staging_api_url}/readyz",
                sha,
                active_clock,
            )
            if live_server_commit is None:
                return _handle_deploy_failure(
                    settings,
                    runner,
                    server_path=server_path,
                    state=state,
                    sha=sha,
                    label=resolved_label,
                    started_at=started_at,
                    failure_summary="The staging server check failed.",
                )

            # Web half
            print(
                "Building and deploying the staging web app. This can take several minutes.",
                flush=True,
            )
            web_argv = [
                "env",
                f"PAGES_BRANCH={settings.stage_web_branch}",
                f"MAYOS_API_BASE_URL={settings.staging_api_url}",
                *settings.stage_web_shell,
                "scripts/deploy_web.sh",
            ]
            web_res = runner.run(
                web_argv,
                cwd=web_path,
                timeout=WEB_DEPLOY_TIMEOUT_SECONDS,
            )
            if not web_res.ok:
                _print_script_failure_tail(web_res)
                return _handle_deploy_failure(
                    settings,
                    runner,
                    server_path=server_path,
                    state=state,
                    sha=sha,
                    label=resolved_label,
                    started_at=started_at,
                    failure_summary="The web deploy failed.",
                )

            print("Checking that the staging web app is running the new commit...", flush=True)
            live_web_commit, web_dirty = _poll_web_build(
                runner,
                settings,
                sha,
                active_clock,
            )
            if live_web_commit is None:
                return _handle_deploy_failure(
                    settings,
                    runner,
                    server_path=server_path,
                    state=state,
                    sha=sha,
                    label=resolved_label,
                    started_at=started_at,
                    failure_summary="The staging web check failed.",
                )
            if web_dirty:
                print(
                    "Warning: staging web build.json reports dirty=true.",
                    file=sys.stderr,
                    flush=True,
                )

            # Switch-off time
            switches_off = "unknown"
            st_res = run_mayos_script(
                runner,
                server_path,
                "deploy/deploy_server.sh",
                ["staging", "status"],
                timeout=SCRIPT_TIMEOUT_SECONDS,
            )
            if st_res.ok:
                _, parsed_off = parse_staging_status(st_res.stdout)
                if parsed_off:
                    switches_off = parsed_off

            # Checklist
            checklist_result = create_checklist(
                settings,
                runner,
                sha=sha,
                label=resolved_label,
                explicit_tickets=validated_tickets,
                merge_base=gate.merge_base,
                date_str=date_str,
            )
            for warning in checklist_result.warnings:
                print(f"Warning: {warning}", file=sys.stderr, flush=True)
            for note in checklist_result.notes:
                print(note, flush=True)

            deployed_at = utc_now_iso()
            next_state = remove_commits_from_queue(state, covered_queue_commits)
            waiting_current = StageCurrent(
                commit=sha,
                label=resolved_label,
                state="waiting_for_check",
                started_at=started_at,
                deployed_at=deployed_at,
                server_commit=live_server_commit,
                web_commit=live_web_commit,
                checklist=str(checklist_result.path) if checklist_result.path else None,
                reviewed_at=None,
                note=None,
            )
            final_state = StageState(
                version=next_state.version,
                current=waiting_current,
                queue=next_state.queue,
            )

            print(f"Staging is ready for check: {sha[:8]} ({resolved_label})")
            print(f"  App:          {settings.staging_web_url}/app/")
            print(f"  API:          {settings.staging_api_url}")
            print(f"  Switches off: {switches_off}")
            print(f"  Checklist:    {checklist_result.path or 'not written'}")
            print("When finished checking, record the result with:")
            print("  release-runner stage --reviewed ok")
            print('  release-runner stage --reviewed problem --note "what went wrong"')

            try:
                save_stage_state(settings.stage_state_dir, final_state)
                append_stage_log(
                    settings.stage_state_dir,
                    event="staged",
                    commit=sha,
                    server_commit=live_server_commit,
                    web_commit=live_web_commit,
                    label=resolved_label,
                )
            except StageStateError as exc:
                print(
                    f"WARNING: Could not save the staging record ({exc}). "
                    f"True state: waiting_for_check for {sha[:8]} ({resolved_label}), "
                    f"server={live_server_commit}, web={live_web_commit}.",
                    file=sys.stderr,
                    flush=True,
                )
                return 1
            return 0
        except KeyboardInterrupt:
            if deploying_saved:
                print(
                    "\nInterrupted while staging. Putting checkouts back; "
                    "state left as 'deploying'.",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                print(
                    "\nInterrupted while staging. Putting checkouts back.",
                    file=sys.stderr,
                    flush=True,
                )
            return 130
        finally:
            for snap in reversed(moved_snapshots):
                _restore_checkout(runner, snap)
    finally:
        lock.release()


def record_review(
    settings: Settings,
    *,
    answer: str,
    note: str | None = None,
) -> int:
    """Record ``--reviewed ok|problem`` for the currently waiting staging version."""
    if answer not in {"ok", "problem"}:
        raise StageError("Value for --reviewed must be 'ok' or 'problem'.")

    try:
        lock = StageLock(settings.stage_state_dir)
        lock.acquire()
    except (StageLockError, StageStateError) as exc:
        raise StageError(str(exc)) from exc

    try:
        try:
            state = load_stage_state(settings.stage_state_dir)
        except StageStateError as exc:
            raise StageError(str(exc)) from exc

        if state.current is None or state.current.state != "waiting_for_check":
            raise StageError("No staging version is currently waiting for a check.")

        reviewed_at = utc_now_iso()
        updated_current = StageCurrent(
            commit=state.current.commit,
            label=state.current.label,
            state=answer,
            started_at=state.current.started_at,
            deployed_at=state.current.deployed_at,
            server_commit=state.current.server_commit,
            web_commit=state.current.web_commit,
            checklist=state.current.checklist,
            reviewed_at=reviewed_at,
            note=note,
        )
        new_state = StageState(
            version=state.version,
            current=updated_current,
            queue=state.queue,
        )
        try:
            save_stage_state(settings.stage_state_dir, new_state)
            append_stage_log(
                settings.stage_state_dir,
                event="reviewed",
                commit=state.current.commit,
                answer=answer,
                note=note,
            )
        except StageStateError as exc:
            raise StageError(str(exc)) from exc

        print(
            f"Recorded review '{answer}' for {state.current.commit[:8]} ({state.current.label}). "
            "Staging is now free."
        )
        if state.queue:
            nxt = state.queue[0]
            print(f"Next in queue: {nxt.commit[:8]} ({nxt.label})")
            print(f"Stage it with: release-runner stage {nxt.commit}")
        else:
            print("Staging queue is empty.")
        return 0
    finally:
        lock.release()


def drop_from_queue(
    settings: Settings,
    *,
    commit_prefix: str,
) -> int:
    """Remove a queued commit by unique 7+ hex prefix without calling git."""
    try:
        lock = StageLock(settings.stage_state_dir)
        lock.acquire()
    except (StageLockError, StageStateError) as exc:
        raise StageError(str(exc)) from exc

    try:
        try:
            state = load_stage_state(settings.stage_state_dir)
            new_state, removed = drop_queued_commit(state, commit_prefix)
            save_stage_state(settings.stage_state_dir, new_state)
            append_stage_log(
                settings.stage_state_dir,
                event="dropped",
                commit=removed.commit,
            )
        except StageStateError as exc:
            raise StageError(str(exc)) from exc
        print(f"Dropped {removed.commit[:8]} ({removed.label}) from the staging queue.")
        return 0
    finally:
        lock.release()


# ---------------------------------------------------------------------------
# Dry-run step planners
# ---------------------------------------------------------------------------


def plan_stage_commit_steps(
    settings: Settings,
    *,
    commit: str,
    label: str | None = None,
    tickets: str | None = None,
) -> list[str]:
    """Return the steps ``release-runner stage <commit>`` would run without executing them."""
    server_path, web_path, checklist_dir = _validate_stage_settings(settings)
    validated_commit = _validate_commit(commit)
    validated_tickets = _validate_tickets(tickets)
    if label is not None:
        _validate_label(label)
    resolved_label = label or validated_commit[:8]
    shell_str = " ".join(settings.stage_web_shell)
    tickets_note = (
        f"using explicit tickets {','.join(str(t) for t in validated_tickets)}"
        if validated_tickets is not None
        else "collecting ticket numbers from git history since production"
    )
    return [
        (
            f"Resolve commit {validated_commit} in {settings.mayos_path} "
            "(fetching all origin branches if needed)"
        ),
        (
            f"Check GitHub checks for {validated_commit} on {settings.github_repo} "
            f"({settings.check_image}, {settings.check_lint}, {settings.check_app}, "
            f"{settings.check_full_python}), falling back to server queue or identical-app "
            "ancestor when allowed"
        ),
        (
            f"Acquire exclusive lock {settings.stage_state_dir / 'staging.lock'} "
            "and check staging.json and queue order"
        ),
        (
            f"Verify clean git status in {server_path} and {web_path}, "
            f"then detach to {validated_commit}"
        ),
        (
            "Deploy staging server via bash "
            f"{(server_path / 'deploy/deploy_server.sh').as_posix()} staging up"
        ),
        f"Wait up to 60s for {settings.staging_api_url}/readyz to report {validated_commit}",
        (
            f"Deploy staging web in {web_path} via env PAGES_BRANCH={settings.stage_web_branch} "
            f"MAYOS_API_BASE_URL={settings.staging_api_url} {shell_str} scripts/deploy_web.sh"
        ),
        (
            f"Wait up to 60s for {settings.staging_web_url}/app/build.json?v={validated_commit} "
            f"to report {validated_commit} and api_base_url={settings.staging_api_url}"
        ),
        "Read staging switch-off time via deploy/deploy_server.sh staging status",
        (
            f"Write checklist in {checklist_dir} for label '{resolved_label}' "
            f"({tickets_note}) if not already present"
        ),
        (
            f"Save waiting_for_check state in {settings.stage_state_dir / 'staging.json'} "
            "and append staged event to staging-log.jsonl"
        ),
        "Restore stage checkouts to their previous branch or detached commit",
    ]


def plan_stage_reviewed_steps(
    settings: Settings,
    *,
    answer: str,
    note: str | None = None,
) -> list[str]:
    """Return the steps ``release-runner stage --reviewed`` would run."""
    if answer not in {"ok", "problem"}:
        raise StageError("Value for --reviewed must be 'ok' or 'problem'.")
    note_part = f" with note {note!r}" if note is not None else ""
    return [
        f"Acquire exclusive lock {settings.stage_state_dir / 'staging.lock'}",
        "Verify staging.json is in state 'waiting_for_check'",
        (
            f"Record review '{answer}'{note_part} in "
            f"{settings.stage_state_dir / 'staging.json'} and staging-log.jsonl"
        ),
        "Print the next queued commit and command to stage it, if any",
    ]


def plan_stage_drop_steps(
    settings: Settings,
    *,
    commit_prefix: str,
) -> list[str]:
    """Return the steps ``release-runner stage --drop`` would run."""
    validated_prefix = _validate_commit(commit_prefix)
    return [
        f"Acquire exclusive lock {settings.stage_state_dir / 'staging.lock'}",
        (
            f"Find unique queued commit matching '{validated_prefix}' in "
            f"{settings.stage_state_dir / 'staging.json'}"
        ),
        "Remove it from staging.json and append a 'dropped' event to staging-log.jsonl",
    ]
