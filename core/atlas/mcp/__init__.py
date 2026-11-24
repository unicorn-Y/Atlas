"""Atlas MCP extension layer (Wave 6).

Submodules are imported directly (``atlas.mcp.client``, ``atlas.mcp.oauth``,
``atlas.mcp.transport``, ``atlas.mcp.manager``, ...). This package intentionally
re-exports nothing at import time so the deferred MCP startup path in
``atlas.server`` keeps its lazy-import contract.
"""