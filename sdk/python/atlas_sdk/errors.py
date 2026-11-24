"""SDK error types shared by the app-server client and the harness facade.

The names and inheritance match the DSH Python SDK contract so callers can
keep one ``except HarnessError`` / ``except JsonRpcError`` boundary when they
move between the two runtimes.
"""
from __future__ import annotations


class HarnessError(Exception):
    """Base exception for SDK and runtime failures."""


class TransportClosedError(HarnessError):
    """Raised when the runtime subprocess exits or closes stdout."""


class SdkProtocolError(HarnessError):
    """Raised when the runtime sends data outside the SDK protocol."""


class JsonRpcError(HarnessError):
    """Raised when the runtime returns a JSON-RPC error response."""

    def __init__(self, code: int | None, message: str, data: object | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class AppServerError(JsonRpcError, RuntimeError):
    """A JSON-RPC error returned by the Atlas app-server.

    Kept as a ``RuntimeError`` as well: the pre-harness client documented that
    base class, and existing callers catch it.
    """