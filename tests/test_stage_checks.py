"""Unit tests for release_runner.stage_checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from release_runner.config import Settings
from release_runner.runner import CommandResult, HttpResult
from release_runner.stage_checks import check_stage_gate, evaluate_check_state
from tests.fakes import FakeRunner

SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
PROD_SHA = "1111111111111111111111111111111111111111"
BASE_SHA = "2222222222222222222222222222222222222222"
ANC_1 = "3333333333333333333333333333333333333333"
ANC_2 = "4444444444444444444444444444444444444444"


def _make_settings(tmp_path: Path, *, gh_command: str = "gh") -> Settings:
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
        gh_command=gh_command,
    )


def _gh_checks_json(*entries: tuple[str, str, str | None]) -> str:
    return json.dumps(
        {
            "check_runs": [
                {"name": name, "status": status, "conclusion": conclusion}
                for name, status, conclusion in entries
            ]
        }
    )


def _all_green_json() -> str:
    return _gh_checks_json(
        ("Production Image Smoke Test", "completed", "success"),
        ("Lint", "completed", "success"),
        ("Mobile Tests", "completed", "success"),
        ("Unit, Concurrency & Telemetry Tests", "completed", "success"),
    )


def test_evaluate_check_state_rules() -> None:
    assert evaluate_check_state([], "Lint") == "missing"
    assert (
        evaluate_check_state(
            [{"name": "Lint", "status": "completed", "conclusion": "success"}],
            "Lint",
        )
        == "green"
    )
    assert (
        evaluate_check_state(
            [
                {"name": "Lint", "status": "completed", "conclusion": "success"},
                {"name": "Lint", "status": "in_progress", "conclusion": None},
            ],
            "Lint",
        )
        == "pending"
    )
    assert (
        evaluate_check_state(
            [
                {"name": "Lint", "status": "in_progress", "conclusion": None},
                {"name": "Lint", "status": "completed", "conclusion": "failure"},
            ],
            "Lint",
        )
        == "red"
    )


def test_gate_all_green_never_queries_server_queue(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, gh_command="/usr/local/bin/gh custom")

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv == (
            "/usr/local/bin/gh custom",
            "api",
            f"repos/owner/repo/commits/{SHA}/check-runs?per_page=100",
        ):
            return CommandResult(argv=argv, returncode=0, stdout=_all_green_json())
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    result = check_stage_gate(settings, fake, SHA)
    assert result.passed is True
    assert result.failures == ()
    assert not any(c.argv[0] == "ssh" for c in fake.commands)


def test_gate_unreadable_github_answer_refuses(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_err = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=1, stderr="API rate limit"
        )
    )
    res1 = check_stage_gate(settings, fake_err, SHA)
    assert res1.passed is False
    assert "Could not read GitHub checks" in res1.failures[0]

    fake_bad_json = FakeRunner(
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=0, stdout="{broken"
        )
    )
    res2 = check_stage_gate(settings, fake_bad_json, SHA)
    assert res2.passed is False
    assert "Could not read GitHub checks" in res2.failures[0]


def test_gate_lists_all_failures_and_says_wait_for_pending(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    checks_json = _gh_checks_json(
        ("Production Image Smoke Test", "in_progress", None),
        ("Lint", "completed", "failure"),
        ("Mobile Tests", "queued", None),
        ("Unit, Concurrency & Telemetry Tests", "completed", "failure"),
    )

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[0] == "gh":
            return CommandResult(argv=argv, returncode=0, stdout=checks_json)
        if argv[0] == "ssh":
            return CommandResult(argv=argv, returncode=0, stdout="NO_QUEUE\n")
        return CommandResult(argv=argv, returncode=1)

    fake = FakeRunner(command_handler=handler)
    res = check_stage_gate(settings, fake, SHA)
    assert res.passed is False
    assert len(res.failures) == 4
    joined = "\n".join(res.failures)
    assert "Image test" in joined and "wait and try again" in joined
    assert "Lint" in joined and "failed" in joined
    assert "App tests" in joined and "wait and try again" in joined
    assert "Python tests" in joined and "failed" in joined


def test_gate_red_beats_passed_server_queue_runs(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    checks_json = _gh_checks_json(
        ("Production Image Smoke Test", "completed", "success"),
        ("Lint", "completed", "success"),
        ("Mobile Tests", "completed", "failure"),
        ("Unit, Concurrency & Telemetry Tests", "completed", "failure"),
    )
    queue_payload = json.dumps(
        {
            "runs": [
                {
                    "id": "run-app-full",
                    "commit": SHA,
                    "kind": "app",
                    "full": True,
                    "tests": [],
                    "status": "finished",
                    "result": "passed",
                },
                {
                    "id": "run-py-full",
                    "commit": SHA,
                    "kind": "python",
                    "full": True,
                    "tests": [],
                    "status": "finished",
                    "result": "passed",
                },
            ]
        }
    )
    fake = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=checks_json)
            if argv[0] == "gh"
            else CommandResult(argv=argv, returncode=0, stdout=queue_payload)
        )
    )
    res = check_stage_gate(settings, fake, SHA)
    assert res.passed is False
    assert len(res.failures) == 2
    # Neither queue nor git needed when both are red.
    assert not any(c.argv[0] == "ssh" for c in fake.commands)


def test_gate_app_tests_from_identical_ancestor_and_red_ancestor_refuses(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    commit_checks = _gh_checks_json(
        ("Production Image Smoke Test", "completed", "success"),
        ("Lint", "completed", "success"),
        ("Unit, Concurrency & Telemetry Tests", "completed", "success"),
    )
    anc_green = _gh_checks_json(("Mobile Tests", "completed", "success"))
    anc_red = _gh_checks_json(("Mobile Tests", "completed", "failure"))

    def make_handler(anc2_json: str) -> Any:
        def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
            if argv[:2] == ("gh", "api"):
                if f"/{SHA}/" in argv[2]:
                    return CommandResult(argv=argv, returncode=0, stdout=commit_checks)
                if f"/{ANC_2}/" in argv[2]:
                    return CommandResult(argv=argv, returncode=0, stdout=anc2_json)
            if argv[:2] == ("git", "rev-list"):
                return CommandResult(argv=argv, returncode=0, stdout=f"{SHA}\n{ANC_1}\n{ANC_2}\n")
            if argv[:2] == ("git", "rev-parse"):
                spec = argv[2]
                if spec.startswith(f"{ANC_1}:"):
                    return CommandResult(argv=argv, returncode=0, stdout="different-tree\n")
                return CommandResult(argv=argv, returncode=0, stdout="same-tree\n")
            return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

        return handler

    # Green identical-app ancestor passes and names the ancestor commit.
    fake_ok = FakeRunner(command_handler=make_handler(anc_green))
    res_ok = check_stage_gate(settings, fake_ok, SHA)
    assert res_ok.passed is True
    assert any(ANC_2[:8] in note for note in res_ok.notes)
    assert not any(c.argv[0] == "ssh" for c in fake_ok.commands)

    # Red identical-app ancestor refuses.
    fake_red = FakeRunner(command_handler=make_handler(anc_red))
    res_red = check_stage_gate(settings, fake_red, SHA)
    assert res_red.passed is False
    assert any(ANC_2[:8] in f for f in res_red.failures)


def test_gate_python_queue_coverage_colon_entry_and_docs_only(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    checks_no_py = _gh_checks_json(
        ("Production Image Smoke Test", "completed", "success"),
        ("Lint", "completed", "success"),
        ("Mobile Tests", "completed", "success"),
    )
    prod_http = {
        f"{settings.prod_api_url}/readyz": HttpResult(
            url=f"{settings.prod_api_url}/readyz",
            status=200,
            body=json.dumps({"commit": PROD_SHA}),
        )
    }

    def make_handler(diff_stdout: str, queue_runs: list[dict[str, Any]]) -> Any:
        def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
            if argv[0] == "gh":
                return CommandResult(argv=argv, returncode=0, stdout=checks_no_py)
            if argv[:2] == ("git", "merge-base"):
                return CommandResult(argv=argv, returncode=0, stdout=f"{BASE_SHA}\n")
            if argv[:2] == ("git", "diff"):
                return CommandResult(argv=argv, returncode=0, stdout=diff_stdout)
            if argv[0] == "ssh":
                return CommandResult(
                    argv=argv, returncode=0, stdout=json.dumps({"runs": queue_runs})
                )
            return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

        return handler

    # 1. Docs/mobile/md only -> passes without querying queue.
    fake_docs = FakeRunner(
        http_responses=prod_http,
        command_handler=make_handler("mobile/lib/a.dart\ndocs/guide.txt\nREADME.md\n", []),
    )
    res_docs = check_stage_gate(settings, fake_docs, SHA)
    assert res_docs.passed is True
    assert res_docs.merge_base == BASE_SHA
    assert not any(c.argv[0] == "ssh" for c in fake_docs.commands)

    # 2. Entry with '::' does NOT cover its file.
    fake_colon = FakeRunner(
        http_responses=prod_http,
        command_handler=make_handler(
            "api/auth.py\ntests/sub/test_auth.py\n",
            [
                {
                    "id": "run-subset-1",
                    "commit": SHA,
                    "kind": "python",
                    "full": False,
                    "tests": ["tests/sub/test_auth.py::test_login"],
                    "status": "finished",
                    "result": "passed",
                }
            ],
        ),
    )
    res_colon = check_stage_gate(settings, fake_colon, SHA)
    assert res_colon.passed is False
    assert any("tests/sub/test_auth.py" in f for f in res_colon.failures)

    # 3. Whole-file entry covers changed test file and notes run id.
    fake_whole = FakeRunner(
        http_responses=prod_http,
        command_handler=make_handler(
            "api/auth.py\ntests/sub/test_auth.py\n",
            [
                {
                    "id": "run-whole-1",
                    "commit": SHA,
                    "kind": "python",
                    "full": False,
                    "tests": ["tests/sub/test_auth.py"],
                    "status": "finished",
                    "result": "passed",
                }
            ],
        ),
    )
    res_whole = check_stage_gate(settings, fake_whole, SHA)
    assert res_whole.passed is True
    assert any("run-whole-1" in note for note in res_whole.notes)

    # 4. Non-test Python file changed, no test file changed -> still needs at least 1 passed run.
    fake_no_runs = FakeRunner(
        http_responses=prod_http,
        command_handler=make_handler("api/auth.py\n", []),
    )
    res_no_runs = check_stage_gate(settings, fake_no_runs, SHA)
    assert res_no_runs.passed is False

    # 5. Missing merge-base refuses and says full GitHub run must be green instead.
    fake_no_mb = FakeRunner(
        http_responses={},
        command_handler=lambda argv, _cwd, _t: CommandResult(
            argv=argv, returncode=0, stdout=checks_no_py
        ),
    )
    res_no_mb = check_stage_gate(settings, fake_no_mb, SHA)
    assert res_no_mb.passed is False
    assert any("full GitHub run" in f for f in res_no_mb.failures)


def test_gate_unreadable_queue_warns_and_pending_app_accepts_full_queue_run(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    checks_pending_app = _gh_checks_json(
        ("Production Image Smoke Test", "completed", "success"),
        ("Lint", "completed", "success"),
        ("Mobile Tests", "in_progress", None),
        ("Unit, Concurrency & Telemetry Tests", "completed", "success"),
    )

    # Unreadable queue -> treated as no runs, warning recorded, pending check refuses.
    fake_ssh_err = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=checks_pending_app)
            if argv[0] == "gh"
            else CommandResult(argv=argv, returncode=255, stderr="Connection refused")
        )
    )
    res_err = check_stage_gate(settings, fake_ssh_err, SHA)
    assert res_err.passed is False
    assert any("server test queue" in w for w in res_err.warnings)
    assert any("wait and try again" in f for f in res_err.failures)

    # Passed full app run satisfies pending GitHub app check.
    queue_app_ok = json.dumps(
        {
            "runs": [
                {
                    "id": "run-app-42",
                    "commit": SHA,
                    "kind": "app",
                    "full": True,
                    "tests": [],
                    "status": "finished",
                    "result": "passed",
                }
            ]
        }
    )
    fake_app_ok = FakeRunner(
        command_handler=lambda argv, _cwd, _t: (
            CommandResult(argv=argv, returncode=0, stdout=checks_pending_app)
            if argv[0] == "gh"
            else CommandResult(argv=argv, returncode=0, stdout=queue_app_ok)
        )
    )
    res_ok = check_stage_gate(settings, fake_app_ok, SHA)
    assert res_ok.passed is True
    assert any("run-app-42" in n for n in res_ok.notes)
