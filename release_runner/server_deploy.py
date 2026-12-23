"""Self-contained server-side detached deploy worker for release-runner.

This module is copied as a single file to a Linux server and run with system
Python 3.12 (standard library only, no imports from ``release_runner``).
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

DEFAULT_ROOT = Path.home() / ".release-runner"
MAX_JOBS_IN_LIST = 10
OUTPUT_TAIL_LINES = 40
MAX_REASON_LINE_CHARS = 300
RETENTION_FINISHED_DAYS = 90
START_WAIT_SECONDS = 10.0
START_POLL_SECONDS = 0.05
WORKER_LOCK_WAIT_SECONDS = 5.0
WORKER_LOCK_RETRY_SECONDS = 0.25
LOCK_PROBE_WAIT_SECONDS = 1.0
LOCK_PROBE_RETRY_SECONDS = 0.1
INTERRUPTED_GRACE_SECONDS = 15.0
DOCKER_CMD_TIMEOUT_SECONDS = 60.0

INTERRUPTED_REASON = "The server job stopped before it finished (for example a reboot)."
VALID_KINDS = frozenset({"pull", "rollback", "staging"})
REQUEST_KEYS = frozenset({"kind", "commit", "archive", "container"})

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
JOB_ID_RE = re.compile(r"^\d{8}-\d{6}-(pull|rollback|staging)-[0-9a-f]{4}$")
CONTAINER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
STAGING_UPLOAD_DIR_RE = re.compile(r"^/opt/mayos/state/staging/upload\.[A-Za-z0-9]+$")
LOGGER_NAME_RE = re.compile(r"^[A-Za-z0-9_.]{1,100}$")
ISO_TIMESTAMP_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})$"
)

PYTHON_LOG_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\s+-\s+(\S+)\s+-\s+(ERROR|CRITICAL)\s+-"
)
UVICORN_LOG_RE = re.compile(r"^(ERROR|CRITICAL):(?:\s|$)")
EXCEPTION_CLASS_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.]*)(?::|$)")

SSH_WRAPPER_SCRIPT = (
    "#!/bin/bash\n"
    "# The release job already runs on the server: run the command here instead of over SSH.\n"
    'if [ "${1:-}" != "deploy@localhost" ]; then\n'
    '    echo "Error: Refusing SSH target \'${1:-}\'; only deploy@localhost is allowed." >&2\n'
    "    exit 1\n"
    "fi\n"
    "shift\n"
    'exec bash -c "$*"\n'
)


class DeployError(Exception):
    """Expected operational or validation error reported cleanly to stderr."""


class Clock(Protocol):
    """Clock and sleep interface so tests can control time without sleeping."""

    def now(self) -> datetime: ...

    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """Real clock backed by datetime and time."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class CommandExecutor(Protocol):
    """Interface for running external deploy commands."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        output_path: Path,
        capture_stdout: bool = False,
    ) -> tuple[int, str]: ...


class DockerBackend(Protocol):
    """Interface for reading container status and streaming logs."""

    def inspect(self, container: str) -> dict[str, Any]: ...

    def error_signatures(self, container: str, *, since: str | None = None) -> dict[str, int]: ...


class SubprocessCommandExecutor:
    """Runs deploy commands with ``shell=False``, ``stdin=DEVNULL``, and ``close_fds=True``."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        output_path: Path,
        capture_stdout: bool = False,
    ) -> tuple[int, str]:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        if capture_stdout:
            with output_path.open("ab") as out_fh:
                proc = subprocess.Popen(
                    list(argv),
                    cwd=str(cwd),
                    env=dict(env),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=out_fh,
                    close_fds=True,
                    shell=False,
                )
                stdout_bytes, _ = proc.communicate()
                if stdout_bytes:
                    out_fh.write(stdout_bytes)
                    out_fh.flush()
            stdout_text = (stdout_bytes or b"").decode("utf-8", errors="replace")
            return int(proc.returncode), stdout_text

        with output_path.open("ab") as out_fh:
            proc = subprocess.Popen(
                list(argv),
                cwd=str(cwd),
                env=dict(env),
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=out_fh,
                close_fds=True,
                shell=False,
            )
            returncode = proc.wait()
        return int(returncode), ""


