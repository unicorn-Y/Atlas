"""Local usage-fact and TTFT diagnostics endpoints."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.diagnostics_router import (
    export_usage_facts,
    get_ttft_diagnostics,
    get_usage_facts_diagnostics,
    router,
)
from atlas.usage import UsageLedger

pytestmark = pytest.mark.unit


async def _ledger_with_facts(tmp_path) -> UsageLedger:
    ledger = UsageLedger(tmp_path / "agent.db")
    await ledger.init()
    now = datetime.now(UTC).isoformat(timespec="seconds")
    await ledger.record_model_usage(
        usage_id="u1", logical_request_id="req-1", session_id="conv",
        turn_id="turn-1", query_source="main_turn", provider_id="deepseek",
        model_id="deepseek-chat", status="completed", started_at=now,
        first_token_at=now, completed_at=now, duration_ms=900,
        time_to_first_token_ms=250, input_tokens=100, output_tokens=10,
        error_message="Bearer sk-secret-value rejected",
        raw_usage={"prompt_tokens": 100, "completion_tokens": 10},
        provider_metadata={"secret": "hidden-value"},
        stage_timings={"queued_ms": 15, "network_ms": 235, "first_content_ms": 250, "decode_ms": 650},
    )
    await ledger.record_model_usage(
        usage_id="u2", logical_request_id="req-2", session_id="conv",
        turn_id="turn-2", query_source="main_turn", provider_id="deepseek",
        model_id="deepseek-chat", status="error", started_at=now,
        duration_ms=120, input_tokens=0, output_tokens=0,
        error_type="rate_limit", error_code="429",
        error_message="rate limited",
    )
    return ledger


@pytest.mark.asyncio
async def test_usage_facts_endpoint_redacts_provider_metadata(tmp_path) -> None:
    ledger = await _ledger_with_facts(tmp_path)
    try:
        result = await get_usage_facts_diagnostics(
            AppServices(usage_ledger=ledger), days=30, model=None,
            status=None, limit=50,
        )
    finally:
        await ledger.close()

    assert result["count"] == 2
    assert result["local_only"] is True
    assert result["secrets_included"] is False
    fact = next(row for row in result["facts"] if row["id"] == "u1")
    assert "provider_metadata" not in fact
    assert "provider_metadata_json" not in fact
    assert "hidden-value" not in json.dumps(fact, ensure_ascii=False)
    assert "sk-secret-value" not in fact["error_message"]
    assert fact["raw_usage"] == {"prompt_tokens": 100, "completion_tokens": 10}
    assert fact["ttft_stage"]["network_ms"] == 235


@pytest.mark.asyncio
async def test_ttft_diagnostics_reports_stage_summary(tmp_path) -> None:
    ledger = await _ledger_with_facts(tmp_path)
    try:
        result = await get_ttft_diagnostics(
            AppServices(usage_ledger=ledger), days=7, limit=50,
        )
    finally:
        await ledger.close()

    assert result["summary"]["samples"] == 1
    assert result["summary"]["avg_ms"] == 250
    assert result["summary"]["stages"]["queued"]["avg_ms"] == 15
    sample = next(item for item in result["samples"] if item["id"] == "u1")
    assert sample["model"] == "deepseek-chat"
    assert sample["ttft_ms"] == 250
    assert sample["stages"]["decode_ms"] == 650


@pytest.mark.asyncio
async def test_usage_facts_export_is_ndjson(tmp_path) -> None:
    ledger = await _ledger_with_facts(tmp_path)
    try:
        response = await export_usage_facts(
            AppServices(usage_ledger=ledger), days=30, model=None,
            status="completed", limit=50,
        )
    finally:
        await ledger.close()

    assert response.media_type == "application/x-ndjson"
    assert "attachment" in response.headers["content-disposition"]
    lines = [line for line in response.body.decode("utf-8").splitlines() if line]
    assert len(lines) == 1
    row = json.loads(lines[0])
    assert row["id"] == "u1"
    assert "provider_metadata" not in row


def test_usage_fact_diagnostics_routes_are_registered() -> None:
    app = FastAPI()
    app.include_router(router)
    app.state.services = AppServices()
    client = TestClient(app)
    assert client.get("/api/diagnostics/usage-facts").status_code == 200
    assert client.get("/api/diagnostics/ttft").status_code == 200
    export = client.get("/api/diagnostics/usage-facts/export")
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("application/x-ndjson")
