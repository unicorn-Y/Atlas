"""Structured errors shared by the MCP manager, account, and resource layers.

Every refusal raised by this slice carries a stable ``code`` and a JSON-safe
``details`` mapping so the API layer can serialize it without parsing English
prose.  Messages never contain credential plaintext: callers that wrap a
third-party exception must scrub it before constructing one of these.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "McpError",
    "McpSpecError",
    "McpServerExistsError",
    "McpServerNotFoundError",
    "McpServerNotRunningError",
    "McpServerStartError",
    "McpToolConflictError",
    "McpToolFloodError",
    "McpToolDeniedError",
    "McpToolUnknownError",
    "McpCallError",
    "McpResourceError",
    "McpResourceUnavailableError",
    "McpAccountError",
    "McpCredentialError",
]


class McpError(Exception):
    """Base class for an MCP slice refusal.

    ``code`` is stable across releases; ``details`` is merged into
    :meth:`as_dict` and must stay JSON serializable.
    """

    code = "mcp.error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details: dict[str, Any] = dict(details)

    def as_dict(self) -> dict[str, Any]:
        """Return the API/ledger view of this refusal."""
        payload: dict[str, Any] = {"code": self.code, "message": str(self)}
        payload.update(self.details)
        return payload


class McpSpecError(McpError, ValueError):
    """A server description is incomplete or mixes fields from two transports."""

    code = "mcp.invalid_spec"


class McpServerExistsError(McpError):
    """A server name is already registered with this manager instance."""

    code = "mcp.server_exists"


class McpServerNotFoundError(McpError, KeyError):
    """No server with this name exists in this manager/context."""

    code = "mcp.server_not_found"

    def __str__(self) -> str:  # KeyError would quote the message
        return str(self.args[0]) if self.args else self.code


class McpServerNotRunningError(McpError):
    """The server exists but has no live connection generation."""

    code = "mcp.server_not_running"


class McpServerStartError(McpError):
    """Connecting, discovering, or registering a server failed."""

    code = "mcp.start_failed"


class McpToolConflictError(McpError):
    """A qualified tool name is already owned by another registration."""

    code = "mcp.tool_conflict"


class McpToolFloodError(McpError):
    """A server would expose more tools than the configured cap allows."""

    code = "mcp.tool_flood"


class McpToolDeniedError(McpError):
    """A tool is filtered out by the server's allow/deny rules."""

    code = "mcp.tool_denied"


class McpToolUnknownError(McpError):
    """The server did not discover a tool with this bare name."""

    code = "mcp.tool_unknown"


class McpCallError(McpError):
    """A live tool call failed; the original exception is chained."""

    code = "mcp.call_failed"


class McpResourceError(McpError):
    """A resource operation failed."""

    code = "mcp.resource_failed"


class McpResourceUnavailableError(McpResourceError):
    """No resource provider is registered for this server/context."""

    code = "mcp.resource_unavailable"


class McpAccountError(McpError):
    """An account binding is absent, inconsistent, or already revoked."""

    code = "mcp.account_error"


class McpCredentialError(McpError):
    """A credential reference or record cannot supply the requested value."""

    code = "mcp.credential_error"
