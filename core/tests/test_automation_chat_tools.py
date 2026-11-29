"""CronCreate/List/Update/Delete/PauseSelf chat tools write the UI AutomationStore."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from atlas.automation.chat_tools import TOOL_NAMES, cron_tool_schemas, dispatch_cron_tool
from atlas.automation.engine import AutomationEngine
from atlas.automation.store import AutomationStore


def _engine(tmp_path: Path) -> AutomationEngine:
    return AutomationEngine(AutomationStore(tmp_path / "data" / "automations.toml"))


@pytest.mark.asyncio
async def test_cron_create_list_update_delete_roundtrip(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    created = await dispatch_cron_tool(
        "CronCreate",
        {
            "name": "晨报",
            "schedule": "0 9 * * 1-5",
            "prompt": "汇总昨日进展",
            "timezone": "Asia/Shanghai",
            "targetTaskId": "task-42",
            "max_runs": 10,
            "end_at": "2031-01-01T00:00:00+00:00",
        },
        engine=engine,
    )
    assert created["ok"] is True
    automation = created["automation"]
    assert automation["trigger"]["kind"] == "cron"
    assert automation["trigger"]["tz"] == "Asia/Shanghai"
    assert automation["target_task_id"] == "task-42"
    assert automation["max_runs"] == 10
    assert "task-42" == engine.store.get(automation["id"])["target_task_id"]

    listed = await dispatch_cron_tool("CronList", {}, engine=engine)
    assert listed["count"] == 1
    assert listed["automations"][0]["id"] == automation["id"]

    updated = await dispatch_cron_tool(
        "CronUpdate",
        {"id": automation["id"], "intervalUnit": "hour", "interval": 2, "name": "两小时报告"},
        engine=engine,
    )
    assert updated["ok"] is True
    assert updated["automation"]["trigger"]["kind"] == "interval"
    assert updated["automation"]["trigger"]["every_seconds"] == 7200
    assert updated["automation"]["name"] == "两小时报告"

    deleted = await dispatch_cron_tool("CronDelete", {"id": automation["id"]}, engine=engine)
    assert deleted == {"ok": True, "deleted": True, "id": automation["id"]}
    assert engine.store.get(automation["id"]) is None


@pytest.mark.asyncio
async def test_interval_text_and_iso_schedules_normalize(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    every = await dispatch_cron_tool("CronCreate", {"prompt": "巡检", "schedule": "every 30 minutes"}, engine=engine)
    assert every["automation"]["trigger"]["every_seconds"] == 1800
    once = await dispatch_cron_tool(
        "CronCreate", {"prompt": "一次性", "schedule": "2030-05-01T09:00:00+08:00"}, engine=engine,
    )
    assert once["automation"]["trigger"]["kind"] == "date"
    bad = await dispatch_cron_tool("CronCreate", {"prompt": "x", "schedule": "not a cron!!"}, engine=engine)
    assert bad["ok"] is False and bad["code"] == "invalid_schedule"


@pytest.mark.asyncio
async def test_create_limit_failure_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_AUTOMATION_MAX_COUNT", "1")
    engine = _engine(tmp_path)
    first = await dispatch_cron_tool("CronCreate", {"prompt": "one", "schedule": "0 1 * * *"}, engine=engine)
    assert first["ok"] is True
    second = await dispatch_cron_tool("CronCreate", {"prompt": "two", "schedule": "0 2 * * *"}, engine=engine)
    assert second["ok"] is False
    assert second["code"] == "automation_limit_reached"
    assert second["maximum"] == 1
    assert "删除" in second["remedy"]


@pytest.mark.asyncio
async def test_cron_pause_self_by_bound_task_and_explicit_id(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    created = await dispatch_cron_tool(
        "CronCreate", {"prompt": "自暂停", "schedule": "0 9 * * *", "targetTaskId": "task-self"}, engine=engine,
    )
    automation_id = created["automation"]["id"]
    paused = await dispatch_cron_tool(
        "CronPauseSelf", {"reason": "finished the work"}, engine=engine, task_id="task-self",
    )
    assert paused == {"ok": True, "id": automation_id, "paused": True}
    assert engine.store.get(automation_id)["state"]["paused_reason"] == "cron-pause-self"

    resumed = await dispatch_cron_tool("CronPauseSelf", {"id": automation_id, "paused": False}, engine=engine)
    assert resumed["paused"] is False
    assert engine.store.get(automation_id)["state"]["paused_reason"] in {"", None}

    missing = await dispatch_cron_tool("CronPauseSelf", {}, engine=engine)
    assert missing["ok"] is False and missing["code"] == "no_current_automation"


@pytest.mark.asyncio
async def test_cron_pause_self_reports_ambiguous_binding(tmp_path: Path) -> None:
    engine = _engine(tmp_path)
    for suffix in ("a", "b"):
        await dispatch_cron_tool(
            "CronCreate",
            {"prompt": f"task {suffix}", "schedule": "0 9 * * *", "targetTaskId": "shared-task"},
            engine=engine,
        )
    result = await dispatch_cron_tool("CronPauseSelf", {}, engine=engine, task_id="shared-task")
    assert result["ok"] is False
    assert result["code"] == "ambiguous_current_automation"
    assert len(result["candidates"]) == 2


def test_schemas_cover_required_tool_family() -> None:
    names = [schema["function"]["name"] for schema in cron_tool_schemas()]
    assert names == list(TOOL_NAMES)
    create = next(schema for schema in cron_tool_schemas() if schema["function"]["name"] == "CronCreate")
    properties = create["function"]["parameters"]["properties"]
    assert "intervalUnit" in properties and "targetTaskId" in properties
    json.dumps(create)  # schema remains JSON-serializable for tool registration
