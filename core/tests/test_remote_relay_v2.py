"""Relay V2 protocol simulated end-to-end with fake phone/terminal sockets.

No real network is opened: the production ``relay_websocket`` handler runs
against an in-memory socket pair. The ``PhoneSimulator``/``TerminalSimulator``
classes are the protocol simulator used when no physical phone is available.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from starlette.websockets import WebSocketDisconnect

from atlas import relay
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


class SimulatedSocket:
    """In-memory WebSocket carrying JSON frames for the relay handler."""

    def __init__(self, query: dict[str, str] | None = None, headers: dict[str, str] | None = None) -> None:
        from urllib.parse import urlencode

        self.scope: dict[str, Any] = {
            "type": "websocket",
            "path": "/ws/relay/sim",
            "query_string": urlencode(query or {}).encode("ascii"),
            "headers": [(key.encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()],
            "subprotocols": [],
            "client": ("127.0.0.1", 43210),
            "scheme": "http",
        }
        self.accepted = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._incoming: asyncio.Queue[Any] = asyncio.Queue()

    async def accept(self, subprotocol: str | None = None) -> None:
        self.accepted = True

    async def receive_text(self) -> str:
        item = await self._incoming.get()
        if item is _CLOSE:
            raise WebSocketDisconnect(code=1000)
        if isinstance(item, BaseException):
            raise item
        return item

    async def send_text(self, text: str) -> None:
        await self.sent.put(json.loads(text))

    async def send_json(self, data: dict[str, Any]) -> None:
        await self.sent.put(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.close_code = code
        self.close_reason = reason

    def send(self, frame: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(frame))

    def disconnect(self) -> None:
        self._incoming.put_nowait(_CLOSE)

    async def receive(self, timeout: float = 2.0) -> dict[str, Any]:
        return await asyncio.wait_for(self.sent.get(), timeout)

    async def receive_type(self, wanted: str, timeout: float = 2.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            remaining = max(0.0, deadline - time.monotonic())
            frame = await self.receive(remaining)
            if frame.get("type") == wanted:
                return frame


class PhoneSimulator:
    """One simulated phone driving the V2 handshake and RPC frames."""

    def __init__(self, channel: str, device_id: str, *, challenge: str | None = None,
                 credential: str | None = None) -> None:
        query = {"role": "device", "device_id": device_id}
        if challenge:
            query["challenge"] = challenge
        if credential:
            query["device_token"] = credential
        self.socket = SimulatedSocket(query=query)
        self.channel = channel
        self.task: asyncio.Task[None] | None = None
        self.welcome: dict[str, Any] | None = None

    async def join(self) -> dict[str, Any]:
        self.task = asyncio.create_task(relay.relay_websocket(self.socket, self.channel))
        self.welcome = await self.socket.receive_type("relay.welcome")
        assert self.socket.accepted is True
        return self.welcome

    async def auth_init(self, *, challenge: str | None = None) -> dict[str, Any]:
        frame = {"type": "relay.auth_init", "device_id": self.socket.scope["query_string"] and self._device_id()}
        if challenge:
            frame["challenge"] = challenge
        self.socket.send(frame)
        return await self.socket.receive_type("relay.auth_ok")

    def _device_id(self) -> str:
        from urllib.parse import parse_qs

        return parse_qs(self.socket.scope["query_string"].decode())[ "device_id"][0]

    async def pair_status(self) -> dict[str, Any]:
        self.socket.send({"type": "relay.pair_status_query"})
        return await self.socket.receive_type("relay.pair_status")

    async def rpc(self, message_seq: int, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.socket.send({
            "type": "rpc-frame",
            "messageSeq": message_seq,
            "physicalSeq": message_seq,
            "method": method,
            "params": params,
        })
        return await self.socket.receive_type("rpc-frame-ack")

    async def heartbeat(self) -> dict[str, Any]:
        self.socket.send({"type": "relay.heartbeat", "ts": 7})
        return await self.socket.receive_type("relay.heartbeat")

    async def stop(self) -> None:
        self.socket.disconnect()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class TerminalSimulator:
    """One simulated desktop relay terminal using the owner token."""

    def __init__(self, channel: str, owner_token: str = "owner-token") -> None:
        self.socket = SimulatedSocket(
            query={"role": "terminal"},
            headers={"x-atlas-api-token": owner_token},
        )
        self.channel = channel
        self.task: asyncio.Task[None] | None = None

    async def join(self) -> dict[str, Any]:
        self.task = asyncio.create_task(relay.relay_websocket(self.socket, self.channel))
        return await self.socket.receive_type("relay.welcome")

    async def stop(self) -> None:
        self.socket.disconnect()
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def _paired_store(tmp_path: Path, clock: FakeClock | None = None) -> PairingStore:
    store = PairingStore(tmp_path / "pairing.sqlite", clock=clock or FakeClock())
    challenge = store.create_device_challenge(120)
    claim = store.claim_device(challenge["challenge_id"], challenge["code"], "phone-1", "Phone")
    store.decide(claim["request_id"], "approve", "device-cred-1")
    assert store.verify_credential("phone-1", "device-cred-1")
    return store


@pytest.fixture()
def relay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("ATLAS_API_TOKEN", "owner-token")
    store = _paired_store(tmp_path)
    relay.configure(pairing_store=store, hub=relay.RelayHub())
    try:
        yield store
    finally:
        relay.configure(pairing_store=None, hub=None)


@pytest.mark.asyncio
async def test_v2_simulator_auth_pair_status_rpc_ack_and_heartbeat(relay_env) -> None:
    Store = relay_env
    Phone = PhoneSimulator(
        "chan-v2", "phone-1",
        challenge=Store.create_relay_challenge("phone-1", ttl=60)["challenge"],
    )
    Terminal = TerminalSimulator("chan-v2")
    try:
        welcome = await Phone.join()
        assert welcome["protocol"] == "atlas-relay-v2"
        assert welcome["generation"] == 1
        await Terminal.join()
        status = await Phone.pair_status()
        assert status["paired"] is True and status["terminal_connected"] is True
        assert status["protocol"] == "atlas-relay-v2"

        ack = await Phone.rpc(1, "screen.press", {"key": "home"})
        assert ack["type"] == "rpc-frame-ack" and ack["duplicate"] is False
        forwarded = await Terminal.socket.receive_type("rpc-frame")
        assert forwarded["method"] == "screen.press"

        duplicate = await Phone.rpc(1, "screen.press", {"key": "home"})
        assert duplicate["duplicate"] is True
        with pytest.raises(asyncio.TimeoutError):
            await Terminal.socket.receive_type("rpc-frame", timeout=0.2)

        beat = await Phone.heartbeat()
        assert beat["type"] == "relay.heartbeat" and beat["ts"] == 7
        auth = await Phone.auth_init(challenge=Store.create_relay_challenge("phone-1", ttl=60)["challenge"])
        assert auth["device_id"] == "phone-1" and auth["role"] == "device"
    finally:
        await Phone.stop()
        await Terminal.stop()


@pytest.mark.asyncio
async def test_v2_replacement_announces_kicked_before_close(relay_env) -> None:
    old = PhoneSimulator("chan-kick", "phone-1", credential="device-cred-1")
    new = PhoneSimulator("chan-kick", "phone-1", credential="device-cred-1")
    try:
        await old.join()
        await new.join()
        kicked = await old.socket.receive_type("relay.kicked")
        assert kicked["code"] == "relay/role-replaced"
        deadline = time.monotonic() + 2.0
        while old.socket.close_code is None and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert old.socket.close_code == 4409
    finally:
        await old.stop()
        await new.stop()


@pytest.mark.asyncio
async def test_expired_relay_challenge_is_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_API_TOKEN", "owner-token")
    clock = FakeClock()
    store = _paired_store(tmp_path, clock)
    relay.configure(pairing_store=store, hub=relay.RelayHub())
    try:
        challenge = store.create_relay_challenge("phone-1", ttl=10)
        clock.advance(11)
        phone = PhoneSimulator("chan-expired", "phone-1", challenge=challenge["challenge"])
        await relay.relay_websocket(phone.socket, "chan-expired")
        assert phone.socket.accepted is False
        assert phone.socket.close_code == 1008
    finally:
        relay.configure(pairing_store=None, hub=None)


@pytest.mark.asyncio
async def test_revoked_device_cannot_rejoin_with_old_credential(relay_env) -> None:
    store = relay_env
    store.revoke_credential("phone-1")
    phone = PhoneSimulator("chan-revoked", "phone-1", credential="device-cred-1")
    await relay.relay_websocket(phone.socket, "chan-revoked")
    assert phone.socket.accepted is False
    assert phone.socket.close_code == 1008