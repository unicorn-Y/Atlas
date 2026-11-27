"""Read and revoke locally persisted workspace rule trust.

These routes only update the trust registry. Runtime approval events remain
owned by ``run_drive`` and are not created, answered, or modified here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from fastapi import APIRouter, HTTPException

router = APIRouter()

_MCP_TRUST_PREFIX = "mcp-server-trust::"


def _mcp_server_trust_key(root: str, server_key: str) -> str:
    """Namespaced entry in the existing workspace trust store.

    MCP trust is informational project consent; it deliberately does not turn
    on the broader workspace rule-loading trust bit.
    """
    if not server_key or len(server_key) > 255 or any(ord(char) < 32 for char in server_key):
        raise HTTPException(status_code=400, detail="MCP server_key 无效。")
    return f"{_MCP_TRUST_PREFIX}{root}::{quote(server_key, safe='')}"


def _server() -> Any:
    import atlas.server

    return atlas.server


def _local_root_key(root: str) -> str:
    """Return the same canonical key used by local workspace rule loading."""
    if not root or "://" in root or root.startswith(("\\\\", "//")):
        raise HTTPException(status_code=400, detail="只支持本机绝对工作区路径。")
    try:
        path = Path(root).expanduser()
        if not path.is_absolute():
            raise HTTPException(status_code=400, detail="工作区路径必须是本机绝对路径。")
        return str(path.resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="工作区路径无效。") from exc


@router.get("/api/workspace/security/trust")
async def get_local_workspace_trust(root: str) -> dict[str, Any]:
    """Report whether one canonical local workspace root is trusted."""
    root_key = _local_root_key(root)
    trusted = bool(_server()._workspace_trust().get(root_key, False))
    return {"root": root_key, "trusted": trusted}


@router.delete("/api/workspace/security/trust")
async def revoke_local_workspace_trust(root: str) -> dict[str, Any]:
    """Revoke future rule loading for one local workspace root only."""
    root_key = _local_root_key(root)
    trust = _server()._workspace_trust()
    revoked = bool(trust.get(root_key, False))
    if revoked:
        # Reuse the canonical atomic persistence helper used by runtime consent.
        # This does not resolve or answer any pending rules.trust_required event.
        _server()._set_workspace_trusted(root_key, False)
    return {"root": root_key, "trusted": False, "revoked": revoked}


@router.get("/api/workspace/security/mcp-trust")
async def get_workspace_mcp_trust(root: str, server_key: str | None = None) -> dict[str, Any]:
    """Read project-scoped MCP server trust summaries from workspace trust."""
    root_key = _local_root_key(root)
    trust = _server()._workspace_trust()
    if server_key is not None:
        key = _mcp_server_trust_key(root_key, server_key)
        return {"workspace": root_key, "server_key": server_key, "trusted": bool(trust.get(key, False))}
    prefix = f"{_MCP_TRUST_PREFIX}{root_key}::"
    servers = [
        {"server_key": unquote(key[len(prefix):]), "trusted": bool(value)}
        for key, value in trust.items()
        if key.startswith(prefix)
    ]
    return {"workspace": root_key, "servers": sorted(servers, key=lambda item: item["server_key"].casefold())}


@router.put("/api/workspace/security/mcp-trust")
async def set_workspace_mcp_trust(root: str, server_key: str, trusted: bool) -> dict[str, Any]:
    """Record or revoke trust for one server in one workspace."""
    root_key = _local_root_key(root)
    key = _mcp_server_trust_key(root_key, server_key)
    _server()._set_workspace_trusted(key, trusted)
    return {"workspace": root_key, "server_key": server_key, "trusted": trusted}


@router.delete("/api/workspace/security/mcp-trust")
async def revoke_workspace_mcp_trust(root: str, server_key: str) -> dict[str, Any]:
    root_key = _local_root_key(root)
    key = _mcp_server_trust_key(root_key, server_key)
    trust = _server()._workspace_trust()
    revoked = bool(trust.get(key, False))
    if revoked:
        _server()._set_workspace_trusted(key, False)
    return {"workspace": root_key, "server_key": server_key, "trusted": False, "revoked": revoked}
