"""HPACK-52: Gemini native payload/response + long-decode loopback acceptance."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atlas.models.cloud_transports import gemini_long_decode as gld
from atlas.models.cloud_transports import gemini_native as gn

pytestmark = pytest.mark.unit


class _Loopback:
    """ThreadingHTTPServer recording requests; canned JSON or SSE responses."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._responses: list[dict] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802 - handler contract
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.requests.append({
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": raw,
                    })
                    spec = outer._responses.pop(0) if outer._responses else {"kind": "json", "payload": {}}
                if spec["kind"] == "sse":
                    body = "".join(
                        f"data: {json.dumps(event)}\n\n" for event in spec["events"]
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("content-type", "text/event-stream")
                    if spec.get("drop"):
                        # Declare more bytes than are sent, then close: the client
                        # sees a real transport drop (not a clean stream end).
                        self.send_header("content-length", str(len(body) + 256))
                        self.send_header("connection", "close")
                        self.end_headers()
                        self.close_connection = True
                        self.wfile.write(body)
                        self.wfile.flush()
                        return
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = json.dumps(spec["payload"]).encode("utf-8")
                self.send_response(int(spec.get("status", 200)))
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server.server_address[1])}"

    def push_json(self, payload: dict, *, status: int = 200) -> None:
        with self._lock:
            self._responses.append({"kind": "json", "payload": payload, "status": status})

    def push_sse(self, events: list[dict], *, drop: bool = False) -> None:
        with self._lock:
            self._responses.append({"kind": "sse", "events": events, "drop": drop})

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def loopback():
    server = _Loopback()
    try:
        yield server
    finally:
        server.close()


def _generate_request(model: str = "gemini-4-flash") -> dict:
    payload = gn.build_generate_content_payload(
        model,
        [{"role": "user", "content": "Write a long answer"}],
        kwargs={"max_tokens": 65_536},
    )
    return payload


# ---------------------------------------------------------------------------
# Payload conversion
# ---------------------------------------------------------------------------


def test_payload_converts_messages_tools_system_and_generation_config():
    payload = gn.build_generate_content_payload(
        "gemini-3.5-flash",
        [
            {"role": "system", "content": "Be precise."},
            {"role": "user", "content": "hello"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call-1", "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q": "atlas"}'},
                }],
            },
            {"role": "tool", "tool_call_id": "call-1", "content": '{"ok": true}'},
            {"role": "user", "content": "next"},
        ],
        tools=[{
            "type": "function",
            "function": {
                "name": "lookup", "description": "Look up",
                "parameters": {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"q": {"type": "string"}},
                    "required": ["q"],
                },
            },
        }],
        kwargs={
            "temperature": 0.3, "top_p": 0.8, "max_tokens": 2048,
            "thinking_config": {"thinking_budget": 1024, "include_thoughts": True},
        },
    )

    assert payload["systemInstruction"] == {"role": "system", "parts": [{"text": "Be precise."}]}
    roles = [content["role"] for content in payload["contents"]]
    assert roles == ["user", "model", "user", "model", "user"]
    assert payload["contents"][3]["parts"] == [{"text": gn.INTERRUPTED_RESPONSE_PLACEHOLDER}]

    tool_call_part = payload["contents"][1]["parts"][0]
    assert tool_call_part["functionCall"] == {"name": "lookup", "args": {"q": "atlas"}, "id": "call-1"}
    assert tool_call_part["thoughtSignature"] == gn.SKIP_THOUGHT_SIGNATURE_VALIDATOR

    tool_result_part = payload["contents"][2]["parts"][0]
    assert tool_result_part == {"functionResponse": {"name": "lookup", "response": {"ok": True}, "id": "call-1"}}

    declaration = payload["tools"][0]["functionDeclarations"][0]
    assert "parametersJsonSchema" in declaration
    assert declaration["parametersJsonSchema"]["additionalProperties"] is False
    assert "$schema" not in declaration["parametersJsonSchema"]

    generation = payload["generationConfig"]
    assert generation["temperature"] == 0.3
    assert generation["topP"] == 0.8
    assert generation["thinkingConfig"] == {"thinkingBudget": 1024, "includeThoughts": True}
    # Thinking claims output tokens, so the cap is raised to the published ceiling.
    assert generation["maxOutputTokens"] == gn.GEMINI_DEFAULT_MAX_OUTPUT_TOKENS


