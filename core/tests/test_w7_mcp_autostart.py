"""A2: MCP manager production auto-mount, resource bridge, and ``/api/mcp``.

Unit-only: fake transports/clients and an in-memory registry, no process, no
socket. The real stdio smoke lives in Wave 6's gate artifacts; this file proves
the wiring that was missing there (configuration -> manager -> registry ->
resource notifications -> HTTP management surface).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.mcp.manager import McpManager, McpOwnerContext
from atlas.mcp.startup import (
    McpResourceEventBridge,
    autostart_mcp_manager,
    load_server_specs,
    manager_autostart_enabled,
)


class FakeRegistry:
    """The small ToolRegistry surface McpManager registers through."""

    def __init__(self) -> None:
        self.entries: dict[str, Any] = {}

    def register(self, name: str, toolset: str, schema: dict, handler: Any, **kwargs: Any) -> None:
        self.entries[name] = SimpleNamespace(
            name=name, toolset=toolset, schema=schema, handler=handler, **kwargs,
        )

    def snapshot_registration(self, name: str, scope: str | None = None) -> Any:
        return self.entries.get(name)

    def get_entry(self, name: str, scope: str | None = None) -> Any:
        return self.entries.get(name)

    def restore_registration(
        self, name: str, entry: Any, _old: Any, scope: str | None = None,
    ) -> bool:
        if self.entries.get(name) is entry:
            self.entries.pop(name, None)
            return True
        return False

    def get_all_tool_names(self) -> list[str]:
        return sorted(self.entries)


class FakeClient:
    """Duck-typed MCP client used by the manager's injected factory."""

    def __init__(self, server: str, *, tools: list[str] | None = None, fail: bool = False) -> None:
        self.server = server
        self.fail = fail
        self.tools = tools or ["echo", "wipe"]
        self.handler: Any = None
        self.connected = False
        self.closed = False

    async def connect(self) -> None:
        if self.fail:
            raise RuntimeError("boom")
        self.connected = True

    async def close(self) -> None:
        self.closed = True

    async def list_tools(self) -> dict[str, Any]:
        return {
            "tools": [
                {
                    "name": name,
                    "description": f"{name} tool",
                    "inputSchema": {"type": "object", "properties": {}},
                    "annotations": {"readOnlyHint": name == "echo"},
                }
                for name in self.tools
            ]
        }

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        return f"{name}:{arguments}"

    async def list_resources(self, cursor: str | None = None) -> dict[str, Any]:
        return {"resources": [{"uri": "res://one", "name": "one"}]}

    async def list_resource_templates(self, cursor: str | None = None) -> dict[str, Any]:
        return {"resourceTemplates": []}

    async def read_resource(self, uri: str) -> dict[str, Any]:
        return {"contents": [{"uri": uri, "text": "payload"}]}

    def set_resource_change_handler(self, handler: Any) -> None:
        self.handler = handler

    def fire_resource(self, uri: str | None) -> None:
        assert self.handler is not None, "manager did not install the resource handler"
        self.handler(uri)


def _factory(connection: Any) -> FakeClient:
    if connection.name == "bad":
        raise RuntimeError("bad server refused to start")
    return FakeClient(connection.name)


def _config(**servers: Any) -> dict[str, Any]:
    return {"tools": {"servers": dict(servers)}}


@pytest.mark.unit
def test_load_server_specs_reads_legacy_table_and_filters() -> None:
    config = {
        "tools": {
            "auto_start": ["alpha", "credless"],
            "servers": {
                "alpha": {
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "alpha"],
                    "tool_allow": ["read_*"],
                    "tool_deny": ["wipe"],
                },
                "beta": {"transport": "stdio", "command": "beta"},
                "remote": {"url": "https://example.test/mcp"},
                "credless": {
                    "transport": "stdio",
                    "command": "credless",
                    "env": {"DEMO_TOKEN": ""},
                },
                "broken": "not-a-table",
            },
        }
    }
    loaded = load_server_specs(config)
    by_name = {spec.name: spec for spec in loaded.specs}
    assert set(by_name) == {"alpha", "beta", "remote", "credless"}
    assert by_name["alpha"].allowed_tools == ("read_*",)
    assert by_name["alpha"].denied_tools == ("wipe",)
    assert by_name["beta"].enabled is False
    assert loaded.skipped["beta"] == "not_in_auto_start"
    assert by_name["remote"].transport == "http"
    assert by_name["credless"].enabled is False
    assert loaded.skipped["credless"].startswith("missing_credentials:")
    assert "broken" in loaded.skipped


