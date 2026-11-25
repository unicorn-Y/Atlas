"""Atlas MCP extension layer (Wave 6).

Submodules are imported directly (``atlas.mcp.client``, ``atlas.mcp.oauth``,
``atlas.mcp.transport``, ``atlas.mcp.manager``, ...). This package intentionally
re-exports nothing at import time so the deferred MCP startup path in
``atlas.server`` keeps its lazy-import contract.

PACK-39 hosts the deprecated multi-server facade in
:mod:`atlas.mcp.legacy_client`. It is deliberately not exported here either:
:class:`atlas.mcp.client.MCPClient` (one connection, breaker/approval state
machine) and the legacy fleet-shaped ``MCPClient`` are different contracts.
"""