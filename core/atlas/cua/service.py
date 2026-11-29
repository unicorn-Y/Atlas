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
from .broker import BrokerPeer, HelperBroker
from .drivers import sdk_manifest
from .drivers.base import CuaDriver
from .drivers.fake import FakeCuaDriver
from .drivers.sdk_manifest import SdkManifest
from .drivers.windows import WindowsCuaDriver
from .errors import (
    CUA_ACTION_BUSY,
    CUA_BROKER_UNAVAILABLE,
    CUA_CANCELLED,
    CUA_DRIVER_UNSUPPORTED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_REVOKED,
    CuaAbortError,
    CuaDriverError,
    CuaError,
    CuaPermissionError,
)
from .helper_lifecycle import DEFAULT_HELPER_ID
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
        "open_application",
    }
)
READ_ACTIONS = frozenset(
    {
        "screenshot",
        "window_list",
        "read_clipboard",
        "ax_tree",
        "locate_element",
    }
)
DRIVER_METHODS = WRITE_ACTIONS | READ_ACTIONS

#: Drivers whose transport is asynchronous (MCP/SDK). ``execute`` dispatches
#: these through ``run_guarded_async`` + ``asyncio.to_thread`` so the SDK's
#: blocking bridge never stalls the event loop; synchronous drivers keep the
#: historical ``run_guarded`` path.
ASYNC_DRIVERS = frozenset({"cua_sdk"})

_BUSY_MESSAGE = (
    "A Computer Use action is already running for this run; "
    "wait for its result before sending another action."
)


