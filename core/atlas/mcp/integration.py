"""Production seam between the Wave 6 MCP client and manager.

``atlas.mcp.client.MCPClient`` supervises one connection; ``atlas.mcp.manager``
owns N servers and expects a slightly wider duck-typed client (``list_tools``,
``list_resources``, ``read_resource``). Both modules were written in parallel
against an explicit protocol, so this module is the one place that adapts the
client to that protocol and builds a manager whose factory follows the server
spec a connection carries.

Nothing here starts a server at import time. Call :func:`build_manager`, add
specs, then ``await manager.start_all()``. The adapter never prints or returns
credential values: resource payloads pass through untouched, while manager-side
scrubbing still applies to diagnostics.
"""

from __future__ import annotations

from typing import Any, Mapping

import structlog

from atlas.mcp.client import MCPClient
from atlas.mcp.manager import McpConnection, McpManager, McpOwnerContext
from atlas.mcp.transport import build_transport

log = structlog.get_logger(__name__)


class MCPClientAdapter:
    """Adapt one :class:`MCPClient` to the manager's client protocol."""

    def __init__(self, client: MCPClient) -> None:
        self.client = client

    async def connect(self) -> None:
        ready = await self.client.connect()
        if not ready:
            ready = await self.client.wait_ready(timeout=self.client._connect_timeout)
        if not ready or str(self.client.state) != "ready":
            raise RuntimeError(f"MCP server {self.client.server_name!r} did not become ready")

    async def close(self) -> None:
        await self.client.close()

    async def list_tools(self) -> tuple[Any, ...]:
        return tuple(self.client.tools)

    def cached_tools(self) -> list[dict[str, Any]]:
        """Last persisted catalog, surfaced while a reconnect is in flight."""
        return self.client.cached_tools()

    async def call_tool(
        self, name: str, arguments: Mapping[str, Any] | None = None,
    ) -> Any:
        return await self.client.call_tool(name, dict(arguments or {}))

    async def list_resources(self, cursor: str | None = None) -> Any:
        return await self.client.list_resources(cursor)

    async def list_resource_templates(self, cursor: str | None = None) -> Any:
        return await self.client.list_resource_templates(cursor)

    async def read_resource(self, uri: str) -> Any:
        return await self.client.read_resource(uri)


def _oauth_auth_for(
    connection: McpConnection, credential_store: Any | None,
) -> Any:
    """Attach a persisted OAuth grant to an HTTP connection when one exists.

    ``atlas.mcp.oauth_flow.authorize_mcp_server`` writes the interactive
    authorization result through ``OAuthCredentialManager`` into the same
    ``LocalCredentialStore`` record key this function reads. Without this
    wiring the manager path could complete the flow but never use the grant:
    servers that require OAuth failed with a generic 401 forever.

    No grant (and no static ``ATLAS_MCP_OAUTH_<NAME>`` ref) means no auth is
    attached, so static-header servers keep their previous behaviour.
    """
    spec = connection.server
    transport = str(getattr(spec, "transport", "stdio") or "stdio").strip().lower()
    url = str(getattr(spec, "url", "") or "")
    if transport == "stdio" or not url:
        return None
    from atlas.mcp.oauth import (
        OAuthCredentialManager,
        default_credential_ref,
        local_credential_source,
    )

    try:
        manager = OAuthCredentialManager(
            server_url=url,
            credential_source=local_credential_source(spec.name, store=credential_store),
            scope=getattr(spec, "oauth_scope", None),
            server_name=str(getattr(spec, "name", "") or ""),
            credential_ref=default_credential_ref(str(getattr(spec, "name", "") or "")),
        )
        grant = manager.load()
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        ImportError,
    ) as exc:
        log.warning(
            "mcp.oauth_grant_unreadable",
            server=str(getattr(spec, "name", "") or ""),
            error=type(exc).__name__,
        )
        return None
    return manager if grant is not None else None


def build_client(
    connection: McpConnection,
    *,
    approval_service: Any | None = None,
    credential_store: Any | None = None,
    **client_options: Any,
) -> MCPClient:
    """Build the supervised client for one manager connection generation."""
    spec = connection.server

    def transport_factory(headers: Mapping[str, str] | None) -> Any:
        merged = dict(connection.headers)
        merged.update(dict(headers or {}))
        return build_transport(spec, headers=merged)

    options: dict[str, Any] = {
        "spec": spec,
        "approval_service": approval_service,
        **client_options,
    }
    if "auth" not in options:
        auth = _oauth_auth_for(connection, credential_store)
        if auth is not None:
            options["auth"] = auth
    return MCPClient(spec.name, transport_factory, **options)


def make_client_factory(
    *,
    approval_service: Any | None = None,
    credential_store: Any | None = None,
    **client_options: Any,
) -> Any:
    """Return a ``ClientFactory`` for :class:`McpManager`."""
    def factory(connection: McpConnection) -> MCPClientAdapter:
        return MCPClientAdapter(
            build_client(
                connection,
                approval_service=approval_service,
                credential_store=credential_store,
                **client_options,
            )
        )

    return factory


def build_manager(
    *,
    context: McpOwnerContext | None = None,
    approval_service: Any | None = None,
    credential_store: Any | None = None,
    client_options: Mapping[str, Any] | None = None,
    max_tools: int = 256,
    strict_credentials: bool = True,
) -> McpManager:
    """Construct a manager whose servers connect through the Wave 6 client."""
    return McpManager(
        make_client_factory(
            approval_service=approval_service,
            credential_store=credential_store,
            **dict(client_options or {}),
        ),
        context=context,
        credential_store=credential_store,
        max_tools=max_tools,
        strict_credentials=strict_credentials,
    )