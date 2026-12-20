# release-runner

A small Python 3.12 command-line tool that drives MAYOS's existing release scripts (`deploy/deploy_server.sh` and `scripts/deploy_web.sh`). It never copies their logic and uses only the Python standard library at runtime.

## Public Repository Rule

This repository is public. It never stores server addresses, account names, SSH keys, API tokens, Player data, or private paths.

- Local settings live outside the repository in `~/.config/release-runner/config.toml` (or the path in `RELEASE_RUNNER_CONFIG`).
- Tracked examples use RFC 5737 documentation addresses such as `deploy@203.0.113.10` and `.invalid` hostnames.
- The tool never prints environment values.
- CI checks every tracked file for real IPv4 addresses, private key headers, and email addresses outside the contact line.

## Setup

Requires Python 3.12 or newer.

```bash
python -m venv .venv
# Activate your virtual environment, then:
pip install -e ".[dev]"
```

Create your local config file from the tracked example:

```bash
mkdir -p ~/.config/release-runner
cp config.example.toml ~/.config/release-runner/config.toml
```

Edit `~/.config/release-runner/config.toml` with your local paths, SSH target, and URLs, or set `RELEASE_RUNNER_CONFIG` to point to a config file elsewhere.

## Commands

Every command accepts `--dry-run` to print the steps it would take without changing state.

### `release-runner status`

Checks the current state of production, staging, the server test lock, server disk space, and the local release log. It changes nothing, finishes within 15 seconds, and reports any unreachable part as `unknown` instead of failing the whole command.

```bash
# Plain text output
release-runner status

# Machine-readable JSON output
release-runner status --json

# Show the checks that would run without making network or SSH calls
release-runner status --dry-run

# Use a specific config file
release-runner --config /path/to/config.toml status
```

## Development

```bash
ruff check .
pytest -q
python scripts/check_public_repo.py
```

Contact: Open an issue in the repository.
