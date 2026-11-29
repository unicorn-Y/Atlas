"""Self-hosted relay for paired mobile devices and desktop terminals.

The relay exposes one WebSocket endpoint, ``/ws/relay/{channel}``, and lets a
``device`` and a ``terminal`` join the same opaque channel. Both ends must be
paired devices (``PairingStore`` credential or a short-lived relay challenge);
the terminal may additionally use the local owner API token, because the
desktop is the machine hosting Atlas. Frames that are not relay control frames
(``ping``/``pong``/``relay.*``) are passed through untouched to the other role:
the relay never parses, rewrites, or logs an RPC payload.

Safety rails live here rather than in ``application.py``:

* one peer per ``(channel, role)``; a newer connection replaces the old one;
* a bounded per-conversation history lets a reconnecting peer ask for the
  frames it missed with ``{"type": "relay.resume", "after_sequence": N}``;
* a per-frame size cap and a per-connection frame-rate window;
* a heartbeat task that closes a connection whose peer stopped answering;
* idle channels expire after a bounded TTL; no payload is ever logged.

The endpoint is mounted by ``atlas.api.remote_router`` (``include_router``), so
``application.py`` does not need another mount line. In production the app-level
``OriginGuard`` still runs first: a paired phone should send its existing
remote-session token as the ``atlas`` WebSocket subprotocol (or the owner API
token header) for the guard, and its device credential/challenge as
``device_token``/``challenge`` query parameters for this module.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, WebSocket
from starlette.websockets import WebSocketDisconnect

from atlas.devices.pairing import PairingStore
from atlas.remote import relay_v2

log = logging.getLogger("atlas.relay")

RELAY_MAX_FRAME_BYTES = 64 * 1024
RELAY_FRAMES_PER_SECOND = 30
RELAY_HEARTBEAT_INTERVAL = relay_v2.RELAY_V2_HEARTBEAT_INTERVAL
RELAY_HEARTBEAT_TIMEOUT = 45.0
RELAY_HISTORY_SIZE = 64
RELAY_CHANNEL_IDLE_TTL = 120.0
RELAY_QUEUE_SIZE = 256

ROLE_DEVICE = "device"
ROLE_TERMINAL = "terminal"
_ROLES = frozenset({ROLE_DEVICE, ROLE_TERMINAL})
_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_CONTROL_TYPES = frozenset({
    "ping",
    "pong",
    "relay.ping",
    "relay.pong",
    "relay.heartbeat",
    "relay.resume",
    "relay.replay",
    "relay.welcome",
    "relay.error",
    "relay.leave",
    "relay.close",
    "relay.peer.joined",
    "relay.peer.left",
})

router = APIRouter()


class RelayAuthError(PermissionError):
    """The caller did not prove a paired device identity."""


@dataclass(frozen=True, slots=True)
class RelayIdentity:
    role: str
    device_id: str
    via: str  # "owner" | "credential" | "challenge"


# ---------------------------------------------------------------------------
# Channel state
# ---------------------------------------------------------------------------


@dataclass(eq=False, slots=True)
class RelayPeer:
    channel: str
    role: str
    device_id: str
    websocket: Any
    loop: asyncio.AbstractEventLoop
    rate_limit: int
    queue: asyncio.Queue[str | None] = field(
        default_factory=lambda: asyncio.Queue(RELAY_QUEUE_SIZE)
    )
    joined_at: float = 0.0
    last_seen: float = 0.0
    frame_times: deque[float] = field(default_factory=deque)
    dropped: int = 0
    generation: int = 1
    client_mode: str = "mobile-replayable"
    message_window: relay_v2.MessageSequenceWindow = field(
        default_factory=relay_v2.MessageSequenceWindow
    )

    def touch(self, now: float) -> None:
        self.last_seen = now

    def allow_frame(self, now: float) -> bool:
        while self.frame_times and now - self.frame_times[0] >= 1.0:
            self.frame_times.popleft()
        if len(self.frame_times) >= self.rate_limit:
            return False
        self.frame_times.append(now)
        return True

    def offer(self, text: str | None) -> None:
        """Queue one outgoing text for this peer's writer (thread-safe)."""

        try:
            self.loop.call_soon_threadsafe(self._enqueue, text)
        except RuntimeError:  # the peer's loop is gone
            pass

    def _enqueue(self, text: str | None) -> None:
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            # A slow peer must not block the other role's event loop. Control
            # frames are not retried; the heartbeat eventually closes it.
            self.dropped += 1


