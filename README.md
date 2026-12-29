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
- `test_food_inputs_path`: absolute remote folder with the food values production releases install from (required to run `tests/test_meal_check.py`). Only that check sees it, read-only, and it runs alone with 3 processors.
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

Before deploying, `stage <commit>` checks all five green-gate rules (and lists every rule that fails):

1. **Image test**: GitHub check `check_image` is green on the commit.
2. **Lint**: GitHub check `check_lint` is green on the commit.
3. **App tests**: GitHub check `check_app` is green on the commit, or (when missing on the commit) green on a recent ancestor with identical `mobile/` and `.github/workflows/mobile.yml`, or (when missing/pending) covered by a passed full `app` run for this commit in the server test queue. A red check on the commit always refuses.
4. **Tests for the changed code**: GitHub check `check_full_python` is green on the commit, or (when missing/pending) all changed files since production are docs/mobile/markdown only, or passed `python` server queue runs for this commit cover every changed `tests/**/test_*.py` file as a whole file (a `full` run covers everything; a `::` entry does not cover its file). A red check on the commit always refuses.
5. **Logic check**: a finished server queue run of `logic_check_test` passed on exactly this commit (see [Logic check](#logic-check)).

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

# Continue although the logic check has not passed (the owner's words are recorded)
release-runner stage a1b2c3d --skip-logic-check "Known wording problem, fixed next week"
```

What happens to a version that is waiting for the owner's check:

- **It is released to production first**: it no longer blocks staging. The next `stage <commit>` records it as `released_unreviewed` (never as reviewed) and continues. Production must run that version or a later one that includes it, on both server and web; when production cannot be read, the last finished release in the release log decides. A version that was rolled back still waits.
- **Staging switches off first**: the version still waits. `status` and `stage` say that staging is off, and print the command that switches it on again with the same version and the command that records a check you already did.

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
- `logic_check_test`: MAYOS test file used for the logic check of both `stage` and `ship` (default: `"tests/test_player_check.py"`).
- `check_image`, `check_app`, `check_lint`, `check_full_python`: GitHub check names (defaults: `"Production Image Smoke Test"`, `"Mobile Tests"`, `"Lint"`, `"Unit, Concurrency & Telemetry Tests"`).

Setting up the two stage checkouts:

- Make separate clones of MAYOS for `stage_server_path` and `stage_web_path` (never point them at your daily working checkout).
- Keep both checkouts clean; `stage` refuses if either checkout has uncommitted changes, detaches them to the target commit during deploy, and puts them back afterwards.
- Place any local env file or licensed build inputs that `deploy/deploy_server.sh` or `scripts/deploy_web.sh` need inside those dedicated checkouts (ignored by git so `git status --porcelain` stays clean).

### Logic check

Green tests show that the code runs; they do not show that MAYOS answers correctly. MAYOS therefore has a test file that uses it like a made-up Player and compares what it says with independent calculations. The conversations, the made-up Players and the rules live in MAYOS. release-runner only requires that file to have passed on the exact commit, for `stage` and again for `ship`:

```bash
release-runner test run a1b2c3d tests/test_player_check.py --label logic --wait
```

- The newest finished run that covers the whole file decides (a `full` Python run also counts). A GitHub check never counts.
- A run only counts when it reports what it checked, including how many conversations it skipped. That sentence is shown in the gate output and the release summary.
- When a conversation fails, `stage`, `ship` and `test show <id>` print the whole failing conversation and the rule it broke.
- A pass is also kept in `staging-log.jsonl`, because the server lists only its newest finished runs.
- `--skip-logic-check "<owner's words>"` continues anyway. The failure is still printed, and the words are recorded in `staging-log.jsonl` (`logic_check_override`) and, for a release, in `releases.jsonl` (`logic_override`). An override for `stage` does not apply to `ship`.

A MAYOS test reports to release-runner with pytest's `record_property`: `rr_note` (a short result sentence, from a passed test) and `rr_transcript` (the conversation, from a failed test).

### `release-runner ship`

Releases a checked commit to production in two explicit steps (preview, then owner approval), watches container health and live endpoints for five minutes, and rolls back automatically if a post-deploy check fails and the ledger schema did not rise. MAYOS's own `deploy/deploy_server.sh` and `scripts/deploy_web.sh` still work by hand whenever you want to run them directly.

Before releasing, `ship <commit>` checks all seven production gate rules (and lists every rule that fails):

1. **On master**: fetches `origin/master` and checks that the commit is an ancestor of (or equal to) `origin/master`.
2. **Newer than production**: reads production's live server (`/readyz`) and web (`build.json`) commits, resolves them to 40-character hashes, and checks that production's server commit is a strict ancestor of the new commit.
3. **Full GitHub run**: `check_full_python`, `check_image`, and `check_lint` are all green on exactly this commit on GitHub. `check_app` is green on this commit, or (when missing) on a recent ancestor with identical app code. Server test queue runs never count for production.
4. **Staging ran the same code**: `staging-log.jsonl` contains a `staged` event whose server and web commits matched, for this commit or an earlier commit differing only in non-production files (`docs/`, `tests/`, `.github/`, `.claude/`, `*.md`). A later `reviewed` event with `problem` refuses with its note; an unreviewed staging run is shown in the summary without refusing.
5. **Web can go back**: the kept web build of production's current web commit exists in `<ship_web_path>/mobile/build/releases/main/<commit>/app`.
6. **Clean checkouts and no running release job**: both `mayos_path` and `ship_web_path` are clean, and no detached deploy job is currently running on the server.
7. **Logic check**: a finished server queue run of `logic_check_test` passed on exactly this commit (see [Logic check](#logic-check)).

Usage:

```bash
# 1. Check the gate, print the release summary, and save ship-preview.json
#    (may install or update release-runner's helper script on the server; production is not touched)
release-runner ship a1b2c3d

# 2. Release with the owner's own approval words (re-checks the gate and preview)
release-runner ship a1b2c3d --approved "Checked staging, ready to ship"

# Continue an interrupted release, rollback, or rehearsal
release-runner ship --resume

# Preview all steps without running commands or writing files
release-runner ship a1b2c3d --dry-run
```

What happens on failure:

- **Server deploy fails or state is unknown**: only a finished server job can end the release as `failed` (when production still runs the previous version; web app is not started) or `needs_attention` (when production is on the new version or unreadable). If SSH drops during start (`DeployJobUnknownError`) or waiting times out / loses connection, the current phase (`starting_server` or `server`) and job ID are kept without writing a log entry so `ship --resume` can check the running job.
- **Web deploy fails**: the server stays on the new version. If the previous web app is still live, it stays; otherwise the previous kept build is republished. Phase `web` is kept so `ship --resume` retries only the web deploy, or you can run `release-runner rollback` to end the unfinished release and return to the previous version.
- **Post-deploy mismatch or watch failure**: after web deploy, both endpoints are polled for up to 60 seconds (a single missed answer does not trigger a rollback). During the five-minute watch, container stopped, new container ID, restart count increased, or any new error signature triggers an automatic rollback immediately; three consecutive bad HTTP answers or three consecutive server health errors also roll back—unless the ledger schema rose, in which case production is left untouched as `needs_attention` with fix-forward recovery steps.
- **Offline or SSH-only watch interruption**: if SSH cannot connect and neither HTTP endpoint answers at all, the PC is treated as offline and that time is not counted (after 10 minutes offline, watching stops with exit 1 and keeps phase `watching` for `ship --resume` without rolling back). If SSH cannot connect while at least one HTTP endpoint answers, watching never rolls back (since the server cannot be reached either); after 3 consecutive SSH failures it stops with exit 1 reporting what both URLs answered, while keeping any HTTP failure count so a still-broken endpoint triggers rollback as soon as SSH reconnects. You can also run `release-runner rollback` from phase `watching` to abandon the unfinished release.
- **Late resume**: if `ship --resume` in phase `web` or `watching` sees that a different commit is already live on the server, it changes nothing and ends as `needs_attention`.
- **Ctrl+C**: checkouts are put back, the current phase is kept in `ship.json`, any running server job keeps running on the server, and `ship --resume` continues (exit 130).

### `release-runner ship --rehearse`

Runs the exact same release flow against staging (`kind="staging"`, `staging_container`, staging URLs, `stage_web_path`, `stage_web_branch`, and `rehearsals.jsonl` next to the release log). It never touches production URLs, containers, branches, job kinds, or `releases.jsonl`. The commit must be pushed to a remote branch, staging must already be running and not waiting for the owner's check, and `--fail web|health` requires staging to be running a different commit so recovery/rollback is genuinely tested. A failed web step in a plain rehearsal ends in phase `done` so it never blocks a production release.

```bash
# Full rehearsal against staging
release-runner ship a1b2c3d --rehearse

# Rehearse a web deploy failure (exits 0 if the old staging web app stays live)
release-runner ship a1b2c3d --rehearse --fail web

# Rehearse a health watch failure (exits 0 if automatic rollback restores both parts)
release-runner ship a1b2c3d --rehearse --fail health
```

### `release-runner rollback`

Rolls production back to the previous server and web commits recorded by the last `released` entry in `releases.jsonl` (if production still runs what that release deployed), to the previous commits of an unfinished `ship` in phase `web` or `watching` (ending that unfinished release), or to explicit `--server` and `--web` commits on `origin/master`. When production's server does not answer, `rollback` still works if `ship.json` records a `ship` or `rollback` operation (never a `rehearsal`), assuming the highest ledger schema across that operation's commits and requiring `--server`/`--web` unless ending an unfinished `ship`; without a usable `ship.json` it refuses and prints the manual command (`deploy/deploy_server.sh rollback <commit>`). When only production's web commit is unreadable, `rollback` works with explicit targets or an unfinished `ship`. Checks that the target ledger schema is not lower than production's current schema, the kept web build exists, checkouts are clean, and no deploy job is running. Does not run the five-minute watch (only live `/readyz` and `build.json` verification).

```bash
# Preview what rollback would restore (changes nothing, exits 3)
release-runner rollback

# Roll back using the last released entry
release-runner rollback --reason "Regression in checkout flow"

# Roll back to explicit server and web commits on origin/master
release-runner rollback --reason "Emergency revert" --server 111aaaa --web 111aaaa
```

If either half of a rollback fails, the other half still runs and the tool prints the manual recovery commands (`deploy/deploy_server.sh rollback <commit>` and `scripts/deploy_web.sh --redeploy <commit>`).

Exit codes for `ship` and `rollback`:

- `0`: released, rolled back as requested, rehearsal passed (including handled `--fail` rehearsals), or `--dry-run` printed.
- `1`: the release failed, was rolled back automatically, or rollback failed.
- `2`: refused (gate failed, lock held, unfinished release in `ship.json`, missing/invalid settings, bad input).
- `3`: ready and waiting for approval (`ship <commit>`) or reason (`rollback`).
- `130`: interrupted with Ctrl+C.

Optional settings in `config.toml` for `ship` and `rollback`:

- `ship_web_path`: dedicated clean MAYOS checkout used only for production web deploys (may equal `stage_web_path`).
- `ship_web_shell`: program and arguments used to run `scripts/deploy_web.sh` for production (default: `["bash"]`).
- `prod_container`: production API container name (default: `"mayos-api-1"`; must not contain `"staging"`).
- `staging_container`: staging API container name (default: `"mayos-staging-api-staging-1"`; must contain `"staging"`).

First-time setup of kept web builds:

- Each production web deploy saves a kept copy under `<ship_web_path>/mobile/build/releases/main/<full commit>/app` (ignored by git).
- Before your first `release-runner ship`, populate that folder for the commit currently live on production web (either by running `PAGES_BRANCH=main MAYOS_API_BASE_URL=<prod_api_url> bash scripts/deploy_web.sh` once in `ship_web_path`, or by copying the built `app/` folder into `mobile/build/releases/main/<full commit>/app`).
- For `--rehearse`, the same applies under `<stage_web_path>/mobile/build/releases/<stage_web_branch>/<full commit>/app`.

### Detached server deploy job and test queue hold

Server-side production (`pull` / `rollback`) and staging rehearsal server deploys run as a detached background job via `server_deploy.py` under the same queue root (`~/.release-runner/deploys/<job id>/`). Because the worker detaches from SSH and ignores `SIGHUP`, a release or rollback finishes on the server even if the PC sleeps or disconnects, and the PC can reconnect via `release-runner ship --resume` to read the final state and container health (error signatures only; log messages never leave the server).

While a deploy job is running, it holds `<root>/deploy.lock`. The server test queue (`server_queue.py`) checks this lock before starting any new test run and waits with status `waiting_for: "a release"` until the deploy finishes; a test run that is already running is allowed to finish normally.

## Development

```bash
ruff check .
pytest -q
python scripts/check_public_repo.py
```

Contact: Open an issue in the repository.
