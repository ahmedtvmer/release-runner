"""Local state, event log, and process lock for ``release-runner stage``."""

from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

from release_runner.commits import COMMIT_INPUT_RE

STAGE_STATE_FILE = "staging.json"
STAGE_LOG_FILE = "staging-log.jsonl"
STAGE_LOCK_FILE = "staging.lock"
STAGE_STATE_VERSION = 1

# Production already runs this version, but nobody ever recorded a staging review for it.
RELEASED_UNREVIEWED = "released_unreviewed"
VALID_CURRENT_STATES = frozenset(
    {"deploying", "waiting_for_check", "ok", "problem", "failed", RELEASED_UNREVIEWED}
)


class StageStateError(ValueError):
    """Raised when staging.json is malformed or a queue operation is invalid."""


class StageLockError(Exception):
    """Raised when another stage command already holds staging.lock."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format with a trailing ``Z``."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_str(data: Mapping[str, Any], key: str, context: str) -> str:
    val = data.get(key)
    if not isinstance(val, str) or not val.strip():
        raise StageStateError(f"Malformed {context}: '{key}' must be a non-empty string.")
    return val.strip()


def _optional_str(data: Mapping[str, Any], key: str, context: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise StageStateError(f"Malformed {context}: '{key}' must be a string or null.")
    return val


@dataclass(frozen=True)
class StageCurrent:
    """Current staging deployment and review record in ``staging.json``."""

    commit: str
    label: str
    state: str
    started_at: str | None = None
    deployed_at: str | None = None
    server_commit: str | None = None
    web_commit: str | None = None
    checklist: str | None = None
    reviewed_at: str | None = None
    note: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "label": self.label,
            "state": self.state,
            "started_at": self.started_at,
            "deployed_at": self.deployed_at,
            "server_commit": self.server_commit,
            "web_commit": self.web_commit,
            "checklist": self.checklist,
            "reviewed_at": self.reviewed_at,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageCurrent:
        commit = _require_str(data, "commit", "staging current entry")
        label = _require_str(data, "label", "staging current entry")
        state = _require_str(data, "state", "staging current entry")
        if state not in VALID_CURRENT_STATES:
            raise StageStateError(
                f"Malformed staging current entry: invalid state {state!r}."
            )
        return cls(
            commit=commit,
            label=label,
            state=state,
            started_at=_optional_str(data, "started_at", "staging current entry"),
            deployed_at=_optional_str(data, "deployed_at", "staging current entry"),
            server_commit=_optional_str(data, "server_commit", "staging current entry"),
            web_commit=_optional_str(data, "web_commit", "staging current entry"),
            checklist=_optional_str(data, "checklist", "staging current entry"),
            reviewed_at=_optional_str(data, "reviewed_at", "staging current entry"),
            note=_optional_str(data, "note", "staging current entry"),
        )


@dataclass(frozen=True)
class QueueEntry:
    """One commit waiting in the local staging queue."""

    commit: str
    label: str
    queued_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "label": self.label,
            "queued_at": self.queued_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> QueueEntry:
        return cls(
            commit=_require_str(data, "commit", "staging queue entry"),
            label=_require_str(data, "label", "staging queue entry"),
            queued_at=_require_str(data, "queued_at", "staging queue entry"),
        )


@dataclass(frozen=True)
class StageState:
    """Parsed contents of ``staging.json``."""

    version: int = STAGE_STATE_VERSION
    current: StageCurrent | None = None
    queue: tuple[QueueEntry, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "current": self.current.to_dict() if self.current is not None else None,
            "queue": [entry.to_dict() for entry in self.queue],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StageState:
        version = data.get("version")
        if version != STAGE_STATE_VERSION or isinstance(version, bool):
            raise StageStateError(
                f"Malformed staging state: expected version {STAGE_STATE_VERSION}, got {version!r}."
            )
        raw_current = data.get("current")
        if raw_current is None:
            current: StageCurrent | None = None
        elif isinstance(raw_current, Mapping):
            current = StageCurrent.from_dict(raw_current)
        else:
            raise StageStateError("Malformed staging state: 'current' must be an object or null.")

        raw_queue = data.get("queue")
        if not isinstance(raw_queue, list):
            raise StageStateError("Malformed staging state: 'queue' must be a list.")
        entries: list[QueueEntry] = []
        for item in raw_queue:
            if not isinstance(item, Mapping):
                raise StageStateError("Malformed staging state: queue items must be objects.")
            entries.append(QueueEntry.from_dict(item))

        return cls(version=STAGE_STATE_VERSION, current=current, queue=tuple(entries))


def state_file_path(state_dir: Path) -> Path:
    """Return the path to ``staging.json``."""
    return state_dir / STAGE_STATE_FILE


def log_file_path(state_dir: Path) -> Path:
    """Return the path to ``staging-log.jsonl``."""
    return state_dir / STAGE_LOG_FILE


def lock_file_path(state_dir: Path) -> Path:
    """Return the path to ``staging.lock``."""
    return state_dir / STAGE_LOCK_FILE


def load_stage_state(state_dir: Path) -> StageState:
    """Load and validate ``staging.json``.

    Returns an empty ``StageState`` when the file does not exist.
    Raises ``StageStateError`` if the file is unreadable or malformed.
    """
    path = state_file_path(state_dir)
    if not path.exists():
        return StageState()
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StageStateError(f"Could not read staging state file {path}: {exc}") from exc
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise StageStateError(f"Malformed JSON in staging state file {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise StageStateError(f"Malformed staging state file {path}: root must be a JSON object.")
    return StageState.from_dict(payload)


def save_stage_state(state_dir: Path, state: StageState) -> None:
    """Atomically write ``staging.json`` using a temp file in the same folder."""
    target = state_file_path(state_dir)
    serialized = json.dumps(state.to_dict(), indent=2, ensure_ascii=True) + "\n"
    tmp_path: Path | None = None
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_dir,
            prefix=".staging-",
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
        raise StageStateError(f"Could not save staging state file {target}: {exc}") from exc


def append_stage_log(
    state_dir: Path,
    *,
    event: str,
    commit: str,
    timestamp: str | None = None,
    **extra: Any,
) -> None:
    """Append one finished staging event to ``staging-log.jsonl``."""
    record: dict[str, Any] = {
        "time": timestamp or utc_now_iso(),
        "event": event,
        "commit": commit,
    }
    record.update(extra)
    line = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
    path = log_file_path(state_dir)
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(line + "\n")
    except OSError as exc:
        raise StageStateError(f"Could not write staging log {path}: {exc}") from exc


def read_stage_log(state_dir: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Read ``staging-log.jsonl``. Return its events, or ``None`` and an error detail."""
    path = log_file_path(state_dir)
    if not path.exists():
        return [], None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return None, f"could not read {path}: {exc}"

    events: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return None, f"malformed JSON on line {line_no} of {path}: {exc}"
        if not isinstance(payload, dict):
            return None, f"line {line_no} of {path} must be a JSON object"
        event_name = payload.get("event")
        commit_val = payload.get("commit")
        if not isinstance(event_name, str) or not event_name.strip():
            return None, f"line {line_no} of {path} is missing a valid 'event'"
        if not isinstance(commit_val, str) or not commit_val.strip():
            return None, f"line {line_no} of {path} is missing a valid 'commit'"
        events.append(payload)
    return events, None


