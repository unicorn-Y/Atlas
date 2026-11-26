"""HPACK-43: sampling approval gate, clamping, and audit records."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from atlas.mcp.sampling import (
    SamplingBridge,
    SamplingDenied,
    SamplingRejected,
    SamplingRequest,
    parse_sampling_request,
)

PARAMS: dict[str, Any] = {
    "messages": [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Summarize the incident"}],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Which incident?"},
                {"type": "image", "data": "ignored", "mimeType": "image/png"},
            ],
        },
    ],
    "modelPreferences": {"hints": [{"name": "fast-model"}]},
    "systemPrompt": "Be concise",
    "maxTokens": 256,
    "temperature": 0.2,
    "stopSequences": ["END"],
    "metadata": {"server": "srv"},
}


@pytest.mark.unit
def test_parse_sampling_request_normalizes_messages() -> None:
    request = parse_sampling_request(PARAMS)
    assert isinstance(request, SamplingRequest)
    assert request.messages == [
        {"role": "user", "content": "Summarize the incident"},
        {"role": "assistant", "content": "Which incident?"},
    ]
    assert request.system_prompt == "Be concise"
    assert request.max_tokens == 256
    assert request.temperature == 0.2
    assert request.stop_sequences == ["END"]
    assert request.model_preferences == {"hints": [{"name": "fast-model"}]}
    assert request.metadata == {"server": "srv"}
    assert "clamped" not in request.metadata


@pytest.mark.unit
def test_parse_sampling_request_clamps_max_tokens() -> None:
    request = parse_sampling_request({**PARAMS, "maxTokens": 99999}, max_tokens_cap=4096)
    assert request.max_tokens == 4096
    assert request.metadata["clamped"] is True
    small = parse_sampling_request({**PARAMS, "maxTokens": 12}, max_tokens_cap=4096)
    assert small.max_tokens == 12
    assert "clamped" not in small.metadata


@pytest.mark.unit
@pytest.mark.parametrize(
    "params",
    [
        {},
        {"messages": []},
        {"messages": [{"role": "system", "content": "no"}]},
        {"messages": [{"role": "user", "content": 42}]},
        {"messages": [{"role": "user", "content": []}]},
        {"messages": [{"role": "user", "content": "x"}], "maxTokens": 0},
        {"messages": [{"role": "user", "content": "x"}], "maxTokens": True},
        {"messages": [{"role": "user", "content": "x"}], "maxTokens": 10, "temperature": "hot"},
        {"messages": [{"role": "user", "content": "x"}], "maxTokens": 10, "stopSequences": [1]},
        {"messages": [{"role": "user", "content": "x"}], "maxTokens": 10, "systemPrompt": 7},
    ],
)
def test_parse_sampling_request_rejects_invalid_requests(params: dict[str, Any]) -> None:
    with pytest.raises(SamplingDenied):
        parse_sampling_request(params)


@pytest.mark.unit
async def test_rejected_approval_never_calls_sampler() -> None:
    sampler_calls: list[SamplingRequest] = []
    audit: list[dict[str, Any]] = []

    async def sampler(request: SamplingRequest) -> str:
        sampler_calls.append(request)
        return "should not happen"

    async def approver(request: SamplingRequest) -> bool:
        return False

    bridge = SamplingBridge(sampler=sampler, approver=approver, audit=audit.append)
    with pytest.raises(SamplingRejected):
        await bridge.sample(PARAMS)
    assert sampler_calls == []
    assert audit == [{"approved": False, "messages": 2, "max_tokens": 256}]


@pytest.mark.unit
async def test_approver_error_is_a_rejection() -> None:
    sampler_calls: list[SamplingRequest] = []

    async def sampler(request: SamplingRequest) -> str:
        sampler_calls.append(request)
        return "x"

    async def approver(request: SamplingRequest) -> bool:
        raise RuntimeError("approval UI crashed")

    bridge = SamplingBridge(sampler=sampler, approver=approver)
    with pytest.raises(SamplingRejected) as caught:
        await bridge.sample(PARAMS)
    assert "RuntimeError" in str(caught.value)
    assert "Summarize the incident" not in str(caught.value)
    assert sampler_calls == []


@pytest.mark.unit
async def test_approver_timeout_is_a_rejection() -> None:
    async def slow_approver(request: SamplingRequest) -> bool:
        await asyncio.sleep(0.2)
        return True

    async def sampler(request: SamplingRequest) -> str:
        raise AssertionError("sampler must not run")

    bridge = SamplingBridge(sampler=sampler, approver=slow_approver, timeout=0.05)
    with pytest.raises(SamplingRejected):
        await bridge.sample(PARAMS)


@pytest.mark.unit
async def test_approved_sampling_returns_create_message_result() -> None:
    audit: list[dict[str, Any]] = []

    async def sampler(request: SamplingRequest) -> dict[str, Any]:
        assert request.max_tokens == 100
        return {"text": "The incident was brief.", "model": "test-model"}

    async def approver(request: SamplingRequest) -> bool:
        return True

    bridge = SamplingBridge(sampler=sampler, approver=approver, audit=audit.append)
    result = await bridge.sample({**PARAMS, "maxTokens": 100})
    assert result == {
        "role": "assistant",
        "content": {"type": "text", "text": "The incident was brief."},
        "model": "test-model",
    }
    assert len(audit) == 1
    assert set(audit[0]) == {"approved", "messages", "max_tokens"}
    assert audit[0] == {"approved": True, "messages": 2, "max_tokens": 100}
    dump = json.dumps(audit[0])
    assert "Summarize the incident" not in dump
    assert "Which incident?" not in dump


@pytest.mark.unit
async def test_sampler_string_and_failures() -> None:
    async def approver(request: SamplingRequest) -> bool:
        return True

    async def string_sampler(request: SamplingRequest) -> str:
        return "plain text"

    bridge = SamplingBridge(sampler=string_sampler, approver=approver)
    result = await bridge.sample(PARAMS)
    assert result["content"] == {"type": "text", "text": "plain text"}
    assert result["model"] == "unknown"

    async def broken_sampler(request: SamplingRequest) -> str:
        raise OSError("provider down")

    broken = SamplingBridge(sampler=broken_sampler, approver=approver)
    with pytest.raises(SamplingDenied) as caught:
        await broken.sample(PARAMS)
    assert "OSError" in str(caught.value)
    assert "Summarize the incident" not in str(caught.value)


@pytest.mark.unit
async def test_only_exact_true_approves() -> None:
    sampler_calls: list[SamplingRequest] = []

    async def sampler(request: SamplingRequest) -> str:
        sampler_calls.append(request)
        return "x"

    class Truthy:
        def __bool__(self) -> bool:
            return True

    async def truthy_approver(request: SamplingRequest) -> Any:
        return Truthy()

    bridge = SamplingBridge(sampler=sampler, approver=truthy_approver)
    with pytest.raises(SamplingRejected):
        await bridge.sample(PARAMS)
    assert sampler_calls == []


@pytest.mark.unit
def test_bridge_requires_an_approver() -> None:
    async def sampler(request: SamplingRequest) -> str:
        return "x"

    async def approver(request: SamplingRequest) -> bool:
        return True

    with pytest.raises(ValueError):
        SamplingBridge(sampler=sampler, approver=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SamplingBridge(sampler=None, approver=approver)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SamplingBridge(sampler=sampler, approver=approver, timeout=0)
