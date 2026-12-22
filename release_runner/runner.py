"""Single gateway for all outside commands and HTTP requests.

All subprocess calls use ``shell=False``, enforce timeouts, and never print
environment values. Tests replace the runner with a fake implementing ``Runner``.
"""

from __future__ import annotations

import shlex
import subprocess
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class CommandResult:
    """Outcome of running an external command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


@dataclass(frozen=True)
class HttpResult:
    """Outcome of an HTTP GET request."""

    url: str
    status: int | None
    body: str = ""
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None and self.status is not None and 200 <= self.status < 300


class Runner(Protocol):
    """Interface for running external commands and HTTP requests."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float = 15.0,
    ) -> CommandResult: ...

    def http_get(self, url: str, *, timeout: float = 5.0) -> HttpResult: ...


def _to_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


class SubprocessRunner:
    """Real runner backed by ``subprocess.run`` and ``urllib.request``."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float = 15.0,
    ) -> CommandResult:
        cmd = tuple(str(part) for part in argv)
        try:
            completed = subprocess.run(
                list(cmd),
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                shell=False,
            )
            return CommandResult(
                argv=cmd,
                returncode=completed.returncode,
                stdout=completed.stdout,
                stderr=completed.stderr,
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                argv=cmd,
                returncode=124,
                stdout=_to_text(exc.stdout),
                stderr=_to_text(exc.stderr) or f"Command timed out after {timeout:.1f}s",
                timed_out=True,
            )
        except OSError as exc:
            return CommandResult(
                argv=cmd,
                returncode=127,
                stdout="",
                stderr=str(exc),
            )

    def http_get(self, url: str, *, timeout: float = 5.0) -> HttpResult:
        request = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "release-runner/0.1",
            },
            method="GET",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return HttpResult(
                    url=url,
                    status=response.status,
                    body=raw.decode("utf-8", errors="replace"),
                )
        except urllib.error.HTTPError as exc:
            return HttpResult(
                url=url,
                status=exc.code,
                body="",
                error=f"HTTP {exc.code}",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return HttpResult(
                url=url,
                status=None,
                body="",
                error=str(exc),
            )


def run_gh(
    runner: Runner,
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = 15.0,
    gh_command: str = "gh",
) -> CommandResult:
    """Run a GitHub CLI command."""
    return runner.run([gh_command, *args], cwd=cwd, timeout=timeout)


def run_git(
    runner: Runner,
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout: float = 15.0,
) -> CommandResult:
    """Run a git command."""
    return runner.run(["git", *args], cwd=cwd, timeout=timeout)


def quote_remote_path(remote_path: str) -> str:
    """Shell-quote a remote path, allowing a leading '~' to expand to $HOME."""
    if remote_path == "~":
        return '"$HOME"'
    if remote_path.startswith("~/"):
        return '"$HOME"/' + shlex.quote(remote_path[2:])
    return shlex.quote(remote_path)


def format_scp_remote_path(remote_path: str) -> str:
    """Format a remote path for scp (strip leading '~/' for SFTP mode)."""
    if remote_path == "~":
        return "."
    if remote_path.startswith("~/"):
        return remote_path[2:]
    return remote_path


def run_ssh(
    runner: Runner,
    target: str,
    remote_command: str,
    *,
    timeout: float = 10.0,
    connect_timeout: int = 5,
) -> CommandResult:
    """Run a non-interactive SSH command on the remote server."""
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        target,
        remote_command,
    ]
    return runner.run(argv, timeout=timeout)


def run_scp(
    runner: Runner,
    local_path: Path,
    target: str,
    remote_path: str,
    *,
    timeout: float = 60.0,
    connect_timeout: int = 5,
) -> CommandResult:
    """Copy a local file to the remote server over non-interactive scp."""
    scp_remote = format_scp_remote_path(remote_path)
    argv = [
        "scp",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        str(local_path),
        f"{target}:{scp_remote}",
    ]
    return runner.run(argv, timeout=timeout)


def run_mayos_script(
    runner: Runner,
    mayos_path: Path,
    script_rel_path: str,
    args: Sequence[str] = (),
    *,
    timeout: float = 15.0,
) -> CommandResult:
    """Run one of MAYOS's existing shell scripts without copying its logic."""
    script_path = (mayos_path / script_rel_path).as_posix()
    return runner.run(["bash", script_path, *args], cwd=mayos_path, timeout=timeout)
