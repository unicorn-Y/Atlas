"""Gemini long decode: one response spread over several ``generateContent`` hops.

Gemini caps a single request's output (32,768 tokens unary, 65,536 streamed)
while ``maxOutputTokens`` itself may reach 1,048,576 minus the input. A hop that
hits the per-request cap with budget left ends with ``finishReason:
CONTINUATION`` and a ``continuationToken``. The client resends the SAME request
with that token (never the partial output) until a normal finish reason or the
budget/hop ceiling is exhausted. Every hop re-reads the prompt plus everything
generated so far, so usage is SUMMED for billing while the first hop's prompt
count is kept as the context size.

A dropped stream resumes from its last checkpoint token instead of restarting:
checkpoint tokens arrive on events without a finish reason and commit that
event plus everything before it. With no checkpoint the drop is re-raised (a
restart would re-bill content the caller already received).

This module is transport agnostic: ``send``/``send_stream`` are the seams, so
the caller decides how the HTTP request is made. No import here opens a socket.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any

#: Smallest per-request output cap (unary). Hop counts derived from it are upper bounds.
UNARY_HOP_CAP = 32_768
STREAM_HOP_CAP = 65_536
#: Published ``maxOutputTokens`` ceiling (window minus input enforces the real cap).
MAX_OUTPUT_TOKENS_CEILING = 1_048_576
DEFAULT_MAX_HOPS = 32
DEFAULT_MAX_RESUMES = 1

#: Effort -> total thinking+output budget. ``xhigh`` is Google's hard-reasoning
#: starting point; ``max``/``ultra`` reach the published ceiling.
EFFORT_TOTAL_BUDGETS: dict[str, int] = {
    "minimal": 16_384,
    "low": 32_768,
    "medium": 65_536,
    "high": 131_072,
    "xhigh": 262_144,
    "max": MAX_OUTPUT_TOKENS_CEILING,
    "ultra": MAX_OUTPUT_TOKENS_CEILING,
}
_USAGE_COUNT_KEYS = (
    "promptTokenCount",
    "cachedContentTokenCount",
    "candidatesTokenCount",
    "thoughtsTokenCount",
    "toolUsePromptTokenCount",
    "totalTokenCount",
)


class LongDecodeError(RuntimeError):
    """A long-decode hop stream was unusable or exceeded its bounds."""


@dataclass
class LongDecodeResult:
    """Merged result across every hop of one long decode."""

    payload: dict[str, Any] = field(default_factory=dict)
    hops: int = 0
    text: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    finish_reason: str = ""
    continuation_exhausted: bool = False


def gemini_model_name(model: str | None) -> str:
    name = str(model or "").strip().lower()
    return name[len("google/"):] if name.startswith("google/") else name


def long_decode_max_output_tokens(model: str | None, reasoning_config: Any) -> int | None:
    """Total output budget for the reasoning effort, or ``None`` (per-request cap)."""
    name = gemini_model_name(model)
    if not name.startswith("gemini") or not isinstance(reasoning_config, Mapping):
        return None
    if reasoning_config.get("enabled") is False:
        return None
    effort = str(reasoning_config.get("effort") or "").strip().lower()
    return EFFORT_TOTAL_BUDGETS.get(effort)


def long_decode_cap(
    requested_max_tokens: Any, model: str | None, reasoning_config: Any,
) -> int | None:
    """The effective ``maxOutputTokens``: an explicit larger cap still wins."""
    budget = long_decode_max_output_tokens(model, reasoning_config)
    requested = requested_max_tokens if isinstance(requested_max_tokens, int) and not isinstance(requested_max_tokens, bool) else 0
    if budget is None:
        return requested or None
    return max(budget, requested)


def long_decode_hops(max_output_tokens: Any, *, stream: bool = False) -> int:
    """Most hops this budget can take (1 when it fits a single request)."""
    budget = max_output_tokens if isinstance(max_output_tokens, int) and not isinstance(max_output_tokens, bool) else 0
    cap = STREAM_HOP_CAP if stream else UNARY_HOP_CAP
    return max(1, -(-max(budget, 1) // cap))


def scaled_timeout_seconds(base_timeout: Any, hops: int) -> float:
    """Total timeout budget for a multi-hop decode (one timer per hop)."""
    try:
        base = float(base_timeout)
    except (TypeError, ValueError):
        base = 0.0
    return base * max(1, int(hops or 1))


def _candidate(payload: Any) -> dict[str, Any]:
    candidates = payload.get("candidates") if isinstance(payload, Mapping) else None
    first = candidates[0] if isinstance(candidates, list) and candidates else None
    return first if isinstance(first, dict) else {}


def continuation_token(payload: Mapping[str, Any] | None) -> str | None:
    """Token to resend when this hop ended on CONTINUATION; ``None`` otherwise."""
    candidate = _candidate(payload or {})
    token = candidate.get("continuationToken")
    if str(candidate.get("finishReason") or "").upper() != "CONTINUATION":
        return None
    return token if isinstance(token, str) and token else None


def merge_hop_usage(hops: list[Mapping[str, Any]]) -> dict[str, int]:
    """Sum every count across hops; ``initialPromptTokenCount`` is the first hop's prompt."""
    merged = {
        key: sum(int(hop.get(key) or 0) for hop in hops)
        for key in _USAGE_COUNT_KEYS
        if any(key in hop for hop in hops)
    }
    first = hops[0] if hops else {}
    merged["initialPromptTokenCount"] = int(first.get("promptTokenCount") or 0)
    merged["initialCachedContentTokenCount"] = int(first.get("cachedContentTokenCount") or 0)
    return merged


