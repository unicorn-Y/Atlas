"""HPACK-48: lifecycle backstops — restart breaker, idle predicate, cgroup sweep, watchdogs.

The restart breaker is driven by an injected clock over a real state file; the
cgroup sweep runs over a real temporary cgroup tree with a recording ``kill``
seam, proving that only the caller's own descendant scopes are touched; the
watchdogs are armed with real ``threading.Event`` objects and short real
timeouts, so the dump they produce is the dump the exit path would produce.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from atlas.runtime.lifecycle_watchdog import (
    RestartLoopGuard,
    StartupWatchdog,
    cleanup_cgroup_scope,
    install_shutdown_watchdog,
    read_shutdown_forensics,
    should_restart_when_idle,
)

pytestmark = pytest.mark.unit


class _FakeClock:
    """Injectable wall clock for the breaker and the idle predicate."""

    def __init__(self, start: float) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# --- restart loop breaker ----------------------------------------------------
def test_restart_loop_breaker_trips_and_recovers_after_window(tmp_path):
    state = tmp_path / "gateway" / "restart-loop.json"
    clock = _FakeClock(1000.0)
    guard = RestartLoopGuard(state, window_seconds=60, max_restarts=3, now=clock)

    assert guard.allow() == (True, "ok")
    clock.advance(1)
    assert guard.allow()[0] is True
    clock.advance(1)
    allowed, reason = guard.allow()
    assert allowed is False
    assert "restart loop" in reason and "3 restart(s)" in reason

    persisted = json.loads(state.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == 1
    assert len(persisted["events"]) == 3
    assert persisted["tripped_at"] is not None
    assert not list(state.parent.glob("*.tmp"))  # atomic write left nothing behind

    clock.advance(61)  # the whole window slides out
    recovered, recovered_reason = guard.allow()
    assert recovered is True
    assert recovered_reason == "ok"
    persisted = json.loads(state.read_text(encoding="utf-8"))
    assert len(persisted["events"]) == 1
    assert "tripped_at" not in persisted


def test_restart_loop_breaker_check_does_not_record(tmp_path):
    state = tmp_path / "restart-loop.json"
    clock = _FakeClock(3000.0)
    guard = RestartLoopGuard(state, window_seconds=60, max_restarts=2, now=clock)

    assert guard.check() == (True, "ok")
    assert not state.exists()
    assert guard.allow()[0] is True
    assert guard.allow()[0] is False  # the threshold attempt is the one refused
    assert guard.check()[0] is False

    snapshot = guard.state_snapshot()
    assert snapshot["events_in_window"] == 2
    assert snapshot["allowed"] is False
    assert snapshot["max_restarts"] == 2


def test_restart_loop_breaker_cooldown_outlives_the_window(tmp_path):
    state = tmp_path / "restart-loop.json"
    clock = _FakeClock(2000.0)
    guard = RestartLoopGuard(
        state, window_seconds=60, max_restarts=3, now=clock, cooldown_seconds=120
    )
    for _ in range(3):
        guard.allow()
    assert guard.allow()[0] is False

    clock.advance(65)  # window slid, cooldown (until 2120) has not
    allowed, reason = guard.allow()
    assert allowed is False
    assert "cooldown active" in reason

    clock.advance(60)  # 2125 > 2120
    assert guard.allow()[0] is True


def test_restart_loop_breaker_fails_open_on_corrupt_state(tmp_path):
    state = tmp_path / "restart-loop.json"
    state.write_text("{ this is not json", encoding="utf-8")
    guard = RestartLoopGuard(state, window_seconds=60, max_restarts=3, now=_FakeClock(4000.0))
    assert guard.allow() == (True, "ok")
    guard.reset()
    assert not state.exists()


def test_restart_loop_breaker_disabled_with_zero_threshold(tmp_path):
    state = tmp_path / "restart-loop.json"
    clock = _FakeClock(5000.0)
    guard = RestartLoopGuard(state, window_seconds=60, max_restarts=0, now=clock)
    for _ in range(5):
        clock.advance(1)
        assert guard.allow()[0] is True


# --- idle predicate ----------------------------------------------------------
def test_should_restart_when_idle_boundaries():
    assert should_restart_when_idle(0, 300, 300) is True
    assert should_restart_when_idle(0, 300.0, 300.0) is True
    assert should_restart_when_idle(0, 299.9, 300) is False
    assert should_restart_when_idle([], 400, 300) is True
    assert should_restart_when_idle(["chat-turn"], 400, 300) is False
    assert should_restart_when_idle(1, 400, 300) is False
    assert should_restart_when_idle(0, 0, 0) is True
    assert should_restart_when_idle(0, 100, 0) is True
    assert should_restart_when_idle(3, 900, 60) is False
    assert should_restart_when_idle(0, 900, 60, now=123.0) is True


# --- cgroup sweep ------------------------------------------------------------
def _write_procs(path: Path, pids: list[int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{pid}\n" for pid in pids), encoding="utf-8")


@pytest.fixture
def cgroup_tree(tmp_path):
    root = tmp_path / "cgroup"
    own = root / "atlas.slice" / "atlas.service"
    _write_procs(own / "helper.scope" / "cgroup.procs", [4242, 4243])
    _write_procs(own / "nested" / "worker.scope" / "cgroup.procs", [5151])
    _write_procs(own / "cgroup.procs", [7777])
    _write_procs(root / "other.slice" / "other.service" / "cgroup.procs", [9999])
    _write_procs(root / "cgroup.procs", [1, 2])
    return root


def test_cgroup_cleanup_touches_only_own_descendants(cgroup_tree):
    killed: list[int] = []
    report = cleanup_cgroup_scope(
        root=cgroup_tree,
        own_cgroup="/atlas.slice/atlas.service",
        kill=lambda pid, signum: killed.append(pid),
    )

    assert report.status == "cleaned"
    assert report.own_cgroup == "/atlas.slice/atlas.service"
    assert report.scopes_scanned == 3
    assert set(report.pids_found) == {4242, 4243, 5151}
    assert set(killed) == {4242, 4243, 5151}
    # Sibling slice, cgroup root and the caller's own scope are untouched.
    assert 9999 not in report.pids_found
    assert 1 not in report.pids_found and 2 not in report.pids_found
    assert 7777 not in report.pids_found
    assert report.errors == ()
    payload = report.as_dict()
    assert payload["status"] == "cleaned"
    assert payload["pids_signalled"] == [4242, 4243, 5151]


def test_cgroup_cleanup_records_permission_failures(cgroup_tree):
    attempts: list[int] = []

    def kill(pid: int, _signum: int) -> None:
        if pid == 4243:
            raise PermissionError("not permitted")
        attempts.append(pid)

    report = cleanup_cgroup_scope(
        root=cgroup_tree, own_cgroup="/atlas.slice/atlas.service", kill=kill
    )
    assert report.status == "cleaned"
    assert set(attempts) == {4242, 5151}
    assert report.errors == ("pid 4243: PermissionError",)


@pytest.mark.parametrize(
    ("own_cgroup", "expected_status"),
    [
        ("/", "refused"),
        ("", "refused"),
        ("atlas.slice/atlas.service", "refused"),
        ("/atlas.slice/../other.slice", "refused"),
        ("/missing.slice/service", "skipped"),
    ],
)
def test_cgroup_cleanup_refuses_unnavigable_own_cgroup(cgroup_tree, own_cgroup, expected_status):
    report = cleanup_cgroup_scope(root=cgroup_tree, own_cgroup=own_cgroup, kill=lambda _p, _s: None)
    assert report.status == expected_status
    assert report.pids_signalled == ()


def test_cgroup_cleanup_reads_own_cgroup_from_proc_file(cgroup_tree, tmp_path):
    proc_cgroup = tmp_path / "proc-self-cgroup"
    proc_cgroup.write_text("0::/atlas.slice/atlas.service\n", encoding="utf-8")
    killed: list[int] = []
    report = cleanup_cgroup_scope(
        root=cgroup_tree, proc_cgroup=proc_cgroup, kill=lambda pid, _s: killed.append(pid)
    )
    assert report.own_cgroup == "/atlas.slice/atlas.service"
    assert report.status == "cleaned"
    assert set(killed) == {4242, 4243, 5151}


def test_cgroup_cleanup_reports_skipped_without_cgroupfs(cgroup_tree):
    missing_root = cgroup_tree.parent / "no-cgroup-here"
    report = cleanup_cgroup_scope(
        root=missing_root, own_cgroup="/atlas.slice/atlas.service", kill=lambda _p, _s: None
    )
    assert report.status == "skipped"
    assert "not present" in report.reason


@pytest.mark.skipif(os.name != "nt", reason="Windows is the no-cgroup platform under test")
def test_cgroup_cleanup_is_skipped_on_windows_without_injected_kill(cgroup_tree):
    report = cleanup_cgroup_scope(root=cgroup_tree, own_cgroup="/atlas.slice/atlas.service")
    assert report.status == "skipped"
    assert "not supported on this platform" in report.reason


# --- shutdown watchdog -------------------------------------------------------
def test_shutdown_watchdog_dumps_when_shutdown_overruns(tmp_path):
    dump = tmp_path / "dumps" / "shutdown-watchdog.json"
    fired = threading.Event()
    handle = install_shutdown_watchdog(
        0.05,
        dump,
        snapshot_fn=lambda: {"pending_units": 2},
        on_fire=lambda _path: fired.set(),
    )
    try:
        assert fired.wait(timeout=10) is True, "watchdog never fired"
        assert handle.fired_already is True
        payload = read_shutdown_forensics(dump)
        assert payload is not None
        assert payload["reason"] == "shutdown-timeout"
        assert payload["extra"]["grace_seconds"] == 0.05
        assert payload["extra"]["snapshot"] == {"pending_units": 2}
        assert any(row["name"] == "MainThread" for row in payload["threads"])
        assert payload["faulthandler"]
        assert not list(dump.parent.glob("*.tmp"))
    finally:
        handle.stop()
        handle.join(5)


def test_shutdown_watchdog_stays_quiet_when_shutdown_completes(tmp_path):
    dump = tmp_path / "shutdown-watchdog.json"
    done = threading.Event()
    handle = install_shutdown_watchdog(0.05, dump, done_event=done)
    done.set()
    handle.join(5)
    assert handle.fired_already is False
    assert not dump.exists()


def test_shutdown_watchdog_hard_exit_hook_runs_after_the_dump(tmp_path):
    dump = tmp_path / "shutdown-watchdog.json"
    codes: list[int] = []
    exited = threading.Event()

    def fake_exit(code: int) -> None:
        codes.append(code)
        exited.set()

    handle = install_shutdown_watchdog(0.05, dump, exit_code=7, exit_fn=fake_exit)
    assert exited.wait(timeout=10) is True
    assert codes == [7]
    assert dump.exists()
    handle.join(5)
    assert read_shutdown_forensics(dump)["reason"] == "shutdown-timeout"


# --- startup watchdog --------------------------------------------------------
def test_startup_watchdog_fires_and_writes_thread_forensics(tmp_path):
    dump = tmp_path / "startup-watchdog.json"
    fired = threading.Event()
    watchdog = StartupWatchdog(0.05, dump_path=dump, on_fire=lambda _path: fired.set()).start()
    try:
        assert fired.wait(timeout=10) is True, "startup watchdog never fired"
        assert watchdog.fired is True
        payload = read_shutdown_forensics(dump)
        assert payload is not None
        assert payload["reason"] == "startup-timeout"
        assert payload["extra"]["timeout_seconds"] == 0.05
        assert any(row["name"] == "MainThread" for row in payload["threads"])
        assert payload["faulthandler"]
    finally:
        watchdog.disarm()
        watchdog.join(5)


def test_startup_watchdog_disarm_prevents_dump(tmp_path):
    dump = tmp_path / "startup-watchdog.json"
    watchdog = StartupWatchdog(0.05, dump_path=dump).start()
    watchdog.disarm()
    watchdog.join(5)
    assert watchdog.fired is False
    assert watchdog.is_alive is False
    assert not dump.exists()


def test_startup_watchdog_kick_extends_the_deadline(tmp_path):
    dump = tmp_path / "startup-watchdog.json"
    watchdog = StartupWatchdog(0.15, dump_path=dump).start()
    watchdog.kick(1.0)
    assert watchdog.fired is False  # deadline pushed well past the original timeout
    watchdog.disarm()
    watchdog.join(5)
    assert not dump.exists()
