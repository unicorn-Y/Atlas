"""Self-hosted relay and replayable mobile stream, exercised with fake sockets.

No real network is opened: the relay and replay WebSocket endpoints are called
directly with a fake :class:`WebSocket` whose inbound frames are an asyncio
queue and whose outbound frames are captured. The pairing store is a real
tmp_path SQLite database so credential/challenge semantics are production code.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from atlas import relay
from atlas import remote_access as ra
from atlas.api import remote_router
from atlas.api.app_services import AppServices
from atlas.devices.pairing import PairingStore

pytestmark = pytest.mark.unit


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _ClientClose:
    pass


_CLOSE = _ClientClose()


class FakeWebSocket:
    """Minimal stand-in for a Starlette WebSocket."""

    def __init__(
        self,
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        subprotocols: list[str] | None = None,
        path: str = "/ws/test",
    ) -> None:
        from urllib.parse import urlencode

        header_pairs = [
            (key.encode("latin-1"), value.encode("latin-1"))
            for key, value in (headers or {}).items()
        ]
        self.scope: dict[str, Any] = {
            "type": "websocket",
            "path": path,
            "query_string": urlencode(query or {}).encode("ascii"),
            "headers": header_pairs,
            "subprotocols": list(subprotocols or ()),
            "client": ("127.0.0.1", 54321),
            "scheme": "http",
        }
        self.accepted = False
        self.accepted_subprotocol: str | None = None
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.sent: asyncio.Queue[Any] = asyncio.Queue()
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()

    async def accept(self, subprotocol: str | None = None) -> None:
        self.accepted = True
        self.accepted_subprotocol = subprotocol

    async def receive_text(self) -> str:
        item = await self._incoming.get()
        if item is _CLOSE:
            raise WebSocketDisconnect(code=1000)
        if isinstance(item, BaseException):
            raise item
        return item

    async def send_text(self, text: str) -> None:
        if not self.accepted:
            raise RuntimeError("socket was not accepted")
        await self.sent.put(text)

    async def send_json(self, data: dict[str, Any]) -> None:
        if not self.accepted:
            raise RuntimeError("socket was not accepted")
        await self.sent.put(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason

    def client_send(self, frame: dict[str, Any] | str) -> None:
        self._incoming.put_nowait(frame if isinstance(frame, str) else json.dumps(frame))

    def client_close(self) -> None:
        self._incoming.put_nowait(_CLOSE)

    async def receive(self, timeout: float = 2.0) -> dict[str, Any]:
        frame = await asyncio.wait_for(self.sent.get(), timeout)
        return json.loads(frame) if isinstance(frame, str) else frame


async def _recv_type(
    websocket: FakeWebSocket, wanted: str, *, timeout: float = 2.0, limit: int = 20,
) -> dict[str, Any]:
    for _ in range(limit):
        frame = await websocket.receive(timeout)
        if frame.get("type") == wanted:
            return frame
    raise AssertionError(f"never received {wanted!r}")


async def _wait_until(predicate, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not met in time")


async def _stop(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


def _pair_device(tmp_path: Path, clock: FakeClock | None = None) -> PairingStore:
    store = PairingStore(tmp_path / "pairing.sqlite", clock=clock or FakeClock())
    challenge = store.create_device_challenge(120)
    claim = store.claim_device(
        challenge["challenge_id"], challenge["code"], "phone-1", "Phone",
    )
    store.decide(claim["request_id"], "approve", "device-cred-1")
    assert store.verify_credential("phone-1", "device-cred-1")
    return store


@pytest.fixture()
def relay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_API_TOKEN", "owner-token")
    store = _pair_device(tmp_path)
    hub = relay.RelayHub()
    relay.configure(pairing_store=store, hub=hub)
    try:
        yield store, hub
    finally:
        relay.configure(pairing_store=None, hub=None)


def _device_ws(**kwargs: Any) -> FakeWebSocket:
    return FakeWebSocket(
        query={"role": "device", "device_id": "phone-1", "device_token": "device-cred-1"},
        **kwargs,
    )


def _terminal_ws(**kwargs: Any) -> FakeWebSocket:
    return FakeWebSocket(
        query={"role": "terminal"},
        headers={"x-atlas-api-token": "owner-token"},
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Relay: pairing, authorization, forwarding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_relay_rejects_unpaired_device_and_bad_requests(relay_env) -> None:
    unpaired = FakeWebSocket(
        query={"role": "device", "device_id": "phone-1", "device_token": "wrong"},
    )
    await relay.relay_websocket(unpaired, "chan-1")
    assert unpaired.accepted is False
    assert unpaired.close_code == 1008

    bad_role = FakeWebSocket(
        query={"role": "admin", "device_id": "phone-1", "device_token": "device-cred-1"},
    )
    await relay.relay_websocket(bad_role, "chan-1")
    assert bad_role.accepted is False and bad_role.close_code == 1008

    bad_channel = _device_ws()
    await relay.relay_websocket(bad_channel, "bad channel!")
    assert bad_channel.accepted is False and bad_channel.close_code == 1008

    # A paired device may join with a short-lived challenge instead of its
    # long-lived credential, exactly once.
    store, _hub = relay_env
    challenge = store.create_relay_challenge("phone-1", ttl=60)
    with_challenge = FakeWebSocket(
        query={
            "role": "device", "device_id": "phone-1",
            "challenge": challenge["challenge"],
        },
    )
    task = asyncio.create_task(relay.relay_websocket(with_challenge, "chan-challenge"))
    try:
        welcome = await with_challenge.receive()
        assert welcome["type"] == "relay.welcome" and welcome["via"] == "challenge"
    finally:
        await _stop(task)

    replay = FakeWebSocket(
        query={
            "role": "device", "device_id": "phone-1",
            "challenge": challenge["challenge"],
        },
    )
    await relay.relay_websocket(replay, "chan-challenge")
    assert replay.accepted is False and replay.close_code == 1008
    with pytest.raises(ValueError):
        store.create_relay_challenge("unknown-phone")


@pytest.mark.asyncio
async def test_relay_forwards_rpc_frames_without_logging_payload(relay_env, caplog) -> None:
    terminal = _terminal_ws()
    device = _device_ws()
    terminal_task = asyncio.create_task(relay.relay_websocket(terminal, "chan-rpc"))
    device_task = asyncio.create_task(relay.relay_websocket(device, "chan-rpc"))
    try:
        terminal_welcome = await terminal.receive()
        assert terminal_welcome["type"] == "relay.welcome"
        device_welcome = await device.receive()
        assert device_welcome["type"] == "relay.welcome"
        assert device_welcome["peers"]["terminal"]["device_id"] == "self"
        assert (await _recv_type(terminal, "relay.peer.joined"))["role"] == "device"

        marker = "SECRET-RPC-PAYLOAD-MARKER"
        rpc = {
            "type": "rpc.request", "id": "req-1", "method": "screen.press",
            "params": {"key": marker},
        }
        device.client_send(rpc)
        forwarded = await _recv_type(terminal, "rpc.request")
        assert forwarded == rpc  # verbatim passthrough, no relay envelope

        reply = {"type": "rpc.response", "id": "req-1", "result": {"ok": True}}
        terminal.client_send(reply)
        assert await _recv_type(device, "rpc.response") == reply
        assert marker not in caplog.text
    finally:
        await _stop(device_task)
        await _stop(terminal_task)


@pytest.mark.asyncio
async def test_relay_heartbeat_ping_pong_and_timeout(relay_env) -> None:
    _store, hub = relay_env
    device = _device_ws()
    task = asyncio.create_task(relay.relay_websocket(device, "chan-heartbeat"))
    try:
        assert (await device.receive())["type"] == "relay.welcome"
        device.client_send({"type": "ping", "t": 42})
        pong = await _recv_type(device, "pong")
        assert pong["t"] == 42
    finally:
        await _stop(task)

    # A peer that never answers the server heartbeat is closed.
    relay.configure(hub=relay.RelayHub(heartbeat_interval=0.01, heartbeat_timeout=0.05))
    silent = _device_ws()
    silent_task = asyncio.create_task(relay.relay_websocket(silent, "chan-silent"))
    try:
        assert (await silent.receive())["type"] == "relay.welcome"
        await _wait_until(lambda: silent.close_code == 4408)
        assert silent.close_reason == "relay heartbeat timeout"
    finally:
        await _stop(silent_task)


@pytest.mark.asyncio
async def test_relay_frame_size_and_rate_limits(relay_env) -> None:
    relay.configure(hub=relay.RelayHub(max_frame_bytes=256))
    oversized_ws = _device_ws()
    oversized = asyncio.create_task(relay.relay_websocket(oversized_ws, "chan-size"))
    try:
        assert (await oversized_ws.receive())["type"] == "relay.welcome"
        oversized_ws.client_send({"type": "rpc.request", "payload": "x" * 400})
        error = await _recv_type(oversized_ws, "relay.error")
        assert error["code"] == "relay/frame-too-large"
        await _wait_until(lambda: oversized_ws.close_code == 4413)
    finally:
        await _stop(oversized)

    relay.configure(hub=relay.RelayHub(frames_per_second=2))
    fast_ws = _device_ws()
    fast = asyncio.create_task(relay.relay_websocket(fast_ws, "chan-rate"))
    try:
        assert (await fast_ws.receive())["type"] == "relay.welcome"
        for index in range(3):
            fast_ws.client_send({"type": "rpc.request", "id": f"r{index}"})
        error = await _recv_type(fast_ws, "relay.error")
        assert error["code"] == "relay/rate-limited"
        await _wait_until(lambda: fast_ws.close_code == 4429)
    finally:
        await _stop(fast)


@pytest.mark.asyncio
async def test_relay_reconnect_replays_missed_frames(relay_env) -> None:
    first_terminal = _terminal_ws()
    first = asyncio.create_task(relay.relay_websocket(first_terminal, "chan-reconnect"))
    try:
        assert (await first_terminal.receive())["type"] == "relay.welcome"
    finally:
        await _stop(first)

    device = _device_ws()
    device_task = asyncio.create_task(relay.relay_websocket(device, "chan-reconnect"))
    second_terminal = _terminal_ws()
    second_task = asyncio.create_task(relay.relay_websocket(second_terminal, "chan-reconnect"))
    try:
        device_welcome = await device.receive()
        assert device_welcome["type"] == "relay.welcome"
        assert (await second_terminal.receive())["type"] == "relay.welcome"

        for index in range(2):
            device.client_send({"type": "rpc.request", "id": f"missed-{index}"})
        await _wait_until(lambda: relay.get_hub().channel_state("chan-reconnect")["sequence"] == 2)

        second_terminal.client_send({"type": "relay.resume", "after_sequence": 0})
        replay_frame = await _recv_type(second_terminal, "relay.replay")
        assert replay_frame["latest_sequence"] == 2
        assert [item["frame"]["id"] for item in replay_frame["frames"]] == [
            "missed-0", "missed-1",
        ]
        assert all(item["from"] == "device" for item in replay_frame["frames"])
    finally:
        await _stop(second_task)
        await _stop(device_task)


@pytest.mark.asyncio
async def test_relay_replaces_same_role_connection(relay_env) -> None:
    old = _device_ws()
    old_task = asyncio.create_task(relay.relay_websocket(old, "chan-replace"))
    new = _device_ws()
    new_task = asyncio.create_task(relay.relay_websocket(new, "chan-replace"))
    try:
        assert (await old.receive())["type"] == "relay.welcome"
        assert (await new.receive())["type"] == "relay.welcome"
        await _wait_until(lambda: old.close_code == 4409)
        assert old.close_reason == "relay role replaced"
    finally:
        await _stop(new_task)
        await _stop(old_task)


# ---------------------------------------------------------------------------
# Replayable server-side buffer
# ---------------------------------------------------------------------------


def test_replay_resume_replays_after_sequence_and_dedupes_watermark() -> None:
    log = ra.replay_reset_for_tests(max_events=10)
    for index in range(3):
        log.append("conv-a", "message.delta", {"content": str(index)})

    page = log.resume("conv-a", after_sequence=0)
    assert page["type"] == "replay"
    assert page["conversation_id"] == "conv-a"
    assert [event["sequence"] for event in page["events"]] == [1, 2, 3]
    assert page["watermark"] == 3 and page["next_sequence"] == 3

    deduped = log.resume("conv-a", after_sequence=1, watermark=2)
    assert [event["sequence"] for event in deduped["events"]] == [3]
    assert deduped["from_sequence"] == 2

    caught_up = log.resume("conv-a", after_sequence=3)
    assert caught_up["events"] == [] and caught_up["watermark"] == 3


def test_replay_gap_returns_snapshot_and_client_ahead_resets() -> None:
    log = ra.replay_reset_for_tests(max_events=2)
    for _ in range(4):
        log.append("conv-a", "message.delta", {"content": "x"})

    gap = log.resume("conv-a", after_sequence=0)
    assert gap["type"] == "snapshot"
    assert gap["reason"] == "buffer-gap"
    assert gap["watermark"] == 4 and gap["oldest_sequence"] == 3
    assert [event["sequence"] for event in gap["events"]] == [3, 4]

    assert log.resume("conv-a", after_sequence=2)["type"] == "replay"
    assert [event["sequence"] for event in log.resume("conv-a", after_sequence=3)["events"]] == [4]

    ahead = log.resume("conv-a", after_sequence=0, watermark=99)
    assert ahead["type"] == "snapshot" and ahead["reason"] == "client-ahead"
    assert ahead["reset"] is True

    missing = log.resume("never-seen", after_sequence=0)
    assert missing["type"] == "snapshot" and missing["reason"] == "no-buffer"


def test_replay_buffer_bounds_and_idle_cleanup() -> None:
    clock = FakeClock()
    log = ra.replay_reset_for_tests(
        max_events=3, max_conversations=1, idle_ttl=10.0, clock=clock,
    )
    for _ in range(6):
        log.append("conv-a", "message.delta", {})
    state = log.state("conv-a")
    assert state["events"] == 3
    assert state["oldest_sequence"] == 4
    assert state["watermark"] == 6

    log.append("conv-b", "message.delta", {})
    assert log.state("conv-a") == {}  # max_conversations evicted the oldest unread tail
    assert log.state("conv-b")["watermark"] == 1

    clock.advance(11)
    assert log.state("conv-b") == {}  # idle tail is gone after the TTL
    assert log.resume("conv-b", after_sequence=0)["reason"] == "no-buffer"


def test_replay_page_limit_reports_more() -> None:
    log = ra.replay_reset_for_tests(max_events=10)
    for _ in range(5):
        log.append("conv-a", "message.delta", {})
    page = log.resume("conv-a", after_sequence=0, limit=2)
    assert [event["sequence"] for event in page["events"]] == [1, 2]
    assert page["has_more"] is True and page["next_sequence"] == 2
    rest = log.resume("conv-a", after_sequence=page["next_sequence"], limit=10)
    assert [event["sequence"] for event in rest["events"]] == [3, 4, 5]


@pytest.mark.asyncio
async def test_publish_remote_event_buffers_and_notifies_followers() -> None:
    ra.replay_reset_for_tests(max_events=10)
    follower = ra.subscribe_replay("conv-a")
    try:
        published = remote_router.publish_remote_event(
            "message.delta",
            {"content": "hello", "api_key": "must-redact"},
            [{"kind": "session", "id": "conv-a"}],
        )
        assert published["buffered"] == 1
        live = await follower.get(1.0)
        assert live is not None
        assert live["sequence"] == 1 and live["conversation_id"] == "conv-a"
        assert live["data"]["content"] == "hello"
        assert live["data"].get("api_key") != "must-redact"

        page = ra.replay_resume("conv-a", after_sequence=0)
        assert page["type"] == "replay"
        assert [event["sequence"] for event in page["events"]] == [1]
    finally:
        follower.close()
    assert ra.replay_state("conv-a")["subscribers"] == 0


# ---------------------------------------------------------------------------
# Replayable mobile WebSocket
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_websocket_replays_live_gap_and_snapshot() -> None:
    ra.replay_reset_for_tests(max_events=4)
    ra.replay_append("conv-a", "message.delta", {"content": "one"})
    ra.replay_append("conv-a", "message.delta", {"content": "two"})

    websocket = FakeWebSocket()
    task = asyncio.create_task(remote_router.ws_remote_replay(websocket, AppServices()))
    try:
        websocket.client_send({"type": "snapshot", "conversation_id": "conv-a"})
        baseline = await websocket.receive()
        assert baseline["type"] == "snapshot"
        assert baseline["watermark"] == 2 and baseline["reason"] == "snapshot"
        assert [event["sequence"] for event in baseline["events"]] == [1, 2]

        websocket.client_send({
            "type": "resume", "conversation_id": "conv-a",
            "after_sequence": 1, "watermark": 1,
        })
        replay = await websocket.receive()
        assert replay["type"] == "replay"
        assert [event["sequence"] for event in replay["events"]] == [2]
        assert replay["mode"] == "replayable"

        remote_router.publish_remote_event(
            "message.delta", {"content": "live"},
            [{"kind": "session", "id": "conv-a"}],
        )
        live = await websocket.receive()
        assert live["type"] == "event" and live["sequence"] == 3

        websocket.client_send({
            "type": "resume", "conversation_id": "conv-a",
            "after_sequence": 0, "watermark": 3,
        })
        caught_up = await websocket.receive()
        assert caught_up["type"] == "replay" and caught_up["events"] == []

        for index in range(4):
            ra.replay_append("conv-a", "message.delta", {"content": f"overflow-{index}"})
        websocket.client_send({
            "type": "resume", "conversation_id": "conv-a",
            "after_sequence": 0, "watermark": 0,
        })
        snapshot = await websocket.receive()
        assert snapshot["type"] == "snapshot"
        assert snapshot["reason"] == "buffer-gap"
        assert snapshot["watermark"] == 7
        assert "messages" not in snapshot  # bare AppServices has no memory store
    finally:
        await _stop(task)


@pytest.mark.asyncio
async def test_replay_websocket_denies_ungranted_conversation(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    ra.replay_reset_for_tests()
    grant = ra.create_remote_session(
        600,
        grants=[{
            "resource": {"kind": "session", "id": "conv-a"},
            "actions": ["conversations/read"],
        }],
    )
    websocket = FakeWebSocket(subprotocols=["atlas", grant["token"]])
    task = asyncio.create_task(remote_router.ws_remote_replay(websocket, AppServices()))
    try:
        websocket.client_send({"type": "resume", "conversation_id": "conv-b"})
        denied = await websocket.receive()
        assert denied["type"] == "deny"
        assert denied["code"] == "remote-access/denied"
        assert denied["reason"] == "no-allow"
        await _wait_until(lambda: websocket.close_code == 4403)
    finally:
        await _stop(task)
        ra._reset_state_for_tests()


def test_replay_http_gap_endpoint_and_page_markers() -> None:
    ra.replay_reset_for_tests(max_events=10)
    ra.replay_append("conv-a", "message.delta", {"content": "one"})
    ra.replay_append("conv-a", "message.delta", {"content": "two"})

    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(remote_router.router)
    client = TestClient(app)

    included = [
        getattr(route, "original_router", None)
        for route in remote_router.router.routes
    ]
    assert relay.router in included
    assert "/ws/relay/{channel}" in {
        getattr(route, "path", "") for route in relay.router.routes
    }
    assert "/ws/remote/replay" in {
        getattr(route, "path", "") for route in remote_router.router.routes
    }

    page = client.get("/remote")
    assert page.status_code == 200
    for marker in (
        "/ws/remote/replay",
        "after_sequence",
        "watermark",
        "snapshot",
        "requestGap(",
    ):
        assert marker in page.text

    gap = client.get(
        "/api/remote/conversations/conv-a/events?after_sequence=1&watermark=1",
    )
    assert gap.status_code == 200
    body = gap.json()
    assert body["type"] == "replay"
    assert [event["sequence"] for event in body["events"]] == [2]

    limited = client.get("/api/remote/conversations/conv-a/events", headers={})
    assert limited.status_code == 200
