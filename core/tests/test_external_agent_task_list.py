"""External-agent task listing for the task monitor card."""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.agent_backends_router import router as agent_router
from atlas.api.app_services import AppServices

pytestmark = pytest.mark.unit


class _FakeHost:
    def __init__(self):
        self.sessions = {}

    def names(self):
        return ["fake"]

    async def start(self, name, cwd=None):
        session = type("Session", (), {"id": "session-1", "cwd": cwd})()
        self.sessions[session.id] = session
        return session

    async def send(self, session_id, prompt):
        self.prompt = prompt

    async def events(self, session_id):
        yield type("Event", (), {"type": "text", "data": {"text": "hello"}})()
        yield type("Event", (), {"type": "done", "data": {}})()

    async def cancel(self, session_id):
        return None

    async def close(self, session_id):
        self.sessions.pop(session_id, None)


def _client() -> TestClient:
    app = FastAPI()
    app.state.services = AppServices(agent_backend_host=_FakeHost())
    app.include_router(agent_router)
    return TestClient(app)


@pytest.mark.unit
def test_task_list_is_newest_first_and_omits_result_bodies() -> None:
    with _client() as client:
        first = client.post("/api/agent/backends/fake/tasks", json={"prompt": "first"})
        assert first.status_code == 202
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if client.get(f"/api/agent/tasks/{first.json()['id']}").json()["status"] != "running":
                break
            time.sleep(0.01)
        second = client.post("/api/agent/backends/fake/tasks", json={"prompt": "second"})
        assert second.status_code == 202

        listing = client.get("/api/agent/tasks").json()
        assert listing["count"] >= 2
        ids = [row["id"] for row in listing["tasks"]]
        assert ids[0] == second.json()["id"]
        assert all("result" not in row and "events" not in row for row in listing["tasks"])
        assert all({"id", "backend", "status", "created_at", "updated_at"} <= set(row) for row in listing["tasks"])

        completed = client.get("/api/agent/tasks", params={"status": "completed"}).json()
        completed_ids = [row["id"] for row in completed["tasks"]]
        assert first.json()["id"] in completed_ids
        assert all(row["status"] == "completed" for row in completed["tasks"])

        assert client.get("/api/agent/tasks", params={"status": "bogus"}).status_code == 422
        assert client.get("/api/agent/tasks", params={"limit": 0}).status_code == 422