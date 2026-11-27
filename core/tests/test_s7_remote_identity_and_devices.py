from __future__ import annotations

import socket
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from atlas.api.app_services import AppServices
from atlas.api.device_router import router as device_router
from atlas.api.remote_router import router as remote_router
from atlas.api.remote_router import RemoteAccessSurfaceGuard
from atlas import remote_access
from atlas.devices import DeviceRegistry
from atlas.ssh import SSHWorkspaceManager


@pytest.mark.asyncio
async def test_ssh_workspace_identity_keeps_host_key_separate_from_path(monkeypatch):
    manager = SSHWorkspaceManager.__new__(SSHWorkspaceManager)
    authority = SimpleNamespace(id="authority-1")

    async def resolve(alias):
        assert alias == "build-host"
        return authority

    async def connect(alias, *, expected_authority_id):
        assert alias == "build-host"
        assert expected_authority_id == "authority-1"
        return SimpleNamespace(client=SimpleNamespace(is_closed=lambda: False))

    monkeypatch.setattr(manager, "resolve_authority", resolve)
    monkeypatch.setattr(manager, "_connect", connect)
    assert await manager.workspace_identity("ssh://build-host/srv/work/../project") == {
        "workspaceKey": {"host_type": "ssh", "host_id": "authority-1"},
        "workspacePath": "/srv/project",
    }


@pytest.mark.asyncio
async def test_ssh_workspace_identity_fails_closed_when_offline(monkeypatch):
    manager = SSHWorkspaceManager.__new__(SSHWorkspaceManager)
    monkeypatch.setattr(manager, "resolve_authority", lambda _alias: _resolved_authority())

    async def offline(*_args, **_kwargs):
        raise OSError("unreachable")

    monkeypatch.setattr(manager, "_connect", offline)
    with pytest.raises(ConnectionError, match="workspace is offline"):
        await manager.workspace_identity("ssh://build-host/srv/project")


async def _resolved_authority():
    return SimpleNamespace(id="authority-1")


def test_device_list_exposes_heartbeat_freshness(tmp_path, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr("atlas.api.device_router.time.time", lambda: now)
    registry = DeviceRegistry(tmp_path / "devices.json", clock=lambda: now,
                              probe=lambda: {"computer": False, "browser": False})
    registry.register_self()
    registry.add("phone-1", "Phone", trusted=True)
    registry.set_presence("phone-1", activity="paired", last_seen=now - 45)
    app = FastAPI()
    app.state.services = AppServices(device_registry=registry)
    app.include_router(device_router)
    client = TestClient(app)
    devices = client.get("/api/devices").json()["devices"]
    phone = next(item for item in devices if item["device_id"] == "phone-1")
    assert phone["freshness"] == "stale"
    assert phone["heartbeat_age_seconds"] == 45.0


def test_remote_probe_reports_tcp_and_marker_result():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = server.getsockname()[1]

    def serve_once():
        conn, _ = server.accept()
        with conn:
            conn.sendall(b"ATLAS-SERVICE/1 ready")

    worker = threading.Thread(target=serve_once, daemon=True)
    worker.start()
    app = FastAPI()
    app.include_router(remote_router)
    result = TestClient(app).post("/api/remote/diagnostics/probe", json={
        "host": "127.0.0.1", "port": port, "service_marker": "ATLAS-SERVICE/1",
    })
    server.close()
    worker.join(timeout=1)
    assert result.status_code == 200
    body = result.json()
    assert body["tcp_reachable"] is True
    assert body["service_marker_match"] is True
    assert body["elapsed_ms"] >= 0
    assert body["failure_reason"] is None


def test_mobile_bearer_cannot_replay_source_settings_request(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_access, "_PATH", tmp_path / "remote-access.json")
    session = remote_access.create_remote_session(600)
    app = FastAPI()

    @app.get("/api/source-settings/list")
    async def source_settings():
        return JSONResponse({"secret": "local"})

    app.add_middleware(RemoteAccessSurfaceGuard)
    response = TestClient(app).get(
        "/api/source-settings/list",
        headers={"X-Atlas-Api-Token": session["token"]},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["reason"] == "mobile-sensitive-surface"


def test_remote_task_connection_test_resolves_identity_and_reports_transport(monkeypatch):
    import atlas.api.remote_tasks_router as module

    class SSH:
        @staticmethod
        def hosts():
            return [{"alias": "edge", "hostname": "edge.example", "user": "atlas"}]

        @staticmethod
        def parse_workspace(uri):
            return "edge", "/srv/project"

        async def workspace_identity(self, workspace, *, verify_online):
            assert workspace == "ssh://edge/srv/project"
            assert verify_online is True
            return {"workspaceKey": {"host_type": "ssh", "host_id": "edge-id"},
                    "workspacePath": "/srv/project"}

        async def test(self, _alias):
            return {"ok": True, "os": "linux", "detail": "/srv/project"}

    class Store:
        ssh = SSH()

        @staticmethod
        async def environments():
            return [{"alias": "edge", "workspace": "ssh://edge/srv/project"}]

    monkeypatch.setattr(module, "_store", Store())
    app = FastAPI()
    app.include_router(module.router)
    result = TestClient(app).post("/api/remote-tasks/environments/edge/test")
    assert result.status_code == 200
    assert result.json()["workspaceIdentity"]["workspaceKey"]["host_id"] == "edge-id"
    assert result.json()["transport"] == {
        "mode": "ssh-direct", "detached_fallback": False, "fallback_reason": None,
    }


def test_remote_task_connection_test_reports_offline_without_fallback(monkeypatch):
    import atlas.api.remote_tasks_router as module

    class SSH:
        @staticmethod
        def hosts():
            return [{"alias": "edge", "hostname": "edge.example", "user": "atlas"}]

        @staticmethod
        def parse_workspace(_uri):
            return "edge", "/srv/project"

        @staticmethod
        async def workspace_identity(_workspace, *, verify_online):
            assert verify_online is True
            raise ConnectionError("SSH workspace is offline: edge")

    class Store:
        ssh = SSH()

        @staticmethod
        async def environments():
            return [{"alias": "edge", "workspace": "ssh://edge/srv/project"}]

    monkeypatch.setattr(module, "_store", Store())
    app = FastAPI()
    app.include_router(module.router)
    result = TestClient(app).post("/api/remote-tasks/environments/edge/test")
    assert result.status_code == 503
    assert result.json()["detail"]["code"] == "remote-workspace/offline"
