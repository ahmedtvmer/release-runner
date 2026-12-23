"""Tests for release_runner.status and release_runner.cli."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from release_runner.cli import main
from release_runner.config import Settings
from release_runner.release_log import ReleaseEntry, append_entry
from release_runner.runner import CommandResult, HttpResult
from release_runner.ship_state import ShipState, save_ship_state, ship_state_path
from release_runner.stage_state import (
    QueueEntry,
    StageCurrent,
    StageState,
    save_stage_state,
    state_file_path,
)
from release_runner.status import (
    build_server_probe_command,
    collect_status,
    commits_match,
    parse_server_probe_output,
    parse_server_probe_with_queue,
    parse_staging_status,
)
from tests.fakes import FakeRunner

SAMPLE_STAGING_RUNNING = "\n".join(
    [
        "Staging running: true",
        "Commit: 222bbbb33334444555566667777888899990000a",
        "Started: 2026-12-20T20:00:00Z",
        "Auto-stops: 2026-12-20T22:00:00Z (next 15-minute timer check)",
    ]
)

SAMPLE_STAGING_OFF = "Staging is off.\n"


def _make_settings(tmp_path: Path) -> Settings:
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


def _write_config_file(path: Path, settings: Settings) -> Path:
    lines = [
        f'mayos_path = "{settings.mayos_path.as_posix()}"',
        f'ssh_target = "{settings.ssh_target}"',
        f'prod_api_url = "{settings.prod_api_url}"',
        f'staging_api_url = "{settings.staging_api_url}"',
        f'prod_web_url = "{settings.prod_web_url}"',
        f'staging_web_url = "{settings.staging_web_url}"',
        f'github_repo = "{settings.github_repo}"',
        f'test_lock_path = "{settings.test_lock_path}"',
        f'release_log_path = "{settings.release_log_path.as_posix()}"',
        f'stage_state_dir = "{settings.stage_state_dir.as_posix()}"',
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_commits_match_handles_exact_prefix_mismatch_and_unknown() -> None:
    assert commits_match("abc1234", "abc1234") is True
    assert commits_match("abc1234567890", "abc1234") is True
    assert commits_match("abc1234", "def5678") is False
    assert commits_match("abc1234", None) is None
    assert commits_match(None, "abc1234") is None


def test_parse_staging_status_real_formats_and_unknown_fallback() -> None:
    assert parse_staging_status(SAMPLE_STAGING_RUNNING) == (
        "running",
        "2026-12-20T22:00:00Z",
    )
    assert parse_staging_status(SAMPLE_STAGING_OFF) == ("off", None)
    assert parse_staging_status("Staging running: true\n") == ("running", None)
    assert parse_staging_status("unexpected output\n") == ("unknown", None)
    assert parse_staging_status("   \n") == ("unknown", None)


def test_server_probe_command_checks_end_and_stopped() -> None:
    cmd = build_server_probe_command("/tmp/mayos-test.lock")
    assert "^(END|STOPPED)" in cmd


def test_parse_server_probe_output_held_with_queued_commit() -> None:
    commit_40 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    output = "\n".join(
        [
            "LOCK:held",
            "SUM_FILE:/home/deploy/sum-b1220.txt",
            f"SUM_LINE:QUEUED 20:04 {commit_40}",
            "SUM_LINE:START 20:05",
            "SUM_LINE:PY ok",
            "DF_BEGIN",
            "Filesystem     Size  Used Avail Capacity Mounted on",
            "/dev/vda1      120G   78G   42G      65% /",
            "DF_END",
        ]
    )
    lock, disk = parse_server_probe_output(output)
    assert lock.state == "held"
    assert lock.held_by == "b1220"
    assert lock.commit == "a1b2c3d4"
    assert disk.available == "42G"
    assert disk.used_percent == "65%"
    assert disk.total == "120G"


def test_parse_server_probe_output_held_without_queued_line() -> None:
    output = "\n".join(
        [
            "LOCK:held",
            "SUM_FILE:/home/deploy/sum-b1220.txt",
            "SUM_LINE:START 20:05",
            "DF_BEGIN",
            "DF_END",
        ]
    )
    lock, _disk = parse_server_probe_output(output)
    assert lock.state == "held"
    assert lock.held_by == "b1220"
    assert lock.commit is None


def test_collect_status_healthy_snapshot(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    append_entry(
        settings.release_log_path,
        ReleaseEntry(
            commit="111aaaa",
            tickets=("#1109",),
            result="succeeded",
            ended_at="2026-12-20T22:00:00Z",
        ),
    )

    def handle_cmd(argv: tuple[str, ...], _cwd: Path | None, _timeout: float) -> CommandResult:
        if argv[0] == "bash":
            return CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_RUNNING)
        if argv[0] == "ssh":
            stdout = (
                "LOCK:held\n"
                "SUM_FILE:/home/deploy/sum-b1220.txt\n"
                "SUM_LINE:QUEUED 20:04 a1b2c3d4e5f60718293a4b5c6d7e8f9012345678\n"
                "SUM_LINE:START 20:05\n"
                "DF_BEGIN\n"
                "Filesystem Size Used Avail Capacity Mounted on\n"
                "/dev/sda1 80G 30G 50G 38% /\n"
                "DF_END\n"
            )
            return CommandResult(argv=argv, returncode=0, stdout=stdout)
        return CommandResult(argv=argv, returncode=1, stderr="unexpected command")

    fake = FakeRunner(
        http_responses={
            f"{settings.prod_api_url}/readyz": HttpResult(
                url=f"{settings.prod_api_url}/readyz",
                status=200,
                body='{"status":"ok","commit":"111aaaa"}',
            ),
            f"{settings.prod_web_url}/app/build.json": HttpResult(
                url=f"{settings.prod_web_url}/app/build.json",
                status=200,
                body='{"commit":"111aaaa"}',
            ),
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body='{"commit":"222bbbb"}',
            ),
            f"{settings.staging_web_url}/app/build.json": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json",
                status=200,
                body='{"commit":"333cccc"}',
            ),
        },
        command_handler=handle_cmd,
    )

    report = collect_status(settings, fake)
    assert report.production.server_commit == "111aaaa"
    assert report.production.web_commit == "111aaaa"
    assert report.production.match is True
    assert report.staging.state == "running"
    assert report.staging.server_commit == "222bbbb"
    assert report.staging.web_commit == "333cccc"
    assert report.staging.match is False
    assert report.staging.switches_off == "2026-12-20T22:00:00Z"
    assert report.test_lock.state == "held"
    assert report.test_lock.held_by == "b1220"
    assert report.test_lock.commit == "a1b2c3d4"
    assert report.disk.available == "50G"
    assert report.last_release is not None
    assert report.last_release.commit == "111aaaa"

    plain = report.format_plain()
    assert "  state:         running" in plain
    assert "  switches off:  2026-12-20T22:00:00Z" in plain
    assert "Server test lock: held (by b1220 a1b2c3d4)" in plain


def test_collect_status_staging_off_consistent_in_plain_and_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    cfg_path = _write_config_file(tmp_path / "config.toml", settings)

    def handle_cmd(argv: tuple[str, ...], _cwd: Path | None, _timeout: float) -> CommandResult:
        if argv[0] == "bash":
            return CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_OFF)
        if argv[0] == "ssh":
            return CommandResult(argv=argv, returncode=0, stdout="LOCK:free\n")
        return CommandResult(argv=argv, returncode=1, stderr="unexpected")

    fake = FakeRunner(command_handler=handle_cmd)

    assert main(["--config", str(cfg_path), "status"], runner=fake) == 0
    plain_out = capsys.readouterr().out
    assert "  state:         off" in plain_out
    assert "  switches off:  none" in plain_out

    assert main(["--config", str(cfg_path), "status", "--json"], runner=fake) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["staging"]["state"] == "off"
    assert payload["staging"]["switches_off"] is None


def test_collect_status_shows_unknown_when_everything_unreachable(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.release_log_path.parent.mkdir(parents=True, exist_ok=True)
    settings.release_log_path.write_text("not-json\n", encoding="utf-8")

    def failing_cmd(argv: tuple[str, ...], _cwd: Path | None, _timeout: float) -> CommandResult:
        return CommandResult(argv=argv, returncode=124, stderr="timed out", timed_out=True)

    fake = FakeRunner(http_responses={}, command_handler=failing_cmd)
    report = collect_status(settings, fake)

    assert report.production.server_commit is None
    assert report.production.web_commit is None
    assert report.production.match is None
    assert report.staging.state == "unknown"
    assert report.staging.switches_off is None
    assert report.test_lock.state == "unknown"
    assert report.test_lock.held_by is None
    assert report.test_lock.commit is None
    assert report.disk.available is None
    assert report.last_release is None
    assert report.last_release_error is not None

    plain = report.format_plain()
    assert "  state:         unknown" in plain
    assert "  switches off:  unknown" in plain


def test_cli_status_plain_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = _make_settings(tmp_path)
    cfg_path = _write_config_file(tmp_path / "config.toml", settings)
    fake = FakeRunner(
        http_responses={
            f"{settings.prod_api_url}/readyz": HttpResult(
                url=f"{settings.prod_api_url}/readyz",
                status=200,
                body='{"commit":"aaa1111"}',
            ),
            f"{settings.prod_web_url}/app/build.json": HttpResult(
                url=f"{settings.prod_web_url}/app/build.json",
                status=200,
                body='{"commit":"aaa1111"}',
            ),
        },
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_RUNNING)
            if argv[0] == "bash"
            else CommandResult(argv=argv, returncode=0, stdout="LOCK:free\n")
        ),
    )

    rc = main(["--config", str(cfg_path), "status"], runner=fake)
    assert rc == 0
    plain_out = capsys.readouterr().out
    assert "Production:" in plain_out
    assert "aaa1111" in plain_out
    assert "Last release:     none" in plain_out

    rc = main(["status", "--config", str(cfg_path), "--json"], runner=fake)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["production"]["server_commit"] == "aaa1111"
    assert payload["production"]["match"] is True
    assert payload["staging"]["state"] == "running"
    assert payload["staging"]["switches_off"] == "2026-12-20T22:00:00Z"
    assert payload["last_release"] is None


def test_cli_status_dry_run_makes_no_external_calls(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    cfg_path = _write_config_file(tmp_path / "config.toml", settings)
    fake = FakeRunner()

    rc = main(["status", "--config", str(cfg_path), "--dry-run"], runner=fake)
    assert rc == 0
    out = capsys.readouterr().out
    assert "Dry run:" in out
    assert fake.commands == []
    assert fake.http_calls == []

    rc = main(["--dry-run", "--config", str(cfg_path), "status", "--json"], runner=fake)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert len(payload["steps"]) >= 6
    assert fake.commands == []
    assert fake.http_calls == []


def test_cli_missing_config_returns_exit_code_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.toml"
    rc = main(["status", "--config", str(missing)], runner=FakeRunner())
    assert rc == 2
    err = capsys.readouterr().err
    assert "Settings file not found" in err


def test_status_queue_running_overrides_lock_label_and_shows_waiting(tmp_path: Path) -> None:
    queue_json = json.dumps(
        {
            "runs": [
                {
                    "id": "20261221-120000-auth-fix-1a2b",
                    "label": "auth-fix",
                    "owner": "alice",
                    "commit": "deadbeef" * 5,
                    "status": "running",
                    "done": 12,
                    "total": 40,
                },
                {
                    "id": "20261221-120100-full-suite-3c4d",
                    "label": "full-suite",
                    "owner": "bob",
                    "commit": "11112222" * 5,
                    "status": "waiting",
                    "done": 0,
                    "total": None,
                },
            ],
            "worker_alive": True,
            "free_bytes": 40 * 1024**3,
        }
    )
    probe_out = "\n".join(
        [
            "LOCK:held",
            "SUM_FILE:/home/deploy/sum-old-hand.txt",
            f"SUM_LINE:QUEUED 20:04 {'a' * 40}",
            "DF_BEGIN",
            "Filesystem Size Used Avail Capacity Mounted on",
            "/dev/vda1 100G 60G 40G 60% /",
            "DF_END",
            f"QUEUE:{queue_json}",
        ]
    )
    lock, disk, queue = parse_server_probe_with_queue(probe_out)
    assert lock.state == "held"
    assert lock.held_by == "auth-fix"
    assert lock.commit == "deadbeef"
    assert disk.available == "40G"
    assert queue.state == "running"
    assert queue.waiting_count == 1

    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_OFF)
            if argv[0] == "bash"
            else CommandResult(argv=argv, returncode=0, stdout=probe_out)
        )
    )
    report = collect_status(settings, fake)
    plain = report.format_plain()
    assert "Server test lock: held (by auth-fix deadbeef)" in plain
    assert "Test queue:       running auth-fix by alice (deadbeef, 12/40), 1 waiting" in plain
    data = report.to_dict()
    assert data["test_queue"]["state"] == "running"
    assert data["test_queue"]["waiting"] == 1
    assert data["test_queue"]["running"]["label"] == "auth-fix"


@pytest.mark.parametrize(
    ("queue_line", "expected_state", "expected_plain"),
    [
        (
            'QUEUE:{"runs":[{"id":"20261221-120000-q-1a2b","status":"waiting"}],'
            '"worker_alive":true,"free_bytes":1000}',
            "waiting",
            "Test queue:       1 waiting",
        ),
        (
            'QUEUE:{"runs":[],"worker_alive":false,"free_bytes":1000}',
            "empty",
            "Test queue:       empty",
        ),
        ("QUEUE:{not-json", "unknown", "Test queue:       unknown"),
        ("QUEUE_ERROR", "unknown", "Test queue:       unknown"),
        ("QUEUE_NOT_INSTALLED", "not_installed", "Test queue:       not installed"),
    ],
)
def test_status_queue_states_preserve_hand_run_lock_and_disk(
    tmp_path: Path,
    queue_line: str,
    expected_state: str,
    expected_plain: str,
) -> None:
    probe_out = "\n".join(
        [
            "LOCK:held",
            "SUM_FILE:/home/deploy/sum-b1220.txt",
            f"SUM_LINE:QUEUED 20:04 {'b' * 40}",
            "DF_BEGIN",
            "Filesystem Size Used Avail Capacity Mounted on",
            "/dev/vda1 100G 40G 60G 40% /",
            "DF_END",
            queue_line,
        ]
    )
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_OFF)
            if argv[0] == "bash"
            else CommandResult(argv=argv, returncode=0, stdout=probe_out)
        )
    )
    report = collect_status(settings, fake)
    assert report.test_queue.state == expected_state
    assert report.test_lock.state == "held"
    assert report.test_lock.held_by == "b1220"
    assert report.test_lock.commit == "bbbbbbbb"
    assert report.disk.available == "60G"
    plain = report.format_plain()
    assert expected_plain in plain
    assert "Server test lock: held (by b1220 bbbbbbbb)" in plain


def test_status_reports_stage_review_states_and_queue(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_OFF)
            if argv[0] == "bash"
            else CommandResult(argv=argv, returncode=0, stdout="LOCK:free\n")
        )
    )

    # Missing staging.json -> "none", not an error.
    report_none = collect_status(settings, fake)
    assert report_none.stage_review.state == "none"
    assert "  review:        none" in report_none.format_plain()
    assert report_none.to_dict()["stage_review"]["state"] == "none"

    # waiting_for_check with queued commits.
    save_stage_state(
        settings.stage_state_dir,
        StageState(
            current=StageCurrent(
                commit="1a2b3c4d" * 5,
                label="auth",
                state="waiting_for_check",
                deployed_at="2026-12-22T10:00:00Z",
            ),
            queue=(
                QueueEntry(commit="aaaa1111" * 5, label="q1", queued_at="2026-12-22T10:05:00Z"),
                QueueEntry(commit="bbbb2222" * 5, label="q2", queued_at="2026-12-22T10:06:00Z"),
            ),
        ),
    )
    report_wait = collect_status(settings, fake)
    plain_wait = report_wait.format_plain()
    assert "  review:        waiting for check since 2026-12-22T10:00:00Z, 1a2b3c4d" in plain_wait
    assert "  stage queue:   2 (aaaa1111, bbbb2222)" in plain_wait
    data_wait = report_wait.to_dict()["stage_review"]
    assert data_wait["state"] == "waiting_for_check"
    assert data_wait["queue_count"] == 2
    assert data_wait["queued_commits"] == ["aaaa1111", "bbbb2222"]

    # Reviewed -> "free".
    save_stage_state(
        settings.stage_state_dir,
        StageState(current=StageCurrent(commit="1a2b3c4d" * 5, label="auth", state="ok")),
    )
    report_free = collect_status(settings, fake)
    assert report_free.stage_review.state == "free"
    assert "  review:        free" in report_free.format_plain()

    # Malformed staging.json -> "unknown".
    state_file_path(settings.stage_state_dir).write_text("{broken", encoding="utf-8")
    report_bad = collect_status(settings, fake)
    assert report_bad.stage_review.state == "unknown"
    assert "  review:        unknown" in report_bad.format_plain()


def test_status_reports_unfinished_ship_operation(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=SAMPLE_STAGING_OFF)
            if argv[0] == "bash"
            else CommandResult(argv=argv, returncode=0, stdout="LOCK:free\n")
        )
    )

    # Absent ship.json -> None.
    report_none = collect_status(settings, fake)
    assert report_none.release_in_progress is None
    assert "Release in progress" not in report_none.format_plain()
    assert report_none.to_dict()["release_in_progress"] is None

    # Unfinished ship.json in phase 'web'.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit="1a2b3c4d" * 5,
            phase="web",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit="9f8e7d6c" * 5,
            previous_web_commit="9f8e7d6c" * 5,
            old_schema=10,
            new_schema=10,
        ),
    )
    report_active = collect_status(settings, fake)
    plain = report_active.format_plain()
    assert (
        "Release in progress: 1a2b3c4d, phase web; continue with release-runner ship --resume"
        in plain
    )
    data = report_active.to_dict()["release_in_progress"]
    assert data["in_progress"] is True
    assert data["commit"] == "1a2b3c4d"
    assert data["phase"] == "web"

    # Finished ship.json -> not shown.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit="1a2b3c4d" * 5,
            phase="done",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit="9f8e7d6c" * 5,
            previous_web_commit="9f8e7d6c" * 5,
            old_schema=10,
            new_schema=10,
        ),
    )
    report_done = collect_status(settings, fake)
    assert report_done.release_in_progress is None
    assert "Release in progress" not in report_done.format_plain()

    # Malformed ship.json -> unknown.
    ship_state_path(settings.stage_state_dir).write_text("{broken", encoding="utf-8")
    report_bad = collect_status(settings, fake)
    assert report_bad.release_in_progress is not None
    assert report_bad.release_in_progress.error is not None
    assert "Release in progress: unknown" in report_bad.format_plain()
