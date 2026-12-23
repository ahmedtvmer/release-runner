"""Unit tests for release_runner.server_deploy."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from release_runner import server_deploy as sd

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40

requires_posix = pytest.mark.skipif(
    sd.fcntl is None or sys.platform == "win32",
    reason="Requires POSIX fcntl and bash",
)


class FakeClock:
    """Deterministic clock and sleep double that never really sleeps."""

    def __init__(
        self,
        start: datetime | None = None,
        on_sleep: Callable[[FakeClock, float], None] | None = None,
    ) -> None:
        self._now = start or datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)
        self._mono = 1000.0
        self.on_sleep = on_sleep
        self.sleeps: list[float] = []

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._mono += seconds

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)
        if self.on_sleep is not None:
            self.on_sleep(self, seconds)


class RecordingExecutor:
    """Fake command executor recording argv, cwd, env, and returning scripted results."""

    def __init__(
        self,
        handler: Callable[
            [tuple[str, ...], Path, dict[str, str], Path, bool], tuple[int, str]
        ]
        | None = None,
    ) -> None:
        self.calls: list[tuple[tuple[str, ...], Path, dict[str, str], bool]] = []
        self.handler = handler

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        output_path: Path,
        capture_stdout: bool = False,
    ) -> tuple[int, str]:
        cmd = tuple(str(part) for part in argv)
        env_copy = dict(env)
        self.calls.append((cmd, cwd, env_copy, capture_stdout))
        if self.handler is not None:
            return self.handler(cmd, cwd, env_copy, output_path, capture_stdout)
        with output_path.open("a", encoding="utf-8") as fh:
            fh.write(f"ran {' '.join(cmd)}\n")
        return 0, ""


class FakeDockerBackend:
    """In-memory fake Docker backend for baseline and health tests."""

    def __init__(
        self,
        *,
        inspect_result: dict[str, Any] | None = None,
        inspect_error: Exception | None = None,
        log_lines: list[str] | None = None,
        logs_error: Exception | None = None,
    ) -> None:
        self.inspect_result = inspect_result or {
            "running": True,
            "restarts": 0,
            "container_id": "cid-1234567890",
            "started_at": "2026-12-23T12:00:00Z",
        }
        self.inspect_error = inspect_error
        self.log_lines = list(log_lines) if log_lines is not None else []
        self.logs_error = logs_error
        self.inspect_calls: list[str] = []
        self.log_calls: list[tuple[str, str | None]] = []

    def inspect(self, container: str) -> dict[str, Any]:
        self.inspect_calls.append(container)
        if self.inspect_error is not None:
            raise self.inspect_error
        return dict(self.inspect_result)

    def error_signatures(self, container: str, *, since: str | None = None) -> dict[str, int]:
        self.log_calls.append((container, since))
        if self.logs_error is not None:
            raise self.logs_error
        return sd.collect_error_signatures(self.log_lines)


def _make_archive(
    root: Path,
    name: str = "deploy-test.tar.gz",
    files: dict[str, str] | None = None,
) -> Path:
    incoming = root / "incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    archive_path = incoming / name
    contents = files or {"deploy/deploy_server.sh": "#!/bin/bash\necho ok\n"}
    with tarfile.open(archive_path, "w:gz") as tf:
        for rel_path, text in contents.items():
            raw = text.encode("utf-8")
            info = tarfile.TarInfo(rel_path)
            info.size = len(raw)
            info.mode = 0o755 if rel_path.endswith((".sh", ".bash")) else 0o644
            tf.addfile(info, io.BytesIO(raw))
    return archive_path


def _base_request(
    root: Path,
    *,
    kind: str = "pull",
    commit: str = COMMIT_A,
    archive: str | None = None,
    container: str | None = None,
) -> dict[str, Any]:
    default_container = "mayos-staging-api" if kind == "staging" else "mayos-api"
    return {
        "kind": kind,
        "commit": commit,
        "archive": archive or str((root / "incoming" / "deploy-test.tar.gz").resolve()),
        "container": container if container is not None else default_container,
    }


# ---------------------------------------------------------------------------
# 1. Request validation, staging/prod container rule, path tricks
# ---------------------------------------------------------------------------


def test_validate_request_accepts_valid_kinds(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    for kind, container in (
        ("pull", "mayos-api"),
        ("rollback", "mayos-api"),
        ("staging", "mayos-staging-api"),
    ):
        req = _base_request(root, kind=kind, container=container)
        cleaned = sd.validate_request(req, root)
        assert cleaned["kind"] == kind
        assert cleaned["container"] == container


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "deploy"},
        {"kind": "pull", "extra_key": "nope"},
        {"commit": "A" * 40},
        {"commit": "abc123"},
        {"commit": f"{COMMIT_A}\n"},
        {"container": "-bad"},
        {"container": "mayos/api"},
        {"container": "mayos-api\n"},
        {"kind": "staging", "container": "mayos-api"},
        {"kind": "pull", "container": "mayos-staging-api"},
        {"kind": "rollback", "container": "mayos-STAGING-api"},
        {"archive": "relative/file.tar.gz"},
        {"archive": "/opt/other/file.tar.gz"},
        {"archive": "/tmp/../incoming/file.tar.gz"},
    ],
)
def test_validate_request_rejects_bad_inputs(
    tmp_path: Path,
    overrides: dict[str, Any],
) -> None:
    root = tmp_path / "rr"
    req = _base_request(root)
    req.update(overrides)
    with pytest.raises(sd.DeployError):
        sd.validate_request(req, root)


def test_validate_request_rejects_archive_tricks_and_missing_keys(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    incoming = (root / "incoming").resolve()

    # Non-.tar.gz
    with pytest.raises(sd.DeployError):
        sd.validate_request(_base_request(root, archive=str(incoming / "file.zip")), root)

    # Subfolder inside incoming
    with pytest.raises(sd.DeployError):
        sd.validate_request(_base_request(root, archive=str(incoming / "sub" / "a.tar.gz")), root)

    # Path traversal out of incoming
    with pytest.raises(sd.DeployError):
        sd.validate_request(_base_request(root, archive=f"{incoming}/../a.tar.gz"), root)

    # Missing key
    incomplete = _base_request(root)
    del incomplete["container"]
    with pytest.raises(sd.DeployError):
        sd.validate_request(incomplete, root)


@pytest.mark.parametrize(
    "bad_id",
    [
        "../other",
        "20261223-120000-pull-abcd/../../etc",
        "20261223-120000-other-abcd",
        "20261223-120000-pull-ABCD",
        "20261223-120000-pull-abcd\n",
        "",
    ],
)
def test_cli_rejects_bad_job_ids_with_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_id: str,
) -> None:
    rc = sd.main(["--root", str(tmp_path / "rr"), "show", bad_id])
    assert rc == 2
    assert "Error:" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 2. Exact argv, cwd, and clean environment per kind
# ---------------------------------------------------------------------------


@requires_posix
def test_pull_argv_cwd_and_strips_mayos_env(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "pull-1.tar.gz")
    clock = FakeClock()

    view = store.create_job(_base_request(root, kind="pull", archive=str(archive)), clock.now())
    job_id = view["id"]
    jdir = store.job_dir(job_id)

    executor = RecordingExecutor()
    docker = FakeDockerBackend(log_lines=[])
    inherited_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/deploy",
        "MAYOS_SERVER_ROOT": "/opt/mayos",
        "MAYOS_REQUIRED_CHECKS": "lint",
        "MAYOS_CHECK_RUNS_URL": "https://api.example.invalid",
        "MAYOS_PULL_IMAGE_ENV": "/opt/img.env",
        "MAYOS_DEPLOY_HOST": "203.0.113.10",
    }

    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=docker,
        clock=clock,
        base_env=inherited_env,
    )
    worker.run_job(job_id)

    assert len(executor.calls) == 1
    argv, cwd, env, capture = executor.calls[0]
    assert argv == ("bash", str(jdir / "src" / "deploy" / "deploy_server.sh"), "pull", COMMIT_A)
    assert cwd == jdir / "src"
    assert capture is False
    assert not any(k.startswith("MAYOS_") for k in env)
    assert env["HOME"] == "/home/deploy"

    final = store.show_view(job_id, clock.now())
    assert final["status"] == "finished"
    assert final["result"] == "succeeded"
    assert final["exit_code"] == 0
    assert final["archive_name"] == "pull-1.tar.gz"
    assert not (jdir / "src").exists()
    assert not (jdir / "bin").exists()
    assert not archive.exists()


@requires_posix
def test_rollback_argv_cwd_env_and_ssh_wrapper_creation(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "rb-1.tar.gz")
    clock = FakeClock()

    view = store.create_job(_base_request(root, kind="rollback", archive=str(archive)), clock.now())
    job_id = view["id"]
    jdir = store.job_dir(job_id)

    ssh_wrapper_seen: list[bool] = []

    def handler(
        argv: tuple[str, ...],
        cwd: Path,
        env: dict[str, str],
        out: Path,
        _cap: bool,
    ) -> tuple[int, str]:
        if argv[0] == "bash":
            ssh_wrapper_seen.append((jdir / "bin" / "ssh").is_file())
        return 0, ""

    executor = RecordingExecutor(handler=handler)
    inherited_env = {
        "PATH": "/usr/bin:/bin",
        "MAYOS_SERVER_ROOT": "/opt/mayos",
        "MAYOS_PULL_IMAGE_ENV": "/opt/img.env",
    }
    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=FakeDockerBackend(),
        clock=clock,
        base_env=inherited_env,
    )
    worker.run_job(job_id)

    assert len(executor.calls) == 2
    init_argv, init_cwd, init_env, _ = executor.calls[0]
    assert init_argv == ("git", "init", "--quiet")
    assert init_cwd == jdir / "src"
    assert not any(k.startswith("MAYOS_") for k in init_env)

    rb_argv, rb_cwd, rb_env, _ = executor.calls[1]
    assert rb_argv == (
        "bash",
        str(jdir / "src" / "deploy" / "deploy_server.sh"),
        "rollback",
        COMMIT_A,
    )
    assert rb_cwd == jdir / "src"
    assert [k for k in rb_env if k.startswith("MAYOS_")] == ["MAYOS_DEPLOY_HOST"]
    assert rb_env["MAYOS_DEPLOY_HOST"] == "localhost"
    assert rb_env["PATH"].startswith(f"{jdir / 'bin'}{os.pathsep}")
    assert ssh_wrapper_seen == [True]
    assert not (jdir / "bin").exists()
    assert not (jdir / "src").exists()


@requires_posix
def test_staging_argv_tag_format_and_clean_env(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(
        root,
        "stg-1.tar.gz",
        files={
            "deploy/staging_server.bash": "#!/bin/bash\necho ok\n",
            "app.py": "print('hi')\n",
        },
    )
    clock = FakeClock(datetime(2026, 12, 23, 14, 15, 16, tzinfo=UTC))
    view = store.create_job(_base_request(root, kind="staging", archive=str(archive)), clock.now())
    job_id = view["id"]
    jdir = store.job_dir(job_id)

    upload_dir = "/opt/mayos/state/staging/upload.abc123XYZ"
    copied_calls: list[tuple[Path, Path]] = []

    def fake_copy(src: Path, dst: Path) -> None:
        copied_calls.append((src, dst))

    def handler(
        argv: tuple[str, ...],
        _cwd: Path,
        _env: dict[str, str],
        _out: Path,
        _cap: bool,
    ) -> tuple[int, str]:
        if argv[-1] == "prepare":
            return 0, f"preparing...\n{upload_dir}\n"
        return 0, ""

    executor = RecordingExecutor(handler=handler)
    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=FakeDockerBackend(),
        clock=clock,
        base_env={"PATH": "/usr/bin", "MAYOS_SECRET": "x"},
        copy_contents_fn=fake_copy,
        path_exists_fn=lambda _p: True,
    )
    worker.run_job(job_id)

    assert len(executor.calls) == 2
    prep_argv, prep_cwd, prep_env, prep_cap = executor.calls[0]
    assert prep_argv == ("bash", str(jdir / "src" / "deploy" / "staging_server.bash"), "prepare")
    assert prep_cwd == jdir / "src"
    assert prep_cap is True
    assert not any(k.startswith("MAYOS_") for k in prep_env)

    assert copied_calls == [(jdir / "src", Path(upload_dir))]

    up_argv, up_cwd, up_env, _ = executor.calls[1]
    assert up_argv[:4] == (
        "bash",
        str(jdir / "src" / "deploy" / "staging_server.bash"),
        "up",
        upload_dir,
    )
    assert up_argv[5] == COMMIT_A
    tag = up_argv[4]
    prefix, rand_part = tag.rsplit("-", 1)
    assert prefix == f"{COMMIT_A[:12]}-20261223141516"
    assert 1 <= int(rand_part) <= 32767
    assert up_cwd == jdir / "src"
    assert not any(k.startswith("MAYOS_") for k in up_env)
    assert store.show_view(job_id, clock.now())["result"] == "succeeded"


# ---------------------------------------------------------------------------
# 3. Staging: invalid upload folder refused, cleanup on failure
# ---------------------------------------------------------------------------


@requires_posix
def test_staging_refuses_wrong_upload_folder_without_cleanup(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "stg-bad.tar.gz")
    clock = FakeClock()
    view = store.create_job(_base_request(root, kind="staging", archive=str(archive)), clock.now())

    executor = RecordingExecutor(handler=lambda *_a: (0, "/tmp/not-staging-dir\n"))
    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=FakeDockerBackend(),
        clock=clock,
        path_exists_fn=lambda _p: True,
    )
    worker.run_job(view["id"])

    assert len(executor.calls) == 1  # only prepare, never copy/up/cleanup
    final = store.show_view(view["id"], clock.now())
    assert final["result"] == "failed"
    assert "invalid staging upload folder" in (final["reason"] or "").lower()


@requires_posix
def test_staging_runs_cleanup_after_up_failure(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "stg-fail.tar.gz")
    clock = FakeClock()
    view = store.create_job(_base_request(root, kind="staging", archive=str(archive)), clock.now())
    upload_dir = "/opt/mayos/state/staging/upload.fail99"

    def handler(
        argv: tuple[str, ...],
        _cwd: Path,
        _env: dict[str, str],
        out: Path,
        _cap: bool,
    ) -> tuple[int, str]:
        if argv[2] == "prepare":
            return 0, f"{upload_dir}\n"
        if argv[2] == "up":
            with out.open("a", encoding="utf-8") as fh:
                fh.write("health check failed on staging\n")
            return 1, ""
        if argv[2] == "cleanup":
            with out.open("a", encoding="utf-8") as fh:
                fh.write("cleaned up staging upload\n")
            return 0, ""
        return 1, ""

    executor = RecordingExecutor(handler=handler)
    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=FakeDockerBackend(),
        clock=clock,
        copy_contents_fn=lambda _s, _d: None,
        path_exists_fn=lambda p: str(p) == upload_dir,
    )
    worker.run_job(view["id"])

    assert [call[0][2] for call in executor.calls] == ["prepare", "up", "cleanup"]
    assert executor.calls[2][0][3] == upload_dir
    final = store.show_view(view["id"], clock.now())
    assert final["result"] == "failed"
    assert final["reason"] == "health check failed on staging"


# ---------------------------------------------------------------------------
# 4. SSH wrapper & rollback end to end with real bash on Linux
# ---------------------------------------------------------------------------


@requires_posix
def test_ssh_wrapper_quoting_stdin_and_target_refusal(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    ssh_path = sd._write_ssh_wrapper(bin_dir)

    # Spaces, quotes, and stdin passed through as real ssh would deliver them.
    res = subprocess.run(
        [
            str(ssh_path),
            "deploy@localhost",
            "printf '%s|%s|' 'hello world' \"quoted val\"; cat",
        ],
        input="line from stdin\n",
        capture_output=True,
        text=True,
        shell=False,
    )
    assert res.returncode == 0
    assert res.stdout == "hello world|quoted val|line from stdin\n"

    # Multiple arguments joined with spaces like real ssh.
    res_join = subprocess.run(
        [str(ssh_path), "deploy@localhost", "echo", "alpha", "beta"],
        capture_output=True,
        text=True,
        shell=False,
    )
    assert res_join.returncode == 0
    assert res_join.stdout.strip() == "alpha beta"

    # Non-localhost target is refused.
    res_bad = subprocess.run(
        [str(ssh_path), "deploy@203.0.113.10", "echo nope"],
        capture_output=True,
        text=True,
        shell=False,
    )
    assert res_bad.returncode == 1
    assert "Refusing SSH target" in res_bad.stderr


@requires_posix
def test_rollback_end_to_end_with_heredoc_ssh_script(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    marker_file = tmp_path / "rollback-ran.txt"

    fake_script = (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        'cmd="$1"\n'
        'commit="$2"\n'
        'target="deploy@${MAYOS_DEPLOY_HOST}"\n'
        'test -d .git\n'
        f'ssh "$target" "cat > {marker_file}" <<EOF\n'
        'cmd=$cmd commit=$commit host=$MAYOS_DEPLOY_HOST\n'
        "EOF\n"
        'echo "Rollback finished for $commit"\n'
    )
    archive = _make_archive(root, "rb-e2e.tar.gz", files={"deploy/deploy_server.sh": fake_script})
    clock = FakeClock()
    view = store.create_job(
        _base_request(root, kind="rollback", commit=COMMIT_B, archive=str(archive)),
        clock.now(),
    )

    worker = sd.DeployWorker(
        store,
        executor=sd.SubprocessCommandExecutor(),
        docker=FakeDockerBackend(),
        clock=clock,
    )
    worker.run_job(view["id"])

    final = store.show_view(view["id"], clock.now())
    assert final["status"] == "finished"
    assert final["result"] == "succeeded"
    assert final["exit_code"] == 0
    assert f"Rollback finished for {COMMIT_B}" in final["output_tail"]
    assert marker_file.read_text(encoding="utf-8").strip() == (
        f"cmd=rollback commit={COMMIT_B} host=localhost"
    )


# ---------------------------------------------------------------------------
# 5. Lock: second start refused, race handled, free after end, not inherited
# ---------------------------------------------------------------------------


@requires_posix
def test_lock_refuses_second_start_and_handles_worker_race(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    clock = FakeClock()
    a1 = _make_archive(root, "a1.tar.gz")
    a2 = _make_archive(root, "a2.tar.gz")

    v1 = store.create_job(_base_request(root, archive=str(a1)), clock.now())
    held_fd = sd.acquire_nonblocking_lock(store.deploy_lock_path)
    assert held_fd is not None
    try:
        # start refuses while lock is held and names running job id.
        expected_msg = f"Another release job is running \\({v1['id']}\\)"
        with pytest.raises(sd.DeployError, match=expected_msg):
            store.create_job(_base_request(root, archive=str(a2)), clock.now())

        # Simulate concurrent start race: job 2 already created before lock acquired.
        v2_id = "20261223-120001-pull-beef"
        jdir2 = store.job_dir(v2_id)
        jdir2.mkdir(parents=True)
        sd._atomic_write_json(jdir2 / "request.json", _base_request(root, archive=str(a2)))
        sd._atomic_write_json(
            jdir2 / "state.json",
            {
                "id": v2_id,
                "kind": "pull",
                "commit": COMMIT_A,
                "container": "mayos-api",
                "archive_name": a2.name,
                "status": "starting",
                "result": None,
                "created_at": sd.format_utc(clock.now()),
                "started_at": None,
                "finished_at": None,
                "exit_code": None,
                "reason": None,
                "baseline": None,
            },
        )
        worker2 = sd.DeployWorker(
            store,
            executor=RecordingExecutor(),
            docker=FakeDockerBackend(),
            clock=clock,
        )
        worker2.run_job(v2_id)

        v2_final = store.read_state(v2_id)
        assert v2_final["status"] == "finished"
        assert v2_final["result"] == "failed"
        assert "Another release job is running" in (v2_final["reason"] or "")
        assert v1["id"] in (v2_final["reason"] or "")
    finally:
        sd.release_lock_fd(held_fd)

    assert not sd.is_file_locked(store.deploy_lock_path)


@requires_posix
def test_lock_not_inherited_by_child_process(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    clock = FakeClock()
    pid_file = tmp_path / "child.pid"

    # Script spawns a background sleeper that outlives the deploy script briefly;
    # if the lock fd leaked to the sleeper, deploy.lock would remain held after worker exits.
    fake_script = (
        "#!/bin/bash\n"
        "sleep 5 </dev/null >/dev/null 2>&1 &\n"
        f'echo $! > "{pid_file}"\n'
        "exit 0\n"
    )
    archive = _make_archive(root, "fd-test.tar.gz", files={"deploy/deploy_server.sh": fake_script})
    view = store.create_job(_base_request(root, archive=str(archive)), clock.now())

    worker = sd.DeployWorker(
        store,
        executor=sd.SubprocessCommandExecutor(),
        docker=FakeDockerBackend(),
        clock=clock,
    )
    try:
        worker.run_job(view["id"])
        assert not sd.is_file_locked(store.deploy_lock_path)
    finally:
        if pid_file.is_file():
            with contextlib.suppress(ValueError, OSError):
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                os.kill(child_pid, 15)


# ---------------------------------------------------------------------------
# 6. Interrupted job detection
# ---------------------------------------------------------------------------


@requires_posix
def test_interrupted_job_recognised_and_fresh_starting_job_not_marked(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    clock = FakeClock()

    a1 = _make_archive(root, "fresh.tar.gz")
    v_fresh = store.create_job(_base_request(root, archive=str(a1)), clock.now())

    # 10 seconds later (<= 15s): fresh starting job is NOT marked interrupted.
    clock.advance(10)
    shown_fresh = store.show_view(v_fresh["id"], clock.now())
    assert shown_fresh["status"] == "starting"
    assert shown_fresh["result"] is None

    # 6 more seconds (total 16s > 15s) with lock free: marked interrupted.
    clock.advance(6)
    shown_interrupted = store.show_view(v_fresh["id"], clock.now())
    assert shown_interrupted["status"] == "finished"
    assert shown_interrupted["result"] == "interrupted"
    assert shown_interrupted["reason"] == sd.INTERRUPTED_REASON


# ---------------------------------------------------------------------------
# 7. Error signatures and privacy
# ---------------------------------------------------------------------------


def test_collect_error_signatures_all_formats_and_chained_tracebacks() -> None:
    secret_player = "Zorblax_Player_98765"
    secret_msg = "private inventory token xyzzy-999"
    lines = [
        f"2026-12-23 09:18:35,687 - mayos.database.manager - INFO - {secret_player} logged in",
        f"2026-12-23 09:18:35,688 - mayos.database.manager - WARNING - {secret_msg}",
        f"2026-12-23 09:18:35,689 - mayos.database.manager - ERROR - failed for {secret_player}",
        f"2026-12-23 09:18:36,001 - mayos.database.manager - CRITICAL - fatal {secret_msg}",
        f"2026-12-23 09:18:36,100 - bad/logger!name - ERROR - {secret_player}",
        f"ERROR:    Exception in ASGI application for {secret_player}",
        f"CRITICAL:   Server crashed {secret_msg}",
        "Traceback (most recent call last):",
        '  File "/app/main.py", line 10, in handle',
        f'    raise ValueError("{secret_player} {secret_msg}")',
        f"ValueError: {secret_player} {secret_msg}",
        "",
        "During handling of the above exception, another exception occurred:",
        "",
        "Traceback (most recent call last):",
        '  File "/app/api.py", line 42, in endpoint',
        "    process()",
        "RuntimeError",
        "Traceback (most recent call last):",
        "  File 'x.py', line 1",
        "not a valid exception line with spaces",
    ]

    counts = sd.collect_error_signatures(lines)
    assert counts == {
        "ERROR mayos.database.manager": 1,
        "CRITICAL mayos.database.manager": 1,
        "ERROR unknown": 1,
        "ERROR uvicorn": 1,
        "CRITICAL uvicorn": 1,
        "EXCEPTION ValueError": 1,
        "EXCEPTION RuntimeError": 1,
        "EXCEPTION unknown": 1,
    }
    serialized = json.dumps(counts)
    assert secret_player not in serialized
    assert secret_msg not in serialized


@requires_posix
def test_log_messages_never_appear_in_state_or_health_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret_player = "Player_Confidential_42"
    secret_text = "secret-balance-payload-777"
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "priv.tar.gz")
    clock = FakeClock()

    docker = FakeDockerBackend(
        log_lines=[
            f"2026-12-23 09:18:35,687 - mayos.auth - ERROR - {secret_player} {secret_text}",
            "Traceback (most recent call last):",
            "  File 'a.py', line 1",
            f"KeyError: {secret_player} {secret_text}",
        ]
    )
    view = store.create_job(_base_request(root, archive=str(archive)), clock.now())
    worker = sd.DeployWorker(store, executor=RecordingExecutor(), docker=docker, clock=clock)
    worker.run_job(view["id"])

    state_text = (store.job_dir(view["id"]) / "state.json").read_text(encoding="utf-8")
    assert secret_player not in state_text
    assert secret_text not in state_text

    # Now add a new error for health check
    docker.log_lines.append(
        f"2026-12-23 09:20:00,000 - mayos.billing - ERROR - {secret_player} {secret_text}"
    )
    rc = sd.main(
        [
            "--root",
            str(root),
            "health",
            "--container",
            "mayos-api",
            "--since",
            "2026-12-23T09:15:00Z",
            "--baseline-job",
            view["id"],
        ],
        docker=docker,
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert secret_player not in captured.out
    assert secret_text not in captured.out
    assert secret_player not in captured.err
    assert secret_text not in captured.err

    health = json.loads(captured.out)
    assert health["new_errors"] == [{"signature": "ERROR mayos.billing", "count": 1}]
    assert health["known_errors"] == 2


# ---------------------------------------------------------------------------
# 8. Baseline null vs present and health errors
# ---------------------------------------------------------------------------


@requires_posix
def test_baseline_null_and_health_without_baseline(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "nobase.tar.gz")
    clock = FakeClock()

    failing_docker = FakeDockerBackend(logs_error=sd.DeployError("container missing"))
    view = store.create_job(_base_request(root, archive=str(archive)), clock.now())
    worker = sd.DeployWorker(
        store,
        executor=RecordingExecutor(),
        docker=failing_docker,
        clock=clock,
    )
    worker.run_job(view["id"])

    final = store.show_view(view["id"], clock.now())
    assert final["baseline"] is None

    # With null baseline, every signature counts as new_errors.
    live_docker = FakeDockerBackend(
        log_lines=["ERROR:    boom", "2026-12-23 12:01:00,000 - mayos.api - ERROR - fail"]
    )
    health = sd.check_health(
        store,
        live_docker,
        container="mayos-api",
        since="2026-12-23T12:00:00Z",
        baseline_job=view["id"],
    )
    assert health["running"] is True
    assert health["restarts"] == 0
    assert health["known_errors"] == 0
    assert health["new_errors"] == [
        {"signature": "ERROR mayos.api", "count": 1},
        {"signature": "ERROR uvicorn", "count": 1},
    ]


def test_health_rejects_bad_iso_and_docker_failure(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc_bad_iso = sd.main(
        [
            "--root",
            str(tmp_path / "rr"),
            "health",
            "--container",
            "mayos-api",
            "--since",
            "not-an-iso-time",
        ],
        docker=FakeDockerBackend(),
    )
    assert rc_bad_iso == 2
    assert "Invalid ISO timestamp" in capsys.readouterr().err

    rc_docker = sd.main(
        [
            "--root",
            str(tmp_path / "rr"),
            "health",
            "--container",
            "mayos-api",
            "--since",
            "2026-12-23T12:00:00Z",
        ],
        docker=FakeDockerBackend(inspect_error=sd.DeployError("docker down")),
    )
    assert rc_docker == 2
    assert "docker down" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 9. Review fixes: transient lock retries, slow start, late worker, exception reason
# ---------------------------------------------------------------------------


@requires_posix
def test_worker_and_create_job_survive_transient_lock_probe(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)

    # Part A: create_job retries when lock looks transiently held with no active job.
    a1 = _make_archive(root, "probe-create.tar.gz")
    held_fd = sd.acquire_nonblocking_lock(store.deploy_lock_path)
    assert held_fd is not None

    def release_on_second_sleep(clk: FakeClock, _secs: float) -> None:
        nonlocal held_fd
        if len(clk.sleeps) == 2 and held_fd is not None:
            sd.release_lock_fd(held_fd)
            held_fd = None

    create_clock = FakeClock(on_sleep=release_on_second_sleep)
    try:
        view = store.create_job(
            _base_request(root, archive=str(a1)),
            create_clock.now(),
            clock=create_clock,
        )
    finally:
        if held_fd is not None:
            sd.release_lock_fd(held_fd)
    assert view["status"] == "starting"
    assert len(create_clock.sleeps) == 2

    # Part B: DeployWorker.run_job retries for up to 5s (every 0.25s) on transient lock.
    probe_fd = sd.acquire_nonblocking_lock(store.deploy_lock_path)
    assert probe_fd is not None

    def release_on_third_sleep(clk: FakeClock, _secs: float) -> None:
        nonlocal probe_fd
        if len(clk.sleeps) == 3 and probe_fd is not None:
            sd.release_lock_fd(probe_fd)
            probe_fd = None

    worker_clock = FakeClock(on_sleep=release_on_third_sleep)
    worker = sd.DeployWorker(
        store,
        executor=RecordingExecutor(),
        docker=FakeDockerBackend(),
        clock=worker_clock,
    )
    try:
        worker.run_job(view["id"])
    finally:
        if probe_fd is not None:
            sd.release_lock_fd(probe_fd)

    assert worker_clock.sleeps == [0.25, 0.25, 0.25]
    assert store.show_view(view["id"], worker_clock.now())["result"] == "succeeded"


@requires_posix
def test_start_job_returns_starting_view_after_10s_without_raising(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "slow-start.tar.gz")
    clock = FakeClock()

    view = sd.start_job(
        store,
        _base_request(root, archive=str(archive)),
        clock=clock,
        spawn_worker_fn=lambda _root, _jid: None,
    )
    assert view["status"] == "starting"
    assert view["result"] is None
    assert archive.is_file()
    assert sum(clock.sleeps) >= sd.START_WAIT_SECONDS


@requires_posix
def test_late_worker_does_not_run_already_finished_job(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "late-worker.tar.gz")
    clock = FakeClock()

    view = store.create_job(_base_request(root, archive=str(archive)), clock.now())
    job_id = view["id"]

    # Job becomes interrupted before the late worker runs.
    clock.advance(20)
    interrupted = store.show_view(job_id, clock.now())
    assert interrupted["status"] == "finished"
    assert interrupted["result"] == "interrupted"

    executor = RecordingExecutor()
    worker = sd.DeployWorker(
        store,
        executor=executor,
        docker=FakeDockerBackend(),
        clock=clock,
    )
    worker.run_job(job_id)

    assert executor.calls == []
    assert not archive.exists()
    assert not sd.is_file_locked(store.deploy_lock_path)
    after = store.read_state(job_id)
    assert after["status"] == "finished"
    assert after["result"] == "interrupted"
    assert after["reason"] == sd.INTERRUPTED_REASON


@requires_posix
def test_exception_text_is_kept_as_reason_even_when_output_exists(tmp_path: Path) -> None:
    root = tmp_path / "rr"
    store = sd.DeployStore(root)
    archive = _make_archive(root, "exc-reason.tar.gz")
    clock = FakeClock()

    view = store.create_job(_base_request(root, archive=str(archive)), clock.now())
    job_id = view["id"]

    def failing_handler(
        _argv: tuple[str, ...],
        _cwd: Path,
        _env: dict[str, str],
        out: Path,
        _cap: bool,
    ) -> tuple[int, str]:
        with out.open("a", encoding="utf-8") as fh:
            fh.write("earlier harmless output line\n")
        raise RuntimeError("real failure from executor")

    worker = sd.DeployWorker(
        store,
        executor=RecordingExecutor(handler=failing_handler),
        docker=FakeDockerBackend(),
        clock=clock,
    )
    worker.run_job(job_id)

    final = store.show_view(job_id, clock.now())
    assert final["status"] == "finished"
    assert final["result"] == "failed"
    assert final["reason"] == "real failure from executor"

