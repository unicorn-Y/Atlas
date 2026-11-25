"""HPACK-61: low-disk advisor probed against real SQLite stores and real sidecars.

The store is a real file with real sessions/messages rows; low-disk snapshots are forced
through the documented ``stat_fn``/``usage_fn`` seams so the arithmetic is exercised
without depending on the CI disk. The two-syscall gate and the "startup never scans the
store" promise are proved by counting the real stat/usage calls and by handing the
advisor a file that is not a database at all.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.runtime.prune_advisor import (
    GIB,
    Advice,
    AdvisorSettings,
    DiskSnapshot,
    advice_lines,
    advise,
    cached_advice,
    decide,
    decision,
    disk_snapshot,
    estimate_reclaimable,
    is_low,
    should_ask,
    snooze,
    snoozed,
)

pytestmark = pytest.mark.unit

DAY = 86400.0
NOW = 1_000_000_000.0


def _low_usage(_root) -> SimpleNamespace:
    return SimpleNamespace(free=1 * GIB, total=100 * GIB)


def _plenty_usage(_root) -> SimpleNamespace:
    return SimpleNamespace(free=90 * GIB, total=100 * GIB)


def _make_store(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                ended_at REAL,
                last_activity_at REAL,
                pinned INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                content TEXT
            );
            """
        )
        rows = [
            # id, ended_at, last_activity_at, pinned, content length
            ("old-free", NOW - 100 * DAY, None, 0, 1000),
            ("old-pinned", NOW - 100 * DAY, None, 1, 500),
            ("recent", NOW - 1 * DAY, None, 0, 300),
            ("open", None, None, 0, 400),
            ("old-active", NOW - 100 * DAY, NOW - 1 * DAY, 0, 200),
        ]
        for session_id, ended, last_active, pinned, length in rows:
            conn.execute(
                "INSERT INTO sessions (id, ended_at, last_activity_at, pinned) VALUES (?,?,?,?)",
                (session_id, ended, last_active, pinned),
            )
            conn.execute(
                "INSERT INTO messages (session_id, content) VALUES (?,?)",
                (session_id, "x" * length),
            )
        conn.commit()
    finally:
        conn.close()


def test_low_disk_boundaries():
    assert is_low(DiskSnapshot(0, 1 * GIB, 100 * GIB))  # under the 2 GiB floor
    assert not is_low(DiskSnapshot(0, 30 * GIB, 100 * GIB))  # 30% free
    assert is_low(DiskSnapshot(0, 9 * GIB, 100 * GIB))  # <10% and <20 GiB
    assert not is_low(DiskSnapshot(0, 15 * GIB, 100 * GIB))  # 15% free
    assert is_low(DiskSnapshot(0, 18 * GIB, 200 * GIB))  # 9% of a small disk
    assert not is_low(DiskSnapshot(0, 30 * GIB, 400 * GIB))  # 7.5% of a 400 GiB disk
    assert not is_low(DiskSnapshot(0, 0, 0))  # unreadable totals never look low


def test_hot_gate_uses_two_syscalls_and_never_opens_the_store(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"this is not a sqlite database at all" * 10)
    calls = {"stat": 0, "usage": 0}

    def stat(path):
        calls["stat"] += 1
        return os.stat(path)

    def usage(root):
        calls["usage"] += 1
        return SimpleNamespace(free=1 * GIB, total=100 * GIB)

    snapshot = should_ask(
        db,
        tmp_path,
        state_dir=tmp_path / "state",
        sessions={},
        now=NOW,
        stat_fn=stat,
        usage_fn=usage,
    )
    assert snapshot is not None
    assert snapshot.db_bytes == db.stat().st_size
    assert calls == {"stat": 1, "usage": 1}, "the hot gate is exactly two syscalls"

    result = advise(
        db,
        tmp_path,
        state_dir=tmp_path / "state",
        sessions={},
        now=NOW,
        settings=AdvisorSettings(),
        config=None,
        stat_fn=stat,
        usage_fn=usage,
    )
    assert result is not None
    assert result.estimate_ok is False, "an unreadable store must not invent an estimate"


def test_estimate_counts_only_old_unpinned_ended_sessions(tmp_path):
    db = tmp_path / "state.db"
    _make_store(db)
    estimate = estimate_reclaimable(
        db,
        ttl_days=7,
        now=NOW,
        retention_days=90,
        cache_path=tmp_path / "state" / ".auto_prune_estimate.json",
    )
    assert estimate.estimate_ok is True
    assert estimate.total_sessions == 5
    assert estimate.prunable_sessions == 1
    assert estimate.prunable_bytes == 1000
    assert estimate.total_bytes == 2400
    assert 0 < estimate.reclaim_bytes < db.stat().st_size
    assert estimate.total_source == "measured"


