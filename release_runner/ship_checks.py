"""Production release gate checks and release summary formatting."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from release_runner.checklist import (
    _collect_ticket_numbers_from_git,
    _lookup_issues,
    has_arabic,
)
from release_runner.checkouts import (
    CheckoutError,
    inspect_checkout,
    is_ancestor,
    unique_checkout_paths,
)
from release_runner.commits import GIT_TIMEOUT_SECONDS, CommitError, resolve_commit
from release_runner.config import Settings
from release_runner.deploy_client import DeployJobError, install_deploy_scripts, list_jobs
from release_runner.runner import Runner, run_git
from release_runner.stage_checks import (
    evaluate_check_state,
    fetch_check_runs,
    find_identical_app_ancestor,
)
from release_runner.stage_state import log_file_path
from release_runner.status import commits_match, fetch_commit

MASTER_FETCH_REFSPEC = "+refs/heads/master:refs/remotes/origin/master"
MAX_PACKAGE_CHANGES_SHOWN = 30
_REQ_PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)(?:\[[^\]]*\])?==([^\s\\;]+)$")

SCHEMA_RECOVERY_STEPS = (
    "Recovery steps if a schema-raising release fails:",
    "  - Production stays on the new version (do not roll back the schema).",
    "  - Fix forward with a new release.",
    "  - Player data is never touched by release-runner.",
)


@dataclass(frozen=True)
class PackageDiff:
    """Comparison of pinned packages in ``requirements-lock.txt``."""

    entries: tuple[str, ...] = ()
    note: str | None = None


@dataclass(frozen=True)
class StagingMatch:
    """Newest matching ``staged`` event from ``staging-log.jsonl`` and its review."""

    commit: str
    staged_at: str | None
    review_answer: str | None  # "ok", "problem", or None
    review_note: str | None = None


@dataclass(frozen=True)
class ReleaseReport:
    """Combined result of all production gate checks and summary data."""

    commit: str
    prod_server_commit: str | None
    prod_web_commit: str | None
    tickets: tuple[tuple[int, str], ...] = ()
    ticket_warnings: tuple[str, ...] = ()
    package_diff: PackageDiff = PackageDiff()
    old_schema: int | None = None
    new_schema: int | None = None
    staging_match: StagingMatch | None = None
    known_job_ids: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def ticket_ids(self) -> tuple[str, ...]:
        return tuple(f"#{num}" for num, _title in self.tickets)


def kept_web_build_dir(web_path: Path, pages_branch: str, commit: str) -> Path:
    """Return the path where a kept web build lives for ``pages_branch`` and ``commit``."""
    return web_path / "mobile" / "build" / "releases" / pages_branch / commit / "app"


def is_non_prod_path(path: str) -> bool:
    """Return True when ``path`` never reaches production."""
    normalized = path.replace("\\", "/")
    return (
        normalized.startswith("docs/")
        or normalized.startswith("tests/")
        or normalized.startswith(".github/")
        or normalized.startswith(".claude/")
        or normalized.lower().endswith(".md")
    )


def fetch_origin_master(runner: Runner, repo_path: Path) -> str | None:
    """Fetch ``origin/master`` into ``repo_path``. Return an error detail or ``None``."""
    res = run_git(
        runner,
        ["fetch", "--quiet", "origin", MASTER_FETCH_REFSPEC],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        return res.stderr.strip() or f"git fetch exited with code {res.returncode}"
    return None


def is_on_origin_master(runner: Runner, repo_path: Path, sha: str) -> bool:
    """Return True when ``sha`` is an ancestor of (or equal to) ``origin/master``."""
    return is_ancestor(runner, repo_path, sha, "origin/master")


def resolve_live_commit_40(
    runner: Runner,
    repo_path: Path,
    raw_commit: str | None,
) -> str | None:
    """Resolve a live short or full commit string to a 40-char commit hash."""
    if not raw_commit:
        return None
    try:
        return resolve_commit(runner, repo_path, raw_commit, timeout=GIT_TIMEOUT_SECONDS)
    except CommitError:
        return None


def parse_requirements_lock(text: str) -> dict[str, str]:
    """Parse ``name==version`` pins from ``requirements-lock.txt``."""
    packages: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line.endswith("\\"):
            line = line[:-1].strip()
        if not line or line.startswith("-"):
            continue
        req_part = line.split(";", 1)[0].strip()
        if not req_part:
            continue
        match = _REQ_PIN_RE.fullmatch(req_part)
        if not match:
            continue
        name = match.group(1).lower()
        version = match.group(2)
        packages[name] = version
    return packages


def _git_show_file(runner: Runner, repo_path: Path, sha: str, rel_path: str) -> str | None:
    res = run_git(
        runner,
        ["show", f"{sha}:{rel_path}"],
        cwd=repo_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        return None
    return res.stdout


def compare_requirements_lock(
    runner: Runner,
    repo_path: Path,
    old_sha: str,
    new_sha: str,
) -> PackageDiff:
    """Compare ``requirements-lock.txt`` at ``old_sha`` and ``new_sha``."""
    old_text = _git_show_file(runner, repo_path, old_sha, "requirements-lock.txt")
    new_text = _git_show_file(runner, repo_path, new_sha, "requirements-lock.txt")
    if old_text is None and new_text is None:
        return PackageDiff(note="requirements-lock.txt is missing at both commits.")
    if old_text is None:
        return PackageDiff(note=f"requirements-lock.txt is missing at {old_sha[:8]}.")
    if new_text is None:
        return PackageDiff(note=f"requirements-lock.txt is missing at {new_sha[:8]}.")

    old_pkgs = parse_requirements_lock(old_text)
    new_pkgs = parse_requirements_lock(new_text)
    changes: list[str] = []
    for name in sorted(set(old_pkgs) | set(new_pkgs)):
        old_ver = old_pkgs.get(name)
        new_ver = new_pkgs.get(name)
        if old_ver is None and new_ver is not None:
            changes.append(f"added {name} {new_ver}")
        elif new_ver is None and old_ver is not None:
            changes.append(f"removed {name} {old_ver}")
        elif old_ver != new_ver:
            changes.append(f"{name} {old_ver} -> {new_ver}")
    return PackageDiff(entries=tuple(changes))


def parse_ledger_schema_version(source: str) -> int | None:
    """Extract the integer assigned to ``CURRENT_LEDGER_SCHEMA_VERSION`` via ``ast``."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Name)
                    and target.id == "CURRENT_LEDGER_SCHEMA_VERSION"
                    and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, int)
                    and not isinstance(node.value.value, bool)
                ):
                    return node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and node.target.id == "CURRENT_LEDGER_SCHEMA_VERSION"
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, int)
            and not isinstance(node.value.value, bool)
        ):
            return node.value.value
    return None


