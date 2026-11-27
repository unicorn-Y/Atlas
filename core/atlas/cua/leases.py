"""Per-session driver leases with idempotent release.

A lease is the only way the coordinator obtains a driver.  The lease keeps the
native handle (and the SDK connection) for the lifetime of the session so
successive actions reuse it, while any exception/cancel/revoke tears it down
immediately.  ``release`` and ``close`` are idempotent and safe under concurrent
calls; the final reference always runs ``driver.release_input()`` before
``driver.close()`` so Ctrl/Shift/Alt/Win and pressed buttons can never stay
stuck in the operating system.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .drivers.base import CuaDriver
from .errors import CUA_DRIVER_UNAVAILABLE, CuaDriverError

DriverFactory = Callable[[], CuaDriver]


@dataclass
class DriverLease:
    """One session's driver reference; released once all references drop."""

    session_id: str
    driver_name: str
    driver: CuaDriver
    lease_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    references: int = 1
    action_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _manager: Any = field(default=None, repr=False)
    _released: bool = field(default=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def released(self) -> bool:
        with self._lock:
            return self._released

    def release_input(self) -> dict[str, Any]:
        with self._lock:
            if self._released:
                return {"released_keys": [], "released_buttons": []}
            driver = self.driver
        return driver.release_input()

    def release(self) -> bool:
        """Drop one reference; closes the driver when it reaches zero."""
        manager = self._manager
        if manager is None:
            return self._close_driver()
        return manager.release_lease(self)

    def _close_driver(self) -> bool:
        with self._lock:
            if self._released:
                return False
            self._released = True
            driver = self.driver
        try:
            driver.release_input()
        except Exception:  # noqa: BLE001, S110 - best-effort emergency release
            pass
        try:
            driver.close()
        except Exception:  # noqa: BLE001, S110 - never strand other session cleanup
            pass
        return True

    def as_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "session_id": self.session_id,
            "driver": self.driver_name,
            "references": self.references,
            "released": self._released,
        }


class LeaseManager:
    """Registry of live session leases and the driver factories behind them."""

    def __init__(self, factories: dict[str, DriverFactory] | None = None) -> None:
        self._factories: dict[str, DriverFactory] = dict(factories or {})
        self._leases: dict[tuple[str, str], DriverLease] = {}
        self._lock = threading.RLock()

    def register(self, name: str, factory: DriverFactory) -> None:
        with self._lock:
            self._factories[name] = factory

    def drivers(self) -> list[str]:
        with self._lock:
            return sorted(self._factories)

    def factory(self, name: str) -> DriverFactory | None:
        """The registered factory for ``name`` (used by capability probes)."""
        with self._lock:
            return self._factories.get(name)

    def acquire(self, session_id: str, driver_name: str = "windows") -> DriverLease:
        """Return the live lease for a session, creating the driver once."""
        key = (session_id, driver_name)
        with self._lock:
            existing = self._leases.get(key)
            if existing is not None and not existing.released:
                existing.references += 1
                return existing
            factory = self._factories.get(driver_name)
            if factory is None:
                raise CuaDriverError(
                    CUA_DRIVER_UNAVAILABLE,
                    f"Computer Use driver {driver_name!r} is not registered.",
                )
            try:
                driver = factory()
            except CuaDriverError:
                raise
            except Exception as exc:  # noqa: BLE001 - driver startup is third-party
                raise CuaDriverError(
                    CUA_DRIVER_UNAVAILABLE,
                    f"Computer Use driver {driver_name!r} failed to start: {exc}",
                ) from exc
            lease = DriverLease(
                session_id=session_id,
                driver_name=driver_name,
                driver=driver,
                _manager=self,
            )
            self._leases[key] = lease
            return lease

    def release_lease(self, lease: DriverLease) -> bool:
        """Drop one reference; returns True when the driver was closed."""
        with self._lock:
            if lease._released:
                return False
            lease.references -= 1
            if lease.references > 0:
                return False
            key = (lease.session_id, lease.driver_name)
            if self._leases.get(key) is lease:
                self._leases.pop(key, None)
        return lease._close_driver()

    def force_release(self, session_id: str, driver_name: str | None = None) -> int:
        """Close every lease of a session regardless of outstanding references."""
        with self._lock:
            keys = [
                key
                for key in self._leases
                if key[0] == session_id and (driver_name is None or key[1] == driver_name)
            ]
            leases = [self._leases.pop(key) for key in keys]
        closed = 0
        for lease in leases:
            lease.references = 0
            if lease._close_driver():
                closed += 1
        return closed

    def get(self, session_id: str, driver_name: str = "windows") -> DriverLease | None:
        with self._lock:
            lease = self._leases.get((session_id, driver_name))
            return lease if lease is not None and not lease.released else None

    def active(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                lease.as_dict()
                for lease in self._leases.values()
                if not lease.released
            ]

    def close_all(self) -> int:
        with self._lock:
            leases = list(self._leases.values())
            self._leases.clear()
        closed = 0
        for lease in leases:
            lease.references = 0
            if lease._close_driver():
                closed += 1
        return closed


__all__ = ["DriverFactory", "DriverLease", "LeaseManager"]
