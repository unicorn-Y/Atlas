"""T6-15: the DeepSeek image grid inside Atlas' production metering path.

Uses real PNG bytes (not just a synthetic header) and, for the provider-priority
case, Atlas' loopback chat-completions fixture through the normal
``ModelRouter.complete`` transport. No real provider credential or paid call.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import zlib
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.engine.agent.token_meter import price_surface_nodes, route_image_pricer
from atlas.engine.kernel.model_call import ModelCallError, _budget_input_estimate, complete_stream
from atlas.models.image_tokens import (
    MAX_IMAGE_TOKENS,
    deepseek_image_tokens_for_part,
    image_dimensions_from_data_url,
    strip_image_payloads,
)
from atlas.models.router import ModelRouter, RouteSpec
from atlas.usage import RunUsageBudget, use_run_usage_budget
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

pytestmark = pytest.mark.unit


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + kind
        + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _real_png(width: int, height: int) -> bytes:
    """A complete, decodable RGB PNG (signature, IHDR, IDAT, IEND)."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + b"\x00\x00\x00" * width
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(row * height, 9))
        + _png_chunk(b"IEND", b"")
    )


def _data_url(payload: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(payload).decode("ascii")


def _image_part(payload: bytes, *, width: int | None = None) -> dict[str, Any]:
    part: dict[str, Any] = {"type": "image_url", "image_url": {"url": _data_url(payload)}}
    if width is not None:
        part["width"] = width
        part["height"] = width
    return part


def _messages(*parts: dict[str, Any], text: str = "what is this") -> list[dict[str, Any]]:
    return [{"role": "user", "content": [{"type": "text", "text": text}, *parts]}]


def _grid_pricer():
    pricer = route_image_pricer({"id": "deepseek-v4.1-flash", "provider": "d1api"})
    assert pricer is not None
    return pricer


def test_real_png_is_recognised_and_priced_by_its_dimensions() -> None:
    small = _data_url(_real_png(100, 100))
    medium = _data_url(_real_png(544, 544))
    large = _data_url(_real_png(800, 800))

    assert tuple(image_dimensions_from_data_url(small)) == (100, 100)
    assert tuple(image_dimensions_from_data_url(medium)) == (544, 544)
    assert tuple(image_dimensions_from_data_url(large)) == (800, 800)
    assert deepseek_image_tokens_for_part(_image_part(_real_png(100, 100))) == 184
    assert deepseek_image_tokens_for_part(_image_part(_real_png(544, 544))) == 184
    assert deepseek_image_tokens_for_part(_image_part(_real_png(800, 800))) == 422


def test_same_image_url_and_inline_forms_keep_their_documented_semantics() -> None:
    payload = _real_png(800, 800)
    inline = _image_part(payload)
    remote = {"type": "image_url", "image_url": {"url": "https://example.com/same.png"}}
    remote_with_dimensions = {
        "type": "image_url",
        "image_url": {"url": "https://example.com/same.png"},
        "width": 800,
        "height": 800,
    }
    anthropic = {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": "image/png",
            "data": base64.b64encode(payload).decode("ascii"),
        },
    }

    assert deepseek_image_tokens_for_part(inline) == 422
    assert deepseek_image_tokens_for_part(anthropic) == 422
    # No fetch: a remote URL without dimensions uses the provider cap.
    assert deepseek_image_tokens_for_part(remote) == MAX_IMAGE_TOKENS
    # Explicit dimensions win because they need no payload decoding.
    assert deepseek_image_tokens_for_part(remote_with_dimensions) == 422

    prices = _grid_pricer()({}, [inline, inline, remote, remote_with_dimensions, anthropic])
    assert [price["visual_tokens"] for price in prices] == [422, 422, MAX_IMAGE_TOKENS, 422, 422]
    # Every occurrence is charged; the grid never deduplicates repeated images.
    assert sum(price["visual_tokens"] for price in prices) == 422 * 4 + MAX_IMAGE_TOKENS
    assert all(price["text"] == "" for price in prices)


