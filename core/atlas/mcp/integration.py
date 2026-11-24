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

from atlas.mcp.client import MCPClient
from atlas.mcp.manager import McpConnection, McpManager, McpOwnerContext
from atlas.mcp.transport import build_transport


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


def build_client(
    connection: McpConnection,
    *,
    approval_service: Any | None = None,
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
    return MCPClient(spec.name, transport_factory, **options)


def make_client_factory(
    *,
    approval_service: Any | None = None,
    **client_options: Any,
) -> Any:
    """Return a ``ClientFactory`` for :class:`McpManager`."""
    def factory(connection: McpConnection) -> MCPClientAdapter:
        return MCPClientAdapter(
            build_client(
                connection,
                approval_service=approval_service,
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
        make_client_factory(approval_service=approval_service, **dict(client_options or {})),
        context=context,
        credential_store=credential_store,
        max_tools=max_tools,
        strict_credentials=strict_credentials,
    )