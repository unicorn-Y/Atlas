"""Automation session binding (targetTaskId) + maxRuns/endAt store semantics."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.automation.engine import AutomationEngine, compute_next_run_at
from atlas.automation.store import AutomationStore, AutomationValidationError, normalize_record, validate_record


def test_target_task_id_roundtrip_and_validation(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path / "automations.toml")
    saved = store.put({
        "name": "会话绑定",
        "target_task_id": "conv-123",
        "trigger": {"kind": "cron", "cron_expr": "0 8 * * *"},
        "payload": {"kind": "agent_turn", "message": "在会话里执行"},
    })
    assert saved["target_task_id"] == "conv-123"
    assert store.get(saved["id"])["target_task_id"] == "conv-123"
    assert saved["location_kind"] == "local"

    bad = normalize_record({"name": "bad", "target_task_id": "x" * 201})
    with pytest.raises(AutomationValidationError, match="target_task_id"):
        validate_record(bad)


def test_max_runs_and_end_at_limit_next_run() -> None:
    record = normalize_record({
        "name": "limited",
        "max_runs": 1,
        "end_at": "2030-01-01T00:00:00+00:00",
        "trigger": {"kind": "interval", "every_seconds": 60},
    })
    assert compute_next_run_at(record) != ""
    record["state"]["run_count"] = 1
    assert compute_next_run_at(record) == ""
    record["state"]["run_count"] = 0
    record["end_at"] = "2000-01-01T00:00:00+00:00"
    assert compute_next_run_at(record) == ""


@pytest.mark.asyncio
async def test_engine_dispatches_bound_target_task_and_skips_after_max_runs(tmp_path: Path) -> None:
    calls: list[dict] = []

    async def dispatch(payload: dict) -> dict:
        calls.append(payload)
        return {"text": "ok"}

    engine = AutomationEngine(AutomationStore(tmp_path / "automations.toml"), dispatch_turn=dispatch)
    saved = engine.store.put({
        "name": "bound",
        "target_task_id": "task-bound-1",
        "max_runs": 1,
        "trigger": {"kind": "interval", "every_seconds": 3600},
        "payload": {"kind": "agent_turn", "message": "run"},
    })
    result = await engine.execute_payload(saved["id"], "manual")
    assert result["status"] == "ok"
    assert result["conversation_id"] == "task-bound-1"
    assert calls[0]["conversation_id"] == "task-bound-1"
    assert calls[0]["target_task_id"] == "task-bound-1"

    # Simulate the outcome write that run history performs.
    engine.apply_outcome(saved["id"], {**result, "status": "ok", "trigger": "manual"})
    assert engine.store.get(saved["id"])["state"]["run_count"] == 1
    skipped = await engine.execute_payload(saved["id"], "manual")
    assert skipped["status"] == "skipped"
    assert skipped["reason"] == "max-runs"
