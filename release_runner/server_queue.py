"""Self-contained server-side test queue worker for release-runner.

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
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

# Thresholds and operational constants
DEFAULT_ROOT = Path.home() / ".release-runner"
MIN_FREE_DISK_BYTES = 12 * 1024 * 1024 * 1024  # 12 GiB
POLL_INTERVAL_SECONDS = 5.0
LOCK_RETRY_SECONDS = 5.0
WORKER_LOCK_RETRY_SECONDS = 0.25
WORKER_LOCK_WAIT_SECONDS = 5.0
STALL_TIMEOUT_SECONDS = 600.0  # 10 minutes
STALL_CPU_MIN_RATIO = 0.02  # 2% of one CPU core
MAX_FINISHED_IN_LIST = 10
MAX_FAILURE_LINE_CHARS = 300
MAX_REASON_LINE_CHARS = 300
MAX_REPORT_NOTES = 20
MAX_REPORT_TRANSCRIPTS = 10
MAX_NOTE_CHARS = 500
MAX_TRANSCRIPT_CHARS = 6000
RETENTION_FINISHED_DAYS = 14
RETENTION_INCOMING_HOURS = 24
RETENTION_CORRUPT_RUN_HOURS = 24
DOCKER_CMD_TIMEOUT_SECONDS = 60.0
DOCKER_CLEANUP_TIMEOUT_SECONDS = 120.0

CONTAINER_CPUS = "2"
MEAL_CHECK_CPUS = "3"
CONTAINER_MEMORY_PYTHON = "3g"
CONTAINER_MEMORY_APP = "5g"
CONTAINER_NOFILE_ULIMIT = "65536:65536"
APP_PUB_CACHE_VOLUME = "ft-pub-cache:/root/.pub-cache"
CGROUP_CPU_STAT_TEMPLATE = "/sys/fs/cgroup/system.slice/docker-{container_id}.scope/cpu.stat"

# Strict validation patterns
LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
OWNER_RE = LABEL_RE
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[A-Za-z0-9][A-Za-z0-9._-]{0,39}-[0-9a-f]{4}$")
PYTHON_TEST_RE = re.compile(r"^tests/[A-Za-z0-9_./-]+\.py(::[A-Za-z0-9_\[\]:., =-]+)?$")
APP_TEST_RE = re.compile(r"^test/[A-Za-z0-9_./-]+\.dart$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}$")
IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
IMAGE_TAG_LINE_RE = re.compile(r"^MAYOS_IMAGE_TAG=(.+)$")
CPU_USAGE_USEC_RE = re.compile(r"^usage_usec\s+(\d+)$", re.MULTILINE)

PYTHON_SH_COMMAND = (
    'pip install -q pytest || { echo "Could not install pytest."; exit 97; }; '
    'exec python -m pytest -q -p no:cacheprovider -p rr_report_plugin -rfE --tb=short "$@"'
)

RR_REPORT_PLUGIN_SOURCE = '''"""Pytest plugin that writes test progress as JSON lines."""

from __future__ import annotations

import json
import os
from typing import Any

REPORT_PATH = os.environ.get("RR_REPORT_PATH", "/rr-report/events.jsonl")
MAX_MESSAGE_CHARS = 300


def _emit(event: dict[str, Any]) -> None:
    report_path = os.environ.get("RR_REPORT_PATH", REPORT_PATH)
    with open(report_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event) + "\\n")
        fh.flush()


def _last_line(report: Any) -> str:
    text = getattr(report, "longreprtext", None)
    if not text:
        longrepr = getattr(report, "longrepr", None)
        text = str(longrepr) if longrepr is not None else ""
    lines = [line.strip() for line in str(text).splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[-1][:MAX_MESSAGE_CHARS]


def _emit_reported_texts(report: Any, nodeid: str, outcome: str) -> None:
    """Pass on what a test recorded with ``record_property`` for release-runner."""
    for name, value in getattr(report, "user_properties", None) or []:
        if name == "rr_note" and outcome == "passed":
            _emit({"event": "note", "nodeid": nodeid, "text": str(value)})
        elif name == "rr_transcript" and outcome == "failed":
            _emit({"event": "transcript", "nodeid": nodeid, "text": str(value)})


def pytest_sessionstart(session: Any) -> None:
    _emit({"event": "session_start"})


def pytest_collection_finish(session: Any) -> None:
    items = getattr(session, "items", None) or []
    _emit({"event": "collection_finish", "total": len(items)})


def pytest_runtest_logreport(report: Any) -> None:
    when = getattr(report, "when", "")
    outcome = getattr(report, "outcome", "")
    nodeid = getattr(report, "nodeid", "")
    if when == "call":
        _emit(
            {
                "event": "test_done",
                "nodeid": nodeid,
                "outcome": outcome,
                "message": _last_line(report) if outcome == "failed" else "",
            }
        )
        _emit_reported_texts(report, nodeid, outcome)
    elif when == "setup":
        if outcome == "failed":
            _emit(
                {
                    "event": "test_done",
                    "nodeid": nodeid,
                    "outcome": "error",
                    "message": _last_line(report),
                }
            )
        elif outcome == "skipped":
            _emit(
                {
                    "event": "test_done",
                    "nodeid": nodeid,
                    "outcome": "skipped",
                    "message": "",
                }
            )
    elif when == "teardown" and outcome == "failed":
        _emit(
            {
                "event": "teardown_error",
                "nodeid": nodeid,
                "outcome": "error",
                "message": _last_line(report),
            }
        )


def pytest_collectreport(report: Any) -> None:
    if getattr(report, "outcome", "") == "failed":
        _emit(
            {
                "event": "collect_error",
                "nodeid": getattr(report, "nodeid", ""),
                "outcome": "error",
                "message": _last_line(report),
            }
        )


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    try:
        code = int(exitstatus)
    except (TypeError, ValueError):
        code = 1
    _emit({"event": "session_finish", "exitstatus": code})
'''


class QueueError(Exception):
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


class ContainerHandle(Protocol):
    """Handle for a running Docker client process."""

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True)
class ContainerInspect:
    """Minimal fields read from ``docker inspect``."""

    container_id: str | None = None
    oom_killed: bool = False


class DockerClient(Protocol):
    """Single interface for all Docker commands."""

    def start_run(
        self,
        docker_args: Sequence[str],
        output_path: Path,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> ContainerHandle: ...

    def kill(self, container_name: str) -> bool: ...

    def rm_force(self, container_name: str) -> bool: ...

    def inspect(self, container_name: str) -> ContainerInspect: ...

    def cleanup_dirs(self, run_dir: Path, image: str) -> bool: ...


class _SubprocessContainerHandle:
    """Wraps ``subprocess.Popen`` and closes its output file on completion."""

    def __init__(self, proc: subprocess.Popen[bytes], output_file: Any) -> None:
        self._proc = proc
        self._output_file = output_file
        self._closed = False

    def _close_output(self) -> None:
        if not self._closed:
            self._closed = True
            with contextlib.suppress(OSError):
                self._output_file.close()

    def poll(self) -> int | None:
        rc = self._proc.poll()
        if rc is not None:
            self._close_output()
        return rc

    def wait(self, timeout: float | None = None) -> int:
        try:
            rc = self._proc.wait(timeout=timeout)
        finally:
            if self._proc.poll() is not None:
                self._close_output()
        return rc


class SubprocessDockerClient:
    """Real Docker wrapper using ``sudo -n docker`` with ``shell=False``."""

    def start_run(
        self,
        docker_args: Sequence[str],
        output_path: Path,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> ContainerHandle:
        argv = ["sudo", "-n", "docker", "run", *docker_args]
        output_file = output_path.open("ab")
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=output_file,
                stderr=output_file,
                pass_fds=pass_fds,
                shell=False,
            )
        except Exception:
            output_file.close()
            raise
        return _SubprocessContainerHandle(proc, output_file)

    def kill(self, container_name: str) -> bool:
        return self._run_simple(["sudo", "-n", "docker", "kill", container_name])

    def rm_force(self, container_name: str) -> bool:
        return self._run_simple(["sudo", "-n", "docker", "rm", "-f", container_name])

    def inspect(self, container_name: str) -> ContainerInspect:
        argv = ["sudo", "-n", "docker", "inspect", container_name]
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=DOCKER_CMD_TIMEOUT_SECONDS,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            return ContainerInspect()
        if completed.returncode != 0:
            return ContainerInspect()
        try:
            payload = json.loads(completed.stdout)
        except json.JSONDecodeError:
            return ContainerInspect()
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            return ContainerInspect()
        entry = payload[0]
        container_id = entry.get("Id")
        state = entry.get("State")
        oom_killed = isinstance(state, dict) and bool(state.get("OOMKilled", False))
        return ContainerInspect(
            container_id=container_id if isinstance(container_id, str) and container_id else None,
            oom_killed=oom_killed,
        )

    def cleanup_dirs(self, run_dir: Path, image: str) -> bool:
        argv = [
            "sudo",
            "-n",
            "docker",
            "run",
            "--pull",
            "never",
            "--rm",
            "--network",
            "none",
            "--user",
            "0",
            "--entrypoint",
            "rm",
            "-v",
            f"{run_dir}:/run-dir",
            image,
            "-rf",
            "/run-dir/src",
            "/run-dir/tmp",
        ]
        return self._run_simple(argv, timeout=DOCKER_CLEANUP_TIMEOUT_SECONDS)

    def _run_simple(
        self,
        argv: Sequence[str],
        *,
        timeout: float = DOCKER_CMD_TIMEOUT_SECONDS,
    ) -> bool:
        try:
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return completed.returncode == 0


# ---------------------------------------------------------------------------
# Locking helpers
# ---------------------------------------------------------------------------


def _require_fcntl() -> Any:
    if fcntl is None:
        raise QueueError("File locking requires fcntl and is only supported on Linux/Unix.")
    return fcntl


@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[int]:
    """Acquire a blocking exclusive flock on ``path``."""
    mod = _require_fcntl()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        mod.flock(fd, mod.LOCK_EX)
        yield fd
    finally:
        with contextlib.suppress(OSError):
            mod.flock(fd, mod.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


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
# Time, disk, cgroup, and validation helpers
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


def default_disk_free(path: Path) -> int:
    """Return free bytes for ``path`` (or its nearest existing parent)."""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def read_cgroup_cpu_usec(container_id: str) -> int | None:
    """Read cumulative CPU usage in microseconds for a Docker container."""
    if not container_id or "/" in container_id or ".." in container_id:
        return None
    stat_path = Path(CGROUP_CPU_STAT_TEMPLATE.format(container_id=container_id))
    try:
        text = stat_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = CPU_USAGE_USEC_RE.search(text)
    if not match:
        return None
    return int(match.group(1))


def _is_abs_path(value: str) -> bool:
    if not value or "\x00" in value or "\n" in value or "\r" in value:
        return False
    if ".." in Path(value).parts:
        return False
    return value.startswith("/") or Path(value).is_absolute()


def _image_has_tag(image: str) -> bool:
    last_segment = image.rsplit("/", 1)[-1]
    if ":" not in last_segment:
        return False
    tag = last_segment.rsplit(":", 1)[1]
    return bool(tag)


def validate_run_id(run_id: str) -> str:
    """Validate a run id before using it in any path."""
    if not isinstance(run_id, str) or not RUN_ID_RE.fullmatch(run_id):
        raise QueueError(f"Invalid run id: {run_id!r}.")
    return run_id


def validate_owner(owner: str) -> str:
    """Validate an owner name."""
    if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner):
        raise QueueError(f"Invalid owner name: {owner!r}.")
    return owner


def _validate_test_name(kind: str, test_name: Any) -> str:
    if not isinstance(test_name, str) or not test_name:
        raise QueueError("Each test name must be a non-empty string.")
    if test_name.startswith("-"):
        raise QueueError(f"Invalid test name: {test_name!r}.")
    pattern = PYTHON_TEST_RE if kind == "python" else APP_TEST_RE
    if not pattern.fullmatch(test_name):
        raise QueueError(f"Invalid {kind} test name: {test_name!r}.")
    file_part = test_name.split("::", 1)[0]
    if ".." in file_part.split("/"):
        raise QueueError(f"Test name must not contain '..': {test_name!r}.")
    return test_name


def validate_request(raw: Any) -> dict[str, Any]:
    """Validate an enqueue request payload and return a clean copy."""
    if not isinstance(raw, dict):
        raise QueueError("Request must be a JSON object.")

    label = raw.get("label")
    if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
        raise QueueError("Request 'label' must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$.")

    owner = raw.get("owner")
    if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner):
        raise QueueError("Request 'owner' must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$.")

    commit = raw.get("commit")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise QueueError("Request 'commit' must be 40 lowercase hex characters.")

    kind = raw.get("kind")
    if kind not in {"python", "app"}:
        raise QueueError("Request 'kind' must be 'python' or 'app'.")

    full = raw.get("full")
    if not isinstance(full, bool):
        raise QueueError("Request 'full' must be a boolean.")

    tests = raw.get("tests")
    if not isinstance(tests, list):
        raise QueueError("Request 'tests' must be a list of strings.")
    if full and tests:
        raise QueueError("Request 'tests' must be empty when 'full' is true.")
    if not full and not tests:
        raise QueueError("Request 'tests' must not be empty when 'full' is false.")
    validated_tests = [_validate_test_name(kind, item) for item in tests]

    archive = raw.get("archive")
    if (
        not isinstance(archive, str)
        or not archive
        or "/" in archive
        or "\\" in archive
        or "\x00" in archive
        or "\n" in archive
        or "\r" in archive
        or archive in {".", ".."}
        or ".." in Path(archive).parts
    ):
        raise QueueError("Request 'archive' must be a plain file name inside incoming/.")

    lock_path = raw.get("lock_path")
    if not isinstance(lock_path, str) or not _is_abs_path(lock_path):
        raise QueueError("Request 'lock_path' must be an absolute path without '..'.")

    image_tag_file = raw.get("image_tag_file")
    if image_tag_file is not None and (
        not isinstance(image_tag_file, str) or not _is_abs_path(image_tag_file)
    ):
        raise QueueError("Request 'image_tag_file' must be an absolute path without '..'.")

    image = raw.get("image")
    if (
        not isinstance(image, str)
        or not IMAGE_RE.fullmatch(image)
        or ".." in image
        or image.startswith("-")
    ):
        raise QueueError("Request 'image' is not a valid Docker image name.")
    if image_tag_file is None and not _image_has_tag(image):
        raise QueueError("Request 'image' must include a tag unless 'image_tag_file' is set.")

    food_inputs = raw.get("food_inputs")
    if food_inputs is not None and (
        not isinstance(food_inputs, str)
        or not _is_abs_path(food_inputs)
        or any(char in food_inputs for char in ":,")
        or kind != "python"
    ):
        raise QueueError(
            "Request 'food_inputs' must be a plain absolute path, for a Python run."
        )

    return {
        "label": label,
        "owner": owner,
        "commit": commit,
        "kind": kind,
        "full": full,
        "tests": validated_tests,
        "archive": archive,
        "lock_path": lock_path,
        "image": image,
        "image_tag_file": image_tag_file,
        "food_inputs": food_inputs,
    }


def resolve_image_tag(image: str, image_tag_file: str | None) -> str:
    """Resolve the full Docker image name, reading ``image_tag_file`` if configured."""
    if not image_tag_file:
        return image
    tag_path = Path(image_tag_file)
    try:
        text = tag_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise QueueError(f"Could not read image tag file {image_tag_file}: {exc}") from exc

    tag: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        match = IMAGE_TAG_LINE_RE.fullmatch(line)
        if match:
            candidate = match.group(1).strip().strip('"').strip("'")
            if IMAGE_TAG_RE.fullmatch(candidate):
                tag = candidate
                break
    if not tag:
        raise QueueError(f"No valid MAYOS_IMAGE_TAG=<tag> line found in {image_tag_file}.")

    if _image_has_tag(image):
        prefix, last_segment = (image.rsplit("/", 1) if "/" in image else ("", image))
        base_segment = last_segment.rsplit(":", 1)[0]
        base = f"{prefix}/{base_segment}" if prefix else base_segment
        return f"{base}:{tag}"
    return f"{image}:{tag}"


def _format_failure(prefix: str, test_id: str, message: str) -> str:
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    last_line = lines[-1][:MAX_FAILURE_LINE_CHARS] if lines else ""
    if last_line:
        return f"{prefix} {test_id} :: {last_line}"
    return f"{prefix} {test_id}"


def _last_non_empty_line(path: Path, max_chars: int = MAX_REASON_LINE_CHARS) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped[:max_chars]
    return ""


# ---------------------------------------------------------------------------
# Incremental report readers
# ---------------------------------------------------------------------------


class IncrementalJsonlReader:
    """Reads JSON objects line-by-line from a growing file."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0
        self._pending = b""

    def read_events(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        try:
            with self.path.open("rb") as fh:
                fh.seek(self._offset)
                chunk = fh.read()
                self._offset += len(chunk)
        except OSError:
            return []
        if not chunk:
            return []

        data = self._pending + chunk
        lines = data.split(b"\n")
        self._pending = lines.pop()
        events: list[dict[str, Any]] = []
        for raw_line in lines:
            text = raw_line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                events.append(obj)
        return events


@dataclass
class RunProgress:
    """Mutable progress state accumulated from test reporter events."""

    session_started: bool = False
    done: int = 0
    total: int | None = None
    failures: list[str] = field(default_factory=list)
    notes: list[dict[str, str]] = field(default_factory=list)
    transcripts: list[dict[str, str]] = field(default_factory=list)
    last_test: str | None = None
    exit_status: int | None = None


class PytestEventTracker:
    """Consumes JSON lines written by ``rr_report_plugin.py``."""

    def __init__(self, report_path: Path) -> None:
        self._reader = IncrementalJsonlReader(report_path)
        self.progress = RunProgress()

    def poll(self) -> tuple[bool, list[str]]:
        events = self._reader.read_events()
        if not events:
            return False, []
        changed = False
        new_failures: list[str] = []
        for event in events:
            kind = event.get("event")
            if kind == "session_start":
                self.progress.session_started = True
                changed = True
            elif kind == "collection_finish":
                self.progress.session_started = True
                total = event.get("total")
                if isinstance(total, int):
                    self.progress.total = total
                changed = True
            elif kind == "test_done":
                self.progress.session_started = True
                nodeid = str(event.get("nodeid", ""))
                outcome = str(event.get("outcome", ""))
                message = str(event.get("message", ""))
                self.progress.done += 1
                if nodeid:
                    self.progress.last_test = nodeid
                if outcome == "failed":
                    line = _format_failure("FAILED", nodeid, message)
                    self.progress.failures.append(line)
                    new_failures.append(line)
                elif outcome == "error":
                    line = _format_failure("ERROR", nodeid, message)
                    self.progress.failures.append(line)
                    new_failures.append(line)
                changed = True
            elif kind in {"note", "transcript"}:
                self._keep_text(str(kind), event)
                changed = True
            elif kind in {"teardown_error", "collect_error"}:
                self.progress.session_started = True
                nodeid = str(event.get("nodeid", ""))
                message = str(event.get("message", ""))
                line = _format_failure("ERROR", nodeid, message)
                self.progress.failures.append(line)
                new_failures.append(line)
                changed = True
            elif kind == "session_finish":
                self.progress.session_started = True
                status = event.get("exitstatus")
                if isinstance(status, int):
                    self.progress.exit_status = status
                changed = True
        return changed, new_failures

    def _keep_text(self, kind: str, event: dict[str, Any]) -> None:
        if kind == "note":
            kept, max_items, max_chars = self.progress.notes, MAX_REPORT_NOTES, MAX_NOTE_CHARS
        else:
            kept, max_items, max_chars = (
                self.progress.transcripts,
                MAX_REPORT_TRANSCRIPTS,
                MAX_TRANSCRIPT_CHARS,
            )
        if len(kept) < max_items:
            text = str(event.get("text", ""))[:max_chars]
            kept.append({"test": str(event.get("nodeid", "")), "text": text})


class FlutterEventTracker:
    """Consumes Dart's ``--file-reporter=json`` event stream."""

    def __init__(self, report_path: Path) -> None:
        self._reader = IncrementalJsonlReader(report_path)
        self.progress = RunProgress()
        self._suites: dict[int, str] = {}
        self._tests: dict[int, tuple[int | None, str]] = {}
        self._errors: dict[int, str] = {}

    def poll(self) -> tuple[bool, list[str]]:
        events = self._reader.read_events()
        if not events:
            return False, []
        changed = False
        new_failures: list[str] = []
        for event in events:
            ev_type = event.get("type")
            if ev_type == "start":
                self.progress.session_started = True
                changed = True
            elif ev_type == "suite":
                self.progress.session_started = True
                suite = event.get("suite")
                if isinstance(suite, dict) and isinstance(suite.get("id"), int):
                    self._suites[suite["id"]] = str(suite.get("path") or "")
                changed = True
            elif ev_type == "group":
                self.progress.session_started = True
                group = event.get("group")
                if (
                    isinstance(group, dict)
                    and group.get("parentID") is None
                    and isinstance(group.get("testCount"), int)
                ):
                    current_total = self.progress.total or 0
                    self.progress.total = current_total + group["testCount"]
                    changed = True
            elif ev_type == "testStart":
                self.progress.session_started = True
                test = event.get("test")
                if isinstance(test, dict) and isinstance(test.get("id"), int):
                    suite_id = test.get("suiteID")
                    self._tests[test["id"]] = (
                        suite_id if isinstance(suite_id, int) else None,
                        str(test.get("name") or ""),
                    )
                changed = True
            elif ev_type == "error":
                test_id = event.get("testID")
                if isinstance(test_id, int):
                    self._errors[test_id] = str(event.get("error") or "")
            elif ev_type == "testDone":
                self.progress.session_started = True
                test_id = event.get("testID")
                result = str(event.get("result") or "")
                hidden = bool(event.get("hidden", False))
                test_label = self._format_test_label(test_id)
                error_msg = self._errors.get(test_id, "") if isinstance(test_id, int) else ""

                if hidden:
                    if result in {"failure", "error"}:
                        prefix = "ERROR" if result == "error" else "FAILED"
                        line = _format_failure(prefix, test_label, error_msg)
                        self.progress.failures.append(line)
                        new_failures.append(line)
                        changed = True
                    continue

                self.progress.done += 1
                self.progress.last_test = test_label
                if result in {"failure", "error"}:
                    prefix = "ERROR" if result == "error" else "FAILED"
                    line = _format_failure(prefix, test_label, error_msg)
                    self.progress.failures.append(line)
                    new_failures.append(line)
                changed = True
            elif ev_type == "done":
                self.progress.session_started = True
                success = event.get("success")
                if isinstance(success, bool):
                    self.progress.exit_status = 0 if success else 1
                changed = True
        return changed, new_failures

    def _format_test_label(self, test_id: Any) -> str:
        if isinstance(test_id, int) and test_id in self._tests:
            suite_id, name = self._tests[test_id]
            path = self._suites.get(suite_id, "") if suite_id is not None else ""
            if path and name:
                return f"{path}: {name}"
            return path or name or f"test-{test_id}"
        return f"test-{test_id}"


# ---------------------------------------------------------------------------
# Queue filesystem store
# ---------------------------------------------------------------------------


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
        raise QueueError(f"Could not read {path.name}: {exc}") from exc
    if not isinstance(data, dict):
        raise QueueError(f"Invalid JSON object in {path.name}.")
    return data


def _append_summary(run_dir: Path, line: str) -> None:
    with (run_dir / "summary.txt").open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
        fh.flush()


def _log_worker_error(message: str) -> None:
    with contextlib.suppress(OSError):
        print(message, file=sys.stderr, flush=True)


def _safe_append_summary(run_dir: Path, line: str) -> None:
    try:
        _append_summary(run_dir, line)
    except OSError as exc:
        _log_worker_error(f"Could not write summary for {run_dir.name}: {exc}")


class QueueStore:
    """Manages the queue directory layout, locking, and state files."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.incoming_dir = self.root / "incoming"
        self.runs_dir = self.root / "runs"
        self.queue_lock_path = self.root / "queue.lock"
        self.worker_lock_path = self.root / "worker.lock"
        self.deploy_lock_path = self.root / "deploy.lock"
        self.worker_log_path = self.root / "worker.log"

    def ensure_layout(self) -> None:
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def run_dir(self, run_id: str) -> Path:
        validated = validate_run_id(run_id)
        candidate = (self.runs_dir / validated).resolve()
        if candidate.parent != self.runs_dir.resolve():
            raise QueueError(f"Invalid run id path: {run_id!r}.")
        return candidate

    def read_request(self, run_id: str) -> dict[str, Any]:
        return _read_json_file(self.run_dir(run_id) / "request.json")

    def read_state(self, run_id: str) -> dict[str, Any]:
        return _read_json_file(self.run_dir(run_id) / "state.json")

    def write_state(self, run_id: str, state: dict[str, Any]) -> None:
        _atomic_write_json(self.run_dir(run_id) / "state.json", state)

    def list_run_ids(self) -> list[str]:
        if not self.runs_dir.is_dir():
            return []
        ids: list[str] = []
        for entry in self.runs_dir.iterdir():
            if entry.is_dir() and RUN_ID_RE.fullmatch(entry.name):
                ids.append(entry.name)
        return sorted(ids)

    def load_all_runs(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        loaded: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for run_id in self.list_run_ids():
            try:
                req = self.read_request(run_id)
                state = self.read_state(run_id)
            except QueueError:
                continue
            loaded.append((req, state))
        return loaded

    @staticmethod
    def build_view(request: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
        """Build the public JSON view for a single run."""
        return {
            "id": state["id"],
            "label": request["label"],
            "owner": request["owner"],
            "commit": request["commit"],
            "kind": request["kind"],
            "full": request["full"],
            "tests": list(request["tests"]),
            "status": state["status"],
            "result": state.get("result"),
            "reason": state.get("reason"),
            "queued_at": state.get("queued_at"),
            "started_at": state.get("started_at"),
            "finished_at": state.get("finished_at"),
            "done": int(state.get("done", 0)),
            "total": state.get("total"),
            "failures": list(state.get("failures", [])),
            "notes": list(state.get("notes", [])),
            "transcripts": list(state.get("transcripts", [])),
            "last_test": state.get("last_test"),
            "waiting_for": state.get("waiting_for"),
        }

    @staticmethod
    def waiting_sort_key(item: tuple[dict[str, Any], dict[str, Any]]) -> tuple[int, str, str]:
        req, state = item
        return (1 if req["full"] else 0, str(state.get("queued_at") or ""), str(state["id"]))

    def enqueue(self, raw_request: Any, now: datetime) -> dict[str, Any]:
        """Validate a request, create its run directory, and move its archive."""
        request = validate_request(raw_request)
        self.ensure_layout()

        with file_lock(self.queue_lock_path):
            archive_src = (self.incoming_dir / request["archive"]).resolve()
            if archive_src.parent != self.incoming_dir.resolve() or not archive_src.is_file():
                raise QueueError(f"Archive not found in incoming/: {request['archive']}")

            timestamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%S")
            run_id = f"{timestamp}-{request['label']}-{secrets.token_hex(2)}"
            rdir = self.run_dir(run_id)
            while rdir.exists():
                run_id = f"{timestamp}-{request['label']}-{secrets.token_hex(2)}"
                rdir = self.run_dir(run_id)

            rdir.mkdir(parents=True, exist_ok=False)
            (rdir / "report").mkdir(exist_ok=True)
            shutil.move(str(archive_src), str(rdir / "source.tar.gz"))

            has_running = any(
                state.get("status") == "running" for _, state in self.load_all_runs()
            )
            state: dict[str, Any] = {
                "id": run_id,
                "status": "waiting",
                "result": None,
                "reason": None,
                "queued_at": format_utc(now),
                "started_at": None,
                "finished_at": None,
                "done": 0,
                "total": None,
                "failures": [],
                "last_test": None,
                "waiting_for": "another run" if has_running else None,
                "clean": True,
                "resolved_image": None,
            }
            _atomic_write_json(rdir / "request.json", request)
            _atomic_write_json(rdir / "state.json", state)
            return self.build_view(request, state)

    def list_views(
        self,
        *,
        worker_alive: bool,
        free_bytes: int,
    ) -> dict[str, Any]:
        """Return the ordered list payload without modifying anything on disk."""
        if not self.root.exists():
            return {"runs": [], "worker_alive": False, "free_bytes": free_bytes}

        all_runs = self.load_all_runs()
        running = [item for item in all_runs if item[1].get("status") == "running"]
        waiting = [item for item in all_runs if item[1].get("status") == "waiting"]
        finished = [item for item in all_runs if item[1].get("status") == "finished"]

        running.sort(key=lambda item: (str(item[1].get("started_at") or ""), str(item[1]["id"])))
        waiting.sort(key=self.waiting_sort_key)
        finished.sort(
            key=lambda item: (
                str(item[1].get("finished_at") or ""),
                str(item[1].get("queued_at") or ""),
                str(item[1]["id"]),
            ),
            reverse=True,
        )

        ordered = running + waiting + finished[:MAX_FINISHED_IN_LIST]
        return {
            "runs": [self.build_view(req, state) for req, state in ordered],
            "worker_alive": worker_alive,
            "free_bytes": free_bytes,
        }

    def show_view(self, run_id: str) -> dict[str, Any]:
        """Return one run's view, validating the id first."""
        rdir = self.run_dir(run_id)
        if not rdir.is_dir():
            raise QueueError(f"Run not found: {run_id}.")
        return self.build_view(self.read_request(run_id), self.read_state(run_id))

    def stop_run(self, run_id: str, owner: str, now: datetime) -> tuple[str, bool]:
        """Stop a waiting run immediately or request stop for a running run.

        Returns ``(message, should_ensure_worker)``.
        """
        validated_id = validate_run_id(run_id)
        validated_owner = validate_owner(owner)
        if not self.root.exists():
            raise QueueError(f"Run not found: {validated_id}.")

        with file_lock(self.queue_lock_path):
            rdir = self.run_dir(validated_id)
            if not rdir.is_dir():
                raise QueueError(f"Run not found: {validated_id}.")
            request = self.read_request(validated_id)
            state = self.read_state(validated_id)

            if request["owner"] != validated_owner:
                raise QueueError(
                    f"Only the run owner ({request['owner']}) can stop run {validated_id}."
                )

            status = state.get("status")
            if status == "finished":
                result = state.get("result") or "finished"
                return f"Run {validated_id} is already finished ({result}).", False

            if status == "waiting":
                state["status"] = "finished"
                state["result"] = "stopped"
                state["reason"] = f"Stopped by {validated_owner} before starting."
                state["finished_at"] = format_utc(now)
                state["waiting_for"] = None
                archive_path = rdir / "source.tar.gz"
                if archive_path.exists():
                    with contextlib.suppress(OSError):
                        archive_path.unlink()
                state["clean"] = not archive_path.exists()
                self.write_state(validated_id, state)
                _append_summary(rdir, f"RESULT stopped - {state['reason']}")
                return f"Stopped waiting run {validated_id}.", False

            if status == "running":
                (rdir / "stop_requested").write_text(f"{validated_owner}\n", encoding="utf-8")
                return f"Stop requested for running run {validated_id}.", True

            raise QueueError(f"Run {validated_id} has unknown status: {status!r}.")

    def has_pending_work(self) -> bool:
        """Return True if any run is waiting, running, or needs cleanup."""
        if not self.runs_dir.is_dir():
            return False
        return any(
            state.get("status") in {"waiting", "running"} or state.get("clean") is False
            for _, state in self.load_all_runs()
        )


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------


def spawn_worker_process(root: Path) -> None:
    """Spawn a detached worker process that survives SSH disconnect."""
    root.mkdir(parents=True, exist_ok=True)
    log_path = root / "worker.log"
    with log_path.open("a", encoding="utf-8") as log_file:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--root", str(root), "work"],
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            cwd=str(root),
            close_fds=True,
            shell=False,
        )


