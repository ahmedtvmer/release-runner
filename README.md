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

Checks the current state of production, staging, the server test lock, the remote test queue, server disk space, and the local release log. It changes nothing, finishes within 15 seconds, and reports any unreachable part as `unknown` instead of failing the whole command.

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

### `release-runner test`

Runs Python or Flutter app tests inside Docker on the server, one run at a time, detached from your PC. The commit you pass to `test run` must already be pushed (if it is not in your local repository yet, `release-runner` fetches `origin` once and stops with an error if it still cannot find the commit).

Optional settings in `config.toml` for the test queue:

- `test_queue_path`: remote folder for the queue and worker (default: `"~/.release-runner"`).
- `test_python_image`: Docker image for Python runs (default: `"mayos-api"`). Must include a tag unless `test_python_image_tag_file` is set.
- `test_python_image_tag_file`: absolute remote path to a file containing `MAYOS_IMAGE_TAG=<tag>`, read on the server when the run starts.
- `test_app_image`: Docker image for Flutter app runs (required for app runs).
- `test_data_path`: local folder containing private data files not in git (required when `test_extra_files` is non-empty).
- `test_extra_files`: list of relative file paths inside `test_data_path` to include in Python run archives at the same relative path.

Set your owner name with `--owner` or the `RELEASE_RUNNER_OWNER` environment variable.

```bash
# Enqueue a subset of Python tests (add --wait to follow until finished)
release-runner test run a1b2c3d tests/test_auth.py --label auth-fix --owner alice

# Enqueue a full Flutter app suite and wait for the result
release-runner test run a1b2c3d --full app --label app-full --owner alice --wait

# List active, waiting, and recent finished runs
release-runner test list

# Show one run and all of its failures
release-runner test show 20261221-120000-auth-fix-1a2b

# Watch a running or waiting run until it finishes (Ctrl+C detaches safely)
release-runner test watch 20261221-120000-auth-fix-1a2b

# Stop a waiting or running run you own
release-runner test stop 20261221-120000-auth-fix-1a2b --owner alice

# Start the server worker again if unfinished runs were left after a reboot
release-runner test resume
```

## Development

```bash
ruff check .
pytest -q
python scripts/check_public_repo.py
```

Contact: Open an issue in the repository.
