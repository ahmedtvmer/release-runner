"""Unit tests for release_runner.server_queue."""

from __future__ import annotations

import json
import os
import tarfile
import threading
import types
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from release_runner import server_queue as sq

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
OK_DISK = 50 * 1024 * 1024 * 1024  # 50 GiB
LOW_DISK = 5 * 1024 * 1024 * 1024  # 5 GiB


class FakeClock:
    """Deterministic clock and sleep double that never really sleeps."""

    def __init__(
        self,
        start: datetime | None = None,
        on_sleep: Callable[[FakeClock, float], None] | None = None,
    ) -> None:
        self._now = start or datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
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


class FakeContainerHandle:
    """Scriptable fake container handle for polling tests."""

    def __init__(
        self,
        *,
        on_poll: Callable[[int], int | None],
        kill_exit_code: int = 137,
    ) -> None:
        self._on_poll = on_poll
        self._kill_exit_code = kill_exit_code
        self._poll_count = 0
        self._exit_code: int | None = None
        self.killed = False

    def mark_killed(self) -> None:
        self.killed = True
        if self._exit_code is None:
            self._exit_code = self._kill_exit_code

    def poll(self) -> int | None:
        if self._exit_code is not None:
            return self._exit_code
        self._poll_count += 1
        rc = self._on_poll(self._poll_count)
        if rc is not None:
            self._exit_code = rc
        return self._exit_code

    def wait(self, timeout: float | None = None) -> int:
        if self._exit_code is None:
            self._exit_code = self._kill_exit_code if self.killed else 0
        return self._exit_code


class FakeDockerClient:
    """In-memory fake Docker wrapper implementing ``sq.DockerClient``."""

    def __init__(
        self,
        run_factory: Callable[[tuple[str, ...], Path, tuple[int, ...]], FakeContainerHandle]
        | None = None,
    ) -> None:
        self.run_factory = run_factory
        self.started_runs: list[tuple[tuple[str, ...], Path, tuple[int, ...]]] = []
        self.handles: dict[str, FakeContainerHandle] = {}
        self.killed: list[str] = []
        self.removed: list[str] = []
        self.cleaned: list[tuple[Path, str]] = []
        self.inspect_map: dict[str, sq.ContainerInspect] = {}
        self.cleanup_should_fail = False

    def start_run(
        self,
        docker_args: Sequence[str],
        output_path: Path,
        *,
        pass_fds: tuple[int, ...] = (),
    ) -> FakeContainerHandle:
        args = tuple(docker_args)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.touch(exist_ok=True)
        self.started_runs.append((args, output_path, pass_fds))
        name = _extract_flag_value(args, "--name")
        if self.run_factory is not None:
            handle = self.run_factory(args, output_path, pass_fds)
        else:
            handle = FakeContainerHandle(on_poll=lambda _n: 0)
        if name:
            self.handles[name] = handle
            self.inspect_map.setdefault(
                name,
                sq.ContainerInspect(container_id=f"cid-{name}", oom_killed=False),
            )
        return handle

    def kill(self, container_name: str) -> bool:
        self.killed.append(container_name)
        handle = self.handles.get(container_name)
        if handle is not None:
            handle.mark_killed()
        return True

    def rm_force(self, container_name: str) -> bool:
        self.removed.append(container_name)
        return True

    def inspect(self, container_name: str) -> sq.ContainerInspect:
        return self.inspect_map.get(container_name, sq.ContainerInspect())

    def cleanup_dirs(self, run_dir: Path, image: str) -> bool:
        self.cleaned.append((run_dir, image))
        if self.cleanup_should_fail:
            return False
        for name in ("src", "tmp"):
            target = run_dir / name
            if target.exists():
                for child in sorted(target.rglob("*"), reverse=True):
                    if child.is_file() or child.is_symlink():
                        child.unlink()
                    elif child.is_dir():
                        child.rmdir()
                target.rmdir()
        return True


def _extract_flag_value(args: Sequence[str], flag: str) -> str:
    for idx, item in enumerate(args):
        if item == flag and idx + 1 < len(args):
            return args[idx + 1]
    return ""


def _extract_mount_host(args: Sequence[str], container_mount: str) -> Path:
    suffix = f":{container_mount}"
    for idx, item in enumerate(args):
        if item == "-v" and idx + 1 < len(args) and args[idx + 1].endswith(suffix):
            return Path(args[idx + 1].removesuffix(suffix))
    raise AssertionError(f"Mount {container_mount} not found in {args}")


def _make_archive(incoming_dir: Path, name: str = "code.tar.gz") -> str:
    incoming_dir.mkdir(parents=True, exist_ok=True)
    archive_path = incoming_dir / name
    src_file = incoming_dir / f".tmp-{name}.py"
    src_file.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    try:
        with tarfile.open(archive_path, "w:gz") as tf:
            tf.add(src_file, arcname="tests/test_sample.py")
    finally:
        src_file.unlink()
    return name


def _base_request(
    tmp_path: Path,
    *,
    label: str = "smoke",
    owner: str = "alice",
    commit: str = COMMIT_A,
    kind: str = "python",
    full: bool = False,
    tests: list[str] | None = None,
    archive: str = "code.tar.gz",
    lock_path: Path | None = None,
    image: str = "registry.invalid/mayos:v1",
    image_tag_file: str | None = None,
) -> dict[str, Any]:
    if tests is None:
        tests = [] if full else ["tests/test_sample.py"]
    return {
        "label": label,
        "owner": owner,
        "commit": commit,
        "kind": kind,
        "full": full,
        "tests": tests,
        "archive": archive,
        "lock_path": str(lock_path or (tmp_path / "test.lock")),
        "image": image,
        "image_tag_file": image_tag_file,
    }


