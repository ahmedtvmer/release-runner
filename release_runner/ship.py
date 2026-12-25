"""Production ship, rollback, staging rehearsal, and resume flows."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from release_runner.checkouts import (
    CHECKOUT_GIT_TIMEOUT_SECONDS,
    FAILURE_TAIL_LINES,
    LIVE_CHECK_INTERVAL_SECONDS,
    LIVE_CHECK_TIMEOUT_SECONDS,
    CheckoutError,
    CheckoutSnapshot,
    check_web_build_once,
    detach_checkout,
    inspect_checkout,
    poll_server_commit,
    poll_web_build,
    print_script_failure_tail,
    restore_checkout,
    unique_checkout_paths,
)
from release_runner.commits import (
    FETCH_ALL_BRANCHES_REFSPEC,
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
from release_runner.deploy_client import (
    DeployConnectionError,
    DeployJobError,
    DeployJobUnknownError,
    install_deploy_scripts,
    list_jobs,
    read_health,
    start_job,
    wait_for_job,
)
from release_runner.logic_checks import LogicCheckError, record_logic_check, validate_override
from release_runner.release_log import ReleaseEntry, ReleaseLogError, append_entry, read_last_entry
from release_runner.runner import Runner, run_git
from release_runner.ship_checks import (
    SCHEMA_RECOVERY_STEPS,
    ReleaseReport,
    evaluate_production_gate,
    fetch_origin_master,
    format_release_summary,
    is_on_origin_master,
    kept_web_build_dir,
    read_ledger_schema_version,
    resolve_live_commit_40,
)
from release_runner.ship_state import (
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
    ship_state_path,
)
from release_runner.stage_state import (
    StageStateError,
    append_stage_log,
    load_stage_state,
    utc_now_iso,
)
from release_runner.status import HTTP_TIMEOUT_SECONDS, commits_match, fetch_commit
from release_runner.test_queue import Clock, SystemClock

WEB_DEPLOY_TIMEOUT_SECONDS = 2400.0
WATCH_DURATION_SECONDS = 300.0
WATCH_INTERVAL_SECONDS = 15.0
WATCH_PROGRESS_INTERVAL_SECONDS = 60.0
WATCH_OFFLINE_LIMIT_SECONDS = 600.0
WATCH_MAX_CONSECUTIVE_HTTP_FAILURES = 3
WATCH_MAX_CONSECUTIVE_SSH_FAILURES = 3
WATCH_MAX_CONSECUTIVE_SERVER_ERRORS = 3
MAX_TEXT_LENGTH = 500
VALID_FAIL_MODES = frozenset({"web", "health"})


class ShipError(Exception):
    """Refusal or bad input for ``release-runner ship`` or ``rollback`` (exit code 2)."""


@dataclass(frozen=True)
class DeployTarget:
    """Target environment parameters shared by production ship and staging rehearsal."""

    is_rehearsal: bool
    name: str
    deploy_kind: str
    rollback_kind: str
    container: str
    api_url: str
    web_url: str
    web_path: Path
    web_shell: tuple[str, ...]
    pages_branch: str
    log_path: Path


def _validate_urls_distinct(settings: Settings) -> None:
    if settings.staging_api_url.rstrip("/") == settings.prod_api_url.rstrip("/"):
        raise ShipError("Refusing to run: 'staging_api_url' equals 'prod_api_url'.")
    if settings.staging_web_url.rstrip("/") == settings.prod_web_url.rstrip("/"):
        raise ShipError("Refusing to run: 'staging_web_url' equals 'prod_web_url'.")


def validate_target(target: DeployTarget, settings: Settings) -> None:
    """Enforce production/staging separation invariants in one place."""
    _validate_urls_distinct(settings)
    if target.is_rehearsal:
        if target.deploy_kind != "staging":
            raise ShipError(
                f"Refusing rehearsal: deploy kind must be 'staging', got {target.deploy_kind!r}."
            )
        if target.rollback_kind != "staging":
            raise ShipError(
                f"Refusing rehearsal: rollback kind must be 'staging', "
                f"got {target.rollback_kind!r}."
            )
        if "staging" not in target.container.lower() or target.container == settings.prod_container:
            raise ShipError(
                f"Refusing rehearsal: container {target.container!r} must be a staging container."
            )
        if target.api_url.rstrip("/") == settings.prod_api_url.rstrip("/"):
            raise ShipError("Refusing rehearsal: api_url matches production.")
        if target.web_url.rstrip("/") == settings.prod_web_url.rstrip("/"):
            raise ShipError("Refusing rehearsal: web_url matches production.")
        if (
            target.pages_branch in FORBIDDEN_STAGE_WEB_BRANCHES
            or not STAGE_WEB_BRANCH_RE.fullmatch(target.pages_branch)
        ):
            raise ShipError(
                f"Refusing rehearsal: invalid pages_branch {target.pages_branch!r}."
            )
        if target.log_path.resolve() == settings.release_log_path.resolve():
            raise ShipError("Refusing rehearsal: log_path must not be the production release log.")
    else:
        if target.deploy_kind != "pull":
            raise ShipError(
                f"Invalid production deploy kind {target.deploy_kind!r}: expected 'pull'."
            )
        if target.rollback_kind != "rollback":
            raise ShipError(
                f"Invalid production rollback kind {target.rollback_kind!r}: expected 'rollback'."
            )
        if "staging" in target.container.lower():
            raise ShipError(
                f"Refusing production release: container {target.container!r} contains 'staging'."
            )
        if target.pages_branch != "main":
            raise ShipError(
                f"Refusing production release: pages_branch must be 'main', "
                f"got {target.pages_branch!r}."
            )


def build_production_target(settings: Settings) -> DeployTarget:
    """Validate production ship settings and return a ``DeployTarget``."""
    _validate_urls_distinct(settings)
    if settings.ship_web_path is None:
        raise ShipError("Missing required setting 'ship_web_path' in config.toml.")
    target = DeployTarget(
        is_rehearsal=False,
        name="production",
        deploy_kind="pull",
        rollback_kind="rollback",
        container=settings.prod_container,
        api_url=settings.prod_api_url,
        web_url=settings.prod_web_url,
        web_path=settings.ship_web_path,
        web_shell=settings.ship_web_shell,
        pages_branch="main",
        log_path=settings.release_log_path,
    )
    validate_target(target, settings)
    return target


def build_staging_target(settings: Settings) -> DeployTarget:
    """Validate staging rehearsal settings and return a ``DeployTarget``."""
    _validate_urls_distinct(settings)
    if settings.stage_web_path is None:
        raise ShipError("Missing required setting 'stage_web_path' in config.toml.")
    target = DeployTarget(
        is_rehearsal=True,
        name="staging",
        deploy_kind="staging",
        rollback_kind="staging",
        container=settings.staging_container,
        api_url=settings.staging_api_url,
        web_url=settings.staging_web_url,
        web_path=settings.stage_web_path,
        web_shell=settings.stage_web_shell,
        pages_branch=settings.stage_web_branch,
        log_path=rehearsal_log_path(settings.release_log_path),
    )
    validate_target(target, settings)
    return target


def _validate_commit(raw: str) -> str:
    try:
        return validate_commit_input(raw)
    except CommitError as exc:
        raise ShipError(str(exc)) from exc


def _validate_text(text: str, *, flag: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise ShipError(f"{flag} must not be blank.")
    if len(text) > MAX_TEXT_LENGTH:
        raise ShipError(f"{flag} must be at most {MAX_TEXT_LENGTH} characters.")
    return text.strip()


def _validate_logic_override(text: str | None) -> str | None:
    try:
        return validate_override(text)
    except LogicCheckError as exc:
        raise ShipError(str(exc)) from exc


def _record_logic_check(settings: Settings, report: ReleaseReport) -> None:
    if report.logic is None:
        return
    try:
        record_logic_check(settings, report.commit, report.logic, command="ship")
    except StageStateError as exc:
        raise ShipError(str(exc)) from exc


def _validate_fail_mode(fail_mode: str | None) -> str | None:
    if fail_mode is None:
        return None
    if fail_mode not in VALID_FAIL_MODES:
        raise ShipError(f"Invalid --fail value {fail_mode!r}: must be 'web' or 'health'.")
    return fail_mode


def _ensure_no_unfinished_operation(
    state_dir: Path,
    *,
    allow_ship_rollback_phases: bool = False,
) -> ShipState | None:
    try:
        existing = load_ship_state(state_dir)
    except ShipStateError as exc:
        raise ShipError(str(exc)) from exc
    if existing is not None and existing.phase != "done":
        if (
            allow_ship_rollback_phases
            and existing.operation == "ship"
            and existing.phase in {"web", "watching"}
        ):
            return existing
        raise ShipError(
            f"An unfinished {existing.operation} for {existing.commit[:8]} is in phase "
            f"'{existing.phase}'. Continue it with: release-runner ship --resume"
        )
    return None


def _ensure_commit_pushed(runner: Runner, repo_path: Path, sha: str) -> None:
    """Verify ``sha`` is reachable from at least one remote branch."""
    res = run_git(
        runner,
        ["branch", "-r", "--contains", sha],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if res.ok and res.stdout.strip():
        return
    run_git(
        runner,
        ["fetch", "--quiet", "origin", FETCH_ALL_BRANCHES_REFSPEC],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    res = run_git(
        runner,
        ["branch", "-r", "--contains", sha],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok or not res.stdout.strip():
        raise ShipError(f"Commit {sha[:8]} is not on any remote branch. Push it first.")


def _fetch_commit_status(runner: Runner, url: str) -> tuple[str | None, bool, str]:
    """Fetch a JSON commit endpoint, distinguishing no-answer from an HTTP response."""
    response = runner.http_get(url, timeout=HTTP_TIMEOUT_SECONDS)
    if response.status is None:
        return None, False, "no answer"
    if not response.ok:
        return None, True, f"HTTP {response.status}"
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError:
        return None, True, "invalid JSON"
    if not isinstance(payload, dict):
        return None, True, "unexpected JSON"
    commit = payload.get("commit")
    if isinstance(commit, str) and commit.strip():
        cleaned = commit.strip()
        return cleaned, True, cleaned[:8]
    return None, True, "missing commit"


def _save_state_or_raise(state_dir: Path, state: ShipState) -> None:
    try:
        save_ship_state(state_dir, state)
    except ShipStateError as exc:
        raise ShipError(str(exc)) from exc


def _append_log_best_effort(log_path: Path, entry: ReleaseEntry) -> None:
    try:
        append_entry(log_path, entry)
    except OSError as exc:
        print(
            f"WARNING: Could not write release log {log_path} ({exc}). "
            f"Result '{entry.result}' for {entry.commit[:8]} stands.",
            file=sys.stderr,
            flush=True,
        )


def _append_rehearsed_event_best_effort(settings: Settings, sha: str, result: str) -> None:
    try:
        append_stage_log(
            settings.stage_state_dir,
            event="rehearsed",
            commit=sha,
            result=result,
        )
    except StageStateError as exc:
        print(
            f"WARNING: Could not append rehearsed event to staging-log.jsonl ({exc}).",
            file=sys.stderr,
            flush=True,
        )


def _print_job_output_tail(job: dict[str, Any] | None) -> None:
    if not isinstance(job, dict):
        return
    tail = job.get("output_tail")
    if not isinstance(tail, list) or not tail:
        return
    lines = [str(item) for item in tail[-FAILURE_TAIL_LINES:]]
    print("Last lines of server job output:", file=sys.stderr, flush=True)
    for line in lines:
        print(f"  {line}", file=sys.stderr, flush=True)


def _format_job_failure(label: str, job_id: str, view: dict[str, Any]) -> str:
    base = f"{label} {job_id} finished with result {view.get('result')!r}"
    raw_reason = view.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        return f"{base}: {raw_reason.strip()}"
    return f"{base}."


def _print_recovery_steps(headline: str) -> None:
    print(headline, file=sys.stderr, flush=True)
    for line in SCHEMA_RECOVERY_STEPS:
        print(line, file=sys.stderr, flush=True)


def _record_entry(
    target: DeployTarget,
    state: ShipState,
    *,
    result: str,
    server_commit: str | None,
    web_commit: str | None,
    rollback: bool = False,
    reason: str | None = None,
) -> None:
    entry = ReleaseEntry(
        commit=state.commit,
        tickets=state.tickets,
        approval_text=state.approval_text,
        approval_time=state.approval_time,
        started_at=state.started_at,
        ended_at=utc_now_iso(),
        result=result,
        rollback=rollback,
        previous_server_commit=state.previous_server_commit,
        previous_web_commit=state.previous_web_commit,
        server_commit=server_commit,
        web_commit=web_commit,
        reason=reason if reason is not None else state.reason,
        logic_override=state.logic_override,
    )
    _append_log_best_effort(target.log_path, entry)


def _run_web_deploy(
    settings: Settings,
    runner: Runner,
    target: DeployTarget,
    *,
    checkout_sha: str,
    verify_sha: str,
    clock: Clock,
    redeploy_commit: str | None = None,
) -> tuple[bool, str | None, str]:
    """Detach ``target.web_path``, run ``scripts/deploy_web.sh``, verify ``build.json``."""
    validate_target(target, settings)
    try:
        snapshot: CheckoutSnapshot = inspect_checkout(
            runner, target.web_path, timeout=CHECKOUT_GIT_TIMEOUT_SECONDS
        )
    except CheckoutError as exc:
        return False, None, str(exc)

    moved = False

    def _mark_moved() -> None:
        nonlocal moved
        moved = True

    try:
        try:
            detach_checkout(
                runner,
                target.web_path,
                checkout_sha,
                timeout=CHECKOUT_GIT_TIMEOUT_SECONDS,
                before_checkout=_mark_moved,
            )
        except CheckoutError as exc:
            return False, None, str(exc)

        argv = [
            "env",
            f"PAGES_BRANCH={target.pages_branch}",
            f"MAYOS_API_BASE_URL={target.api_url}",
            *target.web_shell,
            "scripts/deploy_web.sh",
        ]
        if redeploy_commit is not None:
            argv.extend(["--redeploy", redeploy_commit])

        res = runner.run(argv, cwd=target.web_path, timeout=WEB_DEPLOY_TIMEOUT_SECONDS)
        if not res.ok:
            print_script_failure_tail(res, max_lines=FAILURE_TAIL_LINES)
            detail = res.stderr.strip() or f"deploy_web.sh exited with code {res.returncode}"
            return False, None, f"Web deploy script failed: {detail}"

        live_web, dirty = poll_web_build(
            runner,
            target.web_url,
            target.api_url,
            verify_sha,
            clock,
            timeout=LIVE_CHECK_TIMEOUT_SECONDS,
            interval=LIVE_CHECK_INTERVAL_SECONDS,
        )
        if live_web is None:
            return (
                False,
                None,
                f"Web build check failed: {target.web_url}/app/build.json did not report "
                f"{verify_sha[:8]} with api_base_url={target.api_url} within 60 seconds.",
            )
        if dirty:
            print("Warning: web build.json reports dirty=true.", file=sys.stderr, flush=True)
        return True, live_web, ""
    finally:
        if moved:
            restore_checkout(runner, snapshot, timeout=CHECKOUT_GIT_TIMEOUT_SECONDS)


def _find_matching_job(
    jobs: list[dict[str, Any]],
    *,
    kind: str,
    commit: str,
    known_job_ids: tuple[str, ...],
) -> dict[str, Any] | None:
    known = set(known_job_ids)
    for job in jobs:
        job_id = job.get("id")
        if not isinstance(job_id, str) or job_id in known:
            continue
        if job.get("kind") != kind or str(job.get("commit") or "").lower() != commit.lower():
            continue
        return job
    return None


def _poll_both_match(
    runner: Runner,
    target: DeployTarget,
    sha: str,
    clock: Clock,
) -> tuple[str, str]:
    """Poll server and web endpoints for up to 60s to verify both match ``sha``.

    Returns ``("matched", "")``, ``("mismatch", reason)``, or ``("no_answer", "")``.
    """
    server_url = f"{target.api_url}/readyz"
    web_url = f"{target.web_url}/app/build.json?v={sha}"
    start = clock.monotonic()
    last_server: str | None = None
    last_web: str | None = None
    while True:
        live_server = fetch_commit(runner, server_url)
        live_web = fetch_commit(runner, web_url)
        last_server = live_server
        last_web = live_web
        if (
            commits_match(live_server, sha) is True
            and commits_match(live_web, sha) is True
            and commits_match(live_server, live_web) is True
        ):
            return "matched", ""
        if (clock.monotonic() - start) >= LIVE_CHECK_TIMEOUT_SECONDS:
            break
        clock.sleep(LIVE_CHECK_INTERVAL_SECONDS)

    server_wrong = last_server is not None and commits_match(last_server, sha) is False
    web_wrong = last_web is not None and commits_match(last_web, sha) is False
    if server_wrong or web_wrong:
        return (
            "mismatch",
            f"Server and web commits do not match {sha[:8]} "
            f"(server={last_server or 'unknown'}, web={last_web or 'unknown'}).",
        )
    return "no_answer", ""


def _rollback_targets(state: ShipState) -> tuple[str, str, str]:
    """Return ``(target_server, target_web, script_commit)`` for rollback phases."""
    script_commit = state.script_commit or state.commit
    if state.operation == "rollback":
        target_server = state.commit
        target_web = state.target_web_commit or state.commit
    else:
        target_server = state.previous_server_commit
        target_web = state.previous_web_commit
    return target_server, target_web, script_commit


def _run_rollback_phases(
    settings: Settings,
    runner: Runner,
    target: DeployTarget,
    state: ShipState,
    *,
    clock: Clock,
    start_phase: str = "rolling_back_server",
    auto_reason: str | None = None,
    resuming: bool = False,
) -> tuple[str, ShipState, str | None, str | None]:
    """Run server rollback and web rollback; continue web even if server fails.

    Returns ``(status, state, final_server, final_web)`` where ``status`` is
    ``"ok"``, ``"failed"``, or ``"unknown"`` (job state unknown; keep phase for resume).
    """
    validate_target(target, settings)
    target_server, target_web, script_commit = _rollback_targets(state)

    server_ok = True
    server_err = ""
    web_ok = True
    web_err = ""

    # Step 1: Server rollback
    if start_phase == "rolling_back_server":
        state = replace(state, phase="rolling_back_server")
        _save_state_or_raise(settings.stage_state_dir, state)

        live_server = fetch_commit(runner, f"{target.api_url}/readyz")
        if commits_match(live_server, target_server) is True:
            print(
                f"Server already runs {target_server[:8]}; skipping server rollback.",
                flush=True,
            )
        else:
            job_id = state.rollback_job_id
            if job_id is None and resuming:
                try:
                    install_deploy_scripts(settings, runner)
                    existing_jobs = list_jobs(settings, runner)
                except DeployJobError as exc:
                    print(
                        f"Could not check server rollback jobs ({exc}). State is unknown; "
                        "the job may still be running. Continue with: "
                        "release-runner ship --resume",
                        file=sys.stderr,
                        flush=True,
                    )
                    return "unknown", state, live_server, None
                matched = _find_matching_job(
                    existing_jobs,
                    kind=target.rollback_kind,
                    commit=target_server,
                    known_job_ids=state.known_job_ids,
                )
                if matched is not None and isinstance(matched.get("id"), str):
                    job_id = matched["id"]
                    state = replace(state, rollback_job_id=job_id)
                    _save_state_or_raise(settings.stage_state_dir, state)

            if job_id is None:
                print(
                    f"Rolling back {target.name} server to {target_server[:8]}...",
                    flush=True,
                )
                try:
                    if target.is_rehearsal:
                        job = start_job(
                            settings,
                            runner,
                            kind=target.rollback_kind,
                            commit=target_server,
                            container=target.container,
                            clock=clock,
                        )
                    else:
                        job = start_job(
                            settings,
                            runner,
                            kind=target.rollback_kind,
                            commit=target_server,
                            container=target.container,
                            script_commit=script_commit,
                            clock=clock,
                        )
                    job_id = str(job["id"])
                    state = replace(state, rollback_job_id=job_id)
                    _save_state_or_raise(settings.stage_state_dir, state)
                except DeployJobUnknownError as exc:
                    print(
                        f"{exc}\nServer rollback state is unknown; the job may still be running. "
                        "Continue with: release-runner ship --resume",
                        file=sys.stderr,
                        flush=True,
                    )
                    return "unknown", state, live_server, None
                except DeployJobError as exc:
                    server_ok = False
                    server_err = f"Could not start server rollback job: {exc}"

            if server_ok and job_id is not None:
                try:
                    finished = wait_for_job(settings, runner, job_id, clock=clock)
                except DeployJobError as exc:
                    print(
                        f"Could not finish waiting for rollback job {job_id} ({exc}). "
                        "State is unknown; the job may still be running. Continue with: "
                        "release-runner ship --resume",
                        file=sys.stderr,
                        flush=True,
                    )
                    return "unknown", state, live_server, None
                if finished.get("status") != "finished":
                    print(
                        f"Rollback job {job_id} has unknown status {finished.get('status')!r}; "
                        "it may still be running. Continue with: release-runner ship --resume",
                        file=sys.stderr,
                        flush=True,
                    )
                    return "unknown", state, live_server, None
                if finished.get("result") != "succeeded":
                    server_ok = False
                    server_err = _format_job_failure("Server rollback job", job_id, finished)
                    _print_job_output_tail(finished)
                else:
                    polled = poll_server_commit(
                        runner,
                        f"{target.api_url}/readyz",
                        target_server,
                        clock,
                        timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                        interval=LIVE_CHECK_INTERVAL_SECONDS,
                    )
                    if polled is None:
                        server_ok = False
                        server_err = (
                            f"Server /readyz did not report {target_server[:8]} "
                            "within 60 seconds."
                        )

    # Step 2: Web rollback (runs even if server rollback failed)
    state = replace(state, phase="rolling_back_web")
    _save_state_or_raise(settings.stage_state_dir, state)

    live_web_now, _ = check_web_build_once(runner, target.web_url, target.api_url, target_web)
    if live_web_now is not None:
        print(
            f"Web app already runs {target_web[:8]}; skipping web rollback.",
            flush=True,
        )
    else:
        print(f"Rolling back {target.name} web app to {target_web[:8]}...", flush=True)
        web_ok, _live_web, web_err = _run_web_deploy(
            settings,
            runner,
            target,
            checkout_sha=script_commit,
            verify_sha=target_web,
            clock=clock,
            redeploy_commit=target_web,
        )

    final_server = fetch_commit(runner, f"{target.api_url}/readyz")
    final_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={target_web}")

    if server_ok and web_ok:
        state = replace(state, phase="done", failure=auto_reason or state.failure)
        _save_state_or_raise(settings.stage_state_dir, state)
        return "ok", state, final_server, final_web

    problems = [p for p in (server_err, web_err) if p]
    failure_text = "; ".join(problems) or "Rollback failed."
    state = replace(state, phase="done", failure=failure_text)
    _save_state_or_raise(settings.stage_state_dir, state)

    print(f"Rollback failed: {failure_text}", file=sys.stderr, flush=True)
    print(f"  Live server commit: {final_server or 'unknown'}", file=sys.stderr, flush=True)
    print(f"  Live web commit:    {final_web or 'unknown'}", file=sys.stderr, flush=True)
    print("Finish the rollback by hand:", file=sys.stderr, flush=True)
    print(f"  deploy/deploy_server.sh rollback {target_server}", file=sys.stderr, flush=True)
    print(f"  scripts/deploy_web.sh --redeploy {target_web}", file=sys.stderr, flush=True)
    return "failed", state, final_server, final_web


def _handle_auto_rollback(
    settings: Settings,
    runner: Runner,
    target: DeployTarget,
    state: ShipState,
    *,
    reason: str,
    clock: Clock,
    fail_mode: str | None = None,
) -> int:
    """Automatically roll back after a failed match/watch check, unless schema rose."""
    print(f"Release check failed: {reason}", file=sys.stderr, flush=True)
    if state.new_schema > state.old_schema:
        _print_recovery_steps(
            f"Automatic rollback is NOT possible because the ledger schema rose from "
            f"{state.old_schema} to {state.new_schema}."
        )
        live_server = fetch_commit(runner, f"{target.api_url}/readyz")
        live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={state.commit}")
        done_state = replace(state, phase="done", failure=reason)
        _save_state_or_raise(settings.stage_state_dir, done_state)
        _record_entry(
            target,
            done_state,
            result="needs_attention",
            server_commit=live_server,
            web_commit=live_web,
            rollback=False,
            reason=reason,
        )
        return 1

    known_ids = state.known_job_ids
    if state.job_id and state.job_id not in known_ids:
        known_ids = (*known_ids, state.job_id)
    rb_state = replace(state, known_job_ids=known_ids)
    rb_status, done_state, live_server, live_web = _run_rollback_phases(
        settings,
        runner,
        target,
        rb_state,
        clock=clock,
        start_phase="rolling_back_server",
        auto_reason=reason,
        resuming=False,
    )
    if rb_status == "unknown":
        return 1
    if rb_status == "ok":
        _record_entry(
            target,
            done_state,
            result="rolled_back",
            server_commit=live_server,
            web_commit=live_web,
            rollback=False,
            reason=reason,
        )
        print(
            f"Rolled back {target.name} to server {state.previous_server_commit[:8]} "
            f"and web {state.previous_web_commit[:8]}.",
            flush=True,
        )
        if target.is_rehearsal and fail_mode == "health":
            print(
                "Rehearsal passed: health failure triggered automatic rollback and both parts "
                "returned to the previous version.",
                flush=True,
            )
            return 0
        return 1

    _record_entry(
        target,
        done_state,
        result="rollback_failed",
        server_commit=live_server,
        web_commit=live_web,
        rollback=False,
        reason=done_state.failure,
    )
    return 1


def _watch_release(
    settings: Settings,
    runner: Runner,
    target: DeployTarget,
    state: ShipState,
    *,
    clock: Clock,
    fail_mode: str | None = None,
) -> tuple[str, str]:
    """Watch container health and HTTP endpoints for 5 minutes.

    Returns ``(outcome, detail)`` where ``outcome`` is one of:
    - ``"healthy"``: 5 minutes of healthy checks passed.
    - ``"unhealthy"``: a health or repeated HTTP check failed (triggers rollback).
    - ``"stop_watching"``: offline 10 minutes or 3 consecutive SSH-only failures (keep phase).
    """
    if fail_mode == "health":
        return "unhealthy", "deliberate failure (rehearsal)"

    sha = state.commit
    healthy_elapsed = 0.0
    offline_elapsed = 0.0
    offline_notified = False
    consecutive_http_failures = 0
    consecutive_ssh_failures = 0
    consecutive_server_errors = 0
    last_progress_at: float | None = None

    baseline_container_id: str | None = None
    baseline_restarts: int | None = None
    container_started_at: str = state.started_at

    print(
        f"Watching {target.name} ({sha[:8]}) for 5 minutes...",
        flush=True,
    )

    while True:
        ssh_state = "ok"
        health: dict[str, Any] | None = None
        ssh_error = ""
        try:
            health = read_health(
                settings,
                runner,
                container=target.container,
                since=container_started_at,
                baseline_job=state.job_id,
            )
        except DeployConnectionError as exc:
            ssh_state = "disconnected"
            ssh_error = str(exc)
        except DeployJobError as exc:
            ssh_state = "server_error"
            ssh_error = str(exc)

        live_server, server_answered, server_summary = _fetch_commit_status(
            runner, f"{target.api_url}/readyz"
        )
        live_web, web_answered, web_summary = _fetch_commit_status(
            runner, f"{target.web_url}/app/build.json?v={sha}"
        )
        any_http_answered = server_answered or web_answered
        http_ok = (
            commits_match(live_server, sha) is True
            and commits_match(live_web, sha) is True
        )

        # Case 1: SSH could not connect AND neither HTTP request got any answer -> offline.
        if ssh_state == "disconnected" and not any_http_answered:
            if not offline_notified:
                offline_notified = True
                print(
                    "Both SSH and HTTP failed to connect; this PC appears offline. "
                    "Not counting this time.",
                    flush=True,
                )
            if offline_elapsed >= WATCH_OFFLINE_LIMIT_SECONDS:
                return (
                    "stop_watching",
                    "Offline for 10 minutes while watching. Run 'release-runner ship --resume' "
                    "when back online.",
                )
            clock.sleep(WATCH_INTERVAL_SECONDS)
            offline_elapsed += WATCH_INTERVAL_SECONDS
            continue

        offline_elapsed = 0.0
        offline_notified = False

        # Case 2: SSH could not connect, but at least one HTTP endpoint answered.
        if ssh_state == "disconnected":
            if http_ok:
                consecutive_http_failures = 0
            else:
                consecutive_http_failures += 1
            consecutive_ssh_failures += 1
            if consecutive_ssh_failures >= WATCH_MAX_CONSECUTIVE_SSH_FAILURES:
                return (
                    "stop_watching",
                    f"SSH could not connect {WATCH_MAX_CONSECUTIVE_SSH_FAILURES} times in a row "
                    f"({ssh_error}); live endpoints answered server={server_summary}, "
                    f"web={web_summary}. Cannot watch; run 'release-runner ship --resume'.",
                )
            clock.sleep(WATCH_INTERVAL_SECONDS)
            continue

        consecutive_ssh_failures = 0

        # Case 3: Server answered with an error (e.g. container not found, unreadable JSON).
        if ssh_state == "server_error":
            consecutive_server_errors += 1
            if http_ok:
                consecutive_http_failures = 0
            else:
                consecutive_http_failures += 1
            if consecutive_server_errors >= WATCH_MAX_CONSECUTIVE_SERVER_ERRORS:
                return (
                    "unhealthy",
                    f"Server health check returned an error "
                    f"{WATCH_MAX_CONSECUTIVE_SERVER_ERRORS} times in a row ({ssh_error}).",
                )
            if consecutive_http_failures >= WATCH_MAX_CONSECUTIVE_HTTP_FAILURES:
                return (
                    "unhealthy",
                    f"Live HTTP check failed {WATCH_MAX_CONSECUTIVE_HTTP_FAILURES} times in "
                    f"a row (server={server_summary}, web={web_summary}).",
                )
            clock.sleep(WATCH_INTERVAL_SECONDS)
            continue

        consecutive_server_errors = 0
        assert health is not None

        # Check container health immediately (any problem fails at once).
        if not health["running"]:
            return "unhealthy", f"Container {target.container} is not running."

        if baseline_container_id is None:
            baseline_container_id = str(health["container_id"])
            baseline_restarts = int(health["restarts"])
            container_started_at = str(health["started_at"])
        else:
            if str(health["container_id"]) != baseline_container_id:
                return (
                    "unhealthy",
                    f"Container {target.container} changed container_id "
                    f"({baseline_container_id} -> {health['container_id']}).",
                )
            if int(health["restarts"]) != baseline_restarts:
                return (
                    "unhealthy",
                    f"Container {target.container} restarted "
                    f"(restarts {baseline_restarts} -> {health['restarts']}).",
                )

        new_errors = health["new_errors"]
        if new_errors:
            formatted = ", ".join(
                f"{entry['signature']} (count={entry['count']})" for entry in new_errors
            )
            return "unhealthy", f"New container error(s) detected: {formatted}."

        # Check HTTP (3 wrong or missing answers in a row fail).
        if not http_ok:
            consecutive_http_failures += 1
            if consecutive_http_failures >= WATCH_MAX_CONSECUTIVE_HTTP_FAILURES:
                return (
                    "unhealthy",
                    f"Live HTTP check failed {WATCH_MAX_CONSECUTIVE_HTTP_FAILURES} times in a row "
                    f"(server={server_summary}, web={web_summary}).",
                )
            clock.sleep(WATCH_INTERVAL_SECONDS)
            continue

        consecutive_http_failures = 0

        if healthy_elapsed >= WATCH_DURATION_SECONDS:
            return "healthy", ""

        if (
            last_progress_at is None
            or (healthy_elapsed - last_progress_at) >= WATCH_PROGRESS_INTERVAL_SECONDS
        ):
            last_progress_at = healthy_elapsed
            mins = int(healthy_elapsed) // 60
            secs = int(healthy_elapsed) % 60
            print(
                f"Watch healthy [{mins}m {secs:02d}s / 5m 00s]: "
                f"{target.container} running, 0 new errors.",
                flush=True,
            )

        clock.sleep(WATCH_INTERVAL_SECONDS)
        healthy_elapsed += WATCH_INTERVAL_SECONDS


def _run_release_from_state(
    settings: Settings,
    runner: Runner,
    target: DeployTarget,
    state: ShipState,
    *,
    clock: Clock,
    fail_mode: str | None = None,
    resuming: bool = False,
) -> int:
    """Execute or resume a release/rehearsal state machine from ``state.phase``."""
    validate_target(target, settings)
    sha = state.commit

    try:
        # Phase: starting_server
        if state.phase == "starting_server":
            if resuming:
                try:
                    install_deploy_scripts(settings, runner)
                    jobs = list_jobs(settings, runner)
                except DeployJobError as exc:
                    print(
                        f"Could not list server jobs while resuming ({exc}). "
                        "Try 'release-runner ship --resume' again.",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 1
                matched = _find_matching_job(
                    jobs,
                    kind=target.deploy_kind,
                    commit=sha,
                    known_job_ids=state.known_job_ids,
                )
                if matched is not None and isinstance(matched.get("id"), str):
                    state = replace(state, job_id=matched["id"], phase="server")
                    _save_state_or_raise(settings.stage_state_dir, state)
                else:
                    live_server = fetch_commit(runner, f"{target.api_url}/readyz")
                    live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
                    if commits_match(live_server, state.previous_server_commit) is True:
                        msg = (
                            f"No server deploy job was started; {target.name} still runs "
                            f"the previous version ({state.previous_server_commit[:8]})."
                        )
                        print(msg, file=sys.stderr, flush=True)
                        done_state = replace(state, phase="done", failure=msg)
                        _save_state_or_raise(settings.stage_state_dir, done_state)
                        _record_entry(
                            target,
                            done_state,
                            result="failed",
                            server_commit=live_server,
                            web_commit=live_web,
                            reason=msg,
                        )
                        return 1
                    msg = (
                        f"No server deploy job was found and {target.name} server state "
                        f"is unexpected ({live_server or 'unknown'})."
                    )
                    _print_recovery_steps(msg)
                    done_state = replace(state, phase="done", failure=msg)
                    _save_state_or_raise(settings.stage_state_dir, done_state)
                    _record_entry(
                        target,
                        done_state,
                        result="needs_attention",
                        server_commit=live_server,
                        web_commit=live_web,
                        reason=msg,
                    )
                    return 1
            else:
                print(
                    f"Starting {target.name} server deploy for {sha[:8]}...",
                    flush=True,
                )
                try:
                    job = start_job(
                        settings,
                        runner,
                        kind=target.deploy_kind,
                        commit=sha,
                        container=target.container,
                        clock=clock,
                    )
                except DeployJobUnknownError as exc:
                    print(
                        f"{exc}\nServer deploy state is unknown; the job may still be running. "
                        "Keep phase 'starting_server'; run 'release-runner ship --resume' to "
                        "check and continue.",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 1
                except DeployJobError as exc:
                    err_text = str(exc)
                    live_server = fetch_commit(runner, f"{target.api_url}/readyz")
                    live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
                    if commits_match(live_server, state.previous_server_commit) is True:
                        print(
                            f"{target.name.capitalize()} still runs the previous version "
                            f"({state.previous_server_commit[:8]}). Reason: {err_text}",
                            file=sys.stderr,
                            flush=True,
                        )
                        done_state = replace(state, phase="done", failure=err_text)
                        _save_state_or_raise(settings.stage_state_dir, done_state)
                        _record_entry(
                            target,
                            done_state,
                            result="failed",
                            server_commit=live_server,
                            web_commit=live_web,
                            reason=err_text,
                        )
                        return 1
                    _print_recovery_steps(f"Server deploy start failed: {err_text}")
                    done_state = replace(state, phase="done", failure=err_text)
                    _save_state_or_raise(settings.stage_state_dir, done_state)
                    _record_entry(
                        target,
                        done_state,
                        result="needs_attention",
                        server_commit=live_server,
                        web_commit=live_web,
                        reason=err_text,
                    )
                    return 1

                state = replace(state, job_id=str(job["id"]), phase="server")
                _save_state_or_raise(settings.stage_state_dir, state)

        # Phase: server
        if state.phase == "server":
            if state.job_id is None:
                raise ShipError("ship.json is in phase 'server' without a job_id.")
            try:
                finished_job = wait_for_job(settings, runner, state.job_id, clock=clock)
            except DeployJobError as exc:
                print(
                    f"Could not finish waiting for server job {state.job_id} ({exc}). "
                    "The job state is unknown and it may still be running on the server. "
                    "Continue with: release-runner ship --resume",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

            if finished_job.get("status") != "finished":
                print(
                    f"Server job {state.job_id} returned non-finished status "
                    f"{finished_job.get('status')!r}. The job state is unknown and it may still "
                    "be running. Continue with: release-runner ship --resume",
                    file=sys.stderr,
                    flush=True,
                )
                return 1

            server_ok = False
            fail_reason = ""
            if finished_job.get("result") == "succeeded":
                polled = poll_server_commit(
                    runner,
                    f"{target.api_url}/readyz",
                    sha,
                    clock,
                    timeout=LIVE_CHECK_TIMEOUT_SECONDS,
                    interval=LIVE_CHECK_INTERVAL_SECONDS,
                )
                if polled is not None:
                    server_ok = True
                else:
                    fail_reason = f"Server /readyz did not report {sha[:8]} within 60 seconds."
            else:
                fail_reason = _format_job_failure(
                    "Server deploy job", state.job_id, finished_job
                )

            if not server_ok:
                live_server = fetch_commit(runner, f"{target.api_url}/readyz")
                live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
                if commits_match(live_server, state.previous_server_commit) is True:
                    print(
                        f"{target.name.capitalize()} still runs the previous version "
                        f"({state.previous_server_commit[:8]}). Reason: {fail_reason}",
                        file=sys.stderr,
                        flush=True,
                    )
                    _print_job_output_tail(finished_job)
                    done_state = replace(state, phase="done", failure=fail_reason)
                    _save_state_or_raise(settings.stage_state_dir, done_state)
                    _record_entry(
                        target,
                        done_state,
                        result="failed",
                        server_commit=live_server,
                        web_commit=live_web,
                        reason=fail_reason,
                    )
                    return 1
                _print_recovery_steps(
                    f"Server deploy failed ({fail_reason}) and live server is "
                    f"{live_server or 'unknown'} (not the previous version)."
                )
                _print_job_output_tail(finished_job)
                done_state = replace(state, phase="done", failure=fail_reason)
                _save_state_or_raise(settings.stage_state_dir, done_state)
                _record_entry(
                    target,
                    done_state,
                    result="needs_attention",
                    server_commit=live_server,
                    web_commit=live_web,
                    reason=fail_reason,
                )
                return 1

            state = replace(state, phase="web")
            _save_state_or_raise(settings.stage_state_dir, state)

        # Late-resume guard before continuing web or watching.
        if resuming and state.phase in {"web", "watching"}:
            live_server_now = fetch_commit(runner, f"{target.api_url}/readyz")
            if live_server_now is not None and commits_match(live_server_now, sha) is False:
                live_web_now = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
                msg = (
                    f"Refusing to resume {state.operation} for {sha[:8]}: {target.name} server "
                    f"now runs {live_server_now} (deployed in between). Nothing was changed."
                )
                print(msg, file=sys.stderr, flush=True)
                done_state = replace(state, phase="done", failure=msg)
                _save_state_or_raise(settings.stage_state_dir, done_state)
                _record_entry(
                    target,
                    done_state,
                    result="needs_attention",
                    server_commit=live_server_now,
                    web_commit=live_web_now,
                    reason=msg,
                )
                return 1

        # Phase: web
        if state.phase == "web":
            skip_web = False
            if resuming:
                already_live, _ = check_web_build_once(
                    runner, target.web_url, target.api_url, sha
                )
                if already_live is not None:
                    print(
                        f"Web app already runs {sha[:8]}; skipping web deploy.",
                        flush=True,
                    )
                    skip_web = True

            if not skip_web:
                if fail_mode == "web":
                    web_ok = False
                    web_err = "deliberate failure (rehearsal)"
                else:
                    print(
                        f"Deploying {target.name} web app for {sha[:8]}...",
                        flush=True,
                    )
                    web_ok, _live_web, web_err = _run_web_deploy(
                        settings,
                        runner,
                        target,
                        checkout_sha=sha,
                        verify_sha=sha,
                        clock=clock,
                    )

                if not web_ok:
                    live_server = fetch_commit(runner, f"{target.api_url}/readyz")
                    live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
                    if commits_match(live_web, state.previous_web_commit) is not True:
                        print(
                            "Web app is not on the previous version after failure; "
                            f"republishing previous web build {state.previous_web_commit[:8]}...",
                            file=sys.stderr,
                            flush=True,
                        )
                        _run_web_deploy(
                            settings,
                            runner,
                            target,
                            checkout_sha=sha,
                            verify_sha=state.previous_web_commit,
                            clock=clock,
                            redeploy_commit=state.previous_web_commit,
                        )
                        live_web = fetch_commit(
                            runner,
                            f"{target.web_url}/app/build.json?v={state.previous_web_commit}",
                        )

                    print(f"Web deploy failed: {web_err}", file=sys.stderr, flush=True)
                    print(
                        f"  Live server commit: {live_server or 'unknown'}",
                        file=sys.stderr,
                        flush=True,
                    )
                    print(
                        f"  Live web commit:    {live_web or 'unknown'}",
                        file=sys.stderr,
                        flush=True,
                    )

                    if not state.web_failed_logged:
                        _record_entry(
                            target,
                            state,
                            result="web_failed",
                            server_commit=live_server,
                            web_commit=live_web,
                            reason=web_err,
                        )
                        state = replace(state, web_failed_logged=True, failure=web_err)
                        _save_state_or_raise(settings.stage_state_dir, state)

                    if target.is_rehearsal:
                        done_state = replace(state, phase="done", failure=web_err)
                        _save_state_or_raise(settings.stage_state_dir, done_state)
                        if fail_mode == "web":
                            old_still_live = (
                                commits_match(live_web, state.previous_web_commit) is True
                            )
                            if old_still_live:
                                print(
                                    "Rehearsal passed: web failure kept the server and left the "
                                    "previous web app live.",
                                    flush=True,
                                )
                                return 0
                        return 1

                    print(
                        "Server stays on the new version. Retry the web deploy with: "
                        "release-runner ship --resume",
                        file=sys.stderr,
                        flush=True,
                    )
                    return 1

            # Phase 3: Both match (poll up to 60s; roll back only on real commit mismatch)
            match_status, match_reason = _poll_both_match(runner, target, sha, clock)
            if match_status == "mismatch":
                return _handle_auto_rollback(
                    settings,
                    runner,
                    target,
                    state,
                    reason=match_reason,
                    clock=clock,
                    fail_mode=fail_mode,
                )

            state = replace(state, phase="watching")
            _save_state_or_raise(settings.stage_state_dir, state)

        # Phase 4: Watch
        if state.phase == "watching":
            outcome, detail = _watch_release(
                settings,
                runner,
                target,
                state,
                clock=clock,
                fail_mode=fail_mode,
            )
            if outcome == "stop_watching":
                print(detail, file=sys.stderr, flush=True)
                return 1
            if outcome == "unhealthy":
                return _handle_auto_rollback(
                    settings,
                    runner,
                    target,
                    state,
                    reason=detail,
                    clock=clock,
                    fail_mode=fail_mode,
                )

            live_server = fetch_commit(runner, f"{target.api_url}/readyz")
            live_web = fetch_commit(runner, f"{target.web_url}/app/build.json?v={sha}")
            done_state = replace(state, phase="done", failure=None)
            _save_state_or_raise(settings.stage_state_dir, done_state)
            _record_entry(
                target,
                done_state,
                result="released",
                server_commit=live_server,
                web_commit=live_web,
            )
            print(
                f"Released {sha[:8]} to {target.name}. Both server and web are healthy.",
                flush=True,
            )
            return 0

        # Rollback resume phases
        if state.phase in {"rolling_back_server", "rolling_back_web"}:
            rb_status, done_state, live_server, live_web = _run_rollback_phases(
                settings,
                runner,
                target,
                state,
                clock=clock,
                start_phase=state.phase,
                resuming=resuming,
            )
            if rb_status == "unknown":
                return 1
            is_cmd_rollback = state.operation == "rollback"
            if rb_status == "ok":
                _record_entry(
                    target,
                    done_state,
                    result="rolled_back",
                    server_commit=live_server,
                    web_commit=live_web,
                    rollback=is_cmd_rollback,
                )
                target_srv, target_web, _ = _rollback_targets(done_state)
                print(
                    f"Rolled back {target.name} to server {target_srv[:8]} "
                    f"and web {target_web[:8]}.",
                    flush=True,
                )
                if target.is_rehearsal and fail_mode == "health":
                    print(
                        "Rehearsal passed: health failure triggered automatic rollback and both "
                        "parts returned to the previous version.",
                        flush=True,
                    )
                    return 0
                return 0 if is_cmd_rollback else 1
            _record_entry(
                target,
                done_state,
                result="rollback_failed",
                server_commit=live_server,
                web_commit=live_web,
                rollback=is_cmd_rollback,
                reason=done_state.failure,
            )
            return 1

        return 0
    except KeyboardInterrupt:
        job_note = (
            f" Server job {state.job_id} keeps running on the server."
            if state.job_id and state.phase in {"server", "starting_server"}
            else ""
        )
        print(
            f"\nInterrupted in phase '{state.phase}'.{job_note} "
            "Continue with: release-runner ship --resume",
            file=sys.stderr,
            flush=True,
        )
        return 130


# ---------------------------------------------------------------------------
# Public command entry points
# ---------------------------------------------------------------------------


def ship_preview(
    settings: Settings,
    runner: Runner,
    *,
    commit: str,
    logic_override: str | None = None,
) -> int:
    """Check the production gate, print the release summary, and save ``ship-preview.json``."""
    target = build_production_target(settings)
    validated_commit = _validate_commit(commit)
    owner_words = _validate_logic_override(logic_override)
    try:
        sha = resolve_commit(runner, settings.mayos_path, validated_commit)
    except CommitError as exc:
        raise ShipError(str(exc)) from exc

    _ensure_no_unfinished_operation(settings.stage_state_dir)

    report = evaluate_production_gate(
        settings,
        runner,
        sha,
        ship_web_path=target.web_path,
        logic_override=owner_words,
    )
    print(format_release_summary(report, include_approval_hint=True), flush=True)
    if not report.passed:
        return 2

    assert report.prod_server_commit is not None
    assert report.prod_web_commit is not None
    assert report.old_schema is not None
    assert report.new_schema is not None
    preview = ShipPreview(
        commit=sha,
        prod_server_commit=report.prod_server_commit,
        prod_web_commit=report.prod_web_commit,
        old_schema=report.old_schema,
        new_schema=report.new_schema,
        created_at=utc_now_iso(),
    )
    try:
        save_ship_preview(settings.stage_state_dir, preview)
    except ShipStateError as exc:
        raise ShipError(str(exc)) from exc
    # Keep a pass here: the server lists only its newest runs, and approval can come later.
    if report.logic is not None and report.logic.passed:
        _record_logic_check(settings, report)
    return 3


def ship_approved(
    settings: Settings,
    runner: Runner,
    *,
    commit: str,
    approval_text: str,
    logic_override: str | None = None,
    clock: Clock | None = None,
) -> int:
    """Re-verify gate and preview, then release ``commit`` to production."""
    target = build_production_target(settings)
    validated_commit = _validate_commit(commit)
    cleaned_approval = _validate_text(approval_text, flag="--approved")
    owner_words = _validate_logic_override(logic_override)
    try:
        sha = resolve_commit(runner, settings.mayos_path, validated_commit)
    except CommitError as exc:
        raise ShipError(str(exc)) from exc

    active_clock = clock or SystemClock()
    locks = ShipLocks(settings.stage_state_dir)
    try:
        locks.acquire()
    except (ShipLockError, ShipStateError) as exc:
        raise ShipError(str(exc)) from exc

    try:
        _ensure_no_unfinished_operation(settings.stage_state_dir)

        try:
            preview = load_ship_preview(settings.stage_state_dir)
        except ShipStateError as exc:
            raise ShipError(str(exc)) from exc

        report = evaluate_production_gate(
            settings,
            runner,
            sha,
            ship_web_path=target.web_path,
            logic_override=owner_words,
        )
        print(format_release_summary(report, include_approval_hint=False), flush=True)
        if not report.passed:
            return 2

        if (
            preview is None
            or preview.commit != sha
            or preview.prod_server_commit != report.prod_server_commit
            or preview.prod_web_commit != report.prod_web_commit
            or preview.old_schema != report.old_schema
            or preview.new_schema != report.new_schema
        ):
            raise ShipError(
                f"Show the release again first: run 'release-runner ship {sha}' "
                "before approving."
            )

        assert report.prod_server_commit is not None
        assert report.prod_web_commit is not None
        assert report.old_schema is not None
        assert report.new_schema is not None

        _record_logic_check(settings, report)
        delete_ship_preview(settings.stage_state_dir)
        now_iso = utc_now_iso()
        state = ShipState(
            operation="ship",
            commit=sha,
            phase="starting_server",
            started_at=now_iso,
            previous_server_commit=report.prod_server_commit,
            previous_web_commit=report.prod_web_commit,
            old_schema=report.old_schema,
            new_schema=report.new_schema,
            target_web_commit=sha,
            script_commit=sha,
            approval_text=cleaned_approval,
            approval_time=now_iso,
            tickets=report.ticket_ids,
            known_job_ids=report.known_job_ids,
            logic_override=report.logic.override if report.logic is not None else None,
        )
        _save_state_or_raise(settings.stage_state_dir, state)
        return _run_release_from_state(
            settings, runner, target, state, clock=active_clock
        )
    finally:
        locks.release()


def ship_rehearse(
    settings: Settings,
    runner: Runner,
    *,
    commit: str,
    fail_mode: str | None = None,
    clock: Clock | None = None,
) -> int:
    """Run the release flow against staging using a staging ``DeployTarget``."""
    print("REHEARSAL on staging", flush=True)
    try:
        validated_fail = _validate_fail_mode(fail_mode)
        target = build_staging_target(settings)
        validated_commit = _validate_commit(commit)
        try:
            sha = resolve_commit(runner, settings.mayos_path, validated_commit)
        except CommitError as exc:
            raise ShipError(str(exc)) from exc
        _ensure_commit_pushed(runner, settings.mayos_path, sha)

        active_clock = clock or SystemClock()
        locks = ShipLocks(settings.stage_state_dir)
        try:
            locks.acquire()
        except (ShipLockError, ShipStateError) as exc:
            raise ShipError(str(exc)) from exc

        try:
            _ensure_no_unfinished_operation(settings.stage_state_dir)

            try:
                stage_state = load_stage_state(settings.stage_state_dir)
            except StageStateError as exc:
                raise ShipError(str(exc)) from exc
            if (
                stage_state.current is not None
                and stage_state.current.state == "waiting_for_check"
            ):
                raise ShipError(
                    f"Staging is waiting for the owner's check on "
                    f"{stage_state.current.commit[:8]}. Record the review before rehearsing."
                )

            raw_stg_server = fetch_commit(runner, f"{target.api_url}/readyz")
            raw_stg_web = fetch_commit(runner, f"{target.web_url}/app/build.json")
            stg_server_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_stg_server)
            stg_web_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_stg_web)
            if stg_server_40 is None or stg_web_40 is None:
                raise ShipError(
                    "Could not read staging's live server and web commits. "
                    "Staging must be running before rehearsing."
                )

            if validated_fail is not None and (stg_server_40 == sha or stg_web_40 == sha):
                raise ShipError(
                    f"Refusing rehearsal with --fail {validated_fail}: staging already runs "
                    f"{sha[:8]} (server={stg_server_40[:8]}, web={stg_web_40[:8]}), so "
                    "rollback or recovery would not be tested."
                )

            failures: list[str] = []
            kept_dir = kept_web_build_dir(target.web_path, target.pages_branch, stg_web_40)
            if not kept_dir.is_dir():
                failures.append(
                    f"Kept staging web build for {stg_web_40[:8]} is missing at {kept_dir}."
                )
            for path in unique_checkout_paths(settings.mayos_path, target.web_path):
                try:
                    inspect_checkout(runner, path)
                except CheckoutError as exc:
                    failures.append(str(exc))
            known_job_ids: tuple[str, ...] = ()
            try:
                install_deploy_scripts(settings, runner)
                jobs = list_jobs(settings, runner)
            except DeployJobError as exc:
                failures.append(f"Could not list server jobs: {exc}")
            else:
                known_job_ids = tuple(
                    str(job["id"]) for job in jobs if isinstance(job.get("id"), str)
                )
                running = [job for job in jobs if job.get("status") != "finished"]
                if running:
                    ids = ", ".join(str(job.get("id") or "unknown") for job in running)
                    failures.append(f"Release job(s) already running on the server ({ids}).")

            old_schema, old_err = read_ledger_schema_version(
                runner, settings.mayos_path, stg_server_40
            )
            new_schema, new_err = read_ledger_schema_version(runner, settings.mayos_path, sha)
            if old_err is not None:
                failures.append(old_err)
            if new_err is not None:
                failures.append(new_err)
            if failures:
                raise ShipError("Cannot start rehearsal:\n  - " + "\n  - ".join(failures))

            assert old_schema is not None
            assert new_schema is not None

            now_iso = utc_now_iso()
            state = ShipState(
                operation="rehearsal",
                commit=sha,
                phase="starting_server",
                started_at=now_iso,
                previous_server_commit=stg_server_40,
                previous_web_commit=stg_web_40,
                old_schema=old_schema,
                new_schema=new_schema,
                target_web_commit=sha,
                script_commit=sha,
                reason=f"rehearsal ({validated_fail})" if validated_fail else "rehearsal",
                known_job_ids=known_job_ids,
                fail_mode=validated_fail,
            )
            _save_state_or_raise(settings.stage_state_dir, state)
            rc = _run_release_from_state(
                settings,
                runner,
                target,
                state,
                clock=active_clock,
                fail_mode=validated_fail,
            )
            if rc != 130:
                _append_rehearsed_event_best_effort(
                    settings, sha, "passed" if rc == 0 else "failed"
                )
            return rc
        finally:
            locks.release()
    finally:
        print("REHEARSAL on staging", flush=True)


def ship_resume(
    settings: Settings,
    runner: Runner,
    *,
    clock: Clock | None = None,
) -> int:
    """Continue an interrupted release, rollback, or rehearsal from ``ship.json``."""
    active_clock = clock or SystemClock()
    locks = ShipLocks(settings.stage_state_dir)
    try:
        locks.acquire()
    except (ShipLockError, ShipStateError) as exc:
        raise ShipError(str(exc)) from exc

    try:
        try:
            state = load_ship_state(settings.stage_state_dir)
        except ShipStateError as exc:
            raise ShipError(str(exc)) from exc

        if state is None or state.phase == "done":
            print("Nothing to resume.", flush=True)
            return 0

        if state.operation == "rehearsal":
            target = build_staging_target(settings)
            print("REHEARSAL on staging", flush=True)
            try:
                rc = _run_release_from_state(
                    settings,
                    runner,
                    target,
                    state,
                    clock=active_clock,
                    fail_mode=state.fail_mode,
                    resuming=True,
                )
                if rc != 130:
                    _append_rehearsed_event_best_effort(
                        settings, state.commit, "passed" if rc == 0 else "failed"
                    )
                return rc
            finally:
                print("REHEARSAL on staging", flush=True)

        target = build_production_target(settings)
        return _run_release_from_state(
            settings,
            runner,
            target,
            state,
            clock=active_clock,
            resuming=True,
        )
    finally:
        locks.release()


def rollback_command(
    settings: Settings,
    runner: Runner,
    *,
    reason: str | None = None,
    server_commit: str | None = None,
    web_commit: str | None = None,
    clock: Clock | None = None,
) -> int:
    """Preview or execute a production rollback."""
    if (server_commit is None) != (web_commit is None):
        raise ShipError("Provide both --server and --web, or neither.")
    cleaned_reason = _validate_text(reason, flag="--reason") if reason is not None else None
    target = build_production_target(settings)

    try:
        initial_ship_state = load_ship_state(settings.stage_state_dir)
    except ShipStateError as exc:
        raise ShipError(str(exc)) from exc

    unfinished_ship = _ensure_no_unfinished_operation(
        settings.stage_state_dir, allow_ship_rollback_phases=True
    )
    usable_ship = (
        initial_ship_state
        if initial_ship_state is not None
        and initial_ship_state.operation in {"ship", "rollback"}
        else None
    )

    raw_prod_server = fetch_commit(runner, f"{target.api_url}/readyz")
    raw_prod_web = fetch_commit(runner, f"{target.web_url}/app/build.json")
    prod_server_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_prod_server)
    prod_web_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_prod_web)

    assumed_server_commit: str | None = None
    if prod_server_40 is None:
        if usable_ship is None:
            raise ShipError(
                "Could not read or resolve production's live server commit, and no usable "
                "ship.json operation was found. Roll back by hand with: "
                "deploy/deploy_server.sh rollback <commit>"
            )
        assumed_server_commit = usable_ship.commit
        script_commit = usable_ship.commit
        recorded_prev_server = usable_ship.commit
    else:
        script_commit = prod_server_40
        recorded_prev_server = prod_server_40

    if prod_web_40 is not None:
        recorded_prev_web = prod_web_40
    elif usable_ship is not None and usable_ship.target_web_commit:
        recorded_prev_web = usable_ship.target_web_commit
    else:
        recorded_prev_web = recorded_prev_server

    if server_commit is not None and web_commit is not None:
        val_srv = _validate_commit(server_commit)
        val_web = _validate_commit(web_commit)
        try:
            target_server = resolve_commit(runner, settings.mayos_path, val_srv)
            target_web = resolve_commit(runner, settings.mayos_path, val_web)
        except CommitError as exc:
            raise ShipError(str(exc)) from exc
        fetch_err = fetch_origin_master(runner, settings.mayos_path)
        if fetch_err is not None:
            raise ShipError(f"Could not fetch origin/master: {fetch_err}")
        master_errors: list[str] = []
        if not is_on_origin_master(runner, settings.mayos_path, target_server):
            master_errors.append(f"--server {target_server[:8]} is not on origin/master.")
        if not is_on_origin_master(runner, settings.mayos_path, target_web):
            master_errors.append(f"--web {target_web[:8]} is not on origin/master.")
        if master_errors:
            raise ShipError(" ".join(master_errors))
    elif unfinished_ship is not None:
        target_server = unfinished_ship.previous_server_commit
        target_web = unfinished_ship.previous_web_commit
    else:
        if prod_server_40 is None or prod_web_40 is None:
            raise ShipError(
                "Cannot verify what production is currently running because production's "
                "live server or web commit could not be read. "
                "Pass --server COMMIT --web COMMIT explicitly."
            )
        try:
            last = read_last_entry(settings.release_log_path)
        except ReleaseLogError as exc:
            raise ShipError(
                f"Could not read release log ({exc}). Pass --server and --web explicitly."
            ) from exc
        if last is None:
            raise ShipError(
                "No release log entry found. Pass --server COMMIT --web COMMIT explicitly."
            )
        if last.result != "released":
            raise ShipError(
                f"Last release log entry has result {last.result!r} (expected 'released'). "
                "Pass --server COMMIT --web COMMIT explicitly."
            )
        if not last.previous_server_commit or not last.previous_web_commit:
            raise ShipError(
                "Last release log entry does not record previous server/web commits. "
                "Pass --server COMMIT --web COMMIT explicitly."
            )
        expected_srv = last.server_commit or last.commit
        expected_web = last.web_commit or last.commit
        if (
            commits_match(prod_server_40, expected_srv) is not True
            or commits_match(prod_web_40, expected_web) is not True
        ):
            raise ShipError(
                f"Production (server={prod_server_40[:8]}, web={prod_web_40[:8]}) no longer "
                f"runs what the last release deployed ({expected_srv[:8]} / {expected_web[:8]}). "
                "Pass --server COMMIT --web COMMIT explicitly."
            )
        target_server = last.previous_server_commit
        target_web = last.previous_web_commit

    failures: list[str] = []
    prod_schema: int | None = None
    if prod_server_40 is not None:
        prod_schema, prod_schema_err = read_ledger_schema_version(
            runner, settings.mayos_path, prod_server_40
        )
        if prod_schema_err is not None:
            failures.append(f"Ledger schema: {prod_schema_err}.")
    else:
        assert usable_ship is not None
        candidates = (usable_ship.commit, usable_ship.previous_server_commit)
        schemas: list[int] = []
        for cand in dict.fromkeys(candidates):
            cand_schema, cand_err = read_ledger_schema_version(
                runner, settings.mayos_path, cand
            )
            if cand_err is not None:
                failures.append(f"Ledger schema: {cand_err}.")
            elif cand_schema is not None:
                schemas.append(cand_schema)
        if len(schemas) == len(dict.fromkeys(candidates)) and schemas:
            prod_schema = max(schemas)

    target_schema, target_schema_err = read_ledger_schema_version(
        runner, settings.mayos_path, target_server
    )
    if target_schema_err is not None:
        failures.append(f"Ledger schema: {target_schema_err}.")
    if (
        prod_schema is not None
        and target_schema is not None
        and target_schema < prod_schema
    ):
        failures.append(
            f"Ledger schema: target schema ({target_schema}) is lower than production's "
            f"current schema ({prod_schema}). Rollback is not possible."
        )

    kept_dir = kept_web_build_dir(target.web_path, "main", target_web)
    if not kept_dir.is_dir():
        failures.append(
            f"Kept web build for {target_web[:8]} is missing at {kept_dir}."
        )

    for path in unique_checkout_paths(settings.mayos_path, target.web_path):
        try:
            inspect_checkout(runner, path)
        except CheckoutError as exc:
            failures.append(f"Clean checkouts: {exc}")

    known_job_ids: tuple[str, ...] = ()
    try:
        install_deploy_scripts(settings, runner)
        jobs = list_jobs(settings, runner)
    except DeployJobError as exc:
        failures.append(f"No running release job: could not list server jobs ({exc}).")
    else:
        known_job_ids = tuple(
            str(job["id"]) for job in jobs if isinstance(job.get("id"), str)
        )
        running = [job for job in jobs if job.get("status") != "finished"]
        if running:
            ids = ", ".join(str(job.get("id") or "unknown") for job in running)
            failures.append(f"No running release job: job(s) still running ({ids}).")

    print("Rollback plan:", flush=True)
    if unfinished_ship is not None:
        print(
            f"  Note: this ends the unfinished release {unfinished_ship.commit[:8]} "
            f"(phase '{unfinished_ship.phase}').",
            flush=True,
        )
    if assumed_server_commit is not None:
        print(
            f"  Production's server does not answer. Assuming it may run "
            f"{assumed_server_commit}, from the last operation.",
            flush=True,
        )
    print(f"  Production server now: {prod_server_40 or 'unknown'}", flush=True)
    print(f"  Production web now:    {prod_web_40 or 'unknown'}", flush=True)
    print(f"  Rollback server to:    {target_server}", flush=True)
    print(f"  Rollback web to:       {target_web}", flush=True)
    print(
        f"  Ledger schema:         "
        f"{prod_schema if prod_schema is not None else 'unknown'} -> "
        f"{target_schema if target_schema is not None else 'unknown'}",
        flush=True,
    )

    if failures:
        print("Rollback checks failed:", file=sys.stderr, flush=True)
        for item in failures:
            print(f"  - {item}", file=sys.stderr, flush=True)
        return 2

    if cleaned_reason is None:
        print(
            f'To roll back, run: release-runner rollback --reason "your reason" '
            f"--server {target_server} --web {target_web}",
            flush=True,
        )
        return 3

    assert prod_schema is not None
    assert target_schema is not None
    active_clock = clock or SystemClock()
    locks = ShipLocks(settings.stage_state_dir)
    try:
        locks.acquire()
    except (ShipLockError, ShipStateError) as exc:
        raise ShipError(str(exc)) from exc

    try:
        try:
            current_ship_state = load_ship_state(settings.stage_state_dir)
        except ShipStateError as exc:
            raise ShipError(str(exc)) from exc
        if current_ship_state != initial_ship_state:
            raise ShipError(
                "The release state changed; run rollback again to see the new plan."
            )
        state = ShipState(
            operation="rollback",
            commit=target_server,
            phase="rolling_back_server",
            started_at=utc_now_iso(),
            previous_server_commit=recorded_prev_server,
            previous_web_commit=recorded_prev_web,
            old_schema=prod_schema,
            new_schema=target_schema,
            target_web_commit=target_web,
            script_commit=script_commit,
            reason=cleaned_reason,
            known_job_ids=known_job_ids,
        )
        _save_state_or_raise(settings.stage_state_dir, state)
        try:
            rb_status, done_state, live_server, live_web = _run_rollback_phases(
                settings,
                runner,
                target,
                state,
                clock=active_clock,
                start_phase="rolling_back_server",
                resuming=False,
            )
        except KeyboardInterrupt:
            print(
                "\nInterrupted during rollback. Continue with: release-runner ship --resume",
                file=sys.stderr,
                flush=True,
            )
            return 130

        if rb_status == "unknown":
            return 1
        if rb_status == "ok":
            _record_entry(
                target,
                done_state,
                result="rolled_back",
                server_commit=live_server,
                web_commit=live_web,
                rollback=True,
                reason=cleaned_reason,
            )
            print(
                f"Rolled back production to server {target_server[:8]} "
                f"and web {target_web[:8]}.",
                flush=True,
            )
            return 0

        _record_entry(
            target,
            done_state,
            result="rollback_failed",
            server_commit=live_server,
            web_commit=live_web,
            rollback=True,
            reason=done_state.failure,
        )
        return 1
    finally:
        locks.release()


# ---------------------------------------------------------------------------
# Dry-run step planners
# ---------------------------------------------------------------------------


def plan_ship_preview_steps(settings: Settings, *, commit: str) -> list[str]:
    """Return the steps ``release-runner ship <commit>`` would run."""
    target = build_production_target(settings)
    validated = _validate_commit(commit)
    return [
        f"Resolve commit {validated} in {settings.mayos_path}",
        f"Verify no unfinished release in {ship_state_path(settings.stage_state_dir)}",
        (
            "Install or update release-runner's server helper scripts (server_queue.py and "
            "server_deploy.py) on the server before checking running jobs"
        ),
        (
            "Run all seven production gate checks (origin/master, newer than production, "
            "full GitHub checks, matching staging run, kept web build, clean checkouts "
            "and no running server deploy job, passed logic check)"
        ),
        (
            "Build and print the release summary (commits, tickets, changed packages, "
            "ledger schema, staging review)"
        ),
        (
            f"Save preview snapshot to {settings.stage_state_dir / 'ship-preview.json'} "
            f"(target web path: {target.web_path}) and exit 3 waiting for approval"
        ),
    ]


def plan_ship_approved_steps(
    settings: Settings,
    *,
    commit: str,
    approval_text: str,
) -> list[str]:
    """Return the steps ``release-runner ship <commit> --approved`` would run."""
    target = build_production_target(settings)
    validated = _validate_commit(commit)
    _validate_text(approval_text, flag="--approved")
    shell_str = " ".join(target.web_shell)
    return [
        f"Acquire ship.lock and staging.lock in {settings.stage_state_dir}",
        (
            "Install or update release-runner's server helper scripts and re-run the full "
            f"production gate for {validated}, verifying ship-preview.json matches"
        ),
        "Delete ship-preview.json and record starting_server in ship.json",
        (
            f"Start detached server deploy job (kind={target.deploy_kind}, "
            f"container={target.container}) and wait for completion"
        ),
        f"Wait up to 60s for {target.api_url}/readyz to report {validated}",
        (
            f"Detach {target.web_path} to {validated} and run env "
            f"PAGES_BRANCH={target.pages_branch} MAYOS_API_BASE_URL={target.api_url} "
            f"{shell_str} scripts/deploy_web.sh"
        ),
        (
            f"Wait up to 60s for {target.web_url}/app/build.json?v={validated} "
            f"to report {validated} and api_base_url={target.api_url}"
        ),
        "Verify server and web commits match",
        (
            f"Watch {target.container} health and live endpoints for 5 minutes "
            "(every 15s), rolling back automatically if a check fails and schema did not rise"
        ),
        f"Mark ship.json done and append release entry to {target.log_path}",
    ]


def plan_ship_rehearse_steps(
    settings: Settings,
    *,
    commit: str,
    fail_mode: str | None = None,
) -> list[str]:
    """Return the steps ``release-runner ship <commit> --rehearse`` would run."""
    validated_fail = _validate_fail_mode(fail_mode)
    target = build_staging_target(settings)
    validated = _validate_commit(commit)
    shell_str = " ".join(target.web_shell)
    fail_note = f" with deliberate failure '{validated_fail}'" if validated_fail else ""
    return [
        f"Print 'REHEARSAL on staging'{fail_note}",
        f"Acquire ship.lock and staging.lock in {settings.stage_state_dir}",
        (
            "Install or update release-runner's server helper scripts, verify staging is not "
            "waiting_for_check, and read live staging server and web commits"
        ),
        (
            f"Start detached staging server job (kind={target.deploy_kind}, "
            f"container={target.container}) and wait for completion"
        ),
        f"Wait up to 60s for {target.api_url}/readyz to report {validated}",
        (
            f"Detach {target.web_path} to {validated} and run env "
            f"PAGES_BRANCH={target.pages_branch} MAYOS_API_BASE_URL={target.api_url} "
            f"{shell_str} scripts/deploy_web.sh"
        ),
        f"Watch {target.container} health and staging endpoints for 5 minutes",
        (
            f"Write rehearsal entry to {target.log_path} and append rehearsed event "
            "to staging-log.jsonl"
        ),
    ]


def plan_ship_resume_steps(settings: Settings) -> list[str]:
    """Return the steps ``release-runner ship --resume`` would run."""
    _validate_urls_distinct(settings)
    return [
        f"Acquire ship.lock and staging.lock in {settings.stage_state_dir}",
        f"Read unfinished operation from {ship_state_path(settings.stage_state_dir)}",
        (
            "Install or update release-runner's server helper scripts if checking server jobs, "
            "and continue from the saved phase without starting duplicate server deploy jobs"
        ),
        "Mark ship.json done and append the final log entry when finished",
    ]


def plan_rollback_steps(
    settings: Settings,
    *,
    reason: str | None = None,
    server_commit: str | None = None,
    web_commit: str | None = None,
) -> list[str]:
    """Return the steps ``release-runner rollback`` would run."""
    if (server_commit is None) != (web_commit is None):
        raise ShipError("Provide both --server and --web, or neither.")
    if reason is not None:
        _validate_text(reason, flag="--reason")
    if server_commit is not None and web_commit is not None:
        _validate_commit(server_commit)
        _validate_commit(web_commit)
    target = build_production_target(settings)
    shell_str = " ".join(target.web_shell)
    steps = [
        (
            f"Read live production server ({target.api_url}/readyz) and web "
            f"({target.web_url}/app/build.json)"
        ),
        (
            f"Resolve rollback targets --server {server_commit} --web {web_commit} on origin/master"
            if server_commit is not None
            else (
                "Read previous commits from the last released entry in "
                f"{settings.release_log_path}"
            )
        ),
        (
            "Install or update release-runner's server helper scripts, then check target ledger "
            "schema, kept web build, clean checkouts, and no running server jobs"
        ),
    ]
    if reason is None:
        steps.append("Print rollback plan and exit 3 (dry preview without --reason)")
    else:
        steps.extend(
            [
                f"Acquire ship.lock and staging.lock in {settings.stage_state_dir}",
                f"Start detached server rollback job (kind=rollback, container={target.container})",
                (
                    f"Redeploy kept web build in {target.web_path} via env PAGES_BRANCH=main "
                    f"MAYOS_API_BASE_URL={target.api_url} {shell_str} "
                    "scripts/deploy_web.sh --redeploy"
                ),
                (
                    "Verify live server and web commits and append rollback entry "
                    f"to {target.log_path}"
                ),
            ]
        )
    return steps
