"""Shared host attachment leases for remote clients.

A mobile client does not own the global backend process the way the desktop
does: it attaches to one *host* (local or a remote workspace) at a specific
session generation and receives only the services that host exposes to its
client mode. This registry is the bounded Atlas analogue of the attachment
registry: it records which scope a client is mounted on, the generation it may
use, and the capabilities granted to it. Transport itself remains the existing
HTTP/WS surface; this module never invents a relay path.
"""
from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from atlas.remote import delivery
from atlas.remote.workspace import (
    RemoteWorkspaceScope,
    WorkspaceScopeError,
    workspace_scope,
)

HOST_KINDS = frozenset({"local", "ssh", "wsl", "docker", "server"})
MAX_LEASES_PER_SESSION = 16
DEFAULT_TTL_SECONDS = 60 * 60
MAX_TTL_SECONDS = 24 * 60 * 60


class AttachmentError(ValueError):
    """The lease request is invalid."""


@dataclass(slots=True)
class AttachmentLease:
    attachment_id: str
    session_id: str | None
    client_mode: str
    host_kind: str
    scope: RemoteWorkspaceScope
    capabilities: tuple[str, ...]
    created_at: float
    last_seen: float
    expires_at: float
    host_id: str | None = None
    host_generation: int = 0

    def public(self) -> dict[str, Any]:
        scope = self.scope.as_dict()
        return {
            "attachmentId": self.attachment_id,
            "sessionId": self.session_id,
            "clientMode": self.client_mode,
            "hostKind": self.host_kind,
            "hostId": self.host_id,
            "hostGeneration": self.host_generation,
            "workspaceIdentity": scope["workspaceIdentity"],
            "workspaceKey": scope["workspaceKey"],
            "workspaceKeyHash": self.scope.workspace_key,
            "workspacePath": self.scope.workspace,
            "remoteSessionId": scope["remoteSessionId"],
            "generation": scope["generation"],
            "scopeKey": scope["scopeKey"],
            "capabilities": list(self.capabilities),
            "createdAt": self.created_at,
            "lastSeen": self.last_seen,
            "expiresAt": self.expires_at,
        }

    def expired(self, now: float) -> bool:
        return now >= self.expires_at