def _write_jsonl(path: Path, events: Sequence[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for event in events:
            fh.write(json.dumps(event) + "\n")


# ---------------------------------------------------------------------------
# 1. Request validation, path tricks, option-like test names, and bad ids
# ---------------------------------------------------------------------------


def test_validate_request_accepts_valid_python_and_app(tmp_path: Path) -> None:
    py_req = _base_request(
        tmp_path,
        tests=["tests/unit/test_auth.py::TestAuth::test_login[case-1, 2]"],
    )
    cleaned = sq.validate_request(py_req)
    assert cleaned["kind"] == "python"
    assert cleaned["tests"] == ["tests/unit/test_auth.py::TestAuth::test_login[case-1, 2]"]

    app_req = _base_request(
        tmp_path,
        kind="app",
        tests=["test/widgets/home_test.dart"],
        image="registry.invalid/mayos-app",
        image_tag_file=str(tmp_path / "image.env"),
    )
    cleaned_app = sq.validate_request(app_req)
    assert cleaned_app["kind"] == "app"
    assert cleaned_app["image_tag_file"] == str(tmp_path / "image.env")


@pytest.mark.parametrize(
    "overrides",
    [
        {"label": "-bad"},
        {"label": "bad/label"},
        {"label": "a" * 41},
        {"owner": "../root"},
        {"commit": "A" * 40},
        {"commit": "short"},
        {"kind": "node"},
        {"full": "yes"},
        {"full": True, "tests": ["tests/test_a.py"]},
        {"full": False, "tests": []},
        {"tests": ["-k", "tests/test_a.py"]},
        {"tests": ["--maxfail=1"]},
        {"tests": ["tests/../secret.py"]},
        {"tests": ["tests/a/../b.py"]},
        {"tests": ["other/test_a.py"]},
        {"kind": "app", "tests": ["test/../escape_test.dart"]},
        {"kind": "app", "tests": ["-r", "test/a_test.dart"]},
        {"kind": "app", "tests": ["tests/test_a.py"]},
        {"archive": "../evil.tar.gz"},
        {"archive": "sub/code.tar.gz"},
        {"archive": r"sub\code.tar.gz"},
        {"archive": ".."},
        {"lock_path": "relative/test.lock"},
        {"lock_path": "/var/../etc/lock"},
        {"image": "registry.invalid/mayos"},  # no tag and no image_tag_file
        {"image": "-v"},
        {"image_tag_file": "relative.env"},
    ],
)
def test_validate_request_rejects_bad_inputs(
    tmp_path: Path,
    overrides: dict[str, Any],
) -> None:
    req = _base_request(tmp_path)
    req.update(overrides)
    with pytest.raises(sq.QueueError):
        sq.validate_request(req)


@pytest.mark.parametrize(
    "bad_id",
    [
        "../other",
        "20261221-120000-label-abcd/../../etc",
        "not-a-valid-id",
        "20261221-120000-label-ZZZZ",
        "",
    ],
)
def test_cli_rejects_bad_run_ids_with_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    bad_id: str,
) -> None:
    rc_show = sq.main(["--root", str(tmp_path / "q"), "show", bad_id])
    err_show = capsys.readouterr().err
    assert rc_show == 2
    assert "Invalid run id" in err_show

    rc_stop = sq.main(["--root", str(tmp_path / "q"), "stop", bad_id, "--owner", "alice"])
    err_stop = capsys.readouterr().err
    assert rc_stop == 2
    assert "Invalid run id" in err_stop


def test_list_on_missing_root_creates_nothing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "does-not-exist"
    rc = sq.main(["--root", str(missing), "list", "--json"], disk_free_fn=lambda _p: OK_DISK)
    assert rc == 0
    assert not missing.exists()
    payload = json.loads(capsys.readouterr().out)
    assert payload == {"runs": [], "worker_alive": False, "free_bytes": OK_DISK}


# ---------------------------------------------------------------------------
# 2. Ordering: short run enqueued while waiting for lock goes before full run
# ---------------------------------------------------------------------------


def test_short_run_enqueued_while_waiting_for_lock_goes_before_full_run(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    lock_path = tmp_path / "shared.lock"
    clock = FakeClock()

    _make_archive(store.incoming_dir, "full.tar.gz")
    full_view = store.enqueue(
        _base_request(tmp_path, label="full-suite", full=True, archive="full.tar.gz",
                      lock_path=lock_path),
        clock.now(),
    )

    # Hold the external test lock so the worker must wait.
    external_fd = sq.acquire_nonblocking_lock(lock_path)
    assert external_fd is not None
    short_id_holder: list[str] = []

    def on_sleep(clk: FakeClock, _secs: float) -> None:
        nonlocal external_fd
        if len(clk.sleeps) == 1:
            # Verify the waiting run shows waiting_for == "test lock".
            assert store.show_view(full_view["id"])["waiting_for"] == "test lock"
            _make_archive(store.incoming_dir, "short.tar.gz")
            short_view = store.enqueue(
                _base_request(
                    tmp_path,
                    label="quick",
                    full=False,
                    tests=["tests/test_sample.py"],
                    archive="short.tar.gz",
                    lock_path=lock_path,
                ),
                clk.now(),
            )
            short_id_holder.append(short_view["id"])
        elif len(clk.sleeps) == 2 and external_fd is not None:
            sq.release_lock_fd(external_fd)
            external_fd = None

    clock.on_sleep = on_sleep
    started_order: list[str] = []

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        pass_fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        name = _extract_flag_value(args, "--name")
        started_order.append(name.removeprefix("rr-"))
        assert len(pass_fds) == 1
        report_dir = _extract_mount_host(args, "/rr-report")
        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    try:
        worker.run_forever()
    finally:
        if external_fd is not None:
            sq.release_lock_fd(external_fd)

    assert len(short_id_holder) == 1
    assert started_order == [short_id_holder[0], full_view["id"]]


# ---------------------------------------------------------------------------
# 3. External lock prevents start, and lock is released between runs
# ---------------------------------------------------------------------------


def test_lock_held_externally_blocks_start_and_releases_between_runs(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    lock_path = tmp_path / "shared.lock"
    clock = FakeClock()

    _make_archive(store.incoming_dir, "r1.tar.gz")
    _make_archive(store.incoming_dir, "r2.tar.gz")
    v1 = store.enqueue(
        _base_request(tmp_path, label="run1", archive="r1.tar.gz", lock_path=lock_path),
        clock.now(),
    )
    clock.advance(1)
    v2 = store.enqueue(
        _base_request(tmp_path, label="run2", archive="r2.tar.gz", lock_path=lock_path),
        clock.now(),
    )

    # First: with external lock held and limited wait cycles, nothing starts.
    ext_fd = sq.acquire_nonblocking_lock(lock_path)
    assert ext_fd is not None
    docker = FakeDockerClient()
    worker_blocked = sq.QueueWorker(
        store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK, max_wait_cycles=2
    )
    try:
        worker_blocked.run_forever()
        assert docker.started_runs == []
        assert store.show_view(v1["id"])["status"] == "waiting"
        assert store.show_view(v1["id"])["waiting_for"] == "test lock"
    finally:
        sq.release_lock_fd(ext_fd)

    # Next: release lock and verify lock is held during each run and released between runs.
    lock_states_during_run: list[bool] = []
    lock_released_after_run: list[bool] = []

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        pass_fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        assert len(pass_fds) == 1
        # Lock must be held right now.
        lock_states_during_run.append(sq.is_file_locked(lock_path))
        report_dir = _extract_mount_host(args, "/rr-report")
        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    # Observe lock release by hooking acquire_nonblocking_lock or checking after run_forever.
    orig_release = sq.release_lock_fd

    def spy_release(fd: int) -> None:
        orig_release(fd)
        if not sq.is_file_locked(lock_path):
            lock_released_after_run.append(True)

    docker2 = FakeDockerClient(run_factory=run_factory)
    worker2 = sq.QueueWorker(store, docker2, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sq, "release_lock_fd", spy_release)
        worker2.run_forever()

    assert lock_states_during_run == [True, True]
    assert len(lock_released_after_run) >= 2
    assert not sq.is_file_locked(lock_path)
    assert store.show_view(v1["id"])["result"] == "passed"
    assert store.show_view(v2["id"])["result"] == "passed"


# ---------------------------------------------------------------------------
# 4. Stall guard: idle stopped, busy silent not stopped, unreadable CPU safe
# ---------------------------------------------------------------------------


def test_stall_guard_stops_idle_run_and_starts_next_run(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    lock_path = tmp_path / "shared.lock"
    clock = FakeClock()

    _make_archive(store.incoming_dir, "stalled.tar.gz")
    _make_archive(store.incoming_dir, "next.tar.gz")
    v_stall = store.enqueue(
        _base_request(tmp_path, label="stalled", archive="stalled.tar.gz", lock_path=lock_path),
        clock.now(),
    )
    clock.advance(1)
    v_next = store.enqueue(
        _base_request(tmp_path, label="next", archive="next.tar.gz", lock_path=lock_path),
        clock.now(),
    )

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        name = _extract_flag_value(args, "--name")
        report_dir = _extract_mount_host(args, "/rr-report")
        if name == f"rr-{v_stall['id']}":
            def on_poll(poll_no: int) -> int | None:
                if poll_no == 1:
                    _write_jsonl(
                        report_dir / "events.jsonl",
                        [
                            {"event": "session_start"},
                            {"event": "collection_finish", "total": 2},
                            {"event": "test_done", "nodeid": "tests/test_sample.py::test_first",
                             "outcome": "passed", "message": ""},
                        ],
                    )
                return None  # stays hung forever until killed

            return FakeContainerHandle(on_poll=on_poll)

        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(
        store,
        docker,
        clock=clock,
        disk_free_fn=lambda _p: OK_DISK,
        cpu_usage_fn=lambda _cid: 50_000,  # constant CPU = 0% delta
    )
    worker.run_forever()

    stalled_view = store.show_view(v_stall["id"])
    assert stalled_view["status"] == "finished"
    assert stalled_view["result"] == "stopped"
    assert stalled_view["reason"] == (
        "No output and no CPU use for 10 minutes. "
        "Last finished test: tests/test_sample.py::test_first."
    )
    assert f"rr-{v_stall['id']}" in docker.killed

    next_view = store.show_view(v_next["id"])
    assert next_view["status"] == "finished"
    assert next_view["result"] == "passed"


def test_stall_guard_does_not_stop_busy_silent_run(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "busy.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="busy", archive="busy.tar.gz"),
        clock.now(),
    )

    # 150 polls * 5s = 750s (> 10 min) with no output after poll 1, but 10% CPU usage.
    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")

        def on_poll(poll_no: int) -> int | None:
            if poll_no == 1:
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [{"event": "session_start"}, {"event": "collection_finish", "total": 1}],
                )
            if poll_no >= 150:
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [
                        {"event": "test_done", "nodeid": "tests/test_sample.py::test_slow",
                         "outcome": "passed", "message": ""},
                        {"event": "session_finish", "exitstatus": 0},
                    ],
                )
                return 0
            return None

        return FakeContainerHandle(on_poll=on_poll)

    # 10% of one core = 100_000 usec per second
    def cpu_fn(_cid: str) -> int:
        return int(clock.monotonic() * 100_000)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(
        store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK, cpu_usage_fn=cpu_fn
    )
    worker.run_forever()

    final = store.show_view(view["id"])
    assert final["result"] == "passed"
    assert docker.killed == []


def test_stall_guard_never_stops_when_cpu_unreadable(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "nocpu.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="nocpu", archive="nocpu.tar.gz"),
        clock.now(),
    )

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")

        def on_poll(poll_no: int) -> int | None:
            if poll_no == 1:
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [{"event": "session_start"}, {"event": "collection_finish", "total": 1}],
                )
            if poll_no >= 140:
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [
                        {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                         "outcome": "passed", "message": ""},
                        {"event": "session_finish", "exitstatus": 0},
                    ],
                )
                return 0
            return None

        return FakeContainerHandle(on_poll=on_poll)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(
        store,
        docker,
        clock=clock,
        disk_free_fn=lambda _p: OK_DISK,
        cpu_usage_fn=lambda _cid: None,
    )
    worker.run_forever()

    final = store.show_view(view["id"])
    assert final["result"] == "passed"
    assert docker.killed == []
    summary = (store.run_dir(view["id"]) / "summary.txt").read_text(encoding="utf-8")
    assert summary.count("Could not read container CPU usage") == 1


