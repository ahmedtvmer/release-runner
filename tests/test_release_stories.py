"""Whole stories across ``stage``, ``ship`` and ``status``, with only the outside world faked."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from release_runner.cli import main
from release_runner.config import Settings
from release_runner.release_log import read_entries
from release_runner.runner import CommandResult, HttpResult
from release_runner.ship_checks import kept_web_build_dir
from release_runner.stage_state import load_stage_state, read_stage_log
from tests.fakes import LOGIC_TEST, FakeRunner, is_queue_list, logic_run, queue_list_result
from tests.test_ship import (
    SHA_NEW,
    SHA_OLD,
    SHA_OTHER,
    FakeClock,
    ShipScenario,
    _make_settings,
    _write_config,
)

HISTORY = (SHA_OLD, SHA_NEW, SHA_OTHER)  # oldest first
Run = Callable[..., int]


class World(FakeRunner):
    """Production and staging that remember what was deployed to them."""

    def __init__(self, settings: Settings) -> None:
        super().__init__(command_handler=self._command)
        self.settings = settings
        self.production = ShipScenario(settings)
        self.staging_on = False
        self.staging_server = SHA_OLD
        self.staging_web = SHA_OLD
        self.checked_out: dict[Path | None, str] = {}
        self.queue_runs = [logic_run(sha) for sha in HISTORY]

    def http_get(self, url: str, *, timeout: float = 5.0) -> HttpResult:
        settings = self.settings
        if url.startswith(settings.staging_api_url):
            if not self.staging_on:
                return HttpResult(url=url, status=None, error="off")
            return HttpResult(url=url, status=200, body=f'{{"commit":"{self.staging_server}"}}')
        if url.startswith(settings.staging_web_url):
            body = (
                f'{{"commit":"{self.staging_web}","api_base_url":"{settings.staging_api_url}"}}'
            )
            return HttpResult(url=url, status=200, body=body)
        return self.production.handle_http(url)

    def _command(self, argv: tuple[str, ...], cwd: Path | None, timeout: float) -> CommandResult:
        if is_queue_list(argv):
            return queue_list_result(argv, self.queue_runs)
        if argv[:3] == ("git", "merge-base", "--is-ancestor"):
            newer = HISTORY[-1] if argv[4] == "origin/master" else argv[4]
            older_first = HISTORY.index(argv[3]) <= HISTORY.index(newer)
            return CommandResult(argv=argv, returncode=0 if older_first else 1)
        if argv[:2] == ("git", "checkout") and "--force" not in argv:
            self.checked_out[cwd] = argv[-1]
        if argv[0] == "bash" and argv[2:] == ("staging", "up"):
            self.staging_on = True
            self.staging_server = self.checked_out[cwd]
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "bash" and argv[2:] == ("staging", "status"):
            text = (
                "Staging running: true\nAuto-stops: 2026-12-25T22:00:00Z (next check)\n"
                if self.staging_on
                else "Staging is off.\n"
            )
            return CommandResult(argv=argv, returncode=0, stdout=text)
        if argv[0] == "env" and "PAGES_BRANCH=staging" in argv:
            self.staging_web = self.checked_out[cwd]
            return CommandResult(argv=argv, returncode=0)
        return self.production.handle_cmd(argv, cwd, timeout)


@pytest.fixture
def world(tmp_path: Path) -> World:
    settings = replace(
        _make_settings(tmp_path),
        stage_server_path=tmp_path / "stage-server",
        stage_web_path=tmp_path / "stage-web",
        checklist_dir=tmp_path / "checklists",
    )
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True)
    return World(settings)


@pytest.fixture
def run(world: World, tmp_path: Path) -> Run:
    config = _write_config(tmp_path / "config.toml", world.settings)
    with config.open("a", encoding="utf-8") as handle:
        handle.write(f'stage_server_path = "{(tmp_path / "stage-server").as_posix()}"\n')
        handle.write(f'checklist_dir = "{(tmp_path / "checklists").as_posix()}"\n')

    def _run(*argv: str) -> int:
        return main(["--config", str(config), *argv], runner=world, clock=FakeClock())

    return _run


def _events(world: World) -> list[dict[str, Any]]:
    events, error = read_stage_log(world.settings.stage_state_dir)
    assert error is None and events is not None
    return events


def _failing_logic_run(sha: str) -> dict[str, Any]:
    name = f"{LOGIC_TEST}::test_conversation[repeat]"
    return logic_run(
        sha,
        id="bad-answers",
        result="failed",
        finished_at="2026-12-25T11:00:00Z",
        failures=[f"FAILED {name} :: Broken rule: Moves forward"],
        transcripts=[{"test": name, "text": "Player: no, cheaper\nMAYOS: the same reply"}],
        notes=[],
    )


def test_stage_release_then_stage_the_next_version(
    world: World, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("stage", SHA_NEW, "--label", "first") == 0
    assert run("ship", SHA_NEW) == 3
    assert run("ship", SHA_NEW, "--approved", "ship it") == 0
    capsys.readouterr()

    assert run("status") == 0
    assert "was released without a review; staging is free" in capsys.readouterr().out

    assert run("stage", SHA_OTHER, "--label", "second") == 0
    assert "Recorded as released without a review" in capsys.readouterr().out
    current = load_stage_state(world.settings.stage_state_dir).current
    assert current is not None
    assert (current.commit, current.state) == (SHA_OTHER, "waiting_for_check")
    events = _events(world)
    assert [e["commit"] for e in events if e["event"] == "released_unreviewed"] == [SHA_NEW]
    assert not [e for e in events if e["event"] == "reviewed"]


def test_a_version_that_was_rolled_back_still_waits_for_its_check(world: World, run: Run) -> None:
    assert run("stage", SHA_NEW) == 0
    assert run("ship", SHA_NEW) == 3
    assert run("ship", SHA_NEW, "--approved", "ship it") == 0
    for job in world.production.jobs:
        job["status"] = "finished"
    assert run("rollback", "--reason", "bad release") == 0
    assert run("stage", SHA_OTHER) == 3

    # The release log says the same when production cannot be read.
    world.production.live_server = None
    assert run("stage", SHA_OTHER) == 3


def test_stage_then_staging_switches_off_then_stage_the_next_version(
    world: World, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("stage", SHA_NEW, "--label", "first") == 0
    world.staging_on = False
    capsys.readouterr()

    assert run("stage", SHA_OTHER, "--label", "second") == 3
    queued = capsys.readouterr().out
    assert run("status") == 0
    for text in (queued, capsys.readouterr().out):
        assert "Staging is off" in text
        assert f"release-runner stage {SHA_NEW}" in text
        assert "--reviewed ok" in text

    # Following the printed step switches staging on with the same version again.
    assert run("stage", SHA_NEW) == 0
    assert world.staging_on and world.staging_server == SHA_NEW
    assert run("stage", "--reviewed", "ok") == 0
    assert run("stage", SHA_OTHER) == 0
    assert world.staging_server == SHA_OTHER
    assert load_stage_state(world.settings.stage_state_dir).queue == ()


def test_failed_check_then_fix_then_stage_again(
    world: World, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("stage", SHA_NEW) == 0
    assert run("stage", "--reviewed", "problem", "--note", "wrong price") == 0
    assert run("ship", SHA_NEW) == 2
    assert "wrong price" in capsys.readouterr().out

    assert run("stage", SHA_OTHER, "--label", "fix") == 0
    assert run("stage", "--reviewed", "ok") == 0
    assert world.staging_server == SHA_OTHER


def test_wrong_answers_block_stage_and_ship_until_a_fixed_commit_passes(
    world: World, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run("stage", SHA_NEW) == 0
    assert run("stage", "--reviewed", "ok") == 0
    world.queue_runs = [_failing_logic_run(SHA_NEW), logic_run(SHA_OTHER)]
    capsys.readouterr()

    assert run("stage", SHA_NEW) == 2
    assert "MAYOS: the same reply" in capsys.readouterr().err
    assert run("ship", SHA_NEW) == 2
    assert "MAYOS: the same reply" in capsys.readouterr().out
    assert run("ship", SHA_NEW, "--approved", "ship it") == 2
    assert world.production.live_server == SHA_OLD

    assert run("stage", SHA_OTHER) == 0


def test_owner_override_is_recorded_in_their_words(
    world: World, run: Run, capsys: pytest.CaptureFixture[str]
) -> None:
    world.queue_runs = [_failing_logic_run(SHA_NEW)]
    assert run("stage", SHA_NEW, "--skip-logic-check", "   ") == 2
    assert run("stage", SHA_NEW, "--skip-logic-check", "known, fixing next week") == 0

    # Overriding staging does not override production.
    assert run("ship", SHA_NEW) == 2
    capsys.readouterr()
    assert run("ship", SHA_NEW, "--skip-logic-check", "urgent login fix") == 3
    preview = capsys.readouterr().out
    assert "NOT passed; the owner chose to continue: urgent login fix" in preview
    assert "MAYOS: the same reply" in preview
    assert "--skip-logic-check" in preview.splitlines()[-1]
    assert run("ship", SHA_NEW, "--approved", "go") == 2
    assert (
        run("ship", SHA_NEW, "--approved", "go", "--skip-logic-check", "urgent login fix") == 0
    )

    overrides = [e for e in _events(world) if e["event"] == "logic_check_override"]
    assert [(e["command"], e["owner_words"]) for e in overrides] == [
        ("stage", "known, fixing next week"),
        ("ship", "urgent login fix"),
    ]
    assert read_entries(world.settings.release_log_path)[-1].logic_override == "urgent login fix"


def test_override_flag_needs_a_commit_to_apply_to(run: Run) -> None:
    assert run("stage", "--reviewed", "ok", "--skip-logic-check", "x") == 2
    assert run("ship", "--resume", "--skip-logic-check", "x") == 2
    assert run("ship", SHA_NEW, "--rehearse", "--skip-logic-check", "x") == 2