def staging_off_next_step(commit: str) -> str:
    """Say what to do when staging switched off before ``commit`` was reviewed."""
    return (
        f"Staging is off, so {commit[:8]} cannot be opened there now. "
        f"To check it, switch staging on again with: release-runner stage {commit}. "
        "If you already checked it, record the result with: "
        "release-runner stage --reviewed ok (or --reviewed problem --note \"what went wrong\")."
    )


def enqueue_commit(
    state: StageState,
    *,
    commit: str,
    label: str,
    queued_at: str | None = None,
) -> tuple[StageState, bool]:
    """Add ``commit`` to the staging queue once, preserving existing order.

    Returns ``(updated_state, added)`` where ``added`` is ``False`` if the commit
    was already queued.
    """
    for existing in state.queue:
        if existing.commit == commit:
            return state, False
    entry = QueueEntry(commit=commit, label=label, queued_at=queued_at or utc_now_iso())
    new_state = StageState(
        version=state.version,
        current=state.current,
        queue=(*state.queue, entry),
    )
    return new_state, True


def remove_commits_from_queue(state: StageState, commits: Iterable[str]) -> StageState:
    """Return a copy of ``state`` with ``commits`` removed from the queue."""
    to_remove = set(commits)
    if not to_remove:
        return state
    remaining = tuple(entry for entry in state.queue if entry.commit not in to_remove)
    return StageState(version=state.version, current=state.current, queue=remaining)


def drop_queued_commit(state: StageState, commit_prefix: str) -> tuple[StageState, QueueEntry]:
    """Remove one queued commit matching a 7+ hex character prefix."""
    if not isinstance(commit_prefix, str) or not COMMIT_INPUT_RE.fullmatch(commit_prefix):
        raise StageStateError(
            f"Invalid commit prefix {commit_prefix!r}: must be 7 to 40 hexadecimal characters."
        )
    lowered = commit_prefix.lower()
    matches = [entry for entry in state.queue if entry.commit.lower().startswith(lowered)]
    if not matches:
        raise StageStateError(f"Commit {commit_prefix} is not in the staging queue.")
    if len(matches) > 1:
        names = ", ".join(entry.commit[:12] for entry in matches)
        raise StageStateError(
            f"Prefix {commit_prefix} matches multiple queued commits: {names}. "
            "Use a longer prefix."
        )
    target = matches[0]
    remaining = tuple(entry for entry in state.queue if entry.commit != target.commit)
    return StageState(version=state.version, current=state.current, queue=remaining), target


class StageLock:
    """Exclusive non-blocking OS file lock on a state directory lock file."""

    def __init__(
        self,
        state_dir: Path,
        *,
        filename: str = STAGE_LOCK_FILE,
        busy_message: str = "Another stage command is running.",
    ) -> None:
        self._path = state_dir / filename
        self._busy_message = busy_message
        self._handle: IO[bytes] | None = None

    def acquire(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            handle = self._path.open("a+b")
        except OSError as exc:
            label = "staging lock file" if self._path.name == STAGE_LOCK_FILE else "lock file"
            raise StageStateError(f"Could not open {label} {self._path}: {exc}") from exc
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            raise StageLockError(self._busy_message) from exc
        self._handle = handle

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            handle.close()

    def __enter__(self) -> StageLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()
