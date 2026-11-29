"""Protocol generation negotiation, persistent catalog, alwaysLoad and official wiring."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from atlas.mcp.client import (
    AUTO_PROTOCOL_ALIASES,
    DEFAULT_PROTOCOL_VERSION,
    MCPClient,
)
from atlas.mcp.manager import McpServerSpec
from atlas.mcp.transport import FakeTransport
from atlas.mcp.tool_catalog import (
    ToolCatalogStore,
    build_tool_catalog,
    diff_tool_catalog,
    search_tool_catalog,
)

SERVER = "demo"


def _transport(*, discover: dict[str, Any] | None = None, version: str = DEFAULT_PROTOCOL_VERSION) -> FakeTransport:
    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "server/discover":
            if discover is None:
                raise RuntimeError("method not found")
            return discover
        if method == "initialize":
            return {"protocolVersion": version, "capabilities": {}, "serverInfo": {"name": "fake"}}
        if method == "tools/list":
            return {"tools": [
                {"name": "ping", "description": "ping", "inputSchema": {"type": "object"}},
                {"name": "paint", "description": "paint a chart", "inputSchema": {"type": "object"}},
            ]}
        raise RuntimeError(f"unexpected method {method}")

    return FakeTransport(responder)


class FakeCache:
    def __init__(self) -> None:
        self.entries: dict[str, dict[str, Any]] = {}
        self.writes = 0

    def latest(self, server: str) -> dict[str, Any] | None:
        return self.entries.get(server)

    def put(self, server: str, tools: list[dict[str, Any]], *, endpoint: str = "") -> dict[str, Any]:
        self.writes += 1
        self.entries[server] = {"tools": list(tools), "fingerprint": "fp", "cached_at": 1.0}
        return self.entries[server]


async def _wait_writes(cache: FakeCache) -> None:
    for _ in range(100):
        if cache.writes:
            return
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_auto_protocol_probes_discover_and_uses_newest_supported() -> None:
    transport = _transport(discover={"protocolVersion": "2026-07-28", "protocolVersions": ["2026-07-28", "2025-06-18"]}, version="2026-07-28")
    client = MCPClient(SERVER, lambda headers: transport, spec=McpServerSpec(name=SERVER, command="x", protocol_version="auto"))
    cache = FakeCache()
    client._schema_cache = cache

    assert await client.connect() is True

    assert transport.calls[0][0] == "server/discover"
    initialize = dict(transport.calls)["initialize"]
    assert initialize["protocolVersion"] == "2026-07-28"
    assert client.status.negotiated_protocol_version == "2026-07-28"
    await _wait_writes(cache)
    assert cache.writes == 1
    assert [row["name"] for row in client.cached_tools()] == ["ping", "paint"]
    await client.close()


@pytest.mark.asyncio
async def test_pinned_protocol_skips_discovery_and_old_servers_fall_back() -> None:
    transport = _transport(discover=None)
    client = MCPClient(SERVER, lambda headers: transport, spec=McpServerSpec(name=SERVER, command="x", protocol_version="2025-03-26"))
    client._schema_cache = FakeCache()

    assert await client.connect() is True
    assert [call[0] for call in transport.calls] == ["initialize", "tools/list"]
    assert dict(transport.calls)["initialize"]["protocolVersion"] == "2025-03-26"
    await client.close()


def test_protocol_aliases_are_explicit() -> None:
    assert {"auto", "latest"} <= AUTO_PROTOCOL_ALIASES


def test_tools_list_changed_notification_reaches_the_tool_handler() -> None:
    client = MCPClient(SERVER, lambda headers: FakeTransport(), spec=McpServerSpec(name=SERVER, command="x"))
    calls: list[str] = []
    client.set_tool_change_handler(lambda: calls.append("tools"))
    client._dispatch_server_notification({"method": "notifications/tools/list_changed", "params": {}})
    assert calls == ["tools"]


def _status(*, state: str = "ready", tools: list[str] | None = None, cached: list[str] | None = None, always: bool = False) -> dict[str, Any]:
    return {"servers": [{
        "name": "demo", "state": state, "always_load": always,
        "config": {"always_load": always},
        "tool_details": [
            {"name": name, "qualified_name": f"mcp__demo__{name}", "description": f"{name} tool",
             "read_only": False, "always_load": always}
            for name in (tools or [])
        ],
        "cached_tools": cached or [],
    }]}


def test_catalog_projects_live_and_cached_tools_with_always_load() -> None:
    catalog = build_tool_catalog(_status(tools=["ping"], cached=["paint"], always=True))
    rows = {row["name"]: row for row in catalog["tools"]}
    assert rows["ping"]["source"] == "live"
    assert rows["paint"]["source"] == "cache"
    assert all(row["always_load"] for row in rows.values())
    assert catalog["counts"] == {"tools": 2, "live": 1, "cached": 1, "always_load": 2, "servers": 1}

    assert [row["name"] for row in search_tool_catalog(catalog, "chart")] == []
    assert [row["name"] for row in search_tool_catalog(catalog, "paint")] == ["paint"]
    assert [row["name"] for row in search_tool_catalog(catalog, "ping", always_load_only=False)] == ["ping"]


def test_catalog_diff_announces_added_removed_and_changed() -> None:
    previous = build_tool_catalog(_status(tools=["ping"], always=False))
    current = build_tool_catalog(_status(tools=["ping", "paint"], always=True))
    announcement = diff_tool_catalog(previous, current)
    assert announcement["changed"] is True
    assert "mcp__demo__paint" in announcement["added"]
    assert "mcp__demo__ping" in announcement["changedTools"]
    assert diff_tool_catalog(current, current)["changed"] is False


def test_catalog_store_round_trips_and_tolerates_corruption(tmp_path) -> None:
    store = ToolCatalogStore(tmp_path)
    result = store.refresh(_status(tools=["ping"]))
    assert result["catalog"]["counts"]["tools"] == 1
    assert store.load()["tools"][0]["name"] == "ping"
    (tmp_path / "mcp-tool-catalog.json").write_text("{not json", encoding="utf-8")
    assert store.load() is None


def test_spec_accepts_always_load_and_rejects_non_boolean() -> None:
    spec = McpServerSpec(name="demo", command="x", always_load=True)
    assert spec.public_config()["always_load"] is True
    with pytest.raises(ValueError):
        McpServerSpec(name="demo", command="x", always_load="yes")  # type: ignore[arg-type]


def test_startup_parses_always_load_alias() -> None:
    from atlas.mcp.startup import load_server_specs

    class Config:
        def get(self, key: str, default=None):
            return {
                "tools.servers": {"demo": {"command": "x", "alwaysLoad": True}},
            }.get(key, default)

    loaded = load_server_specs(Config())
    assert loaded.specs[0].always_load is True


def test_official_section_becomes_manager_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    from atlas.mcp.official import configured_official_specs
    from atlas.mcp.startup import load_server_specs

    class Config:
        def get(self, key: str, default=None):
            return {
                "mcp.official": {
                    "trusted_origins": ["https://mcp.example.com"],
                    "servers": {
                        "image_search": {
                            "url": "https://mcp.example.com/image-search",
                            "credential_env": "ATLAS_TEST_OFFICIAL_TOKEN",
                            "entitlement": "coding_plan",
                        }
                    },
                },
            }.get(key, default)

    monkeypatch.setenv("ATLAS_TEST_OFFICIAL_TOKEN", "secret-token")
    monkeypatch.setenv("ATLAS_OFFICIAL_MCP_ENTITLED", "1")
    specs, skipped = configured_official_specs(Config())
    assert skipped == {}
    assert specs[0]["owner"] == "official"
    assert specs[0]["protocol_version"] == "auto"
    assert specs[0]["headers"] == {"Authorization": "Bearer secret-token"}

    loaded = load_server_specs(Config())
    official = next(spec for spec in loaded.specs if spec.name == "image_search")
    assert official.owner == "official"
    assert official.transport == "http"
    assert official.protocol_version == "auto"

    monkeypatch.delenv("ATLAS_TEST_OFFICIAL_TOKEN")
    _, skipped = configured_official_specs(Config())
    assert skipped == {"image_search": "not_authenticated"}

    monkeypatch.setenv("ATLAS_TEST_OFFICIAL_TOKEN", "secret-token")
    monkeypatch.setenv("ATLAS_OFFICIAL_MCP_ENTITLED", "0")
    _, skipped = configured_official_specs(Config())
    assert skipped == {"image_search": "coding_plan_required"}


def test_official_status_and_specs_never_leak_credentials() -> None:
    from atlas.mcp.official import official_mcp_status

    status = official_mcp_status()
    assert status["supported"] is False
    assert status["applicability"] == "not_applicable"
    assert "secret" not in json.dumps(status)