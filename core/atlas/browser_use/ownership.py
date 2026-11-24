"""Session-owned browser resources (the DSH ``SessionResources`` contract).

Every browser handle belongs to one exact :class:`BrowserOwner`
(``session_id`` + ``run_id``).  A handle is acquired lazily, used through
``run()`` which serializes operations for that owner, and released exactly once
when the owner ends, the run is released, the session is cancelled, or the
resource stays idle past the configured timeout.

Ownership is never transferred: the ownership table is keyed by the full owner,
``available()`` refuses a disposing table, and ``close()`` is idempotent.  A
failed close keeps the entry (and therefore its exclusive reservation), so a
retry cannot silently leak the old browser behind a new one.

This is the Python port of
``dsh-master/packages/experimental/browser-use-runtime/src/index.ts``:
``OwnedSessionResource`` -> ``OpenedResource``, ``get`` -> ``acquire``,
``run`` -> ``run``, ``dispose`` -> ``dispose``, ``closeEntry`` -> ``_close_entry``.
Idle reclamation (``reap_idle``) is the Atlas addition required by PACK-32.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from atlas.browser_use.errors import BrowserSessionError

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class BrowserOwner:
    """Exact live owner of one browser resource.

    ``session_id`` is the Atlas session and ``run_id`` the run that acquired
    it.  ``task_id`` is the extension/driver task namespace (defaults to the
    session id); it is carried on every driver call but never used as an
    ownership key, so a resumed run cannot adopt a previous run's browser.
    """

    session_id: str
    run_id: str = ""
    task_id: str = ""

    def __post_init__(self) -> None:
        for name in ("session_id", "run_id", "task_id"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise BrowserSessionError(
                    f"browser owner {name} must be a string",
                    "BROWSER_OWNER_NOT_LIVE",
                )
        if not self.session_id.strip():
            raise BrowserSessionError(
                "browser owner requires a non-empty session_id",
                "BROWSER_OWNER_NOT_LIVE",
            )

    @property
    def key(self) -> tuple[str, str]:
        """Ownership key: the exact session/run pair."""
        return (self.session_id, self.run_id)

    @property
    def effective_task_id(self) -> str:
        return self.task_id or self.session_id

    def as_dict(self) -> dict[str, str]:
        return {
            "session_id": self.session_id,
            "run_id": self.run_id,
            "task_id": self.effective_task_id,
        }


@dataclass(slots=True)
class _Entry(Generic[T]):
    owner: BrowserOwner
    last_used: float
    ready: asyncio.Task[T] | None = None
    ready_loop: asyncio.AbstractEventLoop | None = None
    resource: T | None = None
    lock: asyncio.Lock | None = None
    lock_loop: asyncio.AbstractEventLoop | None = None
    in_flight: int = 0
    closing: asyncio.Task[None] | None = None
    close_error: BaseException | None = None
    idle_reason: str = field(default="")


async def _close_value(value: Any) -> None:
    """Close a resource exposing ``aclose()`` or ``close()`` (sync or async)."""
    closer = getattr(value, "aclose", None)
    if callable(closer):
        result = closer()
    else:
        closer = getattr(value, "close", None)
        if not callable(closer):
            raise TypeError(f"browser resource {type(value).__name__} has no close method")
        result = closer()
    if asyncio.isfuture(result) or asyncio.iscoroutine(result):
        await result


class SessionResources(Generic[T]):
    """Lazily acquire one resource per owner and reclaim it deterministically."""

    def __init__(
        self,
        open: Callable[[BrowserOwner], Awaitable[T]],
        *,
        label: str = "browser",
        exclusive: bool = False,
        idle_timeout: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        cleanup_timeout: float = 5.0,
    ) -> None:
        self._open = open
        self.label = label
        self.exclusive = exclusive
        self.idle_timeout = idle_timeout
        self._clock = clock
        self.cleanup_timeout = cleanup_timeout
        self._entries: dict[tuple[str, str], _Entry[T]] = {}
        self._lock = threading.RLock()
        self._disposing = False
        self._disposal_task: asyncio.Task[None] | None = None
        self._disposal_done = False

    # -- introspection -----------------------------------------------------
    @property
    def disposed(self) -> bool:
        with self._lock:
            return self._disposal_done

    def owners(self) -> list[BrowserOwner]:
        with self._lock:
            return [entry.owner for entry in self._entries.values()]

    def resource_for(self, owner: BrowserOwner) -> T | None:
        with self._lock:
            entry = self._entries.get(owner.key)
            return entry.resource if entry is not None else None

    def available(self, owner: BrowserOwner) -> bool:
        """Whether this owner could acquire (or already owns) a resource."""
        with self._lock:
            if self._disposing or self._disposal_done:
                return False
            entry = self._entries.get(owner.key)
            if entry is not None:
                return entry.closing is None
            return not self.exclusive or not self._entries

    def stats(self) -> dict[str, Any]:
        with self._lock:
            entries = list(self._entries.values())
            return {
                "label": self.label,
                "exclusive": self.exclusive,
                "idle_timeout_seconds": self.idle_timeout,
                "owners": len(entries),
                "open_resources": sum(1 for entry in entries if entry.resource is not None),
                "pending_opens": sum(
                    1 for entry in entries if entry.ready is not None and not entry.ready.done()
                ),
                "in_flight": sum(entry.in_flight for entry in entries),
                "closing": sum(1 for entry in entries if entry.closing is not None),
            }

    def snapshot(self) -> list[dict[str, Any]]:
        now = self._clock()
        with self._lock:
            return [
                {
                    **entry.owner.as_dict(),
                    "key": list(entry.owner.key),
                    "idle_for": max(0.0, now - entry.last_used),
                    "has_resource": entry.resource is not None,
                    "pending_open": entry.ready is not None and not entry.ready.done(),
                    "in_flight": entry.in_flight,
                    "closing": entry.closing is not None,
                    "close_error": None if entry.close_error is None else str(entry.close_error),
                }
                for entry in self._entries.values()
            ]

    # -- admission ---------------------------------------------------------
    def _entry(self, owner: BrowserOwner) -> _Entry[T]:
        with self._lock:
            if self._disposing or self._disposal_done:
                raise BrowserSessionError(
                    f"{self.label}: runtime is disposing; no new browser owner is admitted",
                    "BROWSER_OWNER_NOT_LIVE",
                )
            current = self._entries.get(owner.key)
            if current is not None:
                return current
            if self.exclusive and self._entries:
                raise BrowserSessionError(
                    f"{self.label}: browser is already reserved by another owner",
                    "BROWSER_LOCKED",
                )
            entry = _Entry(owner=owner, last_used=self._clock())
            self._entries[owner.key] = entry
            return entry

    async def acquire(self, owner: BrowserOwner) -> T:
        """The owner's resource, opening it once on first use."""
        entry = self._entry(owner)
        if entry.closing is not None:
            raise BrowserSessionError(
                f"{self.label}: browser is closing for this owner",
                "BROWSER_CLOSED",
            )
        with self._lock:
            if entry.ready is None:
                loop = asyncio.get_running_loop()
                entry.ready_loop = loop
                entry.ready = loop.create_task(self._open_entry(entry))
            ready = entry.ready
        try:
            # A canceled caller must not cancel the owner's acquisition: the
            # browser stays session-owned and later calls observe its result.
            resource = await asyncio.shield(ready)
        except asyncio.CancelledError:
            if entry.closing is not None or self._disposal_done:
                raise BrowserSessionError(
                    f"{self.label}: browser closed while the owner was waiting",
                    "BROWSER_CLOSED",
                ) from None
            raise
        if entry.closing is not None:
            raise BrowserSessionError(
                f"{self.label}: browser closed while the owner was waiting",
                "BROWSER_CLOSED",
            )
        return resource

    #: DSH name for :meth:`acquire`.
    get = acquire

    async def _open_entry(self, entry: _Entry[T]) -> T:
        try:
            resource = await self._open(entry.owner)
        except BaseException:
            # open() (or its driver) owns partial rollback; drop the reservation.
            with self._lock:
                if self._entries.get(entry.owner.key) is entry:
                    del self._entries[entry.owner.key]
            raise
        with self._lock:
            if entry.closing is not None or self._disposal_done:
                # Closed while opening: the resource is still ours to release.
                entry.resource = resource
                entry.last_used = self._clock()
                raise asyncio.CancelledError()
            entry.resource = resource
            entry.last_used = self._clock()
        return resource

    # -- operations --------------------------------------------------------
    def _operation_lock(self, entry: _Entry[T]) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if entry.lock is None or entry.lock_loop is not loop:
            entry.lock = asyncio.Lock()
            entry.lock_loop = loop
        return entry.lock

    async def run(
        self,
        owner: BrowserOwner,
        operation: Callable[[T], Awaitable[Any]],
    ) -> Any:
        """Run ``operation`` serialized with the owner's earlier operations."""
        entry = self._entry(owner)
        async with self._operation_lock(entry):
            if entry.closing is not None:
                raise BrowserSessionError(
                    f"{self.label}: browser is closing for this owner",
                    "BROWSER_CLOSED",
                )
            resource = await self.acquire(owner)
            with self._lock:
                entry.in_flight += 1
            try:
                return await operation(resource)
            finally:
                with self._lock:
                    entry.in_flight -= 1
                    entry.last_used = self._clock()

    # -- release -----------------------------------------------------------
    async def close(self, owner: BrowserOwner, *, reason: str = "BROWSER_CLOSED") -> bool:
        """Release one owner's resource; returns whether an entry existed.

        Idempotent: concurrent and repeated calls await the same release.  A
        failed close retains the entry so ownership is never silently lost.
        """
        with self._lock:
            entry = self._entries.get(owner.key)
            if entry is None:
                return False
            if entry.closing is None:
                entry.idle_reason = reason
                entry.closing = asyncio.get_running_loop().create_task(
                    self._close_entry(entry, reason)
                )
            closing = entry.closing
        await asyncio.shield(closing)
        return True

    async def cancel(self, owner: BrowserOwner) -> bool:
        """Cancel an in-flight acquisition and release the owner (session end)."""
        return await self.close(owner, reason="BROWSER_CLOSED")

    async def _close_entry(self, entry: _Entry[T], reason: str) -> None:
        # Stop a pending acquisition first: close interrupts an open that may
        # otherwise keep a browser process alive indefinitely.
        with self._lock:
            ready = entry.ready
        if ready is not None and not ready.done():
            ready.cancel()
        if ready is not None:
            await asyncio.gather(ready, return_exceptions=True)

        lock = entry.lock
        if lock is not None and not lock.locked():
            # Let an admitted operation settle before tearing the browser down.
            try:
                await asyncio.wait_for(lock.acquire(), timeout=self.cleanup_timeout)
            except TimeoutError:
                pass
            else:
                lock.release()

        with self._lock:
            resource = entry.resource
        try:
            if resource is not None:
                await _close_value(resource)
        except BaseException as exc:  # noqa: BLE001 - surfaced as a stable code
            with self._lock:
                entry.close_error = exc
                entry.closing = None
            raise BrowserSessionError(
                f"{self.label}: browser cleanup failed for {entry.owner.session_id!r}",
                "BROWSER_CLEANUP_FAILED",
                cause=exc,
                session_id=entry.owner.session_id,
                run_id=entry.owner.run_id,
            ) from exc
        with self._lock:
            entry.resource = None
            entry.close_error = None
            if self._entries.get(entry.owner.key) is entry:
                del self._entries[entry.owner.key]

    async def release_run(self, run_id: str) -> int:
        """Release every owner bound to ``run_id`` (run finished/cancelled)."""
        with self._lock:
            owners = [
                entry.owner for entry in self._entries.values() if entry.owner.run_id == run_id
            ]
        released = 0
        for owner in owners:
            if await self.close(owner):
                released += 1
        return released

    async def release_session(self, session_id: str) -> int:
        with self._lock:
            owners = [
                entry.owner
                for entry in self._entries.values()
                if entry.owner.session_id == session_id
            ]
        released = 0
        for owner in owners:
            if await self.close(owner):
                released += 1
        return released

    async def reap_idle(
        self,
        *,
        now: float | None = None,
        timeout: float | None = None,
    ) -> list[BrowserOwner]:
        """Release owners idle past ``timeout`` (default: configured value)."""
        limit = self.idle_timeout if timeout is None else timeout
        if limit is None:
            return []
        current = self._clock() if now is None else now
        with self._lock:
            stale = [
                entry.owner
                for entry in self._entries.values()
                if entry.closing is None
                and entry.in_flight == 0
                and current - entry.last_used >= limit
            ]
        reclaimed: list[BrowserOwner] = []
        for owner in stale:
            if await self.close(owner, reason="BROWSER_IDLE_TIMEOUT"):
                reclaimed.append(owner)
        return reclaimed

    async def dispose(self) -> None:
        """Stop admission and release every owner; idempotent and shared."""
        with self._lock:
            self._disposing = True
            if self._disposal_task is not None:
                task = self._disposal_task
            else:
                task = asyncio.get_running_loop().create_task(self._dispose_all())
                self._disposal_task = task
        await asyncio.shield(task)

    async def _dispose_all(self) -> None:
        with self._lock:
            owners = [entry.owner for entry in self._entries.values()]
        results = await asyncio.gather(
            *(self.close(owner, reason="BROWSER_CLOSED") for owner in owners),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        with self._lock:
            if not self._entries:
                self._disposal_done = True
        if errors:
            raise BrowserSessionError(
                f"{self.label}: browser cleanup failed during disposal",
                "BROWSER_CLEANUP_FAILED",
                cause=errors[0]
                if len(errors) == 1
                else ExceptionGroup(
                    f"{self.label}: cleanup failures",
                    errors,
                ),
                failures=[str(error) for error in errors],
            )


__all__ = ["BrowserOwner", "SessionResources"]
