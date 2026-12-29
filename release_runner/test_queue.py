"""PC-side client for the remote Docker test queue (``release-runner test``)."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sys
import tarfile
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from release_runner.commits import (
    COMMIT_INPUT_RE,
    GIT_TIMEOUT_SECONDS,
    CommitError,
    resolve_commit,
)
from release_runner.config import Settings
from release_runner.runner import (
    CommandResult,
    Runner,
    quote_remote_path,
    run_git,
    run_scp,
    run_ssh,
)

OWNER_ENV_VAR = "RELEASE_RUNNER_OWNER"

LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
OWNER_RE = LABEL_RE
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[A-Za-z0-9][A-Za-z0-9._-]{0,39}-[0-9a-f]{4}$")
PYTHON_TEST_RE = re.compile(r"^tests/[A-Za-z0-9_./-]+\.py(::[A-Za-z0-9_\[\]:., =-]+)?$")
APP_LOCAL_TEST_RE = re.compile(r"^mobile/test/[A-Za-z0-9_./-]+\.dart$")

WATCH_POLL_SECONDS = 15.0
WATCH_PROGRESS_INTERVAL_SECONDS = 60.0
WATCH_RESUME_EVERY_N_POLLS = 10
WATCH_DISCONNECT_TIMEOUT_SECONDS = 1800.0  # 30 minutes
SSH_QUEUE_TIMEOUT_SECONDS = 20.0
SCP_UPLOAD_TIMEOUT_SECONDS = 600.0

RESULT_EXIT_CODES: dict[str, int] = {
    "passed": 0,
    "failed": 1,
    "stopped": 3,
    "never_started": 4,
}


MEAL_CHECK_TEST = "tests/test_meal_check.py"


class TestQueueError(Exception):
    """Expected user, validation, git, or remote queue error."""

    __test__ = False


class Clock(Protocol):
    """Clock and sleep interface so tests can control watch timing without sleeping."""

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Real clock backed by ``time.monotonic`` and ``time.sleep``."""

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class PreparedRun:
    """Validated local inputs for ``release-runner test run``."""

    commit_input: str
    label: str
    owner: str
    kind: str  # "python" or "app"
    full: bool
    git_paths: tuple[str, ...]
    remote_tests: tuple[str, ...]
    image: str
    image_tag_file: str | None


def validate_run_id(run_id: str) -> str:
    """Validate a run id before making any SSH call."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise TestQueueError(f"Invalid run id: {run_id!r}.")
    return run_id


def resolve_owner(explicit_owner: str | None, env: Mapping[str, str] | None = None) -> str:
    """Resolve the owner from ``--owner`` or ``RELEASE_RUNNER_OWNER``."""
    environ = os.environ if env is None else env
    raw = explicit_owner if explicit_owner is not None else environ.get(OWNER_ENV_VAR, "")
    owner = raw.strip()
    if not owner:
        raise TestQueueError(f"Owner is required. Pass --owner or set {OWNER_ENV_VAR}.")
    if not OWNER_RE.fullmatch(owner):
        raise TestQueueError(
            f"Invalid owner {owner!r}: must start with a letter or digit and use only "
            "letters, digits, '.', '_', or '-' (max 40 characters)."
        )
    return owner


def _validate_label(label: str) -> str:
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise TestQueueError(
            f"Invalid label {label!r}: must start with a letter or digit and use only "
            "letters, digits, '.', '_', or '-' (max 40 characters)."
        )
    return label


def _image_has_tag(image: str) -> bool:
    last_segment = image.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return False
    return bool(last_segment.rsplit(":", 1)[1])


def _classify_test_files(files: Sequence[str]) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Validate and classify test file arguments into ``(kind, git_paths, remote_tests)``."""
    kinds: set[str] = set()
    git_paths: list[str] = []
    remote_tests: list[str] = []

    for item in files:
        if not item or "\n" in item or "\r" in item or "\x00" in item or item.startswith("-"):
            raise TestQueueError(f"Invalid test file name: {item!r}.")
        file_part = item.split("::", 1)[0]
        if ".." in file_part.split("/") or "\\" in file_part:
            raise TestQueueError(f"Test file must not contain '..' or backslashes: {item!r}.")
        if PYTHON_TEST_RE.fullmatch(item):
            kinds.add("python")
            git_paths.append(file_part)
            remote_tests.append(item)
        elif APP_LOCAL_TEST_RE.fullmatch(item):
            kinds.add("app")
            git_paths.append(item)
            remote_tests.append(item.removeprefix("mobile/"))
        else:
            raise TestQueueError(
                f"Invalid test file {item!r}. Python tests must start with 'tests/' and end "
                "with '.py'; app tests must start with 'mobile/test/' and end with '.dart'."
            )

    if len(kinds) > 1:
        raise TestQueueError(
            "Cannot mix Python and app tests in one run. Start two separate runs."
        )
    kind = next(iter(kinds))
    return kind, tuple(dict.fromkeys(git_paths)), tuple(remote_tests)


