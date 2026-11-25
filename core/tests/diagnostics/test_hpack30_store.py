"""HPACK-30 classified probe store tests — real sqlite, no mocks.

Every test writes a real database file under pytest's ``tmp_path`` (or the
conftest-isolated ``ATLAS_DATA_DIR``) through the production ``_connect()``
schema, so table creation, insertion, ordering, truncation and in-place
migration against a pre-existing database are all exercised for real.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from atlas import diagnostic_store as store
from atlas.diagnostics.live_probe import ProbeResult

pytestmark = pytest.mark.unit


@pytest.fixture
def probe_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "data" / "diagnostics.sqlite3"
    monkeypatch.setattr(store, "_path", lambda: path)
    yield path


def _write(db_path: Path, sql: str, params: tuple = ()) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute(sql, params)


def test_probe_db_lives_under_the_isolated_data_dir() -> None:
    data_root = Path(os.environ["ATLAS_DATA_DIR"]).resolve()
    assert store._path().resolve().is_relative_to(data_root)


def test_record_and_list_probe_results(probe_db: Path) -> None:
    store.record_probe_result(
        provider="gateway", status="pass", category="reachable",
        detail="HTTP 200；端点可达", http_status=200, duration_ms=12,
    )
    store.record_probe_result(
        provider="gateway", status="fail", category="auth",
        detail="鉴权失败（HTTP 401）；请检查 ATLAS_API_KEY", http_status=401, duration_ms=30,
    )
    store.record_probe_result(
        provider="model:local", status="skip", category="skipped",
        detail="未配置 ATLAS_API_KEY；跳过（未发起请求）", http_status=None, duration_ms=0,
    )

    assert probe_db.is_file()
    gateway = store.list_probe_results(provider="gateway")
    assert len(gateway) == 2
    assert gateway[0]["category"] == "auth"  # newest first
    assert gateway[0]["http_status"] == 401
    assert gateway[1]["status"] == "pass"
    assert set(gateway[0]) >= {
        "id", "created_at", "provider", "status", "category",
        "detail", "http_status", "duration_ms",
    }

    everything = store.list_probe_results()
    assert len(everything) == 3
    skipped = next(row for row in everything if row["status"] == "skip")
    assert skipped["http_status"] is None
    assert skipped["duration_ms"] == 0


def test_list_filters_and_clamps_limit(probe_db: Path) -> None:
    for index in range(3):
        store.record_probe_result(
            provider=f"probe{index}", status="pass", category="reachable",
            detail=f"run {index}", http_status=200, duration_ms=index,
        )
    assert len(store.list_probe_results(limit=2)) == 2
    assert len(store.list_probe_results(limit=0)) == 1  # clamped up to 1
    assert len(store.list_probe_results(limit=9999)) == 3  # clamped down to 500 max
    assert store.list_probe_results(provider="no-such-provider") == []


def test_detail_is_truncated_to_4000_characters(probe_db: Path) -> None:
    store.record_probe_result(
        provider="verbose", status="warn", category="reachable",
        detail="x" * 5000, http_status=500, duration_ms=5,
    )
    rows = store.list_probe_results()
    assert len(rows) == 1
    assert len(rows[0]["detail"]) == 4000


def test_batch_record_accepts_results_and_dicts(probe_db: Path) -> None:
    written = store.record_probe_results([
        ProbeResult("gateway", "pass", "reachable", "HTTP 200", 11, 200),
        {
            "name": "auth", "status": "fail", "category": "auth",
            "detail": "HTTP 401", "duration_ms": 22, "http_status": 401,
        },
        {
            "name": "slow", "status": "fail", "category": "timeout",
            "detail": "超时", "duration_ms": 5000, "http_status": None,
        },
    ])
    assert written == 3
    rows = store.list_probe_results()
    assert [row["provider"] for row in rows] == ["slow", "auth", "gateway"]
    assert store.record_probe_results([]) == 0


def test_reopening_the_store_keeps_existing_tables_and_audit_events(probe_db: Path) -> None:
    store.record_audit_event("maintenance", "cleanup", "ok", {"freed_bytes": 42})
    store.record_probe_result(
        provider="gateway", status="pass", category="reachable",
        detail="HTTP 200", http_status=200, duration_ms=1,
    )

    # A brand-new connection re-runs every CREATE TABLE IF NOT EXISTS statement.
    for _ in range(2):
        store.record_probe_result(
            provider="gateway", status="warn", category="reachable",
            detail="HTTP 503", http_status=503, duration_ms=2,
        )

    with sqlite3.connect(probe_db) as db:
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "model_request_traces", "tool_call_traces", "maintenance_audit",
        "provider_probe_results",
    } <= tables

    events = store.list_audit_events()
    assert any(event["action"] == "cleanup" for event in events)
    assert len(store.list_probe_results()) == 3


def test_legacy_database_gains_the_probe_table_in_place(probe_db: Path) -> None:
    probe_db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(probe_db) as db:
        db.execute("""CREATE TABLE maintenance_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            category TEXT NOT NULL, action TEXT NOT NULL, outcome TEXT NOT NULL,
            details TEXT NOT NULL
        )""")
        db.execute(
            "INSERT INTO maintenance_audit(created_at,category,action,outcome,details)"
            " VALUES(?,?,?,?,?)",
            ("2026-11-25T00:00:00+00:00", "legacy", "ping", "ok", "{}"),
        )

    store.record_probe_result(
        provider="gateway", status="pass", category="reachable",
        detail="HTTP 200", http_status=200, duration_ms=3,
    )

    events = store.list_audit_events()
    assert [event["action"] for event in events] == ["ping"]  # old row untouched
    rows = store.list_probe_results()
    assert len(rows) == 1
    assert rows[0]["provider"] == "gateway"