def test_grid_pricer_prices_each_image_by_its_own_size() -> None:
    parts = [
        _image_part(_real_png(800, 800)),
        _image_part(_real_png(100, 100)),
        _image_part(_real_png(640, 480)),
    ]
    prices = route_image_pricer({"provider": "deepseek"})({}, parts)
    assert [price["visual_tokens"] for price in prices] == [422, 184, 206]


def test_unrecognised_image_payload_still_uses_the_provider_cap() -> None:
    part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,bm90LWltYWdl"}}
    assert deepseek_image_tokens_for_part(part) == MAX_IMAGE_TOKENS


def test_explicit_model_image_pricing_still_overrides_the_grid() -> None:
    pricer = route_image_pricer({
        "id": "deepseek-v4.1-flash",
        "image_pricing": {"visual_tokens": 800, "text": "[image]"},
    })
    assert pricer is not None
    prices = pricer(
        {"model": "deepseek-v4.1-flash"},
        [_image_part(_real_png(800, 800)), _image_part(_real_png(100, 100))],
    )
    assert prices == [
        {"visual_tokens": 800, "text": "[image]"},
        {"visual_tokens": 800, "text": "[image]"},
    ]


def test_non_deepseek_entries_keep_the_fixed_heuristic() -> None:
    assert route_image_pricer({}) is None
    assert route_image_pricer({"id": "gpt-4o", "provider": "openai"}) is None
    assert route_image_pricer(None) is None


def test_surface_metering_never_counts_base64_as_text_tokens() -> None:
    # A valid PNG header followed by padding: the header yields 800x800 (422
    # grid tokens), while a text estimator that saw the payload would report
    # >130k tokens for the base64 alone.
    payload = _real_png(800, 800) + b"\x00" * 400_000
    message = _messages(_image_part(payload), text="describe this")[0]
    nodes = [{"seq": 0, "message": message}]

    priced = price_surface_nodes(
        nodes,
        route={"model": "deepseek-v4.1-flash", "provider": "d1api"},
        image_pricing=_grid_pricer(),
    )
    assert priced["image_tokens"] == 422
    node = priced["nodes"][0]
    # Existing consumers expect the exact node shape; the grid total lives at
    # the result's top level, never as a new per-node key.
    assert set(node) == {"seq", "tokens", "heuristic_tokens"}
    assert node["tokens"] < 2000

    heuristic = price_surface_nodes(
        nodes, route={"model": "deepseek-v4.1-flash", "provider": "d1api"},
    )
    assert heuristic["image_tokens"] == 0
    assert heuristic["nodes"][0]["tokens"] < 100
    # Metering is a pure projection: the request message is never mutated.
    assert message["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert len(message["content"][1]["image_url"]["url"]) > 500_000


def test_surface_metering_prices_multimodal_envelope_images() -> None:
    message = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": {
            "_multimodal": True,
            "text_summary": "browser screenshot",
            "content": [_image_part(_real_png(800, 800))],
        },
    }
    priced = price_surface_nodes(
        [{"seq": 0, "message": message}],
        route={"model": "deepseek-v4.1-flash"},
        image_pricing=_grid_pricer(),
    )
    assert priced["image_tokens"] == 422
    assert priced["nodes"][0]["tokens"] < 2000
    assert message["content"]["content"][0]["type"] == "image_url"


def test_text_only_nodes_are_identical_with_or_without_grid_pricing() -> None:
    nodes = [{"seq": 0, "message": {"role": "user", "content": "plain text only"}}]
    plain = price_surface_nodes(nodes, route={"model": "deepseek-v4.1-flash"})
    priced = price_surface_nodes(
        nodes, route={"model": "deepseek-v4.1-flash"}, image_pricing=_grid_pricer(),
    )
    assert priced == plain