def test_older_models_use_the_openapi_schema_channel():
    payload = gn.build_generate_content_payload(
        "gemini-2.5-pro",
        [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {
            "name": "f",
            "parameters": {
                "type": "object", "$schema": "x", "additionalProperties": False,
                "properties": {"n": {"type": "integer", "enum": [1, 2]}},
                "required": ["n", "missing"],
            },
        }}],
    )
    assert gn.schema_channel("gemini-2.5-pro") == gn.SCHEMA_CHANNEL_OPENAPI
    declaration = payload["tools"][0]["functionDeclarations"][0]
    assert "parameters" in declaration
    assert "parametersJsonSchema" not in declaration
    parameters = declaration["parameters"]
    assert "$schema" not in parameters and "additionalProperties" not in parameters
    assert parameters["properties"]["n"]["enum"] == ["1", "2"]
    assert parameters["required"] == ["n"]
    # Gemini 2.x rejects explicit function-call ids.
    assert "id" not in payload["contents"][0]["parts"][0].get("functionCall", {"name": "user-part"})


def test_schema_channel_and_field_helpers():
    assert gn.schema_channel("gemini-3-flash") == gn.SCHEMA_CHANNEL_JSON
    assert gn.schema_channel("gemini-2.0-flash") == gn.SCHEMA_CHANNEL_OPENAPI
    assert gn.schema_channel("gemini-flash-latest") == gn.SCHEMA_CHANNEL_JSON
    assert gn.schema_channel("gemini-2.0-flash", True) == gn.SCHEMA_CHANNEL_JSON
    assert gn.schema_channel("gemini-3-flash", "responseschema") == gn.SCHEMA_CHANNEL_OPENAPI
    assert gn.schema_field(gn.SCHEMA_CHANNEL_JSON) == "parametersJsonSchema"
    assert gn.schema_field(gn.SCHEMA_CHANNEL_JSON, response=True) == "responseJsonSchema"
    assert gn.schema_field(gn.SCHEMA_CHANNEL_OPENAPI) == "parameters"
    assert gn.schema_field(gn.SCHEMA_CHANNEL_OPENAPI, response=True) == "responseSchema"


def test_response_format_uses_the_same_channel():
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    response_format = {"type": "json_schema", "json_schema": {"schema": schema}}

    modern = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": "hi"}],
        kwargs={"response_format": response_format, "max_tokens": 512},
    )
    assert modern["generationConfig"]["responseMimeType"] == "application/json"
    assert "responseJsonSchema" in modern["generationConfig"]

    legacy = gn.build_generate_content_payload(
        "gemini-2.5-flash", [{"role": "user", "content": "hi"}],
        kwargs={"response_format": response_format, "max_tokens": 512},
    )
    assert "responseSchema" in legacy["generationConfig"]
    assert "responseJsonSchema" not in legacy["generationConfig"]


def test_tool_choice_modes_and_forced_call_drops_json_output():
    payload = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}],
        kwargs={
            "tool_choice": "required",
            "response_format": {"type": "json_object"},
            "max_tokens": 128,
        },
    )
    assert payload["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
    assert "responseMimeType" not in payload["generationConfig"]

    named = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": "hi"}],
        kwargs={"tool_choice": {"type": "function", "function": {"name": "lookup"}}},
    )
    assert named["toolConfig"]["functionCallingConfig"]["allowedFunctionNames"] == ["lookup"]


def test_multimodal_data_url_becomes_inline_data():
    payload = gn.build_generate_content_payload(
        "gemini-3-flash",
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}],
    )
    assert payload["contents"][0]["parts"] == [{"inlineData": {"mimeType": "image/png", "data": "AAAA"}}]


def test_empty_turn_gets_a_placeholder_part():
    payload = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": ""}, {"role": "assistant", "content": "ok"}],
    )
    assert payload["contents"][0]["parts"] == [{"text": gn.EMPTY_TURN_PLACEHOLDER}]


# ---------------------------------------------------------------------------
# Thought signatures / alternation
# ---------------------------------------------------------------------------


def test_replay_thought_signatures_preserves_valid_and_fills_sentinel():
    contents = [{
        "role": "model",
        "parts": [
            {"functionCall": {"name": "a", "args": {}}},
            {"functionCall": {"name": "b", "args": {}}, "thoughtSignature": "valid-signature"},
            {"text": "plain"},
        ],
    }]
    replayed = gn.replay_thought_signatures(contents)
    assert replayed[0]["parts"][0]["thoughtSignature"] == gn.SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert replayed[0]["parts"][1]["thoughtSignature"] == "valid-signature"
    assert "thoughtSignature" not in replayed[0]["parts"][2]
    assert "thoughtSignature" not in contents[0]["parts"][0]  # input not mutated


