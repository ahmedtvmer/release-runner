"""Unit tests for release_runner.checklist."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from release_runner.checklist import (
    create_checklist,
    has_arabic,
    parse_tickets_arg,
    render_checklist_html,
)
from release_runner.config import Settings
from release_runner.runner import CommandResult, HttpResult
from tests.fakes import FakeRunner

SHA_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
SHA_BASE = "9999888877776666555544443333222211110000"


def _make_settings(tmp_path: Path, *, checklist_dir: Path | None = None) -> Settings:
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
        checklist_dir=checklist_dir if checklist_dir is not None else (tmp_path / "checklists"),
        stage_state_dir=tmp_path / "state",
    )


def test_parse_tickets_arg_and_has_arabic() -> None:
    assert parse_tickets_arg("12, 34, 12") == (12, 34)
    for bad in ("", "abc", "12,", "#12", "0"):
        with pytest.raises(ValueError, match="Invalid --tickets"):
            parse_tickets_arg(bad)

    assert has_arabic("English only") is False
    assert has_arabic("مرحبا بالعالم") is True


def test_render_checklist_html_escapes_and_handles_arabic_titles() -> None:
    rendered = render_checklist_html(
        label="fix<1>",
        date_str="2026-12-22",
        app_url="https://staging-app.example.invalid/app/",
        sha=SHA_A,
        tickets=[
            (12, "Fix <script> & login"),
            (34, "إصلاح زر الدخول"),
        ],
    )
    assert "<title>Staging test list: fix&lt;1&gt; 2026-12-22</title>" in rendered
    assert (
        'Open <a href="https://staging-app.example.invalid/app/">'
        "staging-app.example.invalid/app/</a>"
    ) in rendered
    assert f"Version {SHA_A[:8]}." in rendered
    assert "<h2>1. Fix &lt;script&gt; &amp; login (#12)</h2>" in rendered
    assert "<h2>2. Ticket #34</h2>" in rendered
    assert '<p class="ar">إصلاح زر الدخول</p>' in rendered
    # Arabic title must NOT appear inside the English <h2> line.
    assert "<h2>2. إصلاح" not in rendered


def test_create_checklist_from_git_skips_prs_warns_unreadable_and_does_not_overwrite(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)

    def handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "log"):
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout="Fix #12 and #99 and PR #50 and duplicate #12\n",
            )
        if argv == ("gh", "api", "repos/owner/repo/issues/12"):
            return CommandResult(
                argv=argv, returncode=0, stdout=json.dumps({"title": "Login button fix"})
            )
        if argv == ("gh", "api", "repos/owner/repo/issues/99"):
            return CommandResult(argv=argv, returncode=1, stderr="Not Found")
        if argv == ("gh", "api", "repos/owner/repo/issues/50"):
            return CommandResult(
                argv=argv,
                returncode=0,
                stdout=json.dumps({"title": "A pull request", "pull_request": {"url": "x"}}),
            )
        return CommandResult(argv=argv, returncode=1, stderr=f"unexpected {argv}")

    fake = FakeRunner(command_handler=handler)
    result = create_checklist(
        settings,
        fake,
        sha=SHA_A,
        label="auth-fix",
        merge_base=SHA_BASE,
        date_str="2026-12-22",
    )
    assert result.path == settings.checklist_dir / "staging-auth-fix-2026-12-22.html"
    assert result.existed is False
    assert any("#99" in w for w in result.warnings)
    html_text = result.path.read_text(encoding="utf-8")
    assert "<h2>1. Login button fix (#12)</h2>" in html_text
    assert "A pull request" not in html_text

    # Existing file is never overwritten.
    result.path.write_text("CUSTOM CONTENT", encoding="utf-8")
    fake2 = FakeRunner()
    kept = create_checklist(
        settings,
        fake2,
        sha=SHA_A,
        label="auth-fix",
        merge_base=SHA_BASE,
        date_str="2026-12-22",
    )
    assert kept.existed is True
    assert kept.path == result.path
    assert any("kept the existing checklist" in n.lower() for n in kept.notes)
    assert result.path.read_text(encoding="utf-8") == "CUSTOM CONTENT"
    assert fake2.commands == []


def test_create_checklist_no_base_writes_empty_section_and_cuts_over_40(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    fake_no_base = FakeRunner(
        http_responses={
            f"{settings.prod_api_url}/readyz": HttpResult(
                url=f"{settings.prod_api_url}/readyz",
                status=500,
                error="HTTP 500",
            )
        }
    )
    res_empty = create_checklist(
        settings,
        fake_no_base,
        sha=SHA_A,
        label="no-base",
        date_str="2026-12-22",
    )
    assert res_empty.path is not None
    assert "<h2>1. General check</h2>" in res_empty.path.read_text(encoding="utf-8")
    assert any("empty section" in n.lower() for n in res_empty.notes)

    # More than 40 tickets in git log gets cut to 40 with a warning.
    many_refs = " ".join(f"#{i}" for i in range(1, 50))

    def many_handler(argv: tuple[str, ...], _cwd: Path | None, _t: float) -> CommandResult:
        if argv[:2] == ("git", "log"):
            return CommandResult(argv=argv, returncode=0, stdout=many_refs)
        if argv[:2] == ("gh", "api"):
            num = argv[2].rsplit("/", 1)[-1]
            return CommandResult(argv=argv, returncode=0, stdout=json.dumps({"title": f"T {num}"}))
        return CommandResult(argv=argv, returncode=1)

    fake_many = FakeRunner(command_handler=many_handler)
    res_many = create_checklist(
        settings,
        fake_many,
        sha=SHA_A,
        label="many",
        merge_base=SHA_BASE,
        date_str="2026-12-22",
    )
    assert any("40" in w for w in res_many.warnings)
    gh_calls = [c for c in fake_many.commands if c.argv[0] == "gh"]
    assert len(gh_calls) == 40