class SubprocessDockerBackend:
    """Real Docker reader using ``sudo -n docker`` with ``shell=False``."""

    def inspect(self, container: str) -> dict[str, Any]:
        argv = ["sudo", "-n", "docker", "inspect", container]
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DOCKER_CMD_TIMEOUT_SECONDS,
                close_fds=True,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise DeployError(f"Could not inspect container {container}: {exc}") from exc

        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"exit code {completed.returncode}"
            raise DeployError(f"Could not inspect container {container}: {detail}")

        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise DeployError(f"Invalid JSON from docker inspect for {container}: {exc}") from exc

        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            raise DeployError(f"Unexpected docker inspect output for {container}.")

        entry = payload[0]
        state = entry.get("State")
        if not isinstance(state, dict):
            raise DeployError(f"Missing container state in docker inspect for {container}.")

        container_id = entry.get("Id")
        started_at = state.get("StartedAt")
        restarts = entry.get("RestartCount", 0)
        if not isinstance(container_id, str) or not container_id:
            raise DeployError(f"Missing container id in docker inspect for {container}.")
        if not isinstance(started_at, str) or not started_at:
            raise DeployError(f"Missing started_at in docker inspect for {container}.")
        if not isinstance(restarts, int):
            raise DeployError(f"Invalid RestartCount in docker inspect for {container}.")

        return {
            "running": bool(state.get("Running", False)),
            "restarts": restarts,
            "container_id": container_id,
            "started_at": started_at,
        }

    def error_signatures(self, container: str, *, since: str | None = None) -> dict[str, int]:
        argv = ["sudo", "-n", "docker", "logs"]
        if since is not None:
            argv.extend(["--since", since])
        argv.append(container)

        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                close_fds=True,
                shell=False,
            )
        except OSError as exc:
            raise DeployError(f"Could not read logs for container {container}: {exc}") from exc

        assert proc.stdout is not None
        try:
            counts = collect_error_signatures(proc.stdout)
        finally:
            with contextlib.suppress(OSError):
                proc.stdout.close()
        returncode = proc.wait()
        if returncode != 0:
            raise DeployError(
                f"Could not read logs for container {container} (exit code {returncode})."
            )
        return counts


# ---------------------------------------------------------------------------
# Locking helpers
# ---------------------------------------------------------------------------


def _require_fcntl() -> Any:
    if fcntl is None:
        raise DeployError("File locking requires fcntl and is only supported on Linux/Unix.")
    return fcntl


def acquire_nonblocking_lock(path: Path) -> int | None:
    """Try to acquire an exclusive flock without blocking. Returns fd or None."""
    mod = _require_fcntl()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        mod.flock(fd, mod.LOCK_EX | mod.LOCK_NB)
        return fd
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise


