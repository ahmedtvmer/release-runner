"""Tests for release_runner.runner."""

from __future__ import annotations

import sys
import urllib.error
from pathlib import Path

import pytest

from release_runner.runner import (
    SubprocessRunner,
    run_gh,
    run_git,
    run_mayos_script,
    run_ssh,
)
from tests.fakes import FakeRunner


def test_subprocess_runner_captures_output() -> None:
    runner = SubprocessRunner()
    result = runner.run([sys.executable, "-c", "print('hello')"], timeout=5.0)
    assert result.ok
    assert result.stdout.strip() == "hello"
    assert result.timed_out is False


def test_subprocess_runner_replaces_invalid_utf8_bytes() -> None:
    runner = SubprocessRunner()
    code = "import sys; sys.stdout.buffer.write(b'ok\\xff\\xfe\\n')"
    result = runner.run([sys.executable, "-c", code], timeout=5.0)
    assert result.ok
    assert result.stdout.startswith("ok")
    assert "\ufffd" in result.stdout


def test_subprocess_runner_enforces_timeout() -> None:
    runner = SubprocessRunner()
    result = runner.run([sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.1)
    assert not result.ok
    assert result.timed_out is True
    assert result.returncode == 124


def test_subprocess_runner_handles_missing_binary() -> None:
    runner = SubprocessRunner()
    result = runner.run(["definitely-not-a-real-binary-xyz"], timeout=5.0)
    assert not result.ok
    assert result.returncode == 127
    assert result.stderr


def test_subprocess_runner_http_get_handles_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(*_args: object, **_kwargs: object) -> object:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    runner = SubprocessRunner()
    result = runner.http_get("https://api.example.invalid/readyz", timeout=1.0)
    assert not result.ok
    assert result.status is None
    assert result.error is not None


def test_command_helpers_build_expected_argvs(tmp_path: Path) -> None:
    fake = FakeRunner()
    run_gh(fake, ["issue", "view", "1109"], timeout=7.0)
    run_git(fake, ["status", "--short"], cwd=tmp_path, timeout=6.0)
    run_ssh(fake, "deploy@203.0.113.10", "echo ok", timeout=8.0, connect_timeout=4)
    run_mayos_script(fake, tmp_path, "deploy/deploy_server.sh", ["staging", "status"], timeout=9.0)

    assert [c.argv for c in fake.commands] == [
        ("gh", "issue", "view", "1109"),
        ("git", "status", "--short"),
        (
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=4",
            "deploy@203.0.113.10",
            "echo ok",
        ),
        ("bash", (tmp_path / "deploy/deploy_server.sh").as_posix(), "staging", "status"),
    ]
    assert fake.commands[1].cwd == tmp_path
    assert fake.commands[3].cwd == tmp_path
