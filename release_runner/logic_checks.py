"""Logic check: MAYOS must have answered made-up Players correctly on the exact commit.

MAYOS owns the conversations and the rules (one test file that plays them). This module
only finds the server queue run of that file for a commit and explains its result.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from release_runner.config import Settings
from release_runner.runner import Runner
from release_runner.stage_state import append_stage_log, read_stage_log
from release_runner.test_queue import TestQueueError, fetch_queue_list

LOGIC_CHECK_EVENT = "logic_check"
LOGIC_OVERRIDE_EVENT = "logic_check_override"
OVERRIDE_FLAG = "--skip-logic-check"
MAX_OVERRIDE_LENGTH = 500


class LogicCheckError(ValueError):
    """Raised when the owner's override text is not usable."""


@dataclass(frozen=True)
class LogicCheckOutcome:
    """Result of the logic check for one commit."""

    passed: bool
    run_id: str | None = None
    summary: str | None = None
    failure: str | None = None
    warnings: tuple[str, ...] = ()
    override: str | None = None
    already_recorded: bool = False

    @property
    def allowed(self) -> bool:
        return self.passed or self.override is not None

    @property
    def notes(self) -> tuple[str, ...]:
        if self.passed:
            return (f"Logic check: passed (run {self.run_id}): {self.summary}",)
        if self.override is not None:
            return (
                f"Logic check: NOT passed; the owner chose to continue: {self.override}",
                f"Logic check result that was skipped: {self.failure}",
            )
        return ()


def validate_override(text: str | None) -> str | None:
    """Return the owner's cleaned words, or ``None`` when no override was given."""
    if text is None:
        return None
    cleaned = text.strip()
    if not cleaned:
        raise LogicCheckError(f"{OVERRIDE_FLAG} needs the owner's own words; it must not be blank.")
    if len(cleaned) > MAX_OVERRIDE_LENGTH:
        raise LogicCheckError(
            f"{OVERRIDE_FLAG} must be at most {MAX_OVERRIDE_LENGTH} characters."
        )
    return cleaned


def _mentions(item: object, test_file: str) -> bool:
    return isinstance(item, Mapping) and str(item.get("test") or "").split("::")[0] == test_file


def _texts(run: Mapping[str, Any], key: str, test_file: str) -> list[str]:
    raw = run.get(key)
    if not isinstance(raw, list):
        return []
    return [str(item.get("text") or "") for item in raw if _mentions(item, test_file)]


def _covers(run: Mapping[str, Any], sha: str, test_file: str) -> bool:
    tests = run.get("tests")
    return (
        str(run.get("commit") or "").lower() == sha.lower()
        and run.get("kind") == "python"
        and run.get("status") == "finished"
        and (run.get("full") is True or (isinstance(tests, list) and test_file in tests))
    )


def _failed_lines(run: Mapping[str, Any], test_file: str) -> list[str]:
    raw = run.get("failures")
    if not isinstance(raw, list):
        return []
    return [str(line) for line in raw if f" {test_file}" in str(line)]


def _describe_failure(run: Mapping[str, Any], run_id: str, test_file: str) -> str:
    lines = [f"Logic check: MAYOS did not behave correctly (run {run_id})."]
    conversations = _texts(run, "transcripts", test_file)
    for text in conversations or _failed_lines(run, test_file):
        lines.extend(f"      {line}" for line in text.splitlines())
        lines.append("")
    lines.append(f"    Every failure: release-runner test show {run_id}")
    return "\n".join(lines)


