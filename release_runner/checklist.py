"""Generate the HTML staging test checklist."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from release_runner.commits import GIT_TIMEOUT_SECONDS
from release_runner.config import Settings
from release_runner.runner import Runner, run_gh, run_git
from release_runner.status import fetch_commit

GH_ISSUE_TIMEOUT_SECONDS = 15.0
MAX_AUTO_TICKETS = 40

_TICKET_REF_RE = re.compile(r"#(\d+)")
_ARABIC_RE = re.compile(
    r"[\u0600-\u06FF\u0750-\u077F\u0870-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)


@dataclass(frozen=True)
class ChecklistResult:
    """Outcome of generating (or keeping) a staging checklist HTML file."""

    path: Path | None
    existed: bool = False
    warnings: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def has_arabic(text: str) -> bool:
    """Return True when ``text`` contains any Arabic-script character."""
    return bool(_ARABIC_RE.search(text))


def parse_tickets_arg(raw: str) -> tuple[int, ...]:
    """Parse a comma-separated list of ticket numbers (digits only)."""
    parts = [part.strip() for part in raw.split(",")]
    if not parts or any(not part or not part.isdigit() for part in parts):
        raise ValueError(
            f"Invalid --tickets value {raw!r}: must be comma-separated ticket numbers (e.g. 12,34)."
        )
    numbers: list[int] = []
    for part in parts:
        num = int(part)
        if num <= 0:
            raise ValueError(
                f"Invalid --tickets value {raw!r}: ticket numbers must be positive integers."
            )
        if num not in numbers:
            numbers.append(num)
    return tuple(numbers)


def find_merge_base(runner: Runner, settings: Settings, sha: str) -> str | None:
    """Find the git merge-base between the live production server commit and ``sha``."""
    prod_commit = fetch_commit(runner, f"{settings.prod_api_url}/readyz")
    if prod_commit is None:
        return None
    res = run_git(
        runner,
        ["merge-base", prod_commit, sha],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        return None
    base = res.stdout.strip().lower()
    return base or None


def _collect_ticket_numbers_from_git(
    runner: Runner,
    settings: Settings,
    base: str,
    sha: str,
) -> tuple[list[int], bool]:
    res = run_git(
        runner,
        ["log", "--format=%B", f"{base}..{sha}"],
        cwd=settings.mayos_path,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if not res.ok:
        return [], False
    seen: list[int] = []
    seen_set: set[int] = set()
    truncated = False
    for match in _TICKET_REF_RE.finditer(res.stdout):
        num = int(match.group(1))
        if num <= 0 or num in seen_set:
            continue
        if len(seen) >= MAX_AUTO_TICKETS:
            truncated = True
            break
        seen_set.add(num)
        seen.append(num)
    return seen, truncated


def _lookup_issues(
    runner: Runner,
    settings: Settings,
    numbers: Sequence[int],
) -> tuple[list[tuple[int, str]], list[int]]:
    """Fetch issue titles from GitHub, skipping pull requests and unreadable entries."""
    issues: list[tuple[int, str]] = []
    unreadable: list[int] = []
    for num in numbers:
        res = run_gh(
            runner,
            ["api", f"repos/{settings.github_repo}/issues/{num}"],
            timeout=GH_ISSUE_TIMEOUT_SECONDS,
            gh_command=settings.gh_command,
        )
        if not res.ok:
            unreadable.append(num)
            continue
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError:
            unreadable.append(num)
            continue
        if not isinstance(payload, dict):
            unreadable.append(num)
            continue
        if "pull_request" in payload:
            continue
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            unreadable.append(num)
            continue
        issues.append((num, title.strip()))
    return issues, unreadable


def render_checklist_html(
    *,
    label: str,
    date_str: str,
    app_url: str,
    sha: str,
    tickets: Sequence[tuple[int, str]],
) -> str:
    """Render the staging checklist HTML document."""
    esc_label = html.escape(label, quote=True)
    esc_date = html.escape(date_str, quote=True)
    esc_app_url = html.escape(app_url, quote=True)
    app_display = app_url.removeprefix("https://").removeprefix("http://")
    esc_app_display = html.escape(app_display, quote=True)
    esc_short_sha = html.escape(sha[:8], quote=True)

    sections: list[str] = []
    if not tickets:
        sections.append(
            "\n".join(
                [
                    "<h2>1. General check</h2>",
                    "<ul>",
                    (
                        '<li>TODO: steps to try. '
                        '<span class="expect">TODO: what should happen.</span></li>'
                    ),
                    "</ul>",
                ]
            )
        )
    else:
        for idx, (num, title) in enumerate(tickets, start=1):
            esc_title = html.escape(title, quote=True)
            if has_arabic(title):
                sections.append(
                    "\n".join(
                        [
                            f"<h2>{idx}. Ticket #{num}</h2>",
                            f'<p class="ar">{esc_title}</p>',
                            "<ul>",
                            (
                                '<li>TODO: steps to try. '
                                '<span class="expect">TODO: what should happen.</span></li>'
                            ),
                            "</ul>",
                        ]
                    )
                )
            else:
                sections.append(
                    "\n".join(
                        [
                            f"<h2>{idx}. {esc_title} (#{num})</h2>",
                            "<ul>",
                            (
                                '<li>TODO: steps to try. '
                                '<span class="expect">TODO: what should happen.</span></li>'
                            ),
                            "</ul>",
                        ]
                    )
                )

    sections_html = "\n\n".join(sections)
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>Staging test list: {esc_label} {esc_date}</title>\n"
        "<style>\n"
        "body{font:16px/1.55 system-ui,sans-serif;max-width:820px;"
        "margin:0 auto;padding:20px;color:#111}\n"
        "h1{font-size:28px;margin:0 0 6px}h2{font-size:20px;margin:28px 0 6px;"
        "border-bottom:2px solid #00a86b;padding-bottom:4px}\n"
        "p.lead{color:#444;margin:0 0 12px}li{margin:6px 0}\n"
        ".ar{direction:rtl;text-align:right;font-family:Tahoma,system-ui,sans-serif;"
        "background:#f3f7f5;padding:4px 10px;border-radius:6px;display:block;margin:4px 0}\n"
        ".expect{color:#065f46}.note{font-size:14px;color:#555}\n"
        "</style>\n"
        "</head>\n"
        "<body>\n"
        f"<h1>Staging test list: {esc_label} {esc_date}</h1>\n"
        f'<p class="lead">Open <a href="{esc_app_url}">{esc_app_display}</a> '
        "with your staging account. Close and reopen the app once first. "
        f"Version {esc_short_sha}. Typed Arabic messages are on their own lines.</p>\n\n"
        "<!-- Example of one step with Arabic on its own line:\n"
        "<li>What to do:\n"
        '<span class="ar">...</span>\n'
        '<span class="expect">What should happen.</span></li>\n'
        "-->\n\n"
        f"{sections_html}\n"
        "</body>\n"
        "</html>\n"
    )


def create_checklist(
    settings: Settings,
    runner: Runner,
    *,
    sha: str,
    label: str,
    explicit_tickets: Sequence[int] | None = None,
    merge_base: str | None = None,
    date_str: str | None = None,
) -> ChecklistResult:
    """Create the HTML checklist file without overwriting an existing file."""
    if settings.checklist_dir is None:
        return ChecklistResult(
            path=None,
            warnings=("Setting 'checklist_dir' is not set; skipping checklist file.",),
        )

    day = date_str or datetime.now(UTC).strftime("%Y-%m-%d")
    target = settings.checklist_dir / f"staging-{label}-{day}.html"

    if target.exists():
        return ChecklistResult(
            path=target,
            existed=True,
            notes=(f"Kept the existing checklist: {target}",),
        )

    warnings: list[str] = []
    notes: list[str] = []
    ticket_numbers: list[int] = []

    if explicit_tickets is not None:
        ticket_numbers = list(explicit_tickets)
    else:
        base = merge_base or find_merge_base(runner, settings, sha)
        if base is None:
            notes.append(
                "Could not find merge-base with production; wrote checklist with one empty section."
            )
        else:
            ticket_numbers, truncated = _collect_ticket_numbers_from_git(
                runner, settings, base, sha
            )
            if truncated:
                warnings.append(
                    f"More than {MAX_AUTO_TICKETS} ticket numbers were found in git history; "
                    f"cut list to the first {MAX_AUTO_TICKETS}."
                )
            if not ticket_numbers:
                notes.append(
                    "No ticket numbers found in commits since production; "
                    "wrote checklist with one empty section."
                )

    issues: list[tuple[int, str]] = []
    if ticket_numbers:
        issues, unreadable = _lookup_issues(runner, settings, ticket_numbers)
        if unreadable:
            nums_text = ", ".join(f"#{n}" for n in unreadable)
            warnings.append(f"Could not read GitHub issue(s): {nums_text}.")
        if not issues:
            notes.append("No readable issues found; wrote checklist with one empty section.")

    app_url = f"{settings.staging_web_url}/app/"
    content = render_checklist_html(
        label=label,
        date_str=day,
        app_url=app_url,
        sha=sha,
        tickets=issues,
    )

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive create so we never overwrite an existing file.
        with target.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    except FileExistsError:
        return ChecklistResult(
            path=target,
            existed=True,
            notes=(f"Kept the existing checklist: {target}",),
        )
    except OSError as exc:
        warnings.append(f"Could not write checklist file {target}: {exc}")
        return ChecklistResult(
            path=None,
            existed=False,
            warnings=tuple(warnings),
            notes=tuple(notes),
        )

    return ChecklistResult(
        path=target,
        existed=False,
        warnings=tuple(warnings),
        notes=tuple(notes),
    )
