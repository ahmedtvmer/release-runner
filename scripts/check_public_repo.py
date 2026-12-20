"""Fail if tracked files contain real IPv4 addresses, private keys, or emails.

Documentation example IPv4 addresses in RFC 5737 ranges (192.0.2.0/24,
198.51.100.0/24, 203.0.113.0/24) and an email on the README contact line
are allowed.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\b"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_README_CONTACT_LINE_RE = re.compile(r"(?i)^\s*contact\s*:")

_ALLOWED_DOC_NETWORKS = (
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
)


@dataclass(frozen=True)
class Finding:
    """One disallowed item found in a tracked file."""

    path: str
    line_number: int
    reason: str

    def format(self) -> str:
        return f"{self.path}:{self.line_number}: {self.reason}"


def _is_doc_ipv4(raw_ip: str) -> bool:
    addr = ipaddress.IPv4Address(raw_ip)
    return any(addr in network for network in _ALLOWED_DOC_NETWORKS)


def _is_readme_contact_line(rel_path: str, line: str) -> bool:
    normalized = rel_path.replace("\\", "/")
    return normalized == "README.md" and bool(_README_CONTACT_LINE_RE.match(line))


def scan_text(rel_path: str, text: str) -> list[Finding]:
    """Scan one file's text for disallowed IPv4 addresses, private keys, or emails."""
    findings: list[Finding] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in _IPV4_RE.finditer(line):
            candidate = match.group(0)
            if not _is_doc_ipv4(candidate):
                findings.append(
                    Finding(rel_path, line_no, f"disallowed IPv4 address ({candidate})")
                )

        if _PRIVATE_KEY_RE.search(line):
            findings.append(Finding(rel_path, line_no, "private key header"))

        if _EMAIL_RE.search(line) and not _is_readme_contact_line(rel_path, line):
            findings.append(Finding(rel_path, line_no, "email address outside README contact line"))

    return findings


def scan_paths(root: Path, rel_paths: Iterable[str]) -> list[Finding]:
    """Scan a collection of relative file paths under ``root``."""
    findings: list[Finding] = []
    for rel_path in rel_paths:
        full_path = root / rel_path
        if not full_path.is_file():
            continue
        try:
            text = full_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        findings.extend(scan_text(rel_path.replace("\\", "/"), text))
    return findings


def tracked_files(root: Path) -> list[str]:
    """Return all git-tracked file paths relative to ``root``."""
    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
        shell=False,
    )
    raw = completed.stdout.decode("utf-8", errors="replace")
    return [entry for entry in raw.split("\x00") if entry]


def main(root: Path | None = None) -> int:
    repo_root = Path.cwd() if root is None else root
    files = tracked_files(repo_root)
    findings = scan_paths(repo_root, files)
    if findings:
        for finding in findings:
            print(finding.format(), file=sys.stderr)
        return 1
    print(f"Public repository check passed ({len(files)} tracked files scanned).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
