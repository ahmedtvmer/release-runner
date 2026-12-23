"""PC-side client for detached server deploy jobs (``server_deploy.py``)."""

from __future__ import annotations

import json
import re
import secrets
import shlex
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from release_runner.commits import GIT_TIMEOUT_SECONDS
from release_runner.config import Settings
from release_runner.runner import (
    CommandResult,
    Runner,
    quote_remote_path,
    run_git,
    run_scp,
    run_ssh,
)
from release_runner.test_queue import (
    SCP_UPLOAD_TIMEOUT_SECONDS,
    Clock,
    SystemClock,
    TestQueueError,
    install_server_script,
)

VALID_KINDS = frozenset({"pull", "rollback", "staging"})
STAGING_ARCHIVE_EXCLUDES = (
    ":(exclude).claude",
    ":(exclude).agents",
    ":(exclude)mobile",
    ":(exclude).gitignore",
    ":(exclude).vscode",
    ":(exclude).idea",
)
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
JOB_ID_RE = re.compile(r"^\d{8}-\d{6}-(pull|rollback|staging)-[0-9a-f]{4}$")
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)

SSH_DEPLOY_TIMEOUT_SECONDS = 20.0
SSH_START_TIMEOUT_SECONDS = 30.0
START_RECONNECT_TIMEOUT_SECONDS = 120.0
START_RECONNECT_EMPTY_LIST_WAIT_SECONDS = 30.0
START_RECONNECT_POLL_SECONDS = 5.0
WAIT_POLL_SECONDS = 10.0
WAIT_PROGRESS_INTERVAL_SECONDS = 60.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 2700.0


class DeployJobError(Exception):
    """Expected validation, git, upload, or remote deploy job error."""


class DeployJobUnknownError(DeployJobError):
    """Raised when a deploy job may have started on the server, so its state is unknown."""


class DeployConnectionError(DeployJobError):
    """Raised when SSH could not connect to the server (timeout or exit code 255)."""


def _is_ssh_transport_failure(res: CommandResult) -> bool:
    return res.timed_out or res.returncode == 255


def _strip_error_prefix(text: str) -> str:
    cleaned = text.strip()
    while cleaned.startswith("Error: "):
        cleaned = cleaned.removeprefix("Error: ").strip()
    return cleaned


def _validate_kind(kind: str) -> str:
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        raise DeployJobError(
            f"Invalid deploy kind {kind!r}: must be 'pull', 'rollback', or 'staging'."
        )
    return kind


def _validate_commit(commit: str, *, field_name: str = "commit") -> str:
    if (
        not isinstance(commit, str)
        or "\n" in commit
        or "\r" in commit
        or not COMMIT_RE.fullmatch(commit)
    ):
        raise DeployJobError(f"Invalid {field_name} {commit!r}: must be 40 lowercase hex chars.")
    return commit


def _validate_container(container: str, *, kind: str | None = None) -> str:
    if (
        not isinstance(container, str)
        or "\n" in container
        or "\r" in container
        or not CONTAINER_RE.fullmatch(container)
    ):
        raise DeployJobError(f"Invalid container name: {container!r}.")
    if kind is not None:
        has_staging = "staging" in container.lower()
        if kind == "staging" and not has_staging:
            raise DeployJobError(
                f"Refusing staging job for container {container!r}: "
                "container name must contain 'staging'."
            )
        if kind in {"pull", "rollback"} and has_staging:
            raise DeployJobError(
                f"Refusing {kind} job for container {container!r}: "
                "production container name must not contain 'staging'."
            )
    return container


def _validate_job_id(job_id: str) -> str:
    if (
        not isinstance(job_id, str)
        or "\n" in job_id
        or "\r" in job_id
        or not JOB_ID_RE.fullmatch(job_id)
    ):
        raise DeployJobError(f"Invalid job id: {job_id!r}.")
    return job_id


def _validate_iso_timestamp(value: str) -> str:
    if (
        not isinstance(value, str)
        or "\n" in value
        or "\r" in value
        or not ISO_TIMESTAMP_RE.fullmatch(value)
    ):
        raise DeployJobError(f"Invalid ISO timestamp: {value!r}.")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DeployJobError(f"Invalid ISO timestamp: {value!r}.") from exc
    return value


def _deploy_ssh_command(settings: Settings, subcommand_args: Sequence[str]) -> str:
    qdir = quote_remote_path(settings.test_queue_path)
    quoted = " ".join(shlex.quote(arg) for arg in subcommand_args)
    return f'QDIR={qdir}; python3 "$QDIR/server_deploy.py" --root "$QDIR" {quoted}'