def _evaluate_runs(
    runs: Sequence[Mapping[str, Any]],
    sha: str,
    test_file: str,
) -> tuple[LogicCheckOutcome | None, str | None]:
    """Return the newest run that settles the question, or why the newest one does not."""
    unclear: str | None = None
    covering = [run for run in runs if _covers(run, sha, test_file)]
    covering.sort(key=lambda run: str(run.get("finished_at") or ""), reverse=True)
    for run in covering:
        run_id = str(run.get("id") or "unknown")
        if _failed_lines(run, test_file):
            failure = _describe_failure(run, run_id, test_file)
            return LogicCheckOutcome(passed=False, run_id=run_id, failure=failure), None
        summaries = [text for text in _texts(run, "notes", test_file) if text]
        if run.get("result") == "passed" and summaries:
            return LogicCheckOutcome(passed=True, run_id=run_id, summary=summaries[-1]), None
        if unclear is None:
            detail = (
                "it never said which conversations it checked"
                if run.get("result") == "passed"
                else str(run.get("reason") or run.get("result") or "no reason given")
            )
            unclear = f"run {run_id} does not count ({detail})"
    return None, unclear


def _recorded_pass(settings: Settings, sha: str, test_file: str) -> LogicCheckOutcome | None:
    """Find an earlier pass in the staging log; the server lists only its newest runs."""
    events, _error = read_stage_log(settings.stage_state_dir)
    for event in reversed(events or []):
        if (
            event.get("event") == LOGIC_CHECK_EVENT
            and str(event["commit"]).strip().lower() == sha.lower()
            and event.get("test_file") == test_file
        ):
            return LogicCheckOutcome(
                passed=True,
                run_id=str(event.get("run_id") or "unknown"),
                summary=str(event.get("summary") or "no summary"),
                already_recorded=True,
            )
    return None


def check_logic(
    settings: Settings,
    runner: Runner,
    sha: str,
    *,
    override: str | None = None,
) -> LogicCheckOutcome:
    """Require a passed logic check on exactly ``sha``, unless the owner overrides it."""
    test_file = settings.logic_check_test
    warnings: list[str] = []
    runs: list[Mapping[str, Any]] = []
    try:
        payload = fetch_queue_list(settings, runner)
    except TestQueueError as exc:
        warnings.append(f"Could not read the server test queue for the logic check ({exc}).")
    else:
        raw_runs = payload.get("runs") if payload is not None else []
        if isinstance(raw_runs, list):
            runs = [run for run in raw_runs if isinstance(run, Mapping)]
        else:
            warnings.append("Server test queue returned an unexpected format.")

    outcome, unclear = _evaluate_runs(runs, sha, test_file)
    if outcome is None:
        outcome = _recorded_pass(settings, sha, test_file)
    if outcome is None:
        why = f"; {unclear}" if unclear else ""
        outcome = LogicCheckOutcome(
            passed=False,
            failure=(
                f"Logic check: no passed run on this commit{why}. "
                f"Run it with: release-runner test run {sha[:8]} {test_file} --label logic --wait"
            ),
        )
    return LogicCheckOutcome(
        passed=outcome.passed,
        run_id=outcome.run_id,
        summary=outcome.summary,
        failure=outcome.failure,
        warnings=tuple(warnings),
        override=None if outcome.passed else override,
        already_recorded=outcome.already_recorded,
    )


def record_logic_check(
    settings: Settings,
    sha: str,
    outcome: LogicCheckOutcome,
    *,
    command: str,
) -> None:
    """Write a pass, or the owner's override in their own words, to ``staging-log.jsonl``."""
    if outcome.passed:
        already = outcome.already_recorded or any(
            event.get("event") == LOGIC_CHECK_EVENT and event.get("run_id") == outcome.run_id
            for event in read_stage_log(settings.stage_state_dir)[0] or []
        )
        if not already:
            append_stage_log(
                settings.stage_state_dir,
                event=LOGIC_CHECK_EVENT,
                commit=sha,
                run_id=outcome.run_id,
                test_file=settings.logic_check_test,
                summary=outcome.summary,
            )
    elif outcome.override is not None:
        append_stage_log(
            settings.stage_state_dir,
            event=LOGIC_OVERRIDE_EVENT,
            commit=sha,
            command=command,
            owner_words=outcome.override,
            run_id=outcome.run_id,
        )