class QueueWorker:
    """Single-instance worker that runs queued Docker test runs one at a time."""

    def __init__(
        self,
        store: QueueStore,
        docker: DockerClient,
        *,
        clock: Clock | None = None,
        disk_free_fn: Callable[[Path], int] = default_disk_free,
        cpu_usage_fn: Callable[[str], int | None] = read_cgroup_cpu_usec,
        max_wait_cycles: int | None = None,
    ) -> None:
        self.store = store
        self.docker = docker
        self.clock = clock or SystemClock()
        self.disk_free_fn = disk_free_fn
        self.cpu_usage_fn = cpu_usage_fn
        self.max_wait_cycles = max_wait_cycles

    def _acquire_worker_lock(self) -> int | None:
        deadline = self.clock.monotonic() + WORKER_LOCK_WAIT_SECONDS
        while True:
            fd = acquire_nonblocking_lock(self.store.worker_lock_path)
            if fd is not None:
                return fd
            if self.clock.monotonic() >= deadline:
                return None
            self.clock.sleep(WORKER_LOCK_RETRY_SECONDS)

    def run_forever(self) -> None:
        """Acquire worker.lock, recover/clean/prune, and process runs until empty."""
        self.store.ensure_layout()
        worker_fd = self._acquire_worker_lock()
        if worker_fd is None:
            return

        worker_released = False
        try:
            self._recover_orphaned_runs()
            self._retry_failed_cleanups()
            self._prune_old_entries()

            wait_cycles = 0
            while True:
                if self.max_wait_cycles is not None and wait_cycles >= self.max_wait_cycles:
                    break

                # Decide whether to exit while holding queue.lock, releasing
                # worker.lock BEFORE queue.lock so enqueue cannot lose a wake-up.
                candidate_lock_path: Path | None = None
                with file_lock(self.store.queue_lock_path):
                    waiting = self._load_waiting_runs()
                    if not waiting:
                        release_lock_fd(worker_fd)
                        worker_released = True
                        return
                    candidate_lock_path = Path(waiting[0][0]["lock_path"])

                # Hold new test runs while a release job holds deploy.lock.
                if is_file_locked(self.store.deploy_lock_path):
                    self._set_waiting_for("a release")
                    wait_cycles += 1
                    self.clock.sleep(LOCK_RETRY_SECONDS)
                    continue

                # Check disk space before taking the test lock.
                if self.disk_free_fn(self.store.root) < MIN_FREE_DISK_BYTES:
                    self._set_waiting_for("disk space")
                    wait_cycles += 1
                    self.clock.sleep(POLL_INTERVAL_SECONDS)
                    continue

                # Try the test lock non-blocking.
                test_lock_fd = acquire_nonblocking_lock(candidate_lock_path)
                if test_lock_fd is None:
                    self._set_waiting_for("test lock")
                    wait_cycles += 1
                    self.clock.sleep(LOCK_RETRY_SECONDS)
                    continue

                # Choose the next run ONLY AFTER holding the test lock.
                chosen: tuple[dict[str, Any], dict[str, Any]] | None = None
                hold_for_release = False
                try:
                    with file_lock(self.store.queue_lock_path):
                        waiting = self._load_waiting_runs()
                        if not waiting:
                            continue
                        if is_file_locked(self.store.deploy_lock_path):
                            for _, waiting_state in waiting:
                                if waiting_state.get("waiting_for") != "a release":
                                    waiting_state["waiting_for"] = "a release"
                                    self.store.write_state(waiting_state["id"], waiting_state)
                            hold_for_release = True
                        else:
                            next_req, next_state = waiting[0]
                            if Path(next_req["lock_path"]) != candidate_lock_path:
                                continue
                            next_state["status"] = "running"
                            next_state["started_at"] = format_utc(self.clock.now())
                            next_state["waiting_for"] = None
                            self.store.write_state(next_state["id"], next_state)
                            for _, other_state in waiting[1:]:
                                if other_state.get("waiting_for") != "another run":
                                    other_state["waiting_for"] = "another run"
                                    self.store.write_state(other_state["id"], other_state)
                            chosen = (next_req, next_state)

                    if chosen is not None:
                        wait_cycles = 0
                        self._execute_run(chosen[0], chosen[1], test_lock_fd)
                finally:
                    release_lock_fd(test_lock_fd)

                if hold_for_release:
                    wait_cycles += 1
                    self.clock.sleep(LOCK_RETRY_SECONDS)
                    continue
        finally:
            if not worker_released:
                release_lock_fd(worker_fd)

    def _load_waiting_runs(self) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        waiting = [
            item for item in self.store.load_all_runs() if item[1].get("status") == "waiting"
        ]
        waiting.sort(key=self.store.waiting_sort_key)
        return waiting

    def _set_waiting_for(self, reason: str) -> None:
        with file_lock(self.store.queue_lock_path):
            for _, state in self._load_waiting_runs():
                if state.get("waiting_for") != reason:
                    state["waiting_for"] = reason
                    self.store.write_state(state["id"], state)

    def _recover_orphaned_runs(self) -> None:
        """Stop and clean runs left in status 'running' by a dead worker."""
        with file_lock(self.store.queue_lock_path):
            running = [
                item for item in self.store.load_all_runs() if item[1].get("status") == "running"
            ]

        for request, state in running:
            run_id = state["id"]
            try:
                rdir = self.store.run_dir(run_id)
                container_name = f"rr-{run_id}"
                try:
                    self.docker.rm_force(container_name)
                except Exception as exc:
                    _log_worker_error(
                        f"Could not remove orphaned container {container_name}: {exc}"
                    )
                clean_ok = False
                try:
                    cleanup_image = self._cleanup_image_for(request, state)
                    clean_ok = self._cleanup_run_files(rdir, cleanup_image)
                except Exception as exc:
                    _log_worker_error(f"Could not clean orphaned run {run_id}: {exc}")
                reason = "The queue worker ended while this run was active."
                _safe_append_summary(rdir, f"RESULT stopped - {reason}")
                with file_lock(self.store.queue_lock_path):
                    latest = self.store.read_state(run_id)
                    latest["status"] = "finished"
                    latest["result"] = "stopped"
                    latest["reason"] = reason
                    latest["finished_at"] = format_utc(self.clock.now())
                    latest["waiting_for"] = None
                    latest["clean"] = clean_ok
                    self.store.write_state(run_id, latest)
            except Exception as exc:
                _log_worker_error(f"Could not recover orphaned run {run_id}: {exc}")

    def _retry_failed_cleanups(self) -> None:
        with file_lock(self.store.queue_lock_path):
            uncleaned = [
                item
                for item in self.store.load_all_runs()
                if item[1].get("status") == "finished" and item[1].get("clean") is False
            ]

        for request, state in uncleaned:
            run_id = state["id"]
            try:
                rdir = self.store.run_dir(run_id)
                cleanup_image = self._cleanup_image_for(request, state)
                if self._cleanup_run_files(rdir, cleanup_image):
                    with file_lock(self.store.queue_lock_path):
                        latest = self.store.read_state(run_id)
                        latest["clean"] = True
                        self.store.write_state(run_id, latest)
            except Exception as exc:
                _log_worker_error(f"Could not retry cleanup for run {run_id}: {exc}")

    def _prune_old_entries(self) -> None:
        now = self.clock.now()
        run_cutoff = now - timedelta(days=RETENTION_FINISHED_DAYS)
        corrupt_cutoff = now - timedelta(hours=RETENTION_CORRUPT_RUN_HOURS)
        incoming_cutoff = now - timedelta(hours=RETENTION_INCOMING_HOURS)

        with file_lock(self.store.queue_lock_path):
            if self.store.runs_dir.is_dir():
                for entry in list(self.store.runs_dir.iterdir()):
                    if not entry.is_dir() or not RUN_ID_RE.fullmatch(entry.name):
                        continue
                    try:
                        self.store.read_request(entry.name)
                        state = self.store.read_state(entry.name)
                    except QueueError:
                        try:
                            mtime = datetime.fromtimestamp(entry.stat().st_mtime, UTC)
                        except OSError:
                            continue
                        if mtime < corrupt_cutoff:
                            shutil.rmtree(entry, ignore_errors=True)
                        continue

                    if state.get("status") != "finished" or state.get("clean") is not True:
                        continue
                    finished_dt = parse_utc(state.get("finished_at"))
                    if finished_dt is None:
                        with contextlib.suppress(OSError):
                            finished_dt = datetime.fromtimestamp(entry.stat().st_mtime, UTC)
                    if finished_dt is not None and finished_dt < run_cutoff:
                        shutil.rmtree(entry, ignore_errors=True)

        if self.store.incoming_dir.is_dir():
            for entry in list(self.store.incoming_dir.iterdir()):
                if not entry.is_file():
                    continue
                try:
                    mtime = datetime.fromtimestamp(entry.stat().st_mtime, UTC)
                except OSError:
                    continue
                if mtime < incoming_cutoff:
                    with contextlib.suppress(OSError):
                        entry.unlink()

    def _cleanup_image_for(self, request: dict[str, Any], state: dict[str, Any]) -> str | None:
        resolved = state.get("resolved_image")
        if isinstance(resolved, str) and resolved:
            return resolved
        image = request.get("image")
        image_tag_file = request.get("image_tag_file")
        if isinstance(image, str):
            try:
                return resolve_image_tag(image, image_tag_file)
            except QueueError:
                return image if _image_has_tag(image) else None
        return None

    def _cleanup_run_files(self, run_dir: Path, image: str | None) -> bool:
        """Delete src/, tmp/, and source.tar.gz inside ``run_dir``."""
        resolved_dir = run_dir.resolve()
        if resolved_dir.parent != self.store.runs_dir.resolve() or not RUN_ID_RE.fullmatch(
            resolved_dir.name
        ):
            return False

        src_dir = resolved_dir / "src"
        tmp_dir = resolved_dir / "tmp"
        archive_path = resolved_dir / "source.tar.gz"

        if (src_dir.exists() or tmp_dir.exists()) and image:
            with contextlib.suppress(Exception):
                self.docker.cleanup_dirs(resolved_dir, image)

        for directory in (src_dir, tmp_dir):
            if directory.exists():
                shutil.rmtree(directory, ignore_errors=True)

        if archive_path.exists():
            with contextlib.suppress(OSError):
                archive_path.unlink()

        return not src_dir.exists() and not tmp_dir.exists() and not archive_path.exists()

    def _execute_run(
        self,
        request: dict[str, Any],
        state: dict[str, Any],
        test_lock_fd: int,
    ) -> None:
        """Run one queued item from start to finish, never raising out of the worker."""
        run_id = state["id"]
        rdir = self.store.run_dir(run_id)
        container_name = f"rr-{run_id}"
        output_path = rdir / "output.txt"
        report_dir = rdir / "report"
        report_dir.mkdir(exist_ok=True)

        tracker: PytestEventTracker | FlutterEventTracker = (
            PytestEventTracker(report_dir / "events.jsonl")
            if request["kind"] == "python"
            else FlutterEventTracker(report_dir / "flutter.jsonl")
        )

        result: str = "never_started"
        reason: str | None = None
        resolved_image: str | None = None

        try:
            mode = "full" if request["full"] else f"{len(request['tests'])} test(s)"
            _append_summary(
                rdir,
                f"START {run_id} label={request['label']} owner={request['owner']} "
                f"commit={request['commit'][:8]} kind={request['kind']} {mode}",
            )

            resolved_image = resolve_image_tag(request["image"], request.get("image_tag_file"))
            state["resolved_image"] = resolved_image
            self._save_progress(run_id, state, tracker.progress)

            src_dir = rdir / "src"
            tmp_dir = rdir / "tmp"
            src_dir.mkdir(exist_ok=True)
            tmp_dir.mkdir(exist_ok=True)
            with contextlib.suppress(OSError):
                os.chmod(tmp_dir, 0o1777)

            archive_path = rdir / "source.tar.gz"
            skipped_links = self._unpack_archive(archive_path, src_dir)
            if skipped_links:
                shown = ", ".join(skipped_links[:5])
                _safe_append_summary(
                    rdir,
                    f"NOTE: Left out {len(skipped_links)} link(s) that point outside the code: "
                    f"{shown}",
                )
            with contextlib.suppress(OSError):
                archive_path.unlink()

            if request["kind"] == "python":
                (src_dir / "rr_report_plugin.py").write_text(
                    RR_REPORT_PLUGIN_SOURCE, encoding="utf-8"
                )

            docker_args = _build_docker_run_args(
                container_name=container_name,
                request=request,
                image=resolved_image,
                src_dir=src_dir,
                tmp_dir=tmp_dir,
                report_dir=report_dir,
            )

            handle = self.docker.start_run(
                docker_args,
                output_path,
                pass_fds=(test_lock_fd,),
            )

            result, reason = self._poll_container(
                run_id=run_id,
                rdir=rdir,
                container_name=container_name,
                request=request,
                state=state,
                handle=handle,
                tracker=tracker,
                output_path=output_path,
                report_dir=report_dir,
            )
        except Exception as exc:
            result = "stopped" if tracker.progress.session_started else "never_started"
            reason = str(exc).strip()[:MAX_REASON_LINE_CHARS] or "Unexpected worker error."
        finally:
            try:
                self.docker.rm_force(container_name)
            except Exception as exc:
                _log_worker_error(f"Could not remove container {container_name}: {exc}")
            clean_ok = False
            try:
                clean_ok = self._cleanup_run_files(
                    rdir, resolved_image or self._cleanup_image_for(request, state)
                )
            except Exception as exc:
                _log_worker_error(f"Could not clean run {run_id}: {exc}")
            summary_tail = f" - {reason}" if reason else ""
            _safe_append_summary(rdir, f"RESULT {result}{summary_tail}")
            try:
                with file_lock(self.store.queue_lock_path):
                    latest = self.store.read_state(run_id)
                    latest["status"] = "finished"
                    latest["result"] = result
                    latest["reason"] = reason
                    latest["finished_at"] = format_utc(self.clock.now())
                    latest["waiting_for"] = None
                    latest["done"] = tracker.progress.done
                    latest["total"] = tracker.progress.total
                    latest["failures"] = list(tracker.progress.failures)
                    latest["notes"] = list(tracker.progress.notes)
                    latest["transcripts"] = list(tracker.progress.transcripts)
                    latest["last_test"] = tracker.progress.last_test
                    latest["clean"] = clean_ok
                    if resolved_image:
                        latest["resolved_image"] = resolved_image
                    self.store.write_state(run_id, latest)
            except Exception as exc:
                _log_worker_error(f"Could not record final state for {run_id}: {exc}")

    def _unpack_archive(self, archive_path: Path, src_dir: Path) -> list[str]:
        if not archive_path.is_file():
            raise QueueError("Source archive is missing.")
        skipped_links: list[str] = []

        def safe_filter(member: tarfile.TarInfo, dest_path: str) -> tarfile.TarInfo | None:
            try:
                return tarfile.data_filter(member, dest_path)
            except (tarfile.AbsoluteLinkError, tarfile.LinkOutsideDestinationError):
                skipped_links.append(member.name)
                return None

        try:
            with tarfile.open(archive_path, "r:*") as tf:
                tf.extractall(path=src_dir, filter=safe_filter)
        except (tarfile.TarError, OSError) as exc:
            raise QueueError(f"Could not unpack source archive: {exc}") from exc
        return skipped_links

    def _save_progress(self, run_id: str, state: dict[str, Any], progress: RunProgress) -> None:
        state["done"] = progress.done
        state["total"] = progress.total
        state["failures"] = list(progress.failures)
        state["notes"] = list(progress.notes)
        state["transcripts"] = list(progress.transcripts)
        state["last_test"] = progress.last_test
        with file_lock(self.store.queue_lock_path):
            self.store.write_state(run_id, state)

    def _sync_tracker(
        self,
        run_id: str,
        rdir: Path,
        state: dict[str, Any],
        tracker: PytestEventTracker | FlutterEventTracker,
    ) -> None:
        changed, new_failures = tracker.poll()
        for line in new_failures:
            _append_summary(rdir, line)
        if changed:
            self._save_progress(run_id, state, tracker.progress)

    def _output_bytes(self, output_path: Path, report_dir: Path) -> int:
        total = 0
        with contextlib.suppress(OSError):
            if output_path.is_file():
                total += output_path.stat().st_size
        if report_dir.is_dir():
            for entry in report_dir.iterdir():
                with contextlib.suppress(OSError):
                    if entry.is_file():
                        total += entry.stat().st_size
        return total

    def _poll_container(
        self,
        *,
        run_id: str,
        rdir: Path,
        container_name: str,
        request: dict[str, Any],
        state: dict[str, Any],
        handle: ContainerHandle,
        tracker: PytestEventTracker | FlutterEventTracker,
        output_path: Path,
        report_dir: Path,
    ) -> tuple[str, str | None]:
        stop_file = rdir / "stop_requested"
        last_activity_at = self.clock.monotonic()
        last_output_size = self._output_bytes(output_path, report_dir)
        container_id: str | None = None
        prev_cpu_usec: int | None = None
        prev_cpu_time: float | None = None
        cpu_unreadable_noted = False

        while True:
            self._sync_tracker(run_id, rdir, state, tracker)

            # 1. Container ended?
            exit_code = handle.poll()
            if exit_code is not None:
                self._sync_tracker(run_id, rdir, state, tracker)
                return self._classify_finished_run(
                    container_name=container_name,
                    kind=request["kind"],
                    exit_code=exit_code,
                    progress=tracker.progress,
                    output_path=output_path,
                )

            # 2. Stop requested?
            if stop_file.exists():
                stop_owner = request["owner"]
                with contextlib.suppress(OSError):
                    raw_owner = stop_file.read_text(encoding="utf-8").strip()
                    if raw_owner:
                        stop_owner = raw_owner
                self.docker.kill(container_name)
                with contextlib.suppress(Exception):
                    handle.wait(timeout=DOCKER_CMD_TIMEOUT_SECONDS)
                self._sync_tracker(run_id, rdir, state, tracker)
                return "stopped", f"Stopped by {stop_owner}."

            # 3. Free disk below 12 GiB?
            free_bytes = self.disk_free_fn(self.store.root)
            if free_bytes < MIN_FREE_DISK_BYTES:
                self.docker.kill(container_name)
                with contextlib.suppress(Exception):
                    handle.wait(timeout=DOCKER_CMD_TIMEOUT_SECONDS)
                self._sync_tracker(run_id, rdir, state, tracker)
                free_gib = free_bytes / (1024**3)
                return (
                    "stopped",
                    f"Stopped because free disk space dropped to {free_gib:.1f} GiB.",
                )

            # 4. Stalled?
            now_mono = self.clock.monotonic()
            current_output = self._output_bytes(output_path, report_dir)
            if current_output > last_output_size:
                last_output_size = current_output
                last_activity_at = now_mono

            if container_id is None:
                inspected = self.docker.inspect(container_name)
                container_id = inspected.container_id

            if container_id is None:
                last_activity_at = now_mono
                prev_cpu_usec = None
                prev_cpu_time = None
            else:
                cpu_usec = self.cpu_usage_fn(container_id)
                if cpu_usec is None:
                    if not cpu_unreadable_noted:
                        cpu_unreadable_noted = True
                        _safe_append_summary(
                            rdir,
                            "NOTE: Could not read container CPU usage; the stall guard is paused.",
                        )
                    last_activity_at = now_mono
                    prev_cpu_usec = None
                    prev_cpu_time = None
                else:
                    if prev_cpu_usec is not None and prev_cpu_time is not None:
                        elapsed_usec = (now_mono - prev_cpu_time) * 1_000_000.0
                        delta_usec = cpu_usec - prev_cpu_usec
                        if elapsed_usec > 0 and (delta_usec / elapsed_usec) >= STALL_CPU_MIN_RATIO:
                            last_activity_at = now_mono
                    prev_cpu_usec = cpu_usec
                    prev_cpu_time = now_mono

                    if (now_mono - last_activity_at) >= STALL_TIMEOUT_SECONDS:
                        self.docker.kill(container_name)
                        with contextlib.suppress(Exception):
                            handle.wait(timeout=DOCKER_CMD_TIMEOUT_SECONDS)
                        self._sync_tracker(run_id, rdir, state, tracker)
                        last_label = tracker.progress.last_test or "none"
                        return (
                            "stopped",
                            f"No output and no CPU use for 10 minutes. "
                            f"Last finished test: {last_label}.",
                        )

            self.clock.sleep(POLL_INTERVAL_SECONDS)

    def _classify_finished_run(
        self,
        *,
        container_name: str,
        kind: str,
        exit_code: int,
        progress: RunProgress,
        output_path: Path,
    ) -> tuple[str, str | None]:
        inspected = self.docker.inspect(container_name)
        if inspected.oom_killed:
            return "failed", "The run ran out of memory."

        usage_error = (
            kind == "python"
            and (exit_code == 4 or progress.exit_status == 4)
            and progress.done == 0
            and not progress.failures
        )
        no_tests_collected = (
            progress.exit_status == 5
            or (kind == "python" and exit_code == 5)
            or (progress.total == 0 and progress.done == 0 and not progress.failures)
        )
        if not progress.session_started or usage_error or no_tests_collected:
            last_line = _last_non_empty_line(output_path)
            if last_line:
                return "never_started", f"Tests never started: {last_line}"[:MAX_REASON_LINE_CHARS]
            return "never_started", f"Tests never started (exit code {exit_code})."

        if exit_code == 0 and progress.done > 0 and not progress.failures:
            return "passed", None

        if progress.failures:
            count = len(progress.failures)
            noun = "failure or error" if count == 1 else "failures or errors"
            return "failed", f"Run finished with {count} {noun}."

        last_line = _last_non_empty_line(output_path)
        if last_line:
            return "failed", f"Run failed (exit code {exit_code}): {last_line}"[
                :MAX_REASON_LINE_CHARS
            ]
        return "failed", f"Run failed with exit code {exit_code}."


