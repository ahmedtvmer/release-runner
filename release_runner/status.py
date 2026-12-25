"""Read-only status checks for production, staging, server lock, disk, and release log."""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from release_runner.commits import GIT_TIMEOUT_SECONDS
from release_runner.config import DEFAULT_TEST_QUEUE_PATH, Settings
from release_runner.release_log import (
    ReleaseEntry,
    ReleaseLogError,
    read_entries,
    read_last_entry,
)
from release_runner.runner import Runner, quote_remote_path, run_git, run_mayos_script, run_ssh
from release_runner.ship_state import ShipStateError, load_ship_state, ship_state_path
from release_runner.stage_state import (
    RELEASED_UNREVIEWED,
    StageStateError,
    load_stage_state,
    staging_off_next_step,
    state_file_path,
)

HTTP_TIMEOUT_SECONDS = 4.0
SCRIPT_TIMEOUT_SECONDS = 8.0
SSH_TIMEOUT_SECONDS = 8.0
SSH_CONNECT_TIMEOUT_SECONDS = 5

_AUTO_STOPS_RE = re.compile(
    r"^Auto-stops:\s+(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))(?:\s|$)"
)
_SUM_FILENAME_RE = re.compile(r"^sum-(.+)\.txt$")
_QUEUED_COMMIT_RE = re.compile(r"^QUEUED\s+\S+\s+([0-9a-fA-F]{8,40})\b")


@dataclass(frozen=True)
class EnvironmentStatus:
    """Commit state for production."""

    server_commit: str | None
    web_commit: str | None
    match: bool | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_commit": self.server_commit,
            "web_commit": self.web_commit,
            "match": self.match,
        }


@dataclass(frozen=True)
class StagingStatus:
    """Runtime and commit state for staging."""

    state: str  # "running", "off", or "unknown"
    server_commit: str | None
    web_commit: str | None
    match: bool | None
    switches_off: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "server_commit": self.server_commit,
            "web_commit": self.web_commit,
            "match": self.match,
            "switches_off": self.switches_off,
        }


@dataclass(frozen=True)
class TestLockStatus:
    """State of the server test lock."""

    state: str  # "free", "held", or "unknown"
    held_by: str | None = None
    commit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "held_by": self.held_by,
            "commit": self.commit,
        }


@dataclass(frozen=True)
class DiskStatus:
    """Free disk space on the remote server."""

    available: str | None
    used_percent: str | None
    total: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "used_percent": self.used_percent,
            "total": self.total,
        }


@dataclass(frozen=True)
class QueueStatus:
    """Read-only summary of the remote test queue."""

    state: str  # "running", "waiting", "empty", "not_installed", or "unknown"
    running_id: str | None = None
    running_label: str | None = None
    running_owner: str | None = None
    running_commit: str | None = None
    running_done: int | None = None
    running_total: int | None = None
    waiting_count: int = 0
    worker_alive: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        running: dict[str, Any] | None = None
        if self.running_id is not None or self.running_label is not None:
            running = {
                "id": self.running_id,
                "label": self.running_label,
                "owner": self.running_owner,
                "commit": self.running_commit,
                "done": self.running_done,
                "total": self.running_total,
            }
        return {
            "state": self.state,
            "running": running,
            "waiting": self.waiting_count,
            "worker_alive": self.worker_alive,
        }


@dataclass(frozen=True)
class StageReviewStatus:
    """Local staging review state and queue summary from ``staging.json``."""

    # "waiting_for_check", "released_unreviewed", "free", "none", or "unknown"
    state: str
    commit: str | None = None
    since: str | None = None
    queue_count: int = 0
    queued_commits: tuple[str, ...] = ()
    next_step: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "commit": self.commit,
            "since": self.since,
            "queue_count": self.queue_count,
            "queued_commits": list(self.queued_commits),
            "next_step": self.next_step,
        }


@dataclass(frozen=True)
class ShipOperationStatus:
    """Unfinished ship, rollback, or rehearsal operation from ``ship.json``."""

    in_progress: bool
    operation: str | None = None
    commit: str | None = None
    phase: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_progress": self.in_progress,
            "operation": self.operation,
            "commit": self.commit,
            "phase": self.phase,
            "error": self.error,
        }


