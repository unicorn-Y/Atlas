"""A3: ``/api/schedules`` runs on the Wave 6 ScheduleEngine facade.

Fake clock + temporary JSON state file only: no APScheduler, no sleep, no real
time. Checks creation, listing, pause/resume, manual ``run_now`` (dispatch +
history), duplicate/validation errors, legacy DTO shape, and the HTTP surface.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.schedules_router import (
    ScheduleConflictError,
    ScheduleFacade,
    ScheduleValidationError,
)
from atlas.automation.schedule_engine import ScheduleEngine
from atlas.automation.schedule_store import ScheduleStore

# Keep the fixture outside the repository but portable: the old D:\Atlas path
# only existed on the machine that originally produced the baseline.
_W7_TMP = Path(tempfile.gettempdir()) / "atlas-w7-schedules"

_DTO_FIELDS = {
    "id", "name", "description", "trigger_type", "trigger_args", "action",
    "status", "tags", "created_at", "updated_at", "last_run_at", "next_run_at",
    "run_count", "runs",
}


class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


def _engine(tmp_path: Path, clock: FakeClock, dispatch: Any):
    store = ScheduleStore(tmp_path / "schedules.json")
    return ScheduleEngine(
        store,
        dispatch=dispatch,
        default_timezone="UTC",
        clock=clock,
    )


@pytest.mark.unit
def test_facade_create_list_pause_resume_and_run_now(tmp_path) -> None:
    import asyncio

    root = _W7_TMP / f"schedules-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    clock = FakeClock(datetime(2026, 11, 21, 6, 0, tzinfo=UTC))
    dispatched: list[dict[str, Any]] = []

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        dispatched.append(payload)
        return {"text": "ok", "session_id": "scheduler-session"}

    engine = _engine(root, clock, dispatch)
    facade = ScheduleFacade(engine=engine, legacy_scheduler=None)

    async def scenario() -> None:
        created = await facade.create(
            id="w7-task",
            name="W7 task",
            description="facade test",
            trigger_type="interval",
            trigger_args={"seconds": 60},
            action="agent:hello from schedule",
            tags=["w7"],
        )
        assert set(created) == _DTO_FIELDS, "response must stay ScheduledTask.to_dict-shaped"
        assert created["status"] == "active"
        assert created["next_run_at"], "an active task gets a computed occurrence"

        listing = facade.merged_list()
        assert [task["id"] for task in listing] == ["w7-task"]
        assert facade.active_count() == 1
        assert facade.get("w7-task")["trigger_type"] == "interval"

        paused = await facade.pause("w7-task")
        assert paused["status"] == "paused" and paused["next_run_at"] == ""
        assert facade.active_count() == 0

        resumed = await facade.resume("w7-task")
        assert resumed["status"] == "active" and resumed["next_run_at"]

        assert await facade.run_now("w7-task") is True
        assert len(dispatched) == 1
        payload = dispatched[0]
        assert payload["task_id"] == "w7-task"
        assert payload["message"] == "hello from schedule"
        history = engine.history("w7-task")
        assert history["total"] == 1
        assert history["records"][0]["status"] == "ok"

        # Manual run of a paused task dispatches once and restores paused.
        await facade.pause("w7-task")
        before = facade.get("w7-task")
        assert await facade.run_now("w7-task") is True
        assert len(dispatched) == 2
        after = facade.get("w7-task")
        assert after["status"] == "paused"
        assert after["next_run_at"] == before["next_run_at"] == ""
        assert engine.history("w7-task")["total"] == 2

        with pytest.raises(ScheduleConflictError):
            await facade.create(
                id="w7-task", name="dup", trigger_type="interval",
                trigger_args={"seconds": 60}, action="agent:dup",
            )
        with pytest.raises(ScheduleValidationError):
            await facade.create(
                id="w7-bad", name="bad", trigger_type="sometimes",
                trigger_args={}, action="agent:bad",
            )

        goal = await facade.create(
            id="goal-1", name="Goal", trigger_type="interval",
            trigger_args={"seconds": 60}, action="goal", tags=["goal"],
        )
        assert goal["action"] == "goal"
        assert [task["id"] for task in facade.goal_tasks()] == ["goal-1"]

        assert await facade.delete("w7-task") is True
        assert facade.get("w7-task") is None

    try:
        asyncio.run(scenario())
    finally:
        shutil.rmtree(root, ignore_errors=True)


@pytest.mark.unit
def test_facade_falls_back_to_legacy_scheduler() -> None:
    import asyncio

    class LegacyScheduler:
        def __init__(self) -> None:
            self.tasks: dict[str, Any] = {}
            self.runs = 0

        def get_task(self, task_id: str):
            return self.tasks.get(task_id)

        def list_tasks(self, status=None, tag=None):
            return list(self.tasks.values())

        async def add_task(self, task):
            self.tasks[task.id] = task
            return task

        async def update_task(self, task_id, **kwargs):
            task = self.tasks.get(task_id)
            if task is None:
                return None
            for key, value in kwargs.items():
                setattr(task, key, value)
            return task

        async def delete_task(self, task_id):
            return self.tasks.pop(task_id, None) is not None

        async def run_now(self, task_id):
            if task_id not in self.tasks:
                return False
            self.runs += 1
            return True

    from atlas.scheduler import TaskStatus

    legacy = LegacyScheduler()
    facade = ScheduleFacade(engine=None, legacy_scheduler=legacy)

    async def scenario() -> None:
        created = await facade.create(
            id="legacy-1", name="Legacy", trigger_type="interval",
            trigger_args={"seconds": 30}, action="agent:legacy",
        )
        assert created["id"] == "legacy-1"
        assert facade.uses_engine is False
        assert [task["id"] for task in facade.merged_list()] == ["legacy-1"]
        assert await facade.run_now("legacy-1") is True
        assert legacy.runs == 1
        paused = await facade.pause("legacy-1")
        assert paused["status"] == TaskStatus.PAUSED.value
        resumed = await facade.resume("legacy-1")
        assert resumed["status"] == TaskStatus.ACTIVE.value
        assert await facade.delete("legacy-1") is True

    asyncio.run(scenario())


@pytest.mark.unit
def test_schedule_http_routes_use_the_engine(tmp_path) -> None:

    from atlas.api.scheduling_router import router as scheduling_router

    root = _W7_TMP / f"schedules-http-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    clock = FakeClock(datetime(2026, 11, 21, 6, 0, tzinfo=UTC))
    dispatched: list[dict[str, Any]] = []

    async def dispatch(payload: dict[str, Any]) -> dict[str, Any]:
        dispatched.append(payload)
        return {"text": "ok"}

    engine = _engine(root, clock, dispatch)
    services = AppServices()
    services.schedule_engine = engine
    services.scheduler = None
    app = FastAPI()
    app.state.services = services
    app.include_router(scheduling_router)
    client = TestClient(app)
    try:
        response = client.post(
            "/api/schedules",
            json={
                "id": "http-task",
                "name": "HTTP task",
                "trigger_type": "interval",
                "trigger_args": {"seconds": 120},
                "action": "agent:from http",
                "tags": ["http"],
            },
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == _DTO_FIELDS

        listing = client.get("/api/schedules")
        assert listing.status_code == 200
        assert listing.json()["count"] == 1
        assert listing.json()["active_count"] == 1

        detail = client.get("/api/schedules/http-task")
        assert detail.status_code == 200 and detail.json()["name"] == "HTTP task"

        paused = client.post("/api/schedules/http-task/pause")
        assert paused.status_code == 200 and paused.json()["status"] == "paused"
        resumed = client.post("/api/schedules/http-task/resume")
        assert resumed.status_code == 200 and resumed.json()["status"] == "active"

        run = client.post("/api/schedules/http-task/run")
        assert run.status_code == 200
        assert len(dispatched) == 1
        assert dispatched[0]["message"] == "from http"

        missing = client.post("/api/schedules/nope/run")
        assert missing.status_code == 404
        deleted = client.delete("/api/schedules/http-task")
        assert deleted.status_code == 200
    finally:
        shutil.rmtree(root, ignore_errors=True)

    assert engine.list() == []
