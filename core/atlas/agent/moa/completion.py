"""Single-route completion for cancellable, transcript-free requests."""
from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable
from typing import TypeVar

from atlas.engine.kernel.model_call import (
    _choice_delta,
    _close_stream_async,
    _get,
    _stream_next,
    _usage_dict,
)
from atlas.models.router import CompletionResult, ModelRouter, _request_budget_estimate
from atlas.models.usage_meter import measure_usage
from atlas.usage import env_run_usage_budget

T = TypeVar("T")


async def until_cancelled(operation: Awaitable[T], wait_for_cancel: Awaitable[object]) -> T:
    """Cancel and settle both tasks when the request owner goes away."""
    work = asyncio.ensure_future(operation)
    watcher = asyncio.ensure_future(wait_for_cancel)
    try:
        done, _ = await asyncio.wait({work, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            watcher.result()
            raise asyncio.CancelledError
        return work.result()
    finally:
        for task in (work, watcher):
            if not task.done():
                task.cancel()
        await asyncio.gather(work, watcher, return_exceptions=True)


async def wait_for_disconnect(request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def complete_routed(
    router: ModelRouter, model: str, purpose: str, messages: list[dict[str, str]],
    *, max_tokens: int, max_chars: int = 128_000,
) -> CompletionResult:
    """Use ModelRouter's abortable stream on the selected route without a fallback."""
    route = await router.resolve(model, purpose)
    wire_model = route.wire_model or route.model
    request_id = uuid.uuid4().hex
    estimate = _request_budget_estimate(route, messages, wire_model)
    budget = env_run_usage_budget()
    if budget is not None and not budget.reserve(
        request_id, estimate, purpose=purpose, model=route.model_id or model, wire_model=wire_model,
    ):
        raise RuntimeError("Auxiliary model request exceeds the run budget")

    stream = None
    usage: dict = {}
    pieces: list[str] = []
    length = 0
    terminal = ""
    try:
        stream = router.stream(
            route, messages, max_tokens=max_tokens,
            stream_options={"include_usage": True}, _atlas_allow_transport_retries=False,
        )
        chunks = iter((stream,)) if hasattr(stream, "choices") else iter(stream)
        while True:
            more, chunk = await asyncio.to_thread(_stream_next, chunks)
            if not more:
                break
            choices = _get(chunk, "choices") or []
            if choices:
                terminal = str(_get(choices[0], "finish_reason") or terminal)
            text, _, counters = _choice_delta(chunk)
            if counters is not None:
                usage = _usage_dict(counters)
            if text:
                text = str(text)
                length += len(text)
                if length > max_chars:
                    raise RuntimeError("Auxiliary model response exceeds its character limit")
                pieces.append(str(text))
        answer = "".join(pieces)
        if not terminal or terminal == "content_filter" or not answer.strip():
            raise RuntimeError("Auxiliary model did not complete a visible response")
        return CompletionResult(text=answer, usage=usage, raw=None)
    finally:
        if stream is not None:
            await _close_stream_async(stream)
        if budget is not None:
            if usage:
                budget.record(measure_usage(usage, estimated_input_tokens=estimate).row(
                    request_id=request_id, purpose=purpose, model=route.model_id or model,
                    provider=route.provider, wire_model=wire_model,
                ))
            else:
                budget.release(request_id)