def test_alternation_never_fuses_tool_result_into_human_text():
    contents = [
        {"role": "user", "parts": [{"text": "hi"}]},
        {"role": "model", "parts": [{"text": "calling"}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "f", "response": {"ok": True}}}]},
        {"role": "user", "parts": [{"text": "and now?"}]},
    ]
    merged = gn._merge_alternating(contents)
    assert [content["role"] for content in merged] == ["user", "model", "user", "model", "user"]
    assert merged[3]["parts"] == [{"text": gn.INTERRUPTED_RESPONSE_PLACEHOLDER}]

    text_pair = [
        {"role": "user", "parts": [{"text": "a"}]},
        {"role": "user", "parts": [{"text": "b"}]},
    ]
    merged_pair = gn._merge_alternating(text_pair)
    assert merged_pair == [{"role": "user", "parts": [{"text": "a"}, {"text": "b"}]}]


# ---------------------------------------------------------------------------
# Response parsing
# ---------------------------------------------------------------------------


def test_parse_response_text_tool_calls_reasoning_and_usage():
    payload = {
        "candidates": [{
            "content": {"role": "model", "parts": [
                {"text": "thinking...", "thought": True},
                {"text": "hello"},
                {"functionCall": {"name": "lookup", "args": {"q": "x"}, "id": "c-9"},
                 "thoughtSignature": "sig-9"},
            ]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {
            "promptTokenCount": 10, "candidatesTokenCount": 4, "thoughtsTokenCount": 2,
            "cachedContentTokenCount": 3, "totalTokenCount": 16,
        },
    }
    result = gn.parse_generate_content_response(payload)

    assert result.text == "hello"
    assert result.reasoning_content == "thinking..."
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls[0]["id"] == "c-9"
    assert json.loads(result.tool_calls[0]["function"]["arguments"]) == {"q": "x"}
    assert result.tool_calls[0]["extra_content"] == {"google": {"thought_signature": "sig-9"}}
    assert result.usage == {
        "prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16,
        "cache_read_input_tokens": 3, "reasoning_tokens": 2,
    }


def test_parse_response_blocked_prompt_raises():
    with pytest.raises(gn.GeminiNativeError) as excinfo:
        gn.parse_generate_content_response({
            "promptFeedback": {"blockReason": "SAFETY", "blockReasonMessage": "blocked by policy"},
            "candidates": [],
        })
    assert excinfo.value.code == "gemini_prompt_blocked"
    assert "blocked by policy" in str(excinfo.value)


def test_finish_reason_mapping():
    result = gn.parse_generate_content_response({
        "candidates": [{"content": {"parts": [{"text": "cut"}]}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
    })
    assert result.finish_reason == "length"


# ---------------------------------------------------------------------------
# Loopback: real HTTP generateContent / streamGenerateContent
# ---------------------------------------------------------------------------


def test_loopback_generate_content_round_trip(loopback):
    loopback.push_json({
        "candidates": [{"content": {"role": "model", "parts": [{"text": "你好"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
    })
    payload = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": "hi"}], kwargs={"max_tokens": 64},
    )
    observed = gn.send_generate_content(
        loopback.base_url, "gemini-3-flash", payload, api_key="test-api-key", timeout=10.0,
    )
    result = gn.parse_generate_content_response(observed)

    assert result.text == "你好"
    request = loopback.requests[0]
    assert request["path"] == "/models/gemini-3-flash:generateContent"
    assert request["headers"]["x-goog-api-key"] == "test-api-key"
    assert json.loads(request["body"])["contents"][0]["parts"][0] == {"text": "hi"}


def test_loopback_stream_generate_content_parses_sse(loopback):
    loopback.push_sse([
        {"candidates": [{"content": {"parts": [{"text": "A"}]}}],
         "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2}},
        {"candidates": [{"content": {"parts": [{"text": "B"}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3}},
    ])
    payload = gn.build_generate_content_payload(
        "gemini-3-flash", [{"role": "user", "content": "hi"}], kwargs={"max_tokens": 64},
    )
    events = list(gn.stream_generate_content(
        loopback.base_url, "gemini-3-flash", payload, token_provider=lambda: "ya29.vertex", timeout=10.0,
    ))
    assert [event["candidates"][0]["content"]["parts"][0]["text"] for event in events] == ["A", "B"]
    request = loopback.requests[0]
    assert request["path"] == "/models/gemini-3-flash:streamGenerateContent?alt=sse"
    assert request["headers"]["authorization"] == "Bearer ya29.vertex"


# ---------------------------------------------------------------------------
# Long decode
# ---------------------------------------------------------------------------


def test_long_decode_budget_effort_and_hop_math():
    assert gld.long_decode_max_output_tokens("gemini-4-flash", {"effort": "xhigh"}) == 262_144
    assert gld.long_decode_max_output_tokens("gemini-4-flash", {"effort": "max"}) == 1_048_576
    assert gld.long_decode_max_output_tokens("gemini-4-flash", {"effort": "ultra"}) == 1_048_576
    assert gld.long_decode_max_output_tokens("gemini-4-flash", {"effort": "high"}) == 131_072
    assert gld.long_decode_max_output_tokens("gemini-3-flash", {"effort": "high"}) == 131_072
    assert gld.long_decode_max_output_tokens("gemini-4-flash", {"enabled": False}) is None
    assert gld.long_decode_max_output_tokens("claude-sonnet", {"effort": "high"}) is None

    assert gld.long_decode_hops(32_768) == 1
    assert gld.long_decode_hops(65_536) == 2
    assert gld.long_decode_hops(1_048_576) == 32
    assert gld.long_decode_hops(65_536, stream=True) == 1
    assert gld.scaled_timeout_seconds(10, 3) == 30


def test_loopback_two_hop_continuation_merges_usage_and_text(loopback):
    loopback.push_json({
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": "part-A "}]},
            "finishReason": "CONTINUATION",
            "continuationToken": "tok",
        }],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
    })
    loopback.push_json({
        "candidates": [{
            "content": {"role": "model", "parts": [{"text": "part-B"}]},
            "finishReason": "STOP",
        }],
        "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3, "totalTokenCount": 11},
    })

    request = _generate_request()
    def send(body, *, stream, timeout):
        assert stream is False
        return gn.send_generate_content(loopback.base_url, "gemini-4-flash", body, api_key="k", timeout=timeout)

    result = gld.long_decode(send, request, model="gemini-4-flash", timeout=10.0)

    assert len(loopback.requests) == 2
    first_body = json.loads(loopback.requests[0]["body"])
    second_body = json.loads(loopback.requests[1]["body"])
    assert "continuationToken" not in first_body
    assert second_body.pop("continuationToken") == "tok"
    assert second_body == first_body  # SAME request, never the partial output
    assert result.hops == 2
    assert result.text == "part-A part-B"
    assert result.usage["promptTokenCount"] == 18
    assert result.usage["candidatesTokenCount"] == 8
    assert result.usage["totalTokenCount"] == 26
    assert result.usage["initialPromptTokenCount"] == 10
    assert result.finish_reason == "STOP"


def test_loopback_stream_checkpoint_resumes_once_and_merges_usage(loopback):
    loopback.push_sse([
        {"candidates": [{"content": {"parts": [{"text": "A"}]}, "continuationToken": "ckpt"}],
         "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}},
    ], drop=True)
    loopback.push_sse([
        {"candidates": [{"content": {"parts": [{"text": "B"}]}, "finishReason": "STOP"}],
         "usageMetadata": {"promptTokenCount": 8, "candidatesTokenCount": 3, "totalTokenCount": 11}},
    ])

    request = _generate_request()
    result = gld.long_decode(
        lambda body, *, stream, timeout: gn.stream_generate_content(
            loopback.base_url, "gemini-4-flash", body, api_key="k", timeout=timeout,
        ),
        request, model="gemini-4-flash", stream=True, timeout=10.0,
    )

    assert len(loopback.requests) == 2
    first_body = json.loads(loopback.requests[0]["body"])
    second_body = json.loads(loopback.requests[1]["body"])
    assert "continuationToken" not in first_body
    assert second_body.pop("continuationToken") == "ckpt"
    assert second_body == first_body
    assert result.text == "AB"
    assert result.usage["promptTokenCount"] == 18
    assert result.usage["candidatesTokenCount"] == 8


def test_long_decode_stops_at_hop_ceiling(loopback):
    for _ in range(3):
        loopback.push_json({
            "candidates": [{
                "content": {"parts": [{"text": "x"}]},
                "finishReason": "CONTINUATION",
                "continuationToken": "again",
            }],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        })
    request = _generate_request()
    result = gld.long_decode(
        lambda body, *, stream, timeout: gn.send_generate_content(
            loopback.base_url, "gemini-4-flash", body, api_key="k", timeout=timeout,
        ),
        request, model="gemini-4-flash", timeout=10.0, max_hops=2,
    )
    assert len(loopback.requests) == 2
    assert result.continuation_exhausted is True
    assert result.finish_reason == "CONTINUATION"
