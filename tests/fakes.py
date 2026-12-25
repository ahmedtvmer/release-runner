"""Test doubles for the outside command runner."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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


LOGIC_TEST = "tests/test_player_check.py"


def logic_run(commit: str, **changes: Any) -> dict[str, Any]:
    """Build the server queue's view of one finished, passed logic check."""
    run: dict[str, Any] = {
        "id": "20261225-100000-logic-1a2b",
        "commit": commit,
        "kind": "python",
        "full": False,
        "tests": [LOGIC_TEST],
        "status": "finished",
        "result": "passed",
        "reason": None,
        "finished_at": "2026-12-25T10:05:00Z",
        "failures": [],
        "notes": [{"test": f"{LOGIC_TEST}::test_summary", "text": "20 passed, 2 skipped"}],
        "transcripts": [],
    }
    run.update(changes)
    return run


def is_queue_list(argv: tuple[str, ...]) -> bool:
    return argv[0] == "ssh" and "server_queue.py" in argv[-1] and argv[-1].endswith("list --json")


def queue_list_result(argv: tuple[str, ...], runs: Sequence[dict[str, Any]]) -> CommandResult:
    return CommandResult(argv=argv, returncode=0, stdout=json.dumps({"runs": list(runs)}))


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
