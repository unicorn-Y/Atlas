"""Fail-closed Computer Use approval state machine.

Lifecycle of one run/session::

    unrequested --request--> pending --approve--> approved --grant--> approved(grant)
         ^                      |                    |                     |
         |                    deny/expire            |                  revoke
         |                      v                    v                     v
         +-------------------- denied              denied/...            revoked (+latched)

Write actions (click / type / hotkey / drag / scroll / window mutation) are
refused unless the session currently holds an **approved grant**, and every
step of a running action re-checks the session ``generation``.  A revoke bumps
the generation, so an in-flight action aborts at its next step even though the
Python thread running it cannot be killed.  All transitions are written to a
bounded audit log with monotonic sequence numbers.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .audit import AuditLog
from .errors import (
    CUA_CANCELLED,
    CUA_DISABLED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_PENDING,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_WINDOW_SCOPE,
    CuaAbortError,
    CuaPermissionError,
)

VALID_SCOPES = frozenset({"desktop", "window"})
_GRANT_TTL_SECONDS = 1800.0
_REQUEST_TIMEOUT_SECONDS = 300.0


@dataclass(frozen=True)
class Grant:
    """One approved authorization; ``generation`` binds it to the session state."""

    grant_id: str
    session_id: str
    scope: str
    window_id: int | None
    generation: int
    created_at: float
    expires_at: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "run_id": self.session_id,
            "scope": self.scope,
            "window_id": self.window_id,
            "generation": self.generation,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


@dataclass
class PermissionRequest:
    request_id: str
    session_id: str
    reason: str
    scope: str
    window_id: int | None
    status: str = "pending"
    auto_approved: bool = False
    created_at: float = 0.0
    resolved_at: float | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "request_id": self.request_id,
            "run_id": self.session_id,
            "reason": self.reason,
            "scope": self.scope,
            "window_id": self.window_id,
            "status": self.status,
            "created_at": self.created_at,
        }
        if self.auto_approved:
            payload["auto_approved"] = True
        if self.resolved_at is not None:
            payload["resolved_at"] = self.resolved_at
        return payload


@dataclass
class SessionPermission:
    session_id: str
    state: str = "unrequested"
    generation: int = 0
    grant: Grant | None = None
    latched: bool = False
    revoked_at: float | None = None
    denied_at: float | None = None


@dataclass
class PermissionStateMachine:
    """Thread-safe approval state; every refusal carries a stable error code."""

    mode: str = "full_access"
    manual_approval: bool | None = None
    reads_require_grant: bool = True
    grant_ttl: float = _GRANT_TTL_SECONDS
    clock: Callable[[], float] = field(default=time.time)
    audit: AuditLog = field(default_factory=AuditLog)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)
    _sessions: dict[str, SessionPermission] = field(default_factory=dict, init=False, repr=False)
    _requests: dict[str, PermissionRequest] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.mode = self.mode if self.mode in {"full_access", "deny"} else "full_access"
        if self.manual_approval is None:
            self.manual_approval = (
                os.environ.get("ATLAS_COMPUTER_REQUIRE_APPROVAL", "").strip() == "1"
            )

    # -- session lookup -------------------------------------------------
    def session(self, session_id: str) -> SessionPermission:
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                session = SessionPermission(session_id=session_id)
                self._sessions[session_id] = session
            return session

    def generation(self, session_id: str) -> int:
        with self._lock:
            return self.session(session_id).generation

    def is_latched(self, session_id: str) -> bool:
        with self._lock:
            session = self._sessions.get(session_id)
            return bool(session and session.latched)

    def grant_for(self, session_id: str) -> Grant | None:
        with self._lock:
            session = self._sessions.get(session_id)
            return session.grant if session else None

    # -- request / decision --------------------------------------------
    def request(
        self,
        session_id: str,
        *,
        reason: str,
        scope: str,
        window_id: int | None = None,
    ) -> PermissionRequest:
        """Open a pending access request; auto-approve only under open policy."""
        if self.mode != "full_access":
            raise CuaPermissionError(
                CUA_DISABLED,
                f"Computer Use is disabled by permission_mode={self.mode!r}.",
            )
        reason = str(reason).strip()
        scope = str(scope)
        try:
            window_value = int(window_id or 0)
        except (TypeError, ValueError) as exc:
            raise CuaPermissionError(
                CUA_PERMISSION_REQUIRED, "window_id must be a positive integer."
            ) from exc
        if not reason or scope not in VALID_SCOPES:
            raise CuaPermissionError(
                CUA_PERMISSION_REQUIRED, "reason and a valid scope are required."
            )
        if scope == "window" and window_value <= 0:
            raise CuaPermissionError(
                CUA_PERMISSION_REQUIRED, "window scope requires a valid window_id."
            )
        with self._lock:
            session = self.session(session_id)
            if session.latched:
                self.audit.record(
                    "action_rejected",
                    session_id=session_id,
                    code=CUA_PERMISSION_REVOKED,
                    reason="stop_latched",
                )
                raise CuaPermissionError(
                    CUA_PERMISSION_REVOKED, "Computer Use was stopped for this run."
                )
            now = self.clock()
            # A fresh request invalidates the previous grant immediately.
            if session.grant is not None:
                session.generation += 1
            session.grant = None
            session.state = "pending"
            auto = not bool(self.manual_approval)
            request = PermissionRequest(
                request_id=uuid.uuid4().hex,
                session_id=session_id,
                reason=reason,
                scope=scope,
                window_id=window_value or None,
                status="pending",
                auto_approved=auto,
                created_at=now,
            )
            self._requests[request.request_id] = request
            self.audit.record(
                "requested",
                session_id=session_id,
                request_id=request.request_id,
                scope=scope,
                window_id=request.window_id,
                reason=reason,
                auto_approved=auto,
                generation=session.generation,
            )
            if auto:
                self._approve_locked(request, actor="policy")
            return PermissionRequest(**{**request.__dict__})

    def resolve(
        self, request_id: str, approve: bool, *, actor: str = "user"
    ) -> dict[str, Any] | None:
        """Resolve one pending request; grants are issued only by the waiting run."""
        with self._lock:
            request = self._requests.get(request_id)
            if request is None or request.status != "pending":
                return None
            session = self.session(request.session_id)
            request.resolved_at = self.clock()
            if approve:
                self._approve_locked(request, actor=actor)
            else:
                request.status = "denied"
                session.state = "denied"
                session.denied_at = request.resolved_at
                session.generation += 1
                self.audit.record(
                    "denied",
                    session_id=request.session_id,
                    request_id=request.request_id,
                    actor=actor,
                    generation=session.generation,
                )
            return request.as_dict()

    def expire(self, request_id: str, *, actor: str = "timeout") -> dict[str, Any] | None:
        """Expire a pending request without granting anything."""
        with self._lock:
            request = self._requests.get(request_id)
            if request is None or request.status != "pending":
                return None
            request.status = "expired"
            request.resolved_at = self.clock()
            session = self.session(request.session_id)
            session.state = "denied"
            session.generation += 1
            self.audit.record(
                "expired",
                session_id=request.session_id,
                request_id=request.request_id,
                actor=actor,
                generation=session.generation,
            )
            return request.as_dict()

    def request_status(self, request_id: str) -> str | None:
        with self._lock:
            request = self._requests.get(request_id)
            return request.status if request else None

    def _approve_locked(self, request: PermissionRequest, *, actor: str) -> None:
        request.status = "approved"
        request.resolved_at = self.clock()
        session = self.session(request.session_id)
        session.state = "approved"
        session.latched = False
        self.audit.record(
            "approved" if actor != "policy" else "auto_approved",
            session_id=request.session_id,
            request_id=request.request_id,
            actor=actor,
            auto=request.auto_approved,
            generation=session.generation,
        )

    def issue_grant(
        self,
        session_id: str,
        *,
        request_id: str | None = None,
        scope: str | None = None,
        window_id: int | None = None,
    ) -> Grant:
        """Issue the session grant after approval; bumps the generation."""
        with self._lock:
            session = self.session(session_id)
            if session.state != "approved" or session.latched:
                raise CuaPermissionError(
                    CUA_PERMISSION_REQUIRED,
                    "Computer Use requires an approved grant_id for this run.",
                )
            request = self._requests.get(request_id) if request_id else None
            if request is not None:
                if request.session_id != session_id or request.status != "approved":
                    raise CuaPermissionError(
                        CUA_PERMISSION_REQUIRED,
                        "Computer Use access request was not approved for this run.",
                    )
                scope = request.scope
                window_id = request.window_id
            now = self.clock()
            session.generation += 1
            grant = Grant(
                grant_id=uuid.uuid4().hex,
                session_id=session_id,
                scope=scope or "desktop",
                window_id=window_id,
                generation=session.generation,
                created_at=now,
                expires_at=now + self.grant_ttl,
            )
            session.grant = grant
            self.audit.record(
                "grant_issued",
                session_id=session_id,
                request_id=request_id,
                grant_id=grant.grant_id,
                scope=grant.scope,
                window_id=grant.window_id,
                generation=grant.generation,
            )
            return grant

    # -- authorization ---------------------------------------------------
    def check(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        write: bool = True,
        window_id: int | None = None,
    ) -> Grant | None:
        """Validate a grant before an action; raises ``CuaPermissionError``."""
        grant, _generation = self.check_with_generation(
            session_id, grant_id, write=write, window_id=window_id
        )
        return grant

    def check_with_generation(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        write: bool = True,
        window_id: int | None = None,
    ) -> tuple[Grant | None, int]:
        """Validate and snapshot the generation atomically (the abort token)."""
        with self._lock:
            session = self._sessions.get(session_id)
            state = session.state if session else "unrequested"
            generation = session.generation if session else 0
            if session is not None and (session.latched or state == "revoked"):
                self._reject(session, CUA_PERMISSION_REVOKED)
            if self.mode != "full_access":
                self._reject(session, CUA_DISABLED)
            if state == "pending":
                if write or self.reads_require_grant:
                    self._reject(session, CUA_PERMISSION_PENDING)
                return None, generation
            if state == "denied":
                self._reject(session, CUA_PERMISSION_DENIED)
            if state != "approved" or session is None or session.grant is None:
                if write or self.reads_require_grant:
                    self._reject(session, CUA_PERMISSION_REQUIRED)
                return None, generation
            grant = session.grant
            if grant_id and grant_id != grant.grant_id:
                self._reject(session, CUA_PERMISSION_REQUIRED)
            if grant.expires_at <= self.clock():
                session.grant = None
                session.state = "unrequested"
                self.audit.record(
                    "expired",
                    session_id=session_id,
                    grant_id=grant.grant_id,
                    generation=session.generation,
                )
                self._reject(session, CUA_PERMISSION_EXPIRED)
            if grant.scope == "window":
                try:
                    target = int(window_id or 0)
                except (TypeError, ValueError):
                    target = 0
                if target != grant.window_id:
                    self._reject(session, CUA_WINDOW_SCOPE)
            return grant, generation

    def _reject(self, session: SessionPermission | None, code: str) -> None:
        session_id = session.session_id if session else None
        self.audit.record(
            "action_rejected",
            session_id=session_id,
            code=code,
            generation=session.generation if session else 0,
        )
        raise CuaPermissionError(code, _message_for(code))

    def checkpoint(
        self,
        session_id: str,
        generation: int,
        *,
        cancel_event: threading.Event | None = None,
        require_approved: bool = True,
    ) -> None:
        """Called before every input step; revoke/cancel aborts immediately."""
        if cancel_event is not None and cancel_event.is_set():
            raise CuaAbortError(CUA_CANCELLED, "Computer Use action was stopped.")
        with self._lock:
            session = self._sessions.get(session_id)
            changed = session is None or session.generation != generation
            revoked = bool(session and (session.state == "revoked" or session.latched))
            not_approved = bool(
                require_approved and (session is None or session.state != "approved")
            )
            if changed or revoked or not_approved:
                self.audit.record(
                    "action_aborted",
                    session_id=session_id,
                    expected_generation=generation,
                    generation=session.generation if session else 0,
                )
                raise CuaAbortError(CUA_PERMISSION_REVOKED, _message_for(CUA_PERMISSION_REVOKED))

    # -- revocation ------------------------------------------------------
    def revoke(
        self,
        session_id: str,
        *,
        latched: bool = True,
        actor: str = "user",
        reason: str = "",
        stop_pending: bool = True,
    ) -> dict[str, Any]:
        """Revoke immediately, bump generation, and latch further calls if asked."""
        with self._lock:
            session = self.session(session_id)
            session.generation += 1
            session.state = "revoked"
            session.grant = None
            session.latched = latched
            session.revoked_at = self.clock()
            stopped: list[str] = []
            if stop_pending:
                for request in self._requests.values():
                    if request.session_id == session_id and request.status == "pending":
                        request.status = "stopped"
                        request.resolved_at = session.revoked_at
                        stopped.append(request.request_id)
            self.audit.record(
                "revoked",
                session_id=session_id,
                actor=actor,
                reason=reason,
                latched=latched,
                generation=session.generation,
                stopped_requests=stopped,
            )
            return {
                "session_id": session_id,
                "run_id": session_id,
                "revoked": True,
                "latched": latched,
                "generation": session.generation,
                "stopped_requests": stopped,
            }

    # -- inspection ------------------------------------------------------
    def open_requests(self, *, pending_only: bool = True) -> list[dict[str, Any]]:
        with self._lock:
            requests = sorted(self._requests.values(), key=lambda item: item.created_at)
            return [
                request.as_dict()
                for request in requests
                if not pending_only or request.status == "pending"
            ]

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mode": self.mode,
                "manual_approval": bool(self.manual_approval),
                "reads_require_grant": self.reads_require_grant,
                "sessions": {
                    session_id: {
                        "state": session.state,
                        "generation": session.generation,
                        "latched": session.latched,
                        "grant_id": session.grant.grant_id if session.grant else None,
                        "scope": session.grant.scope if session.grant else None,
                        "expires_at": session.grant.expires_at if session.grant else None,
                    }
                    for session_id, session in self._sessions.items()
                },
                "pending_requests": len(
                    [item for item in self._requests.values() if item.status == "pending"]
                ),
            }

    def audit_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        return self.audit.events(limit)


def _message_for(code: str) -> str:
    return {
        CUA_DISABLED: "Computer Use is disabled by policy.",
        CUA_PERMISSION_REQUIRED: "Computer Use requires an approved grant_id for this run.",
        CUA_PERMISSION_PENDING: "Computer Use access is pending approval for this run.",
        CUA_PERMISSION_DENIED: "Computer Use access was denied for this run.",
        CUA_PERMISSION_REVOKED: (
            "Computer Use permission was revoked; stop the action and request access again."
        ),
        CUA_PERMISSION_EXPIRED: "Computer Use grant expired; request access again.",
        CUA_WINDOW_SCOPE: "This Computer Use grant is limited to its approved window.",
    }.get(code, code)


__all__ = [
    "Grant",
    "PermissionRequest",
    "PermissionStateMachine",
    "SessionPermission",
    "VALID_SCOPES",
]