def install_deploy_scripts(settings: Settings, runner: Runner) -> None:
    """Install both ``server_queue.py`` and ``server_deploy.py`` on the server."""
    for script_name in ("server_queue.py", "server_deploy.py"):
        try:
            install_server_script(runner, settings, script_name)
        except TestQueueError as exc:
            raise DeployJobError(str(exc)) from exc


def _build_deploy_archive(
    runner: Runner,
    settings: Settings,
    *,
    kind: str,
    commit: str,
    script_commit: str | None,
    tmp_dir: Path,
) -> Path:
    gz_path = tmp_dir / "deploy.tar.gz"
    if kind == "pull":
        archive_args = [
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar.gz",
            f"--output={gz_path}",
            commit,
            "deploy/",
        ]
    elif kind == "rollback":
        source_commit = script_commit if script_commit is not None else commit
        archive_args = [
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar.gz",
            f"--output={gz_path}",
            source_commit,
            "deploy/",
        ]
    else:
        archive_args = [
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar.gz",
            f"--output={gz_path}",
            commit,
            "--",
            ".",
            *STAGING_ARCHIVE_EXCLUDES,
        ]

    res = run_git(
        runner,
        archive_args,
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        detail = res.stderr.strip() or f"git archive exited with code {res.returncode}"
        raise DeployJobError(f"Could not build deploy archive: {detail}")
    return gz_path


def _build_start_ssh_command(
    settings: Settings,
    *,
    kind: str,
    commit: str,
    container: str,
    part_name: str,
    archive_name: str,
) -> str:
    qdir = quote_remote_path(settings.test_queue_path)
    move_part = f'mv -f "$QDIR/incoming/{part_name}" "$QDIR/incoming/{archive_name}"'

    if settings.test_queue_path.startswith("/"):
        remote_archive = f"{settings.test_queue_path.rstrip('/')}/incoming/{archive_name}"
        req_json = json.dumps(
            {
                "kind": kind,
                "commit": commit,
                "archive": remote_archive,
                "container": container,
            },
            separators=(",", ":"),
        )
        return (
            f"QDIR={qdir}; "
            f"{move_part} && "
            f'python3 "$QDIR/server_deploy.py" --root "$QDIR" '
            f"start --request {shlex.quote(req_json)}"
        )

    req_template = json.dumps(
        {
            "kind": kind,
            "commit": commit,
            "archive": "",
            "container": container,
        },
        separators=(",", ":"),
    )
    helper = (
        "import json, sys; "
        "d = json.loads(sys.argv[1]); "
        'd["archive"] = sys.argv[2]; '
        "print(json.dumps(d, separators=(',', ':')))"
    )
    return (
        f"QDIR={qdir}; "
        f"{move_part} && "
        f"REQ=$(python3 -c {shlex.quote(helper)} "
        f'{shlex.quote(req_template)} "$QDIR/incoming/{archive_name}") && '
        f'python3 "$QDIR/server_deploy.py" --root "$QDIR" start --request "$REQ"'
    )


def _recover_started_job(
    settings: Settings,
    runner: Runner,
    *,
    kind: str,
    commit: str,
    archive_name: str,
    clock: Clock,
) -> dict[str, Any]:
    deadline = clock.monotonic() + START_RECONNECT_TIMEOUT_SECONDS
    first_readable_at: float | None = None
    last_error = "could not reconnect to the server"

    while True:
        cmd = _deploy_ssh_command(settings, ["list"])
        res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_DEPLOY_TIMEOUT_SECONDS)
        if res.ok:
            try:
                jobs = json.loads(res.stdout)
            except json.JSONDecodeError as exc:
                raise DeployJobUnknownError(
                    f"Lost connection during start and could not read server job list ({exc}). "
                    "Check the server deploy list and container status before trying again."
                ) from exc
            if not isinstance(jobs, list):
                raise DeployJobUnknownError(
                    "Lost connection during start and got an unexpected job list format. "
                    "Check the server deploy list and container status before trying again."
                )
            for job in jobs:
                if (
                    isinstance(job, dict)
                    and job.get("kind") == kind
                    and job.get("commit") == commit
                    and job.get("archive_name") == archive_name
                ):
                    return job
            now = clock.monotonic()
            if first_readable_at is None:
                first_readable_at = now
            if (
                (now - first_readable_at) >= START_RECONNECT_EMPTY_LIST_WAIT_SECONDS
                or now >= deadline
            ):
                raise DeployJobUnknownError(
                    "Lost connection while starting the release job, and no matching job was "
                    "found on the server. Check the server deploy list and container status "
                    "before trying again."
                )
            clock.sleep(START_RECONNECT_POLL_SECONDS)
            continue

        if not _is_ssh_transport_failure(res):
            detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
            raise DeployJobUnknownError(
                f"Lost connection while starting the release job, and checking the server failed "
                f"({detail}). Check the server deploy list and container status before trying "
                "again."
            )

        last_error = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        if clock.monotonic() >= deadline:
            raise DeployJobUnknownError(
                f"Lost connection while starting the release job and could not reconnect within "
                f"2 minutes ({last_error}). Check the server deploy list and container status "
                "before trying again."
            )
        clock.sleep(START_RECONNECT_POLL_SECONDS)


