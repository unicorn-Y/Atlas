from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import workspace_trust_settings_router as trust_router
from atlas.api import mcp_router
from atlas.mcp.client import MCPClient, MCPServerSpec, ReconnectPolicy
from atlas.mcp.transport import FakeTransport


class _TransportFactory:
    def __init__(self, transport: FakeTransport):
        self.transport = transport
        self.calls = 0

    def __call__(self, _headers):
        self.calls += 1
        return self.transport


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_trust_is_scoped_to_workspace_and_server(monkeypatch, tmp_path: Path):
    workspace_a = tmp_path / "project-a"
    workspace_b = tmp_path / "project-b"
    workspace_a.mkdir()
    workspace_b.mkdir()
    trust: dict[str, bool] = {}
    writes: list[tuple[str, bool]] = []

    server = SimpleNamespace(
        _workspace_trust=lambda: trust.copy(),
        _set_workspace_trusted=lambda key, value: (trust.__setitem__(key, value), writes.append((key, value))),
    )
    monkeypatch.setattr(trust_router, "_server", lambda: server)

    stored = await trust_router.set_workspace_mcp_trust(
        root=str(workspace_a), server_key="files", trusted=True,
    )
    assert stored == {"workspace": str(workspace_a.resolve()), "server_key": "files", "trusted": True}
    assert (await trust_router.get_workspace_mcp_trust(
        root=str(workspace_a), server_key="files",
    ))["trusted"] is True
    assert (await trust_router.get_workspace_mcp_trust(
        root=str(workspace_a), server_key="other",
    ))["trusted"] is False
    assert (await trust_router.get_workspace_mcp_trust(
        root=str(workspace_b), server_key="files",
    ))["trusted"] is False
    assert (await trust_router.get_workspace_mcp_trust(root=str(workspace_a)))["servers"] == [
        {"server_key": "files", "trusted": True},
    ]

    revoked = await trust_router.revoke_workspace_mcp_trust(
        root=str(workspace_a), server_key="files",
    )
    assert revoked["revoked"] is True
    assert writes[-1][1] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_trust_does_not_grant_general_workspace_trust(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    trust: dict[str, bool] = {}
    server = SimpleNamespace(
        _workspace_trust=lambda: trust.copy(),
        _set_workspace_trusted=lambda key, value: trust.__setitem__(key, value),
    )
    monkeypatch.setattr(trust_router, "_server", lambda: server)

    await trust_router.set_workspace_mcp_trust(
        root=str(workspace), server_key="build", trusted=True,
    )

    assert trust.get(str(workspace.resolve())) is None
    assert len(trust) == 1
    assert next(iter(trust)).startswith("mcp-server-trust::")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_router_exposes_project_server_trust_without_interception(monkeypatch, tmp_path: Path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    trust: dict[str, bool] = {}
    server = SimpleNamespace(
        _workspace_trust=lambda: trust.copy(),
        _set_workspace_trusted=lambda key, value: trust.__setitem__(key, value),
    )
    monkeypatch.setattr(trust_router, "_server", lambda: server)
    manager = SimpleNamespace(get_server=lambda name: {"name": name} if name == "files" else None)
    services = SimpleNamespace(mcp_manager=manager)

    result = await mcp_router.set_mcp_workspace_trust(
        services, "files", mcp_router.McpWorkspaceTrustBody(workspace=str(workspace), trusted=True),
    )
    assert result["trusted"] is True
    result = await mcp_router.get_mcp_workspace_trust(
        services, "files", workspace=str(workspace),
    )
    assert result["server_key"] == "files"
    assert result["trusted"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mcp_client_reuses_healthy_session_and_reports_diagnostic_state():
    def respond(method, _params):
        if method == "initialize":
            return {"serverInfo": {"name": "test-server"}}
        if method == "tools/list":
            return {"tools": []}
        raise AssertionError(f"unexpected method: {method}")

    transport = FakeTransport(respond)
    factory = _TransportFactory(transport)
    client = MCPClient(
        "test-server", factory, spec=MCPServerSpec(name="test-server"),
        reconnect=ReconnectPolicy(enabled=False),
    )

    assert await client.connect() is True
    assert await client.connect() is True
    status = client.status.to_dict()
    assert factory.calls == 1
    assert transport.start_count == 1
    assert status["state"] == "ready"
    assert status["healthy"] is True
    assert status["last_error"] is None
    await client.close()
