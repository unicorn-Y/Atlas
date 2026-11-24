"""W9-1: ScheduleEngine-first compatibility helpers (legacy scheduler fallback)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.api import schedule_compat


class FakeEngine:
    def __init__(self) -> None:
        self.rows = {
            "t1": {
                "id": "t1", "name": "nightly", "status": "active",
                "action": "agent:do work", "runs": [], "tags": [], "session_id": "",
                "trigger_type": "interval", "trigger_args": {"minutes": 5},
            },
        }
        self.deleted: list[str] = []
        self.dispatched: list[dict] = []
        self.paused: list[str] = []

    @property
    def path(self):
        return "C:/tmp/schedule-engine.json"

    def list(self):
        return list(self.rows.values())

    def get(self, task_id):
        return self.rows.get(task_id)

    def create(self, **kwargs):
        row = {"id": kwargs.get("id"), "name": kwargs.get("name"), "status": "active",
               "action": kwargs.get("action"), "runs": [], "tags": []}
        self.rows[row["id"]] = row
        return row

    def delete(self, task_id):
        self.deleted.append(task_id)
        return self.rows.pop(task_id, None) is not None

    def build_payload(self, view, *, task_id, reason="manual", **_kwargs):
        return {"task_id": task_id, "action": view.get("action"), "reason": reason}

    async def dispatch(self, payload):
        self.dispatched.append(payload)
        return {"ok": True}

    def pause(self, task_id):
        self.paused.append(task_id)
        return self.rows.get(task_id)

    def recovery_report(self):
        return [{"id": "t1", "status": "recovered"}]


class FakeScheduler:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.ran: list[str] = []
        self.updated: list[tuple[str, object]] = []

    def list_tasks(self):
        return [SimpleNamespace(to_dict=lambda: {"id": "legacy-1", "name": "legacy"})]

    async def add_task(self, task):
        return SimpleNamespace(to_dict=lambda: {"id": task.id, "name": task.name})

    async def delete_task(self, task_id):
        self.deleted.append(task_id)
        return task_id == "legacy-1"

    async def run_now(self, task_id):
        self.ran.append(task_id)
        return task_id == "legacy-1"

    async def update_task(self, task_id, *, status):
        self.updated.append((task_id, status))
        return SimpleNamespace(id=task_id)


@pytest.mark.unit
def test_engine_preferred_for_list_and_status() -> None:
    services = SimpleNamespace(schedule_engine=FakeEngine(), scheduler=FakeScheduler())
    tasks = schedule_compat.list_tasks(services)
    assert tasks[0]["id"] == "t1"
    status = schedule_compat.schedule_status(services)
    assert status["source"] == "schedule_engine"
    assert status["task_count"] == 1
    assert status["active_count"] == 1
    assert status["recovery_report"]


@pytest.mark.unit
def test_legacy_fallback_when_no_engine() -> None:
    services = SimpleNamespace(schedule_engine=None, scheduler=FakeScheduler())
    assert schedule_compat.list_tasks(services) == [{"id": "legacy-1", "name": "legacy"}]
    status = schedule_compat.schedule_status(services)
    assert status["source"] == "services.scheduler"


@pytest.mark.unit
async def test_create_uses_engine_except_for_goal_rows() -> None:
    engine = FakeEngine()
    legacy = FakeScheduler()
    services = SimpleNamespace(schedule_engine=engine, scheduler=legacy)
    created = await schedule_compat.create_task(services, {
        "id": "t2", "message": "hello", "trigger_type": "interval",
        "trigger_args": {"minutes": 1},
    })
    assert created["id"] == "t2"
    assert engine.rows["t2"]["action"] == "agent:hello"
    goal = await schedule_compat.create_task(services, {
        "id": "g1", "message": "goal work", "goal": "ship it",
    })
    assert goal["id"] == "g1"
    assert engine.rows.get("g1") is None


@pytest.mark.unit
async def test_delete_run_and_pause_prefer_engine() -> None:
    engine = FakeEngine()
    legacy = FakeScheduler()
    services = SimpleNamespace(schedule_engine=engine, scheduler=legacy)
    assert await schedule_compat.delete_task(services, "t1") is True
    assert engine.deleted == ["t1"]
    assert legacy.deleted == []
    engine.rows["t1"] = {"id": "t1", "name": "nightly", "status": "active",
                         "action": "agent:do work", "runs": [], "tags": []}
    assert await schedule_compat.run_task_now(services, "t1") is True
    assert engine.dispatched and engine.dispatched[0]["reason"] == "manual"
    assert await schedule_compat.pause_run_task(services, "schedule:t1") is True
    assert engine.paused == ["t1"]
    assert await schedule_compat.pause_run_task(services, "run-not-a-schedule") is False


@pytest.mark.unit
async def test_legacy_goal_pause_falls_back() -> None:
    legacy = FakeScheduler()
    services = SimpleNamespace(schedule_engine=FakeEngine(), scheduler=legacy)
    # Engine does not own this id, so the legacy scheduler is asked.
    assert await schedule_compat.pause_run_task(services, "schedule:legacy-1") is True
    assert legacy.updated and legacy.updated[0][0] == "legacy-1"