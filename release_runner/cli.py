"""Command-line entry point for release-runner."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from release_runner import __version__
from release_runner.config import ConfigError, Settings, load_settings
from release_runner.runner import Runner, SubprocessRunner
from release_runner.ship import (
    ShipError,
    plan_rollback_steps,
    plan_ship_approved_steps,
    plan_ship_preview_steps,
    plan_ship_rehearse_steps,
    plan_ship_resume_steps,
    rollback_command,
    ship_approved,
    ship_preview,
    ship_rehearse,
    ship_resume,
)
from release_runner.stage import (
    StageError,
    drop_from_queue,
    plan_stage_commit_steps,
    plan_stage_drop_steps,
    plan_stage_reviewed_steps,
    record_review,
    stage_commit,
)
from release_runner.status import collect_status, plan_status_steps
from release_runner.test_queue import (
    Clock,
    TestQueueError,
    list_runs,
    plan_test_list_steps,
    plan_test_resume_steps,
    plan_test_run_steps,
    plan_test_show_steps,
    plan_test_stop_steps,
    plan_test_watch_steps,
    resume_queue,
    run_test_command,
    show_run,
    stop_run,
    watch_run,
)


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level argument parser."""
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--config",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to config.toml (overrides RELEASE_RUNNER_CONFIG and default path).",
    )
    shared.add_argument(
        "--dry-run",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print the steps that would run without running anything that changes state.",
    )

    parser = argparse.ArgumentParser(
        prog="release-runner",
        description="Drive MAYOS release scripts from one small command-line tool.",
        parents=[shared],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    status_parser = subparsers.add_parser(
        "status",
        parents=[shared],
        help="Show production, staging, test lock, server disk space, and last release.",
    )
    status_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print output as JSON.",
    )

    test_parser = subparsers.add_parser(
        "test",
        parents=[shared],
        help="Run and monitor remote Docker test runs on the server.",
    )
    test_sub = test_parser.add_subparsers(dest="test_command", required=True)

    run_parser = test_sub.add_parser(
        "run",
        parents=[shared],
        help="Upload a commit and enqueue a remote test run.",
    )
    run_parser.add_argument("commit", help="Git commit hash (7 to 40 hex characters).")
    run_parser.add_argument(
        "files",
        nargs="*",
        help="Test file paths (tests/... for Python, mobile/test/... for app).",
    )
    run_parser.add_argument("--label", required=True, help="Short run label.")
    run_parser.add_argument(
        "--owner",
        default=None,
        help="Owner name (defaults to RELEASE_RUNNER_OWNER).",
    )
    run_parser.add_argument(
        "--full",
        choices=("python", "app"),
        default=None,
        help="Run the full Python or app test suite.",
    )
    run_parser.add_argument(
        "--wait",
        action="store_true",
        help="Watch the run until it finishes.",
    )

    list_parser = test_sub.add_parser(
        "list",
        parents=[shared],
        help="List remote test runs.",
    )
    list_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print output as JSON.",
    )

    show_parser = test_sub.add_parser(
        "show",
        parents=[shared],
        help="Show details and failures for one remote test run.",
    )
    show_parser.add_argument("id", help="Run id.")
    show_parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print output as JSON.",
    )

    watch_parser = test_sub.add_parser(
        "watch",
        parents=[shared],
        help="Watch a remote test run until it finishes.",
    )
    watch_parser.add_argument("id", help="Run id.")

    stop_parser = test_sub.add_parser(
        "stop",
        parents=[shared],
        help="Stop a waiting or running remote test run.",
    )
    stop_parser.add_argument("id", help="Run id.")
    stop_parser.add_argument(
        "--owner",
        default=None,
        help="Owner name (defaults to RELEASE_RUNNER_OWNER).",
    )

    test_sub.add_parser(
        "resume",
        parents=[shared],
        help="Start the remote queue worker if unfinished runs exist.",
    )

    stage_parser = subparsers.add_parser(
        "stage",
        parents=[shared],
        help="Deploy a green commit to MAYOS staging, or record a staging review.",
    )
    stage_parser.add_argument(
        "commit",
        nargs="?",
        default=None,
        help="Git commit hash (7 to 40 hex characters) to deploy to staging.",
    )
    stage_parser.add_argument(
        "--label",
        default=None,
        help="Short label for the staging run and checklist (defaults to first 8 chars of commit).",
    )
    stage_parser.add_argument(
        "--tickets",
        default=None,
        help="Comma-separated ticket numbers for the staging checklist (e.g. 12,34).",
    )
    stage_parser.add_argument(
        "--reviewed",
        choices=("ok", "problem"),
        default=None,
        help="Record the owner's review result for the current staging version.",
    )
    stage_parser.add_argument(
        "--note",
        default=None,
        help="Optional review note (only valid with --reviewed).",
    )
    stage_parser.add_argument(
        "--drop",
        default=None,
        metavar="COMMIT",
        help="Remove a queued commit from the staging queue (7+ hex prefix).",
    )

    stage_parser.add_argument(
        "--skip-logic-check",
        default=None,
        metavar="TEXT",
        dest="logic_override",
        help="Owner's own words for continuing although the logic check has not passed (recorded).",
    )

    ship_parser = subparsers.add_parser(
        "ship",
        parents=[shared],
        help="Check, approve, rehearse, or resume a production release.",
    )
    ship_parser.add_argument(
        "commit",
        nargs="?",
        default=None,
        help="Git commit hash (7 to 40 hex characters) to check or release.",
    )
    ship_parser.add_argument(
        "--approved",
        default=None,
        metavar="TEXT",
        help="Owner's approval text to release the previewed commit to production.",
    )
    ship_parser.add_argument(
        "--resume",
        action="store_true",
        help="Continue an interrupted release, rollback, or rehearsal.",
    )
    ship_parser.add_argument(
        "--rehearse",
        action="store_true",
        help="Run the release flow against staging instead of production.",
    )
    ship_parser.add_argument(
        "--fail",
        choices=("web", "health"),
        default=None,
        dest="fail_mode",
        help="Inject a deliberate failure during --rehearse (web or health).",
    )

    ship_parser.add_argument(
        "--skip-logic-check",
        default=None,
        metavar="TEXT",
        dest="logic_override",
        help="Owner's own words for continuing although the logic check has not passed (recorded).",
    )

    rollback_parser = subparsers.add_parser(
        "rollback",
        parents=[shared],
        help="Preview or execute a production rollback.",
    )
    rollback_parser.add_argument(
        "--reason",
        default=None,
        metavar="TEXT",
        help="Reason for rolling back production (omit to preview only).",
    )
    rollback_parser.add_argument(
        "--server",
        default=None,
        metavar="COMMIT",
        dest="server_commit",
        help="Explicit server commit to roll back to (must be paired with --web).",
    )
    rollback_parser.add_argument(
        "--web",
        default=None,
        metavar="COMMIT",
        dest="web_commit",
        help="Explicit web commit to roll back to (must be paired with --server).",
    )

    return parser


