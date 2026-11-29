"""Expanded MCP failure taxonomy, plugin attribution and official MCP status."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.api.app_services import AppServices
from atlas.api.mcp_router import list_mcp_servers, mcp_official_status
from atlas.mcp.diagnostics import (
    FAILURE_KINDS,
    classify_failure_kind,
    diagnose_failure,
    failure_fields,
)
from atlas.mcp.official import OfficialMcpRegistry, official_mcp_status

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"code": "mcp.config_invalid", "message": "bad"}, "config_invalid"),
        ({"code": "mcp.runtime_unavailable", "message": "down"}, "runtime_unavailable"),
        ({"message": "process failed to start"}, "process_start_failed"),
        ({"message": "connection timeout"}, "timeout"),
        ({"message": "protocol negotiation failed"}, "protocol_negotiation_failed"),
        ({"message": "unexpected disconnect"}, "unexpected_disconnect"),
        ({"code": "official_origin_untrusted", "message": "origin"}, "official_origin_untrusted"),
        ({"code": "mcp.not_authenticated", "message": "login"}, "not_authenticated"),
        ({"message": "coding_plan_required"}, "coding_plan_required"),
        ({"status_code": 404, "message": "gone"}, "server_not_found"),
        ({"status_code": 503, "message": "later"}, "server_unavailable"),
        ({"status_code": 429, "message": "slow down"}, "rate_limited"),
        ({"status_code": 500, "message": "boom"}, "server_internal_error"),
        ({"code": "mcp.status_unavailable", "message": "unknown"}, "status_unavailable"),
    ],
)
def test_expanded_failure_vocabulary(value: Any, expected: str) -> None:
    assert expected in FAILURE_KINDS
    assert classify_failure_kind(value) == expected


def test_connection_timeout_uses_the_request_phase() -> None:
    assert classify_failure_kind(TimeoutError("timed out"), phase="connect") == "connection_timeout"
    assert classify_failure_kind(TimeoutError("timed out")) == "timeout"


def test_server_request_id_is_kept_separate_from_jsonrpc_id() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32603, "message": "boom"},
        "headers": {"x-request-id": "http-abc-9"},
    }
    diagnostic = diagnose_failure(payload, plugin_id="demo-plugin")
    assert diagnostic.request_id == "7"
    assert diagnostic.server_request_id == "http-abc-9"
    assert diagnostic.plugin_id == "demo-plugin"
    fields = failure_fields(payload)
    assert fields["request_id"] == "7"
    assert fields["server_request_id"] == "http-abc-9"
    assert "plugin_id" not in fields


class _FakeManager:
    def status(self) -> dict[str, Any]:
        return {
            "context": {"profile": "default"},
            "servers": [
                {"name": "plugin-notes", "state": "failed", "error": {"code": "mcp.server_unavailable", "message": "down"}},
                {"name": "healthy", "state": "running"},
            ],
        }

    def status_for(self, name: str) -> dict[str, Any]:
        return next(row for row in self.status()["servers"] if row["name"] == name)


class _FakeRuntime:
    def discover(self, workspace: str | None = None) -> list[dict[str, Any]]:
        return [{
            "name": "notes-plugin",
            "enabled": True,
            "loaded": True,
            "mcp_servers": ["plugin-notes", "declared-only"],
        }]


def test_manager_rows_are_attributed_to_the_declaring_plugin() -> None:
    services = AppServices(mcp_manager=_FakeManager(), plugin_runtime=_FakeRuntime())
    listed = asyncio.run(list_mcp_servers(services))

    rows = {row["name"]: row for row in listed["servers"]}
    assert rows["plugin-notes"]["plugin_id"] == "notes-plugin"
    assert rows["plugin-notes"]["failure_kind"] == "server_unavailable"
    assert "plugin_id" not in rows["healthy"]
    assert [row["name"] for row in listed["plugin_servers"]] == ["declared-only"]
    assert listed["plugin_servers"][0]["plugin_id"] == "notes-plugin"


def test_official_mcp_is_explicitly_not_applicable_by_default() -> None:
    status = official_mcp_status(SimpleNamespace(get=lambda *_args, **_kwargs: None))
    assert status["supported"] is False
    assert status["applicability"] == "not_applicable"
    assert status["servers"] == []
    routed = asyncio.run(mcp_official_status())
    assert routed["supported"] is False


def test_configured_official_registry_trusts_only_declared_origins() -> None:
    config = SimpleNamespace(get=lambda key, default=None: {
        "trusted_origins": ["https://mcp.example.com"],
        "servers": {
            "image_search": {
                "url": "https://mcp.example.com/image",
                "credential_env": "OFFICIAL_MCP_TOKEN",
                "entitlement": "coding_plan",
            },
        },
    } if key == "mcp.official" else default)
    registry = OfficialMcpRegistry.from_config(config)
    assert registry.supported is True
    assert registry.is_trusted_origin("https://mcp.example.com/v1")
    assert not registry.is_trusted_origin("https://evil.example.com/v1")
    headers = registry.resolve_headers("image_search", environ={"OFFICIAL_MCP_TOKEN": "tok"})
    assert headers == {"Authorization": "Bearer tok"}
    with pytest.raises(Exception) as missing:
        registry.resolve_headers("image_search", environ={})
    assert getattr(missing.value, "failure_kind") == "not_authenticated"
    with pytest.raises(Exception) as entitlement:
        registry.resolve_headers("image_search", environ={"OFFICIAL_MCP_TOKEN": "tok"}, entitled=False)
    assert getattr(entitlement.value, "failure_kind") == "coding_plan_required"
