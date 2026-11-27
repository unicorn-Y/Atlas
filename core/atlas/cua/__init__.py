"""Unified Computer Use package: drivers, DPI mapping, permissions, leases.

Public entry points
-------------------
* :class:`~atlas.cua.service.CuaService` -- permission-gated, lease-managed
  driver execution used by the REST router and the tool facade.
* :class:`~atlas.cua.permissions.PermissionStateMachine` -- fail-closed
  approval machine with generation-based cooperative cancellation and audit.
* :class:`~atlas.cua.coordinates.MonitorTopology` /
  :class:`~atlas.cua.coordinates.ScreenshotMapping` -- logical/physical/
  screenshot coordinate conversions for multi-monitor DPI layouts.
* :class:`~atlas.cua.drivers.windows.WindowsCuaDriver` -- the one native
  Windows driver launcher.
* :class:`~atlas.cua.drivers.cua_driver_sdk.CuaDriverSdk` -- the Cua Driver
  SDK/MCP adapter (historical ``CuaBackend`` surface preserved as a shim).
"""

from __future__ import annotations

from .audit import AuditLog
from .coordinates import (
    Monitor,
    MonitorTopology,
    PhysicalRect,
    ScreenshotMapping,
    logical_to_physical,
    physical_to_logical,
)
from .drivers import CuaDriver, CuaDriverSdk, FakeCuaDriver, WindowsCuaDriver
from .errors import (
    CUA_ACTION_BUSY,
    CUA_CANCELLED,
    CUA_DISABLED,
    CUA_DRIVER_FAILED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_DRIVER_UNSUPPORTED,
    CUA_INVALID_ARGUMENT,
    CUA_LEASE_CLOSED,
    CUA_PERMISSION_DENIED,
    CUA_PERMISSION_EXPIRED,
    CUA_PERMISSION_PENDING,
    CUA_PERMISSION_REQUIRED,
    CUA_PERMISSION_REVOKED,
    CUA_REQUIRES_WINDOWS,
    CUA_SCREENSHOT_FAILED,
    CUA_STALE_SNAPSHOT,
    CUA_WINDOW_SCOPE,
    CuaAbortError,
    CuaDriverError,
    CuaError,
    CuaPermissionError,
)
from .leases import DriverFactory, DriverLease, LeaseManager
from .observation import Frame, FrameRegistry
from .permissions import (
    VALID_SCOPES,
    Grant,
    PermissionRequest,
    PermissionStateMachine,
    SessionPermission,
)
from .service import (
    DRIVER_METHODS,
    READ_ACTIONS,
    WRITE_ACTIONS,
    ActionPermit,
    ActiveAction,
    CuaService,
)
from .settler import ActionSettler
from .tool_schema import COMPUTER_TOOLS

__all__ = [
    "AuditLog",
    "ActionSettler",
    "ActionPermit",
    "ActiveAction",
    "COMPUTER_TOOLS",
    "CUA_ACTION_BUSY",
    "CUA_CANCELLED",
    "CUA_DISABLED",
    "CUA_DRIVER_FAILED",
    "CUA_DRIVER_UNAVAILABLE",
    "CUA_DRIVER_UNSUPPORTED",
    "CUA_INVALID_ARGUMENT",
    "CUA_LEASE_CLOSED",
    "CUA_PERMISSION_DENIED",
    "CUA_PERMISSION_EXPIRED",
    "CUA_PERMISSION_PENDING",
    "CUA_PERMISSION_REQUIRED",
    "CUA_PERMISSION_REVOKED",
    "CUA_REQUIRES_WINDOWS",
    "CUA_SCREENSHOT_FAILED",
    "CUA_STALE_SNAPSHOT",
    "CUA_WINDOW_SCOPE",
    "CuaAbortError",
    "CuaDriver",
    "CuaDriverError",
    "CuaDriverSdk",
    "CuaError",
    "CuaPermissionError",
    "CuaService",
    "DRIVER_METHODS",
    "DriverFactory",
    "DriverLease",
    "FakeCuaDriver",
    "Frame",
    "FrameRegistry",
    "Grant",
    "LeaseManager",
    "Monitor",
    "MonitorTopology",
    "PermissionRequest",
    "PermissionStateMachine",
    "PhysicalRect",
    "READ_ACTIONS",
    "ScreenshotMapping",
    "SessionPermission",
    "VALID_SCOPES",
    "WRITE_ACTIONS",
    "WindowsCuaDriver",
    "logical_to_physical",
    "physical_to_logical",
]
