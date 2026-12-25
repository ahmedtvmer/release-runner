"""Unit tests for release_runner.ship, rollback, rehearsal, resume, and CLI."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from release_runner.cli import main
from release_runner.config import Settings
from release_runner.release_log import ReleaseEntry, append_entry, read_entries
from release_runner.runner import CommandResult, HttpResult
from release_runner.ship import (
    DeployTarget,
    ShipError,
    build_staging_target,
    rollback_command,
    ship_approved,
    ship_preview,
    ship_rehearse,
    ship_resume,
    validate_target,
)
from release_runner.ship_checks import kept_web_build_dir
from release_runner.ship_state import (
    SHIP_LOCK_FILE,
    ShipPreview,
    ShipState,
    load_ship_preview,
    load_ship_state,
    rehearsal_log_path,
    save_ship_preview,
    save_ship_state,
)
from release_runner.stage_state import (
    StageCurrent,
    StageLock,
    StageState,
    append_stage_log,
    log_file_path,
    save_stage_state,
)
from tests.fakes import (
    FakeRunner,
    RecordedHttp,
    is_queue_list,
    logic_run,
    queue_list_result,
)

SHA_OLD = "1111111111111111111111111111111111111111"
SHA_NEW = "2222222222222222222222222222222222222222"
SHA_OTHER = "3333333333333333333333333333333333333333"
JOB_PULL = "20261223-100000-pull-1a2b"
JOB_RB = "20261223-100500-rollback-3c4d"
JOB_STG = "20261223-100000-staging-5e6f"
JOB_STG_RB = "20261223-100500-staging-7a8b"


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
    ship_web_path: Path | None = None,
    stage_web_path: Path | None = None,
    ship_web_shell: tuple[str, ...] = ("wsl", "-e", "bash"),
    stage_web_shell: tuple[str, ...] = ("bash",),
    prod_api_url: str = "https://api.example.invalid",
    staging_api_url: str = "https://staging-api.example.invalid",
    prod_web_url: str = "https://app.example.invalid",
    staging_web_url: str = "https://staging-app.example.invalid",
) -> Settings:
    return Settings(
        mayos_path=tmp_path / "MAYOS",
        ssh_target="deploy@203.0.113.10",
        prod_api_url=prod_api_url,
        staging_api_url=staging_api_url,
        prod_web_url=prod_web_url,
        staging_web_url=staging_web_url,
        github_repo="owner/repo",
        test_lock_path="/tmp/mayos-test.lock",
        release_log_path=tmp_path / "state" / "releases.jsonl",
        stage_state_dir=tmp_path / "state",
        stage_web_path=stage_web_path or (tmp_path / "MAYOS-stage-web"),
        stage_web_shell=stage_web_shell,
        ship_web_path=ship_web_path or (tmp_path / "MAYOS-ship-web"),
        ship_web_shell=ship_web_shell,
    )


def _write_config(path: Path, settings: Settings) -> Path:
    ship_shell = ", ".join(f'"{s}"' for s in settings.ship_web_shell)
    stage_shell = ", ".join(f'"{s}"' for s in settings.stage_web_shell)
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
        f'prod_container = "{settings.prod_container}"',
        f'staging_container = "{settings.staging_container}"',
        f"ship_web_shell = [{ship_shell}]",
        f"stage_web_shell = [{stage_shell}]",
    ]
    if settings.ship_web_path is not None:
        lines.append(f'ship_web_path = "{settings.ship_web_path.as_posix()}"')
    if settings.stage_web_path is not None:
        lines.append(f'stage_web_path = "{settings.stage_web_path.as_posix()}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _prep_prod_prereqs(
    settings: Settings, *, old_web: str = SHA_OLD, staged: str = SHA_NEW
) -> None:
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", old_web).mkdir(parents=True, exist_ok=True)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=staged,
        server_commit=staged,
        web_commit=staged,
        timestamp="2026-12-23T09:00:00Z",
    )
    append_stage_log(
        settings.stage_state_dir,
        event="reviewed",
        commit=staged,
        answer="ok",
        timestamp="2026-12-23T09:05:00Z",
    )


class ShipScenario:
    """Stateful fake environment for end-to-end ship/rollback/rehearsal/resume tests."""

    def __init__(
        self,
        settings: Settings,
        *,
        is_staging: bool = False,
        initial_server: str | None = SHA_OLD,
        initial_web: str | None = SHA_OLD,
        old_schema: int = 10,
        new_schema: int = 10,
        server_job_result: str = "succeeded",
        server_job_reason: str | None = None,
        server_updates_live_on_fail: str | None = None,
        rollback_server_ok: bool = True,
        rollback_job_reason: str | None = None,
        web_deploy_ok: bool = True,
        web_redeploy_ok: bool = True,
        web_corrupt_on_fail: bool = False,
        health_provider: Callable[[int], dict[str, Any] | CommandResult] | None = None,
        http_override: Callable[[str, int], HttpResult | None] | None = None,
        start_job_override: Callable[[str], CommandResult | None] | None = None,
        show_job_override: Callable[[str], CommandResult | None] | None = None,
        list_jobs_override: Callable[[], CommandResult | None] | None = None,
        existing_jobs: list[dict[str, Any]] | None = None,
        interrupt_on_web: bool = False,
        detach_fail: bool = False,
        detach_interrupt: bool = False,
        pushed: bool = True,
        install_fails: bool = False,
        queue_runs: list[dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.is_staging = is_staging
        self.api_url = settings.staging_api_url if is_staging else settings.prod_api_url
        self.web_url = settings.staging_web_url if is_staging else settings.prod_web_url
        self.live_server: str | None = initial_server
        self.live_web: str | None = initial_web
        self.old_schema = old_schema
        self.new_schema = new_schema
        self.server_job_result = server_job_result
        self.server_job_reason = server_job_reason
        self.server_updates_live_on_fail = server_updates_live_on_fail
        self.rollback_server_ok = rollback_server_ok
        self.rollback_job_reason = rollback_job_reason
        self.web_deploy_ok = web_deploy_ok
        self.web_redeploy_ok = web_redeploy_ok
        self.web_corrupt_on_fail = web_corrupt_on_fail
        self.health_provider = health_provider
        self.http_override = http_override
        self.start_job_override = start_job_override
        self.show_job_override = show_job_override
        self.list_jobs_override = list_jobs_override
        self.jobs: list[dict[str, Any]] = list(existing_jobs or [])
        self.interrupt_on_web = interrupt_on_web
        self.detach_fail = detach_fail
        self.detach_interrupt = detach_interrupt
        self.pushed = pushed
        self.install_fails = install_fails
        self.queue_runs = [logic_run(SHA_NEW)] if queue_runs is None else queue_runs
        self.deploy_script_installed = False
        self.events: list[str] = []
        self.health_calls = 0
        self.http_calls_count = 0
        self.started_jobs: list[dict[str, Any]] = []
        self.runner = _DynamicFakeRunner(self)

    def handle_http(self, url: str) -> HttpResult:
        self.http_calls_count += 1
        if self.http_override is not None:
            override = self.http_override(url, self.http_calls_count)
            if override is not None:
                return override
        if url == f"{self.api_url}/readyz":
            if self.live_server is None:
                return HttpResult(url=url, status=None, error="down")
            return HttpResult(url=url, status=200, body=json.dumps({"commit": self.live_server}))
        if url.startswith(f"{self.web_url}/app/build.json"):
            if self.live_web is None:
                return HttpResult(url=url, status=None, error="down")
            return HttpResult(
                url=url,
                status=200,
                body=json.dumps({"commit": self.live_web, "api_base_url": self.api_url}),
            )
        return HttpResult(url=url, status=None, error=f"unexpected url: {url}")

    def handle_cmd(self, argv: tuple[str, ...], cwd: Path | None, _timeout: float) -> CommandResult:
        if argv[0] == "git":
            if argv[1] == "fetch":
                return CommandResult(argv=argv, returncode=0)
            if argv[1] == "rev-parse":
                spec = argv[-1]
                if spec.endswith("^{commit}"):
                    raw = spec.removesuffix("^{commit}").lower()
                    for cand in (SHA_OLD, SHA_NEW, SHA_OTHER):
                        if cand.startswith(raw):
                            return CommandResult(argv=argv, returncode=0, stdout=cand + "\n")
                    return CommandResult(argv=argv, returncode=1, stderr="not found")
                return CommandResult(argv=argv, returncode=0, stdout=SHA_NEW + "\n")
            if argv[1] == "merge-base":
                return CommandResult(argv=argv, returncode=0)
            if argv[1] == "status":
                return CommandResult(argv=argv, returncode=0, stdout="")
            if argv[1] == "symbolic-ref":
                return CommandResult(argv=argv, returncode=0, stdout="master\n")
            if argv[1] == "branch" and "-r" in argv and "--contains" in argv:
                return CommandResult(
                    argv=argv,
                    returncode=0,
                    stdout="  origin/master\n" if self.pushed else "",
                )
            if argv[1] == "checkout":
                if "--force" in argv:
                    self.events.append(f"restore:{cwd}")
                    return CommandResult(argv=argv, returncode=0)
                self.events.append(f"detach:{argv[-1]}")
                if self.detach_interrupt:
                    raise KeyboardInterrupt
                if self.detach_fail:
                    return CommandResult(argv=argv, returncode=1, stderr="detach failed")
                return CommandResult(argv=argv, returncode=0)
            if argv[1] == "log":
                return CommandResult(argv=argv, returncode=0, stdout="Fix #1115\n")
            if argv[1] == "show":
                spec = argv[2]
                if spec.endswith(":requirements-lock.txt"):
                    return CommandResult(argv=argv, returncode=0, stdout="fastapi==0.111.0\n")
                if spec == f"{SHA_OLD}:database/migration_manager.py":
                    return CommandResult(
                        argv=argv,
                        returncode=0,
                        stdout=f"CURRENT_LEDGER_SCHEMA_VERSION = {self.old_schema}\n",
                    )
                if spec == f"{SHA_NEW}:database/migration_manager.py":
                    return CommandResult(
                        argv=argv,
                        returncode=0,
                        stdout=f"CURRENT_LEDGER_SCHEMA_VERSION = {self.new_schema}\n",
                    )
                if spec == f"{SHA_OTHER}:database/migration_manager.py":
                    return CommandResult(
                        argv=argv,
                        returncode=0,
                        stdout=f"CURRENT_LEDGER_SCHEMA_VERSION = {self.old_schema}\n",
                    )
            if argv[1] == "-c" and "archive" in argv:
                out_arg = next(a for a in argv if a.startswith("--output="))
                Path(out_arg.removeprefix("--output=")).write_bytes(b"fake-archive")
                return CommandResult(argv=argv, returncode=0)
            return CommandResult(argv=argv, returncode=0)

        if argv[0] == self.settings.gh_command:
            endpoint = argv[2]
            if "/check-runs" in endpoint:
                runs = [
                    {
                        "name": self.settings.check_full_python,
                        "status": "completed",
                        "conclusion": "success",
                    },
                    {
                        "name": self.settings.check_image,
                        "status": "completed",
                        "conclusion": "success",
                    },
                    {
                        "name": self.settings.check_lint,
                        "status": "completed",
                        "conclusion": "success",
                    },
                    {
                        "name": self.settings.check_app,
                        "status": "completed",
                        "conclusion": "success",
                    },
                ]
                return CommandResult(
                    argv=argv, returncode=0, stdout=json.dumps({"check_runs": runs})
                )
            if "/issues/" in endpoint:
                return CommandResult(
                    argv=argv, returncode=0, stdout=json.dumps({"title": "Ship command"})
                )

        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)

        if is_queue_list(argv):
            return queue_list_result(argv, self.queue_runs)

        if argv[0] == "ssh":
            remote = argv[-1]
            if 'echo "PRESENT"' in remote:
                if self.install_fails:
                    return CommandResult(argv=argv, returncode=255, stderr="ssh install failed")
                return CommandResult(argv=argv, returncode=0, stdout="MISSING\n")
            if "mv -Tf" in remote:
                if "server_deploy.py" in remote:
                    self.deploy_script_installed = True
                    self.events.append("install:server_deploy.py")
                return CommandResult(argv=argv, returncode=0)
            if "mkdir -p" in remote and "cat >" in remote:
                return CommandResult(argv=argv, returncode=0)
            if "server_deploy.py" in remote:
                if " start " in remote:
                    if self.start_job_override is not None:
                        override = self.start_job_override(remote)
                        if override is not None:
                            return override
                    is_rb = '"kind":"rollback"' in remote or (
                        '"kind":"staging"' in remote and f'"commit":"{SHA_OLD}"' in remote
                    )
                    if self.is_staging:
                        job_id = JOB_STG_RB if is_rb else JOB_STG
                        kind = "staging"
                    else:
                        job_id = JOB_RB if is_rb else JOB_PULL
                        kind = "rollback" if is_rb else "pull"
                    commit = SHA_OLD if is_rb else SHA_NEW
                    if f'"commit":"{SHA_OTHER}"' in remote:
                        commit = SHA_OTHER
                    self.events.append(f"server_start:{kind}:{commit[:8]}")
                    job = {
                        "id": job_id,
                        "kind": kind,
                        "commit": commit,
                        "status": "running",
                        "result": None,
                        "created_at": "2026-12-23T10:00:00Z",
                    }
                    self.jobs.append(job)
                    self.started_jobs.append(job)
                    return CommandResult(argv=argv, returncode=0, stdout=json.dumps(job))

                if " show " in remote:
                    if self.show_job_override is not None:
                        override = self.show_job_override(remote)
                        if override is not None:
                            return override
                    job_id = remote.rsplit(" ", 1)[-1].strip("'\"")
                    self.events.append(f"server_show:{job_id}")
                    job = next((j for j in self.jobs if j["id"] == job_id), None)
                    commit = job["commit"] if job else SHA_NEW
                    is_rb = job_id in {JOB_RB, JOB_STG_RB}
                    if is_rb:
                        res_str = "succeeded" if self.rollback_server_ok else "failed"
                        if self.rollback_server_ok:
                            self.live_server = commit
                    else:
                        res_str = self.server_job_result
                        if res_str == "succeeded":
                            self.live_server = commit
                        elif self.server_updates_live_on_fail is not None:
                            self.live_server = (
                                None
                                if self.server_updates_live_on_fail == "NONE"
                                else self.server_updates_live_on_fail
                            )
                    reason_val = self.rollback_job_reason if is_rb else self.server_job_reason
                    view = {
                        "id": job_id,
                        "kind": job["kind"] if job else "pull",
                        "commit": commit,
                        "status": "finished",
                        "result": res_str,
                        "reason": reason_val,
                        "output_tail": [] if reason_val else ["step 1", f"done ({res_str})"],
                    }
                    return CommandResult(argv=argv, returncode=0, stdout=json.dumps(view))

                if " list" in remote:
                    if self.list_jobs_override is not None:
                        override = self.list_jobs_override()
                        if override is not None:
                            return override
                    if not self.deploy_script_installed:
                        return CommandResult(
                            argv=argv,
                            returncode=2,
                            stderr="python3: can't open file '.../server_deploy.py'",
                        )
                    self.events.append("server_list")
                    return CommandResult(argv=argv, returncode=0, stdout=json.dumps(self.jobs))

                if " health " in remote:
                    self.health_calls += 1
                    self.events.append(f"watch_health:{self.health_calls}")
                    if self.health_provider is not None:
                        val = self.health_provider(self.health_calls)
                        if isinstance(val, CommandResult):
                            return val
                        return CommandResult(argv=argv, returncode=0, stdout=json.dumps(val))
                    payload = {
                        "running": True,
                        "restarts": 0,
                        "container_id": "cid-1111",
                        "started_at": "2026-12-23T10:01:00Z",
                        "new_errors": [],
                        "known_errors": 0,
                    }
                    return CommandResult(argv=argv, returncode=0, stdout=json.dumps(payload))

            return CommandResult(argv=argv, returncode=0)

        if argv[0] == "env" and "scripts/deploy_web.sh" in argv:
            if self.interrupt_on_web:
                raise KeyboardInterrupt
            if "--redeploy" in argv:
                target_sha = argv[-1]
                self.events.append(f"web_redeploy:{target_sha[:8]}")
                if self.web_redeploy_ok:
                    self.live_web = target_sha
                    return CommandResult(argv=argv, returncode=0, stdout="redeployed\n")
                return CommandResult(argv=argv, returncode=1, stderr="redeploy failed\n")
            self.events.append("web_deploy")
            if self.web_deploy_ok:
                self.live_web = SHA_NEW
                return CommandResult(argv=argv, returncode=0, stdout="deployed\n")
            if self.web_corrupt_on_fail:
                self.live_web = None
            return CommandResult(argv=argv, returncode=1, stderr="web build failed\n")

        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected: {argv}")


class _DynamicFakeRunner(FakeRunner):
    def __init__(self, scenario: ShipScenario) -> None:
        super().__init__(command_handler=scenario.handle_cmd)
        self._scenario = scenario

    def http_get(self, url: str, *, timeout: float = 5.0) -> HttpResult:
        self.http_calls.append(RecordedHttp(url=url, timeout=timeout))
        return self._scenario.handle_http(url)


# ---------------------------------------------------------------------------
# Preview & Approval
# ---------------------------------------------------------------------------


def test_preview_and_approval_guards(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings)

    # Without preview, --approved is refused.
    with pytest.raises(ShipError, match="Show the release again first"):
        ship_approved(
            settings, sc.runner, commit=SHA_NEW, approval_text="ship it", clock=FakeClock()
        )

    # Blank or too-long approval text is refused.
    with pytest.raises(ShipError, match="must not be blank"):
        ship_approved(settings, sc.runner, commit=SHA_NEW, approval_text="   ", clock=FakeClock())
    with pytest.raises(ShipError, match="at most 500"):
        ship_approved(
            settings, sc.runner, commit=SHA_NEW, approval_text="x" * 501, clock=FakeClock()
        )

    # Preview returns 3 and saves ship-preview.json.
    rc = ship_preview(settings, sc.runner, commit=SHA_NEW)
    assert rc == 3
    preview = load_ship_preview(settings.stage_state_dir)
    assert preview is not None
    assert preview.commit == SHA_NEW

    # Preview for another commit is refused.
    save_ship_preview(
        settings.stage_state_dir,
        ShipPreview(
            commit=SHA_OTHER,
            prod_server_commit=SHA_OLD,
            prod_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            created_at="2026-12-23T09:50:00Z",
        ),
    )
    with pytest.raises(ShipError, match="Show the release again first"):
        ship_approved(
            settings, sc.runner, commit=SHA_NEW, approval_text="ship it", clock=FakeClock()
        )

    # Preview after production changed is refused.
    save_ship_preview(
        settings.stage_state_dir,
        ShipPreview(
            commit=SHA_NEW,
            prod_server_commit=SHA_OTHER,
            prod_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            created_at="2026-12-23T09:50:00Z",
        ),
    )
    with pytest.raises(ShipError, match="Show the release again first"):
        ship_approved(
            settings, sc.runner, commit=SHA_NEW, approval_text="ship it", clock=FakeClock()
        )


# ---------------------------------------------------------------------------
# Full happy path (server -> web -> watch)
# ---------------------------------------------------------------------------


def test_ship_approved_full_order_env_and_log(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings)

    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings,
        sc.runner,
        commit=SHA_NEW,
        approval_text="Checked staging, looks great",
        clock=FakeClock(),
    )
    assert rc == 0

    # Preview deleted when release started.
    assert load_ship_preview(settings.stage_state_dir) is None

    # Exact order: server -> web -> watch.
    srv_idx = sc.events.index(f"server_start:pull:{SHA_NEW[:8]}")
    web_idx = sc.events.index("web_deploy")
    watch_idx = sc.events.index("watch_health:1")
    assert srv_idx < web_idx < watch_idx

    # Check web deploy argv and env.
    web_cmds = [c for c in sc.runner.commands if "scripts/deploy_web.sh" in c.argv]
    assert len(web_cmds) == 1
    assert web_cmds[0].argv == (
        "env",
        "PAGES_BRANCH=main",
        f"MAYOS_API_BASE_URL={settings.prod_api_url}",
        "wsl",
        "-e",
        "bash",
        "scripts/deploy_web.sh",
    )
    assert web_cmds[0].cwd == settings.ship_web_path
    assert web_cmds[0].timeout == 2400.0

    # Ship state is done and release log has 'released'.
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "done"
    entries = read_entries(settings.release_log_path)
    assert len(entries) == 1
    assert entries[0].result == "released"
    assert entries[0].rollback is False
    assert entries[0].previous_server_commit == SHA_OLD
    assert entries[0].server_commit == SHA_NEW
    assert entries[0].web_commit == SHA_NEW
    assert entries[0].approval_text == "Checked staging, looks great"


# ---------------------------------------------------------------------------
# Server failures (web never started)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("live_after_fail", "expected_result"),
    [
        (None, "failed"),  # stays on SHA_OLD
        (SHA_NEW, "needs_attention"),  # stayed on new (e.g. schema rise)
        ("NONE", "needs_attention"),  # unreadable
    ],
)
def test_server_failure_never_starts_web(
    tmp_path: Path,
    live_after_fail: str | None,
    expected_result: str,
) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        server_job_result="failed",
        server_updates_live_on_fail=live_after_fail,
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert "web_deploy" not in sc.events
    entries = read_entries(settings.release_log_path)
    assert len(entries) == 1
    assert entries[0].result == expected_result


def test_start_job_lost_connection_keeps_starting_server_phase(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        start_job_override=lambda _remote: CommandResult(
            argv=("ssh",), returncode=255, stderr="connection reset"
        ),
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None
    assert state.phase == "starting_server"
    assert "web_deploy" not in sc.events


# ---------------------------------------------------------------------------
# Web failures keep the server
# ---------------------------------------------------------------------------


def test_web_failure_keeps_server_and_logs_once(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings, web_deploy_ok=False)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert sc.live_server == SHA_NEW
    assert sc.live_web == SHA_OLD
    assert not any(e.startswith("web_redeploy:") for e in sc.events)

    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "web"
    assert state.web_failed_logged is True
    assert len(read_entries(settings.release_log_path)) == 1
    assert read_entries(settings.release_log_path)[0].result == "web_failed"

    # Second failed resume does NOT duplicate web_failed log entry.
    assert ship_resume(settings, sc.runner, clock=FakeClock()) == 1
    assert len(read_entries(settings.release_log_path)) == 1

    # Succeeding on resume adds the final 'released' entry.
    sc.web_deploy_ok = True
    assert ship_resume(settings, sc.runner, clock=FakeClock()) == 0
    entries = read_entries(settings.release_log_path)
    assert [e.result for e in entries] == ["web_failed", "released"]


def test_web_failure_with_unreadable_web_republishes_previous(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings, web_deploy_ok=False, web_corrupt_on_fail=True)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert f"web_redeploy:{SHA_OLD[:8]}" in sc.events
    assert sc.live_web == SHA_OLD
    assert sc.live_server == SHA_NEW


# ---------------------------------------------------------------------------
# Watch failures, transient HTTP, offline, SSH-only, schema-rise refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("bad_health", "expected_text"),
    [
        (
            {
                "running": False,
                "restarts": 0,
                "container_id": "cid-1111",
                "started_at": "2026-12-23T10:01:00Z",
                "new_errors": [],
                "known_errors": 0,
            },
            "not running",
        ),
        (
            {
                "running": True,
                "restarts": 0,
                "container_id": "cid-2222",
                "started_at": "2026-12-23T10:01:00Z",
                "new_errors": [],
                "known_errors": 0,
            },
            "container_id",
        ),
        (
            {
                "running": True,
                "restarts": 1,
                "container_id": "cid-1111",
                "started_at": "2026-12-23T10:01:00Z",
                "new_errors": [],
                "known_errors": 0,
            },
            "restarted",
        ),
        (
            {
                "running": True,
                "restarts": 0,
                "container_id": "cid-1111",
                "started_at": "2026-12-23T10:01:00Z",
                "new_errors": [{"signature": "KeyError: uid", "count": 4}],
                "known_errors": 0,
            },
            "KeyError: uid",
        ),
    ],
)
def test_watch_health_failures_trigger_immediate_auto_rollback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_health: dict[str, Any],
    expected_text: str,
) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    def health_fn(call_num: int) -> dict[str, Any]:
        if call_num == 1:
            return {
                "running": True,
                "restarts": 0,
                "container_id": "cid-1111",
                "started_at": "2026-12-23T10:01:00Z",
                "new_errors": [],
                "known_errors": 0,
            }
        return bad_health

    sc = ShipScenario(settings, health_provider=health_fn)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert expected_text in capsys.readouterr().err
    # Rollback order: server rollback then web redeploy.
    rb_srv = sc.events.index(f"server_start:rollback:{SHA_OLD[:8]}")
    rb_web = sc.events.index(f"web_redeploy:{SHA_OLD[:8]}")
    assert rb_srv < rb_web
    assert sc.live_server == SHA_OLD
    assert sc.live_web == SHA_OLD
    assert read_entries(settings.release_log_path)[-1].result == "rolled_back"


def test_watch_two_bad_http_do_not_rollback_but_three_do(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    bad_readyz_left = [2]

    def http_two_flips(url: str, _n: int) -> HttpResult | None:
        if (
            url == f"{settings.prod_api_url}/readyz"
            and sc1.health_calls in {2, 3}
            and bad_readyz_left[0] > 0
        ):
            bad_readyz_left[0] -= 1
            return HttpResult(url=url, status=502, error="bad gateway")
        return None

    sc1 = ShipScenario(settings, http_override=http_two_flips)
    assert ship_preview(settings, sc1.runner, commit=SHA_NEW) == 3
    assert (
        ship_approved(settings, sc1.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock())
        == 0
    )

    # 3 consecutive bad HTTP answers trigger automatic rollback.
    settings2 = _make_settings(tmp_path / "case2")
    _prep_prod_prereqs(settings2)

    def http_three_bad(url: str, _n: int) -> HttpResult | None:
        if url == f"{settings2.prod_api_url}/readyz" and sc2.health_calls in {2, 3, 4}:
            return HttpResult(url=url, status=502, error="bad gateway")
        return None

    sc2 = ShipScenario(settings2, http_override=http_three_bad)
    assert ship_preview(settings2, sc2.runner, commit=SHA_NEW) == 3
    assert (
        ship_approved(settings2, sc2.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock())
        == 1
    )
    assert f"server_start:rollback:{SHA_OLD[:8]}" in sc2.events


def test_watch_offline_does_not_rollback_and_stops_at_10m(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    def ssh_down(_n: int) -> CommandResult:
        return CommandResult(argv=("ssh",), returncode=255, stderr="network unreachable")

    def http_down(url: str, _n: int) -> HttpResult | None:
        if sc.health_calls >= 1:
            return HttpResult(url=url, status=None, error="network unreachable")
        return None

    sc = ShipScenario(settings, health_provider=ssh_down, http_override=http_down)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    clock = FakeClock()
    rc = ship_approved(settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=clock)
    assert rc == 1
    assert not any(e.startswith(("server_start:rollback", "web_redeploy")) for e in sc.events)
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "watching"


def test_watch_ssh_only_failure_stops_without_rollback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        health_provider=lambda _n: CommandResult(argv=("ssh",), returncode=255, stderr="ssh err"),
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert sc.health_calls == 3
    assert not any(e.startswith(("server_start:rollback", "web_redeploy")) for e in sc.events)
    err = capsys.readouterr().err
    assert f"server={SHA_NEW[:8]}" in err
    assert f"web={SHA_NEW[:8]}" in err
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "watching"


def test_auto_rollback_refused_when_schema_rose(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        old_schema=10,
        new_schema=11,
        health_provider=lambda _n: {
            "running": False,
            "restarts": 0,
            "container_id": "cid-1",
            "started_at": "2026-12-23T10:01:00Z",
            "new_errors": [],
            "known_errors": 0,
        },
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="schema bump", clock=FakeClock()
    )
    assert rc == 1
    assert not any(e.startswith(("server_start:rollback", "web_redeploy")) for e in sc.events)
    assert sc.live_server == SHA_NEW
    assert read_entries(settings.release_log_path)[-1].result == "needs_attention"


def test_rollback_half_failure_still_runs_other_half(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        rollback_server_ok=False,
        health_provider=lambda _n: {
            "running": False,
            "restarts": 0,
            "container_id": "cid-1",
            "started_at": "2026-12-23T10:01:00Z",
            "new_errors": [],
            "known_errors": 0,
        },
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    # Web rollback still ran even though server rollback failed.
    assert f"web_redeploy:{SHA_OLD[:8]}" in sc.events
    err = capsys.readouterr().err
    assert f"deploy/deploy_server.sh rollback {SHA_OLD}" in err
    assert f"scripts/deploy_web.sh --redeploy {SHA_OLD}" in err
    assert read_entries(settings.release_log_path)[-1].result == "rollback_failed"


# ---------------------------------------------------------------------------
# Manual rollback command
# ---------------------------------------------------------------------------


def test_rollback_command_preview_execute_and_guards(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    append_entry(
        settings.release_log_path,
        ReleaseEntry(
            commit=SHA_NEW,
            result="released",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            server_commit=SHA_NEW,
            web_commit=SHA_NEW,
        ),
    )
    sc = ShipScenario(settings, initial_server=SHA_NEW, initial_web=SHA_NEW)

    # Preview without --reason returns 3 and runs no deploy.
    assert rollback_command(settings, sc.runner, clock=FakeClock()) == 3
    assert not any(
        e.startswith(("server_start:", "web_deploy", "web_redeploy:")) for e in sc.events
    )

    # With --reason executes rollback (no 5-minute watch) and logs rollback=True.
    rc = rollback_command(settings, sc.runner, reason="Regression", clock=FakeClock())
    assert rc == 0
    assert sc.health_calls == 0
    assert sc.live_server == SHA_OLD
    assert sc.live_web == SHA_OLD
    last = read_entries(settings.release_log_path)[-1]
    assert last.result == "rolled_back"
    assert last.rollback is True
    assert last.reason == "Regression"

    # Refuses when target schema is lower than production's schema.
    sc_schema = ShipScenario(
        settings, initial_server=SHA_NEW, initial_web=SHA_NEW, old_schema=10, new_schema=11
    )
    assert (
        rollback_command(
            settings,
            sc_schema.runner,
            reason="try",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )
        == 2
    )

    # Refuses when only one of --server or --web is passed.
    with pytest.raises(ShipError, match="both --server and --web"):
        rollback_command(settings, sc.runner, server_commit=SHA_OLD, clock=FakeClock())


# ---------------------------------------------------------------------------
# Resume across every phase (never starting a duplicate job)
# ---------------------------------------------------------------------------


def test_resume_all_phases_without_duplicate_jobs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)

    # Nothing to resume when absent or done.
    assert ship_resume(settings, ShipScenario(settings).runner, clock=FakeClock()) == 0
    assert "Nothing to resume." in capsys.readouterr().out

    # 1. starting_server -> finds existing job in list_jobs, does NOT start a second job.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="starting_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_NEW,
            script_commit=SHA_NEW,
        ),
    )
    sc1 = ShipScenario(
        settings,
        existing_jobs=[
            {
                "id": JOB_PULL,
                "kind": "pull",
                "commit": SHA_NEW,
                "status": "running",
                "created_at": "2026-12-23T10:00:05Z",
            }
        ],
    )
    assert ship_resume(settings, sc1.runner, clock=FakeClock()) == 0
    assert sc1.started_jobs == []

    # 2. starting_server -> no job found and prod still on old -> done/failed.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="starting_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
        ),
    )
    sc2 = ShipScenario(settings, initial_server=SHA_OLD, existing_jobs=[])
    assert ship_resume(settings, sc2.runner, clock=FakeClock()) == 1
    assert load_ship_state(settings.stage_state_dir).phase == "done"  # type: ignore[union-attr]
    assert read_entries(settings.release_log_path)[-1].result == "failed"

    # 3. web -> skips web deploy when live web is already SHA_NEW.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="web",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_PULL,
        ),
    )
    sc3 = ShipScenario(settings, initial_server=SHA_NEW, initial_web=SHA_NEW)
    assert ship_resume(settings, sc3.runner, clock=FakeClock()) == 0
    assert "web_deploy" not in sc3.events

    # 4. rolling_back_server -> reuses stored rollback_job_id, never starts a second job.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="rollback",
            commit=SHA_OLD,
            phase="rolling_back_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_NEW,
            previous_web_commit=SHA_NEW,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_OLD,
            script_commit=SHA_NEW,
            rollback_job_id=JOB_RB,
            reason="resume rb",
        ),
    )
    sc4 = ShipScenario(
        settings,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        existing_jobs=[
            {
                "id": JOB_RB,
                "kind": "rollback",
                "commit": SHA_OLD,
                "status": "running",
                "created_at": "2026-12-23T10:00:05Z",
            }
        ],
    )
    assert ship_resume(settings, sc4.runner, clock=FakeClock()) == 0
    assert sc4.started_jobs == []
    assert sc4.live_server == SHA_OLD
    assert sc4.live_web == SHA_OLD


# ---------------------------------------------------------------------------
# Rehearsal isolation (checks EVERY recorded command and URL)
# ---------------------------------------------------------------------------


def _assert_zero_production_touch(settings: Settings, runner: FakeRunner) -> None:
    for call in runner.http_calls:
        assert not call.url.startswith(settings.prod_api_url), f"Touched prod API: {call.url}"
        assert not call.url.startswith(settings.prod_web_url), f"Touched prod web: {call.url}"
    for cmd in runner.commands:
        joined = " ".join(cmd.argv)
        assert settings.prod_api_url not in joined, f"Prod API in cmd: {joined}"
        assert settings.prod_web_url not in joined, f"Prod web in cmd: {joined}"
        assert f'"{settings.prod_container}"' not in joined, f"Prod container in cmd: {joined}"
        assert f"--container {settings.prod_container}" not in joined
        assert "PAGES_BRANCH=main" not in joined, f"Prod pages branch in cmd: {joined}"
        assert '"kind":"pull"' not in joined, f"Prod pull kind in cmd: {joined}"
        assert '"kind":"rollback"' not in joined, f"Prod rollback kind in cmd: {joined}"
    assert not settings.release_log_path.exists()


@pytest.mark.parametrize("fail_mode", [None, "web", "health"])
def test_rehearsal_pass_and_fail_modes_never_touch_production(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fail_mode: str | None,
) -> None:
    settings = _make_settings(tmp_path)
    assert settings.stage_web_path is not None
    kept_web_build_dir(settings.stage_web_path, settings.stage_web_branch, SHA_OLD).mkdir(
        parents=True, exist_ok=True
    )
    sc = ShipScenario(settings, is_staging=True)
    rc = ship_rehearse(
        settings, sc.runner, commit=SHA_NEW, fail_mode=fail_mode, clock=FakeClock()
    )
    assert rc == 0
    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert out_lines[0] == "REHEARSAL on staging"
    assert out_lines[-1] == "REHEARSAL on staging"
    if fail_mode == "health":
        assert sc.live_server == SHA_OLD
        assert sc.live_web == SHA_OLD

    _assert_zero_production_touch(settings, sc.runner)
    assert rehearsal_log_path(settings.release_log_path).exists()
    # Appended 'rehearsed' event to staging-log.jsonl.
    stg_lines = log_file_path(settings.stage_state_dir).read_text(encoding="utf-8").splitlines()
    assert any(json.loads(line).get("event") == "rehearsed" for line in stg_lines)


def test_rehearsal_refuses_waiting_for_check_and_validate_target_guard(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    save_stage_state(
        settings.stage_state_dir,
        StageState(current=StageCurrent(commit=SHA_OLD, label="chk", state="waiting_for_check")),
    )
    sc = ShipScenario(settings, is_staging=True)
    with pytest.raises(ShipError, match="waiting for the owner's check"):
        ship_rehearse(settings, sc.runner, commit=SHA_NEW, clock=FakeClock())

    # Explicit target guard tests.
    good = build_staging_target(settings)
    validate_target(good, settings)

    bad_targets = [
        DeployTarget(**{**good.__dict__, "deploy_kind": "pull"}),
        DeployTarget(**{**good.__dict__, "rollback_kind": "rollback"}),
        DeployTarget(**{**good.__dict__, "container": settings.prod_container}),
        DeployTarget(**{**good.__dict__, "api_url": settings.prod_api_url}),
        DeployTarget(**{**good.__dict__, "web_url": settings.prod_web_url}),
        DeployTarget(**{**good.__dict__, "pages_branch": "main"}),
        DeployTarget(**{**good.__dict__, "log_path": settings.release_log_path}),
    ]
    for bad in bad_targets:
        with pytest.raises(ShipError):
            validate_target(bad, settings)


# ---------------------------------------------------------------------------
# Locks, Ctrl+C, log write failure, dry-run, CLI exit codes
# ---------------------------------------------------------------------------


def test_ctrl_c_restores_checkout_keeps_phase_and_returns_130(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings, interrupt_on_web=True)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 130
    assert any(e.startswith("restore:") for e in sc.events)
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "web"


def test_lock_held_refuses_ship(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(settings)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    lock = StageLock(settings.stage_state_dir, filename=SHIP_LOCK_FILE)
    lock.acquire()
    try:
        with pytest.raises(ShipError, match="Another ship or rollback command is running"):
            ship_approved(
                settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
            )
    finally:
        lock.release()


def test_dry_run_and_bad_cli_combinations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config(tmp_path / "config.toml", settings)
    fake = FakeRunner()

    for argv in (
        ["ship", SHA_NEW, "--dry-run"],
        ["ship", SHA_NEW, "--approved", "ok", "--dry-run"],
        ["ship", SHA_NEW, "--rehearse", "--dry-run"],
        ["ship", SHA_NEW, "--rehearse", "--fail", "web", "--dry-run"],
        ["ship", "--resume", "--dry-run"],
        ["rollback", "--dry-run"],
        ["rollback", "--reason", "revert", "--server", SHA_OLD, "--web", SHA_OLD, "--dry-run"],
    ):
        rc = main(["--config", str(cfg), *argv], runner=fake)
        assert rc == 0
        assert "Dry run:" in capsys.readouterr().out
    assert fake.commands == []
    assert fake.http_calls == []
    assert not settings.stage_state_dir.exists()

    # Bad combinations all exit 2.
    for bad_argv in (
        ["ship"],
        ["ship", SHA_NEW, "--resume"],
        ["ship", "--resume", "--approved", "ok"],
        ["ship", SHA_NEW, "--approved", "ok", "--rehearse"],
        ["ship", SHA_NEW, "--fail", "web"],
        ["rollback", "--server", SHA_OLD],
        ["rollback", "--web", SHA_OLD],
    ):
        rc = main(["--config", str(cfg), *bad_argv], runner=fake)
        assert rc == 2
        assert "Error:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Correction round 1: points A, 1-9, and additional coverage
# ---------------------------------------------------------------------------


def test_web_deploy_detach_failure_and_interrupt_still_restore_checkout(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    sc_fail = ShipScenario(settings, detach_fail=True)
    assert ship_preview(settings, sc_fail.runner, commit=SHA_NEW) == 3
    rc_fail = ship_approved(
        settings, sc_fail.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc_fail == 1
    assert any(e.startswith("restore:") for e in sc_fail.events)

    settings2 = _make_settings(tmp_path / "int")
    _prep_prod_prereqs(settings2)
    sc_int = ShipScenario(settings2, detach_interrupt=True)
    assert ship_preview(settings2, sc_int.runner, commit=SHA_NEW) == 3
    rc_int = ship_approved(
        settings2, sc_int.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc_int == 130
    assert any(e.startswith("restore:") for e in sc_int.events)


def test_unknown_wait_error_keeps_server_and_rollback_phases_without_closing(
    tmp_path: Path,
) -> None:
    # Point 1: wait_for_job DeployJobError in phase 'server' must NOT end as 'failed'.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc = ShipScenario(
        settings,
        show_job_override=lambda _r: CommandResult(argv=("ssh",), returncode=1, stderr="db err"),
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None
    assert state.phase == "server"
    assert state.job_id == JOB_PULL
    assert not settings.release_log_path.exists()

    # Point 1: wait_for_job DeployJobError in 'rolling_back_server' must NOT touch web app.
    settings2 = _make_settings(tmp_path / "rb")
    assert settings2.ship_web_path is not None
    kept_web_build_dir(settings2.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    sc_rb = ShipScenario(
        settings2,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        show_job_override=lambda _r: CommandResult(argv=("ssh",), returncode=1, stderr="err"),
    )
    rc_rb = rollback_command(
        settings2,
        sc_rb.runner,
        reason="revert",
        server_commit=SHA_OLD,
        web_commit=SHA_OLD,
        clock=FakeClock(),
    )
    assert rc_rb == 1
    rb_state = load_ship_state(settings2.stage_state_dir)
    assert rb_state is not None
    assert rb_state.phase == "rolling_back_server"
    assert rb_state.rollback_job_id == JOB_RB
    assert not any(e.startswith("web_redeploy:") for e in sc_rb.events)
    assert not settings2.release_log_path.exists()


def test_start_job_unknown_json_keeps_phase_while_refused_start_ends_failed(
    tmp_path: Path,
) -> None:
    # Point 2: invalid JSON after ok start -> DeployJobUnknownError -> keeps starting_server.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    sc_unk = ShipScenario(
        settings,
        start_job_override=lambda _r: CommandResult(argv=("ssh",), returncode=0, stdout="{bad"),
    )
    assert ship_preview(settings, sc_unk.runner, commit=SHA_NEW) == 3
    assert (
        ship_approved(
            settings, sc_unk.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
        )
        == 1
    )
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "starting_server"
    assert not settings.release_log_path.exists()

    # Plain DeployJobError (server refused start) -> done / failed.
    settings2 = _make_settings(tmp_path / "refused")
    _prep_prod_prereqs(settings2)
    sc_ref = ShipScenario(
        settings2,
        start_job_override=lambda _r: CommandResult(argv=("ssh",), returncode=1, stderr="refused"),
    )
    assert ship_preview(settings2, sc_ref.runner, commit=SHA_NEW) == 3
    assert (
        ship_approved(
            settings2, sc_ref.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
        )
        == 1
    )
    state2 = load_ship_state(settings2.stage_state_dir)
    assert state2 is not None and state2.phase == "done"
    assert read_entries(settings2.release_log_path)[-1].result == "failed"


def test_old_finished_job_in_known_job_ids_is_never_adopted(tmp_path: Path) -> None:
    # Point 3: a previous finished rollback job for the same commit must NOT be adopted.
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    old_failed_rb_id = "20261223-095800-rollback-0000"
    sc = ShipScenario(
        settings,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        existing_jobs=[
            {
                "id": old_failed_rb_id,
                "kind": "rollback",
                "commit": SHA_OLD,
                "status": "finished",
                "result": "failed",
                "created_at": "2026-12-23T09:58:00Z",
            }
        ],
    )
    rc = rollback_command(
        settings,
        sc.runner,
        reason="second try",
        server_commit=SHA_OLD,
        web_commit=SHA_OLD,
        clock=FakeClock(),
    )
    assert rc == 0
    assert len(sc.started_jobs) == 1
    assert sc.started_jobs[0]["id"] == JOB_RB

    # On resume after unknown start, old known job is ignored and unreadable list stops cleanly.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="rollback",
            commit=SHA_OLD,
            phase="rolling_back_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_NEW,
            previous_web_commit=SHA_NEW,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_OLD,
            script_commit=SHA_NEW,
            known_job_ids=(old_failed_rb_id,),
            reason="resume",
        ),
    )
    sc_bad_list = ShipScenario(
        settings,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        list_jobs_override=lambda: CommandResult(argv=("ssh",), returncode=255, stderr="ssh err"),
    )
    assert ship_resume(settings, sc_bad_list.runner, clock=FakeClock()) == 1
    still = load_ship_state(settings.stage_state_dir)
    assert still is not None and still.phase == "rolling_back_server"
    assert sc_bad_list.started_jobs == []

    # When list succeeds with only the old known job, resume starts a new rollback job.
    sc_fresh = ShipScenario(
        settings,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        existing_jobs=[
            {
                "id": old_failed_rb_id,
                "kind": "rollback",
                "commit": SHA_OLD,
                "status": "finished",
                "result": "failed",
            }
        ],
    )
    assert ship_resume(settings, sc_fresh.runner, clock=FakeClock()) == 0
    assert len(sc_fresh.started_jobs) == 1


def test_both_match_polls_and_does_not_rollback_on_single_timeout(tmp_path: Path) -> None:
    # Point 4: one missed answer during "both match" polls and succeeds without rollback.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)
    web_deployed = [False]
    missed_once = [False]

    def http_one_miss(url: str, _n: int) -> HttpResult | None:
        if "web_deploy" in sc.events and not web_deployed[0]:
            web_deployed[0] = True
        if web_deployed[0] and url == f"{settings.prod_api_url}/readyz" and not missed_once[0]:
            missed_once[0] = True
            return HttpResult(url=url, status=None, error="timeout")
        return None

    sc = ShipScenario(settings, http_override=http_one_miss)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 0
    assert missed_once[0] is True
    assert not any(e.startswith("server_start:rollback") for e in sc.events)


def test_watch_server_error_with_down_api_rolls_back_not_offline(tmp_path: Path) -> None:
    # Point 5: container gone (server returns exit 1, NOT ssh 255) + API 502 must roll back
    # after 3 checks instead of waiting 10 minutes as offline.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    def api_502(url: str, _n: int) -> HttpResult | None:
        if sc.health_calls >= 1 and url == f"{settings.prod_api_url}/readyz":
            return HttpResult(url=url, status=502, error="HTTP 502")
        return None

    sc = ShipScenario(
        settings,
        health_provider=lambda _n: CommandResult(
            argv=("ssh",), returncode=1, stderr="Error: container not found"
        ),
        http_override=api_502,
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    clock = FakeClock()
    rc = ship_approved(settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=clock)
    assert rc == 1
    assert sc.health_calls == 3
    assert f"server_start:rollback:{SHA_OLD[:8]}" in sc.events
    assert sc.live_server == SHA_OLD
    assert sc.live_web == SHA_OLD


def test_watch_offline_time_does_not_count_as_healthy_time(tmp_path: Path) -> None:
    # Offline for 2 intervals (30s), then healthy for full 300s -> total watch sleep >= 330s.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    def health_fn(n: int) -> dict[str, Any] | CommandResult:
        if n in {2, 3}:
            return CommandResult(argv=("ssh",), returncode=255, stderr="offline")
        return {
            "running": True,
            "restarts": 0,
            "container_id": "cid-1111",
            "started_at": "2026-12-23T10:01:00Z",
            "new_errors": [],
            "known_errors": 0,
        }

    def http_fn(url: str, _n: int) -> HttpResult | None:
        if sc.health_calls in {2, 3}:
            return HttpResult(url=url, status=None, error="offline")
        return None

    sc = ShipScenario(settings, health_provider=health_fn, http_override=http_fn)
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    clock = FakeClock()
    rc = ship_approved(settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=clock)
    assert rc == 0
    # 2 offline intervals (30s) + 20 healthy intervals (300s) = 330s total.
    assert sum(clock.sleeps) == 330.0


def test_rollback_allowed_after_web_failed_and_watching_but_refused_in_server(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Point 6: rollback allowed when unfinished ship is in 'web' (skips web if already old).
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="web",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
        ),
    )
    sc = ShipScenario(settings, initial_server=SHA_NEW, initial_web=SHA_OLD)
    assert rollback_command(settings, sc.runner, clock=FakeClock()) == 3
    assert "ends the unfinished release" in capsys.readouterr().out

    rc = rollback_command(settings, sc.runner, reason="abort web fail", clock=FakeClock())
    assert rc == 0
    assert sc.live_server == SHA_OLD
    assert sc.live_web == SHA_OLD
    assert not any(e.startswith("web_redeploy:") for e in sc.events)
    final_state = load_ship_state(settings.stage_state_dir)
    assert final_state is not None
    assert final_state.operation == "rollback"
    assert final_state.phase == "done"

    # Refused when unfinished ship is in 'server'.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_PULL,
        ),
    )
    with pytest.raises(ShipError, match="release-runner ship --resume"):
        rollback_command(settings, sc.runner, reason="too early", clock=FakeClock())


def test_late_resume_stops_as_needs_attention_when_server_changed(tmp_path: Path) -> None:
    # Point 7: resuming 'watching' when live server runs another commit -> needs_attention.
    settings = _make_settings(tmp_path)
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="watching",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_PULL,
        ),
    )
    sc = ShipScenario(settings, initial_server=SHA_OTHER, initial_web=SHA_OTHER)
    rc = ship_resume(settings, sc.runner, clock=FakeClock())
    assert rc == 1
    assert sc.events == []
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "done"
    assert read_entries(settings.release_log_path)[-1].result == "needs_attention"


def test_rehearsal_edge_cases_and_banner_on_refusal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    assert settings.stage_web_path is not None
    kept_web_build_dir(settings.stage_web_path, settings.stage_web_branch, SHA_OLD).mkdir(
        parents=True, exist_ok=True
    )

    # 8a: plain rehearsal (no --fail) with web failure ends in phase 'done', exit 1.
    sc_web = ShipScenario(settings, is_staging=True, web_deploy_ok=False)
    rc = ship_rehearse(settings, sc_web.runner, commit=SHA_NEW, clock=FakeClock())
    assert rc == 1
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "done"
    capsys.readouterr()

    # 8b & 9: --fail health refused when staging already runs SHA_NEW; banner first & last.
    sc_same = ShipScenario(
        settings, is_staging=True, initial_server=SHA_NEW, initial_web=SHA_NEW
    )
    with pytest.raises(ShipError, match="already runs"):
        ship_rehearse(
            settings, sc_same.runner, commit=SHA_NEW, fail_mode="health", clock=FakeClock()
        )
    lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines[0] == "REHEARSAL on staging"
    assert lines[-1] == "REHEARSAL on staging"

    # 8d & 9: unpushed commit refused; banner first & last.
    sc_unpushed = ShipScenario(settings, is_staging=True, pushed=False)
    with pytest.raises(ShipError, match="not on any remote branch"):
        ship_rehearse(settings, sc_unpushed.runner, commit=SHA_NEW, clock=FakeClock())
    lines2 = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert lines2[0] == "REHEARSAL on staging"
    assert lines2[-1] == "REHEARSAL on staging"

    # 8c: fail_mode saved in ship.json and preserved on --resume.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="rehearsal",
            commit=SHA_NEW,
            phase="watching",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_STG,
            fail_mode="health",
        ),
    )
    sc_res = ShipScenario(
        settings, is_staging=True, initial_server=SHA_NEW, initial_web=SHA_NEW
    )
    assert ship_resume(settings, sc_res.runner, clock=FakeClock()) == 0
    assert sc_res.live_server == SHA_OLD
    assert sc_res.live_web == SHA_OLD


def test_resume_server_watching_and_rolling_back_web(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)

    # Phase: server
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_PULL,
        ),
    )
    sc_srv = ShipScenario(
        settings,
        existing_jobs=[{"id": JOB_PULL, "kind": "pull", "commit": SHA_NEW, "status": "running"}],
    )
    assert ship_resume(settings, sc_srv.runner, clock=FakeClock()) == 0
    assert sc_srv.started_jobs == []

    # Phase: watching
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="watching",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            job_id=JOB_PULL,
        ),
    )
    sc_w = ShipScenario(settings, initial_server=SHA_NEW, initial_web=SHA_NEW)
    assert ship_resume(settings, sc_w.runner, clock=FakeClock()) == 0
    assert sc_w.health_calls > 0

    # Phase: rolling_back_web
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="rollback",
            commit=SHA_OLD,
            phase="rolling_back_web",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_NEW,
            previous_web_commit=SHA_NEW,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_OLD,
            script_commit=SHA_NEW,
            reason="finish web",
        ),
    )
    sc_rbw = ShipScenario(settings, initial_server=SHA_OLD, initial_web=SHA_NEW)
    assert ship_resume(settings, sc_rbw.runner, clock=FakeClock()) == 0
    assert sc_rbw.live_web == SHA_OLD


def test_cli_main_ship_exit_codes_and_unwritable_log_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _make_settings(tmp_path)
    cfg = _write_config(tmp_path / "config.toml", settings)
    sc = ShipScenario(settings)

    # Exit 2: gate fails (no kept build, no staging log).
    assert main(["--config", str(cfg), "ship", SHA_NEW], runner=sc.runner, clock=FakeClock()) == 2

    # Exit 3: preview passes.
    _prep_prod_prereqs(settings)
    assert main(["--config", str(cfg), "ship", SHA_NEW], runner=sc.runner, clock=FakeClock()) == 3

    # Make release_log_path a directory so writing it raises OSError -> warning, exit 0 stands.
    settings.release_log_path.mkdir(parents=True, exist_ok=True)
    rc = main(
        ["--config", str(cfg), "ship", SHA_NEW, "--approved", "ship it"],
        runner=sc.runner,
        clock=FakeClock(),
    )
    assert rc == 0
    assert "Could not write release log" in capsys.readouterr().err

    # Exit 1: server deploy fails through main.
    settings2 = _make_settings(tmp_path / "fail")
    cfg2 = _write_config(tmp_path / "fail.toml", settings2)
    _prep_prod_prereqs(settings2)
    sc_fail = ShipScenario(settings2, server_job_result="failed")
    assert main(["--config", str(cfg2), "ship", SHA_NEW], runner=sc_fail.runner) == 3
    assert (
        main(
            ["--config", str(cfg2), "ship", SHA_NEW, "--approved", "go"],
            runner=sc_fail.runner,
            clock=FakeClock(),
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Correction round 2: watch SSH disconnect, rollback when prod is down, lock re-check
# ---------------------------------------------------------------------------


def test_watch_ssh_disconnect_with_502_api_never_rolls_back(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Point 1: SSH 255 + /readyz 502 + web answering 3 times -> stop_watching, NO rollback.
    settings = _make_settings(tmp_path)
    _prep_prod_prereqs(settings)

    def api_502(url: str, _n: int) -> HttpResult | None:
        if sc.health_calls >= 1 and url == f"{settings.prod_api_url}/readyz":
            return HttpResult(url=url, status=502, error="HTTP 502")
        return None

    sc = ShipScenario(
        settings,
        health_provider=lambda _n: CommandResult(argv=("ssh",), returncode=255, stderr="ssh err"),
        http_override=api_502,
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert sc.health_calls == 3
    assert not any(e.startswith(("server_start:rollback", "web_redeploy")) for e in sc.events)
    err = capsys.readouterr().err
    assert "server=HTTP 502" in err
    assert f"web={SHA_NEW[:8]}" in err
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.phase == "watching"


def test_rollback_when_prod_server_down_unfinished_watching_and_explicit_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Point 2a: server down after unfinished 'watching' ship -> rolls back cleanly.
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="watching",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_NEW,
            script_commit=SHA_NEW,
        ),
    )
    sc = ShipScenario(settings, initial_server=None, initial_web=SHA_NEW)
    rc = rollback_command(settings, sc.runner, reason="prod crashed", clock=FakeClock())
    assert rc == 0
    out = capsys.readouterr().out
    assert f"Production's server does not answer. Assuming it may run {SHA_NEW}" in out
    assert sc.live_server == SHA_OLD
    assert sc.live_web == SHA_OLD

    # Point 2b: server down with done ship.json + explicit --server/--web -> rolls back.
    settings2 = _make_settings(tmp_path / "explicit")
    assert settings2.ship_web_path is not None
    kept_web_build_dir(settings2.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    save_ship_state(
        settings2.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="done",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_NEW,
            script_commit=SHA_NEW,
        ),
    )
    sc2 = ShipScenario(settings2, initial_server=None, initial_web=SHA_NEW)
    # Without --server/--web it refuses and asks for explicit targets.
    with pytest.raises(ShipError, match="--server COMMIT --web COMMIT"):
        rollback_command(settings2, sc2.runner, reason="need explicit", clock=FakeClock())
    rc2 = rollback_command(
        settings2,
        sc2.runner,
        reason="prod down",
        server_commit=SHA_OLD,
        web_commit=SHA_OLD,
        clock=FakeClock(),
    )
    assert rc2 == 0
    assert sc2.live_server == SHA_OLD
    assert sc2.live_web == SHA_OLD

    # Point 2c: refused when possible schema (max of commit & previous) is higher than target.
    sc_schema = ShipScenario(
        settings2, initial_server=None, initial_web=SHA_NEW, old_schema=10, new_schema=11
    )
    save_ship_state(
        settings2.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="done",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=11,
        ),
    )
    assert (
        rollback_command(
            settings2,
            sc_schema.runner,
            reason="try schema",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )
        == 2
    )


def test_rollback_when_prod_server_down_refused_without_usable_ship_json_and_web_unreadable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Point 2d: refused without ship.json, naming manual command.
    settings = _make_settings(tmp_path)
    sc = ShipScenario(settings, initial_server=None, initial_web=SHA_NEW)
    with pytest.raises(ShipError, match="deploy/deploy_server.sh rollback <commit>"):
        rollback_command(
            settings,
            sc.runner,
            reason="down",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )

    # Point 2e: refused when ship.json holds a rehearsal.
    save_ship_state(
        settings.stage_state_dir,
        ShipState(
            operation="rehearsal",
            commit=SHA_NEW,
            phase="done",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
        ),
    )
    with pytest.raises(ShipError, match="deploy/deploy_server.sh rollback <commit>"):
        rollback_command(
            settings,
            sc.runner,
            reason="down",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )

    # Point 2f: only web unreadable -> works with explicit targets; plan shows 'unknown'.
    settings2 = _make_settings(tmp_path / "webdown")
    assert settings2.ship_web_path is not None
    kept_web_build_dir(settings2.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    sc_web = ShipScenario(settings2, initial_server=SHA_NEW, initial_web=None)
    with pytest.raises(ShipError, match="--server COMMIT --web COMMIT"):
        rollback_command(settings2, sc_web.runner, reason="web down", clock=FakeClock())
    rc = rollback_command(
        settings2,
        sc_web.runner,
        reason="web down",
        server_commit=SHA_OLD,
        web_commit=SHA_OLD,
        clock=FakeClock(),
    )
    assert rc == 0
    assert "Production web now:    unknown" in capsys.readouterr().out
    assert sc_web.live_server == SHA_OLD
    assert sc_web.live_web == SHA_OLD


def test_rollback_refuses_if_ship_state_changes_before_lock(tmp_path: Path) -> None:
    # Point 3: ship.json changes between plan and acquiring lock -> refuse with exact message.
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", SHA_OLD).mkdir(parents=True, exist_ok=True)
    mutated = [False]

    def mutate_on_list() -> CommandResult | None:
        if not mutated[0]:
            mutated[0] = True
            save_ship_state(
                settings.stage_state_dir,
                ShipState(
                    operation="ship",
                    commit=SHA_OTHER,
                    phase="watching",
                    started_at="2026-12-23T10:05:00Z",
                    previous_server_commit=SHA_NEW,
                    previous_web_commit=SHA_NEW,
                    old_schema=10,
                    new_schema=10,
                ),
            )
        return None

    sc = ShipScenario(
        settings,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        list_jobs_override=mutate_on_list,
    )
    with pytest.raises(
        ShipError, match="The release state changed; run rollback again to see the new plan."
    ):
        rollback_command(
            settings,
            sc.runner,
            reason="race test",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )
    assert sc.started_jobs == []


# ---------------------------------------------------------------------------
# First rehearsal fixes: install before list, job reason surfaced
# ---------------------------------------------------------------------------


def test_install_deploy_scripts_runs_before_first_list_for_all_commands(tmp_path: Path) -> None:
    # 1. ship preview
    settings = _make_settings(tmp_path / "ship")
    _prep_prod_prereqs(settings)
    sc_ship = ShipScenario(settings)
    assert ship_preview(settings, sc_ship.runner, commit=SHA_NEW) == 3
    assert sc_ship.events.index("install:server_deploy.py") < sc_ship.events.index("server_list")

    # 2. ship --rehearse
    settings_reh = _make_settings(tmp_path / "rehearse")
    assert settings_reh.stage_web_path is not None
    kept_web_build_dir(
        settings_reh.stage_web_path, settings_reh.stage_web_branch, SHA_OLD
    ).mkdir(parents=True, exist_ok=True)
    sc_reh = ShipScenario(settings_reh, is_staging=True)
    assert ship_rehearse(settings_reh, sc_reh.runner, commit=SHA_NEW, clock=FakeClock()) == 0
    assert sc_reh.events.index("install:server_deploy.py") < sc_reh.events.index("server_list")

    # 3. rollback
    settings_rb = _make_settings(tmp_path / "rb")
    assert settings_rb.ship_web_path is not None
    kept_web_build_dir(settings_rb.ship_web_path, "main", SHA_OLD).mkdir(
        parents=True, exist_ok=True
    )
    sc_rb = ShipScenario(settings_rb, initial_server=SHA_NEW, initial_web=SHA_NEW)
    assert (
        rollback_command(
            settings_rb,
            sc_rb.runner,
            reason="revert",
            server_commit=SHA_OLD,
            web_commit=SHA_OLD,
            clock=FakeClock(),
        )
        == 0
    )
    assert sc_rb.events.index("install:server_deploy.py") < sc_rb.events.index("server_list")

    # 4. ship --resume (starting_server and rolling_back_server), plus install failure keeps phase
    settings_res = _make_settings(tmp_path / "resume")
    assert settings_res.ship_web_path is not None
    kept_web_build_dir(settings_res.ship_web_path, "main", SHA_OLD).mkdir(
        parents=True, exist_ok=True
    )
    save_ship_state(
        settings_res.stage_state_dir,
        ShipState(
            operation="ship",
            commit=SHA_NEW,
            phase="starting_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_OLD,
            previous_web_commit=SHA_OLD,
            old_schema=10,
            new_schema=10,
        ),
    )
    sc_res_fail = ShipScenario(settings_res, install_fails=True)
    assert ship_resume(settings_res, sc_res_fail.runner, clock=FakeClock()) == 1
    still = load_ship_state(settings_res.stage_state_dir)
    assert still is not None and still.phase == "starting_server"

    sc_res_ok = ShipScenario(
        settings_res,
        existing_jobs=[
            {"id": JOB_PULL, "kind": "pull", "commit": SHA_NEW, "status": "running"}
        ],
    )
    assert ship_resume(settings_res, sc_res_ok.runner, clock=FakeClock()) == 0
    assert (
        sc_res_ok.events.index("install:server_deploy.py") < sc_res_ok.events.index("server_list")
    )

    save_ship_state(
        settings_res.stage_state_dir,
        ShipState(
            operation="rollback",
            commit=SHA_OLD,
            phase="rolling_back_server",
            started_at="2026-12-23T10:00:00Z",
            previous_server_commit=SHA_NEW,
            previous_web_commit=SHA_NEW,
            old_schema=10,
            new_schema=10,
            target_web_commit=SHA_OLD,
            script_commit=SHA_NEW,
            reason="resume rb",
        ),
    )
    sc_res_rb = ShipScenario(
        settings_res,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        existing_jobs=[
            {"id": JOB_RB, "kind": "rollback", "commit": SHA_OLD, "status": "running"}
        ],
    )
    assert ship_resume(settings_res, sc_res_rb.runner, clock=FakeClock()) == 0
    assert (
        sc_res_rb.events.index("install:server_deploy.py") < sc_res_rb.events.index("server_list")
    )


def test_job_reason_is_surfaced_in_output_state_and_log_for_release_and_rollback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Release failure with job reason and empty output_tail.
    settings = _make_settings(tmp_path / "rel")
    _prep_prod_prereqs(settings)
    rel_reason = "Could not unpack archive: absolute symlink under .claude"
    sc = ShipScenario(
        settings,
        server_job_result="failed",
        server_job_reason=rel_reason,
    )
    assert ship_preview(settings, sc.runner, commit=SHA_NEW) == 3
    capsys.readouterr()
    rc = ship_approved(
        settings, sc.runner, commit=SHA_NEW, approval_text="go", clock=FakeClock()
    )
    assert rc == 1
    assert rel_reason in capsys.readouterr().err
    state = load_ship_state(settings.stage_state_dir)
    assert state is not None and state.failure is not None and rel_reason in state.failure
    entry = read_entries(settings.release_log_path)[-1]
    assert entry.reason is not None and rel_reason in entry.reason

    # 2. Rollback failure with job reason and empty output_tail.
    settings2 = _make_settings(tmp_path / "rb")
    assert settings2.ship_web_path is not None
    kept_web_build_dir(settings2.ship_web_path, "main", SHA_OLD).mkdir(
        parents=True, exist_ok=True
    )
    rb_reason = "Could not unpack archive: corrupt tarball"
    sc_rb = ShipScenario(
        settings2,
        initial_server=SHA_NEW,
        initial_web=SHA_NEW,
        rollback_server_ok=False,
        rollback_job_reason=rb_reason,
    )
    rc_rb = rollback_command(
        settings2,
        sc_rb.runner,
        reason="revert",
        server_commit=SHA_OLD,
        web_commit=SHA_OLD,
        clock=FakeClock(),
    )
    assert rc_rb == 1
    assert rb_reason in capsys.readouterr().err
    state2 = load_ship_state(settings2.stage_state_dir)
    assert state2 is not None and state2.failure is not None and rb_reason in state2.failure
    entry2 = read_entries(settings2.release_log_path)[-1]
    assert entry2.reason is not None and rb_reason in entry2.reason