# ---------------------------------------------------------------------------
# 5. Low disk before start and mid-run
# ---------------------------------------------------------------------------


def test_low_disk_before_start_blocks_until_space_returns(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "disk.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="disk-check", archive="disk.tar.gz"),
        clock.now(),
    )

    disk_bytes = [LOW_DISK]

    def on_sleep(clk: FakeClock, _secs: float) -> None:
        if len(clk.sleeps) == 1:
            assert store.show_view(view["id"])["waiting_for"] == "disk space"
            disk_bytes[0] = OK_DISK

    clock.on_sleep = on_sleep

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")
        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(
        store, docker, clock=clock, disk_free_fn=lambda _p: disk_bytes[0]
    )
    worker.run_forever()

    assert len(clock.sleeps) >= 1
    assert store.show_view(view["id"])["result"] == "passed"


def test_low_disk_mid_run_stops_container(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "mid.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="mid-disk", archive="mid.tar.gz"),
        clock.now(),
    )

    free_space = [OK_DISK]

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")

        def on_poll(poll_no: int) -> int | None:
            if poll_no == 1:
                _write_jsonl(report_dir / "events.jsonl", [{"event": "session_start"}])
                return None
            free_space[0] = LOW_DISK
            return None

        return FakeContainerHandle(on_poll=on_poll)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(
        store, docker, clock=clock, disk_free_fn=lambda _p: free_space[0]
    )
    worker.run_forever()

    final = store.show_view(view["id"])
    assert final["status"] == "finished"
    assert final["result"] == "stopped"
    assert "5.0 GiB" in (final["reason"] or "")
    assert f"rr-{view['id']}" in docker.killed


