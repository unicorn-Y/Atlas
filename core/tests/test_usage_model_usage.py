"""Canonical per-request ``model_usage`` facts and the App Usage snapshot."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.usage_router import get_app_usage_stats, get_usage_stats, router
from atlas.usage import (
    USAGE_FACT_RETENTION_DAYS,
    UsageLedger,
    aggregate_ttft,
    record_model_usage,
)

pytestmark = pytest.mark.unit


def _day_string(days_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).date().isoformat()


@pytest.mark.asyncio
async def test_init_creates_model_usage_table_and_indexes(tmp_path) -> None:
    path = tmp_path / "agent.db"
    ledger = UsageLedger(path)
    await ledger.init()
    await ledger.close()

    expected_columns = {
        "id", "logical_request_id", "attempt_index", "session_id", "turn_id",
        "trace_id", "span_id", "assistant_message_id", "parent_user_message_id",
        "query_source", "provider_id", "model_id",
        "variant", "agent", "mode", "task_type", "status", "started_at",
        "first_token_at", "completed_at", "duration_ms", "time_to_first_token_ms",
        "finish_reason", "tool_call_count", "input_tokens", "output_tokens",
        "reasoning_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
        "provider_total_tokens", "computed_total_tokens", "retry_count", "retryable",
        "cancelled_by_user", "context_exceeded", "error_type", "error_code",
        "error_message", "raw_usage_json", "provider_metadata_json",
        "ttft_stage_json", "created_at",
    }
    with sqlite3.connect(path) as connection:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert "model_usage" in tables
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(model_usage)")
        }
        assert expected_columns <= columns
        indexes = {
            row[1] for row in connection.execute("PRAGMA index_list(model_usage)")
        }
        assert {
            "idx_model_usage_started", "idx_model_usage_started_model",
            "idx_model_usage_session_turn", "idx_model_usage_query_source",
            "idx_model_usage_trace",
        } <= indexes


def test_sync_model_usage_writer_upserts_and_computes_totals(tmp_path) -> None:
    path = tmp_path / "facts.db"
    assert record_model_usage(
        usage_id="usage-1", logical_request_id="req-1", attempt_index=0,
        session_id="conv", turn_id="turn-1", query_source="main_turn",
        provider_id="deepseek", model_id="deepseek-chat", status="running",
        started_at="2026-11-27T10:00:00+00:00", duration_ms=1200,
        input_tokens=1000, output_tokens=100, cache_read_input_tokens=200,
        raw_usage={"prompt_tokens": 1000, "completion_tokens": 100},
        stage_timings={"queued_ms": 20, "network_ms": 400},
        db_path=path,
    )
    assert record_model_usage(
        usage_id="usage-1", attempt_index=0, session_id="conv", turn_id="turn-1",
        query_source="main_turn", provider_id="deepseek",
        model_id="deepseek-chat", status="completed",
        started_at="2026-11-27T10:00:00+00:00",
        first_token_at="2026-11-27T10:00:00.600000+00:00",
        completed_at="2026-11-27T10:00:01.200000+00:00", duration_ms=1200,
        input_tokens=1000, output_tokens=150, cache_read_input_tokens=200,
        error_message="", stage_timings={"queued_ms": 20, "network_ms": 400},
        db_path=path,
    )

    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT status, input_tokens, output_tokens, computed_total_tokens, "
            "time_to_first_token_ms, ttft_stage_json FROM model_usage"
        ).fetchone()
    assert row[0] == "completed"
    assert row[1] == 1000
    assert row[2] == 150
    assert row[3] == 1150
    assert row[4] == 600
    assert '"queued_ms":20' in row[5]


@pytest.mark.asyncio
async def test_stats_aggregates_canonical_model_usage_snapshot(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    yesterday = _day_string(1)
    two_days_ago = _day_string(2)

    await ledger.record_model_usage(
        usage_id="u1", logical_request_id="r1", session_id="conv", turn_id="turn-a",
        query_source="main_turn", provider_id="anthropic", model_id="claude-sonnet-4",
        status="completed", started_at=f"{yesterday}T10:00:00+00:00",
        first_token_at=f"{yesterday}T10:00:01+00:00",
        completed_at=f"{yesterday}T10:00:02+00:00", duration_ms=2000,
        input_tokens=1000, output_tokens=100, cache_read_input_tokens=400,
        stage_timings={"queued_ms": 30, "network_ms": 700, "first_content_ms": 1000, "decode_ms": 1000},
    )
    await ledger.record_model_usage(
        usage_id="u2", logical_request_id="r2", session_id="conv", turn_id="turn-b",
        query_source="main_turn", provider_id="deepseek", model_id="deepseek-chat",
        status="error", started_at=f"{yesterday}T11:00:00+00:00",
        duration_ms=500, input_tokens=200, output_tokens=0,
        error_type="rate_limit", error_code="429",
    )
    await ledger.record_model_usage(
        usage_id="u3", logical_request_id="r3", session_id="conv", turn_id="turn-c",
        query_source="main_turn", provider_id="anthropic", model_id="claude-sonnet-4",
        status="completed", started_at=f"{two_days_ago}T09:00:00+00:00",
        duration_ms=800, input_tokens=300, output_tokens=30,
        time_to_first_token_ms=300,
    )
    await ledger.record_turn(
        turn_id="turn-a", conversation_id="conv", model="claude-sonnet-4",
        input_tokens=1000, output_tokens=100, latency_ms=2000,
        status="completed", created_at=f"{yesterday}T10:00:00+00:00",
    )
    await ledger.record_turn(
        turn_id="turn-b", conversation_id="conv", model="deepseek-chat",
        input_tokens=200, output_tokens=0, latency_ms=500,
        status="failed", created_at=f"{yesterday}T11:00:00+00:00",
    )
    await ledger.record_tool(
        call_id="call-1", turn_id="turn-a", tool_name="read_file",
        duration_ms=20, status="completed", created_at=f"{yesterday}T10:00:01+00:00",
    )
    await ledger.record_tool(
        call_id="call-2", turn_id="turn-b", tool_name="local_exec",
        duration_ms=40, status="failed", error_kind="timeout",
        created_at=f"{yesterday}T11:00:01+00:00",
    )

    snapshot = await ledger.stats(days=7)
    await ledger.close()

    summary = snapshot["summary"]
    assert snapshot["source"] == "agent-db"
    assert summary["totalTokens"] == 1630
    assert summary["inputTokens"] == 1500
    assert summary["outputTokens"] == 130
    assert summary["cacheReadTokens"] == 400
    assert summary["cacheHitRate"] == pytest.approx(400 / 1500)
    assert summary["modelRequestCount"] == 3
    assert summary["modelErrorRate"] == pytest.approx(1 / 3)
    assert summary["totalTurns"] == 2
    assert summary["toolCallCount"] == 2
    assert summary["toolErrorRate"] == pytest.approx(0.5)
    assert summary["avgTimeToFirstTokenMs"] == 650
    assert summary["activeDays"] == 2
    assert summary["peakDayTokens"] == 1300
    assert summary["favoriteModel"]["modelId"] == "claude-sonnet-4"

    models = {row["modelId"]: row for row in snapshot["models"]}
    assert models["claude-sonnet-4"]["requestCount"] == 2
    assert models["claude-sonnet-4"]["totalTokens"] == 1430
    assert models["deepseek-chat"]["totalTokens"] == 200
    assert sum(row["share"] for row in snapshot["models"]) == pytest.approx(1.0)

    daily_models = {day["date"]: day["models"] for day in snapshot["dailyModelUsage"]}
    assert any(model["modelId"] == "claude-sonnet-4" for model in daily_models[yesterday])
    heatmap_cells = [
        cell for week in snapshot["heatmap"]["weeks"] for cell in week["days"] if cell
    ]
    yesterday_cell = next(cell for cell in heatmap_cells if cell["date"] == yesterday)
    assert yesterday_cell["totalTokens"] == 1300
    assert yesterday_cell["turnCount"] == 2
    assert yesterday_cell["toolCallCount"] == 2
    assert snapshot["heatmap"]["maxTokens"] == 1300
    assert snapshot["ttft"]["samples"] == 2
    assert snapshot["ttft"]["stages"]["queued"]["avg_ms"] == 30


@pytest.mark.asyncio
async def test_stats_all_range_and_timezone_buckets_by_local_day(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    await ledger.record_model_usage(
        usage_id="u1", session_id="conv", turn_id="turn-1",
        model_id="deepseek-chat", status="completed",
        started_at="2026-11-27T20:00:00+00:00", duration_ms=1000,
        input_tokens=100, output_tokens=10,
    )
    snapshot = await ledger.stats(
        days=0, range_key="all", time_zone="Asia/Shanghai",
        now=datetime(2026, 11, 28, 4, tzinfo=UTC),
    )
    await ledger.close()

    assert snapshot["rangeKey"] == "all"
    assert snapshot["timeZone"] == "Asia/Shanghai"
    assert snapshot["heatmap"]["startDate"] == "2026-11-28"
    # 20:00 UTC is 04:00 next day in Shanghai.
    target = next(day for day in snapshot["dailyModelUsage"] if day["date"] == "2026-11-28")
    assert target["models"] == [{"modelId": "deepseek-chat", "totalTokens": 110}]


@pytest.mark.asyncio
async def test_model_usage_survives_turn_fact_retention(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    expired = (
        datetime.now(UTC) - timedelta(days=USAGE_FACT_RETENTION_DAYS + 5)
    ).isoformat(timespec="seconds")
    await ledger.record_model_usage(
        usage_id="old-model", session_id="conv", model_id="deepseek-chat",
        status="completed", started_at=expired, input_tokens=10, output_tokens=1,
        completed_at=expired,
    )
    await ledger.record_turn(
        turn_id="old-turn", conversation_id="conv", model="deepseek-chat",
        input_tokens=10, output_tokens=1, status="completed", created_at=expired,
    )
    await ledger.stats(days=30)
    await ledger.close()

    path = tmp_path / "agent.db"
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM model_usage WHERE id = 'old-model'").fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM turn_usage WHERE turn_id = 'old-turn'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_app_stats_endpoint_returns_zcode_snapshot_shape(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    today = _day_string(0)
    await ledger.record_model_usage(
        usage_id="u1", session_id="conv", turn_id="turn-1",
        provider_id="deepseek", model_id="deepseek-chat", status="completed",
        started_at=f"{today}T10:00:00+00:00", duration_ms=1000,
        input_tokens=100, output_tokens=10,
    )
    result = await get_app_usage_stats(
        AppServices(usage_ledger=ledger), range_key="7d", time_zone="UTC",
    )
    await ledger.close()

    assert set(result) == {
        "range", "generatedAt", "timeZone", "source", "summary", "heatmap",
        "dailyModelUsage", "models", "tools",
    }
    assert result["range"] == "7d"
    assert isinstance(result["generatedAt"], int)
    assert result["source"] == "agent-db"
    assert result["summary"]["totalTokens"] == 110
    assert result["models"][0]["modelId"] == "deepseek-chat"
    assert result["models"][0]["requestCount"] == 1
    assert result["models"][0]["share"] == 1.0
    assert result["heatmap"]["weeks"]


@pytest.mark.asyncio
async def test_stats_handler_accepts_range_and_timezone(tmp_path) -> None:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    result = await get_usage_stats(
        AppServices(usage_ledger=ledger), days=7, model=None,
        range_key="30d", time_zone="UTC",
    )
    await ledger.close()

    assert result["rangeKey"] == "30d"
    assert result["range"]["days"] == 30
    assert "summary" in result and "heatmap" in result


def test_app_stats_route_is_registered() -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.services = AppServices()
    response = TestClient(app).get("/api/usage/app-stats?range=all&timeZone=UTC")
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "agent-db"
    assert body["range"] == "all"


def test_aggregate_ttft_handles_missing_and_present_stages() -> None:
    report = aggregate_ttft([
        {"time_to_first_token_ms": 100, "ttft_stage": {"queued_ms": 10, "network_ms": 40}},
        {"time_to_first_token_ms": 300, "ttft_stage": {"queued_ms": 30, "network_ms": 80}},
        {"time_to_first_token_ms": None},
    ])
    assert report["samples"] == 2
    assert report["avg_ms"] == 200
    assert report["p95_ms"] == 300
    assert report["stages"]["queued"]["avg_ms"] == 20
    assert report["stages"]["network"]["samples"] == 2


def test_ttft_stage_durations_leave_missing_marks_unfilled() -> None:
    from atlas.models.usage_meter import ttft_stage_durations

    stages = ttft_stage_durations(
        queued_at=10.0, request_sent_at=10.05,
        first_provider_event_at=10.30, first_content_at=10.40,
        completed_at=11.40,
    )
    assert stages == {
        "queued_ms": 50, "network_ms": 250,
        "first_content_ms": 400, "decode_ms": 1000,
    }
    assert ttft_stage_durations(queued_at=10.0, first_content_at=10.2) == {
        "first_content_ms": 200,
    }


def test_token_meter_persists_a_completed_attempt_fact() -> None:
    from atlas.models.usage_meter import TokenMeter
    from atlas.usage import usage_fact_db_path

    path = usage_fact_db_path()
    meter = TokenMeter(model="meter-fact-test", query_source="main_turn")
    assert meter.record(
        "attempt-1", {"prompt_tokens": 300, "completion_tokens": 30},
        first_token_ms=120,
        stage_timings={"queued_ms": 10, "network_ms": 110},
    ) is True

    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT model_id, query_source, status, input_tokens, output_tokens, "
            "time_to_first_token_ms, ttft_stage_json FROM model_usage "
            "WHERE model_id = 'meter-fact-test' ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
    assert row[:6] == ("meter-fact-test", "main_turn", "completed", 300, 30, 120)
    assert '"network_ms":110' in row[6]
