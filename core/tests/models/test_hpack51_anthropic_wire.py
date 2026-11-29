"""Unit tests for the Anthropic Messages wire pass (HPACK-51 workstation 1)."""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from atlas.models import anthropic_wire as wire

pytestmark = pytest.mark.unit

TOOL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _blocks(messages):
    return [block for message in messages for block in message["content"]]


def _texts(messages):
    return [block.get("text") for block in _blocks(messages) if block.get("type") == "text"]


# ---------------------------------------------------------------------------
# Claude family matrix
# ---------------------------------------------------------------------------


def test_generation_parsing_and_legacy_detection():
    generation = wire.claude_generation("claude-opus-4-6")
    assert generation is not None and generation.version == (4, 6)
    snapshot = wire.claude_generation("claude-opus-4-20250514")
    assert snapshot is not None and snapshot.version == (4, 0)
    assert wire.claude_generation("claude-3-7-sonnet").version == (3, 7)
    assert wire.thinking_policy("claude-opus-4-5").manual
    assert wire.thinking_policy("claude-opus-4-6").adaptive
    assert wire.thinking_policy("claude-opus-4-7").forbids_sampling
    assert wire.thinking_policy("claude-haiku-4-5").mode == "none"
    assert wire.thinking_policy("some-future-claude").adaptive


def test_46_adaptive_thinking_and_xhigh_clamp():
    payload = wire.build_anthropic_payload(
        "claude-opus-4-6",
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"effort": "xhigh"}, "max_tokens": 4096},
    )
    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payload["output_config"] == {"effort": "max"}
    assert "budget_tokens" not in json.dumps(payload)


def test_47_never_sends_manual_thinking_or_sampling():
    payload = wire.build_anthropic_payload(
        "claude-sonnet-4-7",
        [{"role": "user", "content": "hello"}],
        kwargs={
            "reasoning_config": {"effort": "high"},
            "temperature": 0.4,
            "top_p": 0.9,
            "top_k": 5,
        },
    )
    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payload["output_config"] == {"effort": "high"}
    assert payload.get("thinking", {}).get("type") != "enabled"
    for key in ("temperature", "top_p", "top_k"):
        assert key not in payload


def test_47_strips_sampling_even_without_reasoning():
    payload = wire.build_anthropic_payload(
        "claude-opus-4-7",
        [{"role": "user", "content": "hello"}],
        kwargs={"temperature": 0.2, "top_p": 0.5},
    )
    assert "temperature" not in payload and "top_p" not in payload


def test_sonnet_5_5_disable_shape_is_between_tools():
    payload = wire.build_anthropic_payload(
        "claude-sonnet-5-5",
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"enabled": False}},
    )
    assert payload["thinking"] == {"type": "between_tools"}
    assert "disabled" not in json.dumps(payload)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-1"])
def test_mandatory_thinking_models_never_emit_disabled(model):
    payload = wire.build_anthropic_payload(
        model,
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"enabled": False}},
    )
    assert payload.get("thinking", {}).get("type") not in {"disabled", "between_tools"}
    assert "disabled" not in json.dumps(payload)


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-fable-5-1"])
def test_mandatory_thinking_models_use_adaptive_when_enabled(model):
    payload = wire.build_anthropic_payload(
        model,
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"effort": "high"}},
    )
    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payload["output_config"]["effort"] == "high"


def test_legacy_manual_budget_capped_at_max_tokens_minus_one():
    payload = wire.build_anthropic_payload(
        "claude-opus-4-5",
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"effort": "high"}, "max_tokens": 2048},
    )
    assert payload["thinking"]["type"] == "enabled"
    assert payload["thinking"]["budget_tokens"] == 2047
    assert payload["temperature"] == 1
    low = wire.build_anthropic_payload(
        "claude-opus-4-5",
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"effort": "low"}, "max_tokens": 8000},
    )
    assert low["thinking"]["budget_tokens"] == 4000
    assert low["max_tokens"] == 8000