class _RecordingBudget:
    """Abort at reserve() while recording the estimate the router would use."""

    cost_limit_usd = None

    def __init__(self) -> None:
        self.estimates: list[int] = []

    def reserve(self, request_id: str, estimated_input_tokens: int, **kwargs: Any) -> bool:
        self.estimates.append(estimated_input_tokens)
        return False

    def release(self, request_id: str) -> None:
        return None

    def record(self, tokens: Any) -> None:
        return None


def _budget_estimate(monkeypatch: pytest.MonkeyPatch, provider: str, wire_model: str,
                     messages: list[dict[str, Any]]) -> int:
    import atlas.models.tokens as tokens_module
    import atlas.usage as usage_module

    budget = _RecordingBudget()
    monkeypatch.setattr(
        tokens_module, "estimate_tokens",
        lambda value, **kwargs: (len(value) + 3) // 4 if isinstance(value, str)
        else (len(json.dumps(value)) + 3) // 4,
    )
    monkeypatch.setattr(usage_module, "env_run_usage_budget", lambda: budget)
    route = RouteSpec(
        provider=provider, api_mode="openai", model=f"{provider}/model",
        base_url="https://example.invalid", wire_model=wire_model,
    )
    with pytest.raises(RuntimeError, match="not sent"):
        asyncio.run(ModelRouter(object()).complete(route, messages))
    assert len(budget.estimates) == 1
    return budget.estimates[0]


def test_router_budget_prices_images_apart_from_the_base64_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = _real_png(800, 800) + b"\x00" * 400_000
    messages = _messages(_image_part(payload), text="what is this")
    stripped = strip_image_payloads(messages)
    text_estimate = max(
        1, (len("\n".join(str(item.get("content") or "") for item in stripped)) + 3) // 4,
    )
    estimate = _budget_estimate(monkeypatch, "deepseek", "deepseek-chat", messages)
    assert estimate == text_estimate + 422
    assert estimate < 2000

    # A non-DeepSeek route pays no vision tokens, but its base64 payload is
    # still excluded from the text side rather than billed as prose.
    other = _budget_estimate(monkeypatch, "openai", "gpt-4o", messages)
    assert other == text_estimate


