"""Turn / tool / approval fact tables and the /api/usage/stats snapshot."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.usage_router import get_usage_stats, router
from atlas.usage import (
    USAGE_FACT_RETENTION_DAYS,
    UsageLedger,
    record_approval_usage,
    record_tool_usage,
    record_turn_usage,
)

pytestmark = pytest.mark.unit


def _day_string(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).date().isoformat()


def _legacy_usage_records_db(path) -> None:
    """An old agent DB: only the model-request table, no fact tables."""
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE usage_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                subtask_id TEXT,
                model TEXT NOT NULL,
                started_at TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                est_cost REAL
            )
            """
        )
        connection.execute(
            "CREATE INDEX idx_usage_started ON usage_records(started_at)")
        connection.execute(
            "INSERT INTO usage_records "
            "(run_id, conversation_id, model, started_at, input_tokens, output_tokens) "
            "VALUES ('legacy-run', 'conv', 'deepseek-chat', ?, 10, 2)",
            (f"{_day_string(1)}T08:00:00+00:00",),
        )


@pytest.mark.asyncio
async def test_init_creates_fact_tables_on_a_legacy_agent_db(tmp_path) -> None:
    path = tmp_path / "legacy.db"
    _legacy_usage_records_db(path)

    ledger = UsageLedger(path)
    await ledger.init()
    await ledger.close()

    with sqlite3.connect(path) as connection:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"usage_records", "turn_usage", "tool_usage", "approval_usage"} <= tables
        expected_columns = {
            "turn_usage": {
                "turn_id", "conversation_id", "model", "input_tokens",
                "output_tokens", "latency_ms", "status", "created_at",
            },
            "tool_usage": {
                "call_id", "turn_id", "tool_name", "duration_ms", "status",
                "error_kind", "created_at",
            },
            "approval_usage": {
                "approval_id", "turn_id", "tool_name", "decision", "wait_ms",
                "created_at",
            },
        }
        for table, expected in expected_columns.items():
            columns = {
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            }
            assert expected <= columns, table


@pytest.mark.asyncio
async def test_stats_prunes_expired_facts_before_aggregating(tmp_path) -> None:
    path = tmp_path / "agent.db"
    ledger = UsageLedger(path)
    await ledger.init()
    expired = (
        datetime.now(UTC) - timedelta(days=USAGE_FACT_RETENTION_DAYS + 5)
    ).isoformat(timespec="seconds")
    today = datetime.now(UTC).isoformat(timespec="seconds")

    await ledger.record_turn(
        turn_id="turn-old", conversation_id="conv", model="deepseek-chat",
        input_tokens=999, output_tokens=99, status="completed", created_at=expired,
    )
    await ledger.record_tool(
        call_id="call-old", turn_id="turn-old", tool_name="read_file",
        duration_ms=10, status="completed", created_at=expired,
    )
    await ledger.record_approval(
        approval_id="approval-old", turn_id="turn-old", tool_name="read_file",
        decision="allowed-once", wait_ms=100, created_at=expired,
    )
    await ledger.record_turn(
        turn_id="turn-new", conversation_id="conv", model="deepseek-chat",
        input_tokens=100, output_tokens=10, status="completed", created_at=today,
    )

    snapshot = await ledger.stats(days=30)
    await ledger.close()

    assert snapshot["totals"]["turns"] == 1
    assert snapshot["tools"] == []
    assert snapshot["approvals"]["by_decision"] == []
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM turn_usage WHERE turn_id = 'turn-old'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM tool_usage WHERE call_id = 'call-old'"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM approval_usage WHERE approval_id = 'approval-old'"
        ).fetchone()[0] == 0


def test_sync_turn_writer_prunes_and_falls_back_to_run_id(tmp_path) -> None:
    path = tmp_path / "facts.db"
    expired = (
        datetime.now(UTC) - timedelta(days=USAGE_FACT_RETENTION_DAYS + 1)
    ).isoformat(timespec="seconds")
    now = datetime.now(UTC).isoformat(timespec="seconds")

    assert record_turn_usage(
        turn_id="expired", run_id="ignored", model="deepseek-chat",
        input_tokens=1, output_tokens=1, status="completed",
        created_at=expired, db_path=path,
    )
    assert record_turn_usage(
        turn_id="", run_id="run-fallback", model="deepseek-chat",
        input_tokens=5, output_tokens=2, status="failed",
        created_at=now, db_path=path,
    )
    assert record_turn_usage(
        run_id="", model="deepseek-chat", input_tokens=1, output_tokens=0,
        status="completed", created_at=now, db_path=path,
    )

    with sqlite3.connect(path) as connection:
        ids = [row[0] for row in connection.execute(
            "SELECT turn_id FROM turn_usage ORDER BY turn_id")]
        assert ids == ["", "run-fallback"]
        status = connection.execute(
            "SELECT status FROM turn_usage WHERE turn_id = 'run-fallback'"
        ).fetchone()[0]
        assert status == "failed"


