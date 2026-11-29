"""Performance/reliability metrics: event store, fact merge, alerts and panel."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.api import diagnostics_router as diagnostics
from atlas.observability import performance

pytestmark = pytest.mark.unit


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _facts_db(path: Path) -> Path:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE turn_usage (latency_ms INTEGER, status TEXT, model TEXT,
                                     conversation_id TEXT, created_at TEXT);
            CREATE TABLE tool_usage (duration_ms INTEGER, status TEXT, tool_name TEXT,
                                     created_at TEXT);
            CREATE TABLE model_usage (duration_ms INTEGER, status TEXT, model_id TEXT,
                                      started_at TEXT);
            """
        )
        now = _now_iso()
        connection.executemany(
            "INSERT INTO turn_usage VALUES (?, ?, ?, ?, ?)",
            [
                (1_000, "completed", "model-a", "s1", now),
                (2_000, "completed", "model-a", "s2", now),
                (200_000, "error", "model-b", "s3", now),
            ],
        )
        connection.executemany(
            "INSERT INTO tool_usage VALUES (?, ?, ?, ?)",
            [
                (500, "completed", "read_file", now),
                (700, "completed", "read_file", now),
                (900, "error", "read_file", now),
                (45_000, "completed", "shell", now),
            ],
        )
        connection.executemany(
            "INSERT INTO model_usage VALUES (?, ?, ?, ?)",
            [(1_200, "completed", "model-a", now), (2_400, "error", "model-b", now)],
        )
        connection.commit()
    finally:
        connection.close()
    return path


def test_record_and_read_events_is_bounded_and_validated(tmp_path: Path) -> None:
    store = performance.PerformanceStore(tmp_path / "perf.sqlite3")
    accepted = store.record(
        [
            {"kind": "startup", "name": "backend", "durationMs": 4_200, "status": "ok"},
            {
                "kind": "ui",
                "name": "composer",
                "durationMs": 1_800,
                "status": "degraded",
                "detail": {"longTask": True},
            },
        ]
    )
    assert accepted == 2
    rows = store.events(days=1)
    assert {row["kind"] for row in rows} == {"startup", "ui"}
    assert rows[0]["detail"] in ({}, {"longTask": True})

    with pytest.raises(ValueError, match="kind"):
        store.record([{"kind": "made-up", "durationMs": 1}])
    with pytest.raises(ValueError, match="status"):
        store.record([{"kind": "tool", "status": "maybe"}])
    with pytest.raises(ValueError, match="duration"):
        store.record([{"kind": "tool", "durationMs": -1}])
    with pytest.raises(ValueError, match="batch"):
        store.record([{"kind": "tool", "durationMs": 1}] * (performance.MAX_BATCH_EVENTS + 1))


def test_retention_prunes_events_older_than_the_policy(tmp_path: Path) -> None:
    store = performance.PerformanceStore(tmp_path / "perf.sqlite3")
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    fresh = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    store.record(
        [
            {"kind": "startup", "durationMs": 100, "occurredAt": old},
            {"kind": "startup", "durationMs": 200, "occurredAt": fresh},
        ]
    )
    rows = store.events(days=365)
    assert [row["duration_ms"] for row in rows] == [200]


def test_report_merges_canonical_facts_and_emits_slow_alerts(tmp_path: Path) -> None:
    store = performance.PerformanceStore(tmp_path / "perf.sqlite3")
    store.record(
        [
            {"kind": "startup", "name": "boot", "durationMs": 12_000, "status": "ok"},
            {
                "kind": "tool",
                "name": "shell",
                "durationMs": 45_000,
                "status": "completed",
                "sessionId": "s1",
            },
        ]
    )
    report = performance.performance_report(
        perf_db=store.db_path,
        facts_db=_facts_db(tmp_path / "facts.sqlite3"),
        days=7,
        thresholds={"startupMs": 8_000, "toolErrorRate": 0.2},
    )
    assert report["sources"]["factsAvailable"] is True
    assert report["startup"]["count"] == 1
    assert report["sessions"]["count"] == 3
    assert report["sessions"]["p95"] == 200_000
    assert report["sessions"]["errorRate"] == pytest.approx(1 / 3)
    assert report["tools"]["byTool"][0]["tool"] == "read_file"
    assert report["models"]["errors"] == 1
    assert report["errors"]["rate"] > 0
    alert_ids = {alert["id"] for alert in report["alerts"]}
    assert "startup-slow" in alert_ids
    assert "session-slow" in alert_ids
    assert "tool-slow" in alert_ids
    assert "slow-operations" in alert_ids
    assert report["panel"]["status"] in {"degraded", "critical"}
    assert {card["id"] for card in report["panel"]["cards"]} >= {
        "startup",
        "session",
        "tool",
        "model",
        "errors",
        "slowOperations",
    }
    assert report["slowOperations"][0]["name"] == "shell"
    assert report["slowOperations"][0]["sessionId"] == "s1"


