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

from .app_launch import (
    DEFAULT_ALLOWED_APPLICATIONS,
    ApplicationLaunchPolicy,
    open_application,
    open_application_capabilities,
)
from .audit import AuditLog
from .ax_tree import (
    AxLimits,
    AxTreeProvider,
    ax_tree_capabilities,
    build_ax_tree,
    create_windows_uia_provider,
    find_elements,
    flatten_ax_tree,
    locate_element,
    uia_backend_status,
)
from .broker import (
    BrokerAuthError,
    BrokerPeer,
    BrokerToken,
    HelperBroker,
    broker_capabilities,
)
from .capabilities import cua_capabilities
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
    CUA_APP_LAUNCH_DENIED,
    CUA_APP_LAUNCH_FAILED,
    CUA_AX_FAILED,
    CUA_AX_UNAVAILABLE,
    CUA_BROKER_EXPIRED,
    CUA_BROKER_REPLAY,
    CUA_BROKER_UNAUTHORIZED,
    CUA_BROKER_UNAVAILABLE,
    CUA_CANCELLED,
    CUA_DISABLED,
    CUA_DRIVER_FAILED,
    CUA_DRIVER_UNAVAILABLE,
    CUA_DRIVER_UNSUPPORTED,
    CUA_ELEMENT_AMBIGUOUS,
    CUA_ELEMENT_NOT_FOUND,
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
from .helper_lifecycle import (
    ENV_BROKER_LAUNCHER_IDENTITY,
    ENV_BROKER_LAUNCHER_PID,
    ENV_BROKER_TOKEN,
    HELPER_ARCHIVE_INVALID,
    HELPER_ARCHIVE_TOO_LARGE,
    HELPER_BROKER_FAILED,
    HELPER_EXECUTABLE_MISSING,
    HELPER_HASH_MISMATCH,
    HELPER_HEALTH_FAILED,
    HELPER_INSTALLATION_CORRUPT,
    HELPER_NOT_INSTALLED,
    HELPER_PATH_TRAVERSAL,
    HELPER_SIGNATURE_INVALID,
    HELPER_START_FAILED,
    HELPER_UNVERIFIED,
    HELPER_VERSION_CONFLICT,
    HelperLifecycle,
    HelperLifecycleError,
    HelperManifest,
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
    "ApplicationLaunchPolicy",
    "AuditLog",
    "ActionSettler",
    "ActionPermit",
    "ActiveAction",
    "AxLimits",
    "AxTreeProvider",
    "BrokerAuthError",
    "BrokerPeer",
    "BrokerToken",
    "COMPUTER_TOOLS",
    "CUA_ACTION_BUSY",
    "CUA_APP_LAUNCH_DENIED",
    "CUA_APP_LAUNCH_FAILED",
    "CUA_AX_FAILED",
    "CUA_AX_UNAVAILABLE",
    "CUA_BROKER_EXPIRED",
    "CUA_BROKER_REPLAY",
    "CUA_BROKER_UNAVAILABLE",
    "CUA_BROKER_UNAUTHORIZED",
    "CUA_CANCELLED",
    "CUA_ELEMENT_AMBIGUOUS",
    "CUA_ELEMENT_NOT_FOUND",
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
    "DEFAULT_ALLOWED_APPLICATIONS",
    "DRIVER_METHODS",
    "DriverFactory",
    "DriverLease",
    "FakeCuaDriver",
    "Frame",
    "FrameRegistry",
    "Grant",
    "ENV_BROKER_LAUNCHER_IDENTITY",
    "ENV_BROKER_LAUNCHER_PID",
    "ENV_BROKER_TOKEN",
    "HELPER_ARCHIVE_INVALID",
    "HELPER_ARCHIVE_TOO_LARGE",
    "HELPER_BROKER_FAILED",
    "HELPER_EXECUTABLE_MISSING",
    "HELPER_HASH_MISMATCH",
    "HELPER_HEALTH_FAILED",
    "HELPER_INSTALLATION_CORRUPT",
    "HELPER_NOT_INSTALLED",
    "HELPER_PATH_TRAVERSAL",
    "HELPER_SIGNATURE_INVALID",
    "HELPER_START_FAILED",
    "HELPER_UNVERIFIED",
    "HELPER_VERSION_CONFLICT",
    "HelperLifecycle",
    "HelperLifecycleError",
    "HelperBroker",
    "HelperManifest",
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
    "ax_tree_capabilities",
    "broker_capabilities",
    "build_ax_tree",
    "create_windows_uia_provider",
    "cua_capabilities",
    "find_elements",
    "flatten_ax_tree",
    "locate_element",
    "logical_to_physical",
    "open_application",
    "open_application_capabilities",
    "physical_to_logical",
    "uia_backend_status",
]