def test_sync_tool_and_approval_writers_are_idempotent(tmp_path) -> None:
    path = tmp_path / "facts.db"
    assert record_tool_usage(
        call_id="call-1", turn_id="turn-1", tool_name="local_exec",
        duration_ms=5, status="completed", db_path=path,
    )
    assert record_tool_usage(
        call_id="call-1", turn_id="turn-1", tool_name="local_exec",
        duration_ms=42, status="failed", error_kind="timeout", db_path=path,
    )
    assert record_approval_usage(
        approval_id="approval:call-1", turn_id="turn-1", tool_name="local_exec",
        decision="rejected", wait_ms=300, db_path=path,
    )

    with sqlite3.connect(path) as connection:
        rows = list(connection.execute(
            "SELECT call_id, duration_ms, status, error_kind FROM tool_usage"))
        assert rows == [("call-1", 42, "failed", "timeout")]
        approvals = list(connection.execute(
            "SELECT decision, wait_ms FROM approval_usage"))
        assert approvals == [("rejected", 300)]


def test_sync_writers_swallow_database_errors(tmp_path) -> None:
    # A directory cannot be opened as a SQLite file: the writer must return
    # False instead of taking the turn or tool call down with it.
    assert record_turn_usage(db_path=tmp_path, turn_id="turn-1") is False
    assert record_tool_usage(db_path=tmp_path, call_id="call-1") is False
    assert record_approval_usage(db_path=tmp_path, approval_id="a-1") is False


