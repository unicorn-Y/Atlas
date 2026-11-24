# SPDX-License-Identifier: Apache-2.0
"""PAR-10 T6-8: model-ordered results around out-of-order completion and cancel.

DSH reference (``packages/core/tools/src/batch.ts`` @ ``dsh-v0.2.2-rc.4``):
``runGroup`` keeps one model-ordered slot per call, ``BatchSettlement`` commits
results and contexts in model order (contiguous ``committed``), abort stops new
starts, drains and commits the calls that already started, and synthesizes a
result for every skipped call. A skipped call is explicitly *not started*.

These tests drive ``ToolScheduler.run`` -- the same entry ``loop.py`` uses --
with deterministic, event-gated in-process tools (real coroutines, no mocks).
Progress (dispatch/settle) order is recorded separately from the returned
result list so both orders are asserted independently.
"""

from __future__ import annotations

import asyncio

import pytest

from atlas.engine.kernel.tools import ToolScheduler

pytestmark = pytest.mark.unit


def _call(call_id: str) -> dict:
    return {"id": call_id, "function": {"name": "read_file", "arguments": {"path": call_id}}}


def _model_context(results) -> list[dict]:
    """Build the tool messages exactly the way the kernel consumes them."""
    return [
        {"role": "tool", "tool_call_id": result.call_id, "content": result.output["data"]}
        for result in results
    ]


async def test_out_of_order_completion_keeps_model_order_results_and_context():
    """Completion C,A,B must still return A,B,C; each call gets one final result."""
    progress: list[str] = []
    c_settled = asyncio.Event()
    a_settled = asyncio.Event()

    async def dispatch(call_id, name, args):
        progress.append(f"dispatch:{call_id}")
        if call_id == "a":
            await c_settled.wait()
        elif call_id == "b":
            await a_settled.wait()
        progress.append(f"settle:{call_id}")
        if call_id == "c":
            c_settled.set()
        elif call_id == "a":
            a_settled.set()
        return {"data": call_id}

    scheduler = ToolScheduler(dispatch, max_concurrency=3, read_only=lambda *_: True)
    calls = [_call("a"), _call("b"), _call("c")]
    results = await asyncio.wait_for(scheduler.run(calls), timeout=5)

    # Progress events really completed out of model order: C, A, B.
    settled_order = [
        item.removeprefix("settle:") for item in progress if item.startswith("settle:")
    ]
    assert settled_order == ["c", "a", "b"]
    assert sorted(
        item.removeprefix("dispatch:") for item in progress if item.startswith("dispatch:")
    ) == ["a", "b", "c"]
    assert len([item for item in progress if item == "dispatch:a"]) == 1
    assert len([item for item in progress if item == "dispatch:b"]) == 1
    assert len([item for item in progress if item == "dispatch:c"]) == 1

    # The returned batch and the model-facing context are still A, B, C.
    assert [result.call_id for result in results] == ["a", "b", "c"]
    assert [result.output["data"] for result in results] == ["a", "b", "c"]
    assert len(results) == len(calls) == 3
    assert len({result.call_id for result in results}) == 3
    assert [message["tool_call_id"] for message in _model_context(results)] == [
        "a",
        "b",
        "c",
    ]
    assert settled_order != [result.call_id for result in results]

    assert all(result.receipt.state == "completed" for result in results)
    assert all(result.batch_state == "completed" for result in results)
    assert all(result.receipt.failed_calls == () for result in results)


