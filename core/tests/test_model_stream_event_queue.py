"""Ordered provider-SSE -> persistence write queue with high-water backpressure."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atlas.engine.kernel.model_call import complete_stream
from atlas.engine.kernel.stream_guards import (
    ModelStreamEventQueue,
    StreamEventQueueClosed,
    StreamEventQueueWriteError,
)

pytestmark = pytest.mark.unit


def _chunk(text: str, *, finish_reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


@pytest.mark.asyncio
async def test_queue_persists_fifo_with_monotonic_sequence_numbers():
    written: list[dict] = []
    queue = ModelStreamEventQueue(lambda event: written.append(event), auto_drain_batch=3)

    for index in range(7):
        seq = await queue.put({"type": "text_delta", "delta": str(index)})
        assert seq == index + 1
    await queue.flush()

    assert [event["seq"] for event in written] == list(range(1, 8))
    assert [event["delta"] for event in written] == [str(index) for index in range(7)]
    assert queue.pending == 0
    assert queue.last_written_seq == 7
    stats = queue.stats()
    assert (stats.enqueued, stats.written, stats.max_pending) == (7, 7, 3)


@pytest.mark.asyncio
async def test_high_water_blocks_producer_until_writer_drains():
    release = asyncio.Event()
    first_write_started = asyncio.Event()
    written: list[dict] = []

    async def sink(event: dict) -> None:
        if event["seq"] == 1:
            first_write_started.set()
            await release.wait()
        written.append(event)

    queue = ModelStreamEventQueue(sink, high_water=3, auto_drain_batch=3)

    async def producer() -> None:
        for index in range(5):
            await queue.put({"type": "text_delta", "delta": str(index)})

    task = asyncio.create_task(producer())
    await first_write_started.wait()
    # The third admitted event reached the high-water mark and the producer is
    # parked inside put(); memory cannot grow past the bound.
    assert queue.pending == 3
    assert queue.stats().high_water_waits == 1

    release.set()
    await task
    await queue.flush()
    assert [event["seq"] for event in written] == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_write_failure_keeps_the_failed_event_pending_and_then_closes():
    written: list[dict] = []

    def sink(event: dict) -> None:
        if event["seq"] == 2:
            raise OSError("journal disk full")
        written.append(event)

    queue = ModelStreamEventQueue(sink, auto_drain_batch=1)
    await queue.put({"type": "attempt_started"})
    with pytest.raises(StreamEventQueueWriteError, match="seq 2"):
        await queue.put({"type": "text_delta", "delta": "lost?"})
    assert queue.pending == 1  # the failed event is still at the head
    assert queue.stats().failed is True

    with pytest.raises(StreamEventQueueWriteError):
        await queue.flush()
    await queue.aclose(flush=False)
    with pytest.raises(StreamEventQueueClosed):
        await queue.put({"type": "text_delta"})


@pytest.mark.asyncio
async def test_complete_stream_journals_ordered_events_and_flushes_commit():
    route = SimpleNamespace(
        provider="openai", wire_model="test", model="test", key="",
        base_url="http://journal.invalid", api_mode="chat_completions",
        model_id="test", capabilities={},
    )
    agent = SimpleNamespace(_model_router=SimpleNamespace(
        resolve=AsyncMock(return_value=route),
        stream=lambda *_args, **_kwargs: iter([
            _chunk("hello"),
            _chunk(" world", finish_reason="stop"),
        ]),
    ))
    journal: list[dict] = []

    result = await complete_stream(
        agent, "test", [{"role": "user", "content": "hi"}], [],
        on_event=lambda event: None,
        stream_event_sink=journal.append,
    )

    assert result.text == "hello world"
    kinds = [event["type"] for event in journal]
    assert kinds[0] == "attempt_started"
    assert kinds[-1] == "attempt_committed"
    assert kinds.count("text_delta") == 2
    sequence = [event["seq"] for event in journal]
    assert sequence == list(range(1, len(journal) + 1))
