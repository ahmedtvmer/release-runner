"""Command-line entry point for release-runner."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from release_runner import __version__
from release_runner.config import ConfigError, load_settings
from release_runner.runner import Runner, SubprocessRunner
from release_runner.status import collect_status, plan_status_steps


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

    return parser


def _handle_status(args: argparse.Namespace, runner: Runner) -> int:
    settings = load_settings(path=getattr(args, "config", None))
    dry_run = bool(getattr(args, "dry_run", False))

    if dry_run:
        steps = plan_status_steps(settings)
        if args.as_json:
            print(json.dumps({"dry_run": True, "command": "status", "steps": steps}, indent=2))
        else:
            print("Dry run: release-runner status would run:")
            for index, step in enumerate(steps, start=1):
                print(f"  {index}. {step}")
        return 0

    report = collect_status(settings, runner)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(report.format_plain())
    return 0


def main(argv: Sequence[str] | None = None, *, runner: Runner | None = None) -> int:
    """Run the CLI and return a process exit code."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    active_runner: Runner = SubprocessRunner() if runner is None else runner

    try:
        if args.command == "status":
            return _handle_status(args, active_runner)
        parser.error(f"Unknown command: {args.command}")
    except ConfigError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