# ---------------------------------------------------------------------------
# 6. Stop: wrong owner refused, waiting run stopped, running run stopped
# ---------------------------------------------------------------------------


def test_stop_owner_check_and_waiting_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "wait.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="wait-stop", owner="alice", archive="wait.tar.gz"),
        clock.now(),
    )

    rc_wrong = sq.main(
        ["--root", str(root), "stop", view["id"], "--owner", "bob"],
        clock=clock,
        spawn_worker_fn=lambda _p: None,
    )
    assert rc_wrong == 2
    assert "Only the run owner (alice)" in capsys.readouterr().err

    rc_ok = sq.main(
        ["--root", str(root), "stop", view["id"], "--owner", "alice"],
        clock=clock,
        spawn_worker_fn=lambda _p: None,
    )
    assert rc_ok == 0
    final = store.show_view(view["id"])
    assert final["status"] == "finished"
    assert final["result"] == "stopped"
    assert "alice" in (final["reason"] or "")
    assert not (store.run_dir(view["id"]) / "source.tar.gz").exists()

    # Stopping an already finished run reports it cleanly with exit 0.
    rc_again = sq.main(
        ["--root", str(root), "stop", view["id"], "--owner", "alice"],
        clock=clock,
        spawn_worker_fn=lambda _p: None,
    )
    assert rc_again == 0
    assert "already finished" in capsys.readouterr().out


def test_stop_running_run_kills_container(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "active.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="active-stop", owner="alice", archive="active.tar.gz"),
        clock.now(),
    )

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")

        def on_poll(poll_no: int) -> int | None:
            if poll_no == 1:
                _write_jsonl(report_dir / "events.jsonl", [{"event": "session_start"}])
                msg, ensure_worker = store.stop_run(view["id"], "alice", clock.now())
                assert "Stop requested" in msg
                assert ensure_worker is True
            return None

        return FakeContainerHandle(on_poll=on_poll)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    worker.run_forever()

    final = store.show_view(view["id"])
    assert final["status"] == "finished"
    assert final["result"] == "stopped"
    assert final["reason"] == "Stopped by alice."
    assert f"rr-{view['id']}" in docker.killed
    assert not (store.run_dir(view["id"]) / "src").exists()
    assert not (store.run_dir(view["id"]) / "tmp").exists()


