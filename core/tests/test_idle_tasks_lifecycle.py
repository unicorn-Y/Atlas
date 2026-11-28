"""Idle-task task-level lifecycle: queued → running → paused → running → terminal.

The queue is the durable state machine; :func:`idle_task_outcome` is the pure
decision the server loop applies each tick; the HTTP tests cover the
pause/resume/retry surface and its validation. Everything here is in-process:
SQLite in ``tmp_path`` and a real :class:`RuntimeManager` without a database.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api import integrations_router
from atlas.api.runtime import RunState, RuntimeManager
from atlas.background_tasks import (
    IdleTaskNotFoundError,
    IdleTaskQueue,
    IdleTaskTransitionError,
    idle_task_outcome,
    resident_pending,
    run_last_error,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def queue(tmp_path: Path) -> IdleTaskQueue:
    return IdleTaskQueue(tmp_path / "idle-tasks.db")


@pytest.fixture
def api(tmp_path: Path, monkeypatch):
    queue = IdleTaskQueue(tmp_path / "idle-tasks.db")
    manager = RuntimeManager()
    monkeypatch.setattr(integrations_router, "_idle_queue", lambda: queue)
    app = FastAPI()
    app.state.services = AppServices(runtime_mgr=manager)
    app.include_router(integrations_router.router)
    return TestClient(app), queue, manager


def _start_run(manager: RuntimeManager, queue: IdleTaskQueue, task_id: str = "t1",
               run_id: str = "run-1") -> RunState:
    queue.claim_next()
    queue.attach_run(task_id, run_id)
    run = RunState(run_id, "conversation-1", "model-1")
    manager.runs[run_id] = run
    return run


# ---------------------------------------------------------------------------
# Durable queue state machine
# ---------------------------------------------------------------------------


def test_queue_pause_resume_keeps_run_workspace_and_model_overlay(queue: IdleTaskQueue, tmp_path: Path) -> None:
    created = queue.add(
        "t1", "summarize", str(tmp_path),
        execution_model="fast-model", execution_reasoning_effort="low",
    )
    assert created["status"] == "queued"
    claimed = queue.claim_next()
    assert claimed is not None
    assert claimed["status"] == "running"
    assert claimed["attempt_count"] == 1

    queue.attach_run("t1", "run-1")
    paused = queue.mark_paused("t1")
    assert paused["status"] == "paused"
    assert paused["run_id"] == "run-1"
    assert paused["workspace"] == str(tmp_path)
    assert paused["execution_model"] == "fast-model"
    assert paused["execution_reasoning_effort"] == "low"
    assert paused["position"] == created["position"]

    resumed = queue.mark_running("t1", "run-1", reset_timer=False)
    assert resumed["status"] == "running"
    assert resumed["run_id"] == "run-1"
    assert resumed["workspace"] == str(tmp_path)

    completed = queue.finish("t1", "completed")
    assert completed["status"] == "completed"
    assert completed["run_id"] == "run-1"
    assert completed["resident"] is False
    assert completed["position"] == created["position"]


def test_queue_rejects_illegal_transitions_and_unknown_rows(queue: IdleTaskQueue) -> None:
    queue.add("t1", "one")
    with pytest.raises(IdleTaskTransitionError):
        queue.mark_paused("t1")
    with pytest.raises(IdleTaskNotFoundError):
        queue.mark_paused("missing")
    queue.claim_next()
    queue.finish("t1", "completed")
    with pytest.raises(IdleTaskTransitionError):
        queue.retry("t1")
    with pytest.raises(ValueError):
        queue.finish("t1", "queued")
    assert queue.claim_next() is None


def test_failure_keeps_position_and_retry_requeues_in_place(queue: IdleTaskQueue) -> None:
    queue.add("a", "first")
    queue.add("b", "second")
    queue.claim_next()
    failed = queue.mark_failed("a", "boom")
    assert failed["status"] == "failed"
    assert failed["last_error"] == "boom"
    assert failed["position"] == 1

    retried = queue.retry("a")
    assert retried["status"] == "queued"
    assert retried["run_id"] == ""
    assert retried["last_error"] == ""
    assert retried["position"] == 1
    assert [row["id"] for row in queue.list()] == ["a", "b"]

    claimed_again = queue.claim_next()
    assert claimed_again is not None
    assert claimed_again["id"] == "a"
    assert claimed_again["attempt_count"] == 2


def test_resident_flag_is_cleared_by_finishing(queue: IdleTaskQueue) -> None:
    queue.add("t1", "one")
    queue.claim_next()
    resident = queue.mark_resident("t1", True)
    assert resident["status"] == "running"
    assert resident["resident"] is True
    finished = queue.finish("t1", "completed")
    assert finished["resident"] is False


def test_legacy_queue_rows_gain_lifecycle_columns(tmp_path: Path) -> None:
    path = tmp_path / "legacy-idle.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE idle_tasks (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, "
            "workspace TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'queued', run_id TEXT NOT NULL DEFAULT '', "
            "run_now INTEGER NOT NULL DEFAULT 0, execution_model TEXT NOT NULL DEFAULT '', "
            "execution_reasoning_effort TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
        )
        db.execute("INSERT INTO idle_tasks(id,prompt,workspace,position) VALUES('legacy','old','',1)")
    queue = IdleTaskQueue(path)
    row = queue.get("legacy")
    assert row is not None
    assert row["last_error"] == ""
    assert row["attempt_count"] == 0
    assert row["resident"] is False
    assert row["updated_at"]
    assert queue.claim_next()["id"] == "legacy"


def test_add_validates_ids_prompts_and_workspaces(queue: IdleTaskQueue, tmp_path: Path) -> None:
    queue.add("safe-id_1", "prompt")
    with pytest.raises(ValueError):
        queue.add("../escape", "prompt")
    with pytest.raises(ValueError):
        queue.add("dup", "prompt", "relative/path")
    with pytest.raises(ValueError):
        queue.add("empty", "   ")
    with pytest.raises(ValueError):
        queue.add("x" * 129, "prompt")
    with pytest.raises(ValueError):
        queue.add("effort", "prompt", execution_reasoning_effort="extreme")
    with pytest.raises(ValueError):
        queue.add("safe-id_1", "duplicate")


# ---------------------------------------------------------------------------
# Pure reconciler decisions used by the server loop
# ---------------------------------------------------------------------------


def test_outcome_fails_when_the_run_vanished() -> None:
    assert idle_task_outcome({"status": "running", "resident": False}, None)["action"] == "fail"


def test_outcome_mirrors_a_paused_run() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    run.status = "paused"
    outcome = idle_task_outcome({"status": "running", "resident": False}, run)
    assert outcome == {"action": "pause", "status": "paused", "resident": False}


def test_outcome_takes_over_on_real_input() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    outcome = idle_task_outcome({"status": "running", "resident": False}, run, seconds_since_input=0.5)
    assert outcome["action"] == "takeover"
    assert idle_task_outcome(
        {"status": "running", "resident": False}, run, seconds_since_input=5.0,
    )["action"] == "wait"


def test_outcome_keeps_resident_until_followups_drain() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    run.status = "completed"
    run.background = True
    outcome = idle_task_outcome({"status": "running", "resident": False}, run)
    assert outcome["action"] == "resident"
    assert outcome["resident"] is True

    # Real input takes over the resident task.
    taken = idle_task_outcome(
        {"status": "running", "resident": True}, run, seconds_since_input=0.2,
    )
    assert taken["action"] == "finish"
    assert taken["status"] == "completed"

    # A permanent background flag cannot hold the slot forever.
    expired = idle_task_outcome(
        {"status": "running", "resident": True}, run,
        resident_seconds=301.0,
    )
    assert expired["action"] == "finish"


def test_outcome_finishes_cleanly_without_followups() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    run.status = "completed"
    assert idle_task_outcome({"status": "running", "resident": False}, run)["action"] == "finish"
    assert idle_task_outcome(
        {"status": "running", "resident": False}, run, deferred_notifications=2,
    )["action"] == "resident"


def test_outcome_reports_failure_detail_and_cancellation() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    run.status = "failed"
    run.next_envelope("run.failed", {"detail": "disk full"})
    outcome = idle_task_outcome({"status": "running", "resident": False}, run)
    assert outcome["action"] == "finish"
    assert outcome["status"] == "failed"
    assert outcome["error"] == "disk full"
    assert run_last_error(run) == "disk full"

    run.status = "cancelled"
    assert idle_task_outcome({"status": "running", "resident": False}, run)["status"] == "cancelled"


def test_resident_pending_reads_background_waiting_and_deferred_state() -> None:
    run = RunState("run-1", "conversation-1", "model-1")
    assert resident_pending(run) is False
    assert resident_pending(run, deferred_notifications=1) is True
    run.background = True
    assert resident_pending(run) is True
    run.background = False
    run.waiting_for = "approval"
    assert resident_pending(run) is True


# ---------------------------------------------------------------------------
# HTTP lifecycle surface
# ---------------------------------------------------------------------------


def test_api_pause_and_resume_continue_the_same_run(api) -> None:
    client, queue, manager = api
    queue.add("t1", "summarize")
    run = _start_run(manager, queue)

    paused = client.post("/api/idle-tasks/t1/pause")
    assert paused.status_code == 200
    assert paused.json()["task"]["status"] == "paused"
    assert paused.json()["task"]["run_id"] == "run-1"
    assert run.status == "paused"

    resumed = client.post("/api/idle-tasks/t1/resume")
    assert resumed.status_code == 200
    assert resumed.json()["task"]["status"] == "running"
    assert resumed.json()["resumed_from_run"] == "run-1"
    assert run.status == "running"

    # Idempotent resume reports the row instead of advancing it twice.
    assert client.post("/api/idle-tasks/t1/resume").json()["already"] is True
    second_pause = client.post("/api/idle-tasks/t1/pause")
    assert second_pause.status_code == 200
    assert second_pause.json()["task"]["status"] == "paused"


def test_api_pause_requires_running_task(api) -> None:
    client, queue, _manager = api
    queue.add("t1", "summarize")
    response = client.post("/api/idle-tasks/t1/pause")
    assert response.status_code == 409
    assert "queued" in response.json()["detail"]
    assert client.post("/api/idle-tasks/missing/pause").status_code == 404


def test_api_retry_requeues_failed_task_in_place(api) -> None:
    client, queue, manager = api
    queue.add("t1", "summarize")
    _start_run(manager, queue)
    manager.runs["run-1"].status = "failed"
    queue.mark_failed("t1", "boom")
    response = client.post("/api/idle-tasks/t1/retry")
    assert response.status_code == 200
    assert response.json()["task"]["status"] == "queued"
    assert response.json()["task"]["position"] == 1
    assert response.json()["task"]["last_error"] == ""
    assert client.post("/api/idle-tasks/t1/retry").status_code == 409


def test_api_list_exposes_lifecycle_fields_and_counts(api) -> None:
    client, queue, manager = api
    queue.add("t1", "summarize")
    _start_run(manager, queue)
    queue.mark_failed("t1", "boom")
    body = client.get("/api/idle-tasks").json()
    task = body["tasks"][0]
    assert {"status", "position", "run_id", "last_error", "resident"} <= set(task)
    assert task["last_error"] == "boom"
    assert body["counts"]["failed"] == 1


def test_api_resume_rejects_a_run_that_is_gone(api) -> None:
    client, queue, _manager = api
    queue.add("t1", "summarize")
    queue.claim_next()
    queue.attach_run("t1", "run-gone")
    queue.mark_paused("t1", "run-gone")
    response = client.post("/api/idle-tasks/t1/resume")
    assert response.status_code == 409
    assert "原运行" in response.json()["detail"]


@pytest.mark.asyncio
async def test_api_resume_after_restart_replays_the_original_run(tmp_path: Path, monkeypatch) -> None:
    queue = IdleTaskQueue(tmp_path / "idle-tasks.db")
    manager = RuntimeManager()
    queue.add("t1", "summarize")
    queue.claim_next()
    queue.attach_run("t1", "run-1")
    queue.mark_paused("t1", "run-1")
    run = RunState("run-1", "conversation-1", "model-1")
    run.status = "failed"
    run.user_input = "summarize"
    manager.runs["run-1"] = run
    monkeypatch.setattr(integrations_router, "_idle_queue", lambda: queue)

    calls: list[str] = []

    async def fake_resume(run_state, manager_arg=None):
        calls.append(run_state.run_id)
        run_state.status = "running"
        return True

    monkeypatch.setattr("atlas.api.run_drive.resume_run_after_restart", fake_resume)

    result = await integrations_router.resume_idle_task(
        "t1", services=AppServices(runtime_mgr=manager),
    )
    await asyncio.sleep(0)
    assert result["resumed_from_run"] == "run-1"
    assert result["task"]["status"] == "running"
    assert result["task"]["resume_pending"] is True
    assert calls == ["run-1"]
    assert queue.get("t1")["resume_pending"] is False


def test_api_delete_running_task_cancels_the_run(api) -> None:
    client, queue, manager = api
    queue.add("t1", "summarize")
    run = _start_run(manager, queue)
    response = client.delete("/api/idle-tasks/t1")
    assert response.status_code == 200
    assert response.json() == {"deleted": True}
    assert run.status == "cancelled"
    assert queue.get("t1") is None


def test_api_mutations_reject_foreign_browser_origin(api) -> None:
    client, queue, _manager = api
    queue.add("t1", "summarize")
    response = client.post(
        "/api/idle-tasks/t1/run-now",
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403