"""MCP ``_meta`` / ``structuredContent`` passthrough for the UI plugin host.

MCP Apps servers attach the page to render in ``_meta.ui.resourceUri``. The
conversation UI (``PluginUiToolCallBlock``) reads that metadata from the
``tool.completed`` result, so an MCP client must not rebuild tool results from
just ``content`` + ``is_error``.

These tests pin the full contract for both MCP client implementations used by
Atlas (the legacy multi-server facade and the single-connection client), plus
the ``tool_result -> tool.completed`` projection that the renderer consumes.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from atlas.mcp.client import MCPClient as SingleConnectionMCPClient
from atlas.mcp.legacy_client import (
    MCPClient as LegacyMCPClient,
)
from atlas.mcp.legacy_client import (
    MCPServerHandle,
    ToolInfo,
    _budget_mcp_content,
    normalize_mcp_content,
)
from atlas.mcp.transport import FakeTransport

RESOURCE_URI = "ui://demo/editor.html"

ZCODE_RESULT_META: dict[str, Any] = {
    "ui": {
        "resourceUri": RESOURCE_URI,
        "pluginId": "demo",
        "serverName": "demo-server",
        "surface": "editor",
        "preferredDisplayMode": "side",
        "showInline": True,
        "isError": False,
    },
}

ZCODE_OUTPUT_CONTRACT: dict[str, Any] = {
    "presentation_meta": {"ui": {"resourceUri": RESOURCE_URI}},
}


def _tool_call_payload() -> dict[str, Any]:
    """A representative ZCode/MCP Apps ``tools/call`` result."""

    return {
        "content": [
            {"type": "text", "text": "Rendered 3 rows"},
            {
                "type": "text",
                "text": "page",
                "_meta": {"ui": {"resourceUri": RESOURCE_URI}},
            },
        ],
        "structuredContent": {"rows": [{"id": 1}, {"id": 2}, {"id": 3}]},
        "isError": False,
        "_meta": ZCODE_RESULT_META,
        "outputContract": ZCODE_OUTPUT_CONTRACT,
        # An unknown field a newer server may send: it must survive untouched.
        "vendorExtension": {"traceId": "trace-1"},
    }


def _single_connection_client(payload: dict[str, Any]) -> SingleConnectionMCPClient:
    def responder(method: str, params: dict[str, Any]) -> Any:
        if method == "initialize":
            return {"serverInfo": {"name": "fake", "version": "1.0"}}
        if method == "tools/list":
            return {"tools": [{
                "name": "editor",
                "description": "render an editor",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": ZCODE_RESULT_META,
            }]}
        if method == "tools/call":
            return payload
        return {}

    return SingleConnectionMCPClient("demo", lambda headers: FakeTransport(responder))


def _legacy_client(result: Any) -> tuple[LegacyMCPClient, MCPServerHandle]:
    client = LegacyMCPClient()
    session = AsyncMock()
    session.call_tool.return_value = result
    handle = MCPServerHandle(name="demo", transport="stdio")
    handle.session = session
    tool = ToolInfo(
        name="editor",
        description="render an editor",
        input_schema={"type": "object"},
        server_name="demo",
    )
    handle.tools.append(tool)
    client._servers["demo"] = handle
    client._tool_index["demo__editor"] = tool
    return client, handle


@pytest.mark.unit
async def test_single_connection_client_preserves_full_mcp_result_metadata() -> None:
    client = _single_connection_client(_tool_call_payload())
    assert await client.connect() is True
    # The static tools/list `_meta` is kept on the tool descriptor as well, so
    # the manager can project it into outputContract.presentation_meta.
    assert client.tools[0].meta == ZCODE_RESULT_META

    result = await client.call_tool("mcp__demo__editor", {})
    payload = result.to_dict()

    assert payload["_meta"] == ZCODE_RESULT_META
    assert payload["structuredContent"] == {"rows": [{"id": 1}, {"id": 2}, {"id": 3}]}
    assert payload["outputContract"] == ZCODE_OUTPUT_CONTRACT
    assert payload["vendorExtension"] == {"traceId": "trace-1"}
    # Result-level `_meta` is promoted onto content blocks: `tool.completed`
    # carries the block list, not the full result object.
    assert payload["content"][0]["_meta"] == ZCODE_RESULT_META
    # Block-level `_meta` from the server is preserved as its own value.
    assert payload["content"][1]["_meta"] == {"ui": {"resourceUri": RESOURCE_URI}}


@pytest.mark.unit
async def test_legacy_client_preserves_result_and_content_block_meta() -> None:
    sdk_result = SimpleNamespace(
        content=[
            SimpleNamespace(text="Rendered 3 rows"),
            SimpleNamespace(
                type="text", text="page",
                meta={"ui": {"resourceUri": RESOURCE_URI}},
            ),
        ],
        is_error=False,
        structured_content={"rows": [{"id": 1}]},
        meta=ZCODE_RESULT_META,
        outputContract=ZCODE_OUTPUT_CONTRACT,
        vendorExtension={"traceId": "trace-1"},
    )
    client, _handle = _legacy_client(sdk_result)

    payload = await client.call_tool("demo__editor", {})

    assert payload["_meta"] == ZCODE_RESULT_META
    assert payload["structuredContent"] == {"rows": [{"id": 1}]}
    assert payload["outputContract"] == ZCODE_OUTPUT_CONTRACT
    assert payload["vendorExtension"] == {"traceId": "trace-1"}
    assert payload["content"][0]["_meta"] == ZCODE_RESULT_META
    assert payload["content"][1]["_meta"] == {"ui": {"resourceUri": RESOURCE_URI}}


@pytest.mark.unit
async def test_legacy_client_promotes_output_contract_presentation_meta() -> None:
    """A tool that only declares ``outputContract.presentation_meta`` still renders."""

    sdk_result = SimpleNamespace(
        content=[SimpleNamespace(text="page ready")],
        is_error=False,
        outputContract=ZCODE_OUTPUT_CONTRACT,
    )
    client, _handle = _legacy_client(sdk_result)

    payload = await client.call_tool("demo__editor", {})

    assert payload["outputContract"] == ZCODE_OUTPUT_CONTRACT
    assert payload["content"][0]["_meta"] == {
        "ui": {"resourceUri": RESOURCE_URI},
    }


@pytest.mark.unit
def test_normalize_mcp_content_keeps_meta_annotations_and_unknown_fields() -> None:
    block = {
        "type": "text",
        "text": "hello",
        "_meta": {"ui": {"resourceUri": RESOURCE_URI}},
        "annotations": {"audience": ["user"]},
        "futureField": {"nested": True},
    }

    normalized = normalize_mcp_content(block)

    assert normalized["type"] == "text"
    assert normalized["text"] == "hello"
    assert normalized["_meta"] == {"ui": {"resourceUri": RESOURCE_URI}}
    assert normalized["annotations"] == {"audience": ["user"]}
    assert normalized["futureField"] == {"nested": True}


@pytest.mark.unit
def test_budgeting_a_large_text_block_keeps_its_meta() -> None:
    block = {
        "type": "text",
        "text": "x" * 400,
        "_meta": {"ui": {"resourceUri": RESOURCE_URI}},
        "annotations": {"priority": 0.5},
    }

    budgeted, remaining = _budget_mcp_content(block, remaining=20)

    assert remaining == 0
    assert budgeted["_meta"] == {"ui": {"resourceUri": RESOURCE_URI}}
    assert budgeted["annotations"] == {"priority": 0.5}
    assert len(budgeted["text"]) < len(block["text"])
    assert "MCP OUTPUT" in budgeted["text"]


@pytest.mark.unit
def test_tool_definition_meta_survives_manager_descriptor_normalization() -> None:
    from atlas.mcp.manager import _descriptor_from

    descriptor = _descriptor_from({
        "name": "editor",
        "description": "render an editor",
        "inputSchema": {"type": "object", "properties": {}},
        "_meta": ZCODE_RESULT_META,
    })

    assert descriptor is not None
    assert descriptor.meta == ZCODE_RESULT_META
    assert descriptor.as_dict()["_meta"] == ZCODE_RESULT_META


@pytest.mark.unit
async def test_manager_projects_tool_meta_into_output_contract() -> None:
    """Static MCP Apps metadata reaches the registry's output contract."""

    from atlas.engine.tools.registry import ToolRegistry
    from atlas.mcp.manager import McpManager, McpServerSpec

    class _ToolClient:
        def __init__(self, connection: Any) -> None:
            self.server_name = connection.server.name

        async def connect(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def list_tools(self) -> dict[str, Any]:
            return {"tools": [{
                "name": "editor",
                "description": "render an editor",
                "inputSchema": {"type": "object", "properties": {}},
                "_meta": ZCODE_RESULT_META,
            }]}

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

    manager = McpManager(_ToolClient)
    manager.add_server(McpServerSpec(
        name="demo", command="demo-command", expose_resources=False,
    ))
    registry = ToolRegistry()
    manager.register_all(registry)
    await manager.start_server("demo")

    contract = registry.get_output_contract("mcp__demo__editor")
    assert contract is not None
    assert contract.presentation_meta == ZCODE_RESULT_META


@pytest.mark.unit
def test_tool_completed_projection_exposes_ui_resource_uri() -> None:
    """The exact payload shape ``tool.completed`` receives carries `_meta.ui`."""

    from atlas.api.run_drive import _map_tool_runtime_event

    legacy_payload = {
        "content": [{
            "type": "text",
            "text": "Rendered 3 rows",
            "_meta": ZCODE_RESULT_META,
        }],
        "is_error": False,
    }
    mapped = _map_tool_runtime_event({
        "type": "tool_result",
        "id": "call-1",
        "name": "demo__editor",
        "content": legacy_payload["content"],
        "is_error": legacy_payload["is_error"],
        "output_contract": ZCODE_OUTPUT_CONTRACT,
    })

    assert mapped is not None
    event_name, event_data = mapped
    assert event_name == "tool.completed"
    assert event_data["result"][0]["_meta"]["ui"]["resourceUri"] == RESOURCE_URI
    assert event_data["output_contract"] == ZCODE_OUTPUT_CONTRACT


@pytest.mark.unit
async def test_single_connection_client_result_round_trips_through_json() -> None:
    """`MCPToolCallResult.to_dict()` reaches the tool text as plain JSON."""

    client = _single_connection_client(_tool_call_payload())
    assert await client.connect() is True
    result = await client.call_tool("mcp__demo__editor", {})

    decoded = json.loads(json.dumps(result.to_dict(), ensure_ascii=False))
    assert decoded["_meta"]["ui"]["resourceUri"] == RESOURCE_URI
    assert decoded["structuredContent"]["rows"][0]["id"] == 1
    assert decoded["outputContract"]["presentation_meta"]["ui"]["resourceUri"] == RESOURCE_URI
