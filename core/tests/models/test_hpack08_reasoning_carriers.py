"""HPACK-08 cross-provider reasoning carrier policy, must-echo pad and rejection learning."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.models.providers import (
    RejectedCarrierMemory,
    apply_reasoning_content_policy,
    needs_reasoning_echo,
    reasoning_echo_family,
    reasoning_replay_route,
    rejected_reasoning_fields,
    route_reasoning_carriers,
)

pytestmark = pytest.mark.unit

RC = "reasoning_content"
R = "reasoning"
RD = "reasoning_details"


def test_echo_family_table_covers_kimi_deepseek_mimo_missingno():
    assert reasoning_echo_family("kimi-coding", "k3", "https://api.moonshot.ai/v1") == "kimi"
    assert reasoning_echo_family("custom", "k3", "https://api.kimi.com/coding/v1") == "kimi"
    assert reasoning_echo_family("deepseek", "deepseek-v4", "https://api.deepseek.com/v1") == "deepseek"
    assert reasoning_echo_family("custom", "deepseek-v4-flash", "https://relay.example/v1") == "deepseek"
    assert reasoning_echo_family("xiaomi", "mimo-v2-omni", "https://api.xiaomimimo.com/v1") == "mimo"
    assert reasoning_echo_family("nous", "stealth/missingno", "https://inference.example/v1") == "missingno"
    assert reasoning_echo_family("openrouter", "gpt-6", "https://openrouter.ai/api/v1") is None
    assert needs_reasoning_echo("deepseek", "deepseek-v4", "http://127.0.0.1:9000/v1") is True
    assert needs_reasoning_echo("openai", "gpt-6", "https://api.openai.com/v1") is False


def test_strict_hosts_route_reads_zero_carriers():
    assert route_reasoning_carriers("custom", "https://api.groq.com/openai/v1") == frozenset()
    assert route_reasoning_carriers("mistral", "https://api.mistral.ai/v1") == frozenset()
    assert route_reasoning_carriers("custom", "https://hunyuan.cloud.tencent.com/v1") == frozenset()
    assert route_reasoning_carriers("cerebras", "https://api.cerebras.ai/v1") == frozenset()
    assert route_reasoning_carriers("sambanova", "https://api.sambanova.ai/v1") == frozenset()


def test_route_specific_carrier_sets():
    assert route_reasoning_carriers("fireworks", "https://api.fireworks.ai/inference/v1") == {RC}
    assert route_reasoning_carriers("openrouter", "https://openrouter.ai/api/v1") == {RC, R, RD}
    assert route_reasoning_carriers("novita", "https://api.novita.ai/openai/v1") == {RC, RD}
    assert route_reasoning_carriers("ollama-cloud", "https://ollama.com/v1") == {RC, R}
    # Local llama.cpp/SGLang vs vLLM/Ollama: a local host keeps both keys.
    assert route_reasoning_carriers("custom", "http://127.0.0.1:8080/v1") == {RC, R}
    # A remote unnamed custom endpoint gets the de-facto standard only (strict serde
    # gateways aliasing reasoning → reasoning_content reject both keys).
    assert route_reasoning_carriers("custom", "https://gateway.example.com/v1") == {RC}


def test_apply_policy_returns_wire_copy_and_pads_must_echo_with_single_space():
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "f", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
    ]
    wire = apply_reasoning_content_policy(messages, "deepseek", "https://api.deepseek.com/v1", "deepseek-v4")
    assert wire[1][RC] == " "          # single space, never ""
    assert wire[1][RC] != ""
    assert RC not in messages[1]      # stored history untouched
    assert wire[0] is not messages[0] # copy
    # Empty stored value is upgraded to the pad, not replayed as "".
    empty = apply_reasoning_content_policy(
        [{"role": "assistant", "content": "x", RC: ""}], "kimi-coding", "https://api.moonshot.ai/v1", "k3",
    )
    assert empty[0][RC] == " "


def test_apply_policy_keeps_only_the_route_carrier_and_its_text():
    source = [{"role": "assistant", "content": "done", RC: "thinking...", R: "thinking...", RD: [{"type": "x"}]}]
    deepseek = apply_reasoning_content_policy(source, "deepseek", "https://api.deepseek.com/v1", "deepseek-v4")
    assert deepseek[0][RC] == "thinking..."
    assert R not in deepseek[0] and RD not in deepseek[0]
    assert source[0][R] == "thinking..." and source[0][RD]  # history keeps every carrier
    openrouter = apply_reasoning_content_policy(source, "openrouter", "https://openrouter.ai/api/v1", "m")
    assert openrouter[0][RC] == "thinking..." and openrouter[0][R] == "thinking..." and openrouter[0][RD]
    strict = apply_reasoning_content_policy(source, "custom", "https://api.groq.com/openai/v1", "m")
    assert RC not in strict[0] and R not in strict[0] and RD not in strict[0]


def test_apply_policy_preserves_private_native_details_on_strict_routes():
    private = [{"type": "gemini.native_assistant", "data": "opaque"}, {"type": "reasoning.text", "text": "x"}]
    wire = apply_reasoning_content_policy(
        [{"role": "assistant", "content": "ok", RD: private}], "deepseek", "https://api.deepseek.com/v1", "m",
    )
    assert wire[0][RD] == [{"type": "gemini.native_assistant", "data": "opaque"}]


def test_non_chat_wire_only_pads_reasoning_content():
    # Native-adapter wire keeps the pre-replay contract: an explicit RC is kept,
    # a reasoning-only turn is converted, and unrelated carriers are untouched.
    messages = [{"role": "assistant", "content": "x", R: "other", RD: [{"type": "redacted_thinking"}]}]
    wire = apply_reasoning_content_policy(messages, "deepseek", "https://api.deepseek.com/v1", "m",
                                          api_mode="anthropic_messages")
    assert wire[0][RC] == "other"   # readable reasoning fills the pad on a non-tool turn
    assert wire[0][R] == "other"
    assert wire[0][RD] == [{"type": "redacted_thinking"}]
    tool_turn = [{"role": "assistant", "content": None, R: "other",
                  "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "f", "arguments": "{}"}}]}]
    padded = apply_reasoning_content_policy(tool_turn, "deepseek", "https://api.deepseek.com/v1", "m",
                                             api_mode="anthropic_messages")
    assert padded[0][RC] == " "  # a tool-call turn is padded instead of converting another provider's key
    assert padded[0][R] == "other"


def test_reasoning_replay_route_strict_never_pads():
    route = reasoning_replay_route("custom", "m", "https://api.groq.com/openai/v1")
    assert route.carriers == frozenset() and route.pad is False


def test_rejection_parser_widens_unknown_field_drops():
    sent = [{"role": "assistant", RC: "x", R: "x", RD: [{"type": "t"}]}]
    assert rejected_reasoning_fields(
        "Extra inputs are not permitted: reasoning_details", sent,
    ) == {RD, R}
    assert rejected_reasoning_fields("unknown field `reasoning_content`", sent) == {RC, R, RD}
    # A duplicate alias collision keeps the field the schema reads.
    assert rejected_reasoning_fields("duplicate field `reasoning`", sent) == {R}
    assert rejected_reasoning_fields("model not found", sent) == frozenset()
    assert rejected_reasoning_fields(None, None) == frozenset()


def test_rejection_memory_learns_once_and_strips_on_later_calls():
    memory = RejectedCarrierMemory()
    host = "https://api.strict.example/v1"
    error = '{"error": "Extra inputs are not permitted: reasoning_details is unsupported"}'
    newly = memory.note_rejection("custom", host, "model-a", error)
    assert newly == {RD, R}
    assert memory.rejected("custom", host, "model-a") == {RD, R}
    messages = [{"role": "assistant", "content": "x", RC: "t", R: "t", RD: [{"type": "t"}]}]
    wire = memory.filter_messages(messages, "custom", host, "model-a")
    assert RC in wire[0]
    assert R not in wire[0] and RD not in wire[0]
    # Repeat rejection of an already-learned key returns empty (no retry loop).
    assert memory.note_rejection("custom", host, "model-a", error) == frozenset()
    # A sibling model on the same gateway keeps its carriers.
    assert memory.rejected("custom", host, "model-b") == frozenset()
    # Must-echo routes never learn away reasoning_content (a 400 naming it is a value complaint).
    assert memory.note_rejection(
        "deepseek", "https://api.deepseek.com/v1", "deepseek-v4",
        "unknown field: reasoning_content must not be empty",
    ) == frozenset()
    assert memory.note_rejection("deepseek", "https://api.deepseek.com/v1", "deepseek-v4", None) == frozenset()
    assert memory.note_rejection("deepseek", "https://api.deepseek.com/v1", "deepseek-v4", object()) == frozenset()


class _MustEchoChatHandler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        assistant_reasoning = [
            message.get(RC) for message in payload.get("messages", [])
            if isinstance(message, dict) and message.get("role") == "assistant"
        ]
        self.server.requests.append({  # type: ignore[attr-defined]
            "model": payload.get("model"),
            "assistant_reasoning": assistant_reasoning,
        })
        if any(not isinstance(value, str) or value == "" for value in assistant_reasoning):
            body = {"error": {"message": "reasoning_content is required on every assistant turn", "type": "invalid_request_error"}}
            raw = json.dumps(body).encode()
            self.send_response(400)
        else:
            body = {"choices": [{"message": {"role": "assistant", "content": "sunny"}}]}
            raw = json.dumps(body).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("provider,model", [("deepseek", "deepseek-v4"), ("kimi-coding", "k3")])
def test_loopback_must_echo_400_then_pad_then_200(provider, model):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MustEchoChatHandler)
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    messages = [
        {"role": "user", "content": "weather?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        {"role": "user", "content": "thanks"},
    ]
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            first = client.post(
                f"{base_url}/chat/completions", json={"model": model, "messages": messages},
            )
            assert first.status_code == 400  # missing reasoning_content must-echo
            wire = apply_reasoning_content_policy(messages, provider, base_url, model)
            second = client.post(
                f"{base_url}/chat/completions", json={"model": model, "messages": wire},
            )
        assert second.status_code == 200  # pad makes the same turn acceptable
        observed = server.requests  # type: ignore[attr-defined]
        assert len(observed) == 2
        assert observed[0]["assistant_reasoning"] == [None]
        assert observed[0]["assistant_reasoning"] != [""]
        assert observed[1]["assistant_reasoning"] == [" "]
    finally:
        server.shutdown()
        server.server_close()