from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from atlas.api.mcp_resource_contract import McpAppToolCallRequest
from atlas.api.mcp_resources_lazy_router import call_mcp_app_tool
from atlas.api.mcp_resources_router import _checked_content, _ui_metadata


class _HtmlResource:
    uri = "ui://demo/app"
    mimeType = "text/html;profile=mcp-app"  # noqa: N815 - MCP SDK field name
    text = "<html><head></head><body>demo</body></html>"
    _meta = {
        "ui": {"csp": {
            "connectDomains": [
                "https://api.example.test", "https://bad.test/path", "javascript:alert(1)"
            ],
            "resourceDomains": ["https://cdn.example.test"],
        }},
    }


def test_ui_metadata_limits_to_valid_origins_and_recognizes_html_app() -> None:
    result, size = _checked_content(_HtmlResource(), _HtmlResource.uri, 0)
    assert size == len(_HtmlResource.text)
    assert result["ui"] == {
        "is_app": True,
        "diagnostic": None,
        "csp": {
            "connectDomains": ["https://api.example.test"],
            "resourceDomains": ["https://cdn.example.test"],
        },
    }


def test_ui_uri_with_wrong_mime_has_readable_diagnostic() -> None:
    result = _ui_metadata(SimpleNamespace(_meta={}), "ui://demo/app", "application/json")
    assert result["is_app"] is False
    assert "text/html" in result["diagnostic"]


def test_app_tool_endpoint_uses_manager_filtered_call() -> None:
    class Manager:
        async def call_tool(self, server: str, name: str, arguments: dict[str, object]) -> object:
            return {"server": server, "tool": name, "arguments": arguments}

    services = SimpleNamespace(mcp_manager=Manager())
    request = McpAppToolCallRequest(server_name="demo", name="search", arguments={"q": "x"})
    result = asyncio.run(call_mcp_app_tool(request, services))
    assert result == {
        "server_name": "demo", "name": "search",
        "result": {"server": "demo", "tool": "search", "arguments": {"q": "x"}},
    }


def test_app_tool_endpoint_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    class Manager:
        async def call_tool(self, *_args: object) -> object:
            await asyncio.sleep(1)

    services = SimpleNamespace(mcp_manager=Manager())
    request = McpAppToolCallRequest(server_name="demo", name="slow")
    from atlas.api import mcp_resources_lazy_router

    async def timeout(awaitable: object, *, timeout: float) -> object:
        close = getattr(awaitable, "close", None)
        if callable(close):
            close()
        raise TimeoutError

    monkeypatch.setattr(mcp_resources_lazy_router.asyncio, "wait_for", timeout)
    with pytest.raises(HTTPException) as error:
        asyncio.run(call_mcp_app_tool(request, services))
    assert error.value.status_code == 504