def start_job(
    settings: Settings,
    runner: Runner,
    *,
    kind: str,
    commit: str,
    container: str,
    script_commit: str | None = None,
    clock: Clock | None = None,
) -> dict[str, Any]:
    """Archive, install server scripts, upload, and start one detached server deploy job."""
    validated_kind = _validate_kind(kind)
    validated_commit = _validate_commit(commit)
    validated_container = _validate_container(container, kind=validated_kind)
    validated_script_commit: str | None = None
    if script_commit is not None:
        validated_script_commit = _validate_commit(script_commit, field_name="script_commit")

    active_clock = clock or SystemClock()
    archive_name = f"deploy-{validated_kind}-{secrets.token_hex(6)}.tar.gz"
    part_name = f"{archive_name}.part"

    install_deploy_scripts(settings, runner)

    with tempfile.TemporaryDirectory(prefix="release-runner-deploy-") as tmp_dir_str:
        gz_path = _build_deploy_archive(
            runner,
            settings,
            kind=validated_kind,
            commit=validated_commit,
            script_commit=validated_script_commit,
            tmp_dir=Path(tmp_dir_str),
        )
        remote_part = f"{settings.test_queue_path.rstrip('/')}/incoming/{part_name}"
        scp_res = run_scp(
            runner,
            gz_path,
            settings.ssh_target,
            remote_part,
            timeout=SCP_UPLOAD_TIMEOUT_SECONDS,
        )
        if not scp_res.ok:
            detail = _strip_error_prefix(scp_res.stderr) or (
                f"scp exited with code {scp_res.returncode}"
            )
            raise DeployJobError(f"Could not upload deploy archive: {detail}")

    start_cmd = _build_start_ssh_command(
        settings,
        kind=validated_kind,
        commit=validated_commit,
        container=validated_container,
        part_name=part_name,
        archive_name=archive_name,
    )
    start_res = run_ssh(
        runner,
        settings.ssh_target,
        start_cmd,
        timeout=SSH_START_TIMEOUT_SECONDS,
    )

    if not start_res.ok:
        if _is_ssh_transport_failure(start_res):
            return _recover_started_job(
                settings,
                runner,
                kind=validated_kind,
                commit=validated_commit,
                archive_name=archive_name,
                clock=active_clock,
            )
        qdir = quote_remote_path(settings.test_queue_path)
        cleanup_cmd = (
            f"QDIR={qdir}; "
            f'rm -f "$QDIR/incoming/{part_name}" "$QDIR/incoming/{archive_name}"'
        )
        run_ssh(runner, settings.ssh_target, cleanup_cmd, timeout=SSH_DEPLOY_TIMEOUT_SECONDS)
        detail = _strip_error_prefix(start_res.stderr) or (
            f"start exited with code {start_res.returncode}"
        )
        raise DeployJobError(f"Could not start deploy job: {detail}")

    try:
        view = json.loads(start_res.stdout)
    except json.JSONDecodeError as exc:
        raise DeployJobUnknownError(f"Invalid JSON from server deploy start: {exc}") from exc
    if not isinstance(view, dict) or not isinstance(view.get("id"), str):
        raise DeployJobUnknownError("Server deploy start response did not include a job id.")
    return view


def show_job(settings: Settings, runner: Runner, job_id: str) -> dict[str, Any]:
    """Fetch one deploy job view from the server."""
    validated_id = _validate_job_id(job_id)
    cmd = _deploy_ssh_command(settings, ["show", validated_id])
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_DEPLOY_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        raise DeployJobError(f"Could not read deploy job {validated_id}: {detail}")
    try:
        view = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise DeployJobError(f"Invalid JSON from server deploy show: {exc}") from exc
    if not isinstance(view, dict):
        raise DeployJobError("Unexpected JSON format from server deploy show.")
    return view


def list_jobs(settings: Settings, runner: Runner) -> list[dict[str, Any]]:
    """Fetch up to 10 newest deploy jobs from the server."""
    cmd = _deploy_ssh_command(settings, ["list"])
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_DEPLOY_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        raise DeployJobError(f"Could not list deploy jobs: {detail}")
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise DeployJobError(f"Invalid JSON from server deploy list: {exc}") from exc
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise DeployJobError("Unexpected JSON format from server deploy list.")
    return payload


