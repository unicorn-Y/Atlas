"""Exceptions raised by the out-of-process plugin host.

``PluginHostManager`` keeps the worker process at arm's length: every failure
mode the parent can observe has its own class here so callers (and tests) can
tell a crash from a timeout from a bad frame. All messages are built after
:func:`atlas.plugins.isolation_host.auth.redact`, so a token never reaches an
exception text.
"""

from __future__ import annotations


class HostError(RuntimeError):
    """Base class for every plugin-host failure raised in the parent process."""


class HostStartError(HostError):
    """The worker process did not reach the ready state (spawn, handshake or load)."""


class HostCrashed(HostError):  # noqa: N818 -- protocol-mandated name
    """The worker exited while the parent was waiting for an answer."""

    def __init__(self, message: str, *, returncode: int | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode


class HostTimeout(HostError):  # noqa: N818 -- protocol-mandated name
    """A host call exceeded its deadline; the worker was forcibly recycled."""

    def __init__(self, message: str, *, timeout: float | None = None) -> None:
        super().__init__(message)
        self.timeout = timeout


class HostProtocolError(HostError):
    """The worker wrote a frame that is not valid plugin-host JSON-RPC."""


class HostRestartExhausted(HostError):  # noqa: N818 -- protocol-mandated name
    """``restart()`` was requested more often than ``max_restarts`` allows."""


class HostNotRunning(HostError):  # noqa: N818 -- protocol-mandated name
    """A call was made while no worker was running."""


class CapabilityDenied(HostError):  # noqa: N818 -- protocol-mandated name
    """The worker refused a capability the parent did not grant or the plugin did not declare."""

    def __init__(self, capability: str, message: str = "") -> None:
        self.capability = capability
        super().__init__(message or f"capability {capability!r} is not granted")


__all__ = [
    "CapabilityDenied",
    "HostCrashed",
    "HostError",
    "HostNotRunning",
    "HostProtocolError",
    "HostRestartExhausted",
    "HostStartError",
    "HostTimeout",
]