def test_non_claude_compat_model_keeps_manual_thinking():
    payload = wire.build_anthropic_payload(
        "minimax-m2",
        [{"role": "user", "content": "hello"}],
        kwargs={"reasoning_config": {"effort": "medium"}, "max_tokens": 16000},
    )
    assert payload["thinking"]["type"] == "enabled"
    assert payload["thinking"]["budget_tokens"] == 8000


# ---------------------------------------------------------------------------
# sanitize_messages
# ---------------------------------------------------------------------------


def test_tool_ids_cleaned_with_deterministic_collisions():
    messages = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "call.a", "name": "one", "input": {}},
                {"type": "tool_use", "id": "call_a", "name": "two", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call.a", "content": "1"},
                {"type": "tool_result", "tool_use_id": "call_a", "content": "2"},
            ],
        },
    ]
    cleaned = wire.sanitize_messages(messages)
    tool_uses = [b for b in _blocks(cleaned) if b["type"] == "tool_use"]
    tool_results = [b for b in _blocks(cleaned) if b["type"] == "tool_result"]
    ids = [block["id"] for block in tool_uses]
    assert all(TOOL_ID_RE.match(block_id) for block_id in ids)
    assert len(set(ids)) == 2
    assert {block["tool_use_id"] for block in tool_results} == set(ids)
    # Input untouched (pure copy pass).
    assert messages[1]["content"][0]["id"] == "call.a"


def test_orphans_and_duplicates_pruned():
    messages = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "a", "name": "one", "input": {}},
                {"type": "tool_use", "id": "a", "name": "dupe", "input": {}},
                {"type": "tool_use", "id": "orphan", "name": "two", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "a", "content": "1"},
                {"type": "tool_result", "tool_use_id": "a", "content": "dup"},
                {"type": "tool_result", "tool_use_id": "stray", "content": "x"},
            ],
        },
    ]
    cleaned = wire.sanitize_messages(messages)
    tool_uses = [b for b in _blocks(cleaned) if b["type"] == "tool_use"]
    tool_results = [b for b in _blocks(cleaned) if b["type"] == "tool_result"]
    assert [block["id"] for block in tool_uses] == ["a"]
    assert [block["tool_use_id"] for block in tool_results] == ["a"]


def test_orphan_only_turn_gets_placeholder_text():
    messages = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "ghost", "name": "one", "input": {}},
            ],
        },
        {"role": "user", "content": "next"},
    ]
    cleaned = wire.sanitize_messages(messages)
    assert cleaned[1]["role"] == "assistant"
    assert cleaned[1]["content"] == [{"type": "text", "text": "(tool call removed)"}]


def test_roles_merged_and_leading_user_inserted():
    messages = [
        {"role": "assistant", "content": "summary first"},
        {"role": "user", "content": "one"},
        {"role": "user", "content": "two"},
    ]
    cleaned = wire.sanitize_messages(messages)
    assert cleaned[0]["role"] == "user"
    assert cleaned[0]["content"][0]["type"] == "text"
    assert cleaned[0]["content"][0]["text"].strip()
    roles = [message["role"] for message in cleaned]
    assert roles == ["user", "assistant", "user"]
    assert _texts(cleaned)[-2:] == ["one", "two"]


def test_blank_text_dropped_and_cache_breakpoints_migrated():
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "stable one", "cache_control": {"type": "ephemeral"}},
            ],
        },
        {"role": "assistant", "content": [{"type": "text", "text": "answer"}]},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "stable two"},
                {
                    "type": "text",
                    "text": "   ",
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                },
            ],
        },
        {"role": "assistant", "content": "done"},
        {"role": "user", "content": "tail"},
    ]
    cleaned = wire.sanitize_messages(messages)
    assert all("   " != block.get("text") for block in _blocks(cleaned))
    markers = [block for block in _blocks(cleaned) if isinstance(block.get("cache_control"), dict)]
    assert 1 <= len(markers) <= wire.MAX_CACHE_BREAKPOINTS
    for block in markers:
        assert block["type"] in {"text", "tool_use"}
        assert block["cache_control"]["ttl"] == "1h"


