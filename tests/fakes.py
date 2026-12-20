"""Test doubles for the outside command runner."""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from release_runner.runner import CommandResult, HttpResult


@dataclass(frozen=True)
class RecordedCommand:
    argv: tuple[str, ...]
    cwd: Path | None
    timeout: float


@dataclass(frozen=True)
class RecordedHttp:
    url: str
    timeout: float


class FakeRunner:
    """Thread-safe fake implementing ``Runner`` for unit tests."""

    def __init__(
        self,
        *,
        http_responses: dict[str, HttpResult] | None = None,
        command_handler: Callable[[tuple[str, ...], Path | None, float], CommandResult]
        | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self.http_responses = dict(http_responses or {})
        self.command_handler = command_handler
        self.commands: list[RecordedCommand] = []
        self.http_calls: list[RecordedHttp] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        timeout: float = 15.0,
    ) -> CommandResult:
        cmd = tuple(str(part) for part in argv)
        with self._lock:
            self.commands.append(RecordedCommand(argv=cmd, cwd=cwd, timeout=timeout))
        if self.command_handler is not None:
            return self.command_handler(cmd, cwd, timeout)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="")

    def http_get(self, url: str, *, timeout: float = 5.0) -> HttpResult:
        with self._lock:
            self.http_calls.append(RecordedHttp(url=url, timeout=timeout))
        if url in self.http_responses:
            return self.http_responses[url]
        return HttpResult(url=url, status=None, body="", error="not stubbed")