def release_lock_fd(fd: int) -> None:
    """Unlock and close a lock file descriptor."""
    mod = _require_fcntl()
    with contextlib.suppress(OSError):
        mod.flock(fd, mod.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def is_file_locked(path: Path) -> bool:
    """Return True if another process holds an flock on ``path``. Creates nothing."""
    if not path.exists():
        return False
    mod = _require_fcntl()
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return False
    try:
        mod.flock(fd, mod.LOCK_EX | mod.LOCK_NB)
    except OSError as exc:
        return exc.errno in (errno.EACCES, errno.EAGAIN)
    else:
        with contextlib.suppress(OSError):
            mod.flock(fd, mod.LOCK_UN)
        return False
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


# ---------------------------------------------------------------------------
# Time, validation, and JSON helpers
# ---------------------------------------------------------------------------


def format_utc(dt: datetime) -> str:
    """Format a datetime as ISO-8601 UTC with a trailing Z."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp."""
    if not value or not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def validate_iso_timestamp(value: str) -> str:
    """Strictly validate an ISO-8601 timestamp string."""
    if (
        not isinstance(value, str)
        or "\n" in value
        or "\r" in value
        or not ISO_TIMESTAMP_RE.fullmatch(value)
    ):
        raise DeployError(f"Invalid ISO timestamp: {value!r}.")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DeployError(f"Invalid ISO timestamp: {value!r}.") from exc
    return value


def validate_job_id(job_id: str) -> str:
    """Validate a job id before using it in any path."""
    if (
        not isinstance(job_id, str)
        or "\n" in job_id
        or "\r" in job_id
        or not JOB_ID_RE.fullmatch(job_id)
    ):
        raise DeployError(f"Invalid job id: {job_id!r}.")
    return job_id


def validate_container_name(container: str) -> str:
    """Validate a Docker container name."""
    if (
        not isinstance(container, str)
        or "\n" in container
        or "\r" in container
        or not CONTAINER_RE.fullmatch(container)
    ):
        raise DeployError(f"Invalid container name: {container!r}.")
    return container


def _is_abs_path(value: str) -> bool:
    if not value or "\x00" in value or "\n" in value or "\r" in value:
        return False
    if ".." in Path(value).parts:
        return False
    return value.startswith("/") or Path(value).is_absolute()


def validate_request(raw: Any, root: Path) -> dict[str, Any]:
    """Validate a start request payload and return a clean copy."""
    if not isinstance(raw, dict):
        raise DeployError("Request must be a JSON object.")

    unknown_keys = sorted(set(raw.keys()) - REQUEST_KEYS)
    if unknown_keys:
        raise DeployError(f"Unknown request key(s): {', '.join(unknown_keys)}.")

    missing_keys = sorted(REQUEST_KEYS - set(raw.keys()))
    if missing_keys:
        raise DeployError(f"Missing request key(s): {', '.join(missing_keys)}.")

    kind = raw["kind"]
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        raise DeployError("Request 'kind' must be 'pull', 'rollback', or 'staging'.")

    commit = raw["commit"]
    if (
        not isinstance(commit, str)
        or "\n" in commit
        or "\r" in commit
        or not COMMIT_RE.fullmatch(commit)
    ):
        raise DeployError("Request 'commit' must be 40 lowercase hex characters.")

    container = validate_container_name(raw["container"])
    has_staging = "staging" in container.lower()
    if kind == "staging" and not has_staging:
        raise DeployError(
            f"Refusing staging job for container {container!r}: "
            "container name must contain 'staging'."
        )
    if kind in {"pull", "rollback"} and has_staging:
        raise DeployError(
            f"Refusing {kind} job for container {container!r}: "
            "production container name must not contain 'staging'."
        )

    archive = raw["archive"]
    if not isinstance(archive, str) or not _is_abs_path(archive):
        raise DeployError("Request 'archive' must be an absolute path inside incoming/.")
    if not archive.endswith(".tar.gz"):
        raise DeployError("Request 'archive' must end with '.tar.gz'.")

    incoming_dir = (root.expanduser().resolve() / "incoming").resolve()
    archive_path = Path(archive)
    if archive_path.name in {"", ".tar.gz", ".", ".."}:
        raise DeployError("Request 'archive' must have a valid file name.")
    resolved_archive = archive_path.resolve()
    if resolved_archive.parent != incoming_dir:
        raise DeployError("Request 'archive' must be directly inside <root>/incoming/.")

    return {
        "kind": kind,
        "commit": commit,
        "archive": str(resolved_archive),
        "container": container,
    }


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    content = json.dumps(data, indent=2, sort_keys=True) + "\n"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DeployError(f"Could not read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise DeployError(f"Invalid JSON object in {path.name}.")
    return data


def _read_output_tail(path: Path, max_lines: int = OUTPUT_TAIL_LINES) -> list[str]:
    if not path.is_file():
        return []
    tail: deque[str] = deque(maxlen=max_lines)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                tail.append(line.rstrip("\r\n"))
    except OSError:
        return []
    return list(tail)


def _last_non_empty_line(path: Path, max_chars: int = MAX_REASON_LINE_CHARS) -> str:
    if not path.is_file():
        return ""
    last = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    last = stripped
    except OSError:
        return ""
    return last[:max_chars]


# ---------------------------------------------------------------------------
# Error signature extraction (privacy-safe: messages never leave this function)
# ---------------------------------------------------------------------------


def collect_error_signatures(lines: Iterable[str]) -> dict[str, int]:
    """Count error signatures from container log lines without keeping message text."""
    counts: dict[str, int] = {}
    in_traceback = False

    def _add(signature: str) -> None:
        counts[signature] = counts.get(signature, 0) + 1

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")

        if in_traceback:
            if not line or line[0] in (" ", "\t"):
                continue
            in_traceback = False
            if line.startswith("Traceback (most recent call last):"):
                in_traceback = True
                continue
            exc_match = EXCEPTION_CLASS_RE.match(line)
            if exc_match:
                _add(f"EXCEPTION {exc_match.group(1)}")
            else:
                _add("EXCEPTION unknown")
            continue

        if line.startswith("Traceback (most recent call last):"):
            in_traceback = True
            continue

        py_match = PYTHON_LOG_RE.match(line)
        if py_match:
            raw_logger = py_match.group(1)
            level = py_match.group(2)
            safe_logger = raw_logger if LOGGER_NAME_RE.fullmatch(raw_logger) else "unknown"
            _add(f"{level} {safe_logger}")
            continue

        uv_match = UVICORN_LOG_RE.match(line)
        if uv_match:
            _add(f"{uv_match.group(1)} uvicorn")
            continue

    return counts


# ---------------------------------------------------------------------------
# Deploy filesystem store
# ---------------------------------------------------------------------------


class DeployStore:
    """Manages ``<root>/deploys/<job id>/`` files and ``<root>/deploy.lock``."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.incoming_dir = self.root / "incoming"
        self.deploys_dir = self.root / "deploys"
        self.deploy_lock_path = self.root / "deploy.lock"
        self.worker_log_path = self.root / "deploy-worker.log"

    def ensure_layout(self) -> None:
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.deploys_dir.mkdir(parents=True, exist_ok=True)

    def job_dir(self, job_id: str) -> Path:
        validated = validate_job_id(job_id)
        candidate = (self.deploys_dir / validated).resolve()
        if candidate.parent != self.deploys_dir.resolve():
            raise DeployError(f"Invalid job id path: {job_id!r}.")
        return candidate

    def read_request(self, job_id: str) -> dict[str, Any]:
        return _read_json_file(self.job_dir(job_id) / "request.json")

    def read_state(self, job_id: str) -> dict[str, Any]:
        return _read_json_file(self.job_dir(job_id) / "state.json")

    def write_state(self, job_id: str, state: dict[str, Any]) -> None:
        _atomic_write_json(self.job_dir(job_id) / "state.json", state)

    def list_job_ids(self) -> list[str]:
        if not self.deploys_dir.is_dir():
            return []
        ids: list[str] = []
        for entry in self.deploys_dir.iterdir():
            if entry.is_dir() and JOB_ID_RE.fullmatch(entry.name):
                ids.append(entry.name)
        return sorted(ids, reverse=True)

    def find_active_job_id(self, *, exclude_job_id: str | None = None) -> str | None:
        """Return the id of a currently starting/running job if one exists."""
        for job_id in self.list_job_ids():
            if job_id == exclude_job_id:
                continue
            try:
                state = self.read_state(job_id)
            except DeployError:
                continue
            if state.get("status") in {"starting", "running"}:
                return job_id
        return None

    def reconcile_interrupted(
        self,
        now: datetime,
        *,
        job_id: str | None = None,
    ) -> None:
        """Mark stale unfinished jobs as interrupted when deploy.lock is free."""
        if not self.deploys_dir.is_dir():
            return
        if is_file_locked(self.deploy_lock_path):
            return

        target_ids = [validate_job_id(job_id)] if job_id is not None else self.list_job_ids()
        for jid in target_ids:
            jdir = self.job_dir(jid)
            if not jdir.is_dir():
                continue
            try:
                state = self.read_state(jid)
            except DeployError:
                continue
            if state.get("status") == "finished":
                continue
            ref_dt = parse_utc(state.get("started_at")) or parse_utc(state.get("created_at"))
            if ref_dt is None:
                continue
            if (now - ref_dt).total_seconds() > INTERRUPTED_GRACE_SECONDS:
                state["status"] = "finished"
                state["result"] = "interrupted"
                state["reason"] = INTERRUPTED_REASON
                state["finished_at"] = format_utc(now)
                self.write_state(jid, state)

    def build_view(
        self,
        job_id: str,
        state: dict[str, Any],
        *,
        include_output_tail: bool = False,
    ) -> dict[str, Any]:
        view: dict[str, Any] = {
            "id": state["id"],
            "kind": state["kind"],
            "commit": state["commit"],
            "container": state["container"],
            "archive_name": state.get("archive_name"),
            "status": state["status"],
            "result": state.get("result"),
            "created_at": state.get("created_at"),
            "started_at": state.get("started_at"),
            "finished_at": state.get("finished_at"),
            "exit_code": state.get("exit_code"),
            "reason": state.get("reason"),
            "baseline": state.get("baseline"),
        }
        if include_output_tail:
            view["output_tail"] = _read_output_tail(self.job_dir(job_id) / "output.txt")
        return view

    def create_job(
        self,
        raw_request: Any,
        now: datetime,
        *,
        clock: Clock | None = None,
    ) -> dict[str, Any]:
        """Validate request, check archive and lock, and create the job folder."""
        request = validate_request(raw_request, self.root)
        self.reconcile_interrupted(now)

        if is_file_locked(self.deploy_lock_path):
            running_id = self.find_active_job_id()
            if running_id:
                raise DeployError(f"Another release job is running ({running_id}).")
            active_clock = clock or SystemClock()
            deadline = active_clock.monotonic() + LOCK_PROBE_WAIT_SECONDS
            still_locked = True
            while active_clock.monotonic() < deadline:
                active_clock.sleep(LOCK_PROBE_RETRY_SECONDS)
                if not is_file_locked(self.deploy_lock_path):
                    still_locked = False
                    break
                running_id = self.find_active_job_id()
                if running_id:
                    raise DeployError(f"Another release job is running ({running_id}).")
            if still_locked:
                raise DeployError("Another release job is running.")

        archive_path = Path(request["archive"])
        if not archive_path.is_file():
            raise DeployError(f"Archive not found in incoming/: {archive_path.name}")

        self.ensure_layout()
        timestamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
        job_id = f"{timestamp}-{request['kind']}-{secrets.token_hex(2)}"
        jdir = self.job_dir(job_id)
        while jdir.exists():
            job_id = f"{timestamp}-{request['kind']}-{secrets.token_hex(2)}"
            jdir = self.job_dir(job_id)

        jdir.mkdir(parents=True, exist_ok=False)
        (jdir / "output.txt").touch()

        state: dict[str, Any] = {
            "id": job_id,
            "kind": request["kind"],
            "commit": request["commit"],
            "container": request["container"],
            "archive_name": archive_path.name,
            "status": "starting",
            "result": None,
            "created_at": format_utc(now),
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
            "reason": None,
            "baseline": None,
        }
        _atomic_write_json(jdir / "request.json", request)
        _atomic_write_json(jdir / "state.json", state)
        return self.build_view(job_id, state)

    def show_view(self, job_id: str, now: datetime) -> dict[str, Any]:
        """Reconcile and return one job's view including the last 40 output lines."""
        validated = validate_job_id(job_id)
        self.reconcile_interrupted(now, job_id=validated)
        jdir = self.job_dir(validated)
        if not jdir.is_dir():
            raise DeployError(f"Job not found: {validated}.")
        return self.build_view(validated, self.read_state(validated), include_output_tail=True)

    def list_views(self, now: datetime) -> list[dict[str, Any]]:
        """Reconcile and return at most 10 newest jobs without creating directories."""
        if not self.deploys_dir.is_dir():
            return []
        self.reconcile_interrupted(now)
        views: list[dict[str, Any]] = []
        for job_id in self.list_job_ids():
            try:
                state = self.read_state(job_id)
            except DeployError:
                continue
            views.append(self.build_view(job_id, state))
        views.sort(
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")),
            reverse=True,
        )
        return views[:MAX_JOBS_IN_LIST]

    def prune_old_jobs(self, now: datetime) -> None:
        """Delete finished jobs older than 90 days."""
        if not self.deploys_dir.is_dir():
            return
        cutoff = now - timedelta(days=RETENTION_FINISHED_DAYS)
        for job_id in self.list_job_ids():
            jdir = self.job_dir(job_id)
            try:
                state = self.read_state(job_id)
            except DeployError:
                continue
            if state.get("status") != "finished":
                continue
            finished_dt = parse_utc(state.get("finished_at"))
            if finished_dt is None:
                with contextlib.suppress(OSError):
                    finished_dt = datetime.fromtimestamp(jdir.stat().st_mtime, UTC)
            if finished_dt is not None and finished_dt < cutoff:
                shutil.rmtree(jdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Worker process and execution
# ---------------------------------------------------------------------------


def spawn_worker_process(root: Path, job_id: str) -> None:
    """Spawn a detached worker process that survives SSH disconnect."""
    validated = validate_job_id(job_id)
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "deploy-worker.log"
    with log_path.open("a", encoding="utf-8") as log_file:
        subprocess.Popen(
            [
                sys.executable,
                str(Path(__file__).resolve()),
                "--root",
                str(root),
                "work",
                validated,
            ],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            cwd=str(root),
            close_fds=True,
            shell=False,
        )


def _clean_child_env(base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of the environment with every ``MAYOS_*`` variable removed."""
    source = os.environ if base_env is None else base_env
    return {key: value for key, value in source.items() if not key.startswith("MAYOS_")}


def _copy_dir_contents(src_dir: Path, dst_dir: Path) -> None:
    """Copy the contents of ``src_dir`` (not the folder itself) into ``dst_dir``."""
    for entry in src_dir.iterdir():
        target = dst_dir / entry.name
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, target, symlinks=True, dirs_exist_ok=True)
        else:
            shutil.copy2(entry, target, follow_symlinks=False)


def _write_ssh_wrapper(bin_dir: Path) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    ssh_path = bin_dir / "ssh"
    with ssh_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(SSH_WRAPPER_SCRIPT)
    with contextlib.suppress(OSError):
        os.chmod(ssh_path, 0o755)
    return ssh_path


def _unpack_archive(archive_path: Path, src_dir: Path) -> None:
    if not archive_path.is_file():
        raise DeployError(f"Source archive is missing: {archive_path.name}")
    src_dir.mkdir(parents=True, exist_ok=True)
    try:
        with tarfile.open(archive_path, "r:*") as tf:
            tf.extractall(path=src_dir, filter="data")
    except (tarfile.TarError, OSError) as exc:
        raise DeployError(f"Could not unpack archive: {exc}") from exc


def _last_non_empty_text_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


class DeployWorker:
    """Executes one detached deploy job while holding ``deploy.lock``."""

    def __init__(
        self,
        store: DeployStore,
        *,
        executor: CommandExecutor | None = None,
        docker: DockerBackend | None = None,
        clock: Clock | None = None,
        base_env: Mapping[str, str] | None = None,
        copy_contents_fn: Callable[[Path, Path], None] = _copy_dir_contents,
        path_exists_fn: Callable[[Path], bool] = Path.exists,
    ) -> None:
        self.store = store
        self.executor = executor or SubprocessCommandExecutor()
        self.docker = docker or SubprocessDockerBackend()
        self.clock = clock or SystemClock()
        self.base_env = base_env
        self.copy_contents_fn = copy_contents_fn
        self.path_exists_fn = path_exists_fn

    def _acquire_deploy_lock(self) -> int | None:
        deadline = self.clock.monotonic() + WORKER_LOCK_WAIT_SECONDS
        while True:
            fd = acquire_nonblocking_lock(self.store.deploy_lock_path)
            if fd is not None:
                return fd
            if self.clock.monotonic() >= deadline:
                return None
            self.clock.sleep(WORKER_LOCK_RETRY_SECONDS)

    def run_job(self, job_id: str) -> None:
        validated = validate_job_id(job_id)
        if hasattr(signal, "SIGHUP"):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
        if hasattr(signal, "SIGTERM"):
            with contextlib.suppress(OSError, ValueError):
                signal.signal(signal.SIGTERM, signal.SIG_DFL)

        jdir = self.store.job_dir(validated)
        if not jdir.is_dir():
            raise DeployError(f"Job not found: {validated}.")

        request = self.store.read_request(validated)
        state = self.store.read_state(validated)

        lock_fd = self._acquire_deploy_lock()
        if lock_fd is None:
            running_id = self.store.find_active_job_id(exclude_job_id=validated)
            reason = (
                f"Another release job is running ({running_id})."
                if running_id
                else "Another release job is running."
            )
            state["status"] = "finished"
            state["result"] = "failed"
            state["reason"] = reason
            state["finished_at"] = format_utc(self.clock.now())
            self.store.write_state(validated, state)
            self._remove_archive(request.get("archive"))
            return

        state = self.store.read_state(validated)
        if state.get("status") != "starting":
            try:
                self._cleanup_job_files(jdir, request.get("archive"))
            finally:
                release_lock_fd(lock_fd)
            return

        src_dir = jdir / "src"
        bin_dir = jdir / "bin"
        output_path = jdir / "output.txt"
        exit_code: int | None = None
        result = "failed"
        reason: str | None = None

        try:
            state["status"] = "running"
            state["started_at"] = format_utc(self.clock.now())
            self.store.write_state(validated, state)

            state["baseline"] = self._collect_baseline(request["container"])
            self.store.write_state(validated, state)

            _unpack_archive(Path(request["archive"]), src_dir)

            kind = request["kind"]
            if kind == "pull":
                exit_code, reason = self._run_pull(request, src_dir, output_path)
            elif kind == "rollback":
                exit_code, reason = self._run_rollback(request, src_dir, bin_dir, output_path)
            elif kind == "staging":
                exit_code, reason = self._run_staging(request, src_dir, output_path)
            else:
                raise DeployError(f"Unknown job kind: {kind!r}.")

            if exit_code == 0 and reason is None:
                result = "succeeded"
            else:
                result = "failed"
                if not reason:
                    reason = (
                        _last_non_empty_line(output_path)
                        or f"Command exited with code {exit_code}."
                    )
                reason = reason[:MAX_REASON_LINE_CHARS]
        except Exception as exc:
            result = "failed"
            exc_text = str(exc).strip()
            reason = (
                exc_text or _last_non_empty_line(output_path) or "Unexpected server deploy error."
            )[:MAX_REASON_LINE_CHARS]
        finally:
            state["status"] = "finished"
            state["result"] = result
            state["exit_code"] = exit_code
            state["reason"] = reason
            state["finished_at"] = format_utc(self.clock.now())
            with contextlib.suppress(OSError):
                self.store.write_state(validated, state)

            self._cleanup_job_files(jdir, request.get("archive"))
            with contextlib.suppress(OSError):
                self.store.prune_old_jobs(self.clock.now())
            release_lock_fd(lock_fd)

    def _collect_baseline(self, container: str) -> list[str] | None:
        try:
            counts = self.docker.error_signatures(container)
        except Exception:
            return None
        return sorted(counts.keys())

    def _run_pull(
        self,
        request: dict[str, Any],
        src_dir: Path,
        output_path: Path,
    ) -> tuple[int, str | None]:
        env = _clean_child_env(self.base_env)
        script = str(src_dir / "deploy" / "deploy_server.sh")
        rc, _ = self.executor.run(
            ["bash", script, "pull", request["commit"]],
            cwd=src_dir,
            env=env,
            output_path=output_path,
        )
        return rc, None

    def _run_rollback(
        self,
        request: dict[str, Any],
        src_dir: Path,
        bin_dir: Path,
        output_path: Path,
    ) -> tuple[int, str | None]:
        env = _clean_child_env(self.base_env)
        init_rc, _ = self.executor.run(
            ["git", "init", "--quiet"],
            cwd=src_dir,
            env=env,
            output_path=output_path,
        )
        if init_rc != 0:
            return init_rc, _last_non_empty_line(output_path) or "git init failed."

        _write_ssh_wrapper(bin_dir)
        env["MAYOS_DEPLOY_HOST"] = "localhost"
        existing_path = env.get("PATH", "")
        env["PATH"] = f"{bin_dir}{os.pathsep}{existing_path}" if existing_path else str(bin_dir)

        script = str(src_dir / "deploy" / "deploy_server.sh")
        rc, _ = self.executor.run(
            ["bash", script, "rollback", request["commit"]],
            cwd=src_dir,
            env=env,
            output_path=output_path,
        )
        return rc, None

    def _run_staging(
        self,
        request: dict[str, Any],
        src_dir: Path,
        output_path: Path,
    ) -> tuple[int, str | None]:
        env = _clean_child_env(self.base_env)
        script = str(src_dir / "deploy" / "staging_server.bash")

        prep_rc, prep_stdout = self.executor.run(
            ["bash", script, "prepare"],
            cwd=src_dir,
            env=env,
            output_path=output_path,
            capture_stdout=True,
        )
        if prep_rc != 0:
            return prep_rc, _last_non_empty_line(output_path) or (
                f"staging_server.bash prepare exited with code {prep_rc}."
            )

        upload_dir_str = _last_non_empty_text_line(prep_stdout)
        if not STAGING_UPLOAD_DIR_RE.fullmatch(upload_dir_str):
            return 1, f"Refusing invalid staging upload folder: {upload_dir_str!r}."

        upload_dir = Path(upload_dir_str)
        step_rc: int = 1
        failure_reason: str | None = None
        try:
            self.copy_contents_fn(src_dir, upload_dir)
        except Exception as exc:
            failure_reason = f"Could not copy staging files: {exc}"
            self._cleanup_staging_upload(script, upload_dir, src_dir, env, output_path)
            return step_rc, failure_reason

        now_stamp = self.clock.now().astimezone(UTC).strftime("%Y%m%d%H%M%S")
        tag = f"{request['commit'][:12]}-{now_stamp}-{secrets.randbelow(32767) + 1}"
        up_rc, _ = self.executor.run(
            ["bash", script, "up", upload_dir_str, tag, request["commit"]],
            cwd=src_dir,
            env=env,
            output_path=output_path,
        )
        if up_rc != 0:
            failure_reason = _last_non_empty_line(output_path) or (
                f"staging_server.bash up exited with code {up_rc}."
            )
            self._cleanup_staging_upload(script, upload_dir, src_dir, env, output_path)
            return up_rc, failure_reason

        return 0, None

    def _cleanup_staging_upload(
        self,
        script: str,
        upload_dir: Path,
        src_dir: Path,
        env: Mapping[str, str],
        output_path: Path,
    ) -> None:
        if not self.path_exists_fn(upload_dir):
            return
        with contextlib.suppress(Exception):
            self.executor.run(
                ["bash", script, "cleanup", str(upload_dir)],
                cwd=src_dir,
                env=env,
                output_path=output_path,
            )

    def _remove_archive(self, archive: Any) -> None:
        if not isinstance(archive, str) or not archive:
            return
        try:
            archive_path = Path(archive).resolve()
        except OSError:
            return
        if archive_path.parent == self.store.incoming_dir.resolve() and archive_path.is_file():
            with contextlib.suppress(OSError):
                archive_path.unlink()

    def _cleanup_job_files(self, job_dir: Path, archive: Any) -> None:
        resolved_dir = job_dir.resolve()
        if resolved_dir.parent == self.store.deploys_dir.resolve() and JOB_ID_RE.fullmatch(
            resolved_dir.name
        ):
            for subdir in ("src", "bin"):
                target = resolved_dir / subdir
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
        self._remove_archive(archive)


# ---------------------------------------------------------------------------
# Start and health operations
# ---------------------------------------------------------------------------


def start_job(
    store: DeployStore,
    raw_request: Any,
    *,
    clock: Clock | None = None,
    spawn_worker_fn: Callable[[Path, str], None] = spawn_worker_process,
) -> dict[str, Any]:
    """Create a deploy job, spawn the detached worker, and wait until it holds the lock."""
    active_clock = clock or SystemClock()
    initial_view = store.create_job(raw_request, active_clock.now(), clock=active_clock)
    job_id = initial_view["id"]
    spawn_worker_fn(store.root, job_id)

    deadline = active_clock.monotonic() + START_WAIT_SECONDS
    while True:
        state = store.read_state(job_id)
        status = state.get("status")
        if status == "finished":
            return store.build_view(job_id, state)
        if status == "running" and is_file_locked(store.deploy_lock_path):
            return store.build_view(job_id, state)
        if active_clock.monotonic() >= deadline:
            return store.build_view(job_id, state)
        active_clock.sleep(START_POLL_SECONDS)


def check_health(
    store: DeployStore,
    docker: DockerBackend,
    *,
    container: str,
    since: str,
    baseline_job: str | None = None,
) -> dict[str, Any]:
    """Read container health and count new vs baseline error signatures since ``since``."""
    validated_container = validate_container_name(container)
    validated_since = validate_iso_timestamp(since)

    baseline_set: set[str] | None = None
    if baseline_job is not None:
        validated_job = validate_job_id(baseline_job)
        jdir = store.job_dir(validated_job)
        if not jdir.is_dir():
            raise DeployError(f"Baseline job not found: {validated_job}.")
        state = store.read_state(validated_job)
        raw_baseline = state.get("baseline")
        if isinstance(raw_baseline, list):
            baseline_set = {item for item in raw_baseline if isinstance(item, str)}

    info = docker.inspect(validated_container)
    counts = docker.error_signatures(validated_container, since=validated_since)

    new_errors: list[dict[str, Any]] = []
    known_errors = 0
    for signature in sorted(counts.keys()):
        count = counts[signature]
        if baseline_set is not None and signature in baseline_set:
            known_errors += count
        else:
            new_errors.append({"signature": signature, "count": count})

    return {
        "running": bool(info["running"]),
        "restarts": int(info["restarts"]),
        "container_id": str(info["container_id"]),
        "started_at": str(info["started_at"]),
        "new_errors": new_errors,
        "known_errors": known_errors,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server_deploy.py",
        description="Server-side detached deploy job runner.",
    )
    parser.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help="Queue and deploy root directory (default: ~/.release-runner).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    start_cmd = sub.add_parser("start", help="Validate, create, and start a detached deploy job.")
    start_cmd.add_argument("--request", required=True, help="JSON request payload.")

    show_cmd = sub.add_parser("show", help="Show one deploy job as JSON.")
    show_cmd.add_argument("id", help="Deploy job id.")

    sub.add_parser("list", help="List up to 10 newest deploy jobs as JSON.")

    health_cmd = sub.add_parser("health", help="Check container status and new error signatures.")
    health_cmd.add_argument("--container", required=True, help="Docker container name.")
    health_cmd.add_argument("--since", required=True, help="ISO-8601 start timestamp.")
    health_cmd.add_argument("--baseline-job", default=None, help="Job id with saved baseline.")

    work_cmd = sub.add_parser("work", help="Internal command that executes a deploy job.")
    work_cmd.add_argument("id", help="Deploy job id.")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Clock | None = None,
    executor: CommandExecutor | None = None,
    docker: DockerBackend | None = None,
    spawn_worker_fn: Callable[[Path, str], None] = spawn_worker_process,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    active_clock = clock or SystemClock()
    store = DeployStore(Path(args.root))

    try:
        if args.command == "start":
            try:
                raw_request = json.loads(args.request)
            except json.JSONDecodeError as exc:
                raise DeployError(f"Invalid JSON in --request: {exc}") from exc
            view = start_job(
                store,
                raw_request,
                clock=active_clock,
                spawn_worker_fn=spawn_worker_fn,
            )
            print(json.dumps(view, indent=2))
            return 0

        if args.command == "show":
            view = store.show_view(args.id, active_clock.now())
            print(json.dumps(view, indent=2))
            return 0

        if args.command == "list":
            views = store.list_views(active_clock.now())
            print(json.dumps(views, indent=2))
            return 0

        if args.command == "health":
            payload = check_health(
                store,
                docker or SubprocessDockerBackend(),
                container=args.container,
                since=args.since,
                baseline_job=args.baseline_job,
            )
            print(json.dumps(payload, indent=2))
            return 0

        if args.command == "work":
            worker = DeployWorker(
                store,
                executor=executor,
                docker=docker,
                clock=active_clock,
            )
            worker.run_job(args.id)
            return 0

        raise DeployError(f"Unknown command: {args.command}")
    except DeployError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