def test_report_falls_back_to_recorded_events_without_fact_tables(tmp_path: Path) -> None:
    store = performance.PerformanceStore(tmp_path / "perf.sqlite3")
    store.record(
        [
            {"kind": "session", "name": "turn", "durationMs": 1_500, "status": "ok"},
            {"kind": "tool", "name": "read_file", "durationMs": 300, "status": "error"},
            {"kind": "error", "name": "network", "status": "error"},
        ]
    )
    report = performance.performance_report(
        perf_db=store.db_path,
        facts_db=tmp_path / "missing.sqlite3",
        days=7,
    )
    assert report["sources"]["factsAvailable"] is False
    assert report["sessions"]["count"] == 1
    assert report["tools"]["count"] == 1
    assert report["errors"]["recorded"] == 1
    assert "recorded-errors" not in {alert["id"] for alert in report["alerts"]}


def test_empty_report_is_honest_and_unknown(tmp_path: Path) -> None:
    report = performance.performance_report(
        perf_db=tmp_path / "none.sqlite3",
        facts_db=tmp_path / "none-facts.sqlite3",
        days=7,
    )
    assert report["available"] is False
    assert report["panel"]["status"] == "unknown"
    assert report["alerts"] == []
    assert report["startup"]["count"] == 0


def test_diagnostics_endpoints_record_and_report(tmp_path: Path, monkeypatch) -> None:
    db = tmp_path / "perf.sqlite3"
    monkeypatch.setattr(performance, "default_db_path", lambda: db)
    result = asyncio.run(
        diagnostics.record_performance_events(
            {
                "events": [
                    {"kind": "startup", "name": "backend", "durationMs": 3_000},
                    {"kind": "tool", "name": "shell", "durationMs": 31_000, "status": "completed"},
                ],
            }
        )
    )
    assert result["accepted"] == 2
    assert result["kinds"] == ["startup", "tool"]

    listed = asyncio.run(diagnostics.list_performance_events(days=1, kind="tool", limit=10))
    assert listed["count"] == 1
    assert listed["events"][0]["name"] == "shell"

    report = asyncio.run(diagnostics.get_performance_diagnostics(days=1))
    assert report["available"] is True
    assert report["startup"]["count"] == 1
    assert "slow-operations" in {alert["id"] for alert in report["alerts"]}


def test_diagnostics_endpoint_rejects_bad_batch() -> None:
    with pytest.raises(Exception) as raw:
        asyncio.run(diagnostics.record_performance_events({"events": []}))
    assert "422" in str(raw.value) or "events" in str(raw.value)


def test_startup_component_marks_feed_the_performance_store(tmp_path: Path, monkeypatch) -> None:
    from atlas.api.startup_components import StartupComponents

    db = tmp_path / "perf.sqlite3"
    monkeypatch.setattr(performance, "default_db_path", lambda: db)
    startup = StartupComponents()
    startup.mark("mcp", "starting")
    startup.mark("mcp", "ready")
    startup.mark("skills", "starting")
    startup.mark("skills", "failed", error="boom")
    rows = performance.PerformanceStore(db).events(days=1, kinds=["startup"])
    names = {row["name"]: row for row in rows}
    assert names["component:mcp"]["status"] == "ok"
    assert names["component:skills"]["status"] == "error"
    assert all(isinstance(row["duration_ms"], int) for row in rows)