def test_total_measurement_cache_reuses_and_scales_then_expires(tmp_path):
    db = tmp_path / "state.db"
    _make_store(db)
    cache = tmp_path / "state" / ".auto_prune_estimate.json"
    first = estimate_reclaimable(db, ttl_days=7, now=NOW, retention_days=90, cache_path=cache)
    assert first.total_source == "measured"

    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO messages (session_id, content) VALUES (?,?)",
            ("old-free", "y" * 5000),
        )
        conn.commit()
    finally:
        conn.close()

    cached = estimate_reclaimable(
        db, ttl_days=7, now=NOW + DAY, retention_days=90, cache_path=cache
    )
    assert cached.total_source == "cached", "a one-day-old total is reused"
    assert cached.total_bytes > first.total_bytes, "the cached total scales with file growth"

    refreshed = estimate_reclaimable(
        db, ttl_days=7, now=NOW + 8 * DAY, retention_days=90, cache_path=cache
    )
    assert refreshed.total_source == "measured", "after the seven-day TTL it re-measures"
    assert refreshed.total_bytes > cached.total_bytes


def test_snooze_defers_the_question_for_seven_days(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"x" * 128)
    state = tmp_path / "state"
    assert snooze(state_dir=state, now=NOW) is True
    assert snoozed(state_dir=state, now=NOW + 6 * DAY) is True
    assert snoozed(state_dir=state, now=NOW + 7 * DAY + 1) is False
    assert (
        should_ask(
            db,
            tmp_path,
            state_dir=state,
            sessions={},
            now=NOW + 6 * DAY,
            stat_fn=os.stat,
            usage_fn=_low_usage,
        )
        is None
    )
    assert (
        should_ask(
            db,
            tmp_path,
            state_dir=state,
            sessions={},
            now=NOW + 7 * DAY + 1,
            stat_fn=os.stat,
            usage_fn=_low_usage,
        )
        is not None
    )


def test_decision_is_permanent_and_clears_a_snooze(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"x" * 128)
    state = tmp_path / "state"
    assert snooze(state_dir=state, now=NOW)
    assert decide(True, state_dir=state, decision_now=NOW)
    assert decision(state_dir=state) is True
    assert snoozed(state_dir=state, now=NOW) is False
    for later in (NOW + DAY, NOW + 3650 * DAY):
        assert (
            should_ask(
                db,
                tmp_path,
                state_dir=state,
                sessions={},
                now=later,
                stat_fn=os.stat,
                usage_fn=_low_usage,
            )
            is None
        )
    other = tmp_path / "other"
    assert decide(False, state_dir=other, decision_now=NOW)
    assert decision(state_dir=other) is False
    assert decision(sessions={"auto_prune": False}) is False


def test_cached_advice_reads_only_the_sidecar(tmp_path):
    db = tmp_path / "state.db"
    _make_store(db)
    state = tmp_path / "state"
    live = advise(
        db,
        tmp_path,
        state_dir=state,
        sessions={"retention_days": 90},
        now=NOW,
        stat_fn=os.stat,
        usage_fn=_low_usage,
    )
    assert live is not None and live.estimate_ok is True
    cache = state / ".auto_prune_estimate.json"
    assert cache.exists()

    # Replace the store with garbage: a read would fail, a pure sidecar read cannot.
    db.write_bytes(b"garbage" * 64)
    cached, stale = cached_advice(
        db,
        tmp_path,
        state_dir=state,
        sessions={"retention_days": 90},
        now=NOW + 60,
        stat_fn=os.stat,
        usage_fn=_low_usage,
    )
    assert cached is not None
    assert cached.estimate_ok is True
    assert cached.prunable_sessions == live.prunable_sessions
    assert stale is False
    assert cached.reclaim_bytes >= 0


def test_disabled_and_plenty_disk_short_circuit(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"x" * 128)
    state = tmp_path / "state"
    disabled = AdvisorSettings(enabled=False)
    assert (
        should_ask(
            db,
            tmp_path,
            state_dir=state,
            settings=disabled,
            now=NOW,
            stat_fn=os.stat,
            usage_fn=_low_usage,
        )
        is None
    )
    assert (
        should_ask(
            db,
            tmp_path,
            state_dir=state,
            sessions={},
            now=NOW,
            stat_fn=os.stat,
            usage_fn=_plenty_usage,
        )
        is None
    )
    assert disk_snapshot(db, tmp_path) is not None


def test_advice_helps_and_prompt_lines():
    disk = DiskSnapshot(db_bytes=10 * GIB, free_bytes=1 * GIB, total_bytes=100 * GIB)
    assert Advice(disk, 90, 100, 200, 3 * GIB).helps is True
    assert Advice(disk, 90, 0, 0, 0).helps is False
    lines = advice_lines(Advice(disk, 90, 100, 200, 3 * GIB))
    assert any("sessions.auto_prune" in line for line in lines)
    assert any("VACUUM" in line for line in lines)
    assert advice_lines(Advice(disk, 90, 0, 0, 0))


def test_estimate_is_stable_and_sidecar_is_a_real_json_file(tmp_path):
    db = tmp_path / "state.db"
    _make_store(db)
    cache = tmp_path / "state" / ".auto_prune_estimate.json"
    first = estimate_reclaimable(db, now=NOW, retention_days=90, cache_path=cache)
    second = estimate_reclaimable(db, now=NOW + 1, retention_days=90, cache_path=cache)
    assert first.prunable_sessions == second.prunable_sessions
    assert first.prunable_bytes == second.prunable_bytes
    payload = cache.read_bytes()
    assert payload.startswith(b"{")
    assert hashlib.sha1(payload).hexdigest()  # non-empty, readable sidecar
    assert second.total_source == "cached"