@pytest.mark.unit
def test_autostart_starts_servers_registers_tools_and_installs_bridge() -> None:
    services = SimpleNamespace(mcp_manager=None)
    registry = FakeRegistry()
    config = _config(mock={"transport": "stdio", "command": "mock"})

    async def scenario():
        report = await autostart_mcp_manager(
            services, config=config, registry=registry, client_factory=_factory,
        )
        manager = services.mcp_manager
        assert isinstance(manager, McpManager)
        assert report.started["mock"]["state"] == "running"
        assert "mcp__mock__echo" in registry.entries
        assert "mcp__mock__wipe" in registry.entries
        assert report.bridge_installed is True
        assert isinstance(manager.resource_change_handler, McpResourceEventBridge)

        received: list[Any] = []
        manager.subscribe_resource("mock", "res://one", received.append)
        client = manager.status_for("mock")
        assert client["resource_change_handler"] is True

        # The client's notification hook is the manager callback; firing it
        # must reach both the per-URI subscriber and the startup bridge ring.
        live = manager._servers["mock"].client
        live.fire_resource("res://one")
        assert [item.uri for item in received] == ["res://one"]
        bridge = manager.resource_change_handler
        events = bridge.recent()
        assert events[0]["server"] == "mock"
        assert events[0]["uri"] == "res://one"
        await manager.shutdown()
        return report

    import asyncio

    report = asyncio.run(scenario())
    assert report.failed == {}


@pytest.mark.unit
def test_autostart_degrades_one_broken_server_without_raising() -> None:
    services = SimpleNamespace(mcp_manager=None)
    registry = FakeRegistry()
    config = _config(good={"transport": "stdio", "command": "good"},
                     bad={"transport": "stdio", "command": "bad"})

    async def scenario():
        report = await autostart_mcp_manager(
            services, config=config, registry=registry, client_factory=_factory,
        )
        assert report.started["good"]["state"] == "running"
        assert "bad" in report.failed
        assert "mcp__good__echo" in registry.entries
        assert not any(name.startswith("mcp__bad__") for name in registry.entries)
        await services.mcp_manager.shutdown()
        return report

    import asyncio

    report = asyncio.run(scenario())
    assert report.error is None


@pytest.mark.unit
def test_autostart_reuses_an_existing_manager() -> None:
    existing = McpManager(_factory, context=McpOwnerContext(owner="local"))
    services = SimpleNamespace(mcp_manager=existing)
    registry = FakeRegistry()
    config = _config(mock={"transport": "stdio", "command": "mock"})

    async def scenario():
        report = await autostart_mcp_manager(
            services, config=config, registry=registry, client_factory=_factory,
        )
        assert services.mcp_manager is existing
        await existing.shutdown()
        return report

    import asyncio

    report = asyncio.run(scenario())
    assert report.started["mock"]["state"] == "running"


@pytest.mark.unit
def test_autostart_respects_explicit_disable() -> None:
    services = SimpleNamespace(mcp_manager=None)
    config = {"mcp": {"manager": {"enabled": False}},
              "tools": {"servers": {"mock": {"command": "mock"}}}}
    assert manager_autostart_enabled(config) is False

    import asyncio

    report = asyncio.run(
        autostart_mcp_manager(services, config=config, client_factory=_factory)
    )
    assert report.enabled is False
    assert report.specs == 0
    assert services.mcp_manager is None