def _build_docker_run_args(
    *,
    container_name: str,
    request: dict[str, Any],
    image: str,
    src_dir: Path,
    tmp_dir: Path,
    report_dir: Path,
) -> list[str]:
    memory_limit = (
        CONTAINER_MEMORY_PYTHON if request["kind"] == "python" else CONTAINER_MEMORY_APP
    )
    food_inputs = request.get("food_inputs")
    args = [
        "--pull",
        "never",
        "--name",
        container_name,
        "--cpus",
        MEAL_CHECK_CPUS if food_inputs else CONTAINER_CPUS,
        "--memory",
        memory_limit,
        "--ulimit",
        f"nofile={CONTAINER_NOFILE_ULIMIT}",
        "-v",
        f"{src_dir}:/src",
        "-v",
        f"{tmp_dir}:/tmp",
        "-v",
        f"{report_dir}:/rr-report",
        "-e",
        "PYTHONDONTWRITEBYTECODE=1",
        "-e",
        "PYTHONUNBUFFERED=1",
        "-e",
        f"MAYOS_BASE_COMMIT={request['commit']}",
    ]
    if food_inputs:
        # --mount fails when the folder is missing; -v would create an empty one.
        args.extend(
            [
                "--mount",
                f"type=bind,source={food_inputs},target=/food-inputs,readonly",
                "-e",
                "MAYOS_FOOD_INPUTS=/food-inputs",
                "-e",
                "MEAL_CHECK=1",
            ]
        )

    if request["kind"] == "python":
        test_args = ["tests"] if request["full"] else list(request["tests"])
        args.extend(
            [
                "-w",
                "/src",
                image,
                "sh",
                "-c",
                PYTHON_SH_COMMAND,
                "sh",
                *test_args,
            ]
        )
    else:
        test_args = [] if request["full"] else list(request["tests"])
        args.extend(
            [
                "-v",
                APP_PUB_CACHE_VOLUME,
                "-w",
                "/src/mobile",
                image,
                "flutter",
                "test",
                "--file-reporter=json:/rr-report/flutter.jsonl",
                *test_args,
            ]
        )
    return args