@dataclass(frozen=True)
class StatusReport:
    """Full read-only status snapshot."""

    production: EnvironmentStatus
    staging: StagingStatus
    test_lock: TestLockStatus
    disk: DiskStatus
    last_release: ReleaseEntry | None
    last_release_error: str | None = None
    test_queue: QueueStatus = QueueStatus(state="unknown")
    stage_review: StageReviewStatus = StageReviewStatus(state="none")
    release_in_progress: ShipOperationStatus | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "production": self.production.to_dict(),
            "staging": self.staging.to_dict(),
            "stage_review": self.stage_review.to_dict(),
            "test_lock": self.test_lock.to_dict(),
            "test_queue": self.test_queue.to_dict(),
            "disk": self.disk.to_dict(),
            "last_release": self.last_release.to_dict() if self.last_release else None,
            "last_release_error": self.last_release_error,
            "release_in_progress": (
                self.release_in_progress.to_dict() if self.release_in_progress else None
            ),
        }

    def format_plain(self) -> str:
        lines = [
            "Production:",
            f"  server commit: {self.production.server_commit or 'unknown'}",
            f"  web commit:    {self.production.web_commit or 'unknown'}",
            f"  match:         {_format_match(self.production.match)}",
            "Staging:",
            f"  state:         {self.staging.state}",
            f"  server commit: {self.staging.server_commit or 'unknown'}",
            f"  web commit:    {self.staging.web_commit or 'unknown'}",
            f"  match:         {_format_match(self.staging.match)}",
            f"  switches off:  {_format_switches_off(self.staging)}",
            f"  review:        {_format_stage_review(self.stage_review)}",
            *(
                [f"  next step:     {self.stage_review.next_step}"]
                if self.stage_review.next_step
                else []
            ),
            f"  stage queue:   {_format_stage_queue(self.stage_review)}",
            f"Server test lock: {_format_lock(self.test_lock)}",
            f"Test queue:       {_format_queue(self.test_queue)}",
            f"Server disk free: {_format_disk(self.disk)}",
            f"Last release:     {_format_last_release(self.last_release, self.last_release_error)}",
        ]
        if self.release_in_progress is not None:
            if self.release_in_progress.error:
                lines.append("Release in progress: unknown")
            elif self.release_in_progress.in_progress:
                lines.append(
                    f"Release in progress: {self.release_in_progress.commit}, "
                    f"phase {self.release_in_progress.phase}; "
                    "continue with release-runner ship --resume"
                )
        return "\n".join(lines)


def _format_match(match: bool | None) -> str:
    if match is None:
        return "unknown"
    return "yes" if match else "no"


def _format_switches_off(staging: StagingStatus) -> str:
    if staging.switches_off:
        return staging.switches_off
    if staging.state == "off":
        return "none"
    return "unknown"


def _format_stage_review(review: StageReviewStatus) -> str:
    if review.state == "waiting_for_check":
        since = review.since or "unknown"
        commit = review.commit or "unknown"
        return f"waiting for check since {since}, {commit}"
    if review.state == RELEASED_UNREVIEWED:
        return f"{review.commit or 'unknown'} was released without a review; staging is free"
    return review.state


def _format_stage_queue(review: StageReviewStatus) -> str:
    if review.state == "unknown":
        return "unknown"
    if review.queue_count == 0:
        return "0"
    return f"{review.queue_count} ({', '.join(review.queued_commits)})"


def _format_lock(lock: TestLockStatus) -> str:
    if lock.state == "held" and lock.held_by:
        if lock.commit:
            return f"held (by {lock.held_by} {lock.commit})"
        return f"held (by {lock.held_by})"
    return lock.state


def _format_queue(queue: QueueStatus) -> str:
    if queue.state == "not_installed":
        return "not installed"
    if queue.state == "empty":
        return "empty"
    if queue.state == "waiting":
        return f"{queue.waiting_count} waiting"
    if queue.state == "running":
        done = queue.running_done or 0
        progress = f"{done}/{queue.running_total}" if queue.running_total is not None else str(done)
        label = queue.running_label or queue.running_id or "run"
        owner = f" by {queue.running_owner}" if queue.running_owner else ""
        commit = f"{queue.running_commit}, " if queue.running_commit else ""
        return f"running {label}{owner} ({commit}{progress}), {queue.waiting_count} waiting"
    return "unknown"


