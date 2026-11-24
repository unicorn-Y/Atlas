"""Compatibility entry point onto the single retry authority.

``complete_resilient`` is kept because ``atlas.review.engine`` imports it by
name, but it no longer owns any retry policy. It used to carry a second copy
of what ``kernel.model_call`` already implements:

* a private static delay schedule ``(0, 3, 8)`` that ignored the provider's
  ``Retry-After`` unless it happened to be a rate limit;
* its own ``classify_error`` -> ``classify_fault`` decision table;
* its own fallback-chain walk that read ``fallback_chain`` settings directly;
* and the real defect: ``if fault.fault in {FAULT_AUTH, FAULT_CONTEXT_OVERFLOW}:
  raise`` *inside* the candidate loop, which aborted the configured fallback
  chain on the first credential verdict instead of advancing to the next
  candidate that has working credentials.

Every one of those is now ``atlas.engine.kernel.model_call.complete_with_retry``
(the same classification, Retry-After cap, bounded backoff and durable
``RetryLedger`` the conversation path uses). This module is a thin delegate so
two retry orchestration tracks can never diverge again.
"""

from __future__ import annotations

from typing import Any

__all__ = ["complete_resilient"]

#: Retained for callers that pass it explicitly; the authority bounds each
#: delay by its own ``max_delay_s`` cap instead of trusting a caller's schedule.
DEFAULT_DELAYS: tuple[float, ...] = (0, 3, 8)


async def complete_resilient(
    router: Any, model: str, purpose: str, messages: list[dict[str, Any]],
    *, delays: tuple[float, ...] = DEFAULT_DELAYS, fallback_models: list[str] | None = None,
    **kwargs: Any,
) -> Any:
    """Complete one auxiliary request through the kernel's retry authority."""
    from atlas.engine.kernel.model_call import complete_with_retry

    return await complete_with_retry(
        router, model, purpose, messages,
        fallback_models=fallback_models, delays=delays, **kwargs,
    )