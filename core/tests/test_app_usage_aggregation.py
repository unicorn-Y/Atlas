"""App usage aggregation: per-day/model/source, retention policy and exports."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import usage_router
from atlas.usage import (
    UsageLedger,
    empty_usage_stats,
    record_model_usage,
    usage_retention_policy,
)

pytestmark = pytest.mark.unit


def _run(coro):
    return asyncio.run(coro)


def _days_ago(days: int) -> str:
    return (datetime.now(UTC) - timedelta(days=days)).isoformat(timespec="seconds")


@pytest.fixture()
def ledger(tmp_path: Path):
    instance = UsageLedger(tmp_path / "atlas.db")
    _run(instance.init())
    db = tmp_path / "atlas.db"
    record_model_usage(
        usage_id="u1",
        session_id="s1",
        turn_id="t1",
        query_source="conversation",
        provider_id="openai",
        model_id="model-a",
        status="completed",
        started_at=_days_ago(0),
        duration_ms=1_000,
        input_tokens=100,
        output_tokens=50,
        db_path=db,
    )
    record_model_usage(
        usage_id="u2",
        session_id="s1",
        turn_id="t2",
        query_source="subagent",
        provider_id="anthropic",
        model_id="model-b",
        status="error",
        started_at=_days_ago(1),
        duration_ms=2_000,
        input_tokens=200,
        output_tokens=100,
        db_path=db,
    )
    record_model_usage(
        usage_id="u3",
        session_id="s2",
        turn_id="t3",
        query_source="automation",
        provider_id="openai",
        model_id="model-a",
        status="completed",
        started_at=_days_ago(1),
        duration_ms=500,
        input_tokens=50,
        output_tokens=25,
        db_path=db,
    )
    yield instance
    _run(instance.close())


def test_stats_aggregate_by_day_model_source_and_provider(ledger: UsageLedger) -> None:
    snapshot = _run(ledger.stats(days=7, range_key="7d", time_zone="UTC"))
    assert snapshot["rangeKey"] == "7d"
    assert {row["source"] for row in snapshot["sources"]} == {
        "conversation",
        "subagent",
        "automation",
    }
    by_source = {row["source"]: row for row in snapshot["sources"]}
    assert by_source["conversation"]["tokens"] == 150
    assert by_source["subagent"]["errors"] == 1
    assert by_source["subagent"]["requests"] == 1
    assert sum(row["requests"] for row in snapshot["sources"]) == 3

    assert {row["provider"] for row in snapshot["providers"]} == {"openai", "anthropic"}
    by_provider = {row["provider"]: row for row in snapshot["providers"]}
    assert by_provider["openai"]["requests"] == 2
    assert by_provider["anthropic"]["errors"] == 1

    daily = {row["date"]: row for row in snapshot["dailySourceUsage"]}
    assert len(daily) == 7
    today = datetime.now(UTC).date().isoformat()
    yesterday = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()
    assert {row["source"] for row in daily[today]["sources"]} == {"conversation"}
    assert {row["source"] for row in daily[yesterday]["sources"]} == {
        "subagent",
        "automation",
    }
    assert snapshot["retention"]["modelPermanent"] is True

    # Per-model rows keep the ZCode aliases used by the dashboard.
    model_rows = {row["model"]: row for row in snapshot["models"]}
    assert model_rows["model-a"]["totalTokens"] == 225
    assert model_rows["model-b"]["errors"] == 1
    assert model_rows["model-b"]["share"] > model_rows["model-a"]["share"]


def test_range_all_includes_every_retained_request_row(ledger: UsageLedger) -> None:
    snapshot = _run(ledger.stats(days=0, range_key="all", time_zone="UTC"))
    assert snapshot["rangeKey"] == "all"
    assert snapshot["totals"]["requests"] == 3
    assert len(snapshot["dailySourceUsage"]) >= 2


def test_retention_policy_and_pruning_follow_environment(
    ledger: UsageLedger,
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ATLAS_MODEL_USAGE_RETENTION_DAYS", "7")
    policy = usage_retention_policy()
    assert policy["modelDays"] == 7
    assert policy["modelPermanent"] is False

    record_model_usage(
        usage_id="old",
        session_id="s0",
        turn_id="t0",
        query_source="conversation",
        provider_id="openai",
        model_id="model-old",
        status="completed",
        started_at=_days_ago(30),
        duration_ms=10,
        input_tokens=1,
        output_tokens=1,
        db_path=tmp_path / "atlas.db",
    )
    snapshot = _run(ledger.stats(days=7, range_key="7d", time_zone="UTC"))
    assert "model-old" not in {row["model"] for row in snapshot["models"]}
    assert snapshot["retention"]["modelDays"] == 7


def test_empty_snapshot_declares_retention_and_source_shape() -> None:
    snapshot = empty_usage_stats(days=7, range_key="7d")
    assert snapshot["sources"] == []
    assert snapshot["providers"] == []
    assert snapshot["dailySourceUsage"]
    assert snapshot["retention"]["factDays"] >= 0


class _FakeLedger:
    def __init__(self, snapshot: dict) -> None:
        self.snapshot = snapshot
        self.calls: list[dict] = []

    def stats(self, **kwargs):
        self.calls.append(kwargs)
        return self.snapshot


def _snapshot() -> dict:
    return {
        "source": "agent-db",
        "generated_at": "2026-11-29T00:00:00+00:00",
        "range": {"days": 7, "start": "2026-11-23", "end": "2026-11-29"},
        "rangeKey": "7d",
        "timeZone": "UTC",
        "totals": {"tokens": 300, "requests": 3},
        "daily": [
            {
                "date": "2026-11-29",
                "models": {},
                "totals": {
                    "input_tokens": 10,
                    "output_tokens": 5,
                    "tokens": 15,
                    "turns": 1,
                    "cost": 0.01,
                },
            }
        ],
        "models": [
            {
                "model": "=formula-model",
                "input_tokens": 10,
                "output_tokens": 5,
                "tokens": 15,
                "requests": 1,
                "turns": 1,
                "errors": 0,
                "share": 1.0,
            }
        ],
        "sources": [
            {
                "source": "conversation",
                "input_tokens": 10,
                "output_tokens": 5,
                "tokens": 15,
                "requests": 1,
                "errors": 0,
                "share": 1.0,
            }
        ],
        "providers": [
            {
                "provider": "openai",
                "input_tokens": 10,
                "output_tokens": 5,
                "tokens": 15,
                "requests": 1,
                "errors": 0,
                "share": 1.0,
            }
        ],
        "tools": [
            {
                "tool_name": "read_file",
                "count": 1,
                "callCount": 1,
                "errors": 0,
                "errorCount": 0,
                "errorRate": 0.0,
                "avg_duration_ms": 10,
                "avgDurationMs": 10,
                "duration_ms": 10,
            }
        ],
        "summary": {},
        "heatmap": {"weeks": []},
        "dailyModelUsage": [],
        "retention": {"factDays": 30, "modelDays": 0},
    }


def test_csv_export_per_group_and_formula_escaping() -> None:
    services = SimpleNamespace(usage_ledger=_FakeLedger(_snapshot()))
    source = _run(
        usage_router.export_usage(
            services,
            format="csv",
            range_key="7d",
            time_zone="UTC",
            group_by="source",
            model=None,
            days=7,
        )
    )
    assert source.media_type.startswith("text/csv")
    text = source.body.decode("utf-8")
    assert text.startswith("\ufeffsource,input_tokens")
    assert "conversation,10,5,15,1,0,1.0" in text

    model = _run(
        usage_router.export_usage(
            services,
            format="csv",
            range_key="7d",
            time_zone="UTC",
            group_by="model",
            model=None,
            days=7,
        )
    )
    model_text = model.body.decode("utf-8")
    # A model named like a formula must not execute in a spreadsheet.
    assert "'=formula-model" in model_text

    day = _run(
        usage_router.export_usage(
            services,
            format="csv",
            range_key="7d",
            time_zone="UTC",
            group_by="day",
            model=None,
            days=7,
        )
    )
    assert "date,input_tokens,output_tokens,tokens,turns,cost" in day.body.decode("utf-8")

    tool = _run(
        usage_router.export_usage(
            services,
            format="csv",
            range_key="7d",
            time_zone="UTC",
            group_by="tool",
            model=None,
            days=7,
        )
    )
    assert "read_file,1,0,0.0,10,10" in tool.body.decode("utf-8")


def test_json_export_contains_full_snapshot() -> None:
    fake = _FakeLedger(_snapshot())
    services = SimpleNamespace(usage_ledger=fake)
    response = _run(
        usage_router.export_usage(
            services,
            format="json",
            range_key="7d",
            time_zone="UTC",
            group_by="day",
            model="model-a",
            days=7,
        )
    )
    payload = json.loads(response.body)
    assert payload["format"] == "atlas-usage-export"
    assert payload["snapshot"]["rangeKey"] == "7d"
    assert fake.calls[0]["range_key"] == "7d"
    assert fake.calls[0]["model"] == "model-a"
    assert response.headers["x-atlas-local-only"] == "1"


def test_retention_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_USAGE_FACT_RETENTION_DAYS", "14")
    result = _run(usage_router.get_usage_retention())
    assert result["retention"]["factDays"] == 14
    assert result["local_only"] is True
