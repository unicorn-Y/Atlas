from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.agent_backends_router import router as agent_router
from atlas.api.app_services import AppServices
from atlas.api.openai_compat_router import OpenAICompatStore, create_openai_compat_router
from atlas.api.triage_router import router as triage_router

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


class _FakeRuntime:
    async def conversation_activity(self, limit=500):
        return {"items": [
            {"conversation_id": "run", "status": "running", "updated_at": time.time() - 700},
            {"conversation_id": "approval", "status": "waiting", "waiting_for": "approval"},
            {"conversation_id": "failed", "status": "failed"},
        ]}


def _app() -> FastAPI:
    app = FastAPI()
    app.state.services = AppServices(agent_backend_host=_FakeHost(), runtime_mgr=_FakeRuntime())
    app.include_router(agent_router)
    app.include_router(triage_router)
    return app


def test_external_agent_task_lifecycle_and_monitoring():
    with TestClient(_app()) as client:
        created = client.post("/api/agent/backends/fake/tasks", json={"prompt": "work"})
        assert created.status_code == 202
        task_id = created.json()["id"]
        assert created.json()["status"] == "running"

        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            state = client.get(f"/api/agent/tasks/{task_id}").json()
            if state["status"] != "running":
                break
            time.sleep(0.01)
        assert state["status"] == "completed"
        result = client.get(f"/api/agent/tasks/{task_id}/result")
        assert result.status_code == 200
        assert result.json()["result"] == "hello"
        assert [event["type"] for event in result.json()["events"]] == ["text", "done"]

        summary = client.get("/api/triage/monitoring").json()
        assert summary["counts"] == {
            "running": 1, "blocked_pending_approval": 1,
            "failed_retry": 1, "stuck_alert": 1,
        }
        assert summary["items"]["stuck_alert"][0]["conversation_id"] == "run"


def test_openai_compatible_sse_headers_and_error_envelope(tmp_path):
    async def failing_runner(_request, _turn_start):
        raise RuntimeError("runner broke")
        yield ""

    store = OpenAICompatStore(tmp_path / "compat.sqlite")
    app = FastAPI()
    app.include_router(create_openai_compat_router(store=store, runner=failing_runner))
    try:
        with TestClient(app) as client:
            response = client.post("/v1/chat/completions", json={
                "model": "atlas", "stream": True,
                "messages": [{"role": "user", "content": "hi"}],
            })
            assert response.status_code == 200
            assert response.headers["cache-control"] == "no-cache"
            assert response.headers["connection"] == "keep-alive"
            assert response.headers["x-accel-buffering"] == "no"
            assert '"type":"server_error"' in response.text
            assert '"param":null' in response.text
    finally:
        store.close()
