"""End-to-end router wiring for Batch 1: real loopback HTTP, no HTTP mocks.

These tests exercise the integration seam (``ModelRouter.complete/stream`` plus
the actual payload builders) rather than the new modules in isolation, so a
future edit that stops calling the wire/carrier/cloud code fails here.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import pytest

from atlas.models.router import ModelRouter, RouteSpec

pytestmark = pytest.mark.unit


@contextmanager
def _serve(responder: Callable[[int, dict[str, Any], dict[str, str]], tuple[int, dict[str, str], bytes]]):
    """Real 127.0.0.1 HTTP server; records every JSON POST body and path."""
    records: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args: object) -> None:  # silence
            pass

        def do_POST(self) -> None:  # noqa: N802 — stdlib name
            length = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                body = {"_raw": raw.decode("utf-8", "replace")}
            headers = {key.lower(): value for key, value in self.headers.items()}
            records.append({"path": self.path, "headers": headers, "body": body})
            status, response_headers, payload = responder(len(records), body, headers)
            self.send_response(status)
            for name, value in response_headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield records, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def _json(status: int, payload: dict[str, Any]) -> tuple[int, dict[str, str], bytes]:
    return status, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8")


def _sse(events: list[dict[str, Any]]) -> tuple[int, dict[str, str], bytes]:
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    body += "data: [DONE]\n\n"
    return 200, {"content-type": "text/event-stream"}, body.encode("utf-8")


def _route(**overrides: Any) -> RouteSpec:
    values: dict[str, Any] = {
        "provider": "anthropic",
        "api_mode": "anthropic_messages",
        "model": "claude-opus-5-5",
        "wire_model": "claude-opus-5-5",
        "model_id": "claude-opus-5-5",
        "base_url": "",
        "key": "sk-test",
        "capabilities": {},
    }
    values.update(overrides)
    return RouteSpec(**values)


def _router() -> ModelRouter:
    return ModelRouter(object())


async def test_router_anthropic_opus_5_5_adaptive_payload_has_zero_violations() -> None:
    with _serve(lambda _n, _body, _headers: _json(200, {
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 4, "output_tokens": 1},
        "stop_reason": "end_turn",
    })) as (records, base):
        route = _route(base_url=f"{base}/v1")
        result = await _router().complete(
            route,
            [{"role": "user", "content": "hello"}],
            max_tokens=128,
            temperature=0.2,
            reasoning_config={"effort": "high"},
        )

    assert result.text == "ok"
    body = records[0]["body"]
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "high"}
    assert "budget_tokens" not in body["thinking"]
    # 4.7+ rejects any non-default sampling parameter and the manual block.
    assert "temperature" not in body
    assert "top_p" not in body and "top_k" not in body
    assert records[0]["headers"]["x-api-key"] == "sk-test"
    assert records[0]["headers"]["anthropic-version"] == "2023-06-01"


async def test_router_anthropic_sonnet_5_5_off_shape_is_between_tools() -> None:
    with _serve(lambda _n, _body, _headers: _json(200, {
        "content": [{"type": "text", "text": "ok"}], "usage": {"input_tokens": 1, "output_tokens": 1},
    })) as (records, base):
        route = _route(
            model="claude-sonnet-5-5", wire_model="claude-sonnet-5-5", model_id="claude-sonnet-5-5",
            base_url=f"{base}/v1",
        )
        await _router().complete(
            route, [{"role": "user", "content": "hello"}],
            reasoning_config={"enabled": False},
        )
    assert records[0]["body"]["thinking"] == {"type": "between_tools"}


async def test_router_codex_responses_round_trip_over_real_http() -> None:
    def respond(_n: int, _body: dict[str, Any], _headers: dict[str, str]):
        return _json(200, {
            "id": "resp_1",
            "status": "completed",
            "output": [
                {"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "codex ok"},
                ]},
            ],
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        })

    with _serve(respond) as (records, base):
        route = _route(
            provider="openai-codex", api_mode="codex_responses",
            model="gpt-5.6-codex", wire_model="gpt-5.6-codex", model_id="gpt-5.6-codex",
            base_url=f"{base}/v1", key="sk-codex",
        )
        result = await _router().complete(
            route,
            [
                {"role": "system", "content": "be brief"},
                {"role": "user", "content": "hello <|endoftext|>"},
            ],
            reasoning_config={"effort": "xhigh"},
        )

    assert result.text == "codex ok"
    request = records[0]
    assert request["path"] == "/v1/responses"
    assert request["headers"]["authorization"] == "Bearer sk-codex"
    body = request["body"]
    assert body["store"] is False
    assert "reasoning.encrypted_content" in body["include"]
    first_part = body["input"][0]["content"][0]
    assert first_part["type"] == "input_text"
    assert "<|endoftext|>" not in json.dumps(body)
    assert body["reasoning"]["effort"] in {"xhigh", "high"}


def test_router_codex_responses_streams_openai_chunks() -> None:
    events = [
        {"type": "response.output_text.delta", "delta": "stream "},
        {"type": "response.output_text.delta", "delta": "ok"},
        {"type": "response.output_item.done", "item": {
            "type": "function_call", "call_id": "c1", "name": "lookup", "arguments": '{"q":"x"}',
        }},
        {"type": "response.completed", "response": {
            "status": "completed",
            "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
        }},
    ]

    with _serve(lambda _n, _body, _headers: _sse(events)) as (_records, base):
        route = _route(
            provider="openai-codex", api_mode="codex_responses",
            model="gpt-5.6-codex", wire_model="gpt-5.6-codex", model_id="gpt-5.6-codex",
            base_url=f"{base}/v1", key="sk-codex",
        )
        chunks = list(_router().stream(route, [{"role": "user", "content": "hi"}]))

    text = "".join(
        str((chunk.get("choices") or [{}])[0].get("delta", {}).get("content") or "")
        for chunk in chunks
    )
    assert text == "stream ok"
    tool_deltas = [
        call
        for chunk in chunks
        for call in ((chunk.get("choices") or [{}])[0].get("delta", {}).get("tool_calls") or [])
    ]
    assert tool_deltas and tool_deltas[0]["function"]["name"] == "lookup"
    final = chunks[-1]
    assert final["choices"][0]["finish_reason"] == "stop"
    assert final["usage"]["total_tokens"] == 5


async def test_router_foundry_anthropic_injects_api_version_and_api_key(monkeypatch) -> None:
    monkeypatch.setenv("AZURE_FOUNDRY_API_VERSION", "2024-10-01-preview")

    with _serve(lambda _n, _body, _headers: _json(200, {
        "content": [{"type": "text", "text": "foundry ok"}],
        "usage": {"input_tokens": 2, "output_tokens": 1},
    })) as (records, base):
        route = _route(
            provider="azure-foundry", base_url=f"{base}/anthropic/v1", key="foundry-key",
        )
        result = await _router().complete(route, [{"role": "user", "content": "hi"}])

    assert result.text == "foundry ok"
    request = records[0]
    assert request["path"].startswith("/anthropic/v1/messages?")
    assert "api-version=2024-10-01-preview" in request["path"]
    assert request["headers"]["api-key"] == "foundry-key"
    assert "x-api-key" not in request["headers"]


async def test_router_bedrock_cache_point_rejection_heals_and_returns_text(monkeypatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret-key")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def respond(n: int, _body: dict[str, Any], _headers: dict[str, str]):
        if n == 1:
            return _json(400, {
                "message": (
                    "ValidationException: #/toolConfig/tools/1: extraneous key "
                    "[cachePoint] is not permitted"
                ),
            })
        return _json(200, {
            "output": {"message": {"role": "assistant", "content": [{"text": "bedrock ok"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 3, "outputTokens": 2},
        })

    tools = [{
        "type": "function",
        "function": {
            "name": "lookup",
            "description": "look up a value",
            "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    }]
    with _serve(respond) as (records, base):
        route = _route(
            provider="bedrock", api_mode="bedrock_converse",
            model="anthropic.claude-sonnet-4-5-20250929-v1:0",
            wire_model="anthropic.claude-sonnet-4-5-20250929-v1:0",
            model_id="bedrock-claude",
            base_url=base, key=None,
            capabilities={"bedrock_region": "us-east-1"},
        )
        result = await _router().complete(route, [{"role": "user", "content": "hi"}], tools=tools, max_tokens=64)

    assert result.text == "bedrock ok"
    assert len(records) == 2
    assert records[0]["path"].endswith("/converse")
    first_tools = records[0]["body"]["toolConfig"]["tools"]
    second_tools = records[1]["body"]["toolConfig"]["tools"]
    assert any(isinstance(tool, dict) and "cachePoint" in tool for tool in first_tools)
    assert not any(isinstance(tool, dict) and "cachePoint" in tool for tool in second_tools)
    assert records[0]["headers"]["authorization"].startswith("AWS4-HMAC-SHA256")


async def test_router_gemini_native_two_hop_long_decode_merges_usage() -> None:
    def respond(n: int, _body: dict[str, Any], _headers: dict[str, str]):
        if n == 1:
            return _json(200, {
                "candidates": [{
                    "content": {"role": "model", "parts": [{"text": "part-A "}]},
                    "finishReason": "CONTINUATION",
                    "continuationToken": "tok",
                }],
                "usageMetadata": {
                    "promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15,
                },
            })
        return _json(200, {
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "part-B"}]},
                "finishReason": "STOP",
            }],
            "usageMetadata": {
                "promptTokenCount": 8, "candidatesTokenCount": 3, "totalTokenCount": 11,
            },
        })

    with _serve(respond) as (records, base):
        route = _route(
            provider="google", api_mode="gemini_native",
            model="gemini-4-flash", wire_model="gemini-4-flash", model_id="gemini-4-flash",
            base_url=f"{base}/v1beta", key="g-key",
        )
        result = await _router().complete(
            route, [{"role": "user", "content": "hi"}], reasoning_config={"effort": "max"},
        )

    assert result.text == "part-A part-B"
    assert len(records) == 2
    assert records[0]["path"].endswith(":generateContent")
    assert records[0]["headers"]["x-goog-api-key"] == "g-key"
    assert records[1]["body"] == {**records[0]["body"], "continuationToken": "tok"}
    assert result.usage["total_tokens"] == 26
    assert result.usage["prompt_tokens"] == 18

class _MemoryStore:
    def __init__(self, secrets: dict[str, str]) -> None:
        self.secrets = secrets

    def get(self, key: str) -> str | None:
        return self.secrets.get(key)

    def set(self, key: str, value: str) -> None:
        self.secrets[key] = value

    def delete(self, key: str) -> None:
        self.secrets.pop(key, None)


class _PoolManager:
    """Minimal ModelManager surface the router needs, with a real CredentialPool."""

    gateway_base_url = ""
    gateway_api_key = ""

    def __init__(self, model_id: str, base_url: str, pool: Any) -> None:
        self.models = [{
            "id": model_id, "provider": "deepseek", "atlas_provider": "deepseek",
            "litellm_model": f"deepseek/{model_id}", "native_model": model_id,
        }]
        self._base_url = base_url
        self._pool = pool

    def list_models(self):
        return self.models

    def provider_config(self, provider_id: str):
        return {"base_url": self._base_url, "keys": [{"id": "k1"}, {"id": "k2"}]}

    def resolve_api_key(self, provider_id: str):
        return None

    def resolve_model_api_key(self, model_id: str):
        return None

    def credential_pool(self, provider_id: str):
        return self._pool

    def get_api_mode_override(self, provider_id: str):
        return None

    def get_api_mode_probe(self, provider_id: str):
        return None

    def set_api_mode_probe(self, provider_id: str, value: dict) -> None:
        return None


def test_router_complete_for_rotates_credentials_on_429_then_succeeds() -> None:
    from atlas.config import load_user_settings, save_user_settings
    from atlas.models.credential_pool import CredentialPool

    data = load_user_settings()
    providers = data.setdefault("providers", {})
    providers["deepseek"] = {
        "base_url": None,
        "keys": [
            {"id": "k1", "label": "primary"},
            {"id": "k2", "label": "backup"},
        ],
    }
    save_user_settings(data)
    store = _MemoryStore({
        "atlas.provider.deepseek.key.k1": "sk-key-one",
        "atlas.provider.deepseek.key.k2": "sk-key-two",
    })
    pool = CredentialPool("deepseek", store=store)

    def respond(_n: int, _body: dict[str, Any], headers: dict[str, str]):
        if headers.get("authorization") == "Bearer sk-key-one":
            return 429, {"content-type": "application/json", "retry-after": "0"}, json.dumps(
                {"error": {"message": "rate limit exceeded"}}
            ).encode("utf-8")
        return _json(200, {
            "id": "chatcmpl-1", "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "rotated ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        })

    with _serve(respond) as (records, base):
        manager = _PoolManager("modelA", f"{base}/v1", pool)
        import asyncio

        result = asyncio.run(ModelRouter(manager).complete_for("modelA", "compression", [
            {"role": "user", "content": "hello"},
        ]))

    assert result.text == "rotated ok"
    assert records[-1]["headers"]["authorization"] == "Bearer sk-key-two"
    first = next(entry for entry in pool.entries() if entry.id == "k1")
    second = next(entry for entry in pool.entries() if entry.id == "k2")
    assert "modelA" in first.model_cooldowns
    assert second.model_cooldowns == {}


def test_router_kimi_must_echo_pads_reasoning_and_repairs_truncated_args() -> None:
    import asyncio

    with _serve(lambda _n, _body, _headers: _json(200, {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
    })) as (records, base):
        route = _route(
            provider="kimi-coding", api_mode="chat_completions",
            model="kimi-k3", wire_model="kimi-k3", model_id="kimi-k3",
            base_url=f"{base}/v1", key="sk-kimi",
        )
        result = asyncio.run(ModelRouter(object()).complete(route, [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant", "content": "",
                "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "lookup", "arguments": '{"q": "x"'},
                }],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "found"},
            {"role": "user", "content": "continue"},
        ]))

    assert result.text == "ok"
    messages = records[0]["body"]["messages"]
    assistant = next(message for message in messages if message.get("role") == "assistant")
    assert assistant["reasoning_content"] == " "
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"q": "x"}


def test_router_dashscope_preserve_thinking_extra_is_wired() -> None:
    import asyncio

    with _serve(lambda _n, _body, _headers: _json(200, {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })) as (records, base):
        route = _route(
            provider="dashscope", api_mode="chat_completions",
            model="qwen3.6-max", wire_model="qwen3.6-max", model_id="qwen3.6-max",
            base_url=f"{base}/v1", key="sk-qwen",
        )
        asyncio.run(ModelRouter(object()).complete(
            route, [{"role": "user", "content": "hi"}],
            reasoning_config={"effort": "high"},
        ))

    body = records[0]["body"]
    assert body["preserve_thinking"] is True
    assert body["enable_thinking"] is True


def test_router_lmstudio_omits_unsupported_effort_instead_of_substituting() -> None:
    import asyncio

    with _serve(lambda _n, _body, _headers: _json(200, {
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })) as (records, base):
        route = _route(
            provider="lmstudio", api_mode="chat_completions",
            model="local-model", wire_model="local-model", model_id="local-model",
            base_url=f"{base}/v1", key=None,
            capabilities={"lmstudio_reasoning_options": ["off", "low"]},
        )
        asyncio.run(ModelRouter(object()).complete(
            route, [{"role": "user", "content": "hi"}],
            reasoning_config={"effort": "high"},
        ))

    assert "reasoning_effort" not in records[0]["body"]


def test_router_xai_slash_enum_reactive_retry_over_real_http() -> None:
    import asyncio

    def respond(n: int, body: dict[str, Any], _headers: dict[str, str]):
        if n == 1:
            return _json(400, {
                "error": "grammar compile error: enum values must not contain '/' before token emission",
            })
        return _json(200, {
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "sanitized ok"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        })

    tools = [{
        "type": "function",
        "function": {
            "name": "pick_model",
            "parameters": {
                "type": "object",
                "properties": {"model": {"type": "string", "enum": [
                    "Qwen/Qwen3.5-72B", "deepseek-ai/DeepSeek-V3.2",
                ]}},
            },
        },
    }]
    with _serve(respond) as (records, base):
        route = _route(
            provider="xai", api_mode="chat_completions",
            model="grok-4.6", wire_model="grok-4.6", model_id="grok-4.6",
            base_url=f"{base}/v1", key="sk-xai",
        )
        result = asyncio.run(ModelRouter(object()).complete(
            route, [{"role": "user", "content": "hi"}], tools=tools,
        ))

    assert result.text == "sanitized ok"
    assert len(records) == 2
    first_enum = records[0]["body"]["tools"][0]["function"]["parameters"]["properties"]["model"]["enum"]
    assert "Qwen/Qwen3.5-72B" in first_enum
    second_params = records[1]["body"]["tools"][0]["function"]["parameters"]["properties"]["model"]
    assert "enum" not in second_params


def test_router_promotes_reasoning_only_answer_only_on_trusted_route() -> None:
    import asyncio

    def respond(_n: int, _body: dict[str, Any], _headers: dict[str, str]):
        return _json(200, {
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "", "reasoning_content": "the answer"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
        })

    with _serve(respond) as (_records, base):
        trusted = _route(
            provider="custom", api_mode="chat_completions",
            model="local-parser", wire_model="local-parser", model_id="local-parser",
            base_url=f"{base}/v1", key=None,
            capabilities={"answer_in_reasoning": True},
        )
        untrusted = _route(
            provider="openrouter", api_mode="chat_completions",
            model="some/model", wire_model="some/model", model_id="some/model",
            base_url=f"{base}/v1", key="sk-or",
        )
        router = ModelRouter(object())
        promoted = asyncio.run(router.complete(trusted, [{"role": "user", "content": "hi"}]))
        refused = asyncio.run(router.complete(untrusted, [{"role": "user", "content": "hi"}]))

    assert promoted.text == "the answer"
    assert refused.text == ""