def _format_disk(disk: DiskStatus) -> str:
    if not disk.available:
        return "unknown"
    if disk.used_percent:
        return f"{disk.available} available ({disk.used_percent} used)"
    return f"{disk.available} available"


def _format_last_release(entry: ReleaseEntry | None, error: str | None) -> str:
    if error:
        return "unknown"
    if entry is None:
        return "none"
    parts = [entry.commit, entry.result]
    if entry.rollback:
        parts.append("rollback")
    if entry.tickets:
        parts.append(f"tickets={','.join(entry.tickets)}")
    if entry.ended_at:
        parts.append(f"ended={entry.ended_at}")
    elif entry.started_at:
        parts.append(f"started={entry.started_at}")
    return " | ".join(parts)


def commits_match(server_commit: str | None, web_commit: str | None) -> bool | None:
    """Compare server and web commits, allowing short-prefix matches of 7+ chars."""
    if not server_commit or not web_commit:
        return None
    if server_commit == web_commit:
        return True
    if len(server_commit) >= 7 and len(web_commit) >= 7:
        return server_commit.startswith(web_commit) or web_commit.startswith(server_commit)
    return False


def fetch_commit(runner: Runner, url: str) -> str | None:
    """Fetch a JSON endpoint and return its non-empty ``commit`` field, or ``None``."""
    response = runner.http_get(url, timeout=HTTP_TIMEOUT_SECONDS)
    if not response.ok:
        return None
    try:
        payload = json.loads(response.body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    commit = payload.get("commit")
    if isinstance(commit, str) and commit.strip():
        return commit.strip()
    return None


def _production_contains(runner: Runner, settings: Settings, live: str, commit: str) -> bool:
    if commits_match(live, commit) is True:
        return True
    res = run_git(
        runner,
        ["merge-base", "--is-ancestor", commit, live],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    return res.returncode == 0 and not res.timed_out


def is_released(
    settings: Settings,
    runner: Runner,
    commit: str,
    *,
    prod_server: str | None,
    prod_web: str | None,
) -> bool:
    """Return True when production runs ``commit`` (or a later version that includes it).

    What production answers decides. Only when it cannot be read does the last finished
    entry in the release log count, so a version that was rolled back is not "released".
    """
    if prod_server is not None and prod_web is not None:
        return all(
            _production_contains(runner, settings, live, commit)
            for live in (prod_server, prod_web)
        )
    try:
        entries = read_entries(settings.release_log_path)
    except ReleaseLogError:
        return False
    finished = [e for e in entries if e.result in {"released", "rolled_back"}]
    return (
        bool(finished)
        and finished[-1].result == "released"
        and commits_match(finished[-1].commit, commit) is True
    )


def _read_stage_review(
    settings: Settings,
    runner: Runner,
    *,
    prod_server: str | None,
    prod_web: str | None,
    staging_state: str,
) -> StageReviewStatus:
    path = state_file_path(settings.stage_state_dir)
    if not path.exists():
        return StageReviewStatus(state="none")
    try:
        state = load_stage_state(settings.stage_state_dir)
    except StageStateError:
        return StageReviewStatus(state="unknown")

    queued = tuple(entry.commit[:8] for entry in state.queue)
    if state.current is None:
        return StageReviewStatus(
            state="none",
            queue_count=len(queued),
            queued_commits=queued,
        )
    waiting = state.current.state == "waiting_for_check"
    if state.current.state == RELEASED_UNREVIEWED or (
        waiting
        and is_released(
            settings,
            runner,
            state.current.commit,
            prod_server=prod_server,
            prod_web=prod_web,
        )
    ):
        return StageReviewStatus(
            state=RELEASED_UNREVIEWED,
            commit=state.current.commit[:8],
            queue_count=len(queued),
            queued_commits=queued,
        )
    if waiting:
        return StageReviewStatus(
            state="waiting_for_check",
            commit=state.current.commit[:8],
            since=state.current.deployed_at or state.current.started_at,
            queue_count=len(queued),
            queued_commits=queued,
            next_step=(
                staging_off_next_step(state.current.commit) if staging_state == "off" else None
            ),
        )
    return StageReviewStatus(
        state="free",
        queue_count=len(queued),
        queued_commits=queued,
    )


def _read_ship_operation(settings: Settings) -> ShipOperationStatus | None:
    path = ship_state_path(settings.stage_state_dir)
    if not path.exists():
        return None
    try:
        state = load_ship_state(settings.stage_state_dir)
    except ShipStateError as exc:
        return ShipOperationStatus(in_progress=False, error=str(exc))
    if state is None or state.phase == "done":
        return None
    return ShipOperationStatus(
        in_progress=True,
        operation=state.operation,
        commit=state.commit[:8],
        phase=state.phase,
    )


def parse_staging_status(output: str) -> tuple[str, str | None]:
    """Parse ``deploy_server.sh staging status`` output into ``(state, switches_off)``."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return ("unknown", None)
    if lines == ["Staging is off."]:
        return ("off", None)
    if "Staging running: true" not in lines:
        return ("unknown", None)
    switches_off: str | None = None
    for line in lines:
        match = _AUTO_STOPS_RE.match(line)
        if match:
            switches_off = match.group(1)
            break
    return ("running", switches_off)


def _fetch_staging_status(runner: Runner, settings: Settings) -> tuple[str, str | None]:
    result = run_mayos_script(
        runner,
        settings.mayos_path,
        "deploy/deploy_server.sh",
        ["staging", "status"],
        timeout=SCRIPT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return ("unknown", None)
    return parse_staging_status(result.stdout)


def build_server_probe_command(
    test_lock_path: str,
    test_queue_path: str = DEFAULT_TEST_QUEUE_PATH,
) -> str:
    """Build a single read-only remote command for lock, sum label, disk space, and queue."""
    lock_expr = quote_remote_path(test_lock_path)
    queue_expr = quote_remote_path(test_queue_path)
    return (
        f"LOCK={lock_expr}; "
        'if [ ! -e "$LOCK" ]; then echo "LOCK:free"; '
        'elif [ -d "$LOCK" ]; then echo "LOCK:held"; '
        "elif command -v flock >/dev/null 2>&1; then "
        '  if flock -n "$LOCK" true 2>/dev/null; then echo "LOCK:free"; '
        '  else echo "LOCK:held"; fi; '
        'else echo "LOCK:held"; fi; '
        'for f in $(ls -1t "$HOME"/sum-*.txt 2>/dev/null); do '
        '  if ! grep -Eq "^(END|STOPPED)([[:space:]]|$)" "$f" 2>/dev/null; then '
        '    echo "SUM_FILE:$f"; '
        '    head -n 5 "$f" 2>/dev/null | sed "s/^/SUM_LINE:/"; '
        "    break; "
        "  fi; "
        "done; "
        'echo "DF_BEGIN"; df -Ph / 2>/dev/null; echo "DF_END"; '
        f"QDIR={queue_expr}; "
        'if [ -f "$QDIR/server_queue.py" ]; then '
        '  if command -v timeout >/dev/null 2>&1; then '
        '    QOUT=$(timeout 3 python3 "$QDIR/server_queue.py" --root "$QDIR" list --json '
        "2>/dev/null | tr -d '\\r\\n'); "
        "  else "
        '    QOUT=$(python3 "$QDIR/server_queue.py" --root "$QDIR" list --json '
        "2>/dev/null | tr -d '\\r\\n'); "
        "  fi; "
        '  if [ -n "$QOUT" ]; then echo "QUEUE:$QOUT"; else echo "QUEUE_ERROR"; fi; '
        'else echo "QUEUE_NOT_INSTALLED"; fi'
    )


def _extract_run_info(sum_file: str | None, sum_lines: list[str]) -> tuple[str | None, str | None]:
    run_name: str | None = None
    if sum_file:
        filename = Path(sum_file).name
        match = _SUM_FILENAME_RE.match(filename)
        if match:
            run_name = match.group(1)

    short_commit: str | None = None
    for line in sum_lines:
        match = _QUEUED_COMMIT_RE.match(line.strip())
        if match:
            short_commit = match.group(1)[:8]
            break

    return (run_name, short_commit)


def _parse_queue_json(raw_json: str) -> QueueStatus:
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return QueueStatus(state="unknown")
    if not isinstance(payload, dict):
        return QueueStatus(state="unknown")
    runs = payload.get("runs")
    if not isinstance(runs, list):
        return QueueStatus(state="unknown")

    worker_alive = payload.get("worker_alive")
    alive_flag = worker_alive if isinstance(worker_alive, bool) else None

    running_run: dict[str, Any] | None = None
    waiting_count = 0
    for item in runs:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        if status == "running" and running_run is None:
            running_run = item
        elif status == "waiting":
            waiting_count += 1

    if running_run is not None:
        raw_commit = running_run.get("commit")
        short_commit = raw_commit[:8] if isinstance(raw_commit, str) and raw_commit else None
        raw_done = running_run.get("done")
        raw_total = running_run.get("total")
        return QueueStatus(
            state="running",
            running_id=str(running_run["id"]) if running_run.get("id") else None,
            running_label=str(running_run["label"]) if running_run.get("label") else None,
            running_owner=str(running_run["owner"]) if running_run.get("owner") else None,
            running_commit=short_commit,
            running_done=raw_done if isinstance(raw_done, int) else 0,
            running_total=raw_total if isinstance(raw_total, int) else None,
            waiting_count=waiting_count,
            worker_alive=alive_flag,
        )
    if waiting_count > 0:
        return QueueStatus(state="waiting", waiting_count=waiting_count, worker_alive=alive_flag)
    return QueueStatus(state="empty", waiting_count=0, worker_alive=alive_flag)


def parse_server_probe_with_queue(output: str) -> tuple[TestLockStatus, DiskStatus, QueueStatus]:
    """Parse stdout from the read-only SSH server probe, including the test queue."""
    lock_state = "unknown"
    sum_file: str | None = None
    sum_lines: list[str] = []
    df_lines: list[str] = []
    in_df = False
    queue_status = QueueStatus(state="unknown")

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line == "DF_BEGIN":
            in_df = True
            continue
        if line == "DF_END":
            in_df = False
            continue
        if in_df:
            if line:
                df_lines.append(line)
            continue
        if line.startswith("LOCK:"):
            candidate = line.removeprefix("LOCK:").strip()
            if candidate in {"free", "held"}:
                lock_state = candidate
        elif line.startswith("SUM_FILE:"):
            sum_file = line.removeprefix("SUM_FILE:").strip() or None
        elif line.startswith("SUM_LINE:"):
            sum_lines.append(raw_line.split("SUM_LINE:", 1)[1])
        elif line == "QUEUE_NOT_INSTALLED":
            queue_status = QueueStatus(state="not_installed")
        elif line == "QUEUE_ERROR":
            queue_status = QueueStatus(state="unknown")
        elif line.startswith("QUEUE:"):
            queue_status = _parse_queue_json(raw_line.split("QUEUE:", 1)[1].strip())

    if lock_state == "held":
        if queue_status.state == "running" and (
            queue_status.running_label or queue_status.running_id
        ):
            held_by = queue_status.running_label or queue_status.running_id
            commit = queue_status.running_commit
        else:
            held_by, commit = _extract_run_info(sum_file, sum_lines)
    else:
        held_by, commit = (None, None)

    disk = _parse_df_lines(df_lines)
    return TestLockStatus(state=lock_state, held_by=held_by, commit=commit), disk, queue_status


def parse_server_probe_output(output: str) -> tuple[TestLockStatus, DiskStatus]:
    """Parse stdout from the read-only SSH server probe (lock and disk only)."""
    lock, disk, _queue = parse_server_probe_with_queue(output)
    return lock, disk


def _parse_df_lines(df_lines: list[str]) -> DiskStatus:
    for line in df_lines:
        if line.lower().startswith("filesystem"):
            continue
        parts = line.split()
        if len(parts) >= 5:
            return DiskStatus(total=parts[1], available=parts[3], used_percent=parts[4])
    return DiskStatus(available=None, used_percent=None, total=None)


def _fetch_server_probe(
    runner: Runner, settings: Settings
) -> tuple[TestLockStatus, DiskStatus, QueueStatus]:
    remote_cmd = build_server_probe_command(settings.test_lock_path, settings.test_queue_path)
    result = run_ssh(
        runner,
        settings.ssh_target,
        remote_cmd,
        timeout=SSH_TIMEOUT_SECONDS,
        connect_timeout=SSH_CONNECT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return (
            TestLockStatus(state="unknown"),
            DiskStatus(available=None, used_percent=None),
            QueueStatus(state="unknown"),
        )
    return parse_server_probe_with_queue(result.stdout)


def plan_status_steps(settings: Settings) -> list[str]:
    """Return the read-only steps that ``status`` would execute (for ``--dry-run``)."""
    script = (settings.mayos_path / "deploy/deploy_server.sh").as_posix()
    return [
        f"HTTP GET {settings.prod_api_url}/readyz (production server commit)",
        f"HTTP GET {settings.prod_web_url}/app/build.json (production web commit)",
        f"HTTP GET {settings.staging_api_url}/readyz (staging server commit)",
        f"HTTP GET {settings.staging_web_url}/app/build.json (staging web commit)",
        f"Run bash {script} staging status (staging state and switch-off time)",
        (
            f"SSH {settings.ssh_target}: check test lock ({settings.test_lock_path}), "
            f"test queue ({settings.test_queue_path}), newest active ~/sum-*.txt label, "
            "and free disk space"
        ),
        f"Read staging review state from {state_file_path(settings.stage_state_dir)}",
        f"Read ship operation state from {ship_state_path(settings.stage_state_dir)}",
        f"Read last entry from {settings.release_log_path}",
    ]


def collect_status(settings: Settings, runner: Runner) -> StatusReport:
    """Gather all status checks concurrently within the 15-second budget."""
    with ThreadPoolExecutor(max_workers=6) as pool:
        prod_server_fut = pool.submit(fetch_commit, runner, f"{settings.prod_api_url}/readyz")
        prod_web_fut = pool.submit(fetch_commit, runner, f"{settings.prod_web_url}/app/build.json")
        stg_server_fut = pool.submit(fetch_commit, runner, f"{settings.staging_api_url}/readyz")
        stg_web_fut = pool.submit(
            fetch_commit, runner, f"{settings.staging_web_url}/app/build.json"
        )
        stg_status_fut = pool.submit(_fetch_staging_status, runner, settings)
        ssh_fut = pool.submit(_fetch_server_probe, runner, settings)

        prod_server = prod_server_fut.result()
        prod_web = prod_web_fut.result()
        stg_server = stg_server_fut.result()
        stg_web = stg_web_fut.result()
        staging_state, staging_switches_off = stg_status_fut.result()
        test_lock, disk, test_queue = ssh_fut.result()

    stage_review = _read_stage_review(
        settings,
        runner,
        prod_server=prod_server,
        prod_web=prod_web,
        staging_state=staging_state,
    )
    release_in_progress = _read_ship_operation(settings)

    last_release: ReleaseEntry | None = None
    last_release_error: str | None = None
    try:
        last_release = read_last_entry(settings.release_log_path)
    except ReleaseLogError as exc:
        last_release_error = str(exc)

    return StatusReport(
        production=EnvironmentStatus(
            server_commit=prod_server,
            web_commit=prod_web,
            match=commits_match(prod_server, prod_web),
        ),
        staging=StagingStatus(
            state=staging_state,
            server_commit=stg_server,
            web_commit=stg_web,
            match=commits_match(stg_server, stg_web),
            switches_off=staging_switches_off,
        ),
        test_lock=test_lock,
        disk=disk,
        last_release=last_release,
        last_release_error=last_release_error,
        test_queue=test_queue,
        stage_review=stage_review,
        release_in_progress=release_in_progress,
    )
