"""Read-only status checks for production, staging, server lock, disk, and release log."""

from __future__ import annotations

import json
import re
import shlex
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from release_runner.config import Settings
from release_runner.release_log import ReleaseEntry, ReleaseLogError, read_last_entry
from release_runner.runner import Runner, run_mayos_script, run_ssh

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
class StatusReport:
    """Full read-only status snapshot."""

    production: EnvironmentStatus
    staging: StagingStatus
    test_lock: TestLockStatus
    disk: DiskStatus
    last_release: ReleaseEntry | None
    last_release_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "production": self.production.to_dict(),
            "staging": self.staging.to_dict(),
            "test_lock": self.test_lock.to_dict(),
            "disk": self.disk.to_dict(),
            "last_release": self.last_release.to_dict() if self.last_release else None,
            "last_release_error": self.last_release_error,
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
            f"Server test lock: {_format_lock(self.test_lock)}",
            f"Server disk free: {_format_disk(self.disk)}",
            f"Last release:     {_format_last_release(self.last_release, self.last_release_error)}",
        ]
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


def _format_lock(lock: TestLockStatus) -> str:
    if lock.state == "held" and lock.held_by:
        if lock.commit:
            return f"held (by {lock.held_by} {lock.commit})"
        return f"held (by {lock.held_by})"
    return lock.state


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


def _fetch_commit(runner: Runner, url: str) -> str | None:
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


def _quote_remote_path(remote_path: str) -> str:
    if remote_path == "~":
        return '"$HOME"'
    if remote_path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(remote_path[2:])
    return shlex.quote(remote_path)


def build_server_probe_command(test_lock_path: str) -> str:
    """Build a single read-only remote command for lock, active sum label, and disk space."""
    lock_expr = _quote_remote_path(test_lock_path)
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
        'echo "DF_BEGIN"; df -Ph / 2>/dev/null; echo "DF_END"'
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


def parse_server_probe_output(output: str) -> tuple[TestLockStatus, DiskStatus]:
    """Parse stdout from the read-only SSH server probe."""
    lock_state = "unknown"
    sum_file: str | None = None
    sum_lines: list[str] = []
    df_lines: list[str] = []
    in_df = False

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

    held_by, commit = (
        _extract_run_info(sum_file, sum_lines) if lock_state == "held" else (None, None)
    )
    disk = _parse_df_lines(df_lines)
    return TestLockStatus(state=lock_state, held_by=held_by, commit=commit), disk


def _parse_df_lines(df_lines: list[str]) -> DiskStatus:
    for line in df_lines:
        if line.lower().startswith("filesystem"):
            continue
        parts = line.split()
        if len(parts) >= 5:
            return DiskStatus(total=parts[1], available=parts[3], used_percent=parts[4])
    return DiskStatus(available=None, used_percent=None, total=None)


def _fetch_server_probe(runner: Runner, settings: Settings) -> tuple[TestLockStatus, DiskStatus]:
    remote_cmd = build_server_probe_command(settings.test_lock_path)
    result = run_ssh(
        runner,
        settings.ssh_target,
        remote_cmd,
        timeout=SSH_TIMEOUT_SECONDS,
        connect_timeout=SSH_CONNECT_TIMEOUT_SECONDS,
    )
    if not result.ok:
        return TestLockStatus(state="unknown"), DiskStatus(available=None, used_percent=None)
    return parse_server_probe_output(result.stdout)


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
            "newest active ~/sum-*.txt label, and free disk space"
        ),
        f"Read last entry from {settings.release_log_path}",
    ]


def collect_status(settings: Settings, runner: Runner) -> StatusReport:
    """Gather all status checks concurrently within the 15-second budget."""
    with ThreadPoolExecutor(max_workers=6) as pool:
        prod_server_fut = pool.submit(_fetch_commit, runner, f"{settings.prod_api_url}/readyz")
        prod_web_fut = pool.submit(_fetch_commit, runner, f"{settings.prod_web_url}/app/build.json")
        stg_server_fut = pool.submit(_fetch_commit, runner, f"{settings.staging_api_url}/readyz")
        stg_web_fut = pool.submit(
            _fetch_commit, runner, f"{settings.staging_web_url}/app/build.json"
        )
        stg_status_fut = pool.submit(_fetch_staging_status, runner, settings)
        ssh_fut = pool.submit(_fetch_server_probe, runner, settings)

        prod_server = prod_server_fut.result()
        prod_web = prod_web_fut.result()
        stg_server = stg_server_fut.result()
        stg_web = stg_web_fut.result()
        staging_state, staging_switches_off = stg_status_fut.result()
        test_lock, disk = ssh_fut.result()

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
    )
