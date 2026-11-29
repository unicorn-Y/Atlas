"""Stream recovery anchor selection, tail discard and ordered history blocks."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from atlas.engine.kernel.model_call import ModelCallError, complete_stream
from atlas.engine.kernel.stream_guards import (
    MAX_STREAM_RECOVERY_RETRIES,
    StreamRecoveryController,
    ordered_assistant_history_blocks,
    select_recovery_anchor,
)

pytestmark = pytest.mark.unit


def _chunk(text: str, *, finish_reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


def test_anchor_prefers_latest_committed_tool_result():
    messages = [
        {"role": "user", "content": "task", "message_id": "m1"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-old"}]},
        {"role": "tool", "tool_call_id": "call-old", "content": "old", "_row_id": 3},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call-new"}]},
        {"role": "tool", "tool_call_id": "call-new", "content": "new", "_row_id": 7},
    ]
    anchor = select_recovery_anchor(messages)
    assert anchor is not None
    assert anchor.kind == "tool-result"
    assert anchor.reference == "call-new"
    assert anchor.seq == 7


def test_anchor_falls_back_to_previous_message_then_none():
    anchor = select_recovery_anchor([
        {"role": "user", "content": "task", "message_id": "m1"},
        {"role": "assistant", "content": "partial", "message_id": "m2"},
    ])
    assert anchor is not None
    assert anchor.kind == "previous-message"
    assert anchor.reference == "m2"
    assert select_recovery_anchor([]) is None
    assert select_recovery_anchor([{"role": "system", "content": "rules"}]) is None


def test_recover_emits_four_event_contract_and_discards_tail_only():
    controller = StreamRecoveryController(max_retries=10)
    plan = controller.recover(
        attempt=2,
        reason="connection",
        error="peer reset",
        messages=[
            {"role": "user", "content": "task"},
            {"role": "tool", "tool_call_id": "call-1", "content": "ok", "_row_id": 4},
        ],
        partial_text="half an answer",
        partial_reasoning="a thought",
        partial_tool_call_ids=["call-2"],
    )
    assert plan is not None
    assert [event["type"] for event in plan.events] == [
        "StreamRecoveryStarted",
        "RecoveryAnchorSelected",
        "TailDiscarded",
        "RetryStarted",
    ]
    assert plan.events[0]["recoveryAttempt"] == 1
    assert plan.events[0]["maxRetries"] == 10
    assert plan.events[1]["anchor"] == {
        "kind": "tool-result", "reference": "call-1", "seq": 4,
    }
    tail = plan.events[2]
    assert tail["textChars"] == len("half an answer")
    assert tail["reasoningChars"] == len("a thought")
    assert tail["toolCallIds"] == ["call-2"]
    assert "half an answer" not in repr(plan.events)  # bodies never enter the event
    assert plan.discarded_text == "half an answer"
    assert controller.used == 1
    assert controller.remaining == 9


def test_recovery_is_capped_at_ten_retries():
    controller = StreamRecoveryController()
    messages = [{"role": "user", "content": "task", "message_id": "m1"}]
    for attempt in range(MAX_STREAM_RECOVERY_RETRIES):
        assert controller.recover(
            attempt=attempt + 1, reason="timeout", messages=messages,
        ) is not None
    assert controller.recover(
        attempt=11, reason="timeout", messages=messages,
    ) is None
    exhausted = controller.exhausted_event(attempt=11, reason="timeout")
    assert exhausted["type"] == "StreamRecoveryExhausted"
    assert exhausted["recoveryAttempts"] == 10
    assert exhausted["maxRetries"] == 10


def test_ordered_assistant_history_blocks_preserves_stream_order():
    blocks = ordered_assistant_history_blocks([
        {"type": "reasoning", "text": "think"},
        {"type": "text", "text": "answer"},
        {"type": "tool_call", "tool_call": {"id": "call-1"}},
        {"type": "text", "text": " after"},
        {"type": "reasoning", "text": "more"},
    ])
    assert [block["type"] for block in blocks] == [
        "reasoning", "text", "tool_call", "text", "reasoning",
    ]
    assert blocks[1]["text"] == "answer"
    assert blocks[2]["tool_call"] == {"id": "call-1"}
    assert blocks[3]["text"] == " after"

    shortcut = ordered_assistant_history_blocks(
        reasoning="r", text="t", tool_calls=[{"id": "c"}],
    )
    assert [block["type"] for block in shortcut] == ["reasoning", "text", "tool_call"]
    assert ordered_assistant_history_blocks([
        {"type": "text", "text": "a"}, {"type": "text", "text": "b"},
    ]) == [{"type": "text", "text": "ab"}]


@pytest.mark.asyncio
async def test_complete_stream_emits_recovery_contract_and_never_reuses_partial_text(monkeypatch):
    attempts = 0
    lifecycle: list[dict] = []

    def stream(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            def failing():
                yield _chunk("PARTIAL")
                raise httpx.ReadError("connection reset")
            return failing()
        return iter([_chunk("NEW", finish_reason="stop")])

    route = SimpleNamespace(
        provider="openai", wire_model="test", model="test", key="",
        base_url="http://recovery.invalid", api_mode="chat_completions",
        model_id="test", capabilities={},
    )
    agent = SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(return_value=route), stream=stream,
    ))

    async def no_retry_delay(_delay):
        return None

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", no_retry_delay)
    result = await complete_stream(
        agent, "test",
        [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call-1", "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call-1", "content": "ok", "_row_id": 3},
        ],
        [], max_retries=1, unbounded_connection_retries=False,
        on_event=lifecycle.append,
    )

    assert result.text == "NEW"
    assert "PARTIAL" not in result.text
    kinds = [event["type"] for event in lifecycle]
    recovery = [kind for kind in kinds if kind.startswith(("StreamRecovery", "RecoveryAnchor", "TailDiscarded", "RetryStarted"))]
    assert recovery == [
        "StreamRecoveryStarted",
        "RecoveryAnchorSelected",
        "TailDiscarded",
        "RetryStarted",
    ]
    anchor_event = next(event for event in lifecycle if event["type"] == "RecoveryAnchorSelected")
    assert anchor_event["anchor"]["kind"] == "tool-result"
    assert anchor_event["anchor"]["reference"] == "call-1"
    discarded = next(event for event in lifecycle if event["type"] == "TailDiscarded")
    assert discarded["textChars"] == len("PARTIAL")
    # The contract events precede the discarded-attempt audit for the failed stream.
    assert kinds.index("TailDiscarded") < kinds.index("attempt_discarded")


@pytest.mark.asyncio
async def test_fallback_candidate_keeps_anchor_and_never_reuses_primary_partial(monkeypatch):
    calls: list[str] = []

    def stream(*args, **_kwargs):
        route = args[0] if args else _kwargs.get("route")
        model = str(getattr(route, "model_id", ""))
        calls.append(model)
        if model == "primary":
            def failing():
                yield _chunk("PRIMARY_PARTIAL")
                raise httpx.ReadTimeout("primary stream timed out")
            return failing()
        return iter([_chunk("FALLBACK", finish_reason="stop")])

    primary = SimpleNamespace(
        provider="openai", wire_model="primary", model="primary", key="",
        base_url="http://primary.invalid", api_mode="chat_completions",
        model_id="primary", capabilities={},
    )
    fallback = SimpleNamespace(
        provider="openai", wire_model="fallback", model="fallback", key="",
        base_url="http://fallback.invalid", api_mode="chat_completions",
        model_id="fallback", capabilities={},
    )

    async def resolve(model, *_args, **_kwargs):
        return primary if model == "primary" else fallback

    agent = SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(side_effect=resolve), stream=stream,
    ))

    async def no_retry_delay(_delay):
        return None

    monkeypatch.setattr("atlas.engine.kernel.model_call.asyncio.sleep", no_retry_delay)
    lifecycle: list[dict] = []
    result = await complete_stream(
        agent, "primary",
        [
            {"role": "user", "content": "task"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": "call-9", "type": "function",
                "function": {"name": "lookup", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call-9", "content": "ok", "_row_id": 5},
        ],
        [], fallback_models=["fallback"], max_retries=0,
        unbounded_connection_retries=False, on_event=lifecycle.append,
    )
    assert calls == ["primary", "fallback"]
    assert result.text == "FALLBACK"
    assert "PRIMARY_PARTIAL" not in result.text
    anchors = [
        event["anchor"] for event in lifecycle
        if event["type"] == "ModelFallbackStarted"
    ]
    assert anchors and all(anchor == {
        "kind": "tool-result", "reference": "call-9", "seq": 5,
    } for anchor in anchors)
    events = [event["type"] for event in lifecycle]
    assert "ModelFallbackStarted" in events
    fallback_event = next(event for event in lifecycle if event["type"] == "ModelFallbackStarted")
    assert fallback_event["tailDiscarded"] is True
    assert fallback_event["policy"] == "partial_output_never_enters_assistant_history"


@pytest.mark.asyncio
async def test_external_turn_fault_code_survives_into_discard_audit():
    request = httpx.Request("POST", "http://fault.invalid/v1/chat")
    response = httpx.Response(
        503, request=request,
        headers={"x-turn-fault": "provider.turn.timeout"},
    )

    def stream(*_args, **_kwargs):
        raise httpx.HTTPStatusError("overloaded", request=request, response=response)

    route = SimpleNamespace(
        provider="openai", wire_model="test", model="test", key="",
        base_url="http://fault.invalid", api_mode="chat_completions",
        model_id="test", capabilities={},
    )
    agent = SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(return_value=route), stream=stream,
    ))
    lifecycle: list[dict] = []
    with pytest.raises(ModelCallError) as raised:
        await complete_stream(
            agent, "test", [{"role": "user", "content": "hi"}], [],
            max_retries=0, on_event=lifecycle.append,
        )
    assert raised.value.external_fault_code == "provider.turn.timeout"
    discarded = next(event for event in lifecycle if event["type"] == "attempt_discarded")
    assert discarded["external_fault_code"] == "provider.turn.timeout"