class AttachmentRegistry:
    """Process-local lease registry keyed by ``attachmentId``."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._leases: dict[str, AttachmentLease] = {}
        # One selected lease per consumer key (session id or "owner"). The
        # selection is what a remote page is mounted on when several workspaces
        # are open; it is deliberately not persisted across processes.
        self._selected: dict[str, str] = {}

    def create(
        self,
        *,
        session_id: str | None,
        workspace: str,
        client_mode: Any = delivery.MOBILE_REPLAYABLE,
        host_kind: str | None = None,
        remote_session_id: str | None = None,
        generation: Any = 0,
        capabilities: Any = None,
        ttl_seconds: Any = DEFAULT_TTL_SECONDS,
        host_id: str | None = None,
        host_generation: Any = None,
    ) -> AttachmentLease:
        mode = delivery.normalize_client_mode(client_mode)
        remote_session = remote_session_id
        if remote_session is None and session_id and str(workspace).startswith(
            ("ssh://", "wsl://", "docker://", "server://")
        ):
            remote_session = session_id
        try:
            scope = workspace_scope(
                workspace,
                remote_session_id=remote_session,
                generation=generation,
            )
        except WorkspaceScopeError as exc:
            raise AttachmentError(str(exc)) from exc
        kind = str(host_kind or scope.host_type).strip().lower()
        if kind not in HOST_KINDS:
            raise AttachmentError(f"未知的 host_kind：{host_kind}")
        if kind != scope.host_type:
            raise AttachmentError("host_kind 与工作区协议不一致")
        host_identifier = str(host_id or "").strip() or None
        host_generation_value = 0
        if host_generation not in (None, ""):
            if isinstance(host_generation, bool):
                raise AttachmentError("host_generation 必须是非负整数")
            try:
                host_generation_value = int(host_generation)
            except (TypeError, ValueError) as exc:
                raise AttachmentError("host_generation 必须是非负整数") from exc
            if host_generation_value < 0:
                raise AttachmentError("host_generation 必须是非负整数")
        if host_identifier:
            # A lease mounted on a local host is pinned to that host's live
            # generation: a stale renderer cannot keep driving a reconnected
            # host with a lease minted for the previous process.
            from atlas.remote import local_host as _local_host

            host = _local_host.registry.get(host_identifier)
            if host is not None:
                if not host.online:
                    raise AttachmentError("目标本机 host 已离线")
                if host_generation_value and host_generation_value != host.generation:
                    raise AttachmentError("附件租约的 host 代数已过期")
                host_generation_value = host.generation
        try:
            ttl = int(ttl_seconds)
        except (TypeError, ValueError) as exc:
            raise AttachmentError("ttl_seconds 必须是整数") from exc
        if not 60 <= ttl <= MAX_TTL_SECONDS:
            raise AttachmentError("附件租约有效期必须在 1 分钟到 24 小时之间")
        try:
            granted = delivery.validate_capabilities(mode, capabilities)
        except delivery.DeliveryProfileError as exc:
            raise AttachmentError(str(exc)) from exc
        now = self.clock()
        lease = AttachmentLease(
            attachment_id=f"att_{secrets.token_hex(12)}",
            session_id=session_id,
            client_mode=mode,
            host_kind=kind,
            scope=scope,
            capabilities=granted,
            created_at=now,
            last_seen=now,
            expires_at=now + ttl,
            host_id=host_identifier,
            host_generation=host_generation_value,
        )
        with self._lock:
            self._prune_locked(now)
            session_leases = [
                item for item in self._leases.values() if item.session_id == session_id
            ]
            if len(session_leases) >= MAX_LEASES_PER_SESSION:
                oldest = min(session_leases, key=lambda item: (item.last_seen, item.attachment_id))
                self._leases.pop(oldest.attachment_id, None)
            self._leases[lease.attachment_id] = lease
        return lease

    def get(self, attachment_id: str) -> AttachmentLease | None:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            return self._leases.get(str(attachment_id))

    def list(self, session_id: str | None = None) -> list[dict[str, Any]]:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            rows = [
                lease
                for lease in self._leases.values()
                if session_id is None or lease.session_id == session_id
            ]
        rows.sort(key=lambda item: (item.created_at, item.attachment_id))
        return [row.public() for row in rows]

    def touch(self, attachment_id: str) -> bool:
        lease = self.get(attachment_id)
        if lease is None:
            return False
        lease.last_seen = self.clock()
        return True

    def bind_host(
        self,
        attachment_id: str,
        host_id: str,
        *,
        generation: Any = 0,
    ) -> AttachmentLease | None:
        """Re-mount one lease on a local host at a checked generation."""

        lease = self.get(attachment_id)
        if lease is None:
            return None
        identifier = str(host_id or "").strip()
        if not identifier:
            raise AttachmentError("host_id 不能为空")
        try:
            wanted = int(generation or 0)
        except (TypeError, ValueError) as exc:
            raise AttachmentError("generation 必须是非负整数") from exc
        from atlas.remote import local_host as _local_host

        host = _local_host.registry.get(identifier)
        if host is None:
            raise AttachmentError("目标本机 host 不存在")
        if not host.online:
            raise AttachmentError("目标本机 host 已离线")
        if wanted and wanted != host.generation:
            raise AttachmentError("附件租约的 host 代数已过期")
        with self._lock:
            lease.host_id = host.host_id
            lease.host_generation = host.generation
            lease.last_seen = self.clock()
        return lease

    def select(
        self, attachment_id: str, *, session_id: str | None = None,
    ) -> AttachmentLease | None:
        """Mark one lease as the caller's selected host attachment."""

        lease = self.get(attachment_id)
        if lease is None:
            return None
        if session_id is not None and lease.session_id not in (None, session_id):
            return None
        key = str(session_id or lease.session_id or "") or "owner"
        with self._lock:
            self._selected[key] = lease.attachment_id
        return lease

    def selected(self, session_id: str | None = None) -> str | None:
        key = str(session_id or "") or "owner"
        with self._lock:
            attachment_id = self._selected.get(key)
            if attachment_id is None:
                return None
            lease = self.get(attachment_id)
            if lease is None:
                self._selected.pop(key, None)
                return None
            return attachment_id

    def revoke(self, attachment_id: str) -> bool:
        with self._lock:
            removed = self._leases.pop(str(attachment_id), None) is not None
            if removed:
                for key, value in list(self._selected.items()):
                    if value == str(attachment_id):
                        self._selected.pop(key, None)
            return removed

    def revoke_session(self, session_id: str | None) -> int:
        if not session_id:
            return 0
        with self._lock:
            matches = [
                key for key, lease in self._leases.items()
                if lease.session_id == session_id
            ]
            for key in matches:
                self._leases.pop(key, None)
            self._selected.pop(str(session_id), None)
            return len(matches)

    def _prune_locked(self, now: float) -> None:
        for key, lease in list(self._leases.items()):
            if lease.expired(now):
                self._leases.pop(key, None)
                for consumer, value in list(self._selected.items()):
                    if value == key:
                        self._selected.pop(consumer, None)

    def clear(self) -> None:
        with self._lock:
            self._leases.clear()
            self._selected.clear()


registry = AttachmentRegistry()


def reset_for_tests() -> AttachmentRegistry:
    global registry
    registry = AttachmentRegistry()
    return registry


__all__ = [
    "AttachmentError",
    "AttachmentLease",
    "AttachmentRegistry",
    "DEFAULT_TTL_SECONDS",
    "HOST_KINDS",
    "MAX_LEASES_PER_SESSION",
    "MAX_TTL_SECONDS",
    "registry",
    "reset_for_tests",
]

