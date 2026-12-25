"""Unit tests for the logic check rule and the queue data it reads."""

from __future__ import annotations

import json
import types
from pathlib import Path
from typing import Any

import pytest

from release_runner import server_queue as sq
from release_runner.config import ConfigError, Settings, load_settings
from release_runner.logic_checks import (
    LogicCheckError,
    check_logic,
    record_logic_check,
    validate_override,
)
from release_runner.runner import CommandResult
from release_runner.stage_state import read_stage_log
from release_runner.test_queue import format_run_details
from tests.fakes import LOGIC_TEST, FakeRunner, logic_run, queue_list_result

SHA = "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"
OTHER_SHA = "9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d6c"
CONVERSATION = "Player: make it cheaper\nMAYOS: It is already the cheapest.\nBroken rule: True"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        mayos_path=tmp_path / "MAYOS",
        ssh_target="deploy@203.0.113.10",
        prod_api_url="https://api.example.invalid",
        staging_api_url="https://staging-api.example.invalid",
        prod_web_url="https://app.example.invalid",
        staging_web_url="https://staging-app.example.invalid",
        github_repo="owner/repo",
        test_lock_path="/tmp/mayos-test.lock",
        release_log_path=tmp_path / "state" / "releases.jsonl",
        stage_state_dir=tmp_path / "state",
    )


def _queue(*runs: dict[str, Any]) -> FakeRunner:
    return FakeRunner(command_handler=lambda argv, _cwd, _t: queue_list_result(argv, runs))


def _failed_run(**changes: Any) -> dict[str, Any]:
    return logic_run(
        SHA,
        id="failed-run",
        result="failed",
        failures=[f"FAILED {LOGIC_TEST}::test_conversation[cheapest] :: Broken rule: True"],
        transcripts=[{"test": f"{LOGIC_TEST}::test_conversation[cheapest]", "text": CONVERSATION}],
        notes=[],
        **changes,
    )


def test_passed_run_on_exact_commit_counts_and_names_skipped(tmp_path: Path) -> None:
    outcome = check_logic(_settings(tmp_path), _queue(logic_run(SHA.upper())), SHA)
    assert outcome.passed and outcome.allowed
    assert "20 passed, 2 skipped" in outcome.notes[0]


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (logic_run(OTHER_SHA), "no passed run on this commit."),
        (logic_run(SHA, tests=["tests/test_other.py"]), "no passed run on this commit."),
        (logic_run(SHA, tests=[f"{LOGIC_TEST}::test_one"]), "no passed run on this commit."),
        (logic_run(SHA, kind="app"), "no passed run on this commit."),
        (logic_run(SHA, status="running", result=None), "no passed run on this commit."),
        (logic_run(SHA, notes=[]), "it never said which conversations it checked"),
        (
            logic_run(SHA, result="failed", reason="The run ran out of memory.", notes=[]),
            "The run ran out of memory.",
        ),
    ],
)
def test_runs_that_do_not_prove_anything_refuse(
    tmp_path: Path, run: dict[str, Any], expected: str
) -> None:
    outcome = check_logic(_settings(tmp_path), _queue(run), SHA)
    assert not outcome.allowed
    assert expected in str(outcome.failure)
    assert f"release-runner test run {SHA[:8]} {LOGIC_TEST}" in str(outcome.failure)


def test_full_run_counts(tmp_path: Path) -> None:
    run = logic_run(SHA, full=True, tests=[])
    assert check_logic(_settings(tmp_path), _queue(run), SHA).passed


def test_failure_shows_the_conversation(tmp_path: Path) -> None:
    outcome = check_logic(_settings(tmp_path), _queue(_failed_run()), SHA)
    assert not outcome.allowed
    for line in CONVERSATION.splitlines():
        assert line in str(outcome.failure)
    assert "release-runner test show failed-run" in str(outcome.failure)


