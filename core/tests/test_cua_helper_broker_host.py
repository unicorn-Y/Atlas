"""Lifecycle-gated CUA broker socket host tests (fail-closed contracts)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from atlas.cua.broker import HelperBroker
from atlas.cua.helper_host import HelperBrokerHost
from atlas.cua.peer_transport import named_pipe_supported, peer_validation_supported

pytestmark = pytest.mark.unit


class FakeLifecycle:
    def __init__(self, **status) -> None:
        self.helper_id = "atlas-cua-helper"
        self.broker = HelperBroker(b"h" * 32)
        self.launcher_pid = os.getpid()
        self.launcher_identity = "test-launcher"
        self._status = {
            "installed": True, "verified": True, "running": True, "healthy": True,
            "version": "1.0.0", **status,
        }

    def status(self) -> dict:
        return dict(self._status)


class FakeServer:
    def __init__(self) -> None:
        self.running = False
        self.started = 0
        self.stopped = 0

    def start(self) -> None:
        self.running = True
        self.started += 1

    def stop(self) -> None:
        self.running = False
        self.stopped += 1

    def status(self) -> dict:
        return {"transport": "fake", "running": self.running, "requests": 0}


def test_unverified_helper_cannot_start_the_broker() -> None:
    host = HelperBrokerHost(FakeLifecycle(verified=False), server_factory=lambda handler: FakeServer())
    status = host.status()
    assert status["ok"] is False
    assert status["running"] is False
    assert status["gate"]["available"] is False
    with pytest.raises(Exception) as error:
        host.start()
    assert getattr(error.value, "code", "") == "CUA_BROKER_UNAVAILABLE"
    assert error.value.details["gate"]["verified"] is False


def test_unhealthy_or_stopped_helper_cannot_start_the_broker() -> None:
    for kwargs in ({"healthy": False}, {"running": False}, {"installed": False}):
        host = HelperBrokerHost(FakeLifecycle(**kwargs), server_factory=lambda handler: FakeServer())
        with pytest.raises(Exception):
            host.start()


def test_verified_helper_starts_and_stops_the_injected_server() -> None:
    servers: list[FakeServer] = []

    def factory(handler):
        server = FakeServer()
        servers.append(server)
        return server

    host = HelperBrokerHost(FakeLifecycle(), server_factory=factory)
    started = host.start()
    assert started["ok"] is True
    assert started["running"] is True
    assert started["gate"]["launcher_identity"] == "test-launcher"
    assert servers[0].started == 1
    # Idempotent: a second start reuses the running server.
    host.start()
    assert servers[0].started == 1
    stopped = host.stop()
    assert stopped["running"] is False
    assert servers[0].stopped == 1


def test_verified_helper_without_any_kernel_transport_fails_closed() -> None:
    if peer_validation_supported() or named_pipe_supported():
        pytest.skip("this host has a kernel-verified broker transport")
    host = HelperBrokerHost(FakeLifecycle())
    with pytest.raises(Exception) as error:
        host.start()
    assert getattr(error.value, "code", "") == "CUA_BROKER_UNAVAILABLE"


def test_verified_helper_selects_named_pipe_and_reports_it() -> None:
    if not named_pipe_supported():
        pytest.skip("Windows named-pipe transport is unavailable")

    class FakeTransport:
        pipe_name = r"\\.\pipe\atlas-cua-test"
        running = False

        def start(self) -> None:
            self.running = True

        def accept(self, timeout=None):
            return None

        def stop(self) -> None:
            self.running = False

        def status(self) -> dict:
            return {"transport": "named-pipe", "pipe": self.pipe_name,
                    "running": self.running, "connections": 0}

    host = HelperBrokerHost(
        FakeLifecycle(), transport="named-pipe",
        pipe_transport_factory=lambda: FakeTransport(),
    )
    try:
        status = host.start()
        assert status["transport_preference"] == "named-pipe"
        assert status["transport"]["transport"] == "named-pipe"
        assert status["transport"]["peer_validation"] == "GetNamedPipeClientProcessId"
        assert status["running"] is True
    finally:
        host.stop()


@pytest.mark.skipif(not peer_validation_supported(), reason="AF_UNIX peer credentials unavailable")
def test_verified_helper_starts_a_real_socket_server(tmp_path: Path) -> None:
    host = HelperBrokerHost(
        FakeLifecycle(),
        socket_path=tmp_path / "broker.sock",
        handler=lambda request, peer: {"ok": True, "pid": peer.pid},
    )
    try:
        status = host.start()
        assert status["running"] is True
        assert status["transport"]["peer_validation"] == "kernel"
    finally:
        host.stop()


async def test_router_refuses_broker_start_for_unverified_helper() -> None:
    from atlas.api.computer_router import router

    app = FastAPI()
    app.include_router(router)
    app.state.cua_helper_lifecycle = FakeLifecycle(verified=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/api/computer/helper/broker/start")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CUA_BROKER_UNAVAILABLE"
    assert response.json()["detail"]["gate"]["verified"] is False


async def test_router_reports_broker_status() -> None:
    from atlas.api.computer_router import router

    class FakeHost:
        def status(self):
            return {"ok": True, "running": True, "gate": {"available": True}, "transport": {}}

    app = FastAPI()
    app.include_router(router)
    app.state.cua_helper_broker_host = FakeHost()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/computer/helper/broker/status")
    assert response.status_code == 200
    assert response.json()["running"] is True