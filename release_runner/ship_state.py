"""Local state, preview record, and locks for ``release-runner ship`` and ``rollback``."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from release_runner.stage_state import (
    STAGE_LOCK_FILE,
    StageLock,
    StageLockError,
    StageStateError,
)

SHIP_STATE_FILE = "ship.json"
SHIP_PREVIEW_FILE = "ship-preview.json"
SHIP_LOCK_FILE = "ship.lock"
REHEARSAL_LOG_FILE = "rehearsals.jsonl"
SHIP_STATE_VERSION = 1

VALID_OPERATIONS = frozenset({"ship", "rollback", "rehearsal"})
VALID_PHASES = frozenset(
    {
        "starting_server",
        "server",
        "web",
        "watching",
        "rolling_back_server",
        "rolling_back_web",
        "done",
    }
)


class ShipStateError(ValueError):
    """Raised when ``ship.json`` or ``ship-preview.json`` is unreadable or malformed."""


class ShipLockError(Exception):
    """Raised when another ship, rollback, or stage command holds a required lock."""


def ship_state_path(state_dir: Path) -> Path:
    """Return the path to ``ship.json``."""
    return state_dir / SHIP_STATE_FILE


def ship_preview_path(state_dir: Path) -> Path:
    """Return the path to ``ship-preview.json``."""
    return state_dir / SHIP_PREVIEW_FILE


def ship_lock_path(state_dir: Path) -> Path:
    """Return the path to ``ship.lock``."""
    return state_dir / SHIP_LOCK_FILE


def rehearsal_log_path(release_log_path: Path) -> Path:
    """Return the path to ``rehearsals.jsonl`` next to the release log."""
    return release_log_path.parent / REHEARSAL_LOG_FILE


def _require_str(data: Mapping[str, Any], key: str, context: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ShipStateError(f"Malformed {context}: '{key}' must be a non-empty string.")
    return val.strip()


def _optional_str(data: Mapping[str, Any], key: str, context: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ShipStateError(f"Malformed {context}: '{key}' must be a string or null.")
    return val


def _require_int(data: Mapping[str, Any], key: str, context: str) -> int:
    val = data.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ShipStateError(f"Malformed {context}: '{key}' must be an integer.")
    return val


def _atomic_write_json(target: Path, payload: Mapping[str, Any], *, prefix: str) -> None:
    serialized = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
    tmp_path: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
            newline="\n",
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except OSError as exc:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        raise ShipStateError(f"Could not save {target}: {exc}") from exc


@dataclass(frozen=True)
class ShipPreview:
    """Saved preview snapshot written by ``release-runner ship <commit>``."""

    commit: str
    prod_server_commit: str
    prod_web_commit: str
    old_schema: int
    new_schema: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "prod_server_commit": self.prod_server_commit,
            "prod_web_commit": self.prod_web_commit,
            "old_schema": self.old_schema,
            "new_schema": self.new_schema,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShipPreview:
        ctx = "ship-preview.json"
        return cls(
            commit=_require_str(data, "commit", ctx),
            prod_server_commit=_require_str(data, "prod_server_commit", ctx),
            prod_web_commit=_require_str(data, "prod_web_commit", ctx),
            old_schema=_require_int(data, "old_schema", ctx),
            new_schema=_require_int(data, "new_schema", ctx),
            created_at=_require_str(data, "created_at", ctx),
        )


@dataclass(frozen=True)
class ShipState:
    """One unfinished or finished ship, rollback, or rehearsal operation in ``ship.json``."""

    operation: str
    commit: str
    phase: str
    started_at: str
    previous_server_commit: str
    previous_web_commit: str
    old_schema: int
    new_schema: int
    version: int = SHIP_STATE_VERSION
    target_web_commit: str | None = None
    script_commit: str | None = None
    approval_text: str | None = None
    approval_time: str | None = None
    reason: str | None = None
    tickets: tuple[str, ...] = ()
    job_id: str | None = None
    rollback_job_id: str | None = None
    failure: str | None = None
    web_failed_logged: bool = False
    known_job_ids: tuple[str, ...] = ()
    fail_mode: str | None = None
    logic_override: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "operation": self.operation,
            "commit": self.commit,
            "phase": self.phase,
            "started_at": self.started_at,
            "previous_server_commit": self.previous_server_commit,
            "previous_web_commit": self.previous_web_commit,
            "old_schema": self.old_schema,
            "new_schema": self.new_schema,
            "target_web_commit": self.target_web_commit,
            "script_commit": self.script_commit,
            "approval_text": self.approval_text,
            "approval_time": self.approval_time,
            "reason": self.reason,
            "tickets": list(self.tickets),
            "job_id": self.job_id,
            "rollback_job_id": self.rollback_job_id,
            "failure": self.failure,
            "web_failed_logged": self.web_failed_logged,
            "known_job_ids": list(self.known_job_ids),
            "fail_mode": self.fail_mode,
            "logic_override": self.logic_override,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShipState:
        ctx = "ship.json"
        version = data.get("version")
        if version != SHIP_STATE_VERSION or isinstance(version, bool):
            raise ShipStateError(
                f"Malformed {ctx}: expected version {SHIP_STATE_VERSION}, got {version!r}."
            )
        operation = _require_str(data, "operation", ctx)
        if operation not in VALID_OPERATIONS:
            raise ShipStateError(f"Malformed {ctx}: invalid operation {operation!r}.")
        phase = _require_str(data, "phase", ctx)
        if phase not in VALID_PHASES:
            raise ShipStateError(f"Malformed {ctx}: invalid phase {phase!r}.")

        raw_tickets = data.get("tickets", [])
        if not isinstance(raw_tickets, list) or not all(isinstance(t, str) for t in raw_tickets):
            raise ShipStateError(f"Malformed {ctx}: 'tickets' must be a list of strings.")

        web_failed_logged = data.get("web_failed_logged", False)
        if not isinstance(web_failed_logged, bool):
            raise ShipStateError(f"Malformed {ctx}: 'web_failed_logged' must be a boolean.")

        raw_known = data.get("known_job_ids", [])
        if not isinstance(raw_known, list) or not all(isinstance(j, str) for j in raw_known):
            raise ShipStateError(f"Malformed {ctx}: 'known_job_ids' must be a list of strings.")

        fail_mode = _optional_str(data, "fail_mode", ctx)
        if fail_mode is not None and fail_mode not in {"web", "health"}:
            raise ShipStateError(f"Malformed {ctx}: invalid fail_mode {fail_mode!r}.")

        return cls(
            version=SHIP_STATE_VERSION,
            operation=operation,
            commit=_require_str(data, "commit", ctx),
            phase=phase,
            started_at=_require_str(data, "started_at", ctx),
            previous_server_commit=_require_str(data, "previous_server_commit", ctx),
            previous_web_commit=_require_str(data, "previous_web_commit", ctx),
            old_schema=_require_int(data, "old_schema", ctx),
            new_schema=_require_int(data, "new_schema", ctx),
            target_web_commit=_optional_str(data, "target_web_commit", ctx),
            script_commit=_optional_str(data, "script_commit", ctx),
            approval_text=_optional_str(data, "approval_text", ctx),
            approval_time=_optional_str(data, "approval_time", ctx),
            reason=_optional_str(data, "reason", ctx),
            tickets=tuple(raw_tickets),
            job_id=_optional_str(data, "job_id", ctx),
            rollback_job_id=_optional_str(data, "rollback_job_id", ctx),
            failure=_optional_str(data, "failure", ctx),
            web_failed_logged=web_failed_logged,
            known_job_ids=tuple(raw_known),
            fail_mode=fail_mode,
            logic_override=_optional_str(data, "logic_override", ctx),
        )


def load_ship_state(state_dir: Path) -> ShipState | None:
    """Load and validate ``ship.json``, returning ``None`` when absent."""
    path = ship_state_path(state_dir)
    if not path.exists():
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ShipStateError(f"Could not read ship state file {path}: {exc}") from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ShipStateError(f"Malformed JSON in ship state file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ShipStateError(f"Malformed ship state file {path}: root must be a JSON object.")
    return ShipState.from_dict(payload)


def save_ship_state(state_dir: Path, state: ShipState) -> None:
    """Atomically write ``ship.json``."""
    _atomic_write_json(ship_state_path(state_dir), state.to_dict(), prefix=".ship-")


def load_ship_preview(state_dir: Path) -> ShipPreview | None:
    """Load and validate ``ship-preview.json``, returning ``None`` when absent."""
    path = ship_preview_path(state_dir)
    if not path.exists():
        return None
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ShipStateError(f"Could not read ship preview file {path}: {exc}") from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ShipStateError(f"Malformed JSON in ship preview file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ShipStateError(f"Malformed ship preview file {path}: root must be a JSON object.")
    return ShipPreview.from_dict(payload)


def save_ship_preview(state_dir: Path, preview: ShipPreview) -> None:
    """Atomically write ``ship-preview.json``."""
    _atomic_write_json(ship_preview_path(state_dir), preview.to_dict(), prefix=".ship-preview-")


def delete_ship_preview(state_dir: Path) -> None:
    """Delete ``ship-preview.json`` if it exists."""
    with contextlib.suppress(OSError):
        ship_preview_path(state_dir).unlink(missing_ok=True)


class ShipLocks:
    """Acquire ``ship.lock`` and then ``staging.lock`` for the full command."""

    def __init__(self, state_dir: Path) -> None:
        self._ship_lock = StageLock(
            state_dir,
            filename=SHIP_LOCK_FILE,
            busy_message="Another ship or rollback command is running.",
        )
        self._stage_lock = StageLock(
            state_dir,
            filename=STAGE_LOCK_FILE,
            busy_message="Another stage command is running.",
        )

    def acquire(self) -> None:
        try:
            self._ship_lock.acquire()
        except StageLockError as exc:
            raise ShipLockError(str(exc)) from exc
        except StageStateError as exc:
            raise ShipStateError(str(exc)) from exc

        try:
            self._stage_lock.acquire()
        except StageLockError as exc:
            self._ship_lock.release()
            raise ShipLockError(str(exc)) from exc
        except StageStateError as exc:
            self._ship_lock.release()
            raise ShipStateError(str(exc)) from exc

    def release(self) -> None:
        self._stage_lock.release()
        self._ship_lock.release()

    def __enter__(self) -> ShipLocks:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
