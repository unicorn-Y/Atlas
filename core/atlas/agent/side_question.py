"""Read-only side-question runner over an immutable transcript snapshot."""
from __future__ import annotations
import asyncio
import threading
from contextlib import asynccontextmanager
from copy import deepcopy
from typing import Any

from atlas.agent.moa.completion import complete_routed


def snapshot_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deep-copy the model-safe fields; later transcript mutation cannot alter this snapshot."""
    return deepcopy([{key: value for key, value in item.items()
                     if key in {"role", "content", "tool_calls", "tool_call_id", "name"}}
                    for item in messages if isinstance(item, dict)])


async def answer_side_question(model_router: Any, question: str, messages: list[dict[str, Any]],
                               model: str) -> dict[str, Any]:
    if not question.strip() or not model.strip():
        raise ValueError("question and model are required")
    history = snapshot_messages(messages[-80:])
    context = "\n".join(f"{m.get('role')}: {str(m.get('content') or '')[:4000]}" for m in history)
    result = await complete_routed(model_router, model, "side_question", [
        {"role": "system", "content": "Answer a private side question using the supplied snapshot. Do not claim to change session state."},
        {"role": "user", "content": "Read-only conversation snapshot follows.\n\n" + context + "\n\nSide question: " + question[:10000]},
    ], max_tokens=1200)
    return {"answer": str(result.text or ""), "model": model, "snapshot_messages": len(history)}

_lease_guard = threading.Lock()
_lease_locks: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}

@asynccontextmanager
async def side_question_lease(conversation_id: str):
    """Serialize side questions per loop without taking the transcript writer lease."""
    key = (id(asyncio.get_running_loop()), conversation_id)
    with _lease_guard:
        lock, refs = _lease_locks.get(key, (asyncio.Lock(), 0))
        _lease_locks[key] = (lock, refs + 1)
    try:
        await lock.acquire()
        try:
            yield
        finally:
            lock.release()
    finally:
        with _lease_guard:
            current = _lease_locks.get(key)
            if current and current[0] is lock:
                if current[1] <= 1:
                    del _lease_locks[key]
                else:
                    _lease_locks[key] = (lock, current[1] - 1)
