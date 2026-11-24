"""W6-4 — Schedule backend + timed drive.

Every test is an isolated unit test (``tmp_path``, injected clock, fake
dispatch).  No wall-clock waits and no timezone downloads: ``zoneinfo`` uses the
bundled tz database through the host's ``tzdata``/Windows mapping.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from atlas.automation import schedule_store
from atlas.automation.schedule_engine import (
    ScheduleConflictError,
    ScheduleEngine,
    ScheduleValidationError,
)
from atlas.automation.tool_schedule import (
    TOOL_NAME,
    ScheduleTool,
    make_schedule_handler,
    schedule_tool_definition,
    schedule_tool_schema,
)
from atlas.scheduler import ScheduledTask, TaskStatus

NOW = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)


class FakeClock:
    """Mutable injected clock: every next-run decision is deterministic."""

    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def set(self, value: datetime) -> None:
        self.value = value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


class Dispatcher:
    """Records payloads and returns a mapping with a session id."""

    def __init__(self, *, session_id: str = "sess-1") -> None:
        self.calls: list[dict] = []
        self.session_id = session_id

    async def __call__(self, payload: dict) -> dict:
        self.calls.append(payload)
        return {"session_id": self.session_id}


def _engine(
    tmp_path,
    clock: FakeClock,
    dispatch=None,
    *,
    default_timezone: str = "UTC",
    **kwargs,
) -> ScheduleEngine:
    return ScheduleEngine(
        tmp_path / "schedule-state.json",
        dispatch=dispatch,
        default_timezone=default_timezone,
        clock=clock,
        **kwargs,
    )


def _internal(engine: ScheduleEngine, task_id: str) -> dict:
    return engine.store.snapshot()["tasks"][task_id]


# ---------------------------------------------------------------------------
# Cron / RRULE / timezone / DST
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_cron_next_run_math_uses_explicit_timezone(tmp_path):
    clock = FakeClock()
    engine = _engine(tmp_path, clock, Dispatcher())
    task = engine.create(
        name="morning",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "Asia/Shanghai"},
        action="agent:早上好",
    )
    # 09:00 Asia/Shanghai == 01:00 UTC; assert the UTC instant, not a local string.
    assert task["next_run_at"] == "2026-01-01T01:00:00+00:00"
    assert task["trigger_type"] == "cron"
    assert task["trigger_args"]["expression"] == "0 9 * * *"


@pytest.mark.unit
def test_interval_accepts_frontend_unit_args(tmp_path):
    clock = FakeClock()
    engine = _engine(tmp_path, clock, Dispatcher())
    task = engine.create(
        name="daily-interval",
        trigger_type="interval",
        trigger_args={"hours": 24},
        action="agent:每天",
    )
    assert task["next_run_at"] == "2026-01-02T00:00:00+00:00"
    assert task["trigger_args"]["hours"] == 24
    # The resolved anchor is persisted so a restart keeps the same phase.
    assert task["trigger_args"]["anchor"] == "2026-01-01T00:00:00+00:00"


@pytest.mark.unit
async def test_one_shot_date_fires_once_and_attaches_timezone(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    task = engine.create(
        name="one-shot",
        trigger_type="date",
        trigger_args={"at": "2026-01-01T09:00:00", "timezone": "Asia/Shanghai"},
        action="agent:一次性",
    )
    # A naive wall clock is resolved in the declared zone (09:00 +08:00 -> 01:00Z).
    assert task["next_run_at"] == "2026-01-01T01:00:00+00:00"

    await engine.tick()  # not due at 00:00Z
    assert dispatch.calls == []

    clock.set(datetime(2026, 1, 1, 1, 0, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["trigger_kind"] == "date"
    assert engine.get(task["id"])["next_run_at"] == ""

    clock.set(datetime(2026, 1, 1, 2, 0, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 1
    assert engine.get(task["id"])["run_count"] == 1
    assert engine.history(task["id"])["records"][0]["status"] == "ok"


@pytest.mark.unit
def test_cron_accepts_apscheduler_style_trigger_args(tmp_path):
    clock = FakeClock()  # 2026-01-01 is a Thursday
    engine = _engine(tmp_path, clock, Dispatcher())
    weekly = engine.create(
        name="weekly",
        trigger_type="cron",
        trigger_args={
            "hour": 9,
            "minute": 30,
            "day_of_week": "mon",
            "timezone": "UTC",
        },
        action="agent:周一报表",
    )
    assert weekly["next_run_at"] == "2026-01-05T09:30:00+00:00"

    numeric = engine.create(
        name="numeric-weekday",
        trigger_type="cron",
        trigger_args={"hour": 8, "day_of_week": 0, "timezone": "UTC"},
        action="agent:周一早会",
    )
    assert numeric["next_run_at"] == "2026-01-05T08:00:00+00:00"


@pytest.mark.unit
async def test_rrule_as_cron_family_preserves_public_trigger_type(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    task = engine.create(
        name="rrule-daily",
        trigger_type="cron",
        trigger_args={
            "rrule": "DTSTART:20260101T090000\nRRULE:FREQ=DAILY;COUNT=2",
            "timezone": "UTC",
        },
        action="agent:rrule",
    )
    assert task["trigger_type"] == "cron"
    assert "RRULE:FREQ=DAILY;COUNT=2" in task["trigger_args"]["rrule"]
    assert task["next_run_at"] == "2026-01-01T09:00:00+00:00"

    clock.set(datetime(2026, 1, 1, 9, 0, tzinfo=UTC))
    await engine.tick()
    assert engine.get(task["id"])["next_run_at"] == "2026-01-02T09:00:00+00:00"

    clock.set(datetime(2026, 1, 2, 9, 0, tzinfo=UTC))
    await engine.tick()
    assert engine.get(task["id"])["next_run_at"] == ""
    assert len(dispatch.calls) == 2
    history = engine.history(task["id"], limit=10)["records"]
    assert {entry["trigger_kind"] for entry in history} == {"rrule"}

    clock.set(datetime(2026, 1, 3, 9, 0, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 2


@pytest.mark.unit
async def test_dst_spring_forward_gap_is_skipped(tmp_path):
    # US DST 2026 starts on Sunday 2026-03-08 at 02:00; 02:30 does not exist.
    clock = FakeClock(datetime(2026, 3, 7, 12, 0, tzinfo=UTC))
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    task = engine.create(
        name="gap",
        trigger_type="cron",
        trigger_args={"expression": "30 2 * * *", "timezone": "America/New_York"},
        action="agent:gap",
    )
    # The nonexistent 2026-03-08 02:30 is skipped; next is 2026-03-09 02:30 EDT.
    assert task["next_run_at"] == "2026-03-09T06:30:00+00:00"

    clock.set(datetime(2026, 3, 8, 7, 30, tzinfo=UTC))
    await engine.tick()
    assert dispatch.calls == []

    clock.set(datetime(2026, 3, 9, 6, 30, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["scheduled_for"] == "2026-03-09T06:30:00+00:00"


@pytest.mark.unit
async def test_dst_fall_back_overlap_fires_only_at_the_earlier_instant(tmp_path):
    # US DST 2026 ends on Sunday 2026-11-01 at 02:00; 01:30 occurs twice.
    clock = FakeClock(datetime(2026, 10, 31, 12, 0, tzinfo=UTC))
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    task = engine.create(
        name="overlap",
        trigger_type="cron",
        trigger_args={"expression": "30 1 * * *", "timezone": "America/New_York"},
        action="agent:overlap",
    )
    assert task["next_run_at"] == "2026-11-01T05:30:00+00:00"

    clock.set(datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 1
    assert engine.get(task["id"])["next_run_at"] == "2026-11-02T06:30:00+00:00"

    # 06:45Z is the *second* 01:45 EST pass; it must not duplicate the earlier fire.
    clock.set(datetime(2026, 11, 1, 6, 45, tzinfo=UTC))
    await engine.tick()
    assert len(dispatch.calls) == 1


# ---------------------------------------------------------------------------
# Persistence / crash recovery
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_atomic_persistence_reload_does_not_duplicate_tasks(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    first = engine.create(
        name="cron",
        id="cron-1",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
        action="agent:a",
    )
    second = engine.create(
        name="interval",
        id="interval-1",
        trigger_type="interval",
        trigger_args={"every_seconds": 120},
        action="agent:b",
    )

    path = tmp_path / "schedule-state.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["version"] == 1
    assert set(document["tasks"]) == {"cron-1", "interval-1"}
    assert document["tasks"]["cron-1"]["next_run_at"] == first["next_run_at"]
    assert document["tasks"]["interval-1"]["next_run_at"] == second["next_run_at"]

    reloaded = _engine(tmp_path, clock, dispatch)
    tasks = reloaded.list()
    assert sorted(task["id"] for task in tasks) == ["cron-1", "interval-1"]
    assert len(tasks) == 2
    assert reloaded.get("cron-1")["next_run_at"] == first["next_run_at"]
    assert not list(tmp_path.glob(".*.tmp"))


@pytest.mark.unit
def test_atomic_write_failure_leaves_previous_state_untouched(tmp_path, monkeypatch):
    clock = FakeClock()
    engine = _engine(tmp_path, clock, Dispatcher())
    path = tmp_path / "schedule-state.json"

    def _boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(schedule_store, "atomic_write_text", _boom)
    with pytest.raises(OSError):
        engine.create(
            name="lost",
            trigger_type="cron",
            trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
            action="agent:lost",
        )
    assert engine.list() == []
    assert not path.exists()

    monkeypatch.undo()
    engine.create(
        name="kept",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
        action="agent:kept",
    )
    assert len(engine.list()) == 1
    assert json.loads(path.read_text(encoding="utf-8"))["tasks"]


@pytest.mark.unit
def test_public_dto_roundtrips_through_legacy_scheduled_task(tmp_path):
    clock = FakeClock()
    engine = _engine(tmp_path, clock, Dispatcher())
    active = engine.create(
        name="dto-active",
        id="dto-active",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
        action="agent:active",
        tags=["x"],
    )
    paused = engine.create(
        name="dto-paused",
        id="dto-paused",
        trigger_type="interval",
        trigger_args={"hours": 1},
        action="agent:paused",
        status="paused",
    )
    for view in (active, paused):
        legacy = ScheduledTask.from_dict(view)
        # Exactly the frozen /api/schedules DTO: no engine bookkeeping leaks in
        # and ScheduledTask sees every field it persists in schedules.toml.
        assert legacy.to_dict() == view

    # Legacy enum values can be passed straight through the facade.
    assert [task["id"] for task in engine.list(status=TaskStatus.ACTIVE)] == ["dto-active"]


@pytest.mark.unit
async def test_crash_recovery_closes_running_entry_without_refire(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch, failure_backoff_base_seconds=10)
    task = engine.create(
        name="crashy",
        trigger_type="interval",
        trigger_args={"every_seconds": 60},
        action="agent:crash",
    )

    # Simulate a process death after next_run_at was reserved but before the
    # dispatch completed: the occurrence at 01:00 is consumed, the next slot is
    # 02:00, and one history row is still "running".
    def inject(state):
        record = state["tasks"][task["id"]]
        record["next_run_at"] = "2026-01-01T00:02:00+00:00"
        record["runs"].append(
            {
                "run_id": "interrupted-run",
                "scheduled_for": "2026-01-01T00:01:00+00:00",
                "trigger_kind": "interval",
                "reason": "scheduled",
                "session_id": "",
                "started_at": "2026-01-01T00:01:00+00:00",
                "finished_at": "",
                "duration_ms": 0,
                "status": "running",
                "error": "",
            }
        )
        record["run_count"] = 1
        record["inflight_run_id"] = "interrupted-run"

    engine.store.mutate(inject)

    clock.set(datetime(2026, 1, 1, 0, 1, 1, tzinfo=UTC))
    recovered = _engine(tmp_path, clock, dispatch, failure_backoff_base_seconds=10)
    report = recovered.recovery_report()
    assert any(item["action"] == "interrupted_run" for item in report)

    history = recovered.history(task["id"], limit=10)["records"]
    interrupted = history[0]
    assert interrupted["status"] == "error"
    assert interrupted["error"] == "interrupted_by_restart"
    assert interrupted["duration_ms"] == 1000
    assert recovered.get(task["id"])["next_run_at"] == "2026-01-01T00:02:00+00:00"

    await recovered.tick()  # 01:01 is not due
    assert dispatch.calls == []

    clock.set(datetime(2026, 1, 1, 0, 2, tzinfo=UTC))
    await recovered.tick()
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["scheduled_for"] == "2026-01-01T00:02:00+00:00"
    assert recovered.get(task["id"])["next_run_at"] == "2026-01-01T00:03:00+00:00"


# ---------------------------------------------------------------------------
# Misfire policy
# ---------------------------------------------------------------------------


def _interval_engine(tmp_path, clock, dispatch, policy, *, max_catch_up=5):
    engine = _engine(tmp_path, clock, dispatch, misfire_grace_seconds=60)
    task = engine.create(
        name=f"misfire-{policy}",
        trigger_type="interval",
        trigger_args={"every_seconds": 3600},
        action="agent:misfire",
        misfire_policy=policy,
        max_catch_up=max_catch_up,
    )
    return engine, task


@pytest.mark.unit
async def test_misfire_skip_records_skip_and_does_not_dispatch(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine, task = _interval_engine(tmp_path, clock, dispatch, "skip")
    assert task["next_run_at"] == "2026-01-01T01:00:00+00:00"

    clock.set(datetime(2026, 1, 1, 5, 0, tzinfo=UTC))
    result = await engine.tick()
    assert result["fired"] == []
    assert dispatch.calls == []
    assert result["skipped"][0]["reason"] == "misfire_skip"
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T06:00:00+00:00"
    history = engine.history(task["id"], limit=10)["records"]
    assert history[0]["status"] == "skipped"
    assert history[0]["reason"] == "misfire_skip"

    # Repeated ticks at the same instant must not storm-fire or duplicate.
    again = await engine.tick()
    assert again["fired"] == [] and dispatch.calls == []


@pytest.mark.unit
async def test_misfire_fire_once_dispatches_latest_window_only(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    creator = _engine(tmp_path, clock, dispatch)
    task = creator.create(
        name="misfire-fire_once",
        trigger_type="interval",
        trigger_args={"every_seconds": 3600},
        action="agent:misfire",
        misfire_policy="fire_once",
    )

    # The downtime happens between processes: a fresh engine must detect the
    # overdue window from the persisted next_run_at and apply the policy.
    clock.set(datetime(2026, 1, 1, 5, 0, tzinfo=UTC))
    engine = _engine(tmp_path, clock, dispatch, misfire_grace_seconds=60)
    assert any(item["action"] == "overdue" for item in engine.recovery_report())

    result = await engine.tick()
    assert len(result["fired"]) == 1
    assert len(dispatch.calls) == 1
    assert dispatch.calls[0]["scheduled_for"] == "2026-01-01T05:00:00+00:00"
    assert result["fired"][0]["reason"] == "fire_once"
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T06:00:00+00:00"


@pytest.mark.unit
async def test_misfire_catch_up_is_bounded_and_ordered(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine, task = _interval_engine(tmp_path, clock, dispatch, "catch_up", max_catch_up=2)
    clock.set(datetime(2026, 1, 1, 5, 0, tzinfo=UTC))

    result = await engine.tick()
    scheduled = [call["scheduled_for"] for call in dispatch.calls]
    assert scheduled == [
        "2026-01-01T04:00:00+00:00",
        "2026-01-01T05:00:00+00:00",
    ]
    assert [entry["reason"] for entry in result["fired"]] == ["catch_up", "catch_up"]
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T06:00:00+00:00"

    again = await engine.tick()
    assert again["fired"] == [] and len(dispatch.calls) == 2


@pytest.mark.unit
async def test_misfire_grace_keeps_normal_poll_lateness_on_time(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine, task = _interval_engine(tmp_path, clock, dispatch, "skip")
    # 30 s late is inside the 60 s grace window: it is one normal delivery, not
    # a skipped window and not a catch-up batch.
    clock.set(datetime(2026, 1, 1, 1, 0, 30, tzinfo=UTC))

    result = await engine.tick()
    assert len(result["fired"]) == 1
    assert result["fired"][0]["reason"] == "scheduled"
    assert len(dispatch.calls) == 1
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T02:00:00+00:00"


# ---------------------------------------------------------------------------
# Reentry lock + lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_skip_if_running_prevents_overlapping_runs(tmp_path):
    clock = FakeClock()
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[dict] = []

    async def dispatch(payload: dict) -> dict:
        calls.append(payload)
        started.set()
        await release.wait()
        return {"session_id": "sess-overlap"}

    engine = _engine(tmp_path, clock, dispatch, misfire_grace_seconds=0)
    task = engine.create(
        name="overlap-lock",
        trigger_type="interval",
        trigger_args={"every_seconds": 1},
        action="agent:overlap",
    )

    clock.set(datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC))
    first = asyncio.create_task(engine.tick())
    await asyncio.wait_for(started.wait(), timeout=0.5)
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T00:00:02+00:00"

    # A second ticker reaches the next window while run #1 is still active.
    clock.set(datetime(2026, 1, 1, 0, 0, 3, tzinfo=UTC))
    second = await engine.tick()
    assert second["fired"] == []
    assert second["skipped"][0]["reason"] == "reentry_skip"
    assert len(calls) == 1

    release.set()
    await first

    history = engine.history(task["id"], limit=10)["records"]
    assert [entry["status"] for entry in history[:2]] == ["skipped", "ok"]
    assert history[0]["reason"] == "reentry_skip"
    assert "still active" in history[0]["error"]
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T00:00:04+00:00"

    # The lock is released after the first run; the reserved window can fire.
    clock.set(datetime(2026, 1, 1, 0, 0, 4, tzinfo=UTC))
    await engine.tick()
    assert len(calls) == 2


@pytest.mark.unit
async def test_pause_resume_cancel_delete_lifecycle(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()
    engine = _engine(tmp_path, clock, dispatch)
    task = engine.create(
        name="lifecycle",
        id="life",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
        action="agent:life",
    )
    assert task["status"] == "active"

    paused = engine.pause("life")
    assert paused["status"] == "paused"
    assert paused["next_run_at"] == ""
    clock.set(datetime(2026, 1, 1, 9, 0, tzinfo=UTC))
    await engine.tick()
    assert dispatch.calls == []

    resumed = engine.resume("life")
    assert resumed["status"] == "active"
    assert resumed["next_run_at"] == "2026-01-02T09:00:00+00:00"

    cancelled = engine.cancel("life")
    assert cancelled["status"] == "paused"
    assert cancelled["next_run_at"] == ""
    with pytest.raises(ScheduleConflictError):
        engine.resume("life")
    clock.set(datetime(2026, 1, 2, 9, 0, tzinfo=UTC))
    await engine.tick()
    assert dispatch.calls == []

    assert engine.delete("life") is True
    assert engine.get("life") is None
    assert engine.delete("life") is False

    actions = [entry["action"] for entry in engine.audit(limit=20)]
    assert {"create", "pause", "resume", "cancel", "delete"} <= set(actions)


@pytest.mark.unit
def test_update_recomputes_next_run_and_is_audited(tmp_path):
    clock = FakeClock()
    engine = _engine(tmp_path, clock, Dispatcher())
    task = engine.create(
        name="editable",
        id="edit",
        trigger_type="cron",
        trigger_args={"expression": "0 9 * * *", "timezone": "UTC"},
        action="agent:old",
        tags=["old"],
    )
    assert task["next_run_at"] == "2026-01-01T09:00:00+00:00"

    updated = engine.update(
        "edit",
        name="edited",
        trigger_args={"expression": "30 10 * * *", "timezone": "UTC"},
        action="agent:new",
        tags=["new"],
        description="changed",
    )
    assert updated["name"] == "edited"
    assert updated["action"] == "agent:new"
    assert updated["tags"] == ["new"]
    assert updated["next_run_at"] == "2026-01-01T10:30:00+00:00"
    assert engine.list(tag="new")[0]["id"] == "edit"
    assert engine.list(tag="old") == []

    audit = engine.audit(limit=5)
    assert audit[0]["action"] == "update"
    assert audit[0]["task_id"] == "edit"

    with pytest.raises(ScheduleValidationError):
        engine.update("edit", action="not-an-agent-action")


# ---------------------------------------------------------------------------
# Failure backoff + history
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_failure_backoff_is_exponential_bounded_and_recorded(tmp_path):
    clock = FakeClock()
    calls: list[dict] = []

    async def dispatch(payload: dict) -> dict:
        calls.append(payload)
        if len(calls) <= 2:
            raise RuntimeError("boom")
        return {"session_id": "sess-ok"}

    engine = _engine(
        tmp_path,
        clock,
        dispatch,
        failure_backoff_base_seconds=10,
        failure_backoff_factor=3,
        failure_backoff_max_seconds=25,
        misfire_grace_seconds=0,
    )
    task = engine.create(
        name="flaky",
        trigger_type="interval",
        trigger_args={"every_seconds": 60},
        action="agent:flaky",
    )

    clock.set(datetime(2026, 1, 1, 0, 1, tzinfo=UTC))
    first = await engine.tick()
    assert len(first["failed"]) == 1
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T00:01:10+00:00"
    internal = _internal(engine, task["id"])
    assert internal["consecutive_failures"] == 1
    assert internal["backoff_seconds"] == 10.0
    assert internal["retry_pending"] is True

    clock.set(datetime(2026, 1, 1, 0, 1, 10, tzinfo=UTC))
    second = await engine.tick()
    assert len(second["failed"]) == 1
    internal = _internal(engine, task["id"])
    assert internal["consecutive_failures"] == 2
    # 10 * 3 = 30, capped at 25.
    assert internal["backoff_seconds"] == 25.0
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T00:01:35+00:00"

    clock.set(datetime(2026, 1, 1, 0, 1, 35, tzinfo=UTC))
    third = await engine.tick()
    assert third["failed"] == []
    internal = _internal(engine, task["id"])
    assert internal["consecutive_failures"] == 0
    assert internal["backoff_until"] == ""
    assert internal["retry_pending"] is False
    assert engine.get(task["id"])["next_run_at"] == "2026-01-01T00:02:00+00:00"

    history = engine.history(task["id"], limit=10)["records"]
    assert history[0]["status"] == "ok"
    assert history[0]["reason"] == "retry"
    assert history[0]["session_id"] == "sess-ok"
    assert history[1]["status"] == "error"
    assert history[1]["error"] == "RuntimeError: boom"
    assert history[2]["status"] == "error"


@pytest.mark.unit
async def test_history_query_supports_paging_and_rich_fields(tmp_path):
    clock = FakeClock()
    dispatch = Dispatcher()

    async def slow_dispatch(payload: dict) -> dict:
        clock.advance(3)
        dispatch.calls.append(payload)
        return {"session_id": "sess-slow"}

    engine = _engine(tmp_path, clock, slow_dispatch)
    task = engine.create(
        name="history",
        trigger_type="interval",
        trigger_args={"every_seconds": 60},
        action="agent:history",
    )

    for minute in (1, 2, 3):
        clock.set(datetime(2026, 1, 1, 0, minute, tzinfo=UTC))
        await engine.tick()

    newest = engine.history(task["id"], limit=2)
    assert newest["total"] == 3
    assert [entry["scheduled_for"] for entry in newest["records"]] == [
        "2026-01-01T00:03:00+00:00",
        "2026-01-01T00:02:00+00:00",
    ]
    assert newest["next_before"] == newest["records"][-1]["run_id"]

    entry = newest["records"][0]
    assert entry["trigger_kind"] == "interval"
    assert entry["session_id"] == "sess-slow"
    assert entry["started_at"] == "2026-01-01T00:03:00+00:00"
    assert entry["finished_at"] == "2026-01-01T00:03:03+00:00"
    assert entry["duration_ms"] == 3000
    assert entry["status"] == "ok"
    assert "error" in entry

    older = engine.history(task["id"], limit=2, before=newest["next_before"])
    assert [entry["scheduled_for"] for entry in older["records"]] == ["2026-01-01T00:01:00+00:00"]


# ---------------------------------------------------------------------------
# Tool face: full create -> tick -> history loop
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_tool_schedule_create_tick_history_loop(tmp_path):
    clock = FakeClock()
    calls: list[dict] = []

    async def dispatch(payload: dict) -> dict:
        calls.append(payload)
        clock.advance(2)
        return {"session_id": "conv-42"}

    engine = _engine(tmp_path, clock, dispatch)
    tool = ScheduleTool(engine)
    schema = schedule_tool_schema()
    assert schema["name"] == TOOL_NAME
    assert schema["parameters"]["type"] == "object"
    assert set(schema["parameters"]["properties"]) >= {
        "action",
        "id",
        "name",
        "trigger_type",
        "trigger_args",
        "message",
        "misfire_policy",
    }
    definition = schedule_tool_definition(engine)
    assert definition["name"] == TOOL_NAME
    assert definition["is_async"] is True
    assert callable(definition["handler"])
    assert callable(make_schedule_handler(engine))

    created = json.loads(
        await tool.handle(
            {
                "action": "create",
                "id": "tool-task",
                "name": "tool task",
                "trigger_type": "cron",
                "trigger_args": {"expression": "* * * * *", "timezone": "UTC"},
                "message": "run the tool loop",
                "tags": ["tool"],
            }
        )
    )
    assert created["ok"] is True
    assert created["task"]["next_run_at"] == "2026-01-01T00:01:00+00:00"

    listed = json.loads(await tool.handle({"action": "list", "tag": "tool"}))
    assert listed["count"] == 1

    clock.set(datetime(2026, 1, 1, 0, 1, tzinfo=UTC))
    result = await engine.tick()
    assert len(result["fired"]) == 1
    assert calls[0]["message"] == "run the tool loop"
    assert calls[0]["session_id"] == ""

    history = json.loads(await tool.handle({"action": "history", "id": "tool-task"}))
    assert history["ok"] is True
    record = history["records"][0]
    assert record["status"] == "ok"
    assert record["session_id"] == "conv-42"
    assert record["duration_ms"] == 2000

    paused = json.loads(await tool.handle({"action": "pause", "id": "tool-task"}))
    assert paused["task"]["status"] == "paused"
    resumed = json.loads(await tool.handle({"action": "resume", "id": "tool-task"}))
    assert resumed["task"]["status"] == "active"
    cancelled = json.loads(await tool.handle({"action": "cancel", "id": "tool-task"}))
    assert cancelled["task"]["status"] == "paused"

    missing = json.loads(await tool.handle({"action": "history", "id": "nope"}))
    assert missing["ok"] is False
    assert missing["code"] == "not_found"

    bad = json.loads(await tool.handle({"action": "explode"}))
    assert bad["ok"] is False
    assert bad["code"] == "invalid_argument"