# ---------------------------------------------------------------------------
# 7. Results: passed, failed, collection error, never_started, OOM
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case", "exit_code", "events", "output_text", "oom", "expected_result", "reason_substr"),
    [
        (
            "passed",
            0,
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 2},
                {"event": "test_done", "nodeid": "tests/a.py::t1", "outcome": "passed",
                 "message": ""},
                {"event": "test_done", "nodeid": "tests/a.py::t2", "outcome": "skipped",
                 "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
            "2 passed",
            False,
            "passed",
            None,
        ),
        (
            "failed",
            1,
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/a.py::t1", "outcome": "failed",
                 "message": "AssertionError: 1 != 2"},
                {"event": "session_finish", "exitstatus": 1},
            ],
            "1 failed",
            False,
            "failed",
            "1 failure or error",
        ),
        (
            "collection_error",
            2,
            [
                {"event": "session_start"},
                {"event": "collect_error", "nodeid": "tests/broken.py", "outcome": "error",
                 "message": "SyntaxError: invalid syntax"},
                {"event": "collection_finish", "total": 0},
                {"event": "session_finish", "exitstatus": 2},
            ],
            "ERROR collecting tests/broken.py",
            False,
            "failed",
            "1 failure or error",
        ),
        (
            "never_started_docker_error",
            125,
            [],
            "Unable to find image 'registry.invalid/missing:v1' locally\n",
            False,
            "never_started",
            "Unable to find image",
        ),
        (
            "never_started_no_tests",
            5,
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 0},
                {"event": "session_finish", "exitstatus": 5},
            ],
            "no tests ran in 0.01s\n",
            False,
            "never_started",
            "no tests ran",
        ),
        (
            "oom_killed",
            137,
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
            ],
            "Killed\n",
            True,
            "failed",
            "ran out of memory",
        ),
    ],
)
def test_result_classification(
    tmp_path: Path,
    case: str,
    exit_code: int,
    events: list[dict[str, Any]],
    output_text: str,
    oom: bool,
    expected_result: str,
    reason_substr: str | None,
) -> None:
    root = tmp_path / f"q-{case}"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "src.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label=case[:20].replace("_", "-"), archive="src.tar.gz"),
        clock.now(),
    )

    def run_factory(
        args: tuple[str, ...],
        out_path: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        out_path.write_text(output_text, encoding="utf-8")
        report_dir = _extract_mount_host(args, "/rr-report")
        if events:
            _write_jsonl(report_dir / "events.jsonl", events)
        return FakeContainerHandle(on_poll=lambda _n: exit_code)

    docker = FakeDockerClient(run_factory=run_factory)
    docker.inspect_map[f"rr-{view['id']}"] = sq.ContainerInspect(
        container_id=f"cid-{case}", oom_killed=oom
    )
    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    worker.run_forever()

    final = store.show_view(view["id"])
    assert final["status"] == "finished"
    assert final["result"] == expected_result
    if reason_substr is None:
        assert final["reason"] is None
    else:
        assert reason_substr in (final["reason"] or "")


# ---------------------------------------------------------------------------
# 8. Incremental reading (including half-written lines) for pytest & Dart
# ---------------------------------------------------------------------------


def test_pytest_tracker_incremental_and_partial_lines(tmp_path: Path) -> None:
    report = tmp_path / "events.jsonl"
    tracker = sq.PytestEventTracker(report)

    line1 = json.dumps({"event": "session_start"}) + "\n"
    line2 = json.dumps({"event": "collection_finish", "total": 2}) + "\n"
    line3 = json.dumps(
        {
            "event": "test_done",
            "nodeid": "tests/test_a.py::test_fail",
            "outcome": "failed",
            "message": "line 1\nAssertionError: boom",
        }
    ) + "\n"
    split_at = len(line3) // 2

    # Write first two lines, invalid JSON noise, and half of line 3.
    report.write_text(line1 + "not-json\n" + line2 + line3[:split_at], encoding="utf-8")
    changed, new_failures = tracker.poll()
    assert changed is True
    assert new_failures == []
    assert tracker.progress.session_started is True
    assert tracker.progress.total == 2
    assert tracker.progress.done == 0

    # Complete line 3 and add a teardown error.
    line4 = json.dumps(
        {
            "event": "teardown_error",
            "nodeid": "tests/test_a.py::test_fail",
            "outcome": "error",
            "message": "RuntimeError: db lock",
        }
    ) + "\n"
    with report.open("a", encoding="utf-8") as fh:
        fh.write(line3[split_at:] + line4)

    changed2, new_failures2 = tracker.poll()
    assert changed2 is True
    assert tracker.progress.done == 1
    assert tracker.progress.last_test == "tests/test_a.py::test_fail"
    assert new_failures2 == [
        "FAILED tests/test_a.py::test_fail :: AssertionError: boom",
        "ERROR tests/test_a.py::test_fail :: RuntimeError: db lock",
    ]


def test_flutter_tracker_incremental_hidden_and_partial_lines(tmp_path: Path) -> None:
    report = tmp_path / "flutter.jsonl"
    tracker = sq.FlutterEventTracker(report)

    chunk1 = "\n".join(
        [
            json.dumps({"type": "start"}),
            json.dumps({"type": "suite", "suite": {"id": 0, "path": "test/home_test.dart"}}),
            json.dumps(
                {
                    "type": "group",
                    "group": {"id": 1, "suiteID": 0, "parentID": None, "testCount": 2},
                }
            ),
            json.dumps(
                {
                    "type": "group",
                    "group": {"id": 2, "suiteID": 0, "parentID": 1, "testCount": 2},
                }
            ),
            json.dumps(
                {"type": "testStart", "test": {"id": 10, "name": "loading", "suiteID": 0}}
            ),
            json.dumps(
                {"type": "testDone", "testID": 10, "result": "success", "hidden": True,
                 "skipped": False}
            ),
            json.dumps(
                {"type": "testStart", "test": {"id": 11, "name": "broken file", "suiteID": 0}}
            ),
            json.dumps({"type": "error", "testID": 11, "error": "Failed to load file"}),
            json.dumps(
                {"type": "testDone", "testID": 11, "result": "error", "hidden": True,
                 "skipped": False}
            ),
        ]
    )
    partial_line = json.dumps(
        {"type": "testStart", "test": {"id": 12, "name": "renders button", "suiteID": 0}}
    ) + "\n"
    half = len(partial_line) // 2

    report.write_text(chunk1 + "\n{bad json\n" + partial_line[:half], encoding="utf-8")
    changed, new_failures = tracker.poll()
    assert changed is True
    assert tracker.progress.total == 2  # only root group (parentID=None) counted
    assert tracker.progress.done == 0  # hidden tests do not increment done
    assert new_failures == ["ERROR test/home_test.dart: broken file :: Failed to load file"]

    tail = (
        partial_line[half:]
        + json.dumps({"type": "error", "testID": 12, "error": "Expected: true\nActual: false"})
        + "\n"
        + json.dumps(
            {"type": "testDone", "testID": 12, "result": "failure", "hidden": False,
             "skipped": False}
        )
        + "\n"
        + json.dumps({"type": "done", "success": False})
        + "\n"
    )
    with report.open("a", encoding="utf-8") as fh:
        fh.write(tail)

    changed2, new_failures2 = tracker.poll()
    assert changed2 is True
    assert tracker.progress.done == 1
    assert tracker.progress.last_test == "test/home_test.dart: renders button"
    assert new_failures2 == ["FAILED test/home_test.dart: renders button :: Actual: false"]
    assert tracker.progress.exit_status == 1


# ---------------------------------------------------------------------------
# 9. Failures appear in state.json BEFORE the run ends
# ---------------------------------------------------------------------------


def test_failures_written_to_state_before_run_ends(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    _make_archive(store.incoming_dir, "live.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="live-fail", archive="live.tar.gz"),
        clock.now(),
    )

    mid_run_snapshot: dict[str, Any] = {}

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")

        def on_poll(poll_no: int) -> int | None:
            if poll_no == 1:
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [
                        {"event": "session_start"},
                        {"event": "collection_finish", "total": 2},
                        {"event": "test_done", "nodeid": "tests/a.py::test_bad",
                         "outcome": "failed", "message": "AssertionError: nope"},
                    ],
                )
                return None
            if poll_no == 2:
                # By poll 2, poll 1's failure must already be visible in state.json!
                mid_run_snapshot.update(store.show_view(view["id"]))
                _write_jsonl(
                    report_dir / "events.jsonl",
                    [
                        {"event": "test_done", "nodeid": "tests/a.py::test_ok",
                         "outcome": "passed", "message": ""},
                        {"event": "session_finish", "exitstatus": 1},
                    ],
                )
                return 1
            return 1

        return FakeContainerHandle(on_poll=on_poll)

    docker = FakeDockerClient(run_factory=run_factory)
    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    worker.run_forever()

    assert mid_run_snapshot["status"] == "running"
    assert mid_run_snapshot["done"] == 1
    assert mid_run_snapshot["failures"] == ["FAILED tests/a.py::test_bad :: AssertionError: nope"]
    summary = (store.run_dir(view["id"]) / "summary.txt").read_text(encoding="utf-8")
    assert "FAILED tests/a.py::test_bad :: AssertionError: nope" in summary


# ---------------------------------------------------------------------------
# 10. Cleaning after success/failure/stop, and retry on next worker start
# ---------------------------------------------------------------------------


def test_cleanup_retried_on_next_worker_start_and_image_tag_read_at_start(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()
    tag_file = tmp_path / "mayos_tag.env"
    _make_archive(store.incoming_dir, "clean.tar.gz")

    # Tag file does NOT exist at enqueue time; it is written before the run starts.
    view = store.enqueue(
        _base_request(
            tmp_path,
            label="clean-retry",
            archive="clean.tar.gz",
            image="registry.invalid/mayos-test",
            image_tag_file=str(tag_file),
        ),
        clock.now(),
    )
    tag_file.write_text("MAYOS_IMAGE_TAG=20261221-abc\n", encoding="utf-8")

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        assert "registry.invalid/mayos-test:20261221-abc" in args
        report_dir = _extract_mount_host(args, "/rr-report")
        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    docker = FakeDockerClient(run_factory=run_factory)
    docker.cleanup_should_fail = True
    worker1 = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    worker1.run_forever()

    # Result is preserved even though cleanup failed, and clean is False.
    rdir = store.run_dir(view["id"])
    state_after_fail = store.read_state(view["id"])
    assert state_after_fail["status"] == "finished"
    assert state_after_fail["result"] == "passed"
    assert state_after_fail["clean"] is False
    assert (rdir / "src").exists()

    # Next worker start retries cleanup and succeeds.
    docker.cleanup_should_fail = False
    worker2 = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    worker2.run_forever()

    state_after_retry = store.read_state(view["id"])
    assert state_after_retry["clean"] is True
    assert not (rdir / "src").exists()
    assert not (rdir / "tmp").exists()
    assert not (rdir / "source.tar.gz").exists()
    # Kept files still exist.
    assert (rdir / "request.json").is_file()
    assert (rdir / "state.json").is_file()
    assert (rdir / "output.txt").is_file()
    assert (rdir / "summary.txt").is_file()
    assert (rdir / "report").is_dir()


# ---------------------------------------------------------------------------
# 11. Recovery of an orphaned running run left by a dead worker + pruning
# ---------------------------------------------------------------------------


def test_recover_orphaned_run_before_test_lock_and_prune_old(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    lock_path = tmp_path / "shared.lock"
    clock = FakeClock()
    _make_archive(store.incoming_dir, "orphan.tar.gz")
    view = store.enqueue(
        _base_request(tmp_path, label="orphan", archive="orphan.tar.gz", lock_path=lock_path),
        clock.now(),
    )

    # Simulate a dead worker that left this run in status "running" with src/ and tmp/.
    rdir = store.run_dir(view["id"])
    (rdir / "src").mkdir()
    (rdir / "tmp").mkdir()
    state = store.read_state(view["id"])
    state["status"] = "running"
    state["started_at"] = sq.format_utc(clock.now())
    store.write_state(view["id"], state)

    # Create an old finished run (> 14 days) and an old incoming file (> 24 hours).
    old_time = clock.now() - timedelta(days=20)
    _make_archive(store.incoming_dir, "old_run.tar.gz")
    old_view = store.enqueue(
        _base_request(tmp_path, label="old", archive="old_run.tar.gz", lock_path=lock_path),
        old_time,
    )
    old_state = store.read_state(old_view["id"])
    old_state["status"] = "finished"
    old_state["result"] = "passed"
    old_state["finished_at"] = sq.format_utc(old_time)
    store.write_state(old_view["id"], old_state)

    stale_incoming = store.incoming_dir / "stale.tar.gz"
    stale_incoming.write_bytes(b"old")
    old_epoch = (clock.now() - timedelta(hours=30)).timestamp()
    os.utime(stale_incoming, (old_epoch, old_epoch))

    # Even while the test lock is held externally, orphan recovery must run BEFORE taking it!
    ext_fd = sq.acquire_nonblocking_lock(lock_path)
    assert ext_fd is not None
    docker = FakeDockerClient()
    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    try:
        worker.run_forever()
    finally:
        sq.release_lock_fd(ext_fd)

    recovered = store.show_view(view["id"])
    assert recovered["status"] == "finished"
    assert recovered["result"] == "stopped"
    assert recovered["reason"] == "The queue worker ended while this run was active."
    assert f"rr-{view['id']}" in docker.removed
    assert not (rdir / "src").exists()
    assert not (rdir / "tmp").exists()
    assert not store.run_dir(old_view["id"]).exists()
    assert not stale_incoming.exists()


# ---------------------------------------------------------------------------
# 12. Exit decision and enqueue cannot lose a run
# ---------------------------------------------------------------------------


def test_exit_decision_and_enqueue_cannot_lose_a_run(tmp_path: Path) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()

    _make_archive(store.incoming_dir, "first.tar.gz")
    first_view = store.enqueue(
        _base_request(tmp_path, label="first", archive="first.tar.gz"),
        clock.now(),
    )

    def run_factory(
        args: tuple[str, ...],
        _out: Path,
        _fds: tuple[int, ...],
    ) -> FakeContainerHandle:
        report_dir = _extract_mount_host(args, "/rr-report")
        _write_jsonl(
            report_dir / "events.jsonl",
            [
                {"event": "session_start"},
                {"event": "collection_finish", "total": 1},
                {"event": "test_done", "nodeid": "tests/test_sample.py::test_ok",
                 "outcome": "passed", "message": ""},
                {"event": "session_finish", "exitstatus": 0},
            ],
        )
        return FakeContainerHandle(on_poll=lambda _n: 0)

    # Enqueue a second run concurrently while the worker is finishing the first run
    # and deciding whether to exit.
    spawned: list[Path] = []
    second_id: list[str] = []
    docker = FakeDockerClient(run_factory=run_factory)

    def run_enqueue() -> None:
        _make_archive(store.incoming_dir, "second.tar.gz")
        view = store.enqueue(
            _base_request(tmp_path, label="second", archive="second.tar.gz"),
            clock.now(),
        )
        second_id.append(view["id"])
        if not sq.is_file_locked(store.worker_lock_path):
            spawned.append(store.root)

    worker = sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK)
    t_worker = threading.Thread(target=worker.run_forever)
    t_enqueue = threading.Thread(target=run_enqueue)
    t_worker.start()
    t_enqueue.start()
    t_enqueue.join(timeout=10)
    t_worker.join(timeout=10)

    assert len(second_id) == 1
    assert store.show_view(first_view["id"])["result"] == "passed"

    # Either the original worker picked up the second run, OR enqueue saw the
    # worker had exited and spawned a new worker. Never both lost!
    second_state = store.show_view(second_id[0])
    if second_state["status"] == "waiting":
        assert len(spawned) == 1
        # Running the spawned worker processes it cleanly.
        sq.QueueWorker(store, docker, clock=clock, disk_free_fn=lambda _p: OK_DISK).run_forever()
        assert store.show_view(second_id[0])["result"] == "passed"
    else:
        assert second_state["result"] == "passed"


# ---------------------------------------------------------------------------
# 13. Pytest plugin source compiles and hooks emit expected JSON lines
# ---------------------------------------------------------------------------


def test_report_plugin_source_compiles_and_emits_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report_file = tmp_path / "events.jsonl"
    monkeypatch.setenv("RR_REPORT_PATH", str(report_file))

    code = compile(sq.RR_REPORT_PLUGIN_SOURCE, "rr_report_plugin.py", "exec")
    ns: dict[str, Any] = {}
    exec(code, ns)

    session = types.SimpleNamespace(items=[1, 2, 3])
    ns["pytest_sessionstart"](session)
    ns["pytest_collection_finish"](session)

    ns["pytest_runtest_logreport"](
        types.SimpleNamespace(when="setup", outcome="passed", nodeid="tests/a.py::t1")
    )
    ns["pytest_runtest_logreport"](
        types.SimpleNamespace(when="call", outcome="passed", nodeid="tests/a.py::t1")
    )
    ns["pytest_runtest_logreport"](
        types.SimpleNamespace(when="setup", outcome="skipped", nodeid="tests/a.py::t2")
    )
    ns["pytest_runtest_logreport"](
        types.SimpleNamespace(
            when="setup",
            outcome="failed",
            nodeid="tests/a.py::t3",
            longreprtext="fixture boom\nKeyError: 'x'",
        )
    )
    ns["pytest_runtest_logreport"](
        types.SimpleNamespace(
            when="teardown",
            outcome="failed",
            nodeid="tests/a.py::t1",
            longreprtext="RuntimeError: cleanup failed",
        )
    )
    ns["pytest_collectreport"](
        types.SimpleNamespace(
            outcome="failed",
            nodeid="tests/broken.py",
            longreprtext="SyntaxError: bad token",
        )
    )
    ns["pytest_sessionfinish"](session, 1)

    events = [json.loads(line) for line in report_file.read_text(encoding="utf-8").splitlines()]
    assert events == [
        {"event": "session_start"},
        {"event": "collection_finish", "total": 3},
        {"event": "test_done", "nodeid": "tests/a.py::t1", "outcome": "passed", "message": ""},
        {"event": "test_done", "nodeid": "tests/a.py::t2", "outcome": "skipped", "message": ""},
        {
            "event": "test_done",
            "nodeid": "tests/a.py::t3",
            "outcome": "error",
            "message": "KeyError: 'x'",
        },
        {
            "event": "teardown_error",
            "nodeid": "tests/a.py::t1",
            "outcome": "error",
            "message": "RuntimeError: cleanup failed",
        },
        {
            "event": "collect_error",
            "nodeid": "tests/broken.py",
            "outcome": "error",
            "message": "SyntaxError: bad token",
        },
        {"event": "session_finish", "exitstatus": 1},
    ]


def test_list_ordering_cap_resume_and_app_docker_args(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "queue"
    store = sq.QueueStore(root)
    clock = FakeClock()

    # Create 12 finished runs; list must return only the 10 newest.
    finished_ids: list[str] = []
    for idx in range(12):
        clock.advance(5)
        arch = _make_archive(store.incoming_dir, f"fin-{idx}.tar.gz")
        v = store.enqueue(
            _base_request(tmp_path, label=f"fin-{idx}", archive=arch),
            clock.now(),
        )
        st = store.read_state(v["id"])
        st["status"] = "finished"
        st["result"] = "passed"
        st["finished_at"] = sq.format_utc(clock.now())
        store.write_state(v["id"], st)
        finished_ids.append(v["id"])

    # Add a full waiting run, then a short waiting run, plus one running run.
    clock.advance(5)
    v_full = store.enqueue(
        _base_request(
            tmp_path,
            label="wait-full",
            full=True,
            archive=_make_archive(store.incoming_dir, "f.tar.gz"),
        ),
        clock.now(),
    )
    clock.advance(5)
    v_short = store.enqueue(
        _base_request(
            tmp_path,
            label="wait-short",
            full=False,
            archive=_make_archive(store.incoming_dir, "s.tar.gz"),
        ),
        clock.now(),
    )
    clock.advance(5)
    v_run = store.enqueue(
        _base_request(
            tmp_path,
            label="active",
            full=False,
            archive=_make_archive(store.incoming_dir, "a.tar.gz"),
        ),
        clock.now(),
    )
    run_st = store.read_state(v_run["id"])
    run_st["status"] = "running"
    run_st["started_at"] = sq.format_utc(clock.now())
    store.write_state(v_run["id"], run_st)

    rc = sq.main(["--root", str(root), "list", "--json"], disk_free_fn=lambda _p: OK_DISK)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    ids = [item["id"] for item in payload["runs"]]
    assert ids[:3] == [v_run["id"], v_short["id"], v_full["id"]]
    assert ids[3:] == list(reversed(finished_ids[-10:]))

    # Resume starts a worker when unfinished runs exist and no worker is alive.
    spawned: list[Path] = []
    rc_resume = sq.main(
        ["--root", str(root), "resume"],
        spawn_worker_fn=spawned.append,
    )
    assert rc_resume == 0
    assert spawned == [root.resolve()]
    assert "Started queue worker." in capsys.readouterr().out

    # Verify app docker run arguments (memory 5g, pub cache volume, flutter command).
    app_req = sq.validate_request(
        _base_request(
            tmp_path,
            kind="app",
            full=False,
            tests=["test/home_test.dart"],
            image="registry.invalid/mayos-app:v2",
        )
    )
    docker_args = sq._build_docker_run_args(
        container_name="rr-20261221-120000-app-1234",
        request=app_req,
        image="registry.invalid/mayos-app:v2",
        src_dir=tmp_path / "src",
        tmp_dir=tmp_path / "tmp",
        report_dir=tmp_path / "report",
    )
    assert "--rm" not in docker_args
    assert "--memory" in docker_args
    assert docker_args[docker_args.index("--memory") + 1] == "5g"
    assert "ft-pub-cache:/root/.pub-cache" in docker_args
    assert docker_args[docker_args.index("-w") + 1] == "/src/mobile"
    assert docker_args[-4:] == [
        "flutter",
        "test",
        "--file-reporter=json:/rr-report/flutter.jsonl",
        "test/home_test.dart",
    ]
