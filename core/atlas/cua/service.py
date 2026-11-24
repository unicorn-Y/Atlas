"""Unified Computer Use coordinator: permissions + per-session leases + drivers.

This is the service the REST surface and the tool facade converge on.  It owns
three invariants:

1. **Fail-closed writes** -- ``run_guarded`` / ``execute`` validate the session
   grant (and its generation) before a driver step is dispatched.
2. **Session-scoped driver leases** -- a driver is created once per session and
   reused; any exception, cancel, revoke or stop closes it immediately.
3. **Cooperative interruption** -- each step calls ``permit.checkpoint()`` and
   the driver's ``guard``; a revoke bumps the generation so the next checkpoint
   aborts, then ``release_input``/``close`` clear held Ctrl/Shift/Alt/Win and
   mouse buttons.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .audit import AuditLog
from .drivers.base import CuaDriver
from .drivers.fake import FakeCuaDriver
from .drivers.windows import WindowsCuaDriver
from .errors import (
    CUA_ACTION_BUSY,
    CUA_CANCELLED,
    CUA_DRIVER_UNSUPPORTED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_REVOKED,
    CuaAbortError,
    CuaDriverError,
    CuaError,
    CuaPermissionError,
)
from .leases import DriverFactory, DriverLease, LeaseManager
from .permissions import Grant, PermissionStateMachine

Guard = Callable[[], None]
ActionCallable = Callable[[Guard, CuaDriver], Any]
AsyncActionCallable = Callable[[Guard, CuaDriver], Awaitable[Any]]

WRITE_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type_text",
        "hotkey",
        "key",
        "focus_window",
        "window_action",
        "write_clipboard",
    }
)
READ_ACTIONS = frozenset({"screenshot", "window_list", "read_clipboard"})
DRIVER_METHODS = WRITE_ACTIONS | READ_ACTIONS

_BUSY_MESSAGE = (
    "A Computer Use action is already running for this run; "
    "wait for its result before sending another action."
)


@dataclass
class ActionPermit:
    """Authorization snapshot plus the cooperative cancel token for one action."""

    session_id: str
    generation: int
    grant: Grant | None
    write: bool = True
    cancel_event: threading.Event = field(default_factory=threading.Event)
    lease: DriverLease | None = None
    checker: Callable[[ActionPermit], None] | None = field(default=None, repr=False)

    def checkpoint(self) -> None:
        if self.cancel_event.is_set():
            raise CuaAbortError(CUA_CANCELLED, "Computer Use action was stopped.")
        if self.checker is not None:
            self.checker(self)

    def cancel(self) -> None:
        self.cancel_event.set()

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "generation": self.generation,
            "grant_id": self.grant.grant_id if self.grant else None,
            "write": self.write,
            "cancelled": self.cancel_event.is_set(),
            "lease_id": self.lease.lease_id if self.lease else None,
        }


@dataclass
class ActiveAction:
    session_id: str
    action: str
    permit: ActionPermit
    lease: DriverLease
    task: asyncio.Task[Any] | None = None
    started_at: float = field(default_factory=time.monotonic)

    def as_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "action": self.action,
            "generation": self.permit.generation,
            "lease_id": self.lease.lease_id,
            "driver": self.lease.driver_name,
            "started_at": self.started_at,
            "cancelled": self.permit.cancel_event.is_set(),
        }


class CuaService:
    """One process-wide Computer Use service over a driver registry."""

    def __init__(
        self,
        *,
        permission_mode: str = "full_access",
        manual_approval: bool | None = None,
        reads_require_grant: bool = True,
        artifact_dir: Path | None = None,
        driver_factories: dict[str, DriverFactory] | None = None,
        clock: Callable[[], float] = time.time,
        audit_max_events: int = 1024,
        stop_grace_seconds: float = 2.0,
    ) -> None:
        self.permissions = PermissionStateMachine(
            mode=permission_mode,
            manual_approval=manual_approval,
            reads_require_grant=reads_require_grant,
            clock=clock,
            audit=AuditLog(max_events=audit_max_events, clock=clock),
        )
        factories = dict(driver_factories or {})
        if "windows" not in factories:
            factories["windows"] = lambda: WindowsCuaDriver(artifact_dir=artifact_dir)
        if "fake" not in factories:
            factories["fake"] = lambda: FakeCuaDriver(artifact_dir=artifact_dir)
        self.leases = LeaseManager(factories)
        self.artifact_dir = artifact_dir
        self.clock = clock
        self.stop_grace_seconds = stop_grace_seconds
        self._active: dict[str, ActiveAction] = {}
        self._baseline: set[tuple[str, str]] = set()
        self._lock = threading.RLock()
        self._closed = False

    # ------------------------------------------------------------------
    # Permission surface
    # ------------------------------------------------------------------
    def request(
        self,
        session_id: str,
        *,
        reason: str,
        scope: str,
        window_id: int | None = None,
    ):
        return self.permissions.request(
            session_id, reason=reason, scope=scope, window_id=window_id
        )

    async def request_access(
        self,
        session_id: str,
        *,
        reason: str,
        scope: str,
        window_id: int | None = None,
        wait_timeout: float = 300.0,
    ) -> dict[str, Any]:
        """Create a request and wait for the explicit decision (auto under open policy)."""
        request = self.permissions.request(
            session_id, reason=reason, scope=scope, window_id=window_id
        )
        status = request.status
        if status == "pending":
            deadline = time.monotonic() + max(0.0, wait_timeout)
            try:
                while True:
                    status = self.permissions.request_status(request.request_id) or "expired"
                    if status != "pending":
                        break
                    if time.monotonic() >= deadline:
                        self.permissions.expire(request.request_id)
                        status = "expired"
                        break
                    await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                self.permissions.expire(request.request_id, actor="cancelled")
                raise
        if status == "approved":
            grant = self.permissions.issue_grant(
                session_id,
                request_id=request.request_id,
                scope=request.scope,
                window_id=request.window_id,
            )
            payload: dict[str, Any] = {"status": "approved", **grant.as_dict()}
            if request.auto_approved:
                payload["auto_approved"] = True
            return payload
        code = {
            "denied": CUA_PERMISSION_DENIED,
            "expired": CUA_PERMISSION_EXPIRED,
            "stopped": CUA_PERMISSION_REVOKED,
        }.get(status, CUA_PERMISSION_DENIED)
        raise CuaPermissionError(
            code, f"Computer Use access request {request.request_id} {status}."
        )

    def pending_requests(self) -> list[dict[str, Any]]:
        return self.permissions.open_requests(pending_only=True)

    def resolve_request(self, request_id: str, approve: bool) -> dict[str, Any] | None:
        return self.permissions.resolve(request_id, approve)

    def precheck(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        write: bool = True,
        window_id: int | None = None,
    ) -> tuple[Grant | None, int]:
        return self.permissions.check_with_generation(
            session_id, grant_id, write=write, window_id=window_id
        )

    def authorize(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        write: bool = True,
        window_id: int | None = None,
    ) -> ActionPermit:
        grant, generation = self.precheck(
            session_id, grant_id, write=write, window_id=window_id
        )
        permit = ActionPermit(
            session_id=session_id,
            generation=generation,
            grant=grant,
            write=write,
            checker=self._checkpoint_permit,
        )
        return permit

    def _checkpoint_permit(self, permit: ActionPermit) -> None:
        self.permissions.checkpoint(
            permit.session_id,
            permit.generation,
            cancel_event=permit.cancel_event,
            require_approved=permit.write or permit.grant is not None,
        )

    # ------------------------------------------------------------------
    # Lease + action execution
    # ------------------------------------------------------------------
    def _action_lease(self, session_id: str, driver_name: str) -> DriverLease:
        with self._lock:
            lease = self.leases.acquire(session_id, driver_name)
            key = (session_id, driver_name)
            if key not in self._baseline:
                # Keep one reference for the session so a successful action
                # leaves the driver (and its handles) alive for the next step.
                self.leases.acquire(session_id, driver_name)
                self._baseline.add(key)
            return lease

    def _assert_idle(self, session_id: str) -> None:
        with self._lock:
            if session_id in self._active:
                raise CuaDriverError(CUA_ACTION_BUSY, _BUSY_MESSAGE)

    def _release_action_reference(self, lease: DriverLease) -> None:
        if not lease.released:
            lease.release()

    def _abort_lease(self, session_id: str, driver_name: str) -> None:
        self.leases.force_release(session_id, driver_name)
        with self._lock:
            self._baseline.discard((session_id, driver_name))

    def _enter_action(
        self, session_id: str, action: str, permit: ActionPermit, lease: DriverLease
    ) -> ActiveAction:
        with self._lock:
            existing = self._active.get(session_id)
            if existing is not None:
                raise CuaDriverError(CUA_ACTION_BUSY, _BUSY_MESSAGE)
            active = ActiveAction(
                session_id=session_id,
                action=action,
                permit=permit,
                lease=lease,
                task=asyncio.current_task(),
            )
            self._active[session_id] = active
            return active

    def _leave_action(self, active: ActiveAction) -> None:
        with self._lock:
            if self._active.get(active.session_id) is active:
                self._active.pop(active.session_id, None)

    async def run_guarded(
        self,
        session_id: str,
        grant_id: str | None,
        action_fn: ActionCallable,
        *,
        action: str = "action",
        write: bool = True,
        window_id: int | None = None,
        driver_name: str = "windows",
    ) -> Any:
        """Run a synchronous driver action under permission + lease + guard."""
        if self._closed:
            raise CuaError(CUA_CANCELLED, "Computer Use runtime is shutting down.")
        write = write or action in WRITE_ACTIONS
        permit = self.authorize(session_id, grant_id, write=write, window_id=window_id)
        self._assert_idle(session_id)
        lease = self._action_lease(session_id, driver_name)
        if not lease.action_lock.acquire(blocking=False):
            self._release_action_reference(lease)
            raise CuaDriverError(CUA_ACTION_BUSY, _BUSY_MESSAGE)
        active: ActiveAction | None = None
        previous_guard = lease.driver.guard

        def guard() -> None:
            permit.checkpoint()
            if previous_guard is not None:
                previous_guard()

        lease.driver.guard = guard
        failed = True
        try:
            active = self._enter_action(session_id, action, permit, lease)
            result = await asyncio.to_thread(action_fn, guard, lease.driver)
            permit.checkpoint()
            failed = False
            return result
        except asyncio.CancelledError:
            permit.cancel()
            raise
        except CuaAbortError:
            permit.cancel()
            raise
        finally:
            lease.driver.guard = previous_guard
            try:
                lease.driver.release_input()
            except (OSError, RuntimeError, ValueError):
                pass
            if active is not None:
                self._leave_action(active)
            lease.action_lock.release()
            if failed:
                self._abort_lease(session_id, driver_name)
            else:
                self._release_action_reference(lease)

    async def run_guarded_async(
        self,
        session_id: str,
        grant_id: str | None,
        action_fn: AsyncActionCallable,
        *,
        action: str = "action",
        write: bool = True,
        window_id: int | None = None,
        driver_name: str = "windows",
    ) -> Any:
        """Run an awaitable driver action (MCP/SDK transport) under the same fence."""
        if self._closed:
            raise CuaError(CUA_CANCELLED, "Computer Use runtime is shutting down.")
        write = write or action in WRITE_ACTIONS
        permit = self.authorize(session_id, grant_id, write=write, window_id=window_id)
        self._assert_idle(session_id)
        lease = self._action_lease(session_id, driver_name)
        if not lease.action_lock.acquire(blocking=False):
            self._release_action_reference(lease)
            raise CuaDriverError(CUA_ACTION_BUSY, _BUSY_MESSAGE)
        active: ActiveAction | None = None
        previous_guard = lease.driver.guard

        def guard() -> None:
            permit.checkpoint()
            if previous_guard is not None:
                previous_guard()

        lease.driver.guard = guard
        failed = True
        try:
            active = self._enter_action(session_id, action, permit, lease)
            guard()
            result = await action_fn(guard, lease.driver)
            guard()
            failed = False
            return result
        except asyncio.CancelledError:
            permit.cancel()
            raise
        except CuaAbortError:
            permit.cancel()
            raise
        finally:
            lease.driver.guard = previous_guard
            try:
                lease.driver.release_input()
            except (OSError, RuntimeError, ValueError):
                pass
            if active is not None:
                self._leave_action(active)
            lease.action_lock.release()
            if failed:
                self._abort_lease(session_id, driver_name)
            else:
                self._release_action_reference(lease)

    async def execute(
        self,
        session_id: str,
        grant_id: str | None,
        action: str,
        params: dict[str, Any] | None = None,
        *,
        driver_name: str = "windows",
        window_id: int | None = None,
    ) -> Any:
        """Run one named unified driver action (all writes are gated)."""
        if action not in DRIVER_METHODS:
            raise CuaDriverError(
                CUA_DRIVER_UNSUPPORTED, f"Unsupported Computer Use action {action!r}."
            )
        payload = dict(params or {})
        write = action in WRITE_ACTIONS

        def call(guard: Guard, driver: CuaDriver) -> Any:
            guard()
            method = getattr(driver, action, None)
            if method is None:
                raise CuaDriverError(
                    CUA_DRIVER_UNSUPPORTED,
                    f"Driver {driver.name!r} does not implement {action}.",
                )
            result = method(**payload)
            guard()
            return result

        return await self.run_guarded(
            session_id,
            grant_id,
            call,
            action=action,
            write=write,
            window_id=window_id,
            driver_name=driver_name,
        )

    # ------------------------------------------------------------------
    # Stop / kill switch
    # ------------------------------------------------------------------
    async def stop(
        self,
        session_id: str,
        *,
        latched: bool = True,
        reason: str = "stop",
        actor: str = "user",
    ) -> dict[str, Any]:
        """Revoke authorization, interrupt running actions, and close the lease."""
        revoked = self.permissions.revoke(
            session_id, latched=latched, actor=actor, reason=reason
        )
        with self._lock:
            active = self._active.get(session_id)
        interrupted = False
        if active is not None:
            active.permit.cancel()
            try:
                interrupted = bool(await asyncio.to_thread(active.lease.driver.interrupt))
            except (OSError, RuntimeError, ValueError):
                interrupted = False
        current = asyncio.current_task()
        tasks = [
            item.task
            for item in list(self._active.values())
            if item.session_id == session_id
            and item.task is not None
            and item.task is not current
            and not item.task.done()
        ]
        settled = True
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=self.stop_grace_seconds)
            settled = not pending
            for task in pending:
                task.cancel()
        closed = self.leases.force_release(session_id)
        with self._lock:
            for key in [key for key in self._baseline if key[0] == session_id]:
                self._baseline.discard(key)
        return {
            **revoked,
            "stopped": True,
            "inflight_action_cancelled": bool(tasks),
            "inflight_settled": settled,
            "driver_stop_supported": interrupted,
            "leases_closed": closed,
        }

    async def revoke(self, session_id: str, *, reason: str = "revoke") -> dict[str, Any]:
        """Immediate revocation that permits a later re-approval (no latch)."""
        return await self.stop(session_id, latched=False, reason=reason, actor="user")

    def release_session(self, session_id: str) -> int:
        count = self.leases.force_release(session_id)
        with self._lock:
            for key in [key for key in self._baseline if key[0] == session_id]:
                self._baseline.discard(key)
        return count

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            active = list(self._active.values())
            sessions = list(self.permissions.status()["sessions"])
        for item in active:
            item.permit.cancel()
            try:
                await asyncio.to_thread(item.lease.driver.interrupt)
            except (OSError, RuntimeError, ValueError):
                pass
        current = asyncio.current_task()
        tasks = [
            item.task
            for item in active
            if item.task is not None and item.task is not current and not item.task.done()
        ]
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=self.stop_grace_seconds)
            for task in pending:
                task.cancel()
        for session_id in sessions:
            self.permissions.revoke(
                session_id, latched=True, actor="shutdown", reason="service_close"
            )
        self.leases.close_all()

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        with self._lock:
            active = [item.as_dict() for item in self._active.values()]
            baseline = sorted(self._baseline)
        return {
            "mode": self.permissions.mode,
            "manual_approval": bool(self.permissions.manual_approval),
            "drivers": self.leases.drivers(),
            "leases": self.leases.active(),
            "session_leases": [list(key) for key in baseline],
            "active_actions": active,
            "permissions": self.permissions.status(),
            "audit": self.permissions.audit_events(limit=25),
            "closed": self._closed,
        }

    def audit_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        return self.permissions.audit_events(limit)


__all__ = [
    "ActionPermit",
    "ActiveAction",
    "CuaService",
    "DRIVER_METHODS",
    "READ_ACTIONS",
    "WRITE_ACTIONS",
]