def test_newest_run_decides(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    older_pass = logic_run(SHA, finished_at="2026-12-25T09:00:00Z")
    newer_fail = _failed_run(finished_at="2026-12-25T11:00:00Z")
    assert not check_logic(settings, _queue(older_pass, newer_fail), SHA).passed

    newer_pass = logic_run(SHA, finished_at="2026-12-25T12:00:00Z")
    assert check_logic(settings, _queue(newer_fail, newer_pass), SHA).passed


def test_recorded_pass_survives_after_the_server_forgets_the_run(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    outcome = check_logic(settings, _queue(logic_run(SHA)), SHA)
    record_logic_check(settings, SHA, outcome, command="stage")
    record_logic_check(settings, SHA, outcome, command="stage")
    events, _err = read_stage_log(settings.stage_state_dir)
    assert events is not None and [e["event"] for e in events] == ["logic_check"]

    assert check_logic(settings, _queue(), SHA).passed
    assert not check_logic(settings, _queue(), OTHER_SHA).passed
    # A newer failure on the server still wins over the recorded pass.
    assert not check_logic(settings, _queue(_failed_run()), SHA).passed


def test_unreadable_queue_refuses_with_a_warning(tmp_path: Path) -> None:
    down = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=255, stderr="connection refused"
        )
    )
    outcome = check_logic(_settings(tmp_path), down, SHA)
    assert not outcome.allowed
    assert "Could not read the server test queue" in outcome.warnings[0]


def test_override_keeps_the_failure_visible_and_is_recorded(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    outcome = check_logic(settings, _queue(_failed_run()), SHA, override="I know, ship it")
    assert outcome.allowed and not outcome.passed
    assert "I know, ship it" in outcome.notes[0]
    assert "already the cheapest" in outcome.notes[1]
    record_logic_check(settings, SHA, outcome, command="ship")
    events, _err = read_stage_log(settings.stage_state_dir)
    assert events is not None
    assert events[0]["event"] == "logic_check_override"
    assert events[0]["owner_words"] == "I know, ship it"
    assert events[0]["command"] == "ship"
    # An override never turns into a pass later.
    assert not check_logic(settings, _queue(), SHA).allowed


def test_override_is_not_recorded_when_the_check_passed(tmp_path: Path) -> None:
    outcome = check_logic(_settings(tmp_path), _queue(logic_run(SHA)), SHA, override="skip")
    assert outcome.passed and outcome.override is None


def test_override_text_rules() -> None:
    assert validate_override(None) is None
    assert validate_override("  fine  ") == "fine"
    with pytest.raises(LogicCheckError, match="must not be blank"):
        validate_override("   ")
    with pytest.raises(LogicCheckError, match="at most 500"):
        validate_override("x" * 501)


def test_plugin_and_tracker_carry_notes_and_transcripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "events.jsonl"
    monkeypatch.setenv("RR_REPORT_PATH", str(report))
    ns: dict[str, Any] = {}
    exec(compile(sq.RR_REPORT_PLUGIN_SOURCE, "rr_report_plugin.py", "exec"), ns)

    def call(nodeid: str, outcome: str, *properties: tuple[str, str]) -> None:
        ns["pytest_runtest_logreport"](
            types.SimpleNamespace(
                when="call",
                outcome=outcome,
                nodeid=nodeid,
                longreprtext="Broken rule: True",
                user_properties=list(properties),
            )
        )

    call("t.py::ok", "passed", ("rr_transcript", "hidden"), ("other", "hidden"))
    call("t.py::bad", "failed", ("rr_transcript", CONVERSATION), ("rr_note", "hidden"))
    call("t.py::sum", "passed", ("rr_note", "20 passed, 2 skipped"))

    tracker = sq.PytestEventTracker(report)
    tracker.poll()
    assert tracker.progress.notes == [{"test": "t.py::sum", "text": "20 passed, 2 skipped"}]
    assert tracker.progress.transcripts == [{"test": "t.py::bad", "text": CONVERSATION}]

    long_event = {"event": "transcript", "nodeid": "t.py::long", "text": "x" * 9000}
    with report.open("a", encoding="utf-8") as handle:
        handle.writelines([json.dumps(long_event) + "\n"] * 20)
    tracker.poll()
    assert len(tracker.progress.transcripts) == sq.MAX_REPORT_TRANSCRIPTS
    assert len(tracker.progress.transcripts[-1]["text"]) == sq.MAX_TRANSCRIPT_CHARS


def test_test_show_prints_notes_and_conversations() -> None:
    text = format_run_details(_failed_run())
    assert "What happened in" in text
    assert "  MAYOS: It is already the cheapest." in text
    assert "Note: 20 passed, 2 skipped" in format_run_details(logic_run(SHA))


def test_logic_check_test_setting(tmp_path: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "config.example.toml"
    assert load_settings(example).logic_check_test == LOGIC_TEST
    text = example.read_text(encoding="utf-8")
    for bad in ("../secrets.py", "tests/helper.py", "tests/test_a.py::test_b"):
        path = tmp_path / "bad.toml"
        path.write_text(text.replace(LOGIC_TEST, bad), encoding="utf-8")
        with pytest.raises(ConfigError, match="logic_check_test"):
            load_settings(path)
