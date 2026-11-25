"""HPACK-08 schema sanitizer: root $ref resolution + reactive 400-driven retry."""

from __future__ import annotations

import copy
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.engine.tools.schema_sanitizer import (
    request_with_schema_retry,
    resolve_local_schema_ref,
    sanitize_after_rejection,
    sanitize_tool_schemas,
    strip_pattern_and_format,
    strip_slash_enum,
)

pytestmark = pytest.mark.unit


def _tool(parameters: dict) -> dict:
    return {"type": "function", "function": {"name": "demo", "parameters": parameters}}


def test_resolve_root_level_defs_ref_defaults_root_to_schema():
    document = {
        "$ref": "#/$defs/TodoArgs",
        "description": "root sibling",
        "$defs": {
            "TodoArgs": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "count": {"type": "integer"}},
                "required": ["title"],
            },
        },
    }
    resolved = resolve_local_schema_ref(document)
    assert resolved["type"] == "object"
    assert resolved["properties"]["title"] == {"type": "string"}
    assert resolved["description"] == "root sibling"  # sibling merged, referenced wins


def test_resolve_definitions_ref_with_explicit_root_and_sibling_merge():
    root = {"definitions": {"X": {"type": "object", "properties": {"a": {"type": "string"}}}}}
    resolved = resolve_local_schema_ref(
        {"$ref": "#/definitions/X", "type": "string", "title": "T"}, root,
    )
    assert resolved["type"] == "object"  # referenced schema wins a conflict
    assert resolved["title"] == "T"


def test_resolve_rejects_external_and_dangling_refs_safely():
    schema = {"$ref": "https://evil.example/schema.json#/defs/X"}
    assert resolve_local_schema_ref(schema) is schema
    file_ref = {"$ref": "file:///etc/passwd"}
    assert resolve_local_schema_ref(file_ref) is file_ref
    dangling = {"$ref": "#/$defs/Missing", "$defs": {}}
    assert resolve_local_schema_ref(dangling) is dangling
    anchor = {"$ref": "#Address"}
    assert resolve_local_schema_ref(anchor) is anchor
    bad_pointer = {"$ref": "#/$defs/A~2B", "$defs": {"A~2B": {"type": "string"}}}
    assert resolve_local_schema_ref(bad_pointer) is bad_pointer


def test_resolve_cycle_terminates_without_recursion_error():
    root = {"$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}}}
    resolved = resolve_local_schema_ref(root["$defs"]["A"], root)
    assert isinstance(resolved, dict) and "$ref" in resolved  # cycle broken safely


def test_strip_pattern_and_format_keeps_business_properties_named_pattern_and_format():
    tools = [_tool({
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "pattern": "^[a-z]+$"},
            "format": {"type": "string", "format": "date-time"},
            "nested": {"type": "object", "properties": {"regex": {"type": "string", "pattern": "^x"}}},
        },
    })]
    returned, stripped = strip_pattern_and_format(tools)
    assert returned is tools
    assert stripped == 3
    params = tools[0]["function"]["parameters"]
    assert set(params["properties"]) == {"pattern", "format", "nested"}  # names survive
    assert "pattern" not in params["properties"]["pattern"]
    assert "format" not in params["properties"]["format"]
    assert "pattern" not in params["properties"]["nested"]["properties"]["regex"]


def test_strip_slash_enum_drops_only_enums_with_slashes():
    tools = [_tool({
        "type": "object",
        "properties": {
            "model": {"type": "string", "enum": ["Qwen/Qwen3.5-72B", "deepseek-ai/DeepSeek-V3.2"]},
            "mode": {"type": "string", "enum": ["fast", "slow"]},
        },
    })]
    _, stripped = strip_slash_enum(tools)
    assert stripped == 1
    props = tools[0]["function"]["parameters"]["properties"]
    assert "enum" not in props["model"]
    assert props["mode"]["enum"] == ["fast", "slow"]


def test_sanitize_after_rejection_decides_from_llama_cpp_wording():
    tools = [_tool({
        "type": "object",
        "properties": {
            "fmt": {"type": "string", "format": "date"},
            "name": {"type": "string", "pattern": "^a"},
        },
    })]
    original = copy.deepcopy(tools)
    sanitized, report = sanitize_after_rejection(
        tools, 400, "failed to parse grammar: unable to convert JSON schema (pattern/format)",
    )
    assert report["changed"] is True
    assert "pattern_format" in report["actions"]
    assert report["stripped"] == 2
    assert tools == original  # input untouched
    assert sanitized is not tools
    props = sanitized[0]["function"]["parameters"]["properties"]
    assert "format" not in props["fmt"] and "pattern" not in props["name"]