# ---------------------------------------------------------------------------
# Plain-English formatting and CLI
# ---------------------------------------------------------------------------


def _format_list_plain(payload: dict[str, Any]) -> str:
    free_gib = payload["free_bytes"] / (1024**3)
    worker_state = "alive" if payload["worker_alive"] else "stopped"
    lines = [f"Worker: {worker_state} | Free disk: {free_gib:.1f} GiB"]
    runs = payload["runs"]
    if not runs:
        lines.append("No runs.")
        return "\n".join(lines)
    for run in runs:
        progress = f"{run['done']}/{run['total']}" if run["total"] is not None else str(run["done"])
        detail = run["result"] or run["waiting_for"] or ""
        suffix = f" ({detail})" if detail else ""
        lines.append(
            f"{run['id']}  {run['status']}{suffix}  {run['kind']}  {run['owner']}  "
            f"done={progress}  failures={len(run['failures'])}"
        )
    return "\n".join(lines)


def _format_run_plain(view: dict[str, Any]) -> str:
    progress = (
        f"{view['done']}/{view['total']}" if view["total"] is not None else str(view["done"])
    )
    lines = [
        f"Run:        {view['id']}",
        f"Label:      {view['label']}",
        f"Owner:      {view['owner']}",
        f"Commit:     {view['commit']}",
        f"Kind:       {view['kind']} ({'full' if view['full'] else 'subset'})",
        f"Status:     {view['status']}",
        f"Result:     {view['result'] or 'none'}",
        f"Reason:     {view['reason'] or 'none'}",
        f"Progress:   {progress}",
        f"Last test:  {view['last_test'] or 'none'}",
        f"Waiting:    {view['waiting_for'] or 'none'}",
    ]
    if view["failures"]:
        lines.append("Failures:")
        for item in view["failures"]:
            lines.append(f"  {item}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="server_queue.py",
        description="Server-side Docker test queue worker.",
    )
    parser.add_argument(
        "--root",
        default=str(DEFAULT_ROOT),
        help="Queue root directory (default: ~/.release-runner).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    enqueue_cmd = sub.add_parser("enqueue", help="Add a test run to the queue.")
    enqueue_cmd.add_argument("--request", required=True, help="JSON request payload.")

    list_cmd = sub.add_parser("list", help="List active, waiting, and recent finished runs.")
    list_cmd.add_argument("--json", action="store_true", dest="as_json", help="Print JSON.")

    show_cmd = sub.add_parser("show", help="Show one run.")
    show_cmd.add_argument("id", help="Run id.")
    show_cmd.add_argument("--json", action="store_true", dest="as_json", help="Print JSON.")

    sub.add_parser("resume", help="Start a worker if unfinished runs exist.")

    stop_cmd = sub.add_parser("stop", help="Stop a waiting or running run.")
    stop_cmd.add_argument("id", help="Run id.")
    stop_cmd.add_argument("--owner", required=True, help="Owner name.")

    sub.add_parser("work", help="Run the queue worker loop.")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Clock | None = None,
    docker: DockerClient | None = None,
    spawn_worker_fn: Callable[[Path], None] = spawn_worker_process,
    disk_free_fn: Callable[[Path], int] = default_disk_free,
) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    active_clock = clock or SystemClock()
    store = QueueStore(Path(args.root))

    try:
        if args.command == "enqueue":
            try:
                raw_request = json.loads(args.request)
            except json.JSONDecodeError as exc:
                raise QueueError(f"Invalid JSON in --request: {exc}") from exc
            view = store.enqueue(raw_request, active_clock.now())
            spawn_worker_fn(store.root)
            print(json.dumps(view, indent=2))
            return 0

        if args.command == "list":
            worker_alive = is_file_locked(store.worker_lock_path) if store.root.exists() else False
            free_bytes = disk_free_fn(store.root)
            payload = store.list_views(worker_alive=worker_alive, free_bytes=free_bytes)
            if args.as_json:
                print(json.dumps(payload, indent=2))
            else:
                print(_format_list_plain(payload))
            return 0

        if args.command == "show":
            view = store.show_view(args.id)
            if args.as_json:
                print(json.dumps(view, indent=2))
            else:
                print(_format_run_plain(view))
            return 0

        if args.command == "resume":
            if is_file_locked(store.worker_lock_path):
                print("Worker is already running.")
                return 0
            if not store.has_pending_work():
                print("No unfinished runs. Nothing to start.")
                return 0
            spawn_worker_fn(store.root)
            print("Started queue worker.")
            return 0

        if args.command == "stop":
            message, ensure_worker = store.stop_run(args.id, args.owner, active_clock.now())
            if ensure_worker:
                spawn_worker_fn(store.root)
            print(message)
            return 0

        if args.command == "work":
            worker = QueueWorker(
                store,
                docker or SubprocessDockerClient(),
                clock=active_clock,
                disk_free_fn=disk_free_fn,
            )
            worker.run_forever()
            return 0

        raise QueueError(f"Unknown command: {args.command}")
    except QueueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
