"""Green-gate checks required before deploying a commit to MAYOS staging."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from release_runner.commits import GIT_TIMEOUT_SECONDS
from release_runner.config import Settings
from release_runner.runner import Runner, run_gh, run_git
from release_runner.status import fetch_commit
from release_runner.test_queue import TestQueueError, fetch_queue_list

GH_TIMEOUT_SECONDS = 20.0
APP_ANCESTOR_WALK_LIMIT = 30
APP_ANCESTOR_GH_LIMIT = 10


@dataclass(frozen=True)
class GateResult:
    """Outcome of all four staging gate checks."""

    passed: bool
    failures: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    merge_base: str | None = None


def evaluate_check_state(check_runs: Sequence[Mapping[str, Any]], check_name: str) -> str:
    """Return ``missing``, ``red``, ``pending``, or ``green`` for ``check_name``."""
    matching = [run for run in check_runs if run.get("name") == check_name]
    if not matching:
        return "missing"

    has_pending = False
    for run in matching:
        status = run.get("status")
        conclusion = run.get("conclusion")
        if status == "completed":
            if conclusion != "success":
                return "red"
        else:
            has_pending = True

    if has_pending:
        return "pending"
    return "green"


def fetch_check_runs(
    runner: Runner,
    settings: Settings,
    sha: str,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    endpoint = f"repos/{settings.github_repo}/commits/{sha}/check-runs?per_page=100"
    res = run_gh(
        runner,
        ["api", endpoint],
        timeout=GH_TIMEOUT_SECONDS,
        gh_command=settings.gh_command,
    )
    if not res.ok:
        detail = res.stderr.strip() or f"gh exited with code {res.returncode}"
        return None, detail
    try:
        payload = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        return None, f"invalid JSON from GitHub: {exc}"
    if not isinstance(payload, dict) or not isinstance(payload.get("check_runs"), list):
        return None, "unexpected GitHub check-runs response format"
    runs = [item for item in payload["check_runs"] if isinstance(item, dict)]
    if len(runs) != len(payload["check_runs"]):
        return None, "malformed check-run entry in GitHub response"
    return runs, None


_fetch_check_runs = fetch_check_runs


def _is_non_python_only_path(path: str) -> bool:
    return path.startswith("mobile/") or path.startswith("docs/") or path.lower().endswith(".md")


def _is_python_test_file(path: str) -> bool:
    parts = path.split("/")
    return (
        len(parts) >= 2
        and parts[0] == "tests"
        and parts[-1].startswith("test_")
        and parts[-1].endswith(".py")
    )


def _git_tree_hash(runner: Runner, settings: Settings, rev_spec: str) -> str | None:
    res = run_git(
        runner,
        ["rev-parse", rev_spec],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        return None
    value = res.stdout.strip()
    return value or None


def find_identical_app_ancestor(
    settings: Settings,
    runner: Runner,
    sha: str,
) -> tuple[str, str | None, str | None]:
    """Search recent ancestors with identical app code for ``check_app``.

    Returns ``(outcome, ancestor_sha, error_detail)`` where ``outcome`` is one of:
    ``"green"``, ``"red"``, ``"none"``, ``"unreadable"``.
    """
    mobile_hash = _git_tree_hash(runner, settings, f"{sha}:mobile")
    workflow_hash = _git_tree_hash(runner, settings, f"{sha}:.github/workflows/mobile.yml")
    if not mobile_hash or not workflow_hash:
        return "none", None, None

    rev_list_res = run_git(
        runner,
        ["rev-list", f"--max-count={APP_ANCESTOR_WALK_LIMIT}", sha],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not rev_list_res.ok:
        return "none", None, None

    checked_on_gh = 0
    for line in rev_list_res.stdout.splitlines():
        ancestor = line.strip().lower()
        if not ancestor or ancestor == sha.lower():
            continue
        anc_mobile = _git_tree_hash(runner, settings, f"{ancestor}:mobile")
        if anc_mobile != mobile_hash:
            continue
        anc_workflow = _git_tree_hash(runner, settings, f"{ancestor}:.github/workflows/mobile.yml")
        if anc_workflow != workflow_hash:
            continue

        checked_on_gh += 1
        runs, err = fetch_check_runs(runner, settings, ancestor)
        if runs is None:
            return "unreadable", ancestor, err

        state = evaluate_check_state(runs, settings.check_app)
        if state == "green":
            return "green", ancestor, None
        if state == "red":
            return "red", ancestor, None

        if checked_on_gh >= APP_ANCESTOR_GH_LIMIT:
            break

    return "none", None, None


_find_identical_app_ancestor = find_identical_app_ancestor


def _format_simple_check_failure(label: str, check_name: str, state: str) -> str:
    if state == "pending":
        return f"{label} ({check_name}) is still running; wait and try again."
    if state == "red":
        return f"{label} ({check_name}) failed on GitHub."
    return f"{label} ({check_name}) has not run on this commit."


def check_stage_gate(settings: Settings, runner: Runner, sha: str) -> GateResult:
    """Evaluate all four staging gate checks and return a complete ``GateResult``."""
    check_runs, gh_error = fetch_check_runs(runner, settings, sha)
    if check_runs is None:
        return GateResult(
            passed=False,
            failures=(f"Could not read GitHub checks for {sha[:8]}: {gh_error}.",),
        )

    failures: list[str] = []
    notes: list[str] = []
    warnings: list[str] = []
    merge_base: str | None = None

    queue_loaded = False
    queue_runs: list[dict[str, Any]] = []

    def get_queue_runs() -> list[dict[str, Any]]:
        nonlocal queue_loaded, queue_runs
        if queue_loaded:
            return queue_runs
        queue_loaded = True
        try:
            payload = fetch_queue_list(settings, runner)
        except TestQueueError as exc:
            warnings.append(
                f"Could not read the server test queue ({exc}); treating it as no runs."
            )
            queue_runs = []
            return queue_runs
        if payload is None:
            queue_runs = []
            return queue_runs
        raw_runs = payload.get("runs")
        if not isinstance(raw_runs, list):
            warnings.append(
                "Server test queue returned an unexpected format; treating it as no runs."
            )
            queue_runs = []
            return queue_runs
        queue_runs = [item for item in raw_runs if isinstance(item, dict)]
        return queue_runs

    def find_passed_full_app_run() -> str | None:
        for run in get_queue_runs():
            if (
                str(run.get("commit") or "").lower() == sha.lower()
                and run.get("kind") == "app"
                and run.get("full") is True
                and run.get("status") == "finished"
                and run.get("result") == "passed"
            ):
                return str(run.get("id") or "unknown")
        return None

    # 1. Image test
    image_state = evaluate_check_state(check_runs, settings.check_image)
    if image_state != "green":
        failures.append(
            _format_simple_check_failure("Image test", settings.check_image, image_state)
        )

    # 2. Lint
    lint_state = evaluate_check_state(check_runs, settings.check_lint)
    if lint_state != "green":
        failures.append(_format_simple_check_failure("Lint", settings.check_lint, lint_state))

    # 3. App tests
    app_state = evaluate_check_state(check_runs, settings.check_app)
    if app_state == "green":
        pass
    elif app_state == "red":
        failures.append(f"App tests ({settings.check_app}) failed on GitHub.")
    elif app_state == "pending":
        passed_app_id = find_passed_full_app_run()
        if passed_app_id is not None:
            notes.append(f"App tests: passed via server queue run {passed_app_id}.")
        else:
            failures.append(
                f"App tests ({settings.check_app}) are still running; wait and try again."
            )
    else:  # missing
        anc_outcome, anc_sha, anc_err = find_identical_app_ancestor(settings, runner, sha)
        if anc_outcome == "green" and anc_sha is not None:
            notes.append(
                f"App tests ({settings.check_app}): passed on identical-app ancestor {anc_sha[:8]}."
            )
        elif anc_outcome == "red" and anc_sha is not None:
            failures.append(
                f"App tests ({settings.check_app}) failed on identical-app ancestor {anc_sha[:8]}."
            )
        elif anc_outcome == "unreadable" and anc_sha is not None:
            failures.append(
                f"Could not read GitHub checks for identical-app ancestor {anc_sha[:8]}: "
                f"{anc_err}."
            )
        else:
            passed_app_id = find_passed_full_app_run()
            if passed_app_id is not None:
                notes.append(f"App tests: passed via server queue run {passed_app_id}.")
            else:
                failures.append(
                    f"App tests ({settings.check_app}) have not passed on this commit, "
                    "on an identical-app ancestor, or in a full server queue run."
                )

    # 4. Tests for the changed code
    python_state = evaluate_check_state(check_runs, settings.check_full_python)
    if python_state == "green":
        pass
    elif python_state == "red":
        failures.append(
            f"Python tests ({settings.check_full_python}) failed on GitHub."
        )
    else:  # missing or pending
        pending_hint = " Or wait and try again for the running GitHub check." if (
            python_state == "pending"
        ) else ""
        prod_commit = fetch_commit(runner, f"{settings.prod_api_url}/readyz")
        if prod_commit is None:
            failures.append(
                "Could not read the production server commit to find changed files; "
                f"the full GitHub run ({settings.check_full_python}) must be green instead."
                f"{pending_hint}"
            )
        else:
            mb_res = run_git(
                runner,
                ["merge-base", prod_commit, sha],
                cwd=settings.mayos_path,
                timeout=GIT_TIMEOUT_SECONDS,
            )
            if not mb_res.ok or not mb_res.stdout.strip():
                failures.append(
                    "Could not find merge-base with production; "
                    f"the full GitHub run ({settings.check_full_python}) must be green instead."
                    f"{pending_hint}"
                )
            else:
                merge_base = mb_res.stdout.strip().lower()
                diff_res = run_git(
                    runner,
                    ["diff", "--name-only", "--diff-filter=d", merge_base, sha],
                    cwd=settings.mayos_path,
                    timeout=GIT_TIMEOUT_SECONDS,
                )
                if not diff_res.ok:
                    failures.append(
                        "Could not list changed files since production; "
                        f"the full GitHub run ({settings.check_full_python}) must be green instead."
                        f"{pending_hint}"
                    )
                else:
                    changed_files = [
                        line.strip() for line in diff_res.stdout.splitlines() if line.strip()
                    ]
                    if all(_is_non_python_only_path(p) for p in changed_files):
                        notes.append(
                            "Python tests: not needed (no Python-side files changed since "
                            "production)."
                        )
                    else:
                        changed_tests = [p for p in changed_files if _is_python_test_file(p)]
                        passed_py_runs = [
                            run
                            for run in get_queue_runs()
                            if str(run.get("commit") or "").lower() == sha.lower()
                            and run.get("kind") == "python"
                            and run.get("status") == "finished"
                            and run.get("result") == "passed"
                        ]
                        full_runs = [run for run in passed_py_runs if run.get("full") is True]
                        if full_runs:
                            run_ids = [str(r.get("id") or "unknown") for r in full_runs]
                            notes.append(
                                f"Python tests: passed via full server queue run(s): "
                                f"{', '.join(run_ids)}."
                            )
                        elif not passed_py_runs:
                            if changed_tests:
                                failures.append(
                                    "Python tests: no passed server queue run for this commit; "
                                    f"uncovered test file(s): {', '.join(changed_tests)}."
                                    f"{pending_hint}"
                                )
                            else:
                                failures.append(
                                    "Python tests: at least one passed server queue run is "
                                    f"required when {settings.check_full_python} is not green."
                                    f"{pending_hint}"
                                )
                        else:
                            covered_files: dict[str, list[str]] = {}
                            for run in passed_py_runs:
                                run_id = str(run.get("id") or "unknown")
                                tests_list = run.get("tests") or []
                                if not isinstance(tests_list, list):
                                    continue
                                for entry in tests_list:
                                    if isinstance(entry, str) and "::" not in entry:
                                        covered_files.setdefault(entry, []).append(run_id)

                            uncovered = [f for f in changed_tests if f not in covered_files]
                            if uncovered:
                                failures.append(
                                    "Python tests: uncovered changed test file(s): "
                                    f"{', '.join(uncovered)}.{pending_hint}"
                                )
                            else:
                                if changed_tests:
                                    counted_ids = list(
                                        dict.fromkeys(
                                            rid
                                            for f in changed_tests
                                            for rid in covered_files[f]
                                        )
                                    )
                                else:
                                    counted_ids = [
                                        str(r.get("id") or "unknown") for r in passed_py_runs
                                    ]
                                notes.append(
                                    f"Python tests: covered by server queue run(s): "
                                    f"{', '.join(counted_ids)}."
                                )

    return GateResult(
        passed=not failures,
        failures=tuple(failures),
        notes=tuple(notes),
        warnings=tuple(warnings),
        merge_base=merge_base,
    )
