"""Stable machine-readable failures for the unified Computer Use driver stack.

The codes mirror the DSH CUA native contract (``APP_ACCESS_REQUIRED``,
``STALE_SNAPSHOT``, ``NATIVE_CANCELLED`` ...) while keeping Atlas' historical
Python keys.  Every write path is fail-closed: callers get a typed code instead
of a silent no-op.
"""

from __future__ import annotations

from typing import Any

# Permission state machine -- write actions are refused until an explicit grant
# exists and this exact generation is still approved.
CUA_DISABLED = "CUA_DISABLED"
CUA_PERMISSION_REQUIRED = "CUA_PERMISSION_REQUIRED"
CUA_PERMISSION_PENDING = "CUA_PERMISSION_PENDING"
CUA_PERMISSION_DENIED = "CUA_PERMISSION_DENIED"
CUA_PERMISSION_REVOKED = "CUA_PERMISSION_REVOKED"
CUA_PERMISSION_EXPIRED = "CUA_PERMISSION_EXPIRED"
CUA_WINDOW_SCOPE = "CUA_WINDOW_SCOPE"
CUA_ACTION_BUSY = "CUA_ACTION_BUSY"

# Lifecycle and input safety.
CUA_CANCELLED = "CUA_CANCELLED"
CUA_LEASE_CLOSED = "CUA_LEASE_CLOSED"
CUA_DRIVER_UNAVAILABLE = "CUA_DRIVER_UNAVAILABLE"
CUA_DRIVER_UNSUPPORTED = "CUA_DRIVER_UNSUPPORTED"
CUA_DRIVER_FAILED = "CUA_DRIVER_FAILED"
CUA_INVALID_ARGUMENT = "CUA_INVALID_ARGUMENT"
CUA_STALE_SNAPSHOT = "CUA_STALE_SNAPSHOT"
CUA_SCREENSHOT_FAILED = "CUA_SCREENSHOT_FAILED"
CUA_REQUIRES_WINDOWS = "CUA_REQUIRES_WINDOWS"
CUA_NO_WINDOW = "CUA_NO_WINDOW"
CUA_SCREEN_PERMISSION_REQUIRED = "CUA_SCREEN_PERMISSION_REQUIRED"
CUA_ACCESSIBILITY_REQUIRED = "CUA_ACCESSIBILITY_REQUIRED"

# Accessibility (AX/UIA) tree and element resolution.
CUA_AX_UNAVAILABLE = "CUA_AX_UNAVAILABLE"
CUA_AX_FAILED = "CUA_AX_FAILED"
CUA_ELEMENT_NOT_FOUND = "CUA_ELEMENT_NOT_FOUND"
CUA_ELEMENT_AMBIGUOUS = "CUA_ELEMENT_AMBIGUOUS"

# Application launch (whitelisted executables only).
CUA_APP_LAUNCH_DENIED = "CUA_APP_LAUNCH_DENIED"
CUA_APP_LAUNCH_FAILED = "CUA_APP_LAUNCH_FAILED"

# Helper broker authentication (HMAC one-time tokens + peer/launcher proof).
CUA_BROKER_UNAVAILABLE = "CUA_BROKER_UNAVAILABLE"
CUA_BROKER_UNAUTHORIZED = "CUA_BROKER_UNAUTHORIZED"
CUA_BROKER_EXPIRED = "CUA_BROKER_EXPIRED"
CUA_BROKER_REPLAY = "CUA_BROKER_REPLAY"


class CuaError(Exception):
    """One Computer Use failure with a stable ``code`` and a human message."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "error": self.message, **self.details}


class CuaPermissionError(CuaError):
    """A write (or explicitly gated read) was refused by the approval machine."""


class CuaAbortError(CuaError):
    """A running action was interrupted by revocation, stop, or cancellation."""


class CuaDriverError(CuaError):
    """The selected driver could not execute the requested operation."""
