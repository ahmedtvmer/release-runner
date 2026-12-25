"""Unit tests for release_runner.stage and ``release-runner stage`` CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from release_runner.cli import main
from release_runner.config import Settings
from release_runner.runner import CommandResult, HttpResult
from release_runner.stage import (
    STAGE_GIT_TIMEOUT_SECONDS,
    StageError,
    drop_from_queue,
    record_review,
    stage_commit,
)
from release_runner.stage_state import (
    QueueEntry,
    StageCurrent,
    StageLock,
    StageState,
    StageStateError,
    load_stage_state,
    log_file_path,
    save_stage_state,
)
from tests.fakes import FakeRunner, is_queue_list, logic_run, queue_list_result

SHA_NEW = "1a2b3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d"
SHA_OLD = "9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e7d6c"
SHA_Q1 = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SHA_Q2 = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
SHA_HEAD_DETACHED = "cccccccccccccccccccccccccccccccccccccccc"


class FakeClock:
    def __init__(self, *, interrupt_on_sleep: int | None = None) -> None:
        self._now = 100.0
        self.sleeps: list[float] = []
        self._interrupt_on_sleep = interrupt_on_sleep

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        if self._interrupt_on_sleep is not None and len(self.sleeps) == self._interrupt_on_sleep:
            raise KeyboardInterrupt
        self._now += seconds


def _make_settings(
    tmp_path: Path,
    *,
    stage_server_path: Path | None = None,
    stage_web_path: Path | None = None,
    checklist_dir: Path | None = None,
    stage_web_shell: tuple[str, ...] = ("wsl", "-e", "bash"),
    stage_web_branch: str = "staging",
    staging_api_url: str = "https://staging-api.example.invalid",
    staging_web_url: str = "https://staging-app.example.invalid",
) -> Settings:
    return Settings(
        mayos_path=tmp_path / "MAYOS",
        ssh_target="deploy@203.0.113.10",
        prod_api_url="https://api.example.invalid",
        staging_api_url=staging_api_url,
        prod_web_url="https://app.example.invalid",
        staging_web_url=staging_web_url,
        github_repo="owner/repo",
        test_lock_path="/tmp/mayos-test.lock",
        release_log_path=tmp_path / "state" / "releases.jsonl",
        stage_server_path=stage_server_path or (tmp_path / "MAYOS-stage-server"),
        stage_web_path=stage_web_path or (tmp_path / "MAYOS-stage-web"),
        stage_web_shell=stage_web_shell,
        checklist_dir=checklist_dir or (tmp_path / "checklists"),
        stage_state_dir=tmp_path / "state",
        stage_web_branch=stage_web_branch,
    )


def _write_config_file(path: Path, settings: Settings) -> Path:
    shell_items = ", ".join(f'"{item}"' for item in settings.stage_web_shell)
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
        f"stage_web_shell = [{shell_items}]",
        f'stage_web_branch = "{settings.stage_web_branch}"',
    ]
    if settings.stage_server_path is not None:
        lines.append(f'stage_server_path = "{settings.stage_server_path.as_posix()}"')
    if settings.stage_web_path is not None:
        lines.append(f'stage_web_path = "{settings.stage_web_path.as_posix()}"')
    if settings.checklist_dir is not None:
        lines.append(f'checklist_dir = "{settings.checklist_dir.as_posix()}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _all_green_gh() -> str:
    return json.dumps(
        {
            "check_runs": [
                {
                    "name": "Production Image Smoke Test",
                    "status": "completed",
                    "conclusion": "success",
                },
                {"name": "Lint", "status": "completed", "conclusion": "success"},
                {"name": "Mobile Tests", "status": "completed", "conclusion": "success"},
                {
                    "name": "Unit, Concurrency & Telemetry Tests",
                    "status": "completed",
                    "conclusion": "success",
                },
            ]
        }
    )


def _build_stage_handler(
    settings: Settings,
    *,
    sha: str = SHA_NEW,
    server_branch: str | None = "main",
    web_branch: str | None = None,
    web_detached_sha: str = SHA_HEAD_DETACHED,
    dirty_paths: set[Path] | None = None,
    untracked_after: dict[Path, list[str]] | None = None,
    server_deploy_rc: int = 0,
    server_deploy_stderr: str = "",
    web_deploy_rc: int = 0,
    web_deploy_stderr: str = "",
    staging_status_out: str = (
        "Staging running: true\n"
        "Auto-stops: 2026-12-22T22:00:00Z (next 15-minute timer check)\n"
    ),
    ancestors: set[tuple[str, str]] | None = None,
    gh_issues: dict[int, dict[str, Any]] | None = None,
    queue_runs: list[dict[str, Any]] | None = None,
) -> Any:
    dirty_set = dirty_paths or set()
    untracked_map = untracked_after or {}
    ancestor_pairs = ancestors or set()
    issues_map = gh_issues or {12: {"title": "Fix login"}}
    restored_paths: set[Path] = set()

    def handler(argv: tuple[str, ...], cwd: Path | None, _timeout: float) -> CommandResult:
        if is_queue_list(argv):
            return queue_list_result(argv, [logic_run(sha)] if queue_runs is None else queue_runs)

        if argv[0] == "gh" and argv[1] == "api":
            if "/check-runs" in argv[2]:
                return CommandResult(argv=argv, returncode=0, stdout=_all_green_gh())
            if "/issues/" in argv[2]:
                num = int(argv[2].rsplit("/", 1)[-1])
                if num in issues_map:
                    return CommandResult(
                        argv=argv, returncode=0, stdout=json.dumps(issues_map[num])
                    )
                return CommandResult(argv=argv, returncode=1, stderr="Not Found")

        if argv[:2] == ("git", "rev-parse"):
            spec = argv[-1]
            if spec == "HEAD":
                return CommandResult(argv=argv, returncode=0, stdout=f"{web_detached_sha}\n")
            if spec.endswith("^{commit}"):
                return CommandResult(argv=argv, returncode=0, stdout=f"{sha}\n")

        if argv[:2] == ("git", "status") and "--porcelain" in argv:
            if cwd in dirty_set:
                return CommandResult(argv=argv, returncode=0, stdout=" M dirty.py\n")
            if cwd in restored_paths and cwd in untracked_map:
                lines = "\n".join(f"?? {name}" for name in untracked_map[cwd]) + "\n"
                return CommandResult(argv=argv, returncode=0, stdout=lines)
            return CommandResult(argv=argv, returncode=0, stdout="")

        if argv[:2] == ("git", "symbolic-ref"):
            if cwd == settings.stage_server_path and server_branch is not None:
                return CommandResult(argv=argv, returncode=0, stdout=f"{server_branch}\n")
            if cwd == settings.stage_web_path and web_branch is not None:
                return CommandResult(argv=argv, returncode=0, stdout=f"{web_branch}\n")
            return CommandResult(argv=argv, returncode=1, stderr="")

        if argv[:2] == ("git", "checkout"):
            if "--force" in argv and cwd is not None:
                restored_paths.add(cwd)
            return CommandResult(argv=argv, returncode=0)

        if argv[:3] == ("git", "merge-base", "--is-ancestor"):
            return CommandResult(
                argv=argv,
                returncode=0 if (argv[3], argv[4]) in ancestor_pairs else 1,
            )

        if argv[0] == "bash" and "deploy_server.sh" in argv[1]:
            if argv[2:] == ("staging", "up"):
                return CommandResult(
                    argv=argv, returncode=server_deploy_rc, stderr=server_deploy_stderr
                )
            if argv[2:] == ("staging", "status"):
                return CommandResult(argv=argv, returncode=0, stdout=staging_status_out)

        if argv[0] == "env" and argv[-1] == "scripts/deploy_web.sh":
            return CommandResult(argv=argv, returncode=web_deploy_rc, stderr=web_deploy_stderr)

        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv} in {cwd}")

    return handler


def test_stage_success_exact_argv_cwd_env_restores_branch_and_detached_and_logs(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    handler = _build_stage_handler(
        settings,
        server_branch="main",
        web_branch=None,
        web_detached_sha=SHA_HEAD_DETACHED,
        untracked_after={settings.stage_web_path: ["build_tmp.log"]},
    )
    fake = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_NEW}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}",
                status=200,
                body=json.dumps(
                    {
                        "commit": SHA_NEW,
                        "api_base_url": f"{settings.staging_api_url}/",
                        "dirty": True,
                    }
                ),
            ),
        },
        command_handler=handler,
    )

    rc = stage_commit(
        settings,
        fake,
        commit=SHA_NEW[:8],
        label="auth-fix",
        tickets="12",
        clock=FakeClock(),
        date_str="2026-12-22",
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert f"{settings.staging_web_url}/app/" in captured.out
    assert "2026-12-22T22:00:00Z" in captured.out
    assert "release-runner stage --reviewed ok" in captured.out
    assert "dirty=true" in captured.err
    assert "build_tmp.log" in captured.err

    # Verify exact server and web argv, cwd, and env items.
    server_cmds = [
        c for c in fake.commands if c.argv[0] == "bash" and "deploy_server.sh" in c.argv[1]
    ]
    assert server_cmds[0].argv == (
        "bash",
        (settings.stage_server_path / "deploy/deploy_server.sh").as_posix(),
        "staging",
        "up",
    )
    assert server_cmds[0].cwd == settings.stage_server_path
    assert server_cmds[0].timeout == 1800.0

    web_cmds = [c for c in fake.commands if c.argv[0] == "env"]
    assert len(web_cmds) == 1
    assert web_cmds[0].argv == (
        "env",
        "PAGES_BRANCH=staging",
        f"MAYOS_API_BASE_URL={settings.staging_api_url}",
        "wsl",
        "-e",
        "bash",
        "scripts/deploy_web.sh",
    )
    assert web_cmds[0].cwd == settings.stage_web_path
    assert web_cmds[0].timeout == 2400.0

    # Verify checkouts were restored (branch for server, detached sha for web).
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake.commands
    )
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "--detach", SHA_HEAD_DETACHED)
        and c.cwd == settings.stage_web_path
        for c in fake.commands
    )

    # Verify state and log.
    state = load_stage_state(settings.stage_state_dir)
    assert state.current is not None
    assert state.current.state == "waiting_for_check"
    assert state.current.server_commit == SHA_NEW
    assert state.current.web_commit == SHA_NEW
    log_lines = log_file_path(settings.stage_state_dir).read_text(encoding="utf-8").splitlines()
    log_entries = [json.loads(line) for line in log_lines]
    assert log_entries[-1]["event"] == "staged"
    assert log_entries[-1]["server_commit"] == SHA_NEW
    assert log_entries[-1]["web_commit"] == SHA_NEW


def test_stage_refuses_missing_settings_and_production_urls(tmp_path: Path) -> None:
    missing_srv = Settings(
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
    with pytest.raises(StageError, match="stage_server_path"):
        stage_commit(missing_srv, FakeRunner(), commit=SHA_NEW[:8])

    same_api = _make_settings(tmp_path, staging_api_url="https://api.example.invalid")
    with pytest.raises(StageError, match="staging_api_url"):
        stage_commit(same_api, FakeRunner(), commit=SHA_NEW[:8])

    same_web = _make_settings(tmp_path, staging_web_url="https://app.example.invalid")
    with pytest.raises(StageError, match="staging_web_url"):
        stage_commit(same_web, FakeRunner(), commit=SHA_NEW[:8])


def test_dirty_web_checkout_refused_before_server_deploy_starts(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        command_handler=_build_stage_handler(settings, dirty_paths={settings.stage_web_path})
    )
    with pytest.raises(StageError, match="has uncommitted changes"):
        stage_commit(settings, fake, commit=SHA_NEW[:8], clock=FakeClock())
    assert not any("deploy_server.sh" in " ".join(c.argv) for c in fake.commands)


def test_server_failure_stops_before_web_and_restores_checkouts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        http_responses={},
        command_handler=_build_stage_handler(
            settings,
            server_deploy_rc=1,
            server_deploy_stderr="line1\nboom on server\n",
            staging_status_out="Staging is off.\n",
        ),
    )
    rc = stage_commit(settings, fake, commit=SHA_NEW[:8], clock=FakeClock())
    assert rc == 1
    err = capsys.readouterr().err
    assert "boom on server" in err
    assert "Staging is split" not in err
    assert "server: off" in err
    assert "web:    unknown" in err
    assert not any(c.argv[0] == "env" for c in fake.commands)
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake.commands
    )
    state = load_stage_state(settings.stage_state_dir)
    assert state.current is not None and state.current.state == "failed"


def test_web_failure_reports_split_staging_and_restores_checkouts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    fake = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_NEW}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}",
                status=200,
                body=json.dumps({"commit": SHA_OLD, "api_base_url": settings.staging_api_url}),
            ),
        },
        command_handler=_build_stage_handler(
            settings, web_deploy_rc=1, web_deploy_stderr="flutter build failed\n"
        ),
    )
    rc = stage_commit(settings, fake, commit=SHA_NEW[:8], clock=FakeClock())
    assert rc == 1
    err = capsys.readouterr().err
    assert "Staging is split. The web deploy failed." in err
    assert f"server: {SHA_NEW[:8]} (new)" in err
    assert f"web:    {SHA_OLD[:8]} (old)" in err
    state = load_stage_state(settings.stage_state_dir)
    assert state.current is not None
    assert state.current.state == "failed"
    assert state.current.server_commit == SHA_NEW
    assert state.current.web_commit == SHA_OLD


def test_keyboard_interrupt_restores_checkouts_and_leaves_deploying_exit_130(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    # Server deploy succeeds, live check sleeps -> KeyboardInterrupt on sleep #1.
    fake = FakeRunner(
        http_responses={},
        command_handler=_build_stage_handler(settings),
    )
    rc = stage_commit(
        settings,
        fake,
        commit=SHA_NEW[:8],
        clock=FakeClock(interrupt_on_sleep=1),
    )
    assert rc == 130
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake.commands
    )
    state = load_stage_state(settings.stage_state_dir)
    assert state.current is not None and state.current.state == "deploying"


def test_queue_rules_waiting_re_stage_ancestors_reviewed_drop_and_interrupted_deploying(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)

    # 1. waiting_for_check with different commit -> queued (exit 3), repeat keeps place.
    save_stage_state(
        settings.stage_state_dir,
        StageState(
            current=StageCurrent(
                commit=SHA_OLD,
                label="old",
                state="waiting_for_check",
                deployed_at="2026-12-22T09:00:00Z",
            )
        ),
    )
    fake_q = FakeRunner(command_handler=_build_stage_handler(settings, sha=SHA_Q1))
    assert stage_commit(settings, fake_q, commit=SHA_Q1[:8], label="q1", clock=FakeClock()) == 3
    assert "2026-12-22T09:00:00Z" in capsys.readouterr().out
    assert stage_commit(settings, fake_q, commit=SHA_Q1[:8], label="q1-dup", clock=FakeClock()) == 3
    state = load_stage_state(settings.stage_state_dir)
    assert [e.commit for e in state.queue] == [SHA_Q1]

    # 2. Re-staging the same waiting_for_check commit is allowed.
    fake_same = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_OLD}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_OLD}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_OLD}",
                status=200,
                body=json.dumps({"commit": SHA_OLD, "api_base_url": settings.staging_api_url}),
            ),
        },
        command_handler=_build_stage_handler(settings, sha=SHA_OLD),
    )
    rc_same = stage_commit(
        settings, fake_same, commit=SHA_OLD[:8], tickets="12", clock=FakeClock()
    )
    assert rc_same == 0
    assert load_stage_state(settings.stage_state_dir).current.state == "waiting_for_check"

    # 3. --reviewed ok frees staging and prints next queued commit + command.
    assert record_review(settings, answer="ok", note="Looks great") == 0
    out = capsys.readouterr().out
    assert SHA_Q1[:8] in out
    assert f"release-runner stage {SHA_Q1}" in out

    # Reviewing again when not waiting_for_check refuses.
    with pytest.raises(StageError, match="waiting for a check"):
        record_review(settings, answer="ok")

    # 4. Staging is free, queue has SHA_Q1; non-ancestor SHA_Q2 is queued (exit 3) naming SHA_Q1.
    fake_non_anc = FakeRunner(
        command_handler=_build_stage_handler(settings, sha=SHA_Q2, ancestors=set())
    )
    rc_non_anc = stage_commit(
        settings, fake_non_anc, commit=SHA_Q2[:8], label="q2", clock=FakeClock()
    )
    assert rc_non_anc == 3
    assert SHA_Q1[:8] in capsys.readouterr().out

    # 5. Drop SHA_Q2 without git.
    assert drop_from_queue(settings, commit_prefix=SHA_Q2[:8]) == 0
    assert [e.commit for e in load_stage_state(settings.stage_state_dir).queue] == [SHA_Q1]

    # 6. Interrupted 'deploying' + SHA_NEW is descendant of SHA_Q1 -> notice, deploys, clears queue.
    save_stage_state(
        settings.stage_state_dir,
        StageState(
            current=StageCurrent(commit=SHA_OLD, label="old", state="deploying"),
            queue=(QueueEntry(commit=SHA_Q1, label="q1", queued_at="2026-12-22T09:05:00Z"),),
        ),
    )
    fake_anc = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_NEW}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}",
                status=200,
                body=json.dumps({"commit": SHA_NEW, "api_base_url": settings.staging_api_url}),
            ),
        },
        command_handler=_build_stage_handler(
            settings, sha=SHA_NEW, ancestors={(SHA_Q1, SHA_NEW)}
        ),
    )
    rc_anc = stage_commit(
        settings, fake_anc, commit=SHA_NEW[:8], tickets="12", clock=FakeClock()
    )
    assert rc_anc == 0
    assert "interrupted while deploying" in capsys.readouterr().out
    assert load_stage_state(settings.stage_state_dir).queue == ()


def test_lock_held_refuses_second_command(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    with (
        StageLock(settings.stage_state_dir),
        pytest.raises(StageError, match="Another stage command is running"),
    ):
        record_review(settings, answer="ok")


def test_stage_uses_queued_label_and_stage_git_timeout(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    save_stage_state(
        settings.stage_state_dir,
        StageState(
            current=StageCurrent(commit=SHA_OLD, label="old", state="ok"),
            queue=(
                QueueEntry(commit=SHA_NEW, label="queued-lbl", queued_at="2026-12-22T09:00:00Z"),
            ),
        ),
    )
    fake = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_NEW}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}",
                status=200,
                body=json.dumps({"commit": SHA_NEW, "api_base_url": settings.staging_api_url}),
            ),
        },
        command_handler=_build_stage_handler(settings, sha=SHA_NEW),
    )

    rc = stage_commit(
        settings,
        fake,
        commit=SHA_NEW[:8],
        label=None,
        tickets="12",
        clock=FakeClock(),
        date_str="2026-12-22",
    )
    assert rc == 0
    state = load_stage_state(settings.stage_state_dir)
    assert state.current is not None
    assert state.current.label == "queued-lbl"
    assert state.current.checklist is not None
    assert "staging-queued-lbl-2026-12-22.html" in state.current.checklist
    log_entry = json.loads(
        log_file_path(settings.stage_state_dir).read_text(encoding="utf-8").splitlines()[-1]
    )
    assert log_entry["label"] == "queued-lbl"

    stage_git_cmds = [
        c
        for c in fake.commands
        if c.argv[0] == "git" and c.cwd in {settings.stage_server_path, settings.stage_web_path}
    ]
    assert stage_git_cmds
    assert all(c.timeout == STAGE_GIT_TIMEOUT_SECONDS for c in stage_git_cmds)


def test_checkout_failure_and_interrupt_during_detach_still_restore_checkout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)
    base_handler = _build_stage_handler(settings, sha=SHA_NEW)

    def failing_detach(argv: tuple[str, ...], cwd: Path | None, timeout: float) -> CommandResult:
        if (
            argv[:3] == ("git", "checkout", "--quiet")
            and "--detach" in argv
            and "--force" not in argv
        ):
            return CommandResult(argv=argv, returncode=1, stderr="detach failed")
        return base_handler(argv, cwd, timeout)

    fake_fail = FakeRunner(command_handler=failing_detach)
    with pytest.raises(StageError, match="Could not detach"):
        stage_commit(settings, fake_fail, commit=SHA_NEW[:8], clock=FakeClock())
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake_fail.commands
    )

    def interrupt_detach(argv: tuple[str, ...], cwd: Path | None, timeout: float) -> CommandResult:
        if (
            argv[:3] == ("git", "checkout", "--quiet")
            and "--detach" in argv
            and "--force" not in argv
        ):
            raise KeyboardInterrupt
        return base_handler(argv, cwd, timeout)

    fake_int = FakeRunner(command_handler=interrupt_detach)
    rc = stage_commit(settings, fake_int, commit=SHA_NEW[:8], clock=FakeClock())
    assert rc == 130
    err = capsys.readouterr().err
    assert "Putting checkouts back" in err
    assert "deploying" not in err
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake_int.commands
    )


def test_state_write_error_before_and_after_deploy_and_in_review_drop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _make_settings(tmp_path)

    # 1. OSError creating state dir -> StageError (never raw OSError/StageStateError).
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    bad_settings = Settings(
        mayos_path=settings.mayos_path,
        ssh_target=settings.ssh_target,
        prod_api_url=settings.prod_api_url,
        staging_api_url=settings.staging_api_url,
        prod_web_url=settings.prod_web_url,
        staging_web_url=settings.staging_web_url,
        github_repo=settings.github_repo,
        test_lock_path=settings.test_lock_path,
        release_log_path=settings.release_log_path,
        stage_server_path=settings.stage_server_path,
        stage_web_path=settings.stage_web_path,
        checklist_dir=settings.checklist_dir,
        stage_state_dir=blocker / "state",
    )
    with pytest.raises(StageError, match="Could not open staging lock file"):
        record_review(bad_settings, answer="ok")
    with pytest.raises(StageError, match="Could not open staging lock file"):
        drop_from_queue(bad_settings, commit_prefix=SHA_NEW[:8])

    # 2. Save error before deploy (saving 'deploying') -> StageError, checkouts restored.
    def always_fail_save(_dir: Path, _state: StageState) -> None:
        raise StageStateError("disk full")

    monkeypatch.setattr("release_runner.stage.save_stage_state", always_fail_save)
    fake_pre = FakeRunner(command_handler=_build_stage_handler(settings, sha=SHA_NEW))
    with pytest.raises(StageError, match="disk full"):
        stage_commit(settings, fake_pre, commit=SHA_NEW[:8], clock=FakeClock())
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake_pre.commands
    )

    # 3. Save error AFTER successful deploy -> prints normal report + loud warning, exit 1,
    #    and checkouts are still restored.
    real_save = save_stage_state
    calls = [0]

    def fail_on_second_save(state_dir: Path, state: StageState) -> None:
        calls[0] += 1
        if calls[0] >= 2:
            raise StageStateError("disk full after deploy")
        real_save(state_dir, state)

    monkeypatch.setattr("release_runner.stage.save_stage_state", fail_on_second_save)
    fake_post = FakeRunner(
        http_responses={
            f"{settings.staging_api_url}/readyz": HttpResult(
                url=f"{settings.staging_api_url}/readyz",
                status=200,
                body=json.dumps({"commit": SHA_NEW}),
            ),
            f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}": HttpResult(
                url=f"{settings.staging_web_url}/app/build.json?v={SHA_NEW}",
                status=200,
                body=json.dumps({"commit": SHA_NEW, "api_base_url": settings.staging_api_url}),
            ),
        },
        command_handler=_build_stage_handler(settings, sha=SHA_NEW),
    )
    rc = stage_commit(
        settings,
        fake_post,
        commit=SHA_NEW[:8],
        tickets="12",
        clock=FakeClock(),
        date_str="2026-12-22",
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert f"Staging is ready for check: {SHA_NEW[:8]}" in captured.out
    assert "Could not save the staging record" in captured.err
    assert "waiting_for_check" in captured.err
    assert any(
        c.argv == ("git", "checkout", "--quiet", "--force", "main")
        and c.cwd == settings.stage_server_path
        for c in fake_post.commands
    )


def test_cli_stage_dry_run_and_exit_codes_and_arg_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config_file(tmp_path / "config.toml", settings)
    fake = FakeRunner()

    # Dry-run runs nothing and writes nothing for all three forms.
    assert main(["--config", str(cfg), "stage", SHA_NEW[:8], "--dry-run"], runner=fake) == 0
    assert main(["--config", str(cfg), "stage", "--reviewed", "ok", "--dry-run"], runner=fake) == 0
    assert (
        main(["--config", str(cfg), "stage", "--drop", SHA_NEW[:8], "--dry-run"], runner=fake) == 0
    )
    assert fake.commands == []
    assert fake.http_calls == []
    assert not settings.stage_state_dir.exists()
    assert not settings.checklist_dir.exists()

    # Invalid flag combinations -> exit 2.
    assert main(["--config", str(cfg), "stage"], runner=fake) == 2
    assert main(["--config", str(cfg), "stage", SHA_NEW[:8], "--reviewed", "ok"], runner=fake) == 2
    assert main(["--config", str(cfg), "stage", SHA_NEW[:8], "--note", "hi"], runner=fake) == 2
    assert (
        main(["--config", str(cfg), "stage", "--reviewed", "ok", "--label", "x"], runner=fake) == 2
    )
    assert (
        main(["--config", str(cfg), "stage", "--drop", SHA_NEW[:8], "--tickets", "1"], runner=fake)
        == 2
    )
    capsys.readouterr()
