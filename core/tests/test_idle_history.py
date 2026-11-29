"""Idle-task History tab: terminal-only listing, delete/clear, templates."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import integrations_router
from atlas.api.app_services import AppServices
from atlas.api.runtime import RuntimeManager
from atlas.background_tasks import IdleTaskNotFoundError, IdleTaskQueue, idle_task_templates

pytestmark = pytest.mark.unit


def _api(tmp_path: Path, monkeypatch) -> tuple[TestClient, IdleTaskQueue]:
    queue = IdleTaskQueue(tmp_path / "idle-tasks.db")
    monkeypatch.setattr(integrations_router, "_idle_queue", lambda: queue)
    app = FastAPI()
    app.state.services = AppServices(runtime_mgr=RuntimeManager())
    app.include_router(integrations_router.router)
    return TestClient(app), queue


def test_queue_history_isolates_terminal_rows(tmp_path: Path) -> None:
    queue = IdleTaskQueue(tmp_path / "idle-tasks.db")
    queue.add("q1", "queued")
    queue.claim_next()
    queue.finish("q1", "completed")
    queue.add("r1", "running")
    queue.claim_next()
    queue.mark_failed("r1", "boom")
    queue.add("c1", "cancelled")
    queue.claim_next()
    queue.finish("c1", "cancelled")
    queue.add("f1", "failed")
    queue.claim_next()
    queue.mark_failed("f1", "disk full")

    history = {row["id"]: row for row in queue.history()}
    assert set(history) == {"q1", "r1", "c1", "f1"}
    assert queue.active() == []

    assert queue.delete_history("f1") is True
    assert queue.delete_history("missing") is False
    assert {row["id"] for row in queue.history()} == {"q1", "r1", "c1"}
    assert queue.clear_history() == 3
    assert queue.history() == []


def test_history_never_deletes_active_work(tmp_path: Path) -> None:
    queue = IdleTaskQueue(tmp_path / "idle-tasks.db")
    queue.add("t1", "finished")
    queue.claim_next()
    queue.finish("t1", "completed")
    queue.add("a1", "still queued")
    assert queue.delete_history("a1") is False
    assert queue.get("a1") is not None
    with pytest.raises(IdleTaskNotFoundError):
        queue.mark_failed("missing", "x")


def test_templates_catalog() -> None:
    templates = idle_task_templates()
    assert len(templates) >= 4
    assert {"id", "title", "prompt"} <= set(templates[0])
    assert all(item["prompt"] for item in templates)
    # Copies are handed out so callers cannot mutate the module constant.
    templates[0]["title"] = "mutated"
    assert idle_task_templates()[0]["title"] != "mutated"


def test_history_and_template_http_surface(tmp_path: Path, monkeypatch) -> None:
    client, queue = _api(tmp_path, monkeypatch)
    queue.add("done", "finished task", title="Done")
    queue.claim_next()
    queue.finish("done", "completed")
    queue.add("failed", "failed task")
    queue.claim_next()
    queue.mark_failed("failed", "disk full")

    history = client.get("/api/idle-tasks/history").json()
    assert history["count"] == 2
    assert {row["id"] for row in history["tasks"]} == {"done", "failed"}

    deleted = client.delete("/api/idle-tasks/history/done")
    assert deleted.json()["deleted"] is True
    assert client.get("/api/idle-tasks/history").json()["count"] == 1
    cleared = client.delete("/api/idle-tasks/history")
    assert cleared.json()["deleted"] == 1
    assert client.get("/api/idle-tasks/history").json()["count"] == 0

    listed = client.get("/api/idle-tasks/templates")
    assert listed.status_code == 200
    assert listed.json()["count"] == len(idle_task_templates())