def merge_hop_responses(hops: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One response whose model turn joins every hop's parts, ending as the last hop did."""
    parts = [
        part
        for hop in hops
        for part in ((_candidate(hop).get("content") or {}).get("parts") or [])
        if isinstance(part, dict)
    ]
    last = _candidate(hops[-1]) if hops else {}
    candidate = {**last, "content": {**(last.get("content") or {}), "role": "model", "parts": parts}}
    merged_usage = merge_hop_usage([hop.get("usageMetadata") or {} for hop in hops])
    return {**dict(hops[-1] if hops else {}), "candidates": [candidate], "usageMetadata": merged_usage}


def split_stream_continuation(
    event: Mapping[str, Any], hop_usage: list[dict[str, Any]],
) -> tuple[dict[str, Any], str | None]:
    """``(event to consume, token to resend if the stream ends here)`` for one SSE event.

    A CONTINUATION finish is not the end: its finish reason and (per-stream
    cumulative) usage are held back in ``hop_usage`` and the token returned for
    the next hop. The real final event receives the usage summed across hops.
    A token on an event with no finish is a mid-stream checkpoint: it commits
    that event and everything before it.
    """
    token = continuation_token(event)
    if token:
        hop_usage.append(event.get("usageMetadata") or {})
        candidate = {key: value for key, value in _candidate(event).items() if key not in ("finishReason", "continuationToken")}
        return {key: value for key, value in event.items() if key != "usageMetadata"} | {"candidates": [candidate]}, token
    candidate = _candidate(event)
    if hop_usage and candidate.get("finishReason"):
        return {**event, "usageMetadata": merge_hop_usage([*hop_usage, event.get("usageMetadata") or {}])}, None
    checkpoint = None if candidate.get("finishReason") else candidate.get("continuationToken")
    return dict(event), checkpoint if isinstance(checkpoint, str) and checkpoint else None


def _parts_text(parts: list[Mapping[str, Any]]) -> str:
    return "".join(
        str(part.get("text") or "") for part in parts
        if isinstance(part, dict) and not part.get("thought") and isinstance(part.get("text"), str)
    )


def _result_from_hops(
    hops: list[dict[str, Any]], *, max_hops: int, requested_max_tokens: Any,
) -> LongDecodeResult:
    payload = merge_hop_responses(hops) if len(hops) > 1 else dict(hops[0])
    candidate = _candidate(payload)
    parts = ((candidate.get("content") or {}).get("parts") or [])
    finish = str(candidate.get("finishReason") or "")
    exhausted = bool(
        continuation_token(hops[-1])
        and isinstance(requested_max_tokens, int)
        and long_decode_hops(requested_max_tokens) >= max_hops
    )
    return LongDecodeResult(
        payload=payload,
        hops=len(hops),
        text=_parts_text(parts),
        usage=dict(payload.get("usageMetadata") or {}),
        finish_reason=finish,
        continuation_exhausted=exhausted,
    )


def _deadline(timeout: float | None, hops: int) -> float | None:
    """Overall wall-clock budget for every hop of one long decode."""
    import time

    if timeout is None:
        return None
    try:
        base = float(timeout)
    except (TypeError, ValueError):
        return None
    return time.monotonic() + scaled_timeout_seconds(base, hops)


def _remaining(deadline: float | None) -> float | None:
    import time

    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise LongDecodeError(
            "Gemini long decode exhausted its timeout budget before the next hop; "
            "the response is incomplete."
        )
    return remaining


def long_decode(
    send: Callable[..., Any],
    request: dict[str, Any],
    *,
    model: str = "",
    stream: bool = False,
    max_hops: int = DEFAULT_MAX_HOPS,
    timeout: float | None = None,
    max_resumes: int = DEFAULT_MAX_RESUMES,
) -> LongDecodeResult:
    """Run a long decode to completion.

    ``send(body, *, stream, timeout)`` performs one REAL provider request and
    returns a JSON dict (unary) or an iterator of JSON events (stream). The same
    request body is resent with ``continuationToken`` on every CONTINUATION hop;
    the partial output is never part of the request.
    """
    generation = request.get("generationConfig") if isinstance(request.get("generationConfig"), dict) else {}
    budget = generation.get("maxOutputTokens")
    if isinstance(budget, int) and not isinstance(budget, bool):
        hop_ceiling = max(1, min(int(max_hops or DEFAULT_MAX_HOPS), long_decode_hops(budget)))
    else:
        hop_ceiling = max(1, int(max_hops or DEFAULT_MAX_HOPS))
    if stream:
        return stream_with_checkpoint(
            lambda body, *, timeout: send(body, stream=True, timeout=timeout),
            request,
            model=model,
            max_hops=hop_ceiling,
            timeout=timeout,
            max_resumes=max_resumes,
        )
    deadline = _deadline(timeout, hop_ceiling)
    hops = [send(request, stream=False, timeout=_remaining(deadline))]
    while (
        len(hops) < hop_ceiling
        and (token := continuation_token(hops[-1]))
    ):
        hops.append(send(
            {**request, "continuationToken": token}, stream=False, timeout=_remaining(deadline),
        ))
    return _result_from_hops(hops, max_hops=hop_ceiling, requested_max_tokens=budget)


def stream_with_checkpoint(
    send_stream: Callable[..., Iterator[dict[str, Any]]],
    request: dict[str, Any],
    *,
    model: str = "",
    max_hops: int = DEFAULT_MAX_HOPS,
    timeout: float | None = None,
    max_resumes: int = DEFAULT_MAX_RESUMES,
) -> LongDecodeResult:
    """Stream a long decode, resuming once from the last checkpoint on a drop.

    Usage is merged across clean CONTINUATION hops and the final event; parts
    produced after the last checkpoint of a dropped stream are discarded before
    the resume, because the provider will regenerate them from that checkpoint.
    """
    hop_usage: list[dict[str, Any]] = []
    parts: list[dict[str, Any]] = []
    committed_parts = 0
    final_event: dict[str, Any] = {}
    hop_ceiling = max(1, int(max_hops or DEFAULT_MAX_HOPS))
    deadline = _deadline(timeout, hop_ceiling)
    max_resumes = max(0, int(max_resumes))
    resumes = 0
    hops = 0
    resume_token: str | None = None
    body = request
    while True:
        hops += 1
        token_after_hop: str | None = None
        last_usage: dict[str, Any] | None = None
        usage_recorded = False
        try:
            for event in send_stream(body, timeout=_remaining(deadline)):
                usage = event.get("usageMetadata")
                if isinstance(usage, dict):
                    last_usage = usage
                recorded_before = len(hop_usage)
                event, token = split_stream_continuation(event, hop_usage)
                if len(hop_usage) > recorded_before:
                    usage_recorded = True
                candidate = _candidate(event)
                for part in ((candidate.get("content") or {}).get("parts") or []):
                    if isinstance(part, dict):
                        parts.append(part)
                if candidate.get("finishReason"):
                    final_event = event
                if token:
                    token_after_hop = resume_token = token
                    committed_parts = len(parts)
                elif candidate.get("finishReason"):
                    resume_token = None
        except Exception:  # noqa: BLE001 - a transport drop is resumable; anything else re-raises
            if not resume_token or resumes >= max_resumes:
                raise
            if last_usage and not usage_recorded:
                # The dropped request was billed up to its checkpoint; count it.
                hop_usage.append(last_usage)
                usage_recorded = True
            resumes += 1
            del parts[committed_parts:]
            body = {**request, "continuationToken": resume_token}
            resume_token = None
            hops -= 1  # a resume continues the same hop
            continue
        if not token_after_hop or hops >= hop_ceiling:
            break
        body = {**request, "continuationToken": token_after_hop}

    candidate = {k: v for k, v in _candidate(final_event).items() if k not in ("continuationToken",)}
    candidate = {**candidate, "content": {"role": "model", "parts": parts}}
    usage = final_event.get("usageMetadata") if isinstance(final_event.get("usageMetadata"), dict) else {}
    payload = {**final_event, "candidates": [candidate], "usageMetadata": usage}
    finish = str(candidate.get("finishReason") or "")
    return LongDecodeResult(
        payload=payload,
        hops=hops,
        text=_parts_text(parts),
        usage=dict(usage),
        finish_reason=finish,
        continuation_exhausted=bool(token_after_hop and hops >= hop_ceiling),
    )
