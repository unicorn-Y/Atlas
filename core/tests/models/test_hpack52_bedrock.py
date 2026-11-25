"""HPACK-52: Bedrock Converse transport (payload, self-healing, loopback HTTP)."""

from __future__ import annotations

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from atlas.models.cloud_transports import bedrock_converse as bc
from atlas.models.cloud_transports.common import OptionalDependencyError

pytestmark = pytest.mark.unit


class _Loopback:
    """Real ThreadingHTTPServer on 127.0.0.1:0 that records every request."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self._responses: list[tuple[int, dict]] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler contract
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.requests.append({
                        "path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "json": json.loads(raw.decode("utf-8") or "{}"),
                    })
                    status, payload = outer._responses.pop(0) if outer._responses else (500, {"message": "no canned response"})
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):  # silence the test log
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def push(self, status: int, payload: dict) -> None:
        with self._lock:
            self._responses.append((status, payload))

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


@pytest.fixture(autouse=True)
def _clean_cache_memory():
    bc.CACHE_POINT_REJECTIONS.clear()
    try:
        yield
    finally:
        bc.CACHE_POINT_REJECTIONS.clear()


def _signer(**_kwargs):
    return {"x-atlas-test-signature": "signed"}


def _converse_success(text: str = "OK") -> dict:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 10, "outputTokens": 3},
    }


def _claude_request(**overrides):
    messages = [
        {"role": "system", "content": "You are terse."},
        {"role": "user", "content": "hello"},
        {
            "role": "assistant",
            "content": "",
            "reasoning_details": [{"type": "thinking", "thinking": "plan", "signature": "sig-1"}],
            "tool_calls": [{
                "id": "call-1", "type": "function",
                "function": {"name": "lookup", "arguments": '{"q": "atlas"}'},
            }],
        },
        {"role": "tool", "tool_call_id": "call-1", "content": '{"ok": true}'},
        {"role": "assistant", "content": "done"},
    ]
    tools = [{"type": "function", "function": {
        "name": "lookup", "description": "Look up a term",
        "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
    }}]
    kwargs = dict(tools=tools, temperature=0.2, top_p=0.9, max_tokens=4096)
    kwargs.update(overrides)
    return bc.build_converse_request("anthropic.claude-sonnet-4-5-20250929-v1:0", messages, **kwargs)


# ---------------------------------------------------------------------------
# Payload conversion
# ---------------------------------------------------------------------------


def test_converse_payload_converts_messages_tools_and_inference():
    request = _claude_request()
    body = request.body

    assert request.family == "anthropic"
    assert body["system"][0] == {"text": "You are terse."}
    roles = [message["role"] for message in body["messages"]]
    assert roles == ["user", "assistant", "user", "assistant", "user"]

    user_blocks = body["messages"][0]["content"]
    assert user_blocks[0] == {"text": "hello"}

    assistant_blocks = body["messages"][1]["content"]
    assert assistant_blocks[0]["reasoningContent"]["reasoningText"] == {"text": "plan", "signature": "sig-1"}
    assert assistant_blocks[1] == {
        "toolUse": {"toolUseId": "call-1", "name": "lookup", "input": {"q": "atlas"}},
    }

    tool_result = body["messages"][2]["content"][0]["toolResult"]
    assert tool_result["toolUseId"] == "call-1"
    assert tool_result["content"] == [{"text": '{"ok": true}'}]

    assert body["toolConfig"]["tools"][0]["toolSpec"]["name"] == "lookup"
    assert body["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"] == {
        "type": "object", "properties": {"q": {"type": "string"}},
    }
    assert body["inferenceConfig"] == {"maxTokens": 4096, "temperature": 0.2, "topP": 0.9}
    assert "additionalModelRequestFields" not in body


def test_converse_payload_image_data_url_is_base64_on_the_wire():
    raw = b"\x89PNG-bytes"
    url = "data:image/png;base64," + base64.b64encode(raw).decode("ascii")
    request = bc.build_converse_request(
        "anthropic.claude-sonnet-4-5", [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}}]}],
        prompt_cache=False,
    )
    image = request.body["messages"][0]["content"][0]["image"]
    assert image["format"] == "png"
    assert base64.b64decode(image["source"]["bytes"]) == raw


def test_converse_payload_placeholder_and_alternation_padding():
    request = bc.build_converse_request(
        "meta.llama-3-70b", [{"role": "assistant", "content": "   "}], prompt_cache=False,
    )
    roles = [message["role"] for message in request.body["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert request.body["messages"][1]["content"] == [{"text": "(empty)"}]


def test_remote_image_url_degrades_to_text_reference():
    request = bc.build_converse_request(
        "anthropic.claude-sonnet-4-5",
        [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x/y.png"}}]}],
        prompt_cache=False,
    )
    assert request.body["messages"][0]["content"][0] == {"text": "[Image: https://x/y.png]"}


def test_converse_url_and_region_resolution():
    assert bc.converse_url("anthropic.claude-sonnet-4-5", "eu-central-1") == (
        "https://bedrock-runtime.eu-central-1.amazonaws.com/model/anthropic.claude-sonnet-4-5/converse"
    )
    assert bc.converse_url("anthropic.claude-sonnet-4-5", base_url="https://vpce.example/") == (
        "https://vpce.example/model/anthropic.claude-sonnet-4-5/converse"
    )
    assert bc.resolve_bedrock_region(env={}) == bc.DEFAULT_BEDROCK_REGION
    assert bc.resolve_bedrock_region(env={"AWS_REGION": "ap-northeast-1"}) == "ap-northeast-1"
    assert bc.resolve_bedrock_region("us-west-2", env={"AWS_REGION": "ap-northeast-1"}) == "us-west-2"


# ---------------------------------------------------------------------------
# cachePoint placement / rejection memory
# ---------------------------------------------------------------------------


def test_cache_point_positions_only_for_claude():
    messages = [{"role": "user", "content": []}, {"role": "assistant", "content": []}, {"role": "user", "content": []}]
    positions = bc.cache_point_positions("anthropic", messages)
    assert [str(position) for position in positions] == ["system", "tools", "messages[1]"]
    assert bc.cache_point_positions("nova", messages) == []
    assert bc.cache_point_positions("other", messages) == []


def test_claude_request_carries_cache_points_at_stable_boundaries():
    body = _claude_request().body
    assert body["system"][-1] == {"cachePoint": {"type": "default"}}
    assert body["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}
    tail_blocks = body["messages"][3]["content"]
    assert tail_blocks[-1] == {"cachePoint": {"type": "default"}}


def test_non_claude_request_never_carries_cache_points():
    request = bc.build_converse_request(
        "deepseek.r1-v1:0",
        [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        tools=[{"type": "function", "function": {"name": "f", "parameters": {"type": "object", "properties": {}}}}],
    )
    body = request.body
    assert all(block != {"cachePoint": {"type": "default"}} for block in body["system"])
    assert all(block != {"cachePoint": {"type": "default"}} for block in body["toolConfig"]["tools"])
    assert all(block != {"cachePoint": {"type": "default"}} for message in body["messages"] for block in message["content"])


def test_cache_point_rejection_memory_is_keyed_by_family_and_position():
    memory = bc.CachePointRejectionMemory()
    assert memory.allows("anthropic", "tools")
    memory.record("anthropic", bc.CachePointPosition("tools"))
    assert not memory.allows("anthropic", "tools")
    assert memory.allows("anthropic", "system")
    assert memory.allows("nova", "tools")
    assert memory.rejected("anthropic") == ("tools",)
    memory.clear()
    assert memory.allows("anthropic", "tools")


def test_cache_point_rejection_section_uses_json_pointer():
    text = 'ValidationException: #/toolConfig/tools/18: extraneous key [cachePoint] is not permitted'
    assert bc.cache_point_rejection_section(text) == "tools"
    assert bc.cache_point_rejection_section('Unknown parameter in system[2]: "cachePoint"') == "system"
    assert bc.cache_point_rejection_section("something else entirely") is None


def test_strip_helpers_return_the_same_object_when_noop():
    body = {"messages": [{"role": "user", "content": [{"text": "hi"}]}], "toolConfig": {"tools": []}}
    assert bc.strip_cache_points(body, "tools") is body
    assert bc.strip_cache_points(body, "system") is body
    assert bc.strip_cache_points(body, "messages") is body
    assert bc.strip_redacted_reasoning(body) is body

    with_marker = {
        "messages": [{"role": "user", "content": [{"text": "hi"}, {"cachePoint": {"type": "default"}}]}],
        "toolConfig": {"tools": [{"toolSpec": {"name": "f"}}, {"cachePoint": {"type": "default"}}]},
    }
    stripped = bc.strip_cache_points(with_marker, "tools")
    assert stripped is not with_marker
    assert all(block != {"cachePoint": {"type": "default"}} for block in stripped["toolConfig"]["tools"])


# ---------------------------------------------------------------------------
# Reasoning replay policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("model", "mode"), [
    ("anthropic.claude-opus-4-5", "signed"),
    ("deepseek.r1-v1:0", "strip"),
    ("moonshotai.kimi-k3", "strip"),
    ("openai.gpt-6-sol", "issuer"),
    ("amazon.nova-2-lite-v1:0", "unsigned"),
])
def test_reasoning_replay_policy_per_model(model, mode):
    assert bc.ReasoningReplayPolicy.for_model(model).mode == mode


def test_reasoning_policy_unsigned_strips_signatures_and_redacted():
    policy = bc.ReasoningReplayPolicy("unsigned")
    signed = {"reasoningContent": {"reasoningText": {"text": "thought", "signature": "sig"}}}
    assert policy.keep(signed, in_loop=False) == {"reasoningContent": {"reasoningText": {"text": "thought"}}}
    redacted = {"reasoningContent": {"redactedContent": b"sealed"}}
    assert policy.keep(redacted, in_loop=False) is None
    assert policy.keep(signed, in_loop=True) == signed


def test_reasoning_policy_issuer_drops_foreign_reasoning_and_keeps_own():
    policy = bc.ReasoningReplayPolicy.for_model("openai.gpt-6-sol")
    block = {"reasoningContent": {"reasoningText": {"text": "x"}}}
    assert policy.keep(block, in_loop=False) is None
    assert policy.keep(block, in_loop=True, own=True) == block


# ---------------------------------------------------------------------------
# Thinking parameters
# ---------------------------------------------------------------------------


def test_claude_thinking_lands_in_additional_model_request_fields():
    request = bc.build_converse_request(
        "anthropic.claude-sonnet-4-5", [{"role": "user", "content": "hi"}],
        max_tokens=8192, reasoning={"effort": "high"}, prompt_cache=False,
    )
    assert request.body["additionalModelRequestFields"] == {
        "thinking": {"type": "enabled", "budget_tokens": 8191},
    }
    assert request.body["inferenceConfig"]["maxTokens"] == 8192


def test_claude_thinking_disabled_shape():
    request = bc.build_converse_request(
        "anthropic.claude-sonnet-4-5", [{"role": "user", "content": "hi"}],
        reasoning={"enabled": False}, prompt_cache=False,
    )
    assert request.body["additionalModelRequestFields"] == {"thinking": {"type": "disabled"}}


def test_nova_reasoning_config_and_top_effort_clears_sampling():
    high = bc.build_converse_request(
        "amazon.nova-2-lite-v1:0", [{"role": "user", "content": "hi"}],
        temperature=0.5, top_p=0.7, max_tokens=2048,
        reasoning={"effort": "high"}, prompt_cache=False,
    )
    assert high.body["additionalModelRequestFields"] == {
        "reasoningConfig": {"type": "enabled", "maxReasoningEffort": "high"},
    }
    assert high.body.get("inferenceConfig", {}) == {}

    medium = bc.build_converse_request(
        "amazon.nova-2-lite-v1:0", [{"role": "user", "content": "hi"}],
        temperature=0.5, top_p=0.7, max_tokens=2048,
        reasoning={"effort": "medium"}, prompt_cache=False,
    )
    assert medium.body["additionalModelRequestFields"]["reasoningConfig"]["maxReasoningEffort"] == "medium"
    assert medium.body["inferenceConfig"] == {"maxTokens": 2048, "temperature": 0.5, "topP": 0.7}


# ---------------------------------------------------------------------------
# Loopback: real HTTP resend after cachePoint rejection
# ---------------------------------------------------------------------------


def test_loopback_cache_point_rejection_resend_learns_and_keeps_other_markers(loopback):
    request = _claude_request()
    assert request.body["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}
    loopback.push(400, {"message": (
        "ValidationException: #/toolConfig/tools/1: extraneous key [cachePoint] is not permitted"
    )})
    loopback.push(200, _converse_success("自愈成功"))

    result = bc.send_converse(
        request, signer=_signer, endpoint=f"{loopback.base_url}/model/{request.model}/converse", timeout=10.0,
    )

    assert result.text == "自愈成功"
    assert len(loopback.requests) == 2
    first, second = loopback.requests
    assert "/model/anthropic.claude-sonnet-4-5-20250929-v1:0/converse" == first["path"]
    assert first["headers"]["x-atlas-test-signature"] == "signed"
    assert first["json"]["toolConfig"]["tools"][-1] == {"cachePoint": {"type": "default"}}

    assert all(block != {"cachePoint": {"type": "default"}} for block in second["json"]["toolConfig"]["tools"])
    assert second["json"]["system"][-1] == {"cachePoint": {"type": "default"}}
    assert second["json"]["messages"][3]["content"][-1] == {"cachePoint": {"type": "default"}}
    assert not bc.CACHE_POINT_REJECTIONS.allows("anthropic", bc.CachePointPosition("tools"))

    # A later request built for the same family never re-adds the rejected marker.
    rebuilt = _claude_request()
    assert all(block != {"cachePoint": {"type": "default"}} for block in rebuilt.body["toolConfig"]["tools"])
    bc.CACHE_POINT_REJECTIONS.clear()


def test_loopback_redacted_reasoning_rejection_strips_and_resends(loopback):
    request = bc.build_converse_request(
        "anthropic.claude-sonnet-4-5",
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "answer",
                "reasoning_details": [
                    {"type": "thinking", "thinking": "kept", "signature": "sig"},
                    {"type": "redacted_thinking", "data": base64.b64encode(b"sealed").decode("ascii")},
                ],
            },
            {"role": "user", "content": "next"},
        ],
        prompt_cache=False,
    )
    assert any(
        "redactedContent" in block.get("reasoningContent", {})
        for message in request.body["messages"] for block in message["content"]
    )
    loopback.push(400, {"message": "ValidationException: The redacted content is sealed to another model"})
    loopback.push(200, _converse_success("stripped"))

    result = bc.send_converse(
        request, signer=_signer, endpoint=f"{loopback.base_url}/converse", timeout=10.0,
    )

    assert result.text == "stripped"
    assert len(loopback.requests) == 2
    assert all(
        "redactedContent" not in block.get("reasoningContent", {})
        for message in loopback.requests[1]["json"]["messages"] for block in message["content"]
    )
    assert any(
        block.get("reasoningContent", {}).get("reasoningText", {}).get("text") == "kept"
        for message in loopback.requests[1]["json"]["messages"] for block in message["content"]
    )


def test_loopback_non_cachepoint_error_raises():
    request = _claude_request()

    def failing_post(url, *, headers, body, timeout):
        from atlas.models.cloud_transports.common import HttpResponse

        return HttpResponse(400, {}, b'{"message": "ValidationException: unrelated"}')

    with pytest.raises(bc.BedrockConverseError) as excinfo:
        bc.send_converse(request, http_post=failing_post, signer=_signer, endpoint="https://example.invalid/x")
    assert excinfo.value.status_code == 400
    assert "unrelated" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Response normalization
# ---------------------------------------------------------------------------


def test_normalize_converse_response_text_tool_calls_and_usage():
    response = {
        "output": {"message": {"role": "assistant", "content": [
            {"text": "hello"},
            {"reasoningContent": {"reasoningText": {"text": "why", "signature": "sig"}}},
            {"reasoningContent": {"redactedContent": b"sealed"}},
            {"toolUse": {"toolUseId": "t1", "name": "lookup", "input": {"q": "x"}}},
        ]}},
        "stopReason": "tool_use",
        "usage": {"inputTokens": 10, "outputTokens": 4, "cacheReadInputTokens": 2, "cacheWriteInputTokens": 1},
    }
    result = bc.normalize_converse_response(response)

    assert result.text == "hello"
    assert result.finish_reason == "tool_calls"
    assert result.tool_calls == [{
        "id": "t1", "type": "function",
        "function": {"name": "lookup", "arguments": '{"q": "x"}'},
    }]
    assert result.usage == {
        "prompt_tokens": 13, "completion_tokens": 4, "total_tokens": 17,
        "cache_read_input_tokens": 2, "cache_creation_input_tokens": 1,
    }
    assert result.reasoning_content == "why"
    assert result.reasoning_details[0] == {"type": "thinking", "thinking": "why", "signature": "sig"}
    assert result.reasoning_details[1]["type"] == "redacted_thinking"
    assert base64.b64decode(result.reasoning_details[1]["data"]) == b"sealed"


# ---------------------------------------------------------------------------
# Signer seams
# ---------------------------------------------------------------------------


def test_missing_boto3_raises_actionable_error(monkeypatch):
    def _missing():
        raise OptionalDependencyError(
            "boto3 is not installed; the AWS Bedrock Converse transport requires it. Install with: pip install boto3"
        )

    monkeypatch.setattr(bc, "_load_boto3", _missing)
    with pytest.raises(OptionalDependencyError) as excinfo:
        bc.boto3_sigv4_signer("us-east-1")
    assert "pip install boto3" in str(excinfo.value)


def test_missing_aws_credentials_error_is_clear(monkeypatch):
    class _Session:
        def __init__(self, **_kwargs):
            pass

        def get_credentials(self):
            return None

    monkeypatch.setattr(bc, "_load_boto3", lambda: SimpleNamespace(Session=_Session))
    with pytest.raises(bc.BedrockConverseError) as excinfo:
        bc.boto3_sigv4_signer("us-east-1")
    assert "AWS credentials not found" in str(excinfo.value)
    assert "signer=" in str(excinfo.value)


def test_boto3_sigv4_signer_signs_headers_without_network():
    botocore_credentials = pytest.importorskip("botocore.credentials")
    credentials = botocore_credentials.Credentials("AKIDTEST", "SECRETTEST")
    sign = bc.boto3_sigv4_signer("us-east-1", credentials=credentials)
    headers = sign(
        method="POST",
        url="https://bedrock-runtime.us-east-1.amazonaws.com/model/anthropic.claude/converse",
        headers={"content-type": "application/json"},
        body=b"{}",
    )
    assert headers["Authorization"].startswith("AWS4-HMAC-SHA256")
    assert headers["X-Amz-Date"]
