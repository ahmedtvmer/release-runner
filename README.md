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

### `release-runner stage`

Deploys one green commit to MAYOS staging (both server and web), guards a staged version while it waits for the owner's check, and writes an HTML test checklist. MAYOS's own `deploy/deploy_server.sh` and `scripts/deploy_web.sh` still work by hand whenever you want to run them directly.

Before deploying, `stage <commit>` checks all four green-gate rules (and lists every rule that fails):

1. **Image test**: GitHub check `check_image` is green on the commit.
2. **Lint**: GitHub check `check_lint` is green on the commit.
3. **App tests**: GitHub check `check_app` is green on the commit, or (when missing on the commit) green on a recent ancestor with identical `mobile/` and `.github/workflows/mobile.yml`, or (when missing/pending) covered by a passed full `app` run for this commit in the server test queue. A red check on the commit always refuses.
4. **Tests for the changed code**: GitHub check `check_full_python` is green on the commit, or (when missing/pending) all changed files since production are docs/mobile/markdown only, or passed `python` server queue runs for this commit cover every changed `tests/**/test_*.py` file as a whole file (a `full` run covers everything; a `::` entry does not cover its file). A red check on the commit always refuses.

Usage:

```bash
# Deploy a green commit to staging (server + web) and generate a checklist
release-runner stage a1b2c3d --label auth-fix --tickets 12,34

# Preview all steps without running commands or writing files
release-runner stage a1b2c3d --dry-run

# Record the owner's review so staging becomes free again
release-runner stage --reviewed ok
release-runner stage --reviewed problem --note "Login button misaligned"

# Remove a queued commit (7+ character prefix)
release-runner stage --drop a1b2c3d
```

Exit codes for `release-runner stage`:

- `0`: done (staged, reviewed, dropped, or dry-run printed).
- `1`: the server or web deploy (or its live verification check) failed.
- `2`: refused (gate failed, lock held, dirty checkout, missing/invalid settings, bad input).
- `3`: queued, not staged (staging is waiting for check on another commit, or an earlier queued commit goes first).

Optional settings in `config.toml` for `stage` (missing required ones are named when you run `stage <commit>`):

- `stage_server_path`: dedicated clean MAYOS checkout used only to deploy the staging server.
- `stage_web_path`: dedicated clean MAYOS checkout used only to build and deploy the staging web app (may equal `stage_server_path`).
- `stage_web_shell`: program and arguments used to run `scripts/deploy_web.sh` (default: `["bash"]`; useful on Windows with WSL).
- `gh_command`: GitHub CLI executable path (default: `"gh"`; may contain spaces).
- `checklist_dir`: local folder where `staging-<label>-<YYYY-MM-DD>.html` files are written.
- `stage_state_dir`: local folder for `staging.json`, `staging-log.jsonl`, and `staging.lock` (default: `"~/.local/state/release-runner"`).
- `stage_web_branch`: branch passed as `PAGES_BRANCH` to `scripts/deploy_web.sh` (default: `"staging"`; `main` and `production` are forbidden).
- `check_image`, `check_app`, `check_lint`, `check_full_python`: GitHub check names (defaults: `"Production Image Smoke Test"`, `"Mobile Tests"`, `"Lint"`, `"Unit, Concurrency & Telemetry Tests"`).

Setting up the two stage checkouts:

- Make separate clones of MAYOS for `stage_server_path` and `stage_web_path` (never point them at your daily working checkout).
- Keep both checkouts clean; `stage` refuses if either checkout has uncommitted changes, detaches them to the target commit during deploy, and puts them back afterwards.
- Place any local env file or licensed build inputs that `deploy/deploy_server.sh` or `scripts/deploy_web.sh` need inside those dedicated checkouts (ignored by git so `git status --porcelain` stays clean).

### Detached server deploy job and test queue hold

Server-side production (`pull` / `rollback`) and staging server deploys run as a detached background job via `server_deploy.py` under the same queue root (`~/.release-runner/deploys/<job id>/`). Because the worker detaches from SSH and ignores `SIGHUP`, a release or rollback finishes on the server even if the PC sleeps or disconnects, and the PC can reconnect to read the final state and container health (error signatures only; log messages never leave the server).

While a deploy job is running, it holds `<root>/deploy.lock`. The server test queue (`server_queue.py`) checks this lock before starting any new test run and waits with status `waiting_for: "a release"` until the deploy finishes; a test run that is already running is allowed to finish normally.

## Development

```bash
ruff check .
pytest -q
python scripts/check_public_repo.py
```

Contact: Open an issue in the repository.
