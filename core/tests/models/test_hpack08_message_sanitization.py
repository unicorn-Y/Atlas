"""HPACK-08 message/tool-call cable repair kernel tests."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.engine.agent.message_sanitization import (
    _sanitize_surrogates,
    close_interrupted_tool_sequence,
    coalesce_tool_call_id,
    coerce_tool_name,
    looks_like_image_content_rejection,
    maybe_strip_images_on_rejection,
    repair_tool_call_arguments,
    strip_images_from_messages,
    tool_call_id_variants,
    tool_result_id_variants,
)

pytestmark = pytest.mark.unit


def test_coerce_tool_name_identity_and_invalid_rename():
    assert coerce_tool_name("get_weather") == ("get_weather", {})
    assert coerce_tool_name("Get_Weather-2") == ("Get_Weather-2", {})
    name, mapping = coerce_tool_name("multi_tool_use.parallel")
    assert name == "multi_tool_use_parallel"
    assert mapping == {"multi_tool_use.parallel": "multi_tool_use_parallel"}
    assert len(coerce_tool_name("x" * 100)[0]) == 64
    assert coerce_tool_name("")[0] == "invalid_tool_call"
    assert coerce_tool_name(None)[0] == "invalid_tool_call"
    assert coerce_tool_name("...")[0] == "invalid_tool_call"


def test_coerce_tool_name_collision_suffix_is_deterministic():
    assert coerce_tool_name("a.b", taken=("a_b",)) == ("a_b_2", {"a.b": "a_b_2"})
    assert coerce_tool_name("a.b", taken=("a_b", "a_b_2")) == ("a_b_3", {"a.b": "a_b_3"})
    # A valid name that already exists in the session is renamed, never reused.
    assert coerce_tool_name("ok", taken=("ok",)) == ("ok_2", {"ok": "ok_2"})


def test_repair_leaves_valid_json_byte_identical():
    for valid in ('{"a": 1}', '{"a": 1, "b": [2, 3]}', '  {"a": "x"}  '):
        repaired, changed = repair_tool_call_arguments(valid)
        assert repaired == valid
        assert changed is False


def test_repair_truncated_and_malformed_json_self_heals():
    repaired, changed = repair_tool_call_arguments('{"path": "notes.txt", "lines": [1, 2')
    assert changed is True
    assert json.loads(repaired) == {"path": "notes.txt", "lines": [1, 2]}
    trailing_comma, _ = repair_tool_call_arguments('{"a": 1,}')
    assert json.loads(trailing_comma) == {"a": 1}
    misnested, _ = repair_tool_call_arguments('{"a": [{"b": 1}}')
    assert json.loads(misnested) == {"a": [{"b": 1}]}
    control, changed = repair_tool_call_arguments('{"a": "line\rone"}')
    assert changed is True
    assert json.loads(control) == {"a": "line\rone"}


def test_repair_never_raises_and_returns_empty_object_when_unrecoverable():
    assert repair_tool_call_arguments("None") == ("{}", True)
    assert repair_tool_call_arguments("") == ("{}", True)
    assert repair_tool_call_arguments(None) == ("{}", True)
    assert repair_tool_call_arguments('{"a": "unterminated') == ("{}", True)
    assert repair_tool_call_arguments("not json at all") == ("{}", True)
    # String-aware: a brace inside a value is not structure.
    assert repair_tool_call_arguments('{"code": "}"}') == ('{"code": "}"}', False)


def test_close_interrupted_tool_sequence_appends_missing_stubs_only():
    messages = [
        {"role": "assistant", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "a", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "b", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "done"},
        {"role": "user", "content": "next"},
    ]
    wire = close_interrupted_tool_sequence(messages)
    assert [message["role"] for message in wire] == ["assistant", "tool", "tool", "user"]
    assert wire[2]["tool_call_id"] == "call_2"
    assert "unavailable" in wire[2]["content"]
    assert len(messages) == 3  # input untouched
    # A clean sequence is unchanged.
    clean = [messages[0], {"role": "tool", "tool_call_id": "call_1", "content": "x"},
             {"role": "tool", "tool_call_id": "call_2", "content": "y"}]
    assert len(close_interrupted_tool_sequence(clean)) == 3
    # Trailing assistant with unanswered calls is closed too.
    tail = close_interrupted_tool_sequence([messages[0]])
    assert len(tail) == 3 and all(row["role"] == "tool" for row in tail[1:])
    assert close_interrupted_tool_sequence(None) == []


def test_strip_images_replaces_parts_with_text_placeholder():
    messages = [
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]},
        {"role": "tool", "tool_call_id": "c", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
        ]},
    ]
    wire = strip_images_from_messages(messages)
    assert wire[0]["content"][0] == {"type": "text", "text": "look"}
    assert wire[0]["content"][1]["type"] == "text"
    assert "image omitted" in wire[0]["content"][1]["text"]
    assert wire[1]["content"][0]["type"] == "text"
    # The stored history keeps its image parts.
    assert messages[0]["content"][1]["type"] == "image_url"
    assert messages[1]["content"][0]["type"] == "image_url"


def test_strip_images_respects_max_image_bytes():
    messages = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ]}]
    assert strip_images_from_messages(messages, max_image_bytes=1)[0]["content"][0]["type"] == "text"
    assert strip_images_from_messages(messages, max_image_bytes=10_000)[0]["content"][0]["type"] == "image_url"


def test_image_rejection_detection_and_retry_copy():
    assert looks_like_image_content_rejection(400, "only text content type is supported") is True
    assert looks_like_image_content_rejection(422, "model does not support image input") is True
    assert looks_like_image_content_rejection(404, "no endpoints found that support image input") is True
    assert looks_like_image_content_rejection(500, "model does not support images") is False
    assert looks_like_image_content_rejection(400, "model not found") is False
    messages = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
    ]}]
    retried = maybe_strip_images_on_rejection(messages, 400, "vision is not supported")
    assert retried[0]["content"][0]["type"] == "text"
    unchanged = maybe_strip_images_on_rejection(messages, 400, "invalid temperature")
    assert unchanged[0]["content"][0]["type"] == "image_url"
    assert unchanged is not messages


def test_existing_identity_helpers_still_work():
    assert _sanitize_surrogates("\ud800x") == "\ufffdx"
    assert coalesce_tool_call_id({"call_id": "call_a|fc_b"}) == "call_a"
    assert "call_a" in tool_call_id_variants({"call_id": "call_a", "id": "call_a|fc_b"})
    assert "fc_b" in tool_call_id_variants({"call_id": "call_a", "id": "call_a|fc_b"})
    assert "call_a" in tool_result_id_variants("call_a|fc_b")


class _ToolArgsChatHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        arguments = [
            tool_call.get("function", {}).get("arguments")
            for message in payload.get("messages", []) if isinstance(message, dict)
            for tool_call in (message.get("tool_calls") or ()) if isinstance(tool_call, dict)
        ]
        self.server.observed_arguments.extend(arguments)  # type: ignore[attr-defined]
        valid = True
        for raw in arguments:
            try:
                json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                valid = False
        if not valid:
            body = {"error": {"message": "tool_call arguments are not valid JSON", "type": "invalid_request_error"}}
            raw = json.dumps(body).encode()
            self.send_response(400)
        else:
            body = {"choices": [{"message": {"role": "assistant", "content": "written"}}]}
            raw = json.dumps(body).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def test_loopback_truncated_tool_arguments_self_heal_on_retry():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ToolArgsChatHandler)
    server.observed_arguments = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    truncated = '{"path": "notes.txt", "lines": [1, 2'
    messages = [{
        "role": "assistant",
        "content": None,
        "tool_calls": [{"id": "call_1", "type": "function",
                        "function": {"name": "write_lines", "arguments": truncated}}],
    }]
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            first = client.post(f"{base_url}/chat/completions", json={"model": "m", "messages": messages})
            assert first.status_code == 400
            repaired, changed = repair_tool_call_arguments(truncated)
            assert changed is True
            wire = [dict(messages[0])]
            wire[0]["tool_calls"] = [{
                "id": "call_1", "type": "function",
                "function": {"name": "write_lines", "arguments": repaired},
            }]
            second = client.post(f"{base_url}/chat/completions", json={"model": "m", "messages": wire})
        assert second.status_code == 200
        observed = server.observed_arguments  # type: ignore[attr-defined]
        assert observed[0] == truncated
        assert json.loads(observed[1]) == {"path": "notes.txt", "lines": [1, 2]}
        assert messages[0]["tool_calls"][0]["function"]["arguments"] == truncated
    finally:
        server.shutdown()
        server.server_close()