def test_cache_breakpoints_never_exceed_four():
    messages = []
    for index in range(8):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append(
            {
                "role": role,
                "content": [
                    {
                        "type": "text",
                        "text": f"turn {index}",
                        "cache_control": {"type": "ephemeral"},
                    },
                ],
            }
        )
    cleaned = wire.sanitize_messages(messages)
    markers = [block for block in _blocks(cleaned) if block.get("cache_control")]
    assert len(markers) == wire.MAX_CACHE_BREAKPOINTS
    # Breakpoints sit on stable earlier turns, not on the in-flight last message.
    assert all(marker is not cleaned[-1]["content"][-1] for marker in markers)


def test_redacted_thinking_replayed_verbatim():
    redacted = {"type": "redacted_thinking", "data": "ENCRYPTED-BLOB-=="}
    messages = [
        {"role": "user", "content": "think"},
        {"role": "assistant", "content": [redacted, {"type": "text", "text": "answer"}]},
    ]
    cleaned = wire.sanitize_messages(messages)
    replayed = next(block for block in _blocks(cleaned) if block["type"] == "redacted_thinking")
    assert replayed == redacted
    assert replayed is not redacted


def test_tool_result_with_image_blocks_survives_scrub():
    messages = [
        {"role": "user", "content": "look"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "shot", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "t1",
                    "content": [
                        {"type": "text", "text": "   "},
                        {
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/png", "data": "AA=="},
                        },
                    ],
                },
            ],
        },
    ]
    cleaned = wire.sanitize_messages(messages)
    result = next(block for block in _blocks(cleaned) if block["type"] == "tool_result")
    assert result["content"] == [
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA=="}},
    ]


def test_tool_result_with_pdf_document_blocks_survives_scrub():
    messages = [
        {"role": "user", "content": "read"},
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "t1", "name": "read_pdf", "input": {}},
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "t1",
            "content": [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": "JVBERi0xLjQ=",
                    },
                },
                {
                    "type": "file",
                    "file": {"url": "https://example.invalid/doc.pdf"},
                },
            ],
        },
    ]
    payload = wire.build_anthropic_payload("claude-sonnet-4-5", messages)
    result = next(
        block for block in payload["messages"][-1]["content"] if block["type"] == "tool_result"
    )
    assert result["content"] == [
        {
            "type": "document",
            "source": {
                "type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQ=",
            },
        },
        {
            "type": "document",
            "source": {"type": "url", "url": "https://example.invalid/doc.pdf"},
        },
    ]


# ---------------------------------------------------------------------------
# Endpoint classification, replay policy, headers
# ---------------------------------------------------------------------------


def test_endpoint_kind_and_replay_policy():
    assert wire.endpoint_kind(None, "anthropic") == "native"
    assert wire.endpoint_kind("https://api.anthropic.com", "anthropic") == "native"
    assert wire.endpoint_kind("https://api.minimax.io/anthropic", "minimax") == "minimax"
    assert wire.endpoint_kind("https://api.deepseek.com/anthropic", "deepseek") == "deepseek"
    assert wire.endpoint_kind("https://api.kimi.com/coding", "kimi") == "kimi"
    assert wire.endpoint_kind("https://relay.example.com/v1", "custom") == "third_party"
    assert wire.endpoint_kind("https://relay.example.com/anthropic", "custom") == "third_party"
    assert (
        wire.endpoint_kind("https://bedrock-runtime.us-east-1.amazonaws.com", "bedrock") == "native"
    )
    assert wire.endpoint_kind("https://us-east1-aiplatform.googleapis.com", "vertex") == "native"
    assert wire.endpoint_kind("https://x.services.ai.azure.com/anthropic", "azure") == "native"
    assert wire.replay_policy("native") == "signed"
    assert wire.replay_policy("minimax") == "issuer"
    assert wire.replay_policy("deepseek") == "unsigned"
    assert wire.replay_policy("kimi") == "strip"
    assert wire.replay_policy("third_party") == "strip"


