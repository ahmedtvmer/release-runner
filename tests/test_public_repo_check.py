"""Tests for scripts/check_public_repo.py."""

from __future__ import annotations

from pathlib import Path

from scripts.check_public_repo import scan_paths, scan_text

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_allows_rfc5737_doc_ipv4_addresses() -> None:
    sample = "ssh_target = 'deploy@203.0.113.10'\nother = '192.0.2.5' '198.51.100.9'\n"
    assert scan_text("config.example.toml", sample) == []


def test_flags_non_doc_ipv4_address() -> None:
    bad_ip = ".".join(["10", "20", "30", "40"])
    findings = scan_text("notes.txt", f"server = {bad_ip}\n")
    assert len(findings) == 1
    assert "IPv4" in findings[0].reason


def test_flags_private_key_header() -> None:
    header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
    findings = scan_text("key.txt", f"{header}\n")
    assert len(findings) == 1
    assert "private key" in findings[0].reason


def test_allows_email_only_on_readme_contact_line() -> None:
    email = "maintainer" + "@example.invalid"
    assert scan_text("README.md", f"Contact: {email}\n") == []

    readme_other_line = scan_text("README.md", f"Author: {email}\n")
    assert len(readme_other_line) == 1
    assert "email" in readme_other_line[0].reason

    other_file = scan_text("AGENTS.md", f"Contact: {email}\n")
    assert len(other_file) == 1
    assert "email" in other_file[0].reason


def test_current_repository_files_pass_public_check() -> None:
    rel_paths = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in REPO_ROOT.rglob("*")
        if p.is_file()
        and ".git" not in p.parts
        and ".venv" not in p.parts
        and "__pycache__" not in p.parts
        and ".pytest_cache" not in p.parts
        and ".ruff_cache" not in p.parts
    ]
    assert scan_paths(REPO_ROOT, rel_paths) == []
