"""Live remote connection registry for the owner status surface.

A bearer session is a *credential*; a connection is one live consumer of that
credential (one WebSocket). The owner panel needs the distinction to show
"who is connected from where, as which role, since when" and to disconnect one
misbehaving tab without revoking every device that shares the session.

Records are process-local on purpose: a connection does not outlive the server
process, while sessions are persisted in ``remote-access.json`` by
:mod:`atlas.remote_access`.
"""
from __future__ import annotations

import asyncio
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

ROLE_DESKTOP = "desktop-owner"
ROLE_MOBILE = "mobile-remote"
ROLE_LOCAL = "local"

ROLE_LABELS = {
    ROLE_DESKTOP: "桌面端",
    ROLE_MOBILE: "手机 / 远程",
    ROLE_LOCAL: "本机",
}

TRANSPORT_WEBSOCKET = "websocket"


@dataclass(eq=False, slots=True)
class Connection:
    """One live consumer of the remote surface."""

    connection_id: str
    session_id: str | None
    role: str
    transport: str
    address: str
    port: int | None
    device_id: str | None
    user_agent: str | None
    connected_at: float
    last_seen: float
    revoked: bool = False
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)
    _revoked_event: asyncio.Event | None = field(default=None, repr=False)

    def touch(self, now: float | None = None) -> None:
        self.last_seen = time.time() if now is None else now

    def public(self) -> dict[str, Any]:
        return {
            "connection_id": self.connection_id,
            "session_id": self.session_id,
            "role": self.role,
            "role_label": ROLE_LABELS.get(self.role, self.role),
            "transport": self.transport,
            "address": self.address,
            "port": self.port,
            "device_id": self.device_id,
            "user_agent": self.user_agent,
            "connected_at": self.connected_at,
            "last_seen": self.last_seen,
            "revoked": self.revoked,
        }

    def revoke(self) -> None:
        self.revoked = True
        event = self._revoked_event
        loop = self._loop
        if event is None:
            return
        try:
            if loop is not None:
                loop.call_soon_threadsafe(event.set)
            else:
                event.set()
        except RuntimeError:  # the reader's loop is gone
            pass

    async def wait_revoked(self) -> None:
        event = self._revoked_event
        if event is not None:
            await event.wait()


class ConnectionRegistry:
    """Thread-safe registry of live remote connections."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._connections: dict[str, Connection] = {}

    def register(
        self,
        *,
        session_id: str | None,
        role: str,
        transport: str = TRANSPORT_WEBSOCKET,
        address: str = "",
        port: int | None = None,
        device_id: str | None = None,
        user_agent: str | None = None,
    ) -> Connection:
        loop: asyncio.AbstractEventLoop | None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        now = self.clock()
        connection = Connection(
            connection_id=f"conn_{secrets.token_hex(12)}",
            session_id=session_id,
            role=role,
            transport=transport,
            address=address or "",
            port=port,
            device_id=device_id,
            user_agent=(user_agent or "")[:240] or None,
            connected_at=now,
            last_seen=now,
            _loop=loop,
            _revoked_event=asyncio.Event() if loop is not None else None,
        )
        with self._lock:
            self._connections[connection.connection_id] = connection
        return connection

    def unregister(self, connection_id: str) -> bool:
        with self._lock:
            return self._connections.pop(str(connection_id), None) is not None

    def touch(self, connection_id: str) -> None:
        connection = self.get(connection_id)
        if connection is not None:
            connection.touch(self.clock())

    def get(self, connection_id: str) -> Connection | None:
        with self._lock:
            return self._connections.get(str(connection_id))

    def list(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            rows = [
                connection
                for connection in self._connections.values()
                if not connection.revoked
                and (session_id is None or connection.session_id == session_id)
            ]
        rows.sort(key=lambda item: (item.connected_at, item.connection_id))
        return [row.public() for row in rows]

    def revoke(self, connection_id: str) -> bool:
        connection = self.get(connection_id)
        if connection is None or connection.revoked:
            return False
        connection.revoke()
        return True

    def revoke_session(self, session_id: str | None) -> int:
        if not session_id:
            return 0
        with self._lock:
            matches = [
                connection
                for connection in self._connections.values()
                if connection.session_id == session_id
            ]
        for connection in matches:
            connection.revoke()
        return len(matches)

    def counts_by_session(self) -> dict[str, int]:
        with self._lock:
            counts: dict[str, int] = {}
            for connection in self._connections.values():
                if connection.session_id and not connection.revoked:
                    counts[connection.session_id] = counts.get(connection.session_id, 0) + 1
            return counts

    def clear(self) -> None:
        with self._lock:
            self._connections.clear()


registry = ConnectionRegistry()


def reset_for_tests() -> ConnectionRegistry:
    """Replace the process-wide registry; tests only."""

    global registry
    registry = ConnectionRegistry()
    return registry


__all__ = [
    "Connection",
    "ConnectionRegistry",
    "ROLE_DESKTOP",
    "ROLE_LABELS",
    "ROLE_LOCAL",
    "ROLE_MOBILE",
    "TRANSPORT_WEBSOCKET",
    "registry",
    "reset_for_tests",
]
