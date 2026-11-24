"""Model calls that must survive a flaky relay: retry with backoff, then walk the fallback chain.

Used by multi-step features where one failed call would throw away earlier work (ultraplan synthesis
after minutes of research, a repository-review layer). Regular chat turns have their own retry path
in kernel.model_call.
"""

from __future__ import annotations

import asyncio
from typing import Any


async def complete_resilient(router: Any, model: str, purpose: str, messages: list[dict[str, Any]],
                             *, delays: tuple[float, ...] = (0, 3, 8), **kwargs: Any) -> Any:
    from atlas.config import load_user_settings
    from atlas.engine.kernel.model_call import (
        FAULT_AUTH, FAULT_CONTEXT_OVERFLOW, FAULT_RATE_LIMIT,
        classify_error, classify_fault,
    )

    chain = [str(item) for item in (load_user_settings().get("fallback_chain") or []) if item]
    ordered = [model, *chain]
    candidates = [item for index, item in enumerate(ordered) if item and item not in ordered[:index]]
    last_error: Exception | None = None
    for candidate in candidates:
        for delay in delays:
            if delay:
                await asyncio.sleep(delay)
            try:
                return await router.complete_for(candidate, purpose, messages, **kwargs)
            except Exception as exc:  # noqa: BLE001 - provider/transport errors vary
                last_error = exc
                category, retryable, status = classify_error(exc)
                fault = classify_fault(category, status=status, retryable=retryable)
                if fault.fault in {FAULT_AUTH, FAULT_CONTEXT_OVERFLOW}:
                    # A credential rejection or a too-large prompt is not a
                    # flake: retrying it only burns the run budget.
                    raise
                if fault.fault == FAULT_RATE_LIMIT:
                    retry_after = getattr(exc, "retry_after_seconds", None)
                    if isinstance(retry_after, (int, float)) and retry_after > 0:
                        # Honour Retry-After instead of the static schedule.
                        await asyncio.sleep(min(60.0, float(retry_after)))
    assert last_error is not None
    raise last_error