def test_sanitize_after_rejection_decides_from_xai_slash_enum_wording():
    tools = [_tool({
        "type": "object",
        "properties": {
            "model": {"type": "string", "enum": ["Qwen/Qwen3.5-72B"]},
            "path": {"type": "string", "pattern": "^/tmp"},
        },
    })]
    sanitized, report = sanitize_after_rejection(
        tools, 400,
        "invalid schema: grammar compilation failed: enum value 'Qwen/Qwen3.5-72B' contains '/'",
    )
    assert report["changed"] is True
    assert "slash_enum" in report["actions"]
    props = sanitized[0]["function"]["parameters"]["properties"]
    assert "enum" not in props["model"]
    assert "pattern" not in props["path"]  # grammar rejection covers both strips


def test_sanitize_after_rejection_ignores_unrelated_failures():
    tools = [_tool({"type": "object", "properties": {"a": {"type": "string", "pattern": "^a"}}})]
    sanitized, report = sanitize_after_rejection(tools, 400, "invalid api key")
    assert sanitized is tools
    assert report["changed"] is False and report["actions"] == []
    sanitized, report = sanitize_after_rejection(tools, 500, "failed to parse grammar")
    assert sanitized is tools and report["actions"] == []
    assert sanitize_after_rejection([], 400, "pattern") == ([], {
        "changed": False, "actions": ["pattern_format"], "stripped": 0, "status": 400,
        "detail": "pattern",
    })


def test_sanitize_tool_schemas_still_works_alongside_new_api():
    sanitized = sanitize_tool_schemas([_tool({"type": ["string", "null"]})])
    assert sanitized[0]["function"]["parameters"]["type"] == "object"


class _XaiGrammarHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        tools = payload.get("tools") or []
        self.server.observed_tools.append(copy.deepcopy(tools))  # type: ignore[attr-defined]
        text = json.dumps(tools)
        rejects = ('"enum": ["Qwen/Qwen3' in text) or ('"pattern"' in text)
        if self.server.forced_body is not None:  # type: ignore[attr-defined]
            rejects = True
        if rejects:
            forced = self.server.forced_body  # type: ignore[attr-defined]
            body = {"error": {"message": forced or (
                "invalid schema: grammar compilation failed: enum value 'Qwen/Qwen3.5-72B' "
                "contains '/' which the compiler cannot emit"
            )}}
            raw = json.dumps(body).encode()
            self.send_response(400)
        else:
            body = {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
            raw = json.dumps(body).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def test_loopback_xai_slash_enum_400_then_reactive_strip_then_200():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _XaiGrammarHandler)
    server.observed_tools = []  # type: ignore[attr-defined]
    server.forced_body = None  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1/responses"
    payload = {
        "model": "grok-4.6",
        "messages": [{"role": "user", "content": "pick a model"}],
        "tools": [_tool({
            "type": "object",
            "properties": {
                "model": {"type": "string", "enum": ["Qwen/Qwen3.5-72B", "deepseek-ai/DeepSeek-V3.2"]},
            },
        })],
    }
    retries: list[dict] = []
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            response = request_with_schema_retry(
                lambda body: client.post(url, json=body), payload, on_retry=retries.append,
            )
            assert response.status_code == 200
            assert json.loads(response.text)["choices"][0]["message"]["content"] == "ok"
        observed = server.observed_tools  # type: ignore[attr-defined]
        assert len(observed) == 2
        assert observed[0][0]["function"]["parameters"]["properties"]["model"]["enum"] == [
            "Qwen/Qwen3.5-72B", "deepseek-ai/DeepSeek-V3.2",
        ]
        assert "enum" not in observed[1][0]["function"]["parameters"]["properties"]["model"]
        assert retries and retries[0]["changed"] is True
        assert "slash_enum" in retries[0]["actions"]
        # Caller payload is never mutated by the retry.
        assert payload["tools"][0]["function"]["parameters"]["properties"]["model"]["enum"]
    finally:
        server.shutdown()
        server.server_close()


def test_request_with_schema_retry_does_not_retry_unrelated_400():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _XaiGrammarHandler)
    server.observed_tools = []  # type: ignore[attr-defined]
    server.forced_body = "invalid api key"  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_port}/v1/responses"
    payload = {"model": "m", "messages": [], "tools": [_tool({"type": "object", "properties": {}})]}
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            response = request_with_schema_retry(lambda body: client.post(url, json=body), payload)
        assert response.status_code == 400
        assert len(server.observed_tools) == 1  # a non-schema body was not retried  # type: ignore[attr-defined]
    finally:
        server.shutdown()
        server.server_close()