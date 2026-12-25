"""Unit tests for release_runner.ship_checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from release_runner.config import Settings
from release_runner.runner import CommandResult, HttpResult
from release_runner.ship_checks import (
    compare_requirements_lock,
    evaluate_production_gate,
    format_release_summary,
    is_non_prod_path,
    kept_web_build_dir,
    parse_ledger_schema_version,
    parse_requirements_lock,
)
from release_runner.stage_state import append_stage_log, log_file_path
from tests.fakes import FakeRunner, is_queue_list, logic_run, queue_list_result

SHA_OLD = "1111111111111111111111111111111111111111"
SHA_STAGED = "2222222222222222222222222222222222222222"
SHA_NEW = "3333333333333333333333333333333333333333"
SHA_ANC = "4444444444444444444444444444444444444444"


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
        ship_web_path=tmp_path / "MAYOS-ship-web",
    )


def _green_runs(settings: Settings, *, include_app: bool = True) -> list[dict[str, str]]:
    runs = [
        {"name": settings.check_full_python, "status": "completed", "conclusion": "success"},
        {"name": settings.check_image, "status": "completed", "conclusion": "success"},
        {"name": settings.check_lint, "status": "completed", "conclusion": "success"},
    ]
    if include_app:
        runs.append({"name": settings.check_app, "status": "completed", "conclusion": "success"})
    return runs


def _make_gate_runner(
    settings: Settings,
    *,
    prod_server: str | None = SHA_OLD,
    prod_web: str | None = SHA_OLD,
    on_master: bool = True,
    fetch_ok: bool = True,
    prod_is_ancestor: bool = True,
    check_runs_by_sha: dict[str, list[dict[str, str]]] | None = None,
    diff_files_by_pair: dict[tuple[str, str], list[str]] | None = None,
    dirty_paths: set[Path] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    old_schema_src: str | None = "CURRENT_LEDGER_SCHEMA_VERSION = 10\n",
    new_schema_src: str | None = "CURRENT_LEDGER_SCHEMA_VERSION = 10\n",
    old_reqs: str | None = "fastapi==0.110.0\n",
    new_reqs: str | None = "fastapi==0.111.0\n",
    git_log_text: str = "Fix login #101\n",
    issues: dict[int, dict[str, Any]] | None = None,
    tree_hashes: dict[str, str] | None = None,
    ancestors: list[str] | None = None,
    install_fails: bool = False,
) -> FakeRunner:
    runs_map = (
        check_runs_by_sha
        if check_runs_by_sha is not None
        else {SHA_NEW: _green_runs(settings)}
    )
    diff_map = diff_files_by_pair or {}
    dirty = dirty_paths or set()
    server_jobs = jobs if jobs is not None else []
    issue_map = issues if issues is not None else {101: {"title": "Fix login flow"}}
    trees = tree_hashes or {}
    anc_list = ancestors or []
    deploy_installed = [False]

    http_responses: dict[str, HttpResult] = {}
    if prod_server is not None:
        http_responses[f"{settings.prod_api_url}/readyz"] = HttpResult(
            url=f"{settings.prod_api_url}/readyz",
            status=200,
            body=json.dumps({"commit": prod_server}),
        )
    if prod_web is not None:
        http_responses[f"{settings.prod_web_url}/app/build.json"] = HttpResult(
            url=f"{settings.prod_web_url}/app/build.json",
            status=200,
            body=json.dumps({"commit": prod_web}),
        )

    def handle_cmd(argv: tuple[str, ...], cwd: Path | None, _timeout: float) -> CommandResult:
        if argv[0] == "git":
            if argv[1] == "fetch":
                return CommandResult(
                    argv=argv,
                    returncode=0 if fetch_ok else 1,
                    stderr="" if fetch_ok else "fetch failed",
                )
            if argv[1] == "rev-parse":
                spec = argv[-1]
                if spec in trees:
                    return CommandResult(argv=argv, returncode=0, stdout=trees[spec] + "\n")
                if spec.endswith("^{commit}"):
                    raw = spec.removesuffix("^{commit}")
                    for cand in (SHA_OLD, SHA_STAGED, SHA_NEW, SHA_ANC):
                        if cand.startswith(raw.lower()):
                            return CommandResult(argv=argv, returncode=0, stdout=cand + "\n")
                    return CommandResult(argv=argv, returncode=1, stderr="not found")
                if spec == "HEAD":
                    return CommandResult(argv=argv, returncode=0, stdout=SHA_NEW + "\n")
                return CommandResult(argv=argv, returncode=1)
            if argv[1] == "merge-base" and argv[2] == "--is-ancestor":
                _older, newer = argv[3], argv[4]
                if newer == "origin/master":
                    return CommandResult(argv=argv, returncode=0 if on_master else 1)
                return CommandResult(argv=argv, returncode=0 if prod_is_ancestor else 1)
            if argv[1] == "rev-list":
                return CommandResult(argv=argv, returncode=0, stdout="\n".join(anc_list) + "\n")
            if argv[1] == "diff" and "--name-only" in argv:
                pair = (argv[-2], argv[-1])
                if pair in diff_map:
                    return CommandResult(
                        argv=argv, returncode=0, stdout="\n".join(diff_map[pair]) + "\n"
                    )
                return CommandResult(argv=argv, returncode=1, stderr="unknown diff")
            if argv[1] == "status" and argv[2] == "--porcelain":
                if cwd is not None and cwd in dirty:
                    return CommandResult(argv=argv, returncode=0, stdout=" M dirty.py\n")
                return CommandResult(argv=argv, returncode=0, stdout="")
            if argv[1] == "symbolic-ref":
                return CommandResult(argv=argv, returncode=0, stdout="master\n")
            if argv[1] == "log":
                return CommandResult(argv=argv, returncode=0, stdout=git_log_text)
            if argv[1] == "show":
                target_spec = argv[2]
                if target_spec == f"{SHA_OLD}:requirements-lock.txt":
                    return (
                        CommandResult(argv=argv, returncode=0, stdout=old_reqs)
                        if old_reqs is not None
                        else CommandResult(argv=argv, returncode=1, stderr="missing")
                    )
                if target_spec == f"{SHA_NEW}:requirements-lock.txt":
                    return (
                        CommandResult(argv=argv, returncode=0, stdout=new_reqs)
                        if new_reqs is not None
                        else CommandResult(argv=argv, returncode=1, stderr="missing")
                    )
                if target_spec == f"{SHA_OLD}:database/migration_manager.py":
                    return (
                        CommandResult(argv=argv, returncode=0, stdout=old_schema_src)
                        if old_schema_src is not None
                        else CommandResult(argv=argv, returncode=1, stderr="missing")
                    )
                if target_spec == f"{SHA_NEW}:database/migration_manager.py":
                    return (
                        CommandResult(argv=argv, returncode=0, stdout=new_schema_src)
                        if new_schema_src is not None
                        else CommandResult(argv=argv, returncode=1, stderr="missing")
                    )
                return CommandResult(argv=argv, returncode=1, stderr="not found")
        if argv[0] == settings.gh_command and argv[1] == "api":
            endpoint = argv[2]
            if "/check-runs" in endpoint:
                sha_part = endpoint.split("/commits/")[1].split("/check-runs")[0]
                return CommandResult(
                    argv=argv,
                    returncode=0,
                    stdout=json.dumps({"check_runs": runs_map.get(sha_part, [])}),
                )
            if "/issues/" in endpoint:
                num = int(endpoint.rsplit("/", 1)[-1])
                if num in issue_map:
                    return CommandResult(
                        argv=argv, returncode=0, stdout=json.dumps(issue_map[num])
                    )
                return CommandResult(argv=argv, returncode=1, stderr="not found")
        if argv[0] == "scp":
            return CommandResult(argv=argv, returncode=0)
        if is_queue_list(argv):
            return queue_list_result(argv, [logic_run(SHA_NEW)])
        if argv[0] == "ssh":
            remote = argv[-1]
            if 'echo "PRESENT"' in remote:
                if install_fails:
                    return CommandResult(argv=argv, returncode=255, stderr="ssh install failed")
                return CommandResult(argv=argv, returncode=0, stdout="MISSING\n")
            if "mv -Tf" in remote:
                if "server_deploy.py" in remote:
                    deploy_installed[0] = True
                return CommandResult(argv=argv, returncode=0)
            if "server_deploy.py" in remote and "list" in remote:
                if not deploy_installed[0]:
                    return CommandResult(
                        argv=argv,
                        returncode=2,
                        stderr="python3: can't open file '.../server_deploy.py'",
                    )
                return CommandResult(argv=argv, returncode=0, stdout=json.dumps(server_jobs))
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected: {argv}")

    return FakeRunner(http_responses=http_responses, command_handler=handle_cmd)


def _create_kept_build(settings: Settings, commit: str) -> None:
    assert settings.ship_web_path is not None
    kept_web_build_dir(settings.ship_web_path, "main", commit).mkdir(parents=True, exist_ok=True)


def test_gate_passes_when_all_six_rules_hold(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
        timestamp="2026-12-23T09:00:00Z",
    )
    append_stage_log(
        settings.stage_state_dir,
        event="reviewed",
        commit=SHA_NEW,
        answer="ok",
        timestamp="2026-12-23T09:10:00Z",
    )
    runner = _make_gate_runner(settings)
    report = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report.passed is True
    assert report.failures == ()
    assert report.old_schema == 10
    assert report.new_schema == 10
    assert report.ticket_ids == ("#101",)

    summary = format_release_summary(report)
    assert "Automatic rollback is possible." in summary
    assert "fastapi 0.110.0 -> 0.111.0" in summary
    assert "#101: Fix login flow" in summary
    assert f"release-runner ship {SHA_NEW} --approved" in summary


def test_gate_lists_multiple_failures_together(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    runner = _make_gate_runner(
        settings,
        on_master=False,
        prod_is_ancestor=False,
        check_runs_by_sha={
            SHA_NEW: [
                {"name": settings.check_full_python, "status": "in_progress", "conclusion": None},
                {"name": settings.check_image, "status": "completed", "conclusion": "failure"},
                {"name": settings.check_lint, "status": "completed", "conclusion": "success"},
                {"name": settings.check_app, "status": "completed", "conclusion": "success"},
            ]
        },
        dirty_paths={settings.ship_web_path},
        jobs=[{"id": "20261223-090000-pull-1a2b", "status": "running"}],
        new_schema_src="not valid python ((",
    )
    report = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report.passed is False
    joined = "\n".join(report.failures)
    assert "On master:" in joined
    assert "Newer than production:" in joined
    assert "wait and try again" in joined
    assert "Image test" in joined
    assert "Staging ran the same code:" in joined
    assert "Web can go back:" in joined
    assert "Clean checkouts:" in joined
    assert "No running release job:" in joined
    assert "Ledger schema:" in joined


def test_gate_already_released_and_unreadable_prod(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_NEW)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
    )

    runner_same = _make_gate_runner(settings, prod_server=SHA_NEW, prod_web=SHA_NEW)
    rep_same = evaluate_production_gate(
        settings, runner_same, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert any("already released" in f for f in rep_same.failures)

    runner_missing = _make_gate_runner(settings, prod_server=None, prod_web=None)
    rep_missing = evaluate_production_gate(
        settings, runner_missing, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert sum(1 for f in rep_missing.failures if f.startswith("Newer than production:")) == 2


def test_gate_app_identical_ancestor_passes_when_missing_on_commit(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
    )
    runner = _make_gate_runner(
        settings,
        check_runs_by_sha={
            SHA_NEW: _green_runs(settings, include_app=False),
            SHA_ANC: _green_runs(settings, include_app=True),
        },
        tree_hashes={
            f"{SHA_NEW}:mobile": "tree-mobile-1",
            f"{SHA_NEW}:.github/workflows/mobile.yml": "blob-wf-1",
            f"{SHA_ANC}:mobile": "tree-mobile-1",
            f"{SHA_ANC}:.github/workflows/mobile.yml": "blob-wf-1",
        },
        ancestors=[SHA_NEW, SHA_ANC],
    )
    report = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report.passed is True
    assert any("identical-app ancestor" in n for n in report.notes)


def test_gate_staging_docs_tests_diff_counts_but_app_file_does_not(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_STAGED,
        server_commit=SHA_STAGED,
        web_commit=SHA_STAGED,
        timestamp="2026-12-23T08:00:00Z",
    )
    # Rehearsed event must be ignored by rule 4.
    append_stage_log(
        settings.stage_state_dir,
        event="rehearsed",
        commit=SHA_NEW,
        result="passed",
    )

    runner_docs = _make_gate_runner(
        settings,
        diff_files_by_pair={
            (SHA_STAGED, SHA_NEW): [
                "docs/guide.md",
                "tests/test_api.py",
                ".github/workflows/ci.yml",
                ".claude/notes.txt",
                "README.md",
            ]
        },
    )
    rep_docs = evaluate_production_gate(
        settings, runner_docs, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert rep_docs.passed is True
    assert rep_docs.staging_match is not None
    assert rep_docs.staging_match.review_answer is None
    assert "not reviewed" in format_release_summary(rep_docs)
    diff_cmds = [c.argv for c in runner_docs.commands if c.argv[:2] == ("git", "diff")]
    assert any("--no-renames" in argv for argv in diff_cmds)
    assert is_non_prod_path(".github/workflows/ci.yml") is True
    assert is_non_prod_path(".claude/rules.txt") is True
    assert is_non_prod_path("docs/guide.md") is True
    assert is_non_prod_path("tests/test_a.py") is True
    assert is_non_prod_path("app/main.py") is False

    runner_app = _make_gate_runner(
        settings,
        diff_files_by_pair={(SHA_STAGED, SHA_NEW): ["docs/guide.md", "mobile/lib/main.dart"]},
    )
    rep_app = evaluate_production_gate(
        settings, runner_app, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert rep_app.passed is False
    assert any("Staging ran the same code:" in f for f in rep_app.failures)


def test_gate_staging_problem_review_and_malformed_log_refuse(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
    )
    append_stage_log(
        settings.stage_state_dir,
        event="reviewed",
        commit=SHA_NEW,
        answer="problem",
        note="Checkout button broken",
    )
    runner = _make_gate_runner(settings)
    rep_prob = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert rep_prob.passed is False
    assert any("Checkout button broken" in f for f in rep_prob.failures)

    # Malformed line in staging-log.jsonl is an error, not skipped.
    with log_file_path(settings.stage_state_dir).open("a", encoding="utf-8") as handle:
        handle.write("{corrupt json\n")
    rep_bad = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert rep_bad.passed is False
    assert any("malformed JSON" in f for f in rep_bad.failures)


def test_package_diff_parsing_truncation_and_missing_file(tmp_path: Path) -> None:
    lock_text = "\n".join(
        [
            "# comment line",
            "--index-url https://pypi.invalid/simple",
            'requests[security]==2.31.0 ; python_version >= "3.12" \\',
            "    --hash=sha256:abcdef",
            "uvicorn==0.30.0 # inline comment",
            "ignored-flag --hash=sha256:1234",
        ]
    )
    parsed = parse_requirements_lock(lock_text)
    assert parsed == {"requests": "2.31.0", "uvicorn": "0.30.0"}

    settings = _make_settings(tmp_path)
    many_old = "\n".join(f"pkg{i:02d}==1.0.0" for i in range(35)) + "\nremoved-pkg==1.0.0\n"
    many_new = "\n".join(f"pkg{i:02d}==2.0.0" for i in range(35)) + "\nadded-pkg==1.0.0\n"
    runner = _make_gate_runner(settings, old_reqs=many_old, new_reqs=many_new)
    diff = compare_requirements_lock(runner, settings.mayos_path, SHA_OLD, SHA_NEW)
    assert len(diff.entries) == 37
    assert "added added-pkg 1.0.0" in diff.entries
    assert "removed removed-pkg 1.0.0" in diff.entries
    assert "pkg00 1.0.0 -> 2.0.0" in diff.entries

    runner_missing = _make_gate_runner(settings, old_reqs=None, new_reqs="fastapi==0.111.0\n")
    diff_missing = compare_requirements_lock(runner_missing, settings.mayos_path, SHA_OLD, SHA_NEW)
    assert diff_missing.note is not None
    assert "missing" in diff_missing.note


def test_schema_rise_and_arabic_ticket_summary(tmp_path: Path) -> None:
    assert parse_ledger_schema_version("CURRENT_LEDGER_SCHEMA_VERSION: int = 14\n") == 14
    assert parse_ledger_schema_version("CURRENT_LEDGER_SCHEMA_VERSION = True\n") is None
    assert parse_ledger_schema_version("x = 1\n") is None

    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
    )
    runner = _make_gate_runner(
        settings,
        old_schema_src="CURRENT_LEDGER_SCHEMA_VERSION = 10\n",
        new_schema_src="CURRENT_LEDGER_SCHEMA_VERSION = 11\n",
        git_log_text="Ticket #202\n",
        issues={202: {"title": "إصلاح تسجيل الدخول"}},
    )
    report = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report.passed is True
    summary = format_release_summary(report)
    assert "raises the ledger schema from 10 to 11" in summary
    assert "Automatic rollback will NOT be possible." in summary
    assert "Player data is never touched" in summary
    assert "  - #202:\n    إصلاح تسجيل الدخول" in summary


def test_gate_installs_deploy_scripts_before_list_and_reports_install_failure(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    assert settings.ship_web_path is not None
    _create_kept_build(settings, SHA_OLD)
    append_stage_log(
        settings.stage_state_dir,
        event="staged",
        commit=SHA_NEW,
        server_commit=SHA_NEW,
        web_commit=SHA_NEW,
    )

    runner = _make_gate_runner(settings)
    report = evaluate_production_gate(
        settings, runner, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report.passed is True
    ssh_cmds = [c.argv[-1] for c in runner.commands if c.argv[0] == "ssh"]
    install_idx = next(
        i for i, cmd in enumerate(ssh_cmds) if "mv -Tf" in cmd and "server_deploy.py" in cmd
    )
    list_idx = next(
        i for i, cmd in enumerate(ssh_cmds) if "server_deploy.py" in cmd and "list" in cmd
    )
    assert install_idx < list_idx

    runner_fail = _make_gate_runner(settings, install_fails=True)
    report_fail = evaluate_production_gate(
        settings, runner_fail, SHA_NEW, ship_web_path=settings.ship_web_path
    )
    assert report_fail.passed is False
    assert any("No running release job:" in f for f in report_fail.failures)
