"""One-time relay pairing tokens around the existing ``PairingStore``.

The relay already accepts a short-lived challenge through
``PairingStore.create_relay_challenge`` and verifies it in ``atlas.relay``; the
missing piece was an owner-facing API that could mint one and hand a phone a
complete join descriptor. This module keeps that glue small and testable and
never stores the plaintext challenge itself.
"""
from __future__ import annotations

import re
import secrets
from typing import Any

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


class PairingError(ValueError):
    """The relay pairing request is invalid."""


def _store() -> Any:
    from atlas.relay import get_pairing_store

    return get_pairing_store()


def pairing_status(device_id: str) -> dict[str, Any]:
    device = str(device_id or "").strip()
    if not DEVICE_ID_RE.fullmatch(device):
        raise PairingError("设备标识格式无效")
    store = _store()
    return {
        "device_id": device,
        "paired": bool(store.has_credential(device)),
    }


def create_relay_pairing(
    device_id: str,
    *,
    channel: str | None = None,
    ttl_seconds: int = 60,
) -> dict[str, Any]:
    """Mint one single-use relay challenge for an already paired device."""

    device = str(device_id or "").strip()
    if not DEVICE_ID_RE.fullmatch(device):
        raise PairingError("设备标识格式无效")
    name = str(channel or f"{device}-{secrets.token_hex(4)}").strip()
    if not CHANNEL_RE.fullmatch(name):
        raise PairingError("relay 频道格式无效")
    store = _store()
    if not store.has_credential(device):
        raise PairingError("设备尚未完成配对，无法创建 relay 连接")
    try:
        challenge = store.create_relay_challenge(device, ttl=ttl_seconds)
    except ValueError as exc:
        raise PairingError(str(exc)) from exc
    query = (
        f"role=device&device_id={device}"
        f"&challenge={challenge['challenge']}"
    )
    relay_path = f"/ws/relay/{name}?{query}"
    qr_payload = (
        f"atlas-relay://join?channel={name}&device_id={device}"
        f"&challenge={challenge['challenge']}"
    )
    return {
        **challenge,
        "channel": name,
        "relay_path": relay_path,
        "join_url": qr_payload,
        "qr_payload": qr_payload,
        "protocol": "atlas-relay-v2",
        "ttl_seconds": max(10, min(int(ttl_seconds), 300)),
    }


__all__ = ["CHANNEL_RE", "DEVICE_ID_RE", "PairingError", "create_relay_pairing", "pairing_status"]
