# Agent Rules

Rules for coding agents working in `release-runner`.

## Report Line

When working as a delegated implementer for a ticket, the first line of your final report must be:

```text
ROLE: implementer #<ticket>
```

## No Secrets or Private Data

This repository is public. Never commit or write into any tracked file:

- Server IP addresses or real hostnames (use RFC 5737 placeholders like `deploy@203.0.113.10` and `.invalid` domains)
- Account names, email addresses (outside the README contact line), tokens, or private keys
- Player data or private local filesystem paths

Never print environment variables or secrets in code or logs.

## Tests and Quality Gates

- Every change must include unit tests under `tests/`.
- Tests must never contact real servers, GitHub, or SSH hosts; replace the command runner with a fake.
- Keep `ruff check .`, `pytest -q`, and `python scripts/check_public_repo.py` passing before finishing.

## Plain English and Simplicity

- Write code, CLI output, error messages, and documentation in plain English.
- Keep the tool small, readable, and free of third-party runtime dependencies (Python 3.12 standard library only).
- Never use `shell=True` when running subprocesses.
- Never copy logic from MAYOS's deploy scripts; call them through the single command runner module.
