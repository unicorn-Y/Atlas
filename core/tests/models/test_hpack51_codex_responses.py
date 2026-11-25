"""Unit tests for the native ``codex_responses`` transport (HPACK-51 workstation 1)."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.models import codex_responses as codex

pytestmark = pytest.mark.unit


def _input_items(payload, item_type=None, role=None):
    items = payload["input"]
    if item_type is not None:
        items = [item for item in items if item.get("type") == item_type]
    if role is not None:
        items = [item for item in items if item.get("role") == role]
    return items


def _all_payload_text(payload) -> str:
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Payload construction
# ---------------------------------------------------------------------------


def test_payload_typed_parts_and_response_flags():
    payload = codex.build_codex_payload(
        "gpt-5.4-codex",
        [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": "hi there",
                "tool_calls": [
                    {"id": "call_1", "function": {"name": "lookup", "arguments": '{"q":"x"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "result"},
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "look",
                    "parameters": {"type": "object", "properties": {}},
                },
            }
        ],
        kwargs={"reasoning_config": {"effort": "high"}, "stream": False},
    )
    assert payload["store"] is False
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert payload["instructions"] == "be brief"
    assert payload["tools"][0]["type"] == "function"
    assert payload["tool_choice"] == "auto"
    for item in _input_items(payload, item_type="message"):
        assert isinstance(item["content"], list)
        for part in item["content"]:
            assert part["type"] in {"input_text", "output_text", "input_image"}
    user = _input_items(payload, role="user")[0]
    assert user["content"] == [{"type": "input_text", "text": "hello"}]
    assistant = _input_items(payload, role="assistant")[0]
    assert assistant["content"] == [{"type": "output_text", "text": "hi there"}]
    call = _input_items(payload, item_type="function_call")[0]
    assert call["call_id"] == "call_1" and call["name"] == "lookup"
    output = _input_items(payload, item_type="function_call_output")[0]
    assert output["call_id"] == "call_1" and output["output"] == "result"


def test_reasoning_disabled_omits_configuration():
    payload = codex.build_codex_payload(
        "gpt-5.4",
        [{"role": "user", "content": "hi"}],
        kwargs={"reasoning_config": {"enabled": False}},
    )
    assert "reasoning" not in payload


def test_harmony_tokens_neutralized_everywhere():
    payload = codex.build_codex_payload(
        "gpt-5.4",
        [
            {"role": "system", "content": "system <|im_start|>text"},
            {"role": "user", "content": "hello <|endoftext|> there"},
        ],
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "t",
                    "description": "desc <|constrain|>",
                    "parameters": {},
                },
            }
        ],
    )
    serialized = _all_payload_text(payload)
    for token in ("<|im_start|>", "<|endoftext|>", "<|constrain|>"):
        assert token not in serialized
    assert "｜im_start｜" in serialized


def test_image_data_url_whitelist_and_placeholders():
    png = "data:image/png;base64,AAAA"
    svg = "data:image/svg+xml;base64,BBBB"
    payload = codex.build_codex_payload(
        "gpt-5.4",
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": png}},
                    {"type": "image_url", "image_url": {"url": svg}},
                    {"type": "image_url", "image_url": {"url": "https://example.com/cat.jpg"}},
                ],
            }
        ],
    )
    parts = _input_items(payload)[0]["content"]
    images = [part for part in parts if part["type"] == "input_image"]
    placeholders = [part for part in parts if part["type"] == "input_text"]
    assert {image["image_url"] for image in images} == {png, "https://example.com/cat.jpg"}
    assert codex.IMAGE_OMITTED_PLACEHOLDER in {part["text"] for part in placeholders}


def test_assistant_images_become_text_placeholder():
    payload = codex.build_codex_payload(
        "gpt-5.4",
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
                ],
            }
        ],
    )
    assistant = _input_items(payload, role="assistant")[0]
    assert assistant["content"] == [
        {"type": "output_text", "text": codex.ASSISTANT_IMAGE_PLACEHOLDER}
    ]


# ---------------------------------------------------------------------------
# Issuer-bound encrypted reasoning
# ---------------------------------------------------------------------------


def test_issuer_bound_reasoning_only_replays_matching_blobs():
    memory = codex.IssuerBoundReasoning(cap=8)
    assert memory.remember("codex_backend", "blob-a")
    assert memory.remember("other:api.openai.com", "blob-b")
    assert not memory.remember("codex_backend", "blob-a")  # dedupe
    assert [item["encrypted_content"] for item in memory.replay_for("codex_backend")] == ["blob-a"]
    assert memory.replay_for("other:elsewhere") == []

    payload = codex.build_codex_payload(
        "gpt-5.4",
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "yo",
                "codex_reasoning_items": [
                    {
                        "type": "reasoning",
                        "encrypted_content": "blob-a",
                        "_issuer_kind": "codex_backend",
                    },
                    {
                        "type": "reasoning",
                        "encrypted_content": "blob-foreign",
                        "_issuer_kind": "other:x",
                    },
                    {"type": "reasoning", "encrypted_content": "blob-unstamped"},
                ],
            },
        ],
        kwargs={"issuer": "codex_backend"},
    )
    replayed = _input_items(payload, item_type="reasoning")
    assert [item["encrypted_content"] for item in replayed] == ["blob-a"]

    foreign_payload = codex.build_codex_payload(
        "gpt-5.4",
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "yo",
                "codex_reasoning_items": [
                    {
                        "type": "reasoning",
                        "encrypted_content": "blob-a",
                        "_issuer_kind": "codex_backend",
                    },
                ],
            },
        ],
        kwargs={"issuer": "other:api.openai.com"},
    )
    assert _input_items(foreign_payload, item_type="reasoning") == []


def test_issuer_memory_injected_and_capped():
    memory = codex.IssuerBoundReasoning(cap=2)
    for index in range(4):
        memory.remember("codex_backend", f"blob-{index}")
    assert len(memory) == 2
    payload = codex.build_codex_payload(
        "gpt-5.4",
        [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}],
        kwargs={"issuer": "codex_backend", "reasoning_memory": memory},
    )
    replayed = _input_items(payload, item_type="reasoning")
    assert [item["encrypted_content"] for item in replayed] == ["blob-2", "blob-3"]
    assert memory.replay_for("other") == []


def test_parse_captures_blob_into_memory():
    memory = codex.IssuerBoundReasoning()
    completion = codex.parse_codex_response(
        {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {"type": "reasoning", "encrypted_content": "sealed", "summary": []},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "hi"}],
                },
            ],
        },
        issuer="codex_backend",
        memory=memory,
    )
    assert completion.text == "hi"
    assert [item["encrypted_content"] for item in memory.replay_for("codex_backend")] == ["sealed"]
    assert memory.replay_for("other:api.openai.com") == []


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_codex_headers_beta_only_for_codex_backend():
    backend = codex.build_codex_headers(
        base_url="https://chatgpt.com/backend-api/codex",
        api_key="tok",
        session_id="s1",
    )
    assert backend["OpenAI-Beta"] == codex.CODEX_BACKEND_BETA
    assert backend["authorization"] == "Bearer tok"
    assert backend["session_id"] == "s1"
    assert backend["content-type"] == "application/json"

    public = codex.build_codex_headers(base_url="https://api.openai.com/v1", api_key="tok")
    assert "OpenAI-Beta" not in public
    assert "session_id" not in public

    relay = codex.build_codex_headers(base_url="https://relay.example.com/v1", api_key="tok")
    assert "OpenAI-Beta" not in relay


def test_issuer_classification():
    assert codex.codex_issuer("https://chatgpt.com/backend-api/codex") == "codex_backend"
    assert codex.codex_issuer("https://api.x.ai/v1") == "xai_responses"
    assert codex.codex_issuer("https://api.openai.com/v1", "openai") == "other:api.openai.com/v1"
    assert codex.codex_issuer(None, "custom") == "custom"
    assert codex.is_codex_backend_url("https://chatgpt.com/backend-api/codex/")
    assert not codex.is_codex_backend_url("https://chatgpt.com/backend-api/other")


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def test_parse_codex_response_shape():
    completion = codex.parse_codex_response(
        {
            "id": "resp_9",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": "part one "},
                        {"type": "output_text", "text": "part two"},
                    ],
                },
                {
                    "type": "function_call",
                    "call_id": "call_9",
                    "name": "lookup",
                    "arguments": '{"q":"x"}',
                },
            ],
            "usage": {
                "input_tokens": 10,
                "output_tokens": 4,
                "total_tokens": 14,
                "input_tokens_details": {"cached_tokens": 3},
            },
        }
    )
    assert completion.text == "part one part two"
    assert completion.finish_reason == "tool_calls"
    assert completion.response_id == "resp_9"
    assert completion.tool_calls == [
        {
            "id": "call_9",
            "call_id": "call_9",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
        }
    ]
    assert completion.usage["prompt_tokens"] == 10
    assert completion.usage["completion_tokens"] == 4
    assert completion.usage["total_tokens"] == 14
    assert completion.usage["cache_read_input_tokens"] == 3


def test_parse_codex_failed_response():
    completion = codex.parse_codex_response(
        {
            "status": "failed",
            "error": {"message": "boom", "code": "invalid_prompt"},
        }
    )
    assert completion.finish_reason == "failed"
    assert completion.error == "boom"


def test_parse_codex_stream_events():
    delta = codex.parse_codex_stream_event(
        {
            "type": "response.output_text.delta",
            "delta": "hello",
        }
    )
    assert delta.kind == "text_delta" and delta.text == "hello"
    item = codex.parse_codex_stream_event(
        {
            "type": "response.output_item.done",
            "item": {"type": "function_call", "call_id": "c"},
        }
    )
    assert item.kind == "item_done" and item.item["call_id"] == "c"
    completed = codex.parse_codex_stream_event(
        {
            "type": "response.completed",
            "response": {"status": "completed", "usage": {"input_tokens": 2, "output_tokens": 1}},
        }
    )
    assert completed.kind == "completed" and completed.usage["total_tokens"] == 3
    failed = codex.parse_codex_stream_event(
        {
            "type": "response.failed",
            "response": {"error": {"message": "nope"}},
        }
    )
    assert failed.kind == "failed" and failed.error == "nope"
    assert codex.parse_codex_stream_event({"type": "response.created"}).kind == "ignored"


# ---------------------------------------------------------------------------
# Real loopback acceptance: payload crosses real HTTP and response parses
# ---------------------------------------------------------------------------


class _ResponsesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received: dict = {}

    def do_POST(self):  # noqa: N802 - stdlib handler contract
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        type(self).received = json.loads(body.decode("utf-8"))
        response = json.dumps(
            {
                "id": "resp_loop",
                "status": "completed",
                "output": [
                    {"type": "reasoning", "encrypted_content": "sealed-loop"},
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "loopback ok"}],
                    },
                ],
                "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):
        return


def test_loopback_codex_round_trip_over_real_http():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ResponsesHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = codex.build_codex_payload(
            "gpt-5.4-codex",
            [{"role": "user", "content": "hello <|endoftext|>"}],
            kwargs={"issuer": "codex_backend"},
        )
        headers = codex.build_codex_headers(
            base_url="https://chatgpt.com/backend-api/codex",
            api_key="loopback",
        )
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/responses"
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            response = client.post(url, headers=headers, json=payload)
        assert response.status_code == 200
        completion = codex.parse_codex_response(
            response.json(),
            issuer="codex_backend",
            memory=codex.IssuerBoundReasoning(),
        )
        assert completion.text == "loopback ok"
        assert completion.usage["total_tokens"] == 7
        received = _ResponsesHandler.received
        assert received["store"] is False
        assert received["include"] == ["reasoning.encrypted_content"]
        assert received["input"][0]["content"][0]["type"] == "input_text"
        assert "<|endoftext|>" not in json.dumps(received)
        assert "｜endoftext｜" in received["input"][0]["content"][0]["text"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
