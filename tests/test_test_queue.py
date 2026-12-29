"""Unit tests for release_runner.test_queue and ``release-runner test`` CLI."""

from __future__ import annotations

import json
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest

from release_runner.cli import main
from release_runner.config import Settings
from release_runner.runner import (
    CommandResult,
    SubprocessRunner,
    format_scp_remote_path,
    quote_remote_path,
)
from release_runner.test_queue import (
    OWNER_ENV_VAR,
    SCP_UPLOAD_TIMEOUT_SECONDS,
    TestQueueError,
    prepare_run,
    run_test_command,
    watch_run,
)
from tests.fakes import FakeRunner

SHA_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
RUN_ID = "20261221-120000-auth-fix-1a2b"


class FakeClock:
    """Deterministic clock and sleep double for watch tests."""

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
    mayos_path: Path | None = None,
    test_queue_path: str = "~/.release-runner",
    test_python_image: str = "registry.invalid/mayos:v1",
    test_python_image_tag_file: str | None = None,
    test_app_image: str | None = "registry.invalid/mayos-app:v1",
    test_data_path: Path | None = None,
    test_extra_files: tuple[str, ...] = (),
    test_lock_path: str = "/tmp/mayos-test.lock",
    test_food_inputs_path: str | None = None,
) -> Settings:
    return Settings(
        mayos_path=mayos_path or (tmp_path / "MAYOS"),
        ssh_target="deploy@203.0.113.10",
        prod_api_url="https://api.example.invalid",
        staging_api_url="https://staging-api.example.invalid",
        prod_web_url="https://app.example.invalid",
        staging_web_url="https://staging-app.example.invalid",
        github_repo="owner/repo",
        test_lock_path=test_lock_path,
        release_log_path=tmp_path / "state" / "releases.jsonl",
        test_queue_path=test_queue_path,
        test_python_image=test_python_image,
        test_python_image_tag_file=test_python_image_tag_file,
        test_app_image=test_app_image,
        test_data_path=test_data_path,
        test_extra_files=test_extra_files,
        test_food_inputs_path=test_food_inputs_path,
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
        f'test_queue_path = "{settings.test_queue_path}"',
        f'test_python_image = "{settings.test_python_image}"',
    ]
    if settings.test_python_image_tag_file:
        lines.append(f'test_python_image_tag_file = "{settings.test_python_image_tag_file}"')
    if settings.test_app_image:
        lines.append(f'test_app_image = "{settings.test_app_image}"')
    if settings.test_data_path:
        lines.append(f'test_data_path = "{settings.test_data_path.as_posix()}"')
    if settings.test_extra_files:
        joined = ", ".join(f'"{item}"' for item in settings.test_extra_files)
        lines.append(f"test_extra_files = [{joined}]")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_real_git_repo(repo_dir: Path) -> str:
    """Create a tiny real local git repository in tmp_path and return its commit SHA."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_auth.py").write_text("def test_ok():\n    assert True\n")
    (repo_dir / "mobile" / "test").mkdir(parents=True)
    (repo_dir / "mobile" / "test" / "home_test.dart").write_text("void main() {}\n")

    def git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
            shell=False,
        )
        return res.stdout.strip()

    git("init")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test-user")
    git("add", ".")
    git("commit", "-m", "Initial commit")
    return git("rev-parse", "HEAD")


def _extract_enqueued_request(ssh_command: str) -> dict[str, Any]:
    marker = "enqueue --request "
    idx = ssh_command.index(marker) + len(marker)
    raw_token = shlex.split(ssh_command[idx:])[0]
    return json.loads(raw_token)


# ---------------------------------------------------------------------------
# Path formatting, owner, validation, and mixed kinds
# ---------------------------------------------------------------------------


def test_remote_path_helpers() -> None:
    assert quote_remote_path("~/.release-runner") == '"$HOME"/.release-runner'
    assert quote_remote_path("/opt/queue dir") == "'/opt/queue dir'"
    assert format_scp_remote_path("~/.release-runner/incoming/a.tar.gz") == (
        ".release-runner/incoming/a.tar.gz"
    )
    assert format_scp_remote_path("/var/queue/a.tar.gz") == "/var/queue/a.tar.gz"


def test_owner_missing_and_env_fallback(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with pytest.raises(TestQueueError, match="Owner is required"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["tests/test_a.py"],
            label="smoke",
            owner=None,
            full=None,
            env={},
        )

    prepared = prepare_run(
        settings,
        commit="a1b2c3d",
        files=["tests/test_a.py"],
        label="smoke",
        owner=None,
        full=None,
        env={OWNER_ENV_VAR: "alice"},
    )
    assert prepared.owner == "alice"


def test_validation_rejects_mixed_kinds_missing_app_image_and_bad_files(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, test_app_image=None)

    with pytest.raises(TestQueueError, match="two separate runs"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["tests/test_a.py", "mobile/test/home_test.dart"],
            label="mixed",
            owner="alice",
            full=None,
        )

    with pytest.raises(TestQueueError, match="test_app_image"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["mobile/test/home_test.dart"],
            label="app-run",
            owner="alice",
            full=None,
        )

    with pytest.raises(TestQueueError, match="Cannot specify test files together with --full"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["tests/test_a.py"],
            label="both",
            owner="alice",
            full="python",
        )

    with pytest.raises(TestQueueError, match="Specify one or more test files"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=[],
            label="neither",
            owner="alice",
            full=None,
        )

    with pytest.raises(TestQueueError, match="Invalid test file"):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["-k"],
            label="opt",
            owner="alice",
            full=None,
        )

    with pytest.raises(TestQueueError, match="\\.\\."):
        prepare_run(
            settings,
            commit="a1b2c3d",
            files=["tests/../secret.py"],
            label="dotdot",
            owner="alice",
            full=None,
        )


def test_app_prefix_removed_in_prepared_run(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    prepared = prepare_run(
        settings,
        commit="a1b2c3d",
        files=["mobile/test/widgets/home_test.dart"],
        label="app-sub",
        owner="alice",
        full=None,
    )
    assert prepared.kind == "app"
    assert prepared.git_paths == ("mobile/test/widgets/home_test.dart",)
    assert prepared.remote_tests == ("test/widgets/home_test.dart",)


# ---------------------------------------------------------------------------
# Commit resolution, missing files, extra files, and real git archive
# ---------------------------------------------------------------------------


def test_commit_unknown_then_found_after_fetch_and_not_found(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    rev_parse_calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            rev_parse_calls[0] += 1
            if rev_parse_calls[0] == 1:
                return CommandResult(argv=argv, returncode=128, stderr="unknown revision")
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "fetch"):
            return CommandResult(argv=argv, returncode=0)
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    tar_out = Path(item.removeprefix("--output="))
                    with tarfile.open(tar_out, "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps({"id": RUN_ID, "status": "waiting", "waiting_for": None}),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected: {argv}")

    fake = FakeRunner(command_handler=handler)
    rc = run_test_command(
        settings,
        fake,
        commit="a1b2c3d",
        files=["tests/test_auth.py"],
        label="auth-fix",
        owner="alice",
        full=None,
        wait=False,
    )
    assert rc == 0
    assert any(
        cmd.argv == ("git", "fetch", "--quiet", "origin", "+refs/heads/*:refs/remotes/origin/*")
        for cmd in fake.commands
    )
    assert rev_parse_calls[0] == 2

    # Not found even after fetch -> clear error.
    fake_missing = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0)
            if argv[:2] == ("git", "fetch")
            else CommandResult(argv=argv, returncode=128)
        )
    )
    with pytest.raises(TestQueueError, match="Commit deadbee was not found\\. Push it first\\."):
        run_test_command(
            settings,
            fake_missing,
            commit="deadbee",
            files=["tests/test_auth.py"],
            label="missing",
            owner="alice",
            full=None,
            wait=False,
        )


def test_missing_files_listed_together_in_one_message(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            if argv[-1].endswith("tests/ok.py"):
                return CommandResult(argv=argv, returncode=0)
            return CommandResult(argv=argv, returncode=1)
        return CommandResult(argv=argv, returncode=1)

    fake = FakeRunner(command_handler=handler)
    with pytest.raises(TestQueueError) as exc_info:
        run_test_command(
            settings,
            fake,
            commit="a1b2c3d",
            files=["tests/ok.py", "tests/missing_a.py::test_x", "tests/missing_b.py"],
            label="check-files",
            owner="alice",
            full=None,
            wait=False,
        )
    msg = str(exc_info.value)
    assert "tests/missing_a.py" in msg
    assert "tests/missing_b.py" in msg
    assert "tests/ok.py" not in msg


def test_extra_files_in_real_archive_and_missing_extra_file_stops_before_upload(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "MAYOS"
    sha = _make_real_git_repo(repo_dir)
    data_dir = tmp_path / "private_data"
    (data_dir / "fixtures").mkdir(parents=True)
    (data_dir / "fixtures" / "secret.json").write_text('{"k": 1}\n', encoding="utf-8")

    # Missing extra file stops BEFORE any git/scp/ssh command runs.
    bad_settings = _make_settings(
        tmp_path,
        mayos_path=repo_dir,
        test_data_path=data_dir,
        test_extra_files=("fixtures/does_not_exist.json",),
    )
    fake_bad = FakeRunner()
    with pytest.raises(TestQueueError, match="does_not_exist.json"):
        run_test_command(
            bad_settings,
            fake_bad,
            commit=sha[:8],
            files=["tests/test_auth.py"],
            label="bad-extra",
            owner="alice",
            full=None,
            wait=False,
        )
    assert fake_bad.commands == []

    # Present extra file is packed into the uploaded .tar.gz at the same relative path.
    good_settings = _make_settings(
        tmp_path,
        mayos_path=repo_dir,
        test_data_path=data_dir,
        test_extra_files=("fixtures/secret.json",),
    )
    real_runner = SubprocessRunner()
    archived_members: list[str] = []

    def hybrid_handler(argv: tuple[str, ...], cwd: Path | None, timeout: float) -> CommandResult:
        if argv[0] == "git":
            return real_runner.run(argv, cwd=cwd, timeout=timeout)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            local_gz = Path(argv[-2])
            with tarfile.open(local_gz, "r:gz") as tf:
                archived_members.extend(tf.getnames())
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps({"id": RUN_ID, "status": "waiting", "waiting_for": None}),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake_good = FakeRunner(command_handler=hybrid_handler)
    rc = run_test_command(
        good_settings,
        fake_good,
        commit=sha[:8],
        files=["tests/test_auth.py"],
        label="with-extra",
        owner="alice",
        full=None,
        wait=False,
    )
    assert rc == 0
    assert "tests/test_auth.py" in archived_members
    assert "fixtures/secret.json" in archived_members


# ---------------------------------------------------------------------------
# Worker install skip, upload failure, enqueue failure cleanup, shell quoting
# ---------------------------------------------------------------------------


def test_worker_upload_skipped_when_present_and_shell_quoting_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    test_node = "tests/test_auth.py::TestLogin::test_case[a 1, b 2]"
    enqueued_cmds: list[str] = []

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    with tarfile.open(Path(item.removeprefix("--output=")), "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            # Only archive should be uploaded, never server_queue.py!
            assert "server_queue" not in argv[-1]
            assert ".release-runner/incoming/" in argv[-1]
            assert "~/" not in argv[-1]
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            enqueued_cmds.append(argv[-1])
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps({"id": RUN_ID, "status": "waiting", "waiting_for": "test lock"}),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    rc = run_test_command(
        settings,
        fake,
        commit="a1b2c3d",
        files=[test_node],
        label="auth-fix",
        owner="alice",
        full=None,
        wait=False,
    )
    assert rc == 0
    scp_cmds = [cmd for cmd in fake.commands if cmd.argv[0] == "scp"]
    assert len(scp_cmds) == 1
    payload = _extract_enqueued_request(enqueued_cmds[0])
    assert payload["tests"] == [test_node]
    out = capsys.readouterr().out
    assert RUN_ID in out
    assert "Waiting for: test lock" in out
    assert f"release-runner test watch {RUN_ID}" in out


def test_failed_upload_never_enqueues_and_failed_enqueue_removes_upload(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    # Case 1: scp archive upload fails -> enqueue is NEVER called.
    def fail_scp_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    with tarfile.open(Path(item.removeprefix("--output=")), "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=1, stderr="connection lost")
        return CommandResult(argv=argv, returncode=1)

    fake1 = FakeRunner(command_handler=fail_scp_handler)
    with pytest.raises(TestQueueError, match="Could not upload test archive"):
        run_test_command(
            settings,
            fake1,
            commit="a1b2c3d",
            files=["tests/test_auth.py"],
            label="up-fail",
            owner="alice",
            full=None,
            wait=False,
        )
    assert not any("enqueue --request" in cmd.argv[-1] for cmd in fake1.commands)

    # Case 2: enqueue fails -> uploaded archive is removed on server.
    def fail_enq_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    with tarfile.open(Path(item.removeprefix("--output=")), "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            return CommandResult(argv=argv, returncode=2, stderr="Error: disk full")
        if argv[0] == "ssh" and "rm -f" in argv[-1]:
            return CommandResult(argv=argv, returncode=0)
        return CommandResult(argv=argv, returncode=1)

    fake2 = FakeRunner(command_handler=fail_enq_handler)
    with pytest.raises(TestQueueError, match="disk full"):
        run_test_command(
            settings,
            fake2,
            commit="a1b2c3d",
            files=["tests/test_auth.py"],
            label="enq-fail",
            owner="alice",
            full=None,
            wait=False,
        )
    rm_cmds = [cmd for cmd in fake2.commands if cmd.argv[0] == "ssh" and "rm -f" in cmd.argv[-1]]
    assert len(rm_cmds) == 1
    assert ".tar.gz.part" in rm_cmds[0].argv[-1]


# ---------------------------------------------------------------------------
# Watch: exit codes, progress throttling, resume every 10th poll, disconnect, Ctrl+C
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "expected_rc"),
    [
        ("passed", 0),
        ("failed", 1),
        ("stopped", 3),
        ("never_started", 4),
    ],
)
def test_watch_exit_codes_and_summary_lines(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    result: str,
    expected_rc: int,
) -> None:
    settings = _make_settings(tmp_path)
    view = {
        "id": RUN_ID,
        "status": "finished",
        "result": result,
        "reason": f"Reason for {result}.",
        "done": 3,
        "total": 3,
        "failures": ["FAILED tests/a.py::t1 :: boom"] if result == "failed" else [],
        "last_test": "tests/a.py::t3",
        "waiting_for": None,
    }
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=0, stdout=json.dumps(view)
        )
    )
    rc = watch_run(settings, fake, RUN_ID, clock=FakeClock())
    assert rc == expected_rc
    out = capsys.readouterr().out
    assert f"Result: {result}" in out
    assert f"Reason: Reason for {result}." in out
    assert "Last finished test: tests/a.py::t3" in out


def test_watch_calls_resume_every_10th_poll_and_throttles_progress(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    show_calls = [0]
    resume_calls = [0]

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        cmd = argv[-1]
        if " resume" in cmd:
            resume_calls[0] += 1
            return CommandResult(argv=argv, returncode=0, stdout="Worker is already running.\n")
        show_calls[0] += 1
        n = show_calls[0]
        if n <= 10:
            payload = {
                "id": RUN_ID,
                "status": "running",
                "result": None,
                "reason": None,
                "done": n,
                "total": 20,
                "failures": ["FAILED tests/a.py::t2 :: bad"] if n >= 2 else [],
                "last_test": f"tests/a.py::t{n}",
                "waiting_for": None,
            }
            return CommandResult(argv=argv, returncode=0, stdout=json.dumps(payload))
        done_payload = {
            "id": RUN_ID,
            "status": "finished",
            "result": "failed",
            "reason": "1 failure.",
            "done": 20,
            "total": 20,
            "failures": ["FAILED tests/a.py::t2 :: bad"],
            "last_test": "tests/a.py::t20",
            "waiting_for": None,
        }
        return CommandResult(argv=argv, returncode=0, stdout=json.dumps(done_payload))

    fake = FakeRunner(command_handler=handler)
    rc = watch_run(settings, fake, RUN_ID, clock=FakeClock())
    assert rc == 1
    assert resume_calls[0] == 1
    out = capsys.readouterr().out
    # Failure line printed only once during polling (plus once in final summary).
    assert out.count("Failure: FAILED tests/a.py::t2 :: bad") == 1
    # Progress printed at most once a minute across 10 polls (150s -> 3 progress lines).
    progress_lines = [line for line in out.splitlines() if line.startswith("Progress: ")]
    assert len(progress_lines) == 3


def test_watch_reconnects_gives_up_handles_server_error_and_ctrl_c(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)

    # 1. Reconnects after SSH 255 and prints lost connection once.
    attempts = [0]

    def reconnect_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        attempts[0] += 1
        if attempts[0] <= 2:
            return CommandResult(argv=argv, returncode=255, stderr="Connection closed")
        return CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps(
                {
                    "id": RUN_ID,
                    "status": "finished",
                    "result": "passed",
                    "reason": None,
                    "done": 1,
                    "total": 1,
                    "failures": [],
                    "last_test": "tests/a.py::t1",
                    "waiting_for": None,
                }
            ),
        )

    rc = watch_run(
        settings,
        FakeRunner(command_handler=reconnect_handler),
        RUN_ID,
        clock=FakeClock(),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert out.count("Lost connection to the server; the run goes on there. Trying again.") == 1

    # 2. Gives up after 30 minutes of timeouts -> exit code 5.
    timeout_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=124, stderr="timed out", timed_out=True
        )
    )
    rc_timeout = watch_run(settings, timeout_runner, RUN_ID, clock=FakeClock())
    assert rc_timeout == 5
    assert "30 minutes" in capsys.readouterr().err

    # 3. Unknown run id (server exit code 2) ends immediately with exit code 2.
    unknown_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=2, stderr=f"Error: Run not found: {RUN_ID}."
        )
    )
    clock_unknown = FakeClock()
    rc_unknown = watch_run(settings, unknown_runner, RUN_ID, clock=clock_unknown)
    assert rc_unknown == 2
    assert clock_unknown.sleeps == []
    assert "Run not found" in capsys.readouterr().err

    # 4. Ctrl+C returns 130 and prints how to watch again.
    running_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv,
            returncode=0,
            stdout=json.dumps(
                {
                    "id": RUN_ID,
                    "status": "running",
                    "result": None,
                    "reason": None,
                    "done": 1,
                    "total": 10,
                    "failures": [],
                    "last_test": "tests/a.py::t1",
                    "waiting_for": None,
                }
            ),
        )
    )
    rc_int = watch_run(settings, running_runner, RUN_ID, clock=FakeClock(interrupt_on_sleep=1))
    assert rc_int == 130
    int_out = capsys.readouterr().out
    assert "goes on on the server" in int_out
    assert f"release-runner test watch {RUN_ID}" in int_out


# ---------------------------------------------------------------------------
# List, stop, and --dry-run across all test subcommands
# ---------------------------------------------------------------------------


def test_list_with_and_without_queue_and_stop_passthrough(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config_file(tmp_path / "config.toml", settings)

    # No queue installed yet.
    no_queue_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=0, stdout="NO_QUEUE\n"
        )
    )
    assert main(["--config", str(cfg), "test", "list"], runner=no_queue_runner) == 0
    assert "No test queue on the server yet." in capsys.readouterr().out

    # Queue with one running and one waiting run.
    list_payload = {
        "runs": [
            {
                "id": RUN_ID,
                "owner": "alice",
                "status": "running",
                "result": None,
                "done": 123,
                "total": 900,
                "failures": ["FAILED tests/a.py::t1 :: bad"],
                "started_at": "2026-12-21T12:00:00Z",
                "last_test": "tests/a.py::t123",
                "waiting_for": None,
            }
        ],
        "worker_alive": True,
        "free_bytes": 42 * 1024**3,
    }
    list_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=0, stdout=json.dumps(list_payload)
        )
    )
    assert main(["--config", str(cfg), "test", "list"], runner=list_runner) == 0
    out = capsys.readouterr().out
    assert "123 of 900" in out
    assert "42.0 GiB" in out
    assert "Worker: alive" in out

    # Stop passes through server exit code and stderr.
    stop_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=2, stderr="Error: Only the run owner (alice) can stop this run."
        )
    )
    rc_stop = main(
        ["--config", str(cfg), "test", "stop", RUN_ID, "--owner", "bob"],
        runner=stop_runner,
    )
    assert rc_stop == 2
    assert "Only the run owner (alice)" in capsys.readouterr().err

    # Invalid run id rejected locally before SSH.
    bad_runner = FakeRunner()
    rc_bad = main(["--config", str(cfg), "test", "show", "../bad"], runner=bad_runner)
    assert rc_bad == 2
    assert bad_runner.commands == []


@pytest.mark.parametrize(
    "argv_suffix",
    [
        ["test", "run", "a1b2c3d", "tests/test_a.py", "--label", "smoke", "--owner", "alice"],
        ["test", "list"],
        ["test", "show", RUN_ID],
        ["test", "watch", RUN_ID],
        ["test", "stop", RUN_ID, "--owner", "alice"],
        ["test", "resume"],
    ],
)
def test_all_test_subcommands_support_dry_run_before_and_after(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_suffix: list[str],
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config_file(tmp_path / "config.toml", settings)
    fake = FakeRunner()

    rc_before = main(["--config", str(cfg), "--dry-run", *argv_suffix], runner=fake)
    assert rc_before == 0
    assert "Dry run:" in capsys.readouterr().out

    rc_after = main(["--config", str(cfg), *argv_suffix, "--dry-run"], runner=fake)
    assert rc_after == 0
    assert "Dry run:" in capsys.readouterr().out

    assert fake.commands == []
    assert fake.http_calls == []


# ---------------------------------------------------------------------------
# Correction round 2 regression tests
# ---------------------------------------------------------------------------


def test_subprocess_runner_does_not_inherit_stdin() -> None:
    parent_script = (
        "import json, sys; "
        "from release_runner.runner import SubprocessRunner; "
        "child = SubprocessRunner().run("
        "[sys.executable, '-c', 'import sys; print(sys.stdin.read(), end=\"\")']); "
        "rest = sys.stdin.read(); "
        "print(json.dumps({'child': child.stdout, 'rest': rest}))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", parent_script],
        input="REMAINING_SCRIPT_LINE\n",
        capture_output=True,
        text=True,
        check=True,
        shell=False,
    )
    data = json.loads(completed.stdout)
    assert data["child"] == ""
    assert data["rest"] == "REMAINING_SCRIPT_LINE\n"


@pytest.mark.parametrize(
    ("enq_rc", "enq_timeout"),
    [
        (255, False),
        (124, True),
    ],
)
def test_enqueue_transport_failure_keeps_files_and_warns_user(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    enq_rc: int,
    enq_timeout: bool,
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config_file(tmp_path / "config.toml", settings)

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    with tarfile.open(Path(item.removeprefix("--output=")), "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            return CommandResult(
                argv=argv,
                returncode=enq_rc,
                stderr="Connection closed",
                timed_out=enq_timeout,
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    rc = main(
        [
            "--config",
            str(cfg),
            "test",
            "run",
            "a1b2c3d",
            "tests/test_auth.py",
            "--label",
            "drop-enq",
            "--owner",
            "alice",
        ],
        runner=fake,
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert (
        "Lost connection while queueing. The run may have started: "
        "check 'release-runner test list' before trying again."
    ) in err
    assert not any("rm -f" in cmd.argv[-1] for cmd in fake.commands)


def test_server_error_prefix_not_duplicated_except_stop_passthrough(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config_file(tmp_path / "config.toml", settings)

    # show: server returns "Error: Run not found..." -> no "Error: Error:".
    show_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=2, stderr=f"Error: Run not found: {RUN_ID}.\n"
        )
    )
    assert main(["--config", str(cfg), "test", "show", RUN_ID], runner=show_runner) == 2
    show_err = capsys.readouterr().err
    assert show_err.strip() == f"Error: Run not found: {RUN_ID}."
    assert "Error: Error:" not in show_err

    # watch: server returns "Error: Run not found..." -> no "Error: Error:".
    assert watch_run(settings, show_runner, RUN_ID, clock=FakeClock()) == 2
    watch_err = capsys.readouterr().err
    assert watch_err.strip() == f"Error: Run not found: {RUN_ID}."
    assert "Error: Error:" not in watch_err

    # stop: passes server stderr through unchanged.
    stop_runner = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv,
            returncode=2,
            stderr="Error: Only the run owner (alice) can stop this run.\n",
        )
    )
    assert (
        main(
            ["--config", str(cfg), "test", "stop", RUN_ID, "--owner", "bob"],
            runner=stop_runner,
        )
        == 2
    )
    stop_err = capsys.readouterr().err
    assert stop_err.strip() == "Error: Only the run owner (alice) can stop this run."


def test_upload_timeout_progress_message_and_ctrl_c_before_queue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert SCP_UPLOAD_TIMEOUT_SECONDS == 600.0
    settings = _make_settings(tmp_path)

    def ok_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "rev-parse"):
            return CommandResult(argv=argv, returncode=0, stdout=f"{SHA_A}\n")
        if argv[:2] == ("git", "cat-file"):
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "git" and "archive" in argv:
            for item in argv:
                if item.startswith("--output="):
                    with tarfile.open(Path(item.removeprefix("--output=")), "w"):
                        pass
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "PRESENT" in argv[-1]:
            return CommandResult(argv=argv, returncode=0, stdout="PRESENT\n")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps({"id": RUN_ID, "status": "waiting", "waiting_for": None}),
            )
        return CommandResult(argv=argv, returncode=1)

    fake_ok = FakeRunner(command_handler=ok_handler)
    rc = run_test_command(
        settings,
        fake_ok,
        commit="a1b2c3d",
        files=["tests/test_auth.py"],
        label="size-msg",
        owner="alice",
        full=None,
        wait=False,
    )
    assert rc == 0
    scp_cmds = [cmd for cmd in fake_ok.commands if cmd.argv[0] == "scp"]
    assert len(scp_cmds) == 1
    assert scp_cmds[0].timeout == 600.0
    out = capsys.readouterr().out
    assert "Uploading " in out
    assert " MB..." in out

    # Ctrl+C during upload prints "Cancelled. Nothing was queued." and returns 130.
    def interrupt_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "scp":
            raise KeyboardInterrupt
        return ok_handler(argv, _cwd, _t)

    rc_cancel = run_test_command(
        settings,
        FakeRunner(command_handler=interrupt_handler),
        commit="a1b2c3d",
        files=["tests/test_auth.py"],
        label="cancel-me",
        owner="alice",
        full=None,
        wait=False,
    )
    assert rc_cancel == 130
    assert "Cancelled. Nothing was queued." in capsys.readouterr().out


def _enqueue(settings: Settings, files: list[str]) -> dict[str, Any]:
    requests: list[dict[str, Any]] = []

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "git" and "archive" in argv:
            output = next(item for item in argv if item.startswith("--output="))
            with tarfile.open(Path(output.removeprefix("--output=")), "w"):
                pass
        if argv[0] == "ssh" and "enqueue --request" in argv[-1]:
            requests.append(_extract_enqueued_request(argv[-1]))
            view = {"id": RUN_ID, "status": "waiting", "waiting_for": "test lock"}
            return CommandResult(argv=argv, returncode=0, stdout=json.dumps(view))
        stdout = f"{SHA_A}\n" if argv[:2] == ("git", "rev-parse") else "PRESENT\n"
        return CommandResult(argv=argv, returncode=0, stdout=stdout)

    run_test_command(
        settings,
        FakeRunner(command_handler=handler),
        commit="a1b2c3d",
        files=files,
        label="meals",
        owner="alice",
        full=None,
        wait=False,
    )
    return requests[0]


def test_only_the_meal_check_gets_the_food_inputs(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, test_food_inputs_path="/srv/food")

    assert _enqueue(settings, ["tests/test_meal_check.py"])["food_inputs"] == "/srv/food"
    assert "food_inputs" not in _enqueue(settings, ["tests/test_auth.py"])
    with pytest.raises(TestQueueError, match="on its own"):
        _enqueue(settings, ["tests/test_meal_check.py", "tests/test_auth.py"])
    with pytest.raises(TestQueueError, match="test_food_inputs_path"):
        _enqueue(_make_settings(tmp_path), ["tests/test_meal_check.py"])