def test_router_budget_text_only_estimate_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.models.tokens as tokens_module

    messages = [{"role": "user", "content": "hello world " * 50}]
    monkeypatch.setattr(
        tokens_module, "estimate_tokens", lambda value, **kwargs: (len(value) + 3) // 4,
    )
    expected = max(1, (len("hello world " * 50) + 3) // 4)
    assert _budget_estimate(monkeypatch, "deepseek", "deepseek-chat", messages) == expected


async def test_local_provider_usage_wins_over_the_grid_estimate() -> None:
    payload = _real_png(800, 800)
    messages = _messages(_image_part(payload), text="describe this")
    with FakeLLMServer(
        aux=lambda _request: Text("a small image", prompt_tokens=999, completion_tokens=7),
    ) as server:
        route = RouteSpec(
            provider="deepseek", api_mode="chat_completions", model="deepseek/deepseek-chat",
            base_url=server.base_url, key="sk-local-fixture", wire_model="deepseek-chat",
        )
        budget = RunUsageBudget(limit=100_000)
        with use_run_usage_budget(budget):
            result = await ModelRouter(object()).complete(route, messages)

        assert result.text == "a small image"
        assert result.usage["prompt_tokens"] == 999
        assert budget.reserved == 0
        # The provider-reported input is authoritative; the grid only reserved
        # the estimate before the response and is settled by this real usage.
        assert budget.used == 999

        sent = server.aux_requests()[0]
        sent_image = sent["messages"][0]["content"][1]["image_url"]["url"]
        assert sent_image == _data_url(payload)


def test_main_conversation_budget_excludes_base64_and_adds_grid_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.models.tokens as tokens_module

    monkeypatch.setattr(
        tokens_module, "estimate_tokens",
        lambda value, **kwargs: (len(value) + 3) // 4 if isinstance(value, str)
        else (len(json.dumps(value)) + 3) // 4,
    )
    payload = _real_png(800, 800) + b"\x00" * 400_000
    messages = _messages(_image_part(payload), text="what is this")
    projected = strip_image_payloads(messages)
    text_estimate = max(
        1, (len(json.dumps(projected, ensure_ascii=False, default=str)) + 3) // 4,
    )

    deepseek = RouteSpec(
        provider="deepseek", api_mode="chat_completions", model="deepseek/deepseek-chat",
        base_url="https://example.invalid", wire_model="deepseek-chat",
    )
    assert _budget_input_estimate(
        messages, route=deepseek, wire_model="deepseek-chat",
    ) == text_estimate + 422

    other = RouteSpec(
        provider="openai", api_mode="chat_completions", model="openai/gpt-4o",
        base_url="https://example.invalid", wire_model="gpt-4o",
    )
    assert _budget_input_estimate(
        messages, route=other, wire_model="gpt-4o",
    ) == text_estimate

    plain = [{"role": "user", "content": "hello world " * 50}]
    original = max(
        1, (len(json.dumps(plain, ensure_ascii=False, default=str)) + 3) // 4,
    )
    assert _budget_input_estimate(
        plain, route=deepseek, wire_model="deepseek-chat",
    ) == original


async def test_complete_stream_reserves_provider_bound_estimate_before_sending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The main conversation path charges text + grid, never the base64 blob."""
    import atlas.models.tokens as tokens_module

    monkeypatch.setattr(
        tokens_module, "estimate_tokens",
        lambda value, **kwargs: (len(value) + 3) // 4 if isinstance(value, str)
        else (len(json.dumps(value)) + 3) // 4,
    )
    payload = _real_png(800, 800) + b"\x00" * 400_000
    messages = _messages(_image_part(payload), text="what is this")
    route = RouteSpec(
        provider="deepseek", api_mode="chat_completions", model="deepseek/deepseek-chat",
        base_url="https://example.invalid", wire_model="deepseek-chat",
    )

    class _FakeRouter:
        async def resolve(self, candidate: str, purpose: str) -> RouteSpec:
            return route

    budget = _RecordingBudget()
    agent = SimpleNamespace(_model_router=_FakeRouter())
    with pytest.raises(ModelCallError, match="预算"):
        await complete_stream(agent, "deepseek-chat", messages, [], usage_budget=budget)

    projected = strip_image_payloads(messages)
    expected = max(
        1, (len(json.dumps(projected, ensure_ascii=False, default=str)) + 3) // 4,
    ) + 422
    assert budget.estimates == [expected]
    assert expected < 2000


async def test_complete_stream_local_fixture_uses_provider_usage_not_estimate() -> None:
    payload = _real_png(800, 800)
    messages = _messages(_image_part(payload), text="describe this")
    tools = [{
        "type": "function",
        "function": {"name": "concludeTurn", "description": "end", "parameters": {}},
    }]
    with FakeLLMServer(
        [Text("fixture reply", prompt_tokens=999, completion_tokens=7)],
    ) as server:
        route = RouteSpec(
            provider="deepseek", api_mode="chat_completions", model="deepseek/deepseek-chat",
            base_url=server.base_url, key="sk-local-fixture", wire_model="deepseek-chat",
        )

        class _FakeRouter:
            def __init__(self) -> None:
                self.real = ModelRouter(object())

            async def resolve(self, candidate: str, purpose: str) -> RouteSpec:
                return route

            def stream(self, resolved: RouteSpec, wire_messages: list[dict[str, Any]],
                       **kwargs: Any):
                return self.real.stream(resolved, wire_messages, **kwargs)

        budget = RunUsageBudget(limit=100_000)
        result = await complete_stream(
            SimpleNamespace(_model_router=_FakeRouter()),
            "deepseek-chat", messages, tools, usage_budget=budget, max_retries=1,
        )

        assert result.text == "fixture reply"
        assert result.usage["prompt_tokens"] == 999
        assert budget.reserved == 0
        assert budget.used == 999
        sent = server.main_requests()[0]
        assert sent["messages"][0]["content"][1]["image_url"]["url"] == _data_url(payload)