async def test_cancel_while_running_keeps_started_receipt_and_synthesizes_queued_call():
    """B is executing, C is still queued: B keeps a phase receipt, C is not started."""
    dispatched: list[str] = []
    a_dispatched = asyncio.Event()
    b_started = asyncio.Event()
    never = asyncio.Event()

    async def dispatch(call_id, name, args):
        dispatched.append(call_id)
        if call_id == "a":
            a_dispatched.set()
            return {"data": "a"}
        if call_id == "b":
            # Do not let the test cancel before A produced its own receipt.
            await a_dispatched.wait()
            b_started.set()
            await never.wait()  # held open until the batch is cancelled
        return {"data": call_id}

    scheduler = ToolScheduler(dispatch, max_concurrency=2, read_only=lambda *_: True)
    calls = [_call("a"), _call("b"), _call("c")]
    task = asyncio.create_task(scheduler.run(calls))
    await asyncio.wait_for(b_started.wait(), timeout=5)
    # max_concurrency=2 flushed A+B; C is still in the model-order queue.
    assert set(dispatched) == {"a", "b"}
    assert "c" not in dispatched
    task.cancel("par10-t6-8 user interrupt")
    results = await asyncio.wait_for(task, timeout=5)

    by_id = {result.call_id: result for result in results}
    assert [result.call_id for result in results] == ["a", "b", "c"]
    assert len(results) == len(by_id) == 3

    assert by_id["a"].receipt.state == "completed"

    started = by_id["b"]
    assert started.receipt.state == "cancelled"
    assert started.receipt.error_code == "cancelled"
    assert started.receipt.retryable is False
    assert started.output["outcome"] == "cancelled"
    assert started.output["is_error"] is True
    assert started.output["cancellation_phase"] == "during execution"
    assert "cancelled during execution" in started.output["error"]

    queued = by_id["c"]
    assert queued.receipt.state == "cancelled"
    assert queued.receipt.error_code == "cancelled"
    assert queued.output["outcome"] == "cancelled"
    assert "cancelled before execution" in queued.output["error"]
    assert "cancellation_phase" not in queued.output
    assert queued.receipt.duration_ms == 0

    # C was never handed to the tool: no fabricated started result.
    assert set(dispatched) == {"a", "b"}
    assert "c" not in dispatched
    # The cancellation reason/classification is retained on every call and batch.
    assert all(result.batch_state == "cancelled" for result in results)
    assert all(result.receipt.batch_state == "cancelled" for result in results)
    assert {result.receipt.error_code for result in (started, queued)} == {"cancelled"}


async def test_cancel_while_batch_is_queued_does_not_fake_started_results():
    """A batch waiting on the scheduler lock has no started handler at all."""
    dispatched: list[str] = []
    worker_started = asyncio.Event()
    release_worker = asyncio.Event()

    async def dispatch(call_id, name, args):
        dispatched.append(call_id)
        worker_started.set()
        await release_worker.wait()
        return {"data": call_id}

    scheduler = ToolScheduler(dispatch, max_concurrency=2, read_only=lambda *_: True)
    first = asyncio.create_task(scheduler.run([_call("worker")]))
    await asyncio.wait_for(worker_started.wait(), timeout=5)

    entered = asyncio.Event()

    async def queued_run():
        entered.set()
        return await scheduler.run([_call("q1"), _call("q2")])

    second = asyncio.create_task(queued_run())
    # Event.set() wakes this waiter only after the queued task has suspended on
    # the batch lock; one more turn proves it dispatched nothing.
    await asyncio.wait_for(entered.wait(), timeout=5)
    await asyncio.sleep(0)
    assert not second.done()
    assert dispatched == ["worker"]

    second.cancel("par10-t6-8 pre-dispatch interrupt")
    results = await asyncio.wait_for(second, timeout=5)

    assert [result.call_id for result in results] == ["q1", "q2"]
    assert len(results) == len({result.call_id for result in results}) == 2
    for result in results:
        assert result.receipt.state == "cancelled"
        assert result.receipt.error_code == "cancelled"
        assert result.output["outcome"] == "cancelled"
        assert "cancelled before execution" in result.output["error"]
        assert "cancellation_phase" not in result.output
        assert result.receipt.duration_ms == 0
        assert result.batch_state == "cancelled"
    # No call from the queued batch ever reached the dispatch callback.
    assert dispatched == ["worker"]

    release_worker.set()
    first_results = await asyncio.wait_for(first, timeout=5)
    assert first_results[0].receipt.state == "completed"
    assert first_results[0].batch_state == "completed"
