"""Relay V2 control frames: auth_init, pair_status, heartbeat and rpc acks.

The relay transport in :mod:`atlas.relay` forwards application frames
verbatim. ZCode's V2 pairing contract additionally needs a small control
vocabulary on top of that transport:

* ``relay.auth_init`` — a client declares its device identity/client mode after
  the socket opened; the server answers ``relay.auth_ok`` or ``relay.auth_error``;
* ``relay.pair_status_query`` / ``relay.pair_status`` — the phone asks whether
  its pairing and the terminal peer are present;
* ``relay.heartbeat`` — a 5 s liveness beat (the server also emits its own);
* ``relay.kicked`` — a role replacement is announced before the socket closes
  with code 4409, so a phone can distinguish "replaced" from "network lost";
* ``rpc-frame`` envelopes carry ``messageSeq``/``physicalSeq`` and optional
  fragments; the relay acknowledges each new ``messageSeq`` with
  ``rpc-frame-ack`` and drops a duplicate envelope instead of forwarding it.

This module is framework-free so the relay and the protocol-simulator tests
share the exact frame shapes.
"""
from __future__ import annotations

import re
from collections import deque
from typing import Any

RELAY_V2_PROTOCOL = "atlas-relay-v2"
RELAY_V2_HEARTBEAT_INTERVAL = 5.0
MAX_FRAGMENTS = 64
MAX_SEEN_MESSAGES = 512

_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class RelayV2Error(ValueError):
    """One V2 control/RPC frame is malformed."""


def _int(value: Any, *, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool):
        raise RelayV2Error(f"{name} 必须是非负整数")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RelayV2Error(f"{name} 必须是非负整数") from exc
    if number < minimum:
        raise RelayV2Error(f"{name} 必须 >= {minimum}")
    return number


def parse_auth_init(frame: Any) -> dict[str, Any]:
    if not isinstance(frame, dict):
        raise RelayV2Error("auth_init 必须是对象")
    device_id = str(frame.get("device_id") or frame.get("deviceId") or "").strip()
    if not device_id or not _DEVICE_ID_RE.fullmatch(device_id):
        raise RelayV2Error("auth_init 需要有效的 device_id")
    client_mode = str(frame.get("client_mode") or frame.get("clientMode") or "mobile-replayable")
    return {
        "device_id": device_id,
        "challenge": str(frame.get("challenge") or "") or None,
        "credential": str(frame.get("credential") or frame.get("device_token") or "") or None,
        "client_mode": client_mode[:64],
        "protocol": str(frame.get("protocol") or RELAY_V2_PROTOCOL)[:64],
    }


def parse_rpc_frame(frame: Any) -> dict[str, Any]:
    """Validate one ``rpc-frame`` envelope; returns its routing metadata."""

    if not isinstance(frame, dict):
        raise RelayV2Error("rpc-frame 必须是对象")
    kind = str(frame.get("type") or "")
    if kind not in {"rpc-frame", "rpc.frame"}:
        raise RelayV2Error("不是 rpc-frame")
    message_seq = _int(
        frame.get("messageSeq", frame.get("message_seq")), name="messageSeq", minimum=1,
    )
    physical_raw = frame.get("physicalSeq", frame.get("physical_seq", 0))
    physical_seq = _int(physical_raw, name="physicalSeq", minimum=0)
    envelope = {
        "message_seq": message_seq,
        "physical_seq": physical_seq,
        "method": str(frame.get("method") or "")[:200] or None,
    }
    fragment = frame.get("fragment")
    if fragment is not None:
        if not isinstance(fragment, dict):
            raise RelayV2Error("fragment 必须是对象")
        index = _int(fragment.get("index"), name="fragment.index", minimum=0)
        total = _int(fragment.get("total"), name="fragment.total", minimum=1)
        if total > MAX_FRAGMENTS or index >= total:
            raise RelayV2Error("fragment 分片序号无效")
        frame_id = str(fragment.get("frameId") or fragment.get("frame_id") or "").strip()
        if not frame_id or len(frame_id) > 128:
            raise RelayV2Error("fragment.frameId 格式无效")
        envelope["fragment"] = {"index": index, "total": total, "frame_id": frame_id}
    return envelope


def auth_ok(
    *,
    channel: str,
    role: str,
    device_id: str,
    via: str,
    generation: int,
    peer_present: bool,
    heartbeat_interval: float = RELAY_V2_HEARTBEAT_INTERVAL,
) -> dict[str, Any]:
    return {
        "type": "relay.auth_ok",
        "protocol": RELAY_V2_PROTOCOL,
        "channel": channel,
        "role": role,
        "device_id": device_id,
        "via": via,
        "generation": generation,
        "peer_present": peer_present,
        "heartbeat_interval": heartbeat_interval,
    }


def auth_error(reason: str, *, code: str = "relay/auth-failed") -> dict[str, Any]:
    return {"type": "relay.auth_error", "protocol": RELAY_V2_PROTOCOL, "code": code, "reason": reason}


def pair_status(
    *,
    device_id: str,
    channel: str,
    role: str,
    paired: bool,
    peer_connected: bool,
    generation: int = 1,
) -> dict[str, Any]:
    return {
        "type": "relay.pair_status",
        "protocol": RELAY_V2_PROTOCOL,
        "device_id": device_id,
        "channel": channel,
        "role": role,
        "paired": paired,
        "peer_connected": peer_connected,
        "terminal_connected": peer_connected,
        "generation": generation,
    }


def kicked(*, channel: str, role: str, reason: str = "role-replaced") -> dict[str, Any]:
    return {
        "type": "relay.kicked",
        "protocol": RELAY_V2_PROTOCOL,
        "channel": channel,
        "role": role,
        "code": "relay/role-replaced",
        "reason": reason,
    }


def heartbeat_ack(*, channel: str, ts: Any = None) -> dict[str, Any]:
    return {
        "type": "relay.heartbeat",
        "protocol": RELAY_V2_PROTOCOL,
        "channel": channel,
        "ts": ts,
    }


def rpc_ack(
    *,
    channel: str,
    message_seq: int,
    physical_seq: int,
    duplicate: bool,
) -> dict[str, Any]:
    return {
        "type": "rpc-frame-ack",
        "protocol": RELAY_V2_PROTOCOL,
        "channel": channel,
        "messageSeq": message_seq,
        "physicalSeq": physical_seq,
        "duplicate": bool(duplicate),
    }


class MessageSequenceWindow:
    """Bounded per-peer memory of accepted RPC message sequence numbers."""

    def __init__(self, capacity: int = MAX_SEEN_MESSAGES) -> None:
        self.capacity = max(1, int(capacity))
        self._seen: set[int] = set()
        self._order: deque[int] = deque()

    def accept(self, message_seq: int) -> bool:
        """True for a new sequence; False for a duplicate (ack, no forward)."""

        if message_seq in self._seen:
            return False
        self._seen.add(message_seq)
        self._order.append(message_seq)
        while len(self._order) > self.capacity:
            evicted = self._order.popleft()
            self._seen.discard(evicted)
        return True

    def reset(self) -> None:
        self._seen.clear()
        self._order.clear()


__all__ = [
    "MAX_FRAGMENTS",
    "MAX_SEEN_MESSAGES",
    "MessageSequenceWindow",
    "RELAY_V2_HEARTBEAT_INTERVAL",
    "RELAY_V2_PROTOCOL",
    "RelayV2Error",
    "auth_error",
    "auth_ok",
    "heartbeat_ack",
    "kicked",
    "pair_status",
    "parse_auth_init",
    "parse_rpc_frame",
    "rpc_ack",
]