def prepare_run(
    settings: Settings,
    *,
    commit: str,
    files: Sequence[str],
    label: str,
    owner: str | None,
    full: str | None,
    env: Mapping[str, str] | None = None,
) -> PreparedRun:
    """Validate all local arguments and settings for ``test run``."""
    resolved_owner = resolve_owner(owner, env=env)
    validated_label = _validate_label(label)

    if not COMMIT_INPUT_RE.fullmatch(commit):
        raise TestQueueError(
            f"Invalid commit {commit!r}: must be 7 to 40 hexadecimal characters."
        )

    if full and files:
        raise TestQueueError("Cannot specify test files together with --full.")
    if not full and not files:
        raise TestQueueError("Specify one or more test files or --full python|app.")

    if full:
        if full not in {"python", "app"}:
            raise TestQueueError("Value for --full must be 'python' or 'app'.")
        kind = full
        is_full = True
        git_paths: tuple[str, ...] = ()
        remote_tests: tuple[str, ...] = ()
    else:
        kind, git_paths, remote_tests = _classify_test_files(files)
        is_full = False

    if not settings.test_lock_path.startswith("/"):
        raise TestQueueError(
            "Setting 'test_lock_path' must be an absolute path on the server for 'test run'."
        )

    if kind == "python":
        image = settings.test_python_image
        image_tag_file = settings.test_python_image_tag_file
        if image_tag_file is None and not _image_has_tag(image):
            raise TestQueueError(
                "Setting 'test_python_image' must include a tag when "
                "'test_python_image_tag_file' is not set."
            )
        _check_extra_files_exist(settings)
    else:
        if not settings.test_app_image:
            raise TestQueueError("Setting 'test_app_image' is required for app test runs.")
        image = settings.test_app_image
        image_tag_file = None

    return PreparedRun(
        commit_input=commit,
        label=validated_label,
        owner=resolved_owner,
        kind=kind,
        full=is_full,
        git_paths=git_paths,
        remote_tests=remote_tests,
        image=image,
        image_tag_file=image_tag_file,
    )


def _check_extra_files_exist(settings: Settings) -> None:
    if not settings.test_extra_files:
        return
    if settings.test_data_path is None:
        raise TestQueueError("Setting 'test_data_path' is required when 'test_extra_files' is set.")
    missing: list[str] = []
    for rel_path in settings.test_extra_files:
        full_path = settings.test_data_path / rel_path
        if not full_path.is_file():
            missing.append(str(full_path))
    if missing:
        raise TestQueueError(
            f"Missing extra data file(s) required for Python test runs: {', '.join(missing)}"
        )


def _resolve_commit(runner: Runner, mayos_path: Path, commit_input: str) -> str:
    try:
        return resolve_commit(runner, mayos_path, commit_input, timeout=GIT_TIMEOUT_SECONDS)
    except CommitError as exc:
        raise TestQueueError(str(exc)) from exc


def _check_files_in_commit(
    runner: Runner,
    mayos_path: Path,
    sha: str,
    git_paths: Sequence[str],
) -> None:
    missing: list[str] = []
    for path in git_paths:
        res = run_git(
            runner,
            ["cat-file", "-e", f"{sha}:{path}"],
            cwd=mayos_path,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if not res.ok:
            missing.append(path)
    if missing:
        raise TestQueueError(
            f"File(s) not found in commit {sha[:8]}: {', '.join(missing)}"
        )


def _build_archive(
    runner: Runner,
    settings: Settings,
    *,
    sha: str,
    kind: str,
    tmp_dir: Path,
) -> Path:
    tar_path = tmp_dir / "source.tar"
    gz_path = tmp_dir / "source.tar.gz"
    res = run_git(
        runner,
        [
            "-c",
            "core.autocrlf=false",
            "archive",
            "--format=tar",
            f"--output={tar_path}",
            sha,
        ],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        detail = res.stderr.strip() or f"git archive exited with code {res.returncode}"
        raise TestQueueError(f"Could not archive commit {sha[:8]}: {detail}")

    if kind == "python" and settings.test_extra_files and settings.test_data_path is not None:
        with tarfile.open(tar_path, "a") as tf:
            for rel_path in settings.test_extra_files:
                tf.add(settings.test_data_path / rel_path, arcname=rel_path)

    with tar_path.open("rb") as src_fh, gzip.open(gz_path, "wb", compresslevel=1) as dst_fh:
        shutil.copyfileobj(src_fh, dst_fh)
    return gz_path


def _worker_source_path() -> Path:
    return Path(__file__).resolve().parent / "server_queue.py"


def install_server_script(
    runner: Runner,
    settings: Settings,
    script_name: str,
    *,
    source_path: Path | None = None,
) -> None:
    """Upload a server-side script under its content hash and atomically update its symlink."""
    script_path = source_path or (Path(__file__).resolve().parent / script_name)
    try:
        script_bytes = script_path.read_bytes()
    except OSError as exc:
        raise TestQueueError(f"Could not read local {script_name}: {exc}") from exc

    stem = Path(script_name).stem
    suffix = Path(script_name).suffix
    digest = hashlib.sha256(script_bytes).hexdigest()[:12]
    versioned_name = f"{stem}-{digest}{suffix}"
    qdir = quote_remote_path(settings.test_queue_path)
    link_tmp = f".{script_name}.link.{secrets.token_hex(4)}"

    check_cmd = (
        f"QDIR={qdir}; "
        'mkdir -p "$QDIR/incoming" && '
        f'if [ -f "$QDIR/{versioned_name}" ]; then '
        f'ln -s {shlex.quote(versioned_name)} "$QDIR/{link_tmp}" && '
        f'mv -Tf "$QDIR/{link_tmp}" "$QDIR/{script_name}" && '
        'echo "PRESENT"; '
        'else echo "MISSING"; fi'
    )
    check_res = run_ssh(
        runner,
        settings.ssh_target,
        check_cmd,
        timeout=SSH_QUEUE_TIMEOUT_SECONDS,
    )
    if not check_res.ok:
        detail = _strip_error_prefix(check_res.stderr) or (
            f"SSH exited with code {check_res.returncode}"
        )
        raise TestQueueError(f"Could not check remote {script_name}: {detail}")

    if "PRESENT" in check_res.stdout.splitlines():
        return

    part_name = f"{versioned_name}.part.{secrets.token_hex(4)}"
    remote_part = f"{settings.test_queue_path.rstrip('/')}/{part_name}"
    scp_res = run_scp(
        runner,
        script_path,
        settings.ssh_target,
        remote_part,
        timeout=SCP_UPLOAD_TIMEOUT_SECONDS,
    )
    if not scp_res.ok:
        detail = scp_res.stderr.strip() or f"scp exited with code {scp_res.returncode}"
        raise TestQueueError(f"Could not upload {script_name}: {detail}")

    activate_cmd = (
        f"QDIR={qdir}; "
        f'mv -f "$QDIR/{part_name}" "$QDIR/{versioned_name}" && '
        f'ln -s {shlex.quote(versioned_name)} "$QDIR/{link_tmp}" && '
        f'mv -Tf "$QDIR/{link_tmp}" "$QDIR/{script_name}"'
    )
    act_res = run_ssh(
        runner,
        settings.ssh_target,
        activate_cmd,
        timeout=SSH_QUEUE_TIMEOUT_SECONDS,
    )
    if not act_res.ok:
        detail = _strip_error_prefix(act_res.stderr) or (
            f"SSH exited with code {act_res.returncode}"
        )
        raise TestQueueError(f"Could not install {script_name} on server: {detail}")


def _install_worker(runner: Runner, settings: Settings) -> None:
    install_server_script(
        runner,
        settings,
        "server_queue.py",
        source_path=_worker_source_path(),
    )


def _is_ssh_transport_failure(res: CommandResult) -> bool:
    return res.timed_out or res.returncode == 255


def _strip_error_prefix(text: str) -> str:
    cleaned = text.strip()
    while cleaned.startswith("Error: "):
        cleaned = cleaned.removeprefix("Error: ").strip()
    return cleaned


def _queue_ssh_command(settings: Settings, subcommand_args: Sequence[str]) -> str:
    qdir = quote_remote_path(settings.test_queue_path)
    quoted = " ".join(shlex.quote(arg) for arg in subcommand_args)
    return f'QDIR={qdir}; python3 "$QDIR/server_queue.py" --root "$QDIR" {quoted}'


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def _food_inputs(settings: Settings, prepared: PreparedRun) -> str | None:
    """The remote folder with production's food values, only for the Meal check."""
    if MEAL_CHECK_TEST not in prepared.git_paths:
        return None
    if set(prepared.git_paths) != {MEAL_CHECK_TEST}:
        raise TestQueueError(f"Run {MEAL_CHECK_TEST} on its own, without other test files.")
    if settings.test_food_inputs_path is None:
        raise TestQueueError(
            f"Setting 'test_food_inputs_path' is required to run {MEAL_CHECK_TEST}."
        )
    return settings.test_food_inputs_path


def run_test_command(
    settings: Settings,
    runner: Runner,
    *,
    commit: str,
    files: Sequence[str],
    label: str,
    owner: str | None,
    full: str | None,
    wait: bool,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
) -> int:
    """Prepare a commit, upload it, enqueue the test run, and optionally watch it."""
    prepared = prepare_run(
        settings,
        commit=commit,
        files=files,
        label=label,
        owner=owner,
        full=full,
        env=env,
    )
    food_inputs = _food_inputs(settings, prepared)

    try:
        sha = _resolve_commit(runner, settings.mayos_path, prepared.commit_input)
        if prepared.git_paths:
            _check_files_in_commit(runner, settings.mayos_path, sha, prepared.git_paths)

        archive_name = f"{prepared.label}-{secrets.token_hex(4)}.tar.gz"
        part_name = f"{archive_name}.part"

        with tempfile.TemporaryDirectory(prefix="release-runner-") as tmp_dir_str:
            gz_path = _build_archive(
                runner,
                settings,
                sha=sha,
                kind=prepared.kind,
                tmp_dir=Path(tmp_dir_str),
            )
            _install_worker(runner, settings)

            size_mb = gz_path.stat().st_size / (1024 * 1024)
            print(f"Uploading {size_mb:.1f} MB...", flush=True)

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
                raise TestQueueError(f"Could not upload test archive: {detail}")

        request_payload = {
            "label": prepared.label,
            "owner": prepared.owner,
            "commit": sha,
            "kind": prepared.kind,
            "full": prepared.full,
            "tests": list(prepared.remote_tests),
            "archive": archive_name,
            "lock_path": settings.test_lock_path,
            "image": prepared.image,
            "image_tag_file": prepared.image_tag_file,
        }
        if food_inputs is not None:
            request_payload["food_inputs"] = food_inputs
        qdir = quote_remote_path(settings.test_queue_path)
        req_json_arg = shlex.quote(json.dumps(request_payload, separators=(",", ":")))
        enqueue_cmd = (
            f"QDIR={qdir}; "
            f'mv -f "$QDIR/incoming/{part_name}" "$QDIR/incoming/{archive_name}" && '
            f'python3 "$QDIR/server_queue.py" --root "$QDIR" enqueue --request {req_json_arg}'
        )
        enq_res = run_ssh(
            runner,
            settings.ssh_target,
            enqueue_cmd,
            timeout=SSH_QUEUE_TIMEOUT_SECONDS,
        )
        if not enq_res.ok:
            if _is_ssh_transport_failure(enq_res):
                raise TestQueueError(
                    "Lost connection while queueing. The run may have started: "
                    "check 'release-runner test list' before trying again."
                )
            cleanup_cmd = (
                f"QDIR={qdir}; "
                f'rm -f "$QDIR/incoming/{part_name}" "$QDIR/incoming/{archive_name}"'
            )
            run_ssh(runner, settings.ssh_target, cleanup_cmd, timeout=SSH_QUEUE_TIMEOUT_SECONDS)
            detail = _strip_error_prefix(enq_res.stderr) or (
                f"enqueue exited with code {enq_res.returncode}"
            )
            raise TestQueueError(f"Could not enqueue test run: {detail}")
    except KeyboardInterrupt:
        print("\nCancelled. Nothing was queued.", flush=True)
        return 130

    try:
        view = json.loads(enq_res.stdout)
    except json.JSONDecodeError as exc:
        raise TestQueueError(f"Unexpected response from server enqueue: {exc}") from exc
    if not isinstance(view, dict) or not isinstance(view.get("id"), str):
        raise TestQueueError("Server enqueue response did not include a run id.")

    run_id = view["id"]
    waiting_for = view.get("waiting_for")
    print(f"Queued run: {run_id}")
    if waiting_for:
        print(f"Waiting for: {waiting_for}")
    else:
        print(f"Status: {view.get('status', 'waiting')}")
    print(f"release-runner test watch {run_id}")

    if wait:
        return watch_run(settings, runner, run_id, clock=clock)
    return 0


def fetch_queue_list(settings: Settings, runner: Runner) -> dict[str, Any] | None:
    """Fetch and parse ``server_queue.py list --json`` from the server.

    Returns ``None`` when the test queue is not installed on the server yet.
    Raises ``TestQueueError`` when SSH fails or the JSON payload is invalid.
    """
    qdir = quote_remote_path(settings.test_queue_path)
    cmd = (
        f"QDIR={qdir}; "
        'if [ ! -f "$QDIR/server_queue.py" ]; then echo "NO_QUEUE"; exit 0; fi; '
        'python3 "$QDIR/server_queue.py" --root "$QDIR" list --json'
    )
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_QUEUE_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        raise TestQueueError(f"Could not list remote test queue: {detail}")

    if res.stdout.strip() == "NO_QUEUE":
        return None

    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise TestQueueError(f"Invalid JSON from server list: {exc}") from exc
    if not isinstance(payload, dict):
        raise TestQueueError("Unexpected JSON format from server list.")
    return payload


def list_runs(settings: Settings, runner: Runner, *, as_json: bool) -> int:
    """List remote test runs."""
    payload = fetch_queue_list(settings, runner)
    if payload is None:
        if as_json:
            print(
                json.dumps(
                    {"installed": False, "runs": [], "worker_alive": False, "free_bytes": None},
                    indent=2,
                )
            )
        else:
            print("No test queue on the server yet.")
        return 0

    if as_json:
        print(json.dumps(payload, indent=2))
        return 0

    print(format_list_table(payload))
    return 0


def format_list_table(payload: Mapping[str, Any]) -> str:
    """Format the server's ``list --json`` payload as a plain-English table."""
    runs = payload.get("runs") or []
    lines: list[str] = []
    if not runs:
        lines.append("No runs in the queue.")
    else:
        headers = (
            "ID",
            "OWNER",
            "STATE",
            "PROGRESS",
            "FAILURES",
            "STARTED",
            "LAST TEST",
            "WAITING FOR",
        )
        rows: list[tuple[str, ...]] = [headers]
        for run in runs:
            status = str(run.get("status") or "")
            result = run.get("result")
            state = f"{status} ({result})" if status == "finished" and result else status
            done = int(run.get("done") or 0)
            total = run.get("total")
            progress = f"{done} of {total}" if total is not None else str(done)
            failures = str(len(run.get("failures") or []))
            started = str(run.get("started_at") or "-")
            last_test = str(run.get("last_test") or "-")
            waiting_for = str(run.get("waiting_for") or "-")
            rows.append(
                (
                    str(run.get("id") or ""),
                    str(run.get("owner") or ""),
                    state,
                    progress,
                    failures,
                    started,
                    last_test,
                    waiting_for,
                )
            )
        widths = [max(len(row[col]) for row in rows) for col in range(len(headers))]
        for row in rows:
            lines.append("  ".join(row[col].ljust(widths[col]) for col in range(len(headers))))

    free_bytes = payload.get("free_bytes")
    free_text = (
        f"{free_bytes / (1024**3):.1f} GiB" if isinstance(free_bytes, int) else "unknown"
    )
    worker_text = "alive" if payload.get("worker_alive") else "stopped"
    lines.append(f"Free disk: {free_text} | Worker: {worker_text}")
    return "\n".join(lines)


def show_run(settings: Settings, runner: Runner, run_id: str, *, as_json: bool) -> int:
    """Show one run with all failures."""
    validated_id = validate_run_id(run_id)
    cmd = _queue_ssh_command(settings, ["show", validated_id, "--json"])
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_QUEUE_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"Server exited with code {res.returncode}"
        raise TestQueueError(detail)
    try:
        view = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise TestQueueError(f"Invalid JSON from server show: {exc}") from exc
    if not isinstance(view, dict):
        raise TestQueueError("Unexpected JSON format from server show.")

    if as_json:
        print(json.dumps(view, indent=2))
        return 0

    print(format_run_details(view))
    return 0


def format_run_details(view: Mapping[str, Any]) -> str:
    """Format one run view with all failures in plain English."""
    done = int(view.get("done") or 0)
    total = view.get("total")
    progress = f"{done} of {total}" if total is not None else str(done)
    kind = str(view.get("kind") or "")
    scope = "full" if view.get("full") else "subset"
    lines = [
        f"Run:        {view.get('id')}",
        f"Label:      {view.get('label')}",
        f"Owner:      {view.get('owner')}",
        f"Commit:     {view.get('commit')}",
        f"Kind:       {kind} ({scope})",
        f"Status:     {view.get('status')}",
        f"Result:     {view.get('result') or 'none'}",
        f"Reason:     {view.get('reason') or 'none'}",
        f"Progress:   {progress}",
        f"Started:    {view.get('started_at') or 'none'}",
        f"Finished:   {view.get('finished_at') or 'none'}",
        f"Last test:  {view.get('last_test') or 'none'}",
        f"Waiting:    {view.get('waiting_for') or 'none'}",
    ]
    failures = view.get("failures") or []
    if failures:
        lines.append(f"Failures ({len(failures)}):")
        for failure in failures:
            lines.append(f"  {failure}")
    for note in view.get("notes") or []:
        lines.append(f"Note: {note.get('text')}")
    for transcript in view.get("transcripts") or []:
        lines.append(f"What happened in {transcript.get('test')}:")
        lines.extend(f"  {line}" for line in str(transcript.get("text") or "").splitlines())
    return "\n".join(lines)


def watch_run(
    settings: Settings,
    runner: Runner,
    run_id: str,
    *,
    clock: Clock | None = None,
) -> int:
    """Poll a remote run until it finishes, handling disconnects and Ctrl+C."""
    validated_id = validate_run_id(run_id)
    active_clock = clock or SystemClock()
    show_cmd = _queue_ssh_command(settings, ["show", validated_id, "--json"])
    resume_cmd = _queue_ssh_command(settings, ["resume"])

    last_state: tuple[str, str | None] | None = None
    last_progress: tuple[int, int | None, str | None] | None = None
    last_progress_printed_at: float | None = None
    seen_failures: list[str] = []
    disconnected_since: float | None = None
    poll_count = 0

    try:
        while True:
            poll_count += 1
            res = run_ssh(
                runner,
                settings.ssh_target,
                show_cmd,
                timeout=SSH_QUEUE_TIMEOUT_SECONDS,
            )

            if not res.ok:
                if _is_ssh_transport_failure(res):
                    now = active_clock.monotonic()
                    if disconnected_since is None:
                        disconnected_since = now
                        print(
                            "Lost connection to the server; the run goes on there. Trying again.",
                            flush=True,
                        )
                    elif (now - disconnected_since) >= WATCH_DISCONNECT_TIMEOUT_SECONDS:
                        print(
                            "Error: Lost connection to the server for 30 minutes. Giving up.",
                            file=sys.stderr,
                        )
                        return 5
                    active_clock.sleep(WATCH_POLL_SECONDS)
                    continue
                detail = _strip_error_prefix(res.stderr) or (
                    f"Server exited with code {res.returncode}."
                )
                print(f"Error: {detail}", file=sys.stderr)
                return 2

            disconnected_since = None
            try:
                view = json.loads(res.stdout)
            except json.JSONDecodeError as exc:
                print(f"Error: Invalid JSON from server show: {exc}", file=sys.stderr)
                return 2
            if not isinstance(view, dict):
                print("Error: Unexpected JSON from server show.", file=sys.stderr)
                return 2

            status = str(view.get("status") or "")
            waiting_for = view.get("waiting_for")
            state_key = (status, str(waiting_for) if waiting_for is not None else None)
            if state_key != last_state:
                last_state = state_key
                if waiting_for:
                    print(f"State: {status} (waiting for {waiting_for})", flush=True)
                else:
                    print(f"State: {status}", flush=True)

            failures = list(view.get("failures") or [])
            if len(failures) > len(seen_failures):
                for item in failures[len(seen_failures) :]:
                    print(f"Failure: {item}", flush=True)
                seen_failures = failures

            done = int(view.get("done") or 0)
            total = view.get("total")
            last_test = view.get("last_test")
            progress_key = (done, total if isinstance(total, int) else None, last_test)
            now = active_clock.monotonic()
            if (
                status == "running"
                and progress_key != last_progress
                and (
                    last_progress_printed_at is None
                    or (now - last_progress_printed_at) >= WATCH_PROGRESS_INTERVAL_SECONDS
                )
            ):
                last_progress = progress_key
                last_progress_printed_at = now
                prog = f"{done} of {total}" if isinstance(total, int) else str(done)
                tail = f" (last: {last_test})" if last_test else ""
                print(f"Progress: {prog}{tail}", flush=True)

            if status == "finished":
                return _print_watch_summary(view)

            if poll_count % WATCH_RESUME_EVERY_N_POLLS == 0:
                run_ssh(
                    runner,
                    settings.ssh_target,
                    resume_cmd,
                    timeout=SSH_QUEUE_TIMEOUT_SECONDS,
                )

            active_clock.sleep(WATCH_POLL_SECONDS)
    except KeyboardInterrupt:
        print(
            f"\nStopped watching. The run goes on on the server.\n"
            f"Watch again with: release-runner test watch {validated_id}",
            flush=True,
        )
        return 130


def _print_watch_summary(view: Mapping[str, Any]) -> int:
    result = str(view.get("result") or "failed")
    reason = view.get("reason")
    last_test = view.get("last_test") or "none"
    failures = list(view.get("failures") or [])

    print(f"Result: {result}", flush=True)
    if reason:
        print(f"Reason: {reason}", flush=True)
    if failures:
        print(f"Failures ({len(failures)}):", flush=True)
        for item in failures:
            print(f"  {item}", flush=True)
    print(f"Last finished test: {last_test}", flush=True)
    return RESULT_EXIT_CODES.get(result, 1)


def stop_run(
    settings: Settings,
    runner: Runner,
    run_id: str,
    *,
    owner: str | None,
    env: Mapping[str, str] | None = None,
) -> int:
    """Stop a remote waiting or running run, passing on the server's message and exit code."""
    validated_id = validate_run_id(run_id)
    resolved_owner = resolve_owner(owner, env=env)
    cmd = _queue_ssh_command(settings, ["stop", validated_id, "--owner", resolved_owner])
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_QUEUE_TIMEOUT_SECONDS)
    if _is_ssh_transport_failure(res):
        detail = res.stderr.strip() or f"SSH exited with code {res.returncode}"
        raise TestQueueError(f"Could not contact server to stop run: {detail}")
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip(), file=sys.stderr)
    return res.returncode


