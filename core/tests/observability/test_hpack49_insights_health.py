"""HPACK-49 insights and health: planted expensive/error data, healthy and absent stores."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.observability.health import health_report
from atlas.observability.insights import generate_insights
from atlas.observability.metrics import snapshot_metrics

pytestmark = pytest.mark.unit

NOW = 1_800_000_000.0


def _patch_session(db_path: Path, session_id: str, **fields: object) -> None:
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE sessions SET {assignments} WHERE id = ?",
            (*fields.values(), session_id),
        )


def _plant_problem_store(db_path: Path) -> None:
    with SessionDB(db_path=db_path) as db:
        db.create_session("expensive", "cli", model="claude-opus-4")
        db.append_message("expensive", "user", "长问题", timestamp=NOW - 60_000)
        db.append_message("expensive", "assistant", "长回答", timestamp=NOW - 50_000)
        db.append_message("expensive", "user", "继续", timestamp=NOW - 40_000)
        db.append_message("expensive", "assistant", "继续答", timestamp=NOW - 30_000)
        db.update_token_counts(
            "expensive", input_tokens=200_000, output_tokens=20_000,
            model="claude-opus-4", estimated_cost_usd=10.0, api_call_count=3, source="cli",
        )

        db.create_session("flaky", "cli", model="deepseek-chat")
        db.append_message("flaky", "user", "跑命令", timestamp=NOW - 20_000)
        for index in range(10):
            db.append_message(
                "flaky", "tool", '{"error": "command failed"}',
                tool_name="shell", timestamp=NOW - 19_000 + index,
            )
        db.update_token_counts(
            "flaky", input_tokens=10_000, output_tokens=2_000,
            model="deepseek-chat", estimated_cost_usd=0.05, api_call_count=1, source="cli",
        )

        # A latency long tail: four fast pairs and one slow pair for one session.
        db.create_session("slow", "cli", model="deepseek-chat")
        for index in range(4):
            start = NOW - 12_000 + index * 2_000
            db.append_message("slow", "user", "a", timestamp=start)
            db.append_message("slow", "assistant", "b", timestamp=start + 1_000)
        db.append_message("slow", "user", "c", timestamp=NOW - 4_600)
        db.append_message("slow", "assistant", "d", timestamp=NOW - 600)

    _patch_session(
        db_path, "expensive",
        started_at=NOW - 61_000, ended_at=NOW - 29_000, last_activity_at=NOW - 30_000,
    )
    _patch_session(db_path, "flaky", started_at=NOW - 21_000, last_activity_at=NOW - 18_000)
    _patch_session(db_path, "slow", started_at=NOW - 13_000, last_activity_at=NOW - 500)


def test_insights_flag_cost_waste_errors_and_latency(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _plant_problem_store(db_path)

    snapshot = snapshot_metrics(db_path, window_days=7, now=NOW)
    report = generate_insights(snapshot)
    by_id = {item["id"]: item for item in report["insights"]}

    assert report["available"] is True
    assert by_id["cost.per_completed_session"]["severity"] == "info"
    assert by_id["cost.per_completed_session"]["evidence"]["completed_sessions"] == 1

    top = by_id["cost.top_expensive_session"]
    assert top["severity"] == "warn"
    assert top["evidence"]["session_cost_usd"] == pytest.approx(10.0)
    assert "expensive" in top["detail"]

    waste = by_id["tokens.context_waste"]
    assert waste["severity"] == "warn"
    assert waste["evidence"]["candidates"] >= 1
    assert waste["evidence"]["largest_input_tokens"] == 200_000

    hotspot = by_id["tools.error_hotspot"]
    assert hotspot["severity"] == "critical"
    assert hotspot["evidence"]["tool_calls"] == 10
    assert hotspot["evidence"]["tool_errors"] == 10
    assert hotspot["evidence"]["tool_error_rate"] == pytest.approx(1.0)

    latency = by_id["latency.outlier"]
    assert latency["severity"] == "warn"
    assert latency["evidence"]["p99_ms"] > latency["evidence"]["p50_ms"] * 3

    for insight in report["insights"]:
        assert insight["id"]
        assert insight["severity"] in {"info", "warn", "critical"}
        assert insight["title"] and insight["detail"]
        for value in insight["evidence"].values():
            assert isinstance(value, (int, float)) and not isinstance(value, bool)

    assert sum(report["counts"].values()) == len(report["insights"])


def test_insights_are_deterministic(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _plant_problem_store(db_path)

    first = generate_insights(snapshot_metrics(db_path, window_days=7, now=NOW))
    second = generate_insights(snapshot_metrics(db_path, window_days=7, now=NOW))

    assert first == second


def test_health_reports_ok_for_quiet_recent_store(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.create_session("quiet", "cli", model="deepseek-chat")
        db.append_message("quiet", "user", "hi", timestamp=NOW - 100)
        db.append_message("quiet", "assistant", "hello", timestamp=NOW - 90)
    _patch_session(db_path, "quiet", started_at=NOW - 200, last_activity_at=NOW - 90)

    report = health_report(db_path, window_days=7, now=NOW)

    assert report["status"] == "ok"
    assert report["components"]["database"]["status"] == "ok"
    assert report["components"]["storage"]["status"] == "ok"
    assert report["components"]["activity"]["status"] == "ok"
    assert report["components"]["errors"]["status"] == "ok"
    assert report["summary"]["sessions"] == 1


def test_health_degrades_on_high_tool_error_rate(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _plant_problem_store(db_path)

    report = health_report(db_path, window_days=7, now=NOW)

    assert report["status"] == "degraded"
    assert report["components"]["errors"]["status"] == "degraded"
    assert report["components"]["errors"]["metrics"]["tool_error_rate"] == pytest.approx(1.0)


def test_health_unavailable_for_missing_store(tmp_path: Path) -> None:
    report = health_report(tmp_path / "absent.db", window_days=7, now=NOW)

    assert report["status"] == "unavailable"
    assert report["components"]["database"]["status"] == "unavailable"
    assert report["components"]["storage"]["status"] == "unavailable"
    assert report["store"]["exists"] is False
    assert report["store"]["error"] == "database_not_found"


def test_health_empty_store_is_degraded_not_unavailable(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path):
        pass

    report = health_report(db_path, window_days=7, now=NOW)

    assert report["status"] == "degraded"
    assert report["components"]["database"]["status"] == "ok"
    assert report["components"]["activity"]["status"] == "degraded"