@pytest.mark.unit
def test_mcp_management_routes_list_status_tools_and_reconnect() -> None:
    from atlas.api.mcp_router import router as mcp_router

    services = AppServices()
    registry = FakeRegistry()
    config = _config(mock={"transport": "stdio", "command": "mock"})

    async def boot():
        await autostart_mcp_manager(
            services, config=config, registry=registry, client_factory=_factory,
        )

    import asyncio

    asyncio.run(boot())
    app = FastAPI()
    app.state.services = services
    app.include_router(mcp_router)
    client = TestClient(app)

    listing = client.get("/api/mcp/manager/servers")
    assert listing.status_code == 200
    body = listing.json()
    assert body["count"] == 1
    assert body["servers"][0]["name"] == "mock"

    status = client.get("/api/mcp/manager/status")
    assert status.status_code == 200
    assert status.json()["servers"][0]["state"] == "running"

    tools = client.get("/api/mcp/manager/servers/mock/tools")
    assert tools.status_code == 200
    assert "echo" in tools.json()["tools"]

    missing = client.get("/api/mcp/manager/servers/nope")
    assert missing.status_code == 404

    reconnected = client.post("/api/mcp/manager/servers/mock/restart")
    assert reconnected.status_code == 200
    assert reconnected.json()["state"] == "running"

    # A resource push reaches the bridge ring and the management read surface.
    live = services.mcp_manager._servers["mock"].client
    live.fire_resource("res://two")
    events = client.get("/api/mcp/manager/events")
    assert events.status_code == 200
    assert events.json()["events"][0]["uri"] == "res://two"

    asyncio.run(services.mcp_manager.shutdown())

class NotifyingTransport:
    """Transport with the optional notification hook the client adapts to."""

    def __init__(self) -> None:
        self.handler: Any = None
        self.started = False
        self.closed = False

    async def start(self) -> None:
        self.started = True

    async def request(self, method: str, params: Any = None) -> Any:
        if method == "initialize":
            return {"protocolVersion": "2025-06-18", "capabilities": {}, "serverInfo": {}}
        if method == "tools/list":
            return {"tools": []}
        return {}

    async def close(self) -> None:
        self.closed = True

    def set_notification_handler(self, handler: Any) -> None:
        self.handler = handler

    def push(self, message: Any) -> None:
        assert callable(self.handler)
        self.handler(message)


@pytest.mark.unit
def test_mcp_client_bridges_server_resource_notifications() -> None:
    """MCPClient installs the transport notification hook and decodes URIs."""
    import asyncio

    from atlas.mcp.client import MCPClient

    transport = NotifyingTransport()
    client = MCPClient("mock", lambda headers: transport, connect_timeout=2.0)
    received: list[str | None] = []
    client.set_resource_change_handler(received.append)

    async def scenario() -> None:
        ready = await client.connect()
        assert ready is True or await client.wait_ready(timeout=1.0)
        assert client.resource_change_handler_installed is True
        transport.push({
            "method": "notifications/resources/updated",
            "params": {"uri": "res://changed"},
        })
        transport.push({"method": "notifications/resources/list_changed", "params": {}})
        transport.push({"method": "notifications/tools/list_changed", "params": {}})
        await asyncio.sleep(0)
        assert received == ["res://changed", None]
        await client.close()

    asyncio.run(scenario())


@pytest.mark.unit
def test_mcp_client_wraps_the_sdk_session_message_handler() -> None:
    """Without a transport hook the SDK session's handler is wrapped, not lost."""
    import asyncio
    from types import SimpleNamespace

    from atlas.mcp.client import MCPClient

    seen: list[tuple[str, Any]] = []

    async def default_handler(message: Any) -> None:
        seen.append(("default", message))

    class SessionTransport(NotifyingTransport):
        def __init__(self) -> None:
            super().__init__()
            self._session = SimpleNamespace(_message_handler=default_handler)

        def set_notification_handler(self, handler: Any) -> None:  # deliberately absent path
            raise AttributeError("no hook")

    transport = SessionTransport()
    client = MCPClient("mock", lambda headers: transport, connect_timeout=2.0)
    received: list[str | None] = []
    client.set_resource_change_handler(received.append)

    async def scenario() -> None:
        assert await client.connect()
        # setter raised, so the session wrapper path is used instead.
        assert client.resource_change_handler_installed is True
        await transport._session._message_handler({
            "method": "notifications/resources/updated",
            "params": {"uri": "res://sdk"},
        })
        assert received == ["res://sdk"]
        assert len(seen) == 1 and seen[0][0] == "default"
        await client.close()

    asyncio.run(scenario())