def test_beta_table_only_declares_known_betas():
    direct = wire.build_headers(
        api_key="k",
        base_url=None,
        provider="anthropic",
        model="claude-opus-5-5",
        supports_1m=True,
    )
    assert direct["anthropic-version"] == wire.ANTHROPIC_VERSION
    declared = direct["anthropic-beta"].split(",")
    assert wire.INTERLEAVED_THINKING_BETA in declared
    assert wire.FINE_GRAINED_TOOL_STREAMING_BETA in declared
    assert wire.CONTEXT_1M_BETA in declared
    assert direct["x-api-key"] == "k"

    third_party = wire.build_headers(
        api_key="k",
        base_url="https://relay.example.com",
        provider="custom",
        supports_1m=True,
    )
    assert "anthropic-beta" not in third_party
    assert third_party["x-api-key"] == "k"

    minimax = wire.build_headers(
        api_key="k",
        base_url="https://api.minimax.io/anthropic",
        provider="minimax",
        supports_1m=True,
    )
    assert "anthropic-beta" not in minimax
    assert minimax["authorization"] == "Bearer k"

    unknown = wire.build_headers(
        api_key="k",
        base_url=None,
        provider="anthropic",
        betas=["made-up-beta-2026-01-01", wire.INTERLEAVED_THINKING_BETA],
    )
    assert "made-up" not in unknown.get("anthropic-beta", "")
    assert wire.INTERLEAVED_THINKING_BETA in unknown["anthropic-beta"]

    oauth = wire.build_headers(
        api_key="token",
        base_url=None,
        provider="anthropic",
        is_oauth=True,
    )
    assert oauth["authorization"] == "Bearer token"
    for beta in wire.OAUTH_BETAS:
        assert beta in oauth["anthropic-beta"]


def test_header_extra_cannot_override_reserved():
    headers = wire.build_headers(
        api_key="k",
        base_url=None,
        provider="anthropic",
        extra={"x-custom": "yes", "authorization": "leak", "anthropic-version": "nope"},
    )
    assert headers["x-custom"] == "yes"
    assert headers["anthropic-version"] == wire.ANTHROPIC_VERSION
    assert "authorization" not in headers


# ---------------------------------------------------------------------------
# Signature rejection memory
# ---------------------------------------------------------------------------


def test_signature_rejection_memory_filters_only_rejected():
    rejected = {"type": "thinking", "thinking": "a", "signature": "sig-a"}
    kept = {"type": "thinking", "thinking": "b", "signature": "sig-b"}
    redacted = {"type": "redacted_thinking", "data": "blob-a"}
    memory = wire.SignatureRejectionMemory(cap=8)
    assert memory.note_rejection([rejected, redacted]) == 2
    surviving = memory.filter_for_request([rejected, kept, redacted])
    assert surviving == [kept]
    assert len(memory) == 2
    # Unrelated signatures never match.
    assert memory.note_rejection([{"type": "thinking", "thinking": "c", "signature": "sig-c"}]) == 1
    assert len(memory) == 3


def test_signature_memory_is_capped():
    memory = wire.SignatureRejectionMemory(cap=2)
    for index in range(5):
        memory.note_rejection(
            [{"type": "thinking", "thinking": str(index), "signature": f"sig-{index}"}]
        )
    assert len(memory) == 2
    assert memory.rejected({"type": "thinking", "signature": "sig-4"})
    assert not memory.rejected({"type": "thinking", "signature": "sig-0"})