def resume_queue(settings: Settings, runner: Runner) -> int:
    """Ask the server to resume the queue worker if unfinished runs exist."""
    cmd = _queue_ssh_command(settings, ["resume"])
    res = run_ssh(runner, settings.ssh_target, cmd, timeout=SSH_QUEUE_TIMEOUT_SECONDS)
    if not res.ok:
        detail = _strip_error_prefix(res.stderr) or f"SSH exited with code {res.returncode}"
        raise TestQueueError(f"Could not resume remote test queue: {detail}")
    if res.stdout.strip():
        print(res.stdout.strip())
    return 0


# ---------------------------------------------------------------------------
# Dry-run step planners
# ---------------------------------------------------------------------------


def plan_test_run_steps(
    settings: Settings,
    *,
    commit: str,
    files: Sequence[str],
    label: str,
    owner: str | None,
    full: str | None,
    wait: bool,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return the numbered steps ``test run`` would execute without running anything."""
    prepared = prepare_run(
        settings,
        commit=commit,
        files=files,
        label=label,
        owner=owner,
        full=full,
        env=env,
    )
    steps = [
        (
            f"Resolve commit {prepared.commit_input} in {settings.mayos_path} "
            "(fetching origin if needed)"
        ),
    ]
    if prepared.git_paths:
        steps.append(
            f"Verify {len(prepared.git_paths)} test file(s) exist in commit {prepared.commit_input}"
        )
    extra_note = (
        f" and add {len(settings.test_extra_files)} extra file(s)"
        if prepared.kind == "python" and settings.test_extra_files
        else ""
    )
    steps.extend(
        [
            f"Create gzipped git archive for {prepared.commit_input}{extra_note}",
            (
                f"Install or link server_queue.py in {settings.test_queue_path} "
                f"on {settings.ssh_target}"
            ),
            f"Upload archive to {settings.test_queue_path}/incoming/ on {settings.ssh_target}",
            (
                f"Enqueue {prepared.kind} {'full' if prepared.full else 'subset'} run "
                f"'{prepared.label}' as '{prepared.owner}' using image '{prepared.image}'"
            ),
        ]
    )
    if wait:
        steps.append("Watch the run until it finishes")
    return steps


def plan_test_list_steps(settings: Settings) -> list[str]:
    return [
        f"SSH {settings.ssh_target}: run server_queue.py list --json in {settings.test_queue_path}"
    ]


def plan_test_show_steps(settings: Settings, run_id: str) -> list[str]:
    validated_id = validate_run_id(run_id)
    return [
        f"SSH {settings.ssh_target}: run server_queue.py show {validated_id} --json "
        f"in {settings.test_queue_path}"
    ]


def plan_test_watch_steps(settings: Settings, run_id: str) -> list[str]:
    validated_id = validate_run_id(run_id)
    return [
        f"SSH {settings.ssh_target}: poll server_queue.py show {validated_id} --json "
        f"every {int(WATCH_POLL_SECONDS)}s until finished (calling resume every "
        f"{WATCH_RESUME_EVERY_N_POLLS}th poll)"
    ]


def plan_test_stop_steps(
    settings: Settings,
    run_id: str,
    *,
    owner: str | None,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    validated_id = validate_run_id(run_id)
    resolved_owner = resolve_owner(owner, env=env)
    return [
        f"SSH {settings.ssh_target}: run server_queue.py stop {validated_id} "
        f"--owner {resolved_owner} in {settings.test_queue_path}"
    ]


def plan_test_resume_steps(settings: Settings) -> list[str]:
    return [f"SSH {settings.ssh_target}: run server_queue.py resume in {settings.test_queue_path}"]
