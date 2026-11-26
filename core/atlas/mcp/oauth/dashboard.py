"""Dashboard-mediated MCP OAuth flows.

The desktop dashboard already owns an authenticated browser session, so the
authorization callback can be delivered through the UI instead of a loopback
listener. This registry tracks one pending attempt per server, validates the
``state`` value exactly once, and keeps authorization codes out of logs.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from atlas.mcp.oauth.pkce import validate_authorization_url

__all__ = ["DashboardFlowError", "DashboardOAuthFlow"]

#: Mirrors ``atlas.mcp.oauth.sdk_bridge.safe_server_name`` without importing
#: the MCP SDK (this module stays importable in lightweight contexts).
_SAFE_SERVER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class DashboardFlowError(RuntimeError):
    """A dashboard OAuth flow is unknown, expired, spent, or state-mismatched."""


@dataclass
class _PendingFlow:
    flow_id: str
    server_name: str
    authorization_url: str
    state: str = field(repr=False)
    expires_at: float
    created_at: float


def _safe_name(server_name: str) -> str:
    name = str(server_name or "")
    if not _SAFE_SERVER_NAME.fullmatch(name) or name in {".", ".."}:
        raise DashboardFlowError(
            "MCP OAuth server_name must be a simple identifier "
            "(letters, digits, dot, underscore, hyphen; no path separators)"
        )
    return name


def _now_value(now: float | Callable[[], float] | None, fallback: Callable[[], float]) -> float:
    if now is None:
        return float(fallback())
    if callable(now):
        return float(now())
    return float(now)


class DashboardOAuthFlow:
    """Thread-safe registry of dashboard-issued authorization attempts."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._flows: dict[str, _PendingFlow] = {}

    def start(
        self,
        *,
        server_name: str,
        authorization_url: str,
        state: str,
        ttl: float = 300.0,
        now: float | Callable[[], float] = time.time,
    ) -> dict[str, Any]:
        """Register one pending authorization and return its dashboard handle."""
        name = _safe_name(server_name)
        validate_authorization_url(authorization_url)
        if not isinstance(state, str) or not state:
            raise DashboardFlowError("dashboard OAuth flow requires a state value")
        ttl_value = float(ttl)
        if ttl_value <= 0:
            raise DashboardFlowError("dashboard OAuth flow ttl must be positive")
        current = _now_value(now, self._clock)
        flow_id = secrets.token_urlsafe(18)
        pending = _PendingFlow(
            flow_id=flow_id,
            server_name=name,
            authorization_url=authorization_url,
            state=state,
            expires_at=current + ttl_value,
            created_at=current,
        )
        with self._lock:
            # One live attempt per server: a re-minted URL supersedes the old one
            # so a stale dashboard tab cannot complete an abandoned flow.
            for existing_id, existing in list(self._flows.items()):
                if existing.server_name == name:
                    del self._flows[existing_id]
            self._flows[flow_id] = pending
        return {
            "flow_id": flow_id,
            "authorization_url": authorization_url,
            "expires_at": pending.expires_at,
        }

    def pending(self, server_name: str) -> dict[str, Any] | None:
        """The live attempt for ``server_name``, if any (expired entries drop)."""
        name = _safe_name(server_name)
        current = float(self._clock())
        with self._lock:
            for flow_id, flow in list(self._flows.items()):
                if flow.server_name != name:
                    continue
                if current >= flow.expires_at:
                    del self._flows[flow_id]
                    return None
                return {
                    "flow_id": flow.flow_id,
                    "server_name": flow.server_name,
                    "authorization_url": flow.authorization_url,
                    "expires_at": flow.expires_at,
                }
        return None

    def complete(self, flow_id: str, *, code: str, state: str) -> dict[str, Any]:
        """Consume a flow exactly once and return the authorization code.

        A mismatched state leaves the attempt pending (an attacker must not be
        able to cancel a legitimate authorization by guessing); a correct
        completion removes it before returning so it cannot be replayed.
        """
        if not isinstance(flow_id, str) or not flow_id:
            raise DashboardFlowError("dashboard OAuth flow id is empty")
        with self._lock:
            flow = self._flows.get(flow_id)
            if flow is None:
                raise DashboardFlowError("unknown or already-used dashboard OAuth flow")
            if float(self._clock()) >= flow.expires_at:
                del self._flows[flow_id]
                raise DashboardFlowError("dashboard OAuth flow expired")
            if not isinstance(state, str) or not secrets.compare_digest(flow.state, state):
                raise DashboardFlowError("dashboard OAuth callback state mismatch")
            if not isinstance(code, str) or not code:
                raise DashboardFlowError("dashboard OAuth callback did not include a code")
            del self._flows[flow_id]
            return {
                "flow_id": flow.flow_id,
                "server_name": flow.server_name,
                "code": code,
                "state": state,
            }

    def cancel(self, flow_id: str, *, reason: str = "") -> bool:
        """Drop an attempt; the return value says whether one existed."""
        if not isinstance(flow_id, str) or not flow_id:
            return False
        with self._lock:
            removed = self._flows.pop(flow_id, None)
        return removed is not None

    def expire(self, now: float | Callable[[], float] | None = None) -> list[str]:
        """Drop every expired attempt and return their flow ids."""
        current = _now_value(now, self._clock)
        expired: list[str] = []
        with self._lock:
            for flow_id, flow in list(self._flows.items()):
                if current >= flow.expires_at:
                    del self._flows[flow_id]
                    expired.append(flow_id)
        return expired