def test_signature_memory_filters_this_request_copy_only():
    bad = {"type": "thinking", "thinking": "stale", "signature": "sig-stale"}
    good = {"type": "thinking", "thinking": "fresh", "signature": "sig-fresh"}
    memory = wire.SignatureRejectionMemory()
    memory.note_rejection([bad])
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [bad, {"type": "text", "text": "answer"}]},
        {"role": "user", "content": "next"},
        {"role": "assistant", "content": [good, {"type": "text", "text": "answer 2"}]},
    ]
    payload = wire.build_anthropic_payload(
        "claude-opus-4-5",
        messages,
        kwargs={"signature_memory": memory},
    )
    thinking = [b for b in _blocks(payload["messages"]) if b["type"] == "thinking"]
    assert [block["signature"] for block in thinking] == ["sig-fresh"]
    # Canonical history untouched.
    assert messages[1]["content"][0] is bad


def test_thinking_replay_policy_filters_prior_blocks():
    signed = {"type": "thinking", "thinking": "signed", "signature": "sig"}
    unsigned = {"type": "thinking", "thinking": "unsigned"}
    redacted = {"type": "redacted_thinking", "data": "blob"}
    messages = [
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": [signed, unsigned, redacted, {"type": "text", "text": "a"}],
        },
        {"role": "user", "content": "next"},
    ]
    stripped = wire.build_anthropic_payload(
        "claude-opus-4-5",
        messages,
        kwargs={"thinking_replay": "strip"},
    )
    assert not [
        b for b in _blocks(stripped["messages"]) if b["type"] in {"thinking", "redacted_thinking"}
    ]

    unsigned_only = wire.build_anthropic_payload(
        "claude-opus-4-5",
        messages,
        kwargs={"thinking_replay": "unsigned"},
    )
    kept = [b for b in _blocks(unsigned_only["messages"]) if b["type"] == "thinking"]
    assert kept == [unsigned]

    signed_route = wire.build_anthropic_payload(
        "claude-opus-4-5",
        messages,
        kwargs={"thinking_replay": "signed"},
    )
    assert len([b for b in _blocks(signed_route["messages"]) if b["type"] == "thinking"]) == 2
    assert [b for b in _blocks(signed_route["messages"]) if b["type"] == "redacted_thinking"] == [
        redacted
    ]


# ---------------------------------------------------------------------------
# Real loopback acceptance: the built payload goes over real HTTP
# ---------------------------------------------------------------------------


class _MessagesHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received: dict = {}
    headers_received: dict = {}

    def do_POST(self):  # noqa: N802 - stdlib handler contract
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length)
        type(self).received = json.loads(body.decode("utf-8"))
        type(self).headers_received = {key.lower(): value for key, value in self.headers.items()}
        response = json.dumps(
            {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 3, "output_tokens": 1},
            }
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, *args):  # silence the test server
        return


def test_loopback_opus_5_5_payload_is_accepted_over_real_http():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MessagesHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        payload = wire.build_anthropic_payload(
            "claude-opus-5-5",
            [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hello"},
                {
                    "role": "assistant",
                    "content": [
                        {"type": "redacted_thinking", "data": "sealed"},
                        {"type": "text", "text": "prior"},
                    ],
                },
                {"role": "user", "content": "again"},
            ],
            kwargs={"reasoning_config": {"effort": "high"}, "temperature": 0.3, "stream": False},
        )
        headers = wire.build_headers(
            api_key="loopback-key",
            base_url="https://api.anthropic.com",
            provider="anthropic",
            supports_1m=True,
        )
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/messages"
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            response = client.post(url, headers=headers, json=payload)
        assert response.status_code == 200
        assert response.json()["content"][0]["text"] == "ok"

        received = _MessagesHandler.received
        assert received["model"] == "claude-opus-5-5"
        assert received["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert received["output_config"] == {"effort": "high"}
        assert "temperature" not in received
        redacted = [
            block
            for message in received["messages"]
            for block in message["content"]
            if block.get("type") == "redacted_thinking"
        ]
        assert redacted and redacted[0]["data"] == "sealed"
        assert _MessagesHandler.headers_received["x-api-key"] == "loopback-key"
        assert _MessagesHandler.headers_received["anthropic-version"] == wire.ANTHROPIC_VERSION
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