@pytest.mark.asyncio
async def test_stats_aggregates_daily_multi_model_tools_and_approvals(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    yesterday = _day_string(1)
    two_days_ago = _day_string(2)

    await ledger.record_turn(
        turn_id="turn-a", conversation_id="conv", model="claude-sonnet-4",
        input_tokens=1000, output_tokens=100, latency_ms=1200,
        status="completed", created_at=f"{yesterday}T10:00:00+00:00",
    )
    await ledger.record_turn(
        turn_id="turn-b", conversation_id="conv", model="deepseek-chat",
        input_tokens=2000, output_tokens=200, latency_ms=800,
        status="failed", created_at=f"{yesterday}T11:00:00+00:00",
    )
    await ledger.record_turn(
        turn_id="turn-c", conversation_id="conv", model="claude-sonnet-4",
        input_tokens=500, output_tokens=50, latency_ms=400,
        status="completed", created_at=f"{two_days_ago}T09:00:00+00:00",
    )
    await ledger.record_tool(
        call_id="call-1", turn_id="turn-a", tool_name="read_file",
        duration_ms=10, status="completed", created_at=f"{yesterday}T10:00:01+00:00",
    )
    await ledger.record_tool(
        call_id="call-2", turn_id="turn-a", tool_name="read_file",
        duration_ms=30, status="completed", created_at=f"{yesterday}T10:00:02+00:00",
    )
    await ledger.record_tool(
        call_id="call-3", turn_id="turn-b", tool_name="local_exec",
        duration_ms=500, status="failed", error_kind="timeout",
        created_at=f"{yesterday}T11:00:01+00:00",
    )
    await ledger.record_approval(
        approval_id="approval:call-3", turn_id="turn-b", tool_name="local_exec",
        decision="allowed-once", wait_ms=900,
        created_at=f"{yesterday}T11:00:00+00:00",
    )
    await ledger.record_approval(
        approval_id="approval:call-4", turn_id="turn-a", tool_name="read_file",
        decision="rejected", wait_ms=100,
        created_at=f"{yesterday}T10:00:00+00:00",
    )

    snapshot = await ledger.stats(days=7)
    await ledger.close()

    assert snapshot["source"] == "agent-db"
    assert snapshot["range"]["days"] == 7
    assert snapshot["range"]["end"] == datetime.now(UTC).date().isoformat()
    totals = snapshot["totals"]
    assert totals["turns"] == 3
    assert totals["input_tokens"] == 3500
    assert totals["output_tokens"] == 350
    assert totals["tokens"] == 3850
    assert totals["tools"] == 3
    assert totals["tool_errors"] == 1
    assert totals["tool_duration_ms"] == 540
    assert totals["approvals"] == 2
    assert totals["approvals_allowed"] == 1
    assert totals["approvals_rejected"] == 1
    assert totals["approval_wait_ms"] == 1000
    assert totals["avg_turn_latency_ms"] == 800

    by_model = {row["model"]: row for row in snapshot["models"]}
    assert by_model["claude-sonnet-4"]["turns"] == 2
    assert by_model["claude-sonnet-4"]["tokens"] == 1650
    assert by_model["deepseek-chat"]["tokens"] == 2200
    assert isinstance(by_model["claude-sonnet-4"]["cost"], float)

    # The multi-series chart source: same date carries both models.
    daily_yesterday = next(
        day for day in snapshot["daily"] if day["date"] == yesterday)
    assert set(daily_yesterday["models"]) == {"claude-sonnet-4", "deepseek-chat"}
    assert daily_yesterday["models"]["claude-sonnet-4"]["tokens"] == 1100
    assert daily_yesterday["models"]["deepseek-chat"]["tokens"] == 2200
    assert daily_yesterday["totals"]["tokens"] == 3300
    daily_older = next(day for day in snapshot["daily"] if day["date"] == two_days_ago)
    assert set(daily_older["models"]) == {"claude-sonnet-4"}

    tools = {row["tool_name"]: row for row in snapshot["tools"]}
    assert tools["read_file"]["count"] == 2
    assert tools["read_file"]["duration_ms"] == 40
    assert tools["read_file"]["avg_duration_ms"] == 20
    assert tools["local_exec"]["errors"] == 1

    decisions = {row["decision"]: row for row in snapshot["approvals"]["by_decision"]}
    assert decisions["allowed-once"]["wait_ms"] == 900
    assert decisions["rejected"]["count"] == 1


@pytest.mark.asyncio
async def test_stats_model_filter_scopes_daily_series_and_tool_rows(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    today = _day_string(0)
    await ledger.record_turn(
        turn_id="turn-a", model="claude-sonnet-4", input_tokens=10,
        output_tokens=1, status="completed", created_at=f"{today}T10:00:00+00:00",
    )
    await ledger.record_turn(
        turn_id="turn-b", model="deepseek-chat", input_tokens=20,
        output_tokens=2, status="completed", created_at=f"{today}T10:01:00+00:00",
    )
    await ledger.record_tool(
        call_id="call-a", turn_id="turn-a", tool_name="read_file",
        duration_ms=1, status="completed", created_at=f"{today}T10:00:01+00:00",
    )
    await ledger.record_tool(
        call_id="call-b", turn_id="turn-b", tool_name="local_exec",
        duration_ms=2, status="completed", created_at=f"{today}T10:01:01+00:00",
    )

    snapshot = await ledger.stats(days=7, model="claude-sonnet-4")
    await ledger.close()

    assert snapshot["totals"]["turns"] == 1
    assert [row["model"] for row in snapshot["models"]] == ["claude-sonnet-4"]
    assert [day["date"] for day in snapshot["daily"] if day["models"]] == [today]
    assert set(snapshot["daily"][-1]["models"]) == {"claude-sonnet-4"}
    assert [row["tool_name"] for row in snapshot["tools"]] == ["read_file"]


@pytest.mark.asyncio
async def test_router_handler_returns_agent_db_snapshot(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    await ledger.record_turn(
        turn_id="turn-1", conversation_id="conv", model="deepseek-chat",
        input_tokens=10, output_tokens=2, status="completed",
    )
    await ledger.record_tool(
        call_id="call-1", turn_id="turn-1", tool_name="read_file",
        duration_ms=4, status="completed",
    )

    result = await get_usage_stats(
        AppServices(usage_ledger=ledger), days=30, model=None)
    await ledger.close()

    assert result["source"] == "agent-db"
    assert result["range"]["days"] == 30
    assert result["totals"]["turns"] == 1
    assert result["totals"]["tools"] == 1
    assert result["tools"][0]["tool_name"] == "read_file"
    assert len(result["daily"]) == 30


@pytest.mark.asyncio
async def test_router_handler_without_a_ledger_returns_zero_snapshot() -> None:
    result = await get_usage_stats(AppServices(), days=7, model=None)
    assert result["source"] == "agent-db"
    assert result["range"]["days"] == 7
    assert result["totals"]["turns"] == 0
    assert result["totals"]["tools"] == 0
    assert len(result["daily"]) == 7


def test_usage_stats_route_is_registered() -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.services = AppServices()
    response = TestClient(app).get("/api/usage/stats?days=7")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "agent-db"
    assert body["range"]["days"] == 7
    # The legacy model-request endpoint keeps its contract.
    assert TestClient(app).get("/api/usage").status_code == 200