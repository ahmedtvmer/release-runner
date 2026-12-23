"""Unit tests for release_runner.deploy_client."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from release_runner.config import Settings
from release_runner.deploy_client import (
    DeployConnectionError,
    DeployJobError,
    DeployJobUnknownError,
    _build_deploy_archive,
    list_jobs,
    read_health,
    show_job,
    start_job,
    wait_for_job,
)
from release_runner.runner import CommandResult, SubprocessRunner
from release_runner.server_deploy import _unpack_archive
from tests.fakes import FakeRunner

SHA_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA_B = "b2c3d4e5f60718293a4b5c6d7e8f901234567890"
JOB_ID = "20261223-120000-pull-1a2b"


class FakeClock:
    """Deterministic clock and sleep double for deploy_client tests."""

    def __init__(self, *, interrupt_on_sleep: int | None = None) -> None:
        self._mono = 100.0
        self.sleeps: list[float] = []
        self._interrupt_on_sleep = interrupt_on_sleep

    def monotonic(self) -> float:
        return self._mono

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._interrupt_on_sleep is not None and len(self.sleeps) == self._interrupt_on_sleep:
            raise KeyboardInterrupt
        self._mono += seconds


def _make_settings(
    tmp_path: Path,
    *,
    test_queue_path: str = "~/.release-runner",
) -> Settings:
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
        test_queue_path=test_queue_path,
    )


def _touch_archive_output(argv: tuple[str, ...]) -> None:
    for item in argv:
        if item.startswith("--output="):
            Path(item.removeprefix("--output=")).write_bytes(b"fake-tar-gz")


def _extract_archive_name_from_scp(argv: tuple[str, ...]) -> str:
    remote = argv[-1]
    name = remote.rsplit("/", 1)[-1]
    return name.removesuffix(".part")


# ---------------------------------------------------------------------------
# 1. Archive arguments per kind & both scripts installed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "container", "script_commit", "expected_tail"),
    [
        ("pull", "mayos-api", None, (SHA_A, "deploy/")),
        ("rollback", "mayos-api", SHA_B, (SHA_B, "deploy/")),
        (
            "staging",
            "mayos-staging-api",
            None,
            (
                SHA_A,
                "--",
                ".",
                ":(exclude).claude",
                ":(exclude).agents",
                ":(exclude)mobile",
                ":(exclude).gitignore",
                ":(exclude).vscode",
                ":(exclude).idea",
            ),
        ),
    ],
)
def test_start_job_archive_args_and_installs_both_scripts(
    tmp_path: Path,
    kind: str,
    container: str,
    script_commit: str | None,
    expected_tail: tuple[str, ...],
) -> None:
    settings = _make_settings(tmp_path)
    installed_checks: list[str] = []

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            if "server_queue.py" in argv[-1]:
                installed_checks.append("server_queue.py")
            elif "server_deploy.py" in argv[-1]:
                installed_checks.append("server_deploy.py")
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "server_deploy.py" in argv[-1] and "start --request" in argv[-1]:
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps(
                    {
                        "id": f"20261223-120000-{kind}-1a2b",
                        "kind": kind,
                        "commit": SHA_A,
                        "container": container,
                        "status": "running",
                    }
                ),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected: {argv}")

    fake = FakeRunner(command_handler=handler)
    view = start_job(
        settings,
        fake,
        kind=kind,
        commit=SHA_A,
        container=container,
        script_commit=script_commit,
        clock=FakeClock(),
    )

    assert view["kind"] == kind
    assert installed_checks == ["server_queue.py", "server_deploy.py"]

    git_cmds = [cmd for cmd in fake.commands if cmd.argv[0] == "git"]
    assert len(git_cmds) == 1
    assert git_cmds[0].cwd == settings.mayos_path
    assert git_cmds[0].argv[:5] == (
        "git",
        "-c",
        "core.autocrlf=false",
        "archive",
        "--format=tar.gz",
    )
    assert git_cmds[0].argv[6:] == expected_tail


# ---------------------------------------------------------------------------
# 2. Lost connection during start: finds job, never starts twice; or not found
# ---------------------------------------------------------------------------


def test_start_job_lost_connection_recovers_via_list_and_never_starts_twice(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    uploaded_archive: list[str] = []
    start_calls = [0]
    list_calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            uploaded_archive.append(_extract_archive_name_from_scp(argv))
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "start --request" in argv[-1]:
            start_calls[0] += 1
            return CommandResult(argv=argv, returncode=255, stderr="Connection reset")
        if argv[0] == "ssh" and argv[-1].endswith(" list"):
            list_calls[0] += 1
            if list_calls[0] == 1:
                return CommandResult(argv=argv, returncode=255, stderr="Still down")
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "id": JOB_ID,
                            "kind": "pull",
                            "commit": SHA_A,
                            "container": "mayos-api",
                            "archive_name": uploaded_archive[0],
                            "status": "running",
                        }
                    ]
                ),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected: {argv}")

    fake = FakeRunner(command_handler=handler)
    clock = FakeClock()
    view = start_job(
        settings,
        fake,
        kind="pull",
        commit=SHA_A,
        container="mayos-api",
        clock=clock,
    )
    assert view["id"] == JOB_ID
    assert start_calls[0] == 1
    assert list_calls[0] == 2
    assert clock.sleeps == [5.0]


def test_start_job_lost_connection_no_matching_job_raises_clear_error(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    start_calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "start --request" in argv[-1]:
            start_calls[0] += 1
            return CommandResult(argv=argv, returncode=255, stderr="Connection closed")
        if argv[0] == "ssh" and argv[-1].endswith(" list"):
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "id": "20261223-110000-pull-9999",
                            "kind": "pull",
                            "commit": SHA_A,
                            "archive_name": "different-archive.tar.gz",
                            "status": "finished",
                        }
                    ]
                ),
            )
        return CommandResult(argv=argv, returncode=1)

    fake = FakeRunner(command_handler=handler)
    clock = FakeClock()
    with pytest.raises(DeployJobError, match="no matching job was found"):
        start_job(
            settings,
            fake,
            kind="pull",
            commit=SHA_A,
            container="mayos-api",
            clock=clock,
        )
    assert start_calls[0] == 1
    assert clock.sleeps == [5.0] * 6


def test_start_job_lost_connection_keeps_polling_empty_list_and_later_disconnect(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    uploaded_archive: list[str] = []
    start_calls = [0]
    list_calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            uploaded_archive.append(_extract_archive_name_from_scp(argv))
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "start --request" in argv[-1]:
            start_calls[0] += 1
            return CommandResult(argv=argv, returncode=255, stderr="Connection closed")
        if argv[0] == "ssh" and argv[-1].endswith(" list"):
            list_calls[0] += 1
            if list_calls[0] in {1, 2}:
                return CommandResult(argv=argv, returncode=0, stdout="[]")
            if list_calls[0] == 3:
                return CommandResult(argv=argv, returncode=255, stderr="Second drop")
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps(
                    [
                        {
                            "id": JOB_ID,
                            "kind": "pull",
                            "commit": SHA_A,
                            "container": "mayos-api",
                            "archive_name": uploaded_archive[0],
                            "status": "running",
                        }
                    ]
                ),
            )
        return CommandResult(argv=argv, returncode=1)

    fake = FakeRunner(command_handler=handler)
    clock = FakeClock()
    view = start_job(
        settings,
        fake,
        kind="pull",
        commit=SHA_A,
        container="mayos-api",
        clock=clock,
    )
    assert view["id"] == JOB_ID
    assert start_calls[0] == 1
    assert list_calls[0] == 4
    assert clock.sleeps == [5.0, 5.0, 5.0]


# ---------------------------------------------------------------------------
# 3. wait_for_job: reconnect, progress, timeout, Ctrl+C
# ---------------------------------------------------------------------------


def test_wait_for_job_survives_lost_connection_and_prints_progress(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        calls[0] += 1
        n = calls[0]
        if n in {2, 3}:
            return CommandResult(argv=argv, returncode=255, stderr="Connection lost")
        if n <= 8:
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps(
                    {
                        "id": JOB_ID,
                        "status": "running",
                        "result": None,
                        "output_tail": [f"step {n}"],
                    }
                ),
            )
        return CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps(
                {
                    "id": JOB_ID,
                    "status": "finished",
                    "result": "succeeded",
                    "output_tail": ["Done."],
                }
            ),
        )

    clock = FakeClock()
    final = wait_for_job(settings, FakeRunner(command_handler=handler), JOB_ID, clock=clock)
    assert final["result"] == "succeeded"
    assert all(s == 10.0 for s in clock.sleeps)

    out = capsys.readouterr().out
    assert out.count("Lost connection to the server; the release job keeps running there.") == 1
    assert out.count("Reconnected to the server.") == 1
    progress_lines = [line for line in out.splitlines() if re.match(r"^\[\d+", line)]
    assert len(progress_lines) >= 2
    assert "step 1" in progress_lines[0]


def test_wait_for_job_timeout_names_job_id_and_says_it_keeps_running(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps({"id": JOB_ID, "status": "running", "output_tail": ["building..."]}),
        )
    )
    clock = FakeClock()
    with pytest.raises(DeployJobError) as exc_info:
        wait_for_job(settings, fake, JOB_ID, clock=clock, timeout=30.0)
    msg = str(exc_info.value)
    assert JOB_ID in msg
    assert "keeps running on the server" in msg


def test_wait_for_job_ctrl_c_prints_and_reraises(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps({"id": JOB_ID, "status": "running", "output_tail": ["working"]}),
        )
    )
    with pytest.raises(KeyboardInterrupt):
        wait_for_job(settings, fake, JOB_ID, clock=FakeClock(interrupt_on_sleep=1))
    out = capsys.readouterr().out
    assert JOB_ID in out
    assert "keeps running on the server" in out


# ---------------------------------------------------------------------------
# 4. show_job, list_jobs, read_health
# ---------------------------------------------------------------------------


def test_show_list_and_read_health(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    show_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps({"id": JOB_ID, "status": "finished", "result": "succeeded"}),
        )
    )
    assert show_job(settings, show_runner, JOB_ID)["result"] == "succeeded"

    list_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps([{"id": JOB_ID, "status": "finished"}]),
        )
    )
    assert len(list_jobs(settings, list_runner)) == 1

    health_payload: dict[str, Any] = {
        "running": True,
        "restarts": 0,
        "container_id": "abc123",
        "started_at": "2026-12-23T12:00:00Z",
        "new_errors": [{"signature": "ERROR uvicorn", "count": 2}],
        "known_errors": 1,
    }
    health_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv, returncode=0, stdout=json.dumps(health_payload)
        )
    )
    health = read_health(
        settings,
        health_runner,
        container="mayos-api",
        since="2026-12-23T12:00:00Z",
        baseline_job=JOB_ID,
    )
    assert health == health_payload
    assert "--baseline-job" in health_runner.commands[0].argv[-1]

    # Unreadable JSON raises clear DeployJobError.
    bad_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv, returncode=0, stdout="not json"
        )
    )
    with pytest.raises(DeployJobError, match="Unreadable health response"):
        read_health(
            settings,
            bad_runner,
            container="mayos-api",
            since="2026-12-23T12:00:00Z",
        )


def test_start_job_raises_unknown_error_when_state_is_uncertain(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    def invalid_json_handler(argv: tuple[str, ...], _c: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "start --request" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="{bad-json")
        return CommandResult(argv=argv, returncode=0)

    with pytest.raises(DeployJobUnknownError, match="Invalid JSON"):
        start_job(
            settings,
            FakeRunner(command_handler=invalid_json_handler),
            kind="pull",
            commit=SHA_A,
            container="mayos-api",
            clock=FakeClock(),
        )

    def refused_handler(argv: tuple[str, ...], _c: Path | None, _t: float) -> CommandResult:
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "git" and "archive" in argv:
            _touch_archive_output(argv)
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "start --request" in argv[-1]:
            return CommandResult(argv=argv, returncode=1, stderr="Error: deploy lock busy")
        return CommandResult(argv=argv, returncode=0)

    with pytest.raises(DeployJobError, match="deploy lock busy") as exc_info:
        start_job(
            settings,
            FakeRunner(command_handler=refused_handler),
            kind="pull",
            commit=SHA_A,
            container="mayos-api",
            clock=FakeClock(),
        )
    assert not isinstance(exc_info.value, DeployJobUnknownError)


def test_read_health_distinguishes_connection_error_from_server_error(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    conn_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv, returncode=255, stderr="Connection refused"
        )
    )
    with pytest.raises(DeployConnectionError):
        read_health(
            settings,
            conn_runner,
            container="mayos-api",
            since="2026-12-23T12:00:00Z",
        )

    srv_runner = FakeRunner(
        command_handler=lambda argv, _c, _t: CommandResult(
            argv=argv, returncode=1, stderr="Error: container not found"
        )
    )
    with pytest.raises(DeployJobError, match="container not found") as exc_info:
        read_health(
            settings,
            srv_runner,
            container="mayos-api",
            since="2026-12-23T12:00:00Z",
        )
    assert not isinstance(exc_info.value, DeployConnectionError)


def test_staging_archive_excludes_claude_absolute_symlink_and_unpacks_safely(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "mayos-repo"
    repo.mkdir()
    claude_dir = repo / ".claude"
    claude_dir.mkdir()
    link_path = claude_dir / "abs-link"
    try:
        os.symlink(str(tmp_path.resolve()), link_path)
    except OSError as exc:
        pytest.skip(f"Symlinks are not permitted in this environment: {exc}")

    (repo / "deploy").mkdir()
    (repo / "deploy" / "deploy_server.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    (repo / "mobile").mkdir()
    (repo / "mobile" / "main.dart").write_text("void main() {}\n", encoding="utf-8")

    def run_real_git(*args: str) -> str:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo,
            capture_output=True,
            text=True,
            check=True,
            shell=False,
        )
        return proc.stdout.strip()

    run_real_git("init")
    run_real_git("config", "user.name", "Test User")
    run_real_git("config", "user.email", "tester")
    run_real_git("add", ".")
    run_real_git("commit", "-m", "initial")
    sha = run_real_git("rev-parse", "HEAD")

    settings = Settings(
        mayos_path=repo,
        ssh_target="deploy@203.0.113.10",
        prod_api_url="https://api.example.invalid",
        staging_api_url="https://staging-api.example.invalid",
        prod_web_url="https://app.example.invalid",
        staging_web_url="https://staging-app.example.invalid",
        github_repo="owner/repo",
        test_lock_path="/tmp/mayos-test.lock",
        release_log_path=tmp_path / "state" / "releases.jsonl",
    )
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    gz_path = _build_deploy_archive(
        SubprocessRunner(),
        settings,
        kind="staging",
        commit=sha,
        script_commit=None,
        tmp_dir=out_dir,
    )
    unpacked = tmp_path / "unpacked"
    _unpack_archive(gz_path, unpacked)

    assert (unpacked / "deploy" / "deploy_server.sh").is_file()
    assert (unpacked / "app.py").is_file()
    assert not (unpacked / ".claude").exists()
    assert not (unpacked / "mobile").exists()
    assert not (unpacked / ".gitignore").exists()
