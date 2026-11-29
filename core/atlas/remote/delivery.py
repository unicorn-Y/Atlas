"""Desktop-continuous vs mobile-replayable delivery profiles.

ZCode separates the two consumers explicitly: the desktop attaches to a live
host and consumes full continuous rows, while a phone consumes a replayable,
bounded stream that can survive a dropped socket. Atlas already implements both
transports (``/ws/chat`` and ``/ws/remote/replay``); this module names the
contract so status surfaces, attachment leases and clients share one vocabulary
instead of hard-coding ad-hoc capability lists.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

DESKTOP_CONTINUOUS = "desktop-continuous"
MOBILE_REPLAYABLE = "mobile-replayable"

_CLIENT_MODE_RE = re.compile(r"^[a-z][a-z0-9-]{2,31}$")


@dataclass(frozen=True, slots=True)
class DeliveryProfile:
    client_mode: str
    transport: str
    desktop_only_rows: bool
    flush_interval_ms: int
    subscriber_buffer_max_ops: int
    event_retention_per_session: int
    snapshot_tail_window_rows: int
    replayable: bool
    capabilities: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["capabilities"] = list(self.capabilities)
        return value


_PROFILES = {
    DESKTOP_CONTINUOUS: DeliveryProfile(
        client_mode=DESKTOP_CONTINUOUS,
        transport="/ws/chat",
        desktop_only_rows=True,
        flush_interval_ms=30,
        subscriber_buffer_max_ops=500,
        event_retention_per_session=2000,
        snapshot_tail_window_rows=60,
        replayable=False,
        capabilities=(
            "conversations/read",
            "conversations/create",
            "runs/start",
            "runs/control",
            "remote/tasks",
            "event:*",
            "workspace/read",
            "workspace/write",
            "attachments/read",
            "attachments/write",
        ),
    ),
    MOBILE_REPLAYABLE: DeliveryProfile(
        client_mode=MOBILE_REPLAYABLE,
        transport="/ws/remote/replay",
        desktop_only_rows=False,
        flush_interval_ms=0,
        subscriber_buffer_max_ops=500,
        event_retention_per_session=2000,
        snapshot_tail_window_rows=60,
        replayable=True,
        capabilities=(
            "conversations/read",
            "remote/tasks",
            "runs/start",
            "runs/control",
            "event:*",
            "workspace/read",
            "attachments/read",
            "attachments/write",
        ),
    ),
}


class DeliveryProfileError(ValueError):
    """Unknown client mode or capability."""


def normalize_client_mode(value: Any, *, default: str = MOBILE_REPLAYABLE) -> str:
    text = str(value or default).strip().lower()
    if not _CLIENT_MODE_RE.fullmatch(text):
        raise DeliveryProfileError("client_mode 格式无效")
    if text not in _PROFILES:
        raise DeliveryProfileError(f"未知的客户端模式：{text}")
    return text


def delivery_profile(value: Any = MOBILE_REPLAYABLE) -> DeliveryProfile:
    return _PROFILES[normalize_client_mode(value, default=MOBILE_REPLAYABLE)]


def capabilities_for(client_mode: Any = MOBILE_REPLAYABLE) -> tuple[str, ...]:
    return delivery_profile(client_mode).capabilities


def capability_allowed(client_mode: Any, capability: str) -> bool:
    wanted = str(capability or "").strip()
    if not wanted:
        return False
    for candidate in capabilities_for(client_mode):
        if candidate == wanted:
            return True
        if candidate.endswith("/*") and wanted.startswith(candidate[:-1]):
            return True
        if candidate == "event:*" and wanted.startswith("event:"):
            return True
    return False


def validate_capabilities(client_mode: Any, requested: Any) -> tuple[str, ...]:
    mode = normalize_client_mode(client_mode)
    if requested is None:
        return capabilities_for(mode)
    if isinstance(requested, (str, bytes)) or not isinstance(requested, (list, tuple, set)):
        raise DeliveryProfileError("capabilities 必须是字符串数组")
    cleaned: list[str] = []
    for item in requested:
        text = str(item or "").strip()
        if not capability_allowed(mode, text):
            raise DeliveryProfileError(f"{mode} 不允许能力：{text or '空值'}")
        if text not in cleaned:
            cleaned.append(text)
    return tuple(cleaned)


__all__ = [
    "DESKTOP_CONTINUOUS",
    "DeliveryProfile",
    "DeliveryProfileError",
    "MOBILE_REPLAYABLE",
    "capabilities_for",
    "capability_allowed",
    "delivery_profile",
    "normalize_client_mode",
    "validate_capabilities",
]