def _print_dry_run(command_label: str, steps: list[str], *, as_json: bool = False) -> int:
    if as_json:
        print(json.dumps({"dry_run": True, "command": command_label, "steps": steps}, indent=2))
    else:
        print(f"Dry run: release-runner {command_label} would run:")
        for index, step in enumerate(steps, start=1):
            print(f"  {index}. {step}")
    return 0


def _handle_status(
    args: argparse.Namespace,
    runner: Runner,
    env: Mapping[str, str] | None,
) -> int:
    settings = load_settings(path=getattr(args, "config", None), env=env)
    dry_run = bool(getattr(args, "dry_run", False))

    if dry_run:
        steps = plan_status_steps(settings)
        return _print_dry_run("status", steps, as_json=bool(args.as_json))

    report = collect_status(settings, runner)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_plain())
    return 0


def _handle_test(
    args: argparse.Namespace,
    runner: Runner,
    settings: Settings,
    env: Mapping[str, str] | None,
    clock: Clock | None,
) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    subcmd = args.test_command

    if subcmd == "run":
        if dry_run:
            steps = plan_test_run_steps(
                settings,
                commit=args.commit,
                files=args.files,
                label=args.label,
                owner=args.owner,
                full=args.full,
                wait=bool(args.wait),
                env=env,
            )
            return _print_dry_run("test run", steps)
        return run_test_command(
            settings,
            runner,
            commit=args.commit,
            files=args.files,
            label=args.label,
            owner=args.owner,
            full=args.full,
            wait=bool(args.wait),
            env=env,
            clock=clock,
        )

    if subcmd == "list":
        if dry_run:
            return _print_dry_run(
                "test list", plan_test_list_steps(settings), as_json=bool(args.as_json)
            )
        return list_runs(settings, runner, as_json=bool(args.as_json))

    if subcmd == "show":
        if dry_run:
            return _print_dry_run(
                "test show",
                plan_test_show_steps(settings, args.id),
                as_json=bool(args.as_json),
            )
        return show_run(settings, runner, args.id, as_json=bool(args.as_json))

    if subcmd == "watch":
        if dry_run:
            return _print_dry_run("test watch", plan_test_watch_steps(settings, args.id))
        return watch_run(settings, runner, args.id, clock=clock)

    if subcmd == "stop":
        if dry_run:
            return _print_dry_run(
                "test stop",
                plan_test_stop_steps(settings, args.id, owner=args.owner, env=env),
            )
        return stop_run(settings, runner, args.id, owner=args.owner, env=env)

    if subcmd == "resume":
        if dry_run:
            return _print_dry_run("test resume", plan_test_resume_steps(settings))
        return resume_queue(settings, runner)

    raise TestQueueError(f"Unknown test subcommand: {subcmd}")


def _handle_stage(
    args: argparse.Namespace,
    runner: Runner,
    settings: Settings,
    clock: Clock | None,
) -> int:
    modes = sum(1 for item in (args.commit, args.reviewed, args.drop) if item is not None)
    if modes != 1:
        raise StageError(
            "Provide exactly one of <commit>, --reviewed ok|problem, or --drop <commit>."
        )
    if args.note is not None and args.reviewed is None:
        raise StageError("--note is only valid with --reviewed.")
    if (args.label is not None or args.tickets is not None) and args.commit is None:
        raise StageError("--label and --tickets are only valid when staging a <commit>.")
    if args.logic_override is not None and args.commit is None:
        raise StageError("--skip-logic-check is only valid when staging a <commit>.")

    dry_run = bool(getattr(args, "dry_run", False))

    if args.reviewed is not None:
        if dry_run:
            steps = plan_stage_reviewed_steps(settings, answer=args.reviewed, note=args.note)
            return _print_dry_run("stage --reviewed", steps)
        return record_review(settings, answer=args.reviewed, note=args.note)

    if args.drop is not None:
        if dry_run:
            steps = plan_stage_drop_steps(settings, commit_prefix=args.drop)
            return _print_dry_run("stage --drop", steps)
        return drop_from_queue(settings, commit_prefix=args.drop)

    if dry_run:
        steps = plan_stage_commit_steps(
            settings,
            commit=args.commit,
            label=args.label,
            tickets=args.tickets,
        )
        return _print_dry_run("stage", steps)
    return stage_commit(
        settings,
        runner,
        commit=args.commit,
        label=args.label,
        tickets=args.tickets,
        logic_override=args.logic_override,
        clock=clock,
    )


def _handle_ship(
    args: argparse.Namespace,
    runner: Runner,
    settings: Settings,
    clock: Clock | None,
) -> int:
    if args.resume:
        if (
            args.commit is not None
            or args.approved is not None
            or args.rehearse
            or args.fail_mode is not None
        ):
            raise ShipError(
                "--resume cannot be combined with <commit>, --approved, --rehearse, or --fail."
            )
    else:
        if args.commit is None:
            raise ShipError("Provide <commit> or --resume.")
        if args.approved is not None and (args.rehearse or args.fail_mode is not None):
            raise ShipError("--approved cannot be combined with --rehearse or --fail.")
        if args.fail_mode is not None and not args.rehearse:
            raise ShipError("--fail is only valid with --rehearse.")
    if args.logic_override is not None and (args.resume or args.rehearse):
        raise ShipError("--skip-logic-check cannot be combined with --resume or --rehearse.")

    dry_run = bool(getattr(args, "dry_run", False))

    if args.resume:
        if dry_run:
            return _print_dry_run("ship --resume", plan_ship_resume_steps(settings))
        return ship_resume(settings, runner, clock=clock)

    if args.rehearse:
        if dry_run:
            steps = plan_ship_rehearse_steps(
                settings, commit=args.commit, fail_mode=args.fail_mode
            )
            return _print_dry_run("ship --rehearse", steps)
        return ship_rehearse(
            settings,
            runner,
            commit=args.commit,
            fail_mode=args.fail_mode,
            clock=clock,
        )

    if args.approved is not None:
        if dry_run:
            steps = plan_ship_approved_steps(
                settings, commit=args.commit, approval_text=args.approved
            )
            return _print_dry_run("ship --approved", steps)
        return ship_approved(
            settings,
            runner,
            commit=args.commit,
            approval_text=args.approved,
            logic_override=args.logic_override,
            clock=clock,
        )

    if dry_run:
        return _print_dry_run("ship", plan_ship_preview_steps(settings, commit=args.commit))
    return ship_preview(
        settings, runner, commit=args.commit, logic_override=args.logic_override
    )


def _handle_rollback(
    args: argparse.Namespace,
    runner: Runner,
    settings: Settings,
    clock: Clock | None,
) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    if dry_run:
        steps = plan_rollback_steps(
            settings,
            reason=args.reason,
            server_commit=args.server_commit,
            web_commit=args.web_commit,
        )
        return _print_dry_run("rollback", steps)
    return rollback_command(
        settings,
        runner,
        reason=args.reason,
        server_commit=args.server_commit,
        web_commit=args.web_commit,
        clock=clock,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    env: Mapping[str, str] | None = None,
    clock: Clock | None = None,
) -> int:
    """Run the CLI and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    active_runner: Runner = SubprocessRunner() if runner is None else runner

    try:
        if args.command == "status":
            return _handle_status(args, active_runner, env)
        if args.command == "test":
            settings = load_settings(path=getattr(args, "config", None), env=env)
            return _handle_test(args, active_runner, settings, env, clock)
        if args.command == "stage":
            settings = load_settings(path=getattr(args, "config", None), env=env)
            return _handle_stage(args, active_runner, settings, clock)
        if args.command == "ship":
            settings = load_settings(path=getattr(args, "config", None), env=env)
            return _handle_ship(args, active_runner, settings, clock)
        if args.command == "rollback":
            settings = load_settings(path=getattr(args, "config", None), env=env)
            return _handle_rollback(args, active_runner, settings, clock)
        parser.error(f"Unknown command: {args.command}")
    except (ConfigError, TestQueueError, StageError, ShipError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