def _format_elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, secs = divmod(total, 60)
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def _last_tail_line(view: dict[str, Any]) -> str:
    tail = view.get("output_tail")
    if isinstance(tail, list):
        for item in reversed(tail):
            if isinstance(item, str) and item.strip():
                return item.strip()
    return str(view.get("status") or "running")


def wait_for_job(
    settings: Settings,
    runner: Runner,
    job_id: str,
    *,
    clock: Clock | None = None,
    timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Poll a deploy job until it finishes, surviving lost SSH connections."""
    validated_id = _validate_job_id(job_id)
    active_clock = clock or SystemClock()
    show_cmd = _deploy_ssh_command(settings, ["show", validated_id])

    started_at = active_clock.monotonic()
    last_printed_at: float | None = None
    disconnected = False

    try:
        while True:
            res = run_ssh(
                runner,
                settings.ssh_target,
                show_cmd,
                timeout=SSH_DEPLOY_TIMEOUT_SECONDS,
            )
            now = active_clock.monotonic()
            elapsed = now - started_at

            if not res.ok:
                if _is_ssh_transport_failure(res):
                    if not disconnected:
                        disconnected = True
                        print(
                            "Lost connection to the server; the release job keeps running there. "
                            "Trying again.",
                            flush=True,
                        )
                    if elapsed >= timeout:
                        raise DeployJobError(
                            f"Timed out waiting for deploy job {validated_id} after "
                            f"{int(timeout)} seconds. The job keeps running on the server."
                        )
                    active_clock.sleep(WAIT_POLL_SECONDS)
                    continue
                detail = _strip_error_prefix(res.stderr) or (
                    f"Server exited with code {res.returncode}."
                )
                raise DeployJobError(f"Could not read deploy job {validated_id}: {detail}")

            if disconnected:
                disconnected = False
                print("Reconnected to the server.", flush=True)

            try:
                view = json.loads(res.stdout)
            except json.JSONDecodeError as exc:
                raise DeployJobError(f"Invalid JSON from server deploy show: {exc}") from exc
            if not isinstance(view, dict):
                raise DeployJobError("Unexpected JSON format from server deploy show.")

            if view.get("status") == "finished":
                return view

            if (
                last_printed_at is None
                or (now - last_printed_at) >= WAIT_PROGRESS_INTERVAL_SECONDS
            ):
                last_printed_at = now
                last_line = _last_tail_line(view)
                print(f"[{_format_elapsed(elapsed)}] {last_line}", flush=True)

            if elapsed >= timeout:
                raise DeployJobError(
                    f"Timed out waiting for deploy job {validated_id} after "
                    f"{int(timeout)} seconds. The job keeps running on the server."
                )

            active_clock.sleep(WAIT_POLL_SECONDS)
    except KeyboardInterrupt:
        print(
            f"\nStopped waiting. Deploy job {validated_id} keeps running on the server.",
            flush=True,
        )
        raise


def read_health(
    settings: Settings,
    runner: Runner,
    *,
    container: str,
    since: str,
    baseline_job: str | None = None,
) -> dict[str, Any]:
    """Read container health and new error signatures from the server."""
    validated_container = _validate_container(container)
    validated_since = _validate_iso_timestamp(since)
    args = ["health", "--container", validated_container, "--since", validated_since]
    if baseline_job is not None:
        args.extend(["--baseline-job", _validate_job_id(baseline_job)])

    cmd = _deploy_ssh_command(settings, args)
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_DEPLOY_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        if _is_ssh_transport_failure(res):
            raise DeployConnectionError(
                f"Could not read health for {validated_container}: {detail}"
            )
        raise DeployJobError(f"Could not read health for {validated_container}: {detail}")

    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise DeployJobError(
            f"Unreadable health response for {validated_container}: invalid JSON ({exc})."
        ) from exc

    if not isinstance(payload, dict):
        raise DeployJobError(
            f"Unreadable health response for {validated_container}: expected a JSON object."
        )

    required_fields = (
        ("running", bool),
        ("restarts", int),
        ("container_id", str),
        ("started_at", str),
        ("new_errors", list),
        ("known_errors", int),
    )
    for field_name, expected_type in required_fields:
        value = payload.get(field_name)
        if not isinstance(value, expected_type) or (
            expected_type is int and isinstance(value, bool)
        ):
            raise DeployJobError(
                f"Unreadable health response for {validated_container}: "
                f"invalid or missing '{field_name}'."
            )

    for entry in payload["new_errors"]:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("signature"), str)
            or not isinstance(entry.get("count"), int)
            or isinstance(entry.get("count"), bool)
        ):
            raise DeployJobError(
                f"Unreadable health response for {validated_container}: "
                "invalid entry in 'new_errors'."
            )

    return payload
