"""Failure-type diagnostics for MCP connection/initialize/tools-list failures.

The normalization is a pure function of the exception/payload shape, so these
tests pin the vocabulary and the fail-closed boundary without spawning a
server: transport, auth, JSON-RPC protocol, timeout, permission, malformed
responses, and the request id carried by a JSON-RPC error.
"""

from __future__ import annotations

from typing import Any

import pytest

from atlas.api.app_services import AppServices
from atlas.api.mcp_router import get_mcp_server, list_mcp_servers, mcp_status
from atlas.mcp.diagnostics import (
    DETAIL_LIMIT,
    FAILURE_KINDS,
    classify_failure_kind,
    diagnose_failure,
    extract_request_id,
    failure_detail,
    failure_fields,
)

pytestmark = pytest.mark.unit


class _HttpStatusError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (ConnectionError("connection refused"), "transport"),
        (_HttpStatusError(401, "Unauthorized"), "auth"),
        (_HttpStatusError(403, "forbidden"), "auth"),
        (TimeoutError("request timed out"), "timeout"),
        (PermissionError("Permission denied"), "permission"),
        (FileNotFoundError("spawn failed: no such file"), "transport"),
        (RuntimeError("something odd happened"), "unknown"),
    ],
)
def test_typical_exception_shapes_map_to_the_closed_vocabulary(value: Any, expected: str) -> None:
    assert expected in FAILURE_KINDS
    assert classify_failure_kind(value) == expected


def test_auth_status_is_not_matched_inside_a_port_or_request_id() -> None:
    assert classify_failure_kind("connect failed: 127.0.0.1:4010 refused") == "transport"
    assert classify_failure_kind(
        {"message": "request 4012 failed", "code": "connection_error"},
    ) == "transport"


def test_json_rpc_error_is_protocol_and_keeps_its_request_id() -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 17,
        "error": {"code": -32601, "message": "Method not found"},
    }

    assert classify_failure_kind(payload) == "protocol"
    assert extract_request_id(payload) == "17"
    assert failure_fields(payload) == {
        "failure_kind": "protocol",
        "request_id": "17",
        "detail": "Method not found",
    }


def test_json_rpc_error_during_tools_list_is_tool_list() -> None:
    payload = {"jsonrpc": "2.0", "id": "rpc-9", "error": {"code": -32603, "message": "boom"}}

    assert classify_failure_kind(payload, phase="tools/list") == "tool_list"
    assert classify_failure_kind(
        {"code": "mcp.tool_flood", "message": "too many tools"},
    ) == "tool_list"
    assert extract_request_id(payload) == "rpc-9"


def test_malformed_payload_fails_closed_to_protocol() -> None:
    assert classify_failure_kind({"jsonrpc": "1.0", "result": [], "error": None}) == "protocol"
    assert classify_failure_kind("malformed response body: unexpected token <") == "protocol"
    assert classify_failure_kind(
        {"result": "not-a-list", "message": "invalid response"},
    ) == "protocol"


def test_unknown_shapes_fail_closed_to_unknown_without_raising() -> None:
    class Broken:
        def __str__(self) -> str:  # pragma: no cover - invoked indirectly
            raise RuntimeError("broken __str__")

    assert diagnose_failure(Broken()).failure_kind == "unknown"
    assert failure_fields({"foo": "bar"})["failure_kind"] == "unknown"
    assert failure_fields(None) == {}


def test_request_id_is_never_invented_from_an_arbitrary_id_attribute() -> None:
    exc = RuntimeError("connect failed")
    exc.id = 99  # type: ignore[attr-defined]
    assert extract_request_id(exc) is None
    assert extract_request_id({"message": "plain failure"}) is None


def test_detail_scrubs_credentials_and_truncates() -> None:
    secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
    detail = failure_detail({"message": f"upstream rejected {secret}"})
    assert secret not in detail

    bearer = failure_detail(
        {"message": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345"},
    )
    assert "abcdefghijklmnopqrstuvwxyz012345" not in bearer
    assert "Bearer" in bearer

    long_detail = failure_detail({"message": "x" * (DETAIL_LIMIT + 250)})
    assert len(long_detail) == DETAIL_LIMIT


def test_manager_start_error_payload_keeps_the_actionable_cause_type() -> None:
    fields = failure_fields(
        {
            "code": "mcp.start_failed",
            "message": "MCP server \"notes\" failed to start",
            "server": "notes",
            "cause_type": "TransportUnauthorizedError",
        }
    )

    assert fields["failure_kind"] == "auth"
    assert fields["detail"].startswith("TransportUnauthorizedError:")
    assert fields["request_id"] is None


class _FakeManager:
    def status(self) -> dict[str, Any]:
        return {
            "context": {"profile": "default"},
            "servers": [
                {"name": "healthy", "state": "running", "error": None},
                {
                    "name": "broken",
                    "state": "failed",
                    "error": {
                        "code": "mcp.start_failed",
                        "message": 'MCP server "broken" failed to start',
                        "cause_type": "TransportServerError",
                    },
                },
                {
                    "name": "jsonrpc",
                    "state": "failed",
                    "error": {"code": -32601, "message": "Method not found", "id": "req-9"},
                },
            ],
        }

    def status_for(self, name: str) -> dict[str, Any]:
        return next(row for row in self.status()["servers"] if row["name"] == name)


@pytest.mark.asyncio
async def test_status_routes_attach_failure_fields_only_to_failed_servers() -> None:
    services = AppServices(mcp_manager=_FakeManager())

    listed = await list_mcp_servers(services)
    rows = {row["name"]: row for row in listed["servers"]}
    assert "failure_kind" not in rows["healthy"]
    assert rows["broken"]["failure_kind"] == "transport"
    assert rows["jsonrpc"]["failure_kind"] == "protocol"
    assert rows["jsonrpc"]["request_id"] == "req-9"
    assert rows["broken"]["detail"].startswith("TransportServerError:")

    full = await mcp_status(services)
    full_rows = {row["name"]: row for row in full["servers"]}
    assert full_rows["jsonrpc"]["request_id"] == "req-9"

    single = await get_mcp_server(services, "broken")
    assert single["failure_kind"] == "transport"
    assert "failure_kind" not in (await get_mcp_server(services, "healthy"))
