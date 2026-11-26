"""HPACK-49 metrics: real SessionDB aggregation, empty store, missing store."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.observability.metrics import ObservabilityStoreError, snapshot_metrics

pytestmark = pytest.mark.unit

NOW = 1_800_000_000.0
DAY = 86_400.0


def _patch_session(db_path: Path, session_id: str, **fields: object) -> None:
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            f"UPDATE sessions SET {assignments} WHERE id = ?",
            (*fields.values(), session_id),
        )


def _plant(db_path: Path) -> None:
    """Two recent sessions plus one old session outside the 7-day window."""
    with SessionDB(db_path=db_path) as db:
        db.create_session("sess-a", "cli", model="claude-sonnet-4")
        db.append_message("sess-a", "user", "问题", timestamp=NOW - 90.0)
        db.append_message("sess-a", "assistant", "回答", timestamp=NOW - 87.0)
        db.append_message(
            "sess-a", "assistant", "",
            tool_calls=[
                {"id": "call-1", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}},
                {"id": "call-2", "type": "function",
                 "function": {"name": "read_file", "arguments": "{}"}},
            ],
            timestamp=NOW - 86.0,
        )
        db.append_message("sess-a", "tool", '{"error": "permission denied"}',
                          tool_name="read_file", timestamp=NOW - 85.0)
        db.append_message("sess-a", "tool", '{"ok": true}',
                          tool_name="read_file", timestamp=NOW - 84.0)
        db.update_token_counts(
            "sess-a", input_tokens=1_000_000, output_tokens=100_000,
            model="claude-sonnet-4", estimated_cost_usd=4.5, api_call_count=1,
            source="cli",
        )

        db.create_session("sess-b", "api_server", model="unknown-model-x")
        db.append_message("sess-b", "user", "hi", timestamp=NOW - 80.0)
        db.append_message("sess-b", "assistant", "hello", timestamp=NOW - 79.0)
        db.update_token_counts(
            "sess-b", input_tokens=500, output_tokens=100, model="unknown-model-x",
            api_call_count=1, source="api_server",
        )

        db.create_session("sess-old", "cli", model="claude-haiku-3.5")
        db.append_message("sess-old", "user", "旧", timestamp=NOW - 10 * DAY)
        db.append_message("sess-old", "assistant", "旧答", timestamp=NOW - 10 * DAY + 5_000)

    _patch_session(
        db_path, "sess-a",
        started_at=NOW - 100_000, ended_at=NOW - 80.0, last_activity_at=NOW - 84.0,
    )
    _patch_session(
        db_path, "sess-b",
        started_at=NOW - 90.0, last_activity_at=NOW - 79.0,
    )
    _patch_session(
        db_path, "sess-old",
        started_at=NOW - 10 * DAY, ended_at=NOW - 10 * DAY + 6_000,
        last_activity_at=NOW - 10 * DAY + 6_000,
    )


def test_empty_store_reports_explicit_zeros(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.db"
    with SessionDB(db_path=db_path):
        pass

    snapshot = snapshot_metrics(db_path, window_days=7, now=NOW)

    assert snapshot["available"] is True
    assert snapshot["source"]["schema_present"] is True
    totals = snapshot["totals"]
    assert totals["sessions"] == 0
    assert totals["messages"] == 0
    assert totals["cost_usd"] == 0.0
    assert totals["cache_hit_rate"] is None
    assert snapshot["cost_by_model"] == []
    assert snapshot["latency"]["samples"] == 0
    assert snapshot["latency"]["p50_ms"] is None
    assert snapshot["tools"]["total_calls"] == 0
    assert snapshot["tools"]["total_errors"] is None
    assert snapshot["trend"] == []


def test_missing_store_raises(tmp_path: Path) -> None:
    with pytest.raises(ObservabilityStoreError, match="does not exist"):
        snapshot_metrics(tmp_path / "missing.db", now=NOW)


def test_snapshot_aggregates_counts_cost_latency_and_tools(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _plant(db_path)

    snapshot = snapshot_metrics(db_path, window_days=7, now=NOW)

    totals = snapshot["totals"]
    assert totals["sessions"] == 2
    assert totals["completed_sessions"] == 1
    assert totals["open_sessions"] == 1
    assert totals["messages"] == 7
    assert totals["user_messages"] == 2
    assert totals["assistant_messages"] == 3
    assert totals["tool_messages"] == 2
    assert totals["turns"] == 2
    assert totals["api_calls"] == 2
    assert totals["input_tokens"] == 1_000_500
    assert totals["output_tokens"] == 100_100
    assert totals["cost_usd"] == pytest.approx(4.5)
    assert totals["last_activity_at"] == pytest.approx(NOW - 79.0)

    by_model = {row["model"]: row for row in snapshot["cost_by_model"]}
    assert set(by_model) == {"claude-sonnet-4", "unknown-model-x"}
    assert by_model["claude-sonnet-4"]["cost_source"] == "ledger"
    assert by_model["claude-sonnet-4"]["cost_usd"] == pytest.approx(4.5)
    assert by_model["claude-sonnet-4"]["priced"] is True
    assert by_model["unknown-model-x"]["priced"] is False
    assert by_model["unknown-model-x"]["cost_usd"] == 0.0
    assert snapshot["unknown_models"] == ["unknown-model-x"]

    latency = snapshot["latency"]
    assert latency["samples"] == 2
    assert latency["p50_ms"] == pytest.approx(1_000.0)
    assert latency["p99_ms"] == pytest.approx(3_000.0)
    assert latency["max_ms"] == pytest.approx(3_000.0)

    tools = snapshot["tools"]
    assert tools["source"] == "tool_result_rows"
    assert tools["total_calls"] == 2
    assert tools["total_errors"] == 1
    assert tools["error_rate"] == pytest.approx(0.5)
    assert tools["by_tool"] == [{
        "tool": "read_file", "calls": 2, "errors": 1, "error_rate": 0.5,
    }]

    top = snapshot["top_sessions"]
    assert [row["id"] for row in top][:2] == ["sess-a", "sess-b"]
    assert top[0]["cost_usd"] == pytest.approx(4.5)
    assert top[0]["tool_call_count"] == 2

    assert sum(point["sessions"] for point in snapshot["trend"]) == 2
    assert sum(point["messages"] for point in snapshot["trend"]) == 7


def test_window_excludes_older_sessions_and_handle_input_works(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    _plant(db_path)

    with SessionDB(db_path=db_path) as db:
        windowed = snapshot_metrics(db, window_days=7, now=NOW)
        whole = snapshot_metrics(db, window_days=None, now=NOW)

    assert windowed["totals"]["sessions"] == 2
    assert whole["totals"]["sessions"] == 3
    assert whole["window"]["days"] is None
    assert windowed["window"]["days"] == 7
    assert windowed["window"]["start"] == pytest.approx(NOW - 7 * DAY)


def test_context_waste_candidates_are_explicit(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    with SessionDB(db_path=db_path) as db:
        db.create_session("bloated", "cli", model="claude-sonnet-4")
        for index in range(4):
            db.append_message("bloated", "user", f"m{index}", timestamp=NOW - 100 + index)
        db.update_token_counts(
            "bloated", input_tokens=80_000, output_tokens=1_000,
            model="claude-sonnet-4", estimated_cost_usd=0.3, api_call_count=1, source="cli",
        )
    _patch_session(db_path, "bloated", started_at=NOW - 200, last_activity_at=NOW - 100)

    snapshot = snapshot_metrics(db_path, window_days=7, now=NOW)

    assert snapshot["waste_candidates"] == [{
        "id": "bloated", "input_tokens": 80_000, "output_tokens": 1_000,
        "tool_call_count": 0, "message_count": 4,
    }]