def read_ledger_schema_version(
    runner: Runner,
    repo_path: Path,
    sha: str,
) -> tuple[int | None, str | None]:
    """Read ``CURRENT_LEDGER_SCHEMA_VERSION`` from ``database/migration_manager.py``."""
    source = _git_show_file(runner, repo_path, sha, "database/migration_manager.py")
    if source is None:
        return None, f"could not read database/migration_manager.py at {sha[:8]}"
    version = parse_ledger_schema_version(source)
    if version is None:
        return (
            None,
            f"could not find integer CURRENT_LEDGER_SCHEMA_VERSION at {sha[:8]}",
        )
    return version, None


def _read_staging_log(state_dir: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    path = log_file_path(state_dir)
    if not path.exists():
        return [], None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return None, f"could not read {path}: {exc}"

    events: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(lines, start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError as exc:
            return None, f"malformed JSON on line {line_no} of {path}: {exc}"
        if not isinstance(payload, dict):
            return None, f"line {line_no} of {path} must be a JSON object"
        event_name = payload.get("event")
        commit_val = payload.get("commit")
        if not isinstance(event_name, str) or not event_name.strip():
            return None, f"line {line_no} of {path} is missing a valid 'event'"
        if not isinstance(commit_val, str) or not commit_val.strip():
            return None, f"line {line_no} of {path} is missing a valid 'commit'"
        events.append(payload)
    return events, None


def _check_staging_history(
    settings: Settings,
    runner: Runner,
    sha: str,
) -> tuple[StagingMatch | None, str | None]:
    """Check gate rule 4 against ``staging-log.jsonl``."""
    events, read_err = _read_staging_log(settings.stage_state_dir)
    if events is None:
        return None, f"Staging ran the same code: {read_err}."

    matched_idx: int | None = None
    matched_event: dict[str, Any] | None = None

    for idx, ev in enumerate(events):
        if ev.get("event") != "staged":
            continue
        ev_commit = str(ev["commit"]).strip().lower()
        ev_server = ev.get("server_commit")
        ev_web = ev.get("web_commit")
        if (
            not isinstance(ev_server, str)
            or not isinstance(ev_web, str)
            or commits_match(ev_server.strip(), ev_commit) is not True
            or commits_match(ev_web.strip(), ev_commit) is not True
        ):
            continue

        if ev_commit == sha.lower():
            matched_idx = idx
            matched_event = ev
            continue

        diff_res = run_git(
            runner,
            ["diff", "--no-renames", "--name-only", ev_commit, sha],
            cwd=settings.mayos_path,
            timeout=GIT_TIMEOUT_SECONDS,
        )
        if not diff_res.ok:
            continue
        changed = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
        if all(is_non_prod_path(p) for p in changed):
            matched_idx = idx
            matched_event = ev

    if matched_event is None or matched_idx is None:
        return (
            None,
            f"Staging ran the same code: no matching staged run for {sha[:8]} "
            "was found in staging-log.jsonl.",
        )

    staged_commit = str(matched_event["commit"]).strip().lower()
    staged_at = (
        str(matched_event["time"]).strip()
        if isinstance(matched_event.get("time"), str)
        else None
    )

    review_answer: str | None = None
    review_note: str | None = None
    for ev in events[matched_idx + 1 :]:
        if ev.get("event") != "reviewed":
            continue
        if str(ev["commit"]).strip().lower() != staged_commit:
            continue
        ans = ev.get("answer")
        if isinstance(ans, str):
            review_answer = ans.strip()
            raw_note = ev.get("note")
            review_note = (
                raw_note.strip()
                if isinstance(raw_note, str) and raw_note.strip()
                else None
            )

    match = StagingMatch(
        commit=staged_commit,
        staged_at=staged_at,
        review_answer=review_answer,
        review_note=review_note,
    )
    if review_answer == "problem":
        note_text = f": {review_note}" if review_note else ""
        return (
            match,
            f"Staging ran the same code: staged commit {staged_commit[:8]} was reviewed as "
            f"'problem'{note_text}.",
        )
    return match, None


def _check_github_full_run(
    settings: Settings,
    runner: Runner,
    sha: str,
) -> tuple[list[str], list[str]]:
    """Check gate rule 3 (GitHub checks only; server queue runs never count)."""
    check_runs, gh_error = fetch_check_runs(runner, settings, sha)
    if check_runs is None:
        return [f"Full GitHub run: could not read GitHub checks for {sha[:8]}: {gh_error}."], []

    failures: list[str] = []
    notes: list[str] = []

    required = (
        ("Full Python tests", settings.check_full_python),
        ("Image test", settings.check_image),
        ("Lint", settings.check_lint),
    )
    for label, check_name in required:
        state = evaluate_check_state(check_runs, check_name)
        if state == "green":
            continue
        if state == "pending":
            failures.append(
                f"Full GitHub run: {label} ({check_name}) is still running; wait and try again."
            )
        elif state == "red":
            failures.append(f"Full GitHub run: {label} ({check_name}) failed on GitHub.")
        else:
            failures.append(f"Full GitHub run: {label} ({check_name}) has not run on {sha[:8]}.")

    app_state = evaluate_check_state(check_runs, settings.check_app)
    if app_state == "green":
        pass
    elif app_state == "pending":
        failures.append(
            f"Full GitHub run: App tests ({settings.check_app}) are still running; "
            "wait and try again."
        )
    elif app_state == "red":
        failures.append(f"Full GitHub run: App tests ({settings.check_app}) failed on GitHub.")
    else:  # missing
        anc_outcome, anc_sha, anc_err = find_identical_app_ancestor(settings, runner, sha)
        if anc_outcome == "green" and anc_sha is not None:
            notes.append(
                f"App tests ({settings.check_app}): green on identical-app ancestor {anc_sha[:8]}."
            )
        elif anc_outcome == "red" and anc_sha is not None:
            failures.append(
                f"Full GitHub run: App tests ({settings.check_app}) failed on "
                f"identical-app ancestor {anc_sha[:8]}."
            )
        elif anc_outcome == "unreadable" and anc_sha is not None:
            failures.append(
                f"Full GitHub run: could not read GitHub checks for identical-app ancestor "
                f"{anc_sha[:8]}: {anc_err}."
            )
        else:
            failures.append(
                f"Full GitHub run: App tests ({settings.check_app}) have not passed on {sha[:8]} "
                "or on an identical-app ancestor."
            )

    return failures, notes


def evaluate_production_gate(
    settings: Settings,
    runner: Runner,
    sha: str,
    *,
    ship_web_path: Path,
) -> ReleaseReport:
    """Run all six production gate rules and build the release summary report."""
    failures: list[str] = []
    notes: list[str] = []

    # Rule 1: On master
    fetch_err = fetch_origin_master(runner, settings.mayos_path)
    if fetch_err is not None:
        failures.append(f"On master: could not fetch origin/master ({fetch_err}).")
    elif not is_on_origin_master(runner, settings.mayos_path, sha):
        failures.append(f"On master: commit {sha[:8]} is not on origin/master.")

    # Rule 2: Newer than production
    raw_prod_server = fetch_commit(runner, f"{settings.prod_api_url}/readyz")
    raw_prod_web = fetch_commit(runner, f"{settings.prod_web_url}/app/build.json")

    prod_server_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_prod_server)
    prod_web_40 = resolve_live_commit_40(runner, settings.mayos_path, raw_prod_web)

    if prod_server_40 is None:
        failures.append(
            "Newer than production: could not read or resolve production's server commit "
            f"from {settings.prod_api_url}/readyz."
        )
    if prod_web_40 is None:
        failures.append(
            "Newer than production: could not read or resolve production's web commit "
            f"from {settings.prod_web_url}/app/build.json."
        )
    if prod_server_40 is not None:
        if prod_server_40 == sha.lower():
            failures.append(
                f"Newer than production: commit {sha[:8]} is already released on production."
            )
        elif not is_ancestor(runner, settings.mayos_path, prod_server_40, sha):
            failures.append(
                f"Newer than production: production server commit {prod_server_40[:8]} "
                f"is not an ancestor of {sha[:8]}."
            )

    # Rule 3: Full GitHub run
    gh_failures, gh_notes = _check_github_full_run(settings, runner, sha)
    failures.extend(gh_failures)
    notes.extend(gh_notes)

    # Rule 4: Staging ran the same code
    staging_match, staging_failure = _check_staging_history(settings, runner, sha)
    if staging_failure is not None:
        failures.append(staging_failure)

    # Rule 5: Web can go back
    if prod_web_40 is not None:
        kept_dir = kept_web_build_dir(ship_web_path, "main", prod_web_40)
        if not kept_dir.is_dir():
            failures.append(
                f"Web can go back: kept web build for production web {prod_web_40[:8]} is missing "
                f"at {kept_dir}. To add it, check out {prod_web_40} in {ship_web_path} and build "
                "or copy its built app/ folder into that path."
            )

    # Rule 6: Clean checkouts and no running release job
    for path in unique_checkout_paths(settings.mayos_path, ship_web_path):
        try:
            inspect_checkout(runner, path)
        except CheckoutError as exc:
            failures.append(f"Clean checkouts: {exc}")

    known_job_ids: tuple[str, ...] = ()
    try:
        install_deploy_scripts(settings, runner)
        jobs = list_jobs(settings, runner)
    except DeployJobError as exc:
        failures.append(f"No running release job: could not check server jobs ({exc}).")
    else:
        known_job_ids = tuple(
            str(job["id"]) for job in jobs if isinstance(job.get("id"), str)
        )
        running = [job for job in jobs if job.get("status") != "finished"]
        if running:
            ids = ", ".join(str(job.get("id") or "unknown") for job in running)
            failures.append(
                f"No running release job: release job(s) still running on the server ({ids})."
            )

    # Summary parts: tickets, packages, ledger schema
    tickets: list[tuple[int, str]] = []
    ticket_warnings: list[str] = []
    package_diff = PackageDiff()

    if prod_server_40 is not None and prod_server_40 != sha.lower():
        ticket_nums, truncated = _collect_ticket_numbers_from_git(
            runner, settings, prod_server_40, sha
        )
        if truncated:
            ticket_warnings.append("More than 40 ticket numbers found; list truncated to 40.")
        if ticket_nums:
            tickets, unreadable = _lookup_issues(runner, settings, ticket_nums)
            if unreadable:
                nums_text = ", ".join(f"#{n}" for n in unreadable)
                ticket_warnings.append(f"Could not read GitHub issue(s): {nums_text}.")
        package_diff = compare_requirements_lock(runner, settings.mayos_path, prod_server_40, sha)

    old_schema: int | None = None
    if prod_server_40 is not None:
        old_schema, old_schema_err = read_ledger_schema_version(
            runner, settings.mayos_path, prod_server_40
        )
        if old_schema_err is not None:
            failures.append(f"Ledger schema: {old_schema_err}.")

    new_schema, new_schema_err = read_ledger_schema_version(runner, settings.mayos_path, sha)
    if new_schema_err is not None:
        failures.append(f"Ledger schema: {new_schema_err}.")

    return ReleaseReport(
        commit=sha,
        prod_server_commit=prod_server_40,
        prod_web_commit=prod_web_40,
        tickets=tuple(tickets),
        ticket_warnings=tuple(ticket_warnings),
        package_diff=package_diff,
        old_schema=old_schema,
        new_schema=new_schema,
        staging_match=staging_match,
        known_job_ids=known_job_ids,
        notes=tuple(notes),
        failures=tuple(failures),
    )


def format_release_summary(
    report: ReleaseReport,
    *,
    include_approval_hint: bool = True,
) -> str:
    """Format the plain-English release summary (and any gate failures)."""
    lines: list[str] = [
        f"Release summary for {report.commit}:",
        f"  Production server now: {report.prod_server_commit or 'unknown'}",
        f"  Production web now:    {report.prod_web_commit or 'unknown'}",
        f"  New version:           {report.commit}",
    ]

    # Tickets
    if report.tickets:
        lines.append("Tickets:")
        for num, title in report.tickets:
            if has_arabic(title):
                lines.append(f"  - #{num}:")
                lines.append(f"    {title}")
            else:
                lines.append(f"  - #{num}: {title}")
    elif report.prod_server_commit is not None:
        lines.append("Tickets: none found")
    for warning in report.ticket_warnings:
        lines.append(f"  Warning: {warning}")

    # Changed packages
    if report.package_diff.note is not None:
        lines.append(f"Changed packages: {report.package_diff.note}")
    elif report.package_diff.entries:
        lines.append("Changed packages:")
        shown = report.package_diff.entries[:MAX_PACKAGE_CHANGES_SHOWN]
        for entry in shown:
            lines.append(f"  - {entry}")
        remaining = len(report.package_diff.entries) - len(shown)
        if remaining > 0:
            lines.append(f"  and {remaining} more")
    elif report.prod_server_commit is not None:
        lines.append("Changed packages: none")

    # Ledger schema
    old_s = str(report.old_schema) if report.old_schema is not None else "unknown"
    new_s = str(report.new_schema) if report.new_schema is not None else "unknown"
    lines.append(f"Ledger schema: {old_s} -> {new_s}")
    if report.old_schema is not None and report.new_schema is not None:
        if report.new_schema > report.old_schema:
            lines.append(
                f"This release raises the ledger schema from {report.old_schema} "
                f"to {report.new_schema}. Automatic rollback will NOT be possible."
            )
            lines.extend(SCHEMA_RECOVERY_STEPS)
        else:
            lines.append("Automatic rollback is possible.")

    # Staging
    if report.staging_match is not None:
        staged_when = report.staging_match.staged_at or "unknown time"
        if report.staging_match.review_answer is None:
            review_text = "not reviewed"
        elif report.staging_match.review_note:
            review_text = (
                f"{report.staging_match.review_answer} ({report.staging_match.review_note})"
            )
        else:
            review_text = report.staging_match.review_answer
        lines.append(
            f"Staging: {report.staging_match.commit[:8]} staged at {staged_when}, "
            f"review: {review_text}"
        )
    else:
        lines.append("Staging: no matching staged run")

    for note in report.notes:
        lines.append(f"Note: {note}")

    if report.failures:
        lines.append("Gate checks failed:")
        for item in report.failures:
            lines.append(f"  - {item}")
    elif include_approval_hint:
        lines.append(
            f'To release, run: release-runner ship {report.commit} --approved "your approval note"'
        )

    return "\n".join(lines)