@dataclass(eq=False, slots=True)
class RelayChannel:
    name: str
    peers: dict[str, RelayPeer] = field(default_factory=dict)
    history: deque[tuple[int, str, str]] = field(default_factory=deque)
    sequence: int = 0
    created_at: float = 0.0
    last_active: float = 0.0
    closed_at: float | None = None


class RelayHub:
    """Process-local channel registry, history and forwarding rules."""

    def __init__(
        self,
        *,
        max_frame_bytes: int = RELAY_MAX_FRAME_BYTES,
        frames_per_second: int = RELAY_FRAMES_PER_SECOND,
        heartbeat_interval: float = RELAY_HEARTBEAT_INTERVAL,
        heartbeat_timeout: float = RELAY_HEARTBEAT_TIMEOUT,
        history_size: int = RELAY_HISTORY_SIZE,
        channel_idle_ttl: float = RELAY_CHANNEL_IDLE_TTL,
        clock=time.monotonic,
    ) -> None:
        self.max_frame_bytes = max(256, int(max_frame_bytes))
        self.frames_per_second = max(1, int(frames_per_second))
        self.heartbeat_interval = max(0.01, float(heartbeat_interval))
        self.heartbeat_timeout = max(0.0, float(heartbeat_timeout))
        self.history_size = max(0, int(history_size))
        self.channel_idle_ttl = max(0.0, float(channel_idle_ttl))
        self.clock = clock
        self._lock = threading.RLock()
        self._channels: dict[str, RelayChannel] = {}

    # -- membership -----------------------------------------------------
    def join(
        self, name: str, role: str, device_id: str, websocket: Any,
    ) -> tuple[RelayChannel, RelayPeer, RelayPeer | None, RelayPeer | None]:
        now = self.clock()
        loop = asyncio.get_running_loop()
        with self._lock:
            self._prune_locked(now)
            channel = self._channels.get(name)
            if channel is None:
                channel = RelayChannel(name=name, created_at=now, last_active=now)
                self._channels[name] = channel
            replaced = channel.peers.pop(role, None)
            peer = RelayPeer(
                channel=name,
                role=role,
                device_id=device_id,
                websocket=websocket,
                loop=loop,
                rate_limit=self.frames_per_second,
                joined_at=now,
                last_seen=now,
                generation=(replaced.generation + 1) if replaced is not None else 1,
            )
            channel.peers[role] = peer
            channel.closed_at = None
            channel.last_active = now
            other = next(
                (item for other_role, item in channel.peers.items() if other_role != role),
                None,
            )
        return channel, peer, replaced, other

    def leave(self, peer: RelayPeer) -> RelayPeer | None:
        now = self.clock()
        with self._lock:
            channel = self._channels.get(peer.channel)
            if channel is None or channel.peers.get(peer.role) is not peer:
                return None
            channel.peers.pop(peer.role, None)
            channel.last_active = now
            if not channel.peers:
                channel.closed_at = now
            return next(iter(channel.peers.values()), None)

    def peers(self, name: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            channel = self._channels.get(name)
            if channel is None:
                return {}
            return {
                role: {"role": role, "device_id": peer.device_id}
                for role, peer in channel.peers.items()
            }

    # -- forwarding -----------------------------------------------------
    def forward(self, peer: RelayPeer, text: str) -> dict[str, Any]:
        now = self.clock()
        with self._lock:
            channel = self._channels.get(peer.channel)
            if channel is None or channel.peers.get(peer.role) is not peer:
                return {"sequence": 0, "forwarded": False}
            channel.sequence += 1
            sequence = channel.sequence
            channel.last_active = now
            if self.history_size:
                channel.history.append((sequence, peer.role, text))
                while len(channel.history) > self.history_size:
                    channel.history.popleft()
            other = next(
                (item for role, item in channel.peers.items() if role != peer.role),
                None,
            )
        if other is not None:
            other.offer(text)
        return {"sequence": sequence, "forwarded": other is not None}

    def resume(self, peer: RelayPeer, after_sequence: int) -> dict[str, Any]:
        with self._lock:
            channel = self._channels.get(peer.channel)
            if channel is None:
                return {
                    "type": "relay.replay",
                    "channel": peer.channel,
                    "latest_sequence": 0,
                    "frames": [],
                }
            latest = channel.sequence
            history = tuple(channel.history)
        frames: list[dict[str, Any]] = []
        for sequence, role, text in history:
            if sequence <= after_sequence or role == peer.role:
                continue
            try:
                frame = json.loads(text)
            except json.JSONDecodeError:
                continue
            frames.append({"sequence": sequence, "from": role, "frame": frame})
        return {
            "type": "relay.replay",
            "channel": peer.channel,
            "latest_sequence": latest,
            "frames": frames,
        }

    # -- lifecycle ------------------------------------------------------
    def _prune_locked(self, now: float) -> None:
        if self.channel_idle_ttl <= 0:
            return
        for name, channel in list(self._channels.items()):
            if channel.peers:
                continue
            closed_at = channel.closed_at or channel.last_active
            if now - closed_at > self.channel_idle_ttl:
                self._channels.pop(name, None)

    def channel_state(self, name: str) -> dict[str, Any] | None:
        """Test/observability view; never includes frame payloads."""

        with self._lock:
            channel = self._channels.get(name)
            if channel is None:
                return None
            return {
                "channel": channel.name,
                "roles": sorted(channel.peers),
                "sequence": channel.sequence,
                "history": len(channel.history),
                "closed": not channel.peers,
            }

    def clear(self) -> None:
        with self._lock:
            self._channels.clear()


# ---------------------------------------------------------------------------
# Module configuration (tests inject a tmp_path store/hub)
# ---------------------------------------------------------------------------

_LOCK = threading.RLock()
_PAIRING_STORE: PairingStore | None = None
_HUB: RelayHub | None = None
_UNSET = object()


def configure(
    *,
    pairing_store: PairingStore | None | object = _UNSET,
    hub: RelayHub | None | object = _UNSET,
) -> None:
    """Inject the pairing store and/or hub; ``None`` restores a lazy default.

    Omitted keyword arguments keep their current value, so tests can swap only
    the hub (rate/size limits) without dropping the injected pairing store.
    """

    global _PAIRING_STORE, _HUB
    with _LOCK:
        if pairing_store is not _UNSET:
            _PAIRING_STORE = pairing_store  # type: ignore[assignment]
        if hub is not _UNSET:
            _HUB = hub  # type: ignore[assignment]


def get_pairing_store() -> PairingStore:
    global _PAIRING_STORE
    with _LOCK:
        if _PAIRING_STORE is None:
            from atlas.config import DATA_ROOT

            _PAIRING_STORE = PairingStore(
                DATA_ROOT / "data" / "devices" / "device-pairing.sqlite"
            )
        return _PAIRING_STORE


def get_hub() -> RelayHub:
    global _HUB
    with _LOCK:
        if _HUB is None:
            _HUB = RelayHub()
        return _HUB


# ---------------------------------------------------------------------------
# Handshake identity
# ---------------------------------------------------------------------------


def _scope_headers(scope: dict[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, value in scope.get("headers") or ():
        name = key.decode("latin-1") if isinstance(key, bytes) else str(key)
        text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
        headers.setdefault(name.lower(), text)
    return headers


def _scope_query(scope: dict[str, Any]) -> dict[str, str]:
    raw = scope.get("query_string") or b""
    if isinstance(raw, bytes):
        raw = raw.decode("latin-1")
    values = parse_qs(str(raw), keep_blank_values=True)
    return {key: item[0] for key, item in values.items() if item}


def _bearer(scope: dict[str, Any]) -> str:
    headers = _scope_headers(scope)
    authorization = headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _owner_credential(scope: dict[str, Any]) -> str:
    headers = _scope_headers(scope)
    owner = headers.get("x-atlas-api-token", "").strip()
    if owner:
        return owner
    bearer = _bearer(scope)
    if bearer:
        return bearer
    protocols = [str(item) for item in scope.get("subprotocols") or ()]
    if len(protocols) > 1 and protocols[0] == "atlas":
        return protocols[1]
    return ""


def _device_credential(scope: dict[str, Any]) -> str:
    headers = _scope_headers(scope)
    for name in ("x-atlas-device-token", "x-atlas-relay-token"):
        value = headers.get(name, "").strip()
        if value:
            return value
    bearer = _bearer(scope)
    if bearer:
        return bearer
    query = _scope_query(scope)
    for name in ("device_token", "token", "access_token"):
        value = str(query.get(name) or "").strip()
        if value:
            return value
    protocols = [str(item) for item in scope.get("subprotocols") or ()]
    if len(protocols) > 1 and protocols[0] == "relay":
        return protocols[1]
    return ""


def _requested_role(scope: dict[str, Any]) -> str:
    query = _scope_query(scope)
    value = query.get("role") or _scope_headers(scope).get("x-atlas-relay-role") or ""
    return str(value).strip().lower()


def _requested_device_id(scope: dict[str, Any]) -> str:
    query = _scope_query(scope)
    return str(
        query.get("device_id")
        or _scope_headers(scope).get("x-atlas-device-id")
        or ""
    ).strip()


def _requested_challenge(scope: dict[str, Any]) -> str:
    query = _scope_query(scope)
    return str(
        query.get("challenge")
        or _scope_headers(scope).get("x-atlas-relay-challenge")
        or ""
    ).strip()


def _valid_device_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", value))


def authenticate(scope: dict[str, Any], channel: str) -> RelayIdentity:
    """Resolve one relay caller to a paired identity or raise RelayAuthError."""

    role = _requested_role(scope)
    if role not in _ROLES:
        raise RelayAuthError("relay role must be device or terminal")
    if not _CHANNEL_RE.fullmatch(channel or ""):
        raise RelayAuthError("relay channel is invalid")
    device_id = _requested_device_id(scope)
    challenge = _requested_challenge(scope)
    credential = _device_credential(scope)

    from atlas.origin_guard import _expected_api_token

    expected = _expected_api_token()
    owner = _owner_credential(scope)
    if expected and owner:
        try:
            owner_match = secrets.compare_digest(owner, expected)
        except TypeError:  # non-ASCII header value
            owner_match = False
        if owner_match and role == ROLE_TERMINAL:
            return RelayIdentity(ROLE_TERMINAL, device_id or "self", "owner")
        if owner_match:
            raise RelayAuthError("owner token may only join as terminal")

    if not device_id or not _valid_device_id(device_id):
        raise RelayAuthError("relay needs a paired device_id")
    store = get_pairing_store()
    if challenge and store.verify_relay_challenge(device_id, challenge):
        return RelayIdentity(role, device_id, "challenge")
    if credential and store.verify_credential(device_id, credential):
        return RelayIdentity(role, device_id, "credential")
    raise RelayAuthError("relay requires a paired device credential")


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------


def _accepted_subprotocol(websocket: WebSocket) -> str | None:
    protocols = list(websocket.scope.get("subprotocols") or ())
    for candidate in ("relay", "atlas"):
        if candidate in protocols:
            return candidate
    return None


async def _send_direct(websocket: WebSocket, frame: dict[str, Any]) -> None:
    with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
        await websocket.send_text(json.dumps(frame, ensure_ascii=False))


async def _writer(peer: RelayPeer) -> None:
    while True:
        try:
            text = await peer.queue.get()
        except asyncio.CancelledError:
            return
        if text is None:
            return
        try:
            await peer.websocket.send_text(text)
        except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
            return


async def _heartbeat(peer: RelayPeer, hub: RelayHub) -> None:
    while True:
        await asyncio.sleep(hub.heartbeat_interval)
        now = hub.clock()
        if hub.heartbeat_timeout and now - peer.last_seen > hub.heartbeat_timeout:
            with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
                await peer.websocket.close(code=4408, reason="relay heartbeat timeout")
            return
        peer.offer(json.dumps({
            "type": "relay.heartbeat",
            "protocol": relay_v2.RELAY_V2_PROTOCOL,
            "channel": peer.channel,
            "generation": peer.generation,
            "ts": int(time.time() * 1000),
        }, ensure_ascii=False))


@router.websocket("/ws/relay/{channel}")
async def relay_websocket(websocket: WebSocket, channel: str) -> None:
    """Relay one paired device and one terminal inside ``channel``."""

    hub = get_hub()
    try:
        identity = await asyncio.to_thread(authenticate, websocket.scope, channel)
    except RelayAuthError as exc:
        log.info("relay.rejected", channel=channel, reason=str(exc))
        with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
            await websocket.close(code=1008, reason="relay pairing required")
        return

    await websocket.accept(subprotocol=_accepted_subprotocol(websocket))
    channel_state, peer, replaced, other = hub.join(
        channel, identity.role, identity.device_id, websocket,
    )
    if replaced is not None:
        # Give the old peer's writer a tick to flush its welcome first, then
        # announce the replacement before closing so the phone can distinguish
        # "replaced" from a network drop.
        await asyncio.sleep(0.02)
        await _send_direct(replaced.websocket, relay_v2.kicked(
            channel=channel, role=replaced.role,
        ))
        with suppress(WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
            await replaced.websocket.close(code=4409, reason="relay role replaced")

    writer = asyncio.create_task(_writer(peer))
    heartbeat = asyncio.create_task(_heartbeat(peer, hub))
    peer.offer(json.dumps({
        "type": "relay.welcome",
        "protocol": relay_v2.RELAY_V2_PROTOCOL,
        "channel": channel,
        "role": identity.role,
        "device_id": identity.device_id,
        "via": identity.via,
        "generation": peer.generation,
        "client_mode": peer.client_mode,
        "latest_sequence": channel_state.sequence,
        "peers": hub.peers(channel),
        "heartbeat_interval": hub.heartbeat_interval,
    }, ensure_ascii=False))
    if other is not None:
        other.offer(json.dumps({
            "type": "relay.peer.joined",
            "channel": channel,
            "role": identity.role,
            "device_id": identity.device_id,
        }, ensure_ascii=False))

    try:
        while True:
            raw = await websocket.receive_text()
            now = hub.clock()
            peer.touch(now)
            size = len(raw.encode("utf-8", "replace"))
            if size > hub.max_frame_bytes:
                log.info("relay.frame_too_large", channel=channel, role=identity.role, bytes=size)
                await _send_direct(websocket, {
                    "type": "relay.error",
                    "code": "relay/frame-too-large",
                    "limit": hub.max_frame_bytes,
                })
                await websocket.close(code=4413, reason="relay frame too large")
                return
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                await _send_direct(websocket, {
                    "type": "relay.error",
                    "code": "relay/invalid-frame",
                })
                continue
            if not isinstance(frame, dict):
                await _send_direct(websocket, {
                    "type": "relay.error",
                    "code": "relay/invalid-frame",
                })
                continue
            kind = str(frame.get("type") or "")
            if kind == "relay.auth_init":
                try:
                    declaration = relay_v2.parse_auth_init(frame)
                except relay_v2.RelayV2Error as exc:
                    await _send_direct(websocket, relay_v2.auth_error(str(exc)))
                    await websocket.close(code=1008, reason="relay auth_init invalid")
                    return
                if declaration["device_id"] != identity.device_id:
                    await _send_direct(websocket, relay_v2.auth_error(
                        "auth_init device_id does not match this socket",
                        code="relay/device-mismatch",
                    ))
                    await websocket.close(code=1008, reason="relay device mismatch")
                    return
                store = get_pairing_store()
                proof = declaration["challenge"] or declaration["credential"]
                if proof:
                    valid = (
                        bool(declaration["challenge"])
                        and store.verify_relay_challenge(
                            declaration["device_id"], declaration["challenge"] or "",
                        )
                    ) or (
                        bool(declaration["credential"])
                        and store.verify_credential(
                            declaration["device_id"], declaration["credential"] or "",
                        )
                    )
                    if not valid:
                        await _send_direct(websocket, relay_v2.auth_error(
                            "relay credential or challenge is not valid",
                            code="relay/auth-failed",
                        ))
                        await websocket.close(code=1008, reason="relay auth_init rejected")
                        return
                peer.client_mode = declaration["client_mode"]
                await _send_direct(websocket, relay_v2.auth_ok(
                    channel=channel,
                    role=identity.role,
                    device_id=identity.device_id,
                    via=identity.via,
                    generation=peer.generation,
                    peer_present=bool(hub.peers(channel).keys() - {identity.role}),
                    heartbeat_interval=hub.heartbeat_interval,
                ))
                continue
            if kind == "relay.pair_status_query":
                peers = hub.peers(channel)
                await _send_direct(websocket, relay_v2.pair_status(
                    device_id=identity.device_id,
                    channel=channel,
                    role=identity.role,
                    paired=True,
                    peer_connected=any(role != identity.role for role in peers),
                    generation=peer.generation,
                ))
                continue
            if kind in {"relay.heartbeat", "heartbeat"}:
                await _send_direct(websocket, relay_v2.heartbeat_ack(
                    channel=channel, ts=frame.get("ts"),
                ))
                continue
            if kind in {"rpc-frame", "rpc.frame"}:
                try:
                    envelope = relay_v2.parse_rpc_frame(frame)
                except relay_v2.RelayV2Error as exc:
                    await _send_direct(websocket, {
                        "type": "relay.error",
                        "code": "relay/invalid-rpc-frame",
                        "reason": str(exc),
                    })
                    continue
                if not peer.allow_frame(now):
                    await _send_direct(websocket, {
                        "type": "relay.error",
                        "code": "relay/rate-limited",
                        "limit": hub.frames_per_second,
                    })
                    await websocket.close(code=4429, reason="relay rate limit")
                    return
                accepted = peer.message_window.accept(int(envelope["message_seq"]))
                await _send_direct(websocket, relay_v2.rpc_ack(
                    channel=channel,
                    message_seq=int(envelope["message_seq"]),
                    physical_seq=int(envelope["physical_seq"]),
                    duplicate=not accepted,
                ))
                if accepted:
                    hub.forward(peer, raw)
                continue
            if kind in {"ping", "relay.ping"}:
                peer.offer(json.dumps({
                    "type": "pong" if kind == "ping" else "relay.pong",
                    "channel": channel,
                    "t": frame.get("t"),
                    "ts": int(time.time() * 1000),
                }, ensure_ascii=False))
                continue
            if kind in {"pong", "relay.pong"}:
                continue
            if kind == "relay.resume":
                try:
                    after = max(0, int(frame.get("after_sequence", 0) or 0))
                except (TypeError, ValueError):
                    after = 0
                peer.offer(json.dumps(hub.resume(peer, after), ensure_ascii=False))
                continue
            if kind in {"relay.leave", "relay.close"}:
                break
            if kind in _CONTROL_TYPES or kind.startswith("relay."):
                # Clients may not spoof relay control notifications.
                await _send_direct(websocket, {
                    "type": "relay.error",
                    "code": "relay/unsupported-control",
                })
                continue
            if not peer.allow_frame(now):
                log.info(
                    "relay.rate_limited",
                    channel=channel, role=identity.role,
                    limit=hub.frames_per_second,
                )
                await _send_direct(websocket, {
                    "type": "relay.error",
                    "code": "relay/rate-limited",
                    "limit": hub.frames_per_second,
                })
                await websocket.close(code=4429, reason="relay rate limit")
                return
            # RPC/application frames are forwarded verbatim. The payload is
            # deliberately not inspected or logged.
            hub.forward(peer, raw)
    except (WebSocketDisconnect, OSError, RuntimeError, ConnectionError):
        log.debug("relay.connection_closed", channel=channel, role=identity.role)
    finally:
        remaining = hub.leave(peer)
        if remaining is not None:
            remaining.offer(json.dumps({
                "type": "relay.peer.left",
                "channel": channel,
                "role": identity.role,
                "device_id": identity.device_id,
            }, ensure_ascii=False))
        peer.offer(None)
        for task in (writer, heartbeat):
            task.cancel()
        await asyncio.gather(writer, heartbeat, return_exceptions=True)


__all__ = [
    "RELAY_CHANNEL_IDLE_TTL",
    "RELAY_FRAMES_PER_SECOND",
    "RELAY_HEARTBEAT_INTERVAL",
    "RELAY_HEARTBEAT_TIMEOUT",
    "RELAY_HISTORY_SIZE",
    "RELAY_MAX_FRAME_BYTES",
    "RelayAuthError",
    "RelayChannel",
    "RelayHub",
    "RelayIdentity",
    "RelayPeer",
    "authenticate",
    "configure",
    "get_hub",
    "get_pairing_store",
    "relay_websocket",
    "router",
]