def _sdk_factory(artifact_dir: Path | None) -> DriverFactory:
    """Lazy ``cua_sdk`` factory: constructing it imports no native package."""

    def factory() -> CuaDriver:
        from .drivers.cua_driver_sdk import CuaDriverSdk

        return CuaDriverSdk(artifact_dir=artifact_dir)

    return factory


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
        async_drivers: set[str] | None = None,
        helper_broker: HelperBroker | None = None,
        helper_id: str = DEFAULT_HELPER_ID,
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
        if "cua_sdk" not in factories:
            factories["cua_sdk"] = _sdk_factory(artifact_dir)
        self.leases = LeaseManager(factories)
        self.artifact_dir = artifact_dir
        self.clock = clock
        self.stop_grace_seconds = stop_grace_seconds
        self.async_drivers = set(ASYNC_DRIVERS)
        if async_drivers:
            self.async_drivers.update(async_drivers)
        self._active: dict[str, ActiveAction] = {}
        self._baseline: set[tuple[str, str]] = set()
        self._lock = threading.RLock()
        self._manifests: dict[str, dict[str, Any]] = {}
        self._manifest_lock = threading.RLock()
        self._closed = False
        self.helper_broker = helper_broker
        self.helper_id = str(helper_id or DEFAULT_HELPER_ID)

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
    # Helper broker authentication
    # ------------------------------------------------------------------
    def attach_helper_broker(self, broker: HelperBroker | None) -> None:
        """Install/replace the broker used for sidecar helper routing."""
        self.helper_broker = broker

    def register_helper_driver(
        self,
        factory: DriverFactory,
        *,
        verified: bool,
        healthy: bool,
        helper_id: str | None = None,
    ) -> dict[str, Any]:
        """Register a helper driver only for a verified, healthy helper.

        This is the injectable seam for a signed helper (and for tests): the
        service never exposes a ``helper`` driver name until the caller supplies
        lifecycle evidence.  Without registration ``run_helper_guarded`` fails
        closed with ``CUA_DRIVER_UNAVAILABLE`` after token/grant checks.
        """
        if not verified or not healthy:
            raise CuaError(
                CUA_DRIVER_UNAVAILABLE,
                "A helper driver can only be registered for a verified, healthy helper.",
                details={"verified": bool(verified), "healthy": bool(healthy)},
            )
        self.leases.register("helper", factory)
        if helper_id:
            self.helper_id = str(helper_id)
        return {
            "driver": "helper",
            "registered": True,
            "verified": True,
            "healthy": True,
            "helper_id": self.helper_id,
        }

    def authorize_helper_route(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        token: str,
        peer: BrokerPeer | dict[str, Any] | None,
        write: bool = True,
        window_id: int | None = None,
        scope: str = "helper",
        consume: bool = True,
    ) -> ActionPermit:
        """Authorize a helper route: permission grant + one-time broker token.

        Both gates are mandatory and fail closed:

        * the existing permission state machine decides whether this session
          may perform the action at all (generation-fenced);
        * the broker token binds the helper id, launcher identity/pid, scope and
          session, and is consumed exactly once.  Missing peer/launcher proof
          is refused before a permit is returned.

        The returned permit is checkpointed immediately so a revoke that raced
        this call aborts it before dispatch.
        """
        broker = self.helper_broker
        if broker is None:
            raise CuaPermissionError(
                CUA_BROKER_UNAVAILABLE,
                "No CUA helper broker is configured; helper routing is unavailable.",
            )
        permit = self.authorize(
            session_id, grant_id, write=write, window_id=window_id
        )
        broker.verify(
            token,
            helper_id=self.helper_id,
            peer=peer,
            session_id=session_id,
            scope=scope,
            generation=permit.generation,
            consume=consume,
        )
        permit.checkpoint()
        return permit

    def mint_helper_token(
        self,
        session_id: str,
        grant_id: str | None,
        *,
        launcher_pid: int,
        launcher_identity: str,
        helper_id: str | None = None,
        write: bool = True,
        window_id: int | None = None,
        scope: str = "helper",
        ttl_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Mint a one-time route token bound to the current grant generation.

        The permission state machine is checked *before* minting, so an
        unapproved or revoked session never receives a token.  The token also
        carries ``permit.generation``; a later revoke bumps the generation and
        both gates reject it.
        """
        broker = self.helper_broker
        if broker is None:
            raise CuaPermissionError(
                CUA_BROKER_UNAVAILABLE,
                "No CUA helper broker is configured; helper routing is unavailable.",
            )
        permit = self.authorize(
            session_id, grant_id, write=write, window_id=window_id
        )
        token = broker.mint(
            helper_id=str(helper_id or self.helper_id),
            launcher_pid=launcher_pid,
            launcher_identity=launcher_identity,
            session_id=session_id,
            scope=scope,
            generation=permit.generation,
            ttl_seconds=ttl_seconds,
        )
        return {
            **token.as_dict(include_token=True),
            "grant_id": permit.grant.grant_id if permit.grant else None,
            "write": permit.write,
        }

    def verify_helper_token(
        self,
        token: str,
        *,
        peer: BrokerPeer | dict[str, Any] | None,
        session_id: str | None = None,
        consume: bool = False,
    ) -> Any:
        """Verify a token without granting permission (diagnostics only)."""
        broker = self.helper_broker
        if broker is None:
            raise CuaError(
                CUA_BROKER_UNAVAILABLE,
                "No CUA helper broker is configured.",
            )
        return broker.verify(
            token,
            helper_id=self.helper_id,
            peer=peer,
            session_id=session_id,
            scope="helper",
            consume=consume,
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

    def _release_busy_lease(self, lease: DriverLease) -> None:
        """A conflicting action never ran, but still clear any held input state."""
        try:
            lease.driver.release_input()
        except (OSError, RuntimeError, ValueError, CuaError):
            pass
        self._release_action_reference(lease)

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
            self._release_busy_lease(lease)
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
            except (OSError, RuntimeError, ValueError, CuaError):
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
            self._release_busy_lease(lease)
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
            except (OSError, RuntimeError, ValueError, CuaError):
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

        if driver_name in self.async_drivers:
            def _method(driver: CuaDriver, guard: Guard) -> Any:
                guard()
                method = getattr(driver, action, None)
                if method is None:
                    raise CuaDriverError(
                        CUA_DRIVER_UNSUPPORTED,
                        f"Driver {driver.name!r} does not implement {action}.",
                    )
                return method(**payload)

            async def call_async(guard: Guard, driver: CuaDriver) -> Any:
                # The SDK bridge is synchronous; run it off the event loop so a
                # slow MCP call never blocks other sessions.
                result = await asyncio.to_thread(_method, driver, guard)
                guard()
                return result

            return await self.run_guarded_async(
                session_id,
                grant_id,
                call_async,
                action=action,
                write=write,
                window_id=window_id,
                driver_name=driver_name,
            )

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

    async def run_helper_guarded(
        self,
        session_id: str,
        grant_id: str | None,
        action_fn: ActionCallable,
        *,
        token: str,
        peer: BrokerPeer | dict[str, Any] | None,
        action: str = "helper_action",
        write: bool = True,
        window_id: int | None = None,
        driver_name: str = "helper",
        consume: bool = True,
    ) -> Any:
        """Run one broker-routed helper action under grant + token + lease.

        The token is verified and consumed before the driver lease is acquired;
        no helper driver is registered until an officially signed helper is
        installed, so this currently fails closed with
        ``CUA_DRIVER_UNAVAILABLE`` after the authentication checks.
        """
        if self._closed:
            raise CuaError(CUA_CANCELLED, "Computer Use runtime is shutting down.")
        write = write or action in WRITE_ACTIONS
        permit = self.authorize_helper_route(
            session_id,
            grant_id,
            token=token,
            peer=peer,
            write=write,
            window_id=window_id,
            consume=consume,
        )
        self._assert_idle(session_id)
        lease = self._action_lease(session_id, driver_name)
        if not lease.action_lock.acquire(blocking=False):
            self._release_busy_lease(lease)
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
            except (OSError, RuntimeError, ValueError, CuaError):
                pass
            if active is not None:
                self._leave_action(active)
            lease.action_lock.release()
            if failed:
                self._abort_lease(session_id, driver_name)
            else:
                self._release_action_reference(lease)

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
        broker_revoked = (
            self.helper_broker.revoke_session(session_id)
            if self.helper_broker is not None
            else 0
        )
        return {
            **revoked,
            "stopped": True,
            "inflight_action_cancelled": bool(tasks),
            "inflight_settled": settled,
            "driver_stop_supported": interrupted,
            "leases_closed": closed,
            "broker_tokens_revoked": broker_revoked,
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
    # Driver capability manifests
    # ------------------------------------------------------------------
    def driver_manifest(
        self,
        name: str,
        *,
        refresh: bool = False,
        probe_native: bool = False,
    ) -> dict[str, Any]:
        """Capability manifest for one registered driver (structured, never raises).

        ``probe_native`` asks the SDK adapter to create its in-process runtime
        and read ``is_available``/``metadata``/``list_tools_json``; the default
        probe stays cheap (platform + package import) so ``status()`` remains
        side-effect free.
        """
        with self._manifest_lock:
            cached = self._manifests.get(name)
        if cached is not None and not refresh and not probe_native:
            return dict(cached)
        manifest = self._probe_manifest(name, probe_native=probe_native)
        try:
            payload = manifest.as_dict()
        except Exception as exc:  # noqa: BLE001 - defensive: never leak a probe
            payload = SdkManifest.unavailable(
                name,
                f"driver manifest serialisation failed: {exc.__class__.__name__}: {exc}",
            ).as_dict()
        with self._manifest_lock:
            self._manifests[name] = payload
        return dict(payload)

    def driver_manifests(
        self,
        *,
        refresh: bool = False,
        probe_native: bool = False,
    ) -> dict[str, dict[str, Any]]:
        return {
            name: self.driver_manifest(
                name, refresh=refresh, probe_native=probe_native
            )
            for name in self.leases.drivers()
        }

    def _probe_manifest(self, name: str, *, probe_native: bool) -> SdkManifest:
        platform = sdk_manifest.current_platform()
        try:
            if name == "cua_sdk":
                factory = self.leases.factory(name)
                if factory is not None:
                    try:
                        driver = factory()
                    except Exception as exc:  # noqa: BLE001 - driver factories are third-party
                        return SdkManifest.unavailable(
                            name,
                            f"cua_sdk driver failed to start: {exc.__class__.__name__}: {exc}",
                            platform=platform,
                        )
                    probe = getattr(driver, "manifest", None)
                    if callable(probe):
                        result = probe(probe_native=probe_native)
                        if isinstance(result, SdkManifest):
                            return result
                        if isinstance(result, dict):
                            return SdkManifest.from_mapping(result, driver=name)
                from .drivers.cua_driver_sdk import CuaDriverSdk

                return CuaDriverSdk.probe(probe_native=probe_native)
            if name not in self.leases.drivers():
                return SdkManifest.unavailable(
                    name,
                    f"Computer Use driver {name!r} is not registered.",
                    platform=platform,
                )
            native_windows_only = name == "windows"
            available = not native_windows_only or platform == "win32"
            return SdkManifest(
                driver=name,
                available=available,
                platform=platform,
                detail=(
                    "registered driver does not publish a capability manifest"
                    + ("" if available else "; this driver requires the win32 platform")
                ),
                metadata={"manifest": False, "requires_windows": native_windows_only},
            )
        except Exception as exc:  # noqa: BLE001 - probe must never leak
            return SdkManifest.unavailable(
                name,
                f"driver manifest probe failed: {exc.__class__.__name__}: {exc}",
                platform=platform,
            )

    # ------------------------------------------------------------------
    # Inspection
    # ------------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        manifests = self.driver_manifests()
        with self._lock:
            active = [item.as_dict() for item in self._active.values()]
            baseline = sorted(self._baseline)
        from .capabilities import cua_capabilities

        return {
            "mode": self.permissions.mode,
            "manual_approval": bool(self.permissions.manual_approval),
            "drivers": self.leases.drivers(),
            "driver_manifests": manifests,
            "leases": self.leases.active(),
            "session_leases": [list(key) for key in baseline],
            "active_actions": active,
            "permissions": self.permissions.status(),
            "audit": self.permissions.audit_events(limit=25),
            "helper_broker": (
                self.helper_broker.status()
                if self.helper_broker is not None
                else {"enabled": False, "available": False}
            ),
            "capabilities": cua_capabilities(service=self),
            "closed": self._closed,
        }

    def audit_events(self, limit: int | None = None) -> list[dict[str, Any]]:
        return self.permissions.audit_events(limit)


__all__ = [
    "ASYNC_DRIVERS",
    "ActionPermit",
    "ActiveAction",
    "CuaService",
    "DRIVER_METHODS",
    "READ_ACTIONS",
    "WRITE_ACTIONS",
]
