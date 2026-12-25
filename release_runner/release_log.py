"""Read and write the local JSON-lines release log."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ReleaseLogError(ValueError):
    """Raised when the release log contains malformed data."""


@dataclass(frozen=True)
class ReleaseEntry:
    """One recorded release in the local JSON-lines log."""

    commit: str
    tickets: tuple[str, ...] = ()
    approval_text: str | None = None
    approval_time: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    result: str = "unknown"
    rollback: bool = False
    previous_server_commit: str | None = None
    previous_web_commit: str | None = None
    server_commit: str | None = None
    web_commit: str | None = None
    reason: str | None = None
    logic_override: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "tickets": list(self.tickets),
            "approval_text": self.approval_text,
            "approval_time": self.approval_time,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "result": self.result,
            "rollback": self.rollback,
            "previous_server_commit": self.previous_server_commit,
            "previous_web_commit": self.previous_web_commit,
            "server_commit": self.server_commit,
            "web_commit": self.web_commit,
            "reason": self.reason,
            "logic_override": self.logic_override,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReleaseEntry:
        commit = data.get("commit")
        if not isinstance(commit, str) or not commit.strip():
            raise ReleaseLogError("Release log entry must include a non-empty 'commit'")

        raw_tickets = data.get("tickets", [])
        if not isinstance(raw_tickets, list) or not all(isinstance(t, str) for t in raw_tickets):
            raise ReleaseLogError("Release log field 'tickets' must be a list of strings")

        optional_strings: dict[str, str | None] = {}
        for field_name in (
            "approval_text",
            "approval_time",
            "started_at",
            "ended_at",
            "previous_server_commit",
            "previous_web_commit",
            "server_commit",
            "web_commit",
            "reason",
            "logic_override",
        ):
            val = data.get(field_name)
            if val is not None and not isinstance(val, str):
                raise ReleaseLogError(f"Release log field '{field_name}' must be a string or null")
            optional_strings[field_name] = val

        result = data.get("result", "unknown")
        if not isinstance(result, str) or not result.strip():
            raise ReleaseLogError("Release log field 'result' must be a non-empty string")

        rollback = data.get("rollback", False)
        if not isinstance(rollback, bool):
            raise ReleaseLogError("Release log field 'rollback' must be a boolean")

        return cls(
            commit=commit.strip(),
            tickets=tuple(raw_tickets),
            approval_text=optional_strings["approval_text"],
            approval_time=optional_strings["approval_time"],
            started_at=optional_strings["started_at"],
            ended_at=optional_strings["ended_at"],
            result=result.strip(),
            rollback=rollback,
            previous_server_commit=optional_strings["previous_server_commit"],
            previous_web_commit=optional_strings["previous_web_commit"],
            server_commit=optional_strings["server_commit"],
            web_commit=optional_strings["web_commit"],
            reason=optional_strings["reason"],
            logic_override=optional_strings["logic_override"],
        )


def append_entry(path: Path, entry: ReleaseEntry) -> None:
    """Append one release entry as a single JSON line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry.to_dict(), ensure_ascii=True, separators=(",", ":"))
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line + "\n")


def read_entries(path: Path) -> list[ReleaseEntry]:
    """Read all entries from a JSON-lines release log."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ReleaseLogError(f"Could not read release log {path}: {exc}") from exc

    entries: list[ReleaseEntry] = []
    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ReleaseLogError(f"Invalid JSON on line {line_no} of {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ReleaseLogError(f"Line {line_no} of {path} must be a JSON object")
        entries.append(ReleaseEntry.from_dict(payload))
    return entries


def read_last_entry(path: Path) -> ReleaseEntry | None:
    """Return the last entry in the release log, or None if no entries exist."""
    entries = read_entries(path)
    return entries[-1] if entries else None
