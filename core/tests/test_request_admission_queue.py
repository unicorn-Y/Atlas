"""Provider request admission queue: FIFO tickets, wait accounting and retry cooldown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atlas.models.request_admission import (
    RequestAdmission,
    admission_key,
    get_request_admission,
)

pytestmark = pytest.mark.unit


def _chunk(text: str, *, finish_reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


@pytest.mark.asyncio
async def test_second_request_waits_for_the_one_slot_and_is_admitted_fifo():
    admission = RequestAdmission(default_limit=1)
    events: list[tuple[str, dict]] = []

    async def queued(payload):
        events.append(("queued", payload))

    async def admitted(payload):
        events.append(("admitted", payload))

    first = await admission.acquire("openai:a", on_admitted=admitted)
    second_task = asyncio.create_task(admission.acquire(
        "openai:a", on_queued=queued, on_admitted=admitted,
    ))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert admission.stats("openai:a").active == 1
    assert admission.stats("openai:a").queued == 1
    assert events[0] == ("admitted", events[0][1])
    assert events[1][0] == "queued" and events[1][1]["position"] == 1

    assert admission.release(first) is True
    assert admission.release(first) is False  # idempotent
    second = await second_task
    assert second.position == 1 and second.waited_ms >= 0
    assert events[-1][0] == "admitted"
    assert admission.stats("openai:a").active == 1
    assert admission.release(second)


@pytest.mark.asyncio
async def test_waiter_timeout_leaves_the_gate_clean():
    admission = RequestAdmission(default_limit=1)
    holder = await admission.acquire("openai:b")
    with pytest.raises(TimeoutError):
        await admission.acquire("openai:b", timeout=0.01)
    assert admission.stats("openai:b").queued == 0
    assert admission.release(holder)


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_leak_the_slot():
    admission = RequestAdmission(default_limit=1)
    holder = await admission.acquire("openai:c")
    waiter = asyncio.create_task(admission.acquire("openai:c"))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert admission.stats("openai:c").queued == 0
    admission.release(holder)
    assert admission.stats("openai:c").active == 0


def test_retry_cooldown_and_key_identity():
    admission = get_request_admission()
    key = admission_key("OpenAI", "https://api.openai.com/v1")
    assert key == "openai:api.openai.com"
    admission.note_retry(key, 30)
    assert admission.cooldown_remaining(key) > 0
    assert admission.stats(key).retry_cooldown_remaining_ms > 0


@pytest.mark.asyncio
async def test_complete_stream_reports_queued_and_admitted_events(monkeypatch):
    from atlas.engine.kernel.model_call import complete_stream

    route = SimpleNamespace(
        provider="admission-test", wire_model="t", model="t", key="",
        base_url="http://admission.invalid", api_mode="chat_completions",
        model_id="t", capabilities={},
    )
    agent = SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(return_value=route),
        stream=lambda *_args, **_kwargs: iter([_chunk("ok", finish_reason="stop")]),
    ))
    events: list[dict] = []
    await complete_stream(
        agent, "t", [{"role": "user", "content": "hi"}], [],
        on_event=events.append,
    )
    kinds = [event["type"] for event in events]
    assert "model_request_admitted" in kinds
    admitted = next(event for event in events if event["type"] == "model_request_admitted")
    assert admitted["attempt"] == 1
    assert admitted["limit"] >= 1