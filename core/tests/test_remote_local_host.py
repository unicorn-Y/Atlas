"""Local host registration, heartbeat/reconnect and continuous subscriptions."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import remote_router
from atlas.api.remote_router import router as remote_router_instance
from atlas.remote import local_host

pytestmark = pytest.mark.unit


class FakeClock:
    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def isolated():
    local_host.reset_for_tests(clock=lambda: 1_000.0)
    yield
    local_host.reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(remote_router_instance)
    return TestClient(app)


def test_register_reattach_heartbeat_and_reconnect_generation() -> None:
    clock = FakeClock()
    registry = local_host.LocalHostRegistry(clock=clock, heartbeat_timeout=30)
    first = registry.register("window-1", label="主窗口", pid=100, workspace="/tmp/a")
    host_id = first["host"]["hostId"]
    assert first["created"] is True and first["host"]["generation"] == 1

    # Renderer reload: same window/host re-attaches without a generation bump.
    again = registry.register("window-1", host_id=host_id, label="主窗口")
    assert again["created"] is False and again["reconnected"] is False
    assert again["host"]["generation"] == 1

    clock.advance(31)
    expired = registry.list(include_offline=True)[0]
    assert expired["status"] == "offline"
    assert expired["disconnectReason"] == "heartbeat-timeout"

    revived = registry.register("window-1", host_id=host_id, label="主窗口")
    assert revived["reconnected"] is True
    assert revived["host"]["generation"] == 2

    beat = registry.heartbeat(host_id, activity="idle")
    assert beat["ok"] is True and beat["host"]["generation"] == 2


def test_subscription_resumes_tail_and_reports_gap_with_duplicate_dedupe() -> None:
    registry = local_host.LocalHostRegistry(clock=lambda: 10.0)
    host = registry.register("window-2", label="窗口", capabilities=["runs"])
    host_id = host["host"]["hostId"]
    subscribed = registry.subscribe(host_id, topics=["conv-a"], after_sequence=0)
    assert subscribed["resume"]["type"] == "snapshot"

    first = registry.publish("run.started", {"x": 1}, topics=["conv-a"], event_id="evt-1")
    second = registry.publish("message.delta", {"x": 2}, topics=["conv-a"], event_id="evt-1")
    assert first["duplicate"] is False and second["duplicate"] is True
    assert second["sequence"] == first["sequence"]

    other = registry.publish("message.delta", {"x": 3}, topics=["conv-b"])
    assert other["delivered"] == 0  # subscription only listens to conv-a

    replay = registry.resume(host_id, after_sequence=0)
    assert replay["type"] == "replay"
    assert [event["event"] for event in replay["events"]] == ["run.started"]

    acked = registry.ack(host_id, replay["nextSequence"])
    assert acked["afterSequence"] == 1
    assert registry.resume(host_id)["type"] == "replay"
    assert registry.resume(host_id)["events"] == []

    registry.disconnect(host_id, reason="reload")
    reconnected = registry.heartbeat(host_id)
    assert reconnected["reconnected"] is True
    assert reconnected["host"]["generation"] == 2


def test_subscription_gap_becomes_snapshot_tail() -> None:
    clock = FakeClock()
    registry = local_host.LocalHostRegistry(clock=clock, buffer_size=3, snapshot_tail=2)
    host = registry.register("window-3")
    host_id = host["host"]["hostId"]
    for index in range(6):
        registry.publish("message.delta", {"index": index})
    gap = registry.resume(host_id, after_sequence=0)
    assert gap["type"] == "snapshot"
    assert gap["reason"] == "buffer-gap"
    assert [event["data"]["index"] for event in gap["events"]] == [4, 5]
    assert gap["tailWindowRows"] == 2


def test_host_routes_register_heartbeat_and_resume() -> None:
    local_host.reset_for_tests()
    client = _client()
    created = client.post("/api/remote/hosts/register", json={
        "window_id": "window-routes", "label": "测试窗口", "pid": 42,
        "workspace": "/tmp/work", "capabilities": ["runs", "task-view"],
    })
    assert created.status_code == 200, created.text
    host = created.json()["host"]
    host_id = host["hostId"]
    assert host["generation"] == 1 and host["clientMode"] == "desktop-continuous"

    listed = client.get("/api/remote/hosts")
    assert listed.status_code == 200
    assert [row["hostId"] for row in listed.json()["hosts"]] == [host_id]

    beat = client.post(f"/api/remote/hosts/{host_id}/heartbeat", json={"activity": "idle"})
    assert beat.status_code == 200 and beat.json()["ok"] is True

    subscribed = client.post(f"/api/remote/hosts/{host_id}/subscribe", json={
        "topics": ["conv-a"], "after_sequence": 0,
    })
    assert subscribed.status_code == 200
    result = remote_router.publish_remote_event(
        "run.started", {"event_id": "route-evt-1"},
        [{"kind": "session", "id": "conv-a"}],
    )
    assert result["host_delivered"] == 1
    events = client.get(f"/api/remote/hosts/{host_id}/events", params={"after_sequence": 0})
    assert events.status_code == 200
    assert [event["event"] for event in events.json()["events"]] == ["run.started"]

    disconnected = client.post(f"/api/remote/hosts/{host_id}/disconnect", json={"reason": "test"})
    assert disconnected.status_code == 200
    revived = client.post(f"/api/remote/hosts/{host_id}/heartbeat", json={})
    assert revived.json()["reconnected"] is True
    assert revived.json()["host"]["generation"] == 2