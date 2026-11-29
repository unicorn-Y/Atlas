"""Live connection registry, attachment leases and relay pairing contracts."""
from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import remote_access as ra
from atlas.api.remote_router import router as remote_router
from atlas.devices.pairing import PairingStore
from atlas.remote import attachments as remote_attachments
from atlas.remote import connections as remote_connections
from atlas.remote import delivery as remote_delivery
from atlas.remote import pairing as remote_pairing

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    remote_connections.reset_for_tests()
    remote_attachments.reset_for_tests()
    yield
    ra._reset_state_for_tests()
    remote_connections.reset_for_tests()
    remote_attachments.reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(remote_router)
    return TestClient(app)


def test_connection_registry_records_address_role_time_and_revokes() -> None:
    async def scenario() -> None:
        registry = remote_connections.reset_for_tests()
        handle = registry.register(
            session_id="session-a",
            role=remote_connections.ROLE_MOBILE,
            address="192.168.1.20",
            port=50123,
            device_id="phone-kitchen",
            user_agent="Mobile Safari",
        )
        rows = registry.list("session-a")
        assert len(rows) == 1
        row = rows[0]
        assert row["address"] == "192.168.1.20" and row["port"] == 50123
        assert row["role"] == remote_connections.ROLE_MOBILE
        assert row["device_id"] == "phone-kitchen"
        assert row["connected_at"] > 0 and row["last_seen"] >= row["connected_at"]
        assert registry.counts_by_session() == {"session-a": 1}
        assert registry.revoke(handle.connection_id) is True
        assert handle.revoked is True
        await asyncio.wait_for(handle.wait_revoked(), timeout=1)
        assert registry.revoke("missing") is False

    asyncio.run(scenario())


def test_remote_status_and_connections_endpoint_expose_live_details() -> None:
    session = ra.create_remote_session(600, label="Kitchen phone")
    remote_connections.registry.register(
        session_id=session["session_id"],
        role=remote_connections.ROLE_MOBILE,
        address="10.0.0.9",
        port=49321,
        device_id="phone-1",
    )
    client = _client()

    status = client.get("/api/remote/status").json()
    assert status["active_sessions"] == 1
    assert status["active_connections"] == 1
    assert status["sessions"][0]["label"] == "Kitchen phone"
    assert status["sessions"][0]["generation"] == 1
    assert status["sessions"][0]["client_mode"] == "mobile-replayable"

    live = client.get("/api/remote/connections").json()
    connection = live["connections"][0]
    assert connection["session_label"] == "Kitchen phone"
    assert connection["address"] == "10.0.0.9"
    assert connection["device_id"] == "phone-1"
    assert connection["role_label"]
    assert live["sessions"][0]["session_id"] == session["session_id"]

    disconnected = client.post(
        f"/api/remote/connections/{connection['connection_id']}/disconnect",
    )
    assert disconnected.status_code == 200
    assert disconnected.json()["disconnected"] is True
    assert remote_connections.registry.list() == []
    assert client.post("/api/remote/connections/missing/disconnect").status_code == 404


def test_stop_by_connection_id_keeps_the_session_alive() -> None:
    session = ra.create_remote_session(600)
    handle = remote_connections.registry.register(
        session_id=session["session_id"],
        role=remote_connections.ROLE_MOBILE,
        address="127.0.0.1",
    )
    client = _client()
    response = client.post("/api/remote/stop", json={"connection_id": handle.connection_id})
    assert response.status_code == 200
    assert response.json()["disconnected"] == 1
    assert ra.session_principal(session["session_id"]) is not None


class _FakeWebSocket:
    def __init__(self, token: str) -> None:
        self.scope = {
            "type": "websocket",
            "path": "/ws/remote/access",
            "query_string": b"device_id=phone-live",
            "headers": [(b"user-agent", b"Mobile Safari")],
            "subprotocols": ["atlas", token],
            "client": ("192.168.1.44", 50555),
            "scheme": "http",
        }
        self.accepted = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self._incoming: asyncio.Queue[object] = asyncio.Queue()

    async def accept(self, subprotocol: str | None = None) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        return await self._incoming.get()  # type: ignore[return-value]

    async def send_json(self, _frame: dict[str, object]) -> None:
        pass

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason


async def _wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return False


def test_websocket_registers_live_connection_and_owner_disconnect_closes_it() -> None:
    from atlas.api.remote_router import ws_remote_access

    async def scenario() -> None:
        session = ra.create_remote_session(600, label="Live phone")
        socket = _FakeWebSocket(session["token"])
        task = asyncio.create_task(ws_remote_access(socket))
        try:
            assert await _wait_until(lambda: bool(remote_connections.registry.list()))
            row = remote_connections.registry.list()[0]
            assert row["session_id"] == session["session_id"]
            assert row["device_id"] == "phone-live"
            assert row["address"] == "192.168.1.44"
            client = _client()
            connections = client.get("/api/remote/connections").json()["connections"]
            assert connections[0]["connection_id"] == row["connection_id"]
            disconnected = client.post(
                f"/api/remote/connections/{row['connection_id']}/disconnect",
            )
            assert disconnected.status_code == 200
            assert await _wait_until(lambda: socket.close_code == 4404)
            await asyncio.wait_for(task, timeout=2)
            assert remote_connections.registry.list() == []
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            ra.revoke_remote_session(session["session_id"])

    asyncio.run(scenario())


def test_session_generation_bumps_on_grant_update() -> None:
    grant = {"resource": {"kind": "session", "id": "conv-a"},
             "actions": ["conversations/read"]}
    session = ra.create_remote_session(600, grants=[grant])
    assert ra.session_generation(session["session_id"]) == 1
    assert ra.session_id_for_token(session["token"]) == session["session_id"]
    assert ra.update_session_grants(session["session_id"], [
        {"resource": {"kind": "session", "id": "conv-a"},
         "actions": ["conversations/read", "runs/start"]},
    ])
    assert ra.session_generation(session["session_id"]) == 2
    row = next(
        item for item in ra.list_remote_sessions()
        if item["session_id"] == session["session_id"]
    )
    assert row["generation"] == 2 and row["grants_count"] == 1


def test_attachment_lease_records_scope_profile_and_capabilities(tmp_path) -> None:
    client = _client()
    workspace = str(tmp_path)
    created = client.post("/api/remote/attachments", json={
        "workspace": workspace,
        "client_mode": "mobile-replayable",
        "capabilities": ["conversations/read", "runs/start"],
        "ttl_seconds": 600,
    })
    assert created.status_code == 200, created.text
    lease = created.json()["attachment"]
    assert lease["attachmentId"].startswith("att_")
    assert lease["clientMode"] == "mobile-replayable"
    assert lease["hostKind"] == "local"
    assert lease["capabilities"] == ["conversations/read", "runs/start"]
    assert lease["generation"] == 0 and lease["workspaceIdentity"]
    listed = client.get("/api/remote/attachments").json()
    assert [item["attachmentId"] for item in listed["attachments"]] == [lease["attachmentId"]]
    assert {item["client_mode"] for item in listed["delivery_profiles"]} == {
        "desktop-continuous", "mobile-replayable",
    }
    attachment_id = lease["attachmentId"]
    heartbeat = client.post(f"/api/remote/attachments/{attachment_id}/heartbeat")
    assert heartbeat.status_code == 200
    assert client.delete(f"/api/remote/attachments/{attachment_id}").status_code == 200
    assert client.delete(f"/api/remote/attachments/{attachment_id}").status_code == 404


def test_attachment_rejects_unknown_capability_for_mobile_profile(tmp_path) -> None:
    client = _client()
    response = client.post("/api/remote/attachments", json={
        "workspace": str(tmp_path),
        "client_mode": "mobile-replayable",
        "capabilities": ["workspace/write"],
    })
    assert response.status_code == 400
    assert "workspace/write" in response.text


def test_delivery_profiles_match_the_two_client_modes() -> None:
    desktop = remote_delivery.delivery_profile(remote_delivery.DESKTOP_CONTINUOUS)
    mobile = remote_delivery.delivery_profile(remote_delivery.MOBILE_REPLAYABLE)
    assert desktop.desktop_only_rows is True and desktop.replayable is False
    assert mobile.desktop_only_rows is False and mobile.replayable is True
    assert mobile.event_retention_per_session == 2000
    assert remote_delivery.capability_allowed("mobile-replayable", "event:message.delta")
    assert not remote_delivery.capability_allowed("mobile-replayable", "workspace/write")


def test_delivery_profile_endpoint_lists_both_modes() -> None:
    from atlas.api.runtime_ws_router import router as runtime_router

    app = FastAPI()
    app.include_router(runtime_router)
    response = TestClient(app).get("/api/runtime/delivery-profiles")
    assert response.status_code == 200
    profiles = {item["client_mode"]: item for item in response.json()["profiles"]}
    assert profiles["desktop-continuous"]["transport"] == "/ws/chat"
    assert profiles["mobile-replayable"]["transport"] == "/ws/remote/replay"
    assert profiles["mobile-replayable"]["event_retention_per_session"] == 2000


def test_relay_pairing_requires_paired_device_and_is_single_use(tmp_path, monkeypatch) -> None:
    import atlas.relay as relay

    store = PairingStore(tmp_path / "pairing.sqlite")
    monkeypatch.setattr(relay, "_PAIRING_STORE", store)
    store.rotate_credential("phone-1")

    assert remote_pairing.pairing_status("phone-1")["paired"] is True
    with pytest.raises(remote_pairing.PairingError):
        remote_pairing.create_relay_pairing("unknown-device")

    client = _client()
    status = client.get("/api/remote/pairing/status?device_id=phone-1")
    assert status.status_code == 200 and status.json()["paired"] is True
    created = client.post("/api/remote/pairing/relay-token", json={
        "device_id": "phone-1", "channel": "phone-1-live", "ttl_seconds": 60,
    })
    assert created.status_code == 200, created.text
    payload = created.json()
    assert payload["channel"] == "phone-1-live"
    assert payload["challenge"]
    assert payload["relay_path"].startswith("/ws/relay/phone-1-live?")
    assert store.verify_relay_challenge("phone-1", payload["challenge"]) is True
    assert store.verify_relay_challenge("phone-1", payload["challenge"]) is False

    limited = ra.create_remote_session(
        600,
        grants=[{"resource": {"kind": "session", "id": "conv-a"},
                 "actions": ["conversations/read"]}],
    )
    denied = client.post(
        "/api/remote/pairing/relay-token",
        json={"device_id": "phone-1"},
        headers={"X-Atlas-Api-Token": limited["token"]},
    )
    assert denied.status_code == 403
