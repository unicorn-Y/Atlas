"""Deprecated forwarding shim for the legacy multi-server MCP facade.

.. deprecated:: PACK-39 (2026-11-24)
    The implementation moved to :mod:`atlas.mcp.legacy_client`; every MCP
    implementation (manager, single-connection client, transports, resources,
    OAuth, legacy facade) now lives under :mod:`atlas.mcp`. This module only
    re-exports the historical symbols so old import paths keep resolving.

    New code must use ``atlas.mcp.manager`` / ``atlas.mcp.client`` (production
    connections) or ``atlas.mcp.legacy_client`` (explicit multi-server
    compatibility surface). Do not add implementation code here.

``MCPClient`` in this module is the historical **multi-server pool/facade**.
It is intentionally *not* the same class as :class:`atlas.mcp.client.MCPClient`
(one connection with a breaker/approval state machine). Keeping the facade in
its own module prevents the two incompatible shapes from being conflated.

Existing tests patch names on this module (``stdio_client``,
``_parse_server_configs``, ``get_config`` ...). Those bindings are forwarded
and the implementation consults them, so patching the deprecated path keeps
working during the transition.
"""

from __future__ import annotations

import asyncio as asyncio  # forwarded so tests patching ``asyncio.sleep`` still work
import tempfile as tempfile  # forwarded so tests patching ``TemporaryFile`` still work
import shutil as shutil  # forwarded so tests patching ``which`` still work

from mcp import ClientSession as ClientSession
from mcp.client.sse import sse_client as sse_client
from mcp.client.stdio import stdio_client as stdio_client

from atlas.config import get_config as get_config
from atlas.mcp import legacy_client as _implementation
from atlas.mcp.legacy_client import (
    MCPClient,
    MCPServerConfig,
    MCPServerHandle,
    ScopedMCPClient,
    ToolInfo,
    _annotation_read_only_hint,
    _budget_mcp_content,
    _failure_reason,
    _MCPStartupError,
    _ObservedReceiveStream,
    _parse_server_configs,
    _resolve_stdio_command,
    _stdio_startup_diagnostic,
    is_expired_remote_mcp_session,
    is_terminal_mcp_connection_error,
    missing_credentials,
    normalize_mcp_content,
    resolve_mcp_env,
)
from atlas.mcp.legacy_client import (
    _MCP_MAX_CONSECUTIVE_TERMINAL_ERRORS as _MCP_MAX_CONSECUTIVE_TERMINAL_ERRORS,
    _MCP_MAX_RECONNECT_ATTEMPTS as _MCP_MAX_RECONNECT_ATTEMPTS,
    _MCP_RECONNECT_INITIAL_DELAY_SECONDS as _MCP_RECONNECT_INITIAL_DELAY_SECONDS,
    _MCP_RECONNECT_MAX_DELAY_SECONDS as _MCP_RECONNECT_MAX_DELAY_SECONDS,
    _MCP_RECONNECT_STABLE_SECONDS as _MCP_RECONNECT_STABLE_SECONDS,
    _MCP_REQUEST_TIMEOUT_SECONDS as _MCP_REQUEST_TIMEOUT_SECONDS,
    _MCP_START_FAILURE_COOLDOWN_SECONDS as _MCP_START_FAILURE_COOLDOWN_SECONDS,
    _MAX_PARALLEL_SERVER_REQUESTS as _MAX_PARALLEL_SERVER_REQUESTS,
    _SENSITIVE_ARGUMENT_KEYS as _SENSITIVE_ARGUMENT_KEYS,
    log as log,
)
from atlas.tools.node_runtime import (
    get_node_runtime_status as get_node_runtime_status,
    resolve_node_runtime as resolve_node_runtime,
)

_implementation.register_shim_module(__name__)

__deprecated__ = "Use atlas.mcp.manager / atlas.mcp.client; see atlas.mcp.legacy_client"

__all__ = [
    "MCPClient",
    "MCPServerConfig",
    "MCPServerHandle",
    "ScopedMCPClient",
    "ToolInfo",
    "is_expired_remote_mcp_session",
    "is_terminal_mcp_connection_error",
    "missing_credentials",
    "normalize_mcp_content",
    "resolve_mcp_env",
]


def __getattr__(name: str):
    """Forward any other historical attribute to the implementation module."""
    try:
        return getattr(_implementation, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(dir(_implementation)))