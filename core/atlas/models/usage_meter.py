"""One authoritative token meter for every Atlas model request.

DSH parity: ``@deepseek-ai/dsh-token-meter`` prices each attempt/node from
authoritative provider usage and keeps the buckets disjoint —
``inputTokens`` is uncached input only, cached input is reported separately as
``cacheReadTokens``/``cacheWriteTokens`` so billed input is their sum, and
``reasoningTokens`` is an output subset. ``dsh-llm``'s ``TokenUsage`` note is
explicit: adapters whose provider folds cache hits into a total prompt count
(DeepSeek's ``prompt_tokens``) subtract them out.

Atlas used to build this shape twice: ``kernel.model_call._usage_row`` for
conversation turns and ``engine.agent.turn_usage.report_auxiliary_usage`` for
auxiliary requests. The auxiliary copy never computed ``cached_input_tokens``/
``cache_write_tokens``, so the same provider payload produced a different
billable input and a different cost depending on which path issued the call,
and a stream retry that re-reported ``usage`` could add the same tokens twice.
This module is the single meter:

* :func:`measure_usage` turns one provider usage payload into an immutable
  :class:`UsageMeasurement` with disjoint buckets, a reasoning subset, the
  route-priced image tokens, and the request estimate used before the reply;
* :class:`TokenMeter` accumulates one measurement per billed transport attempt
  (keyed by attempt id), so a retried or stream→non-stream fallback call is
  totalled once per attempt that actually reached the provider;
* :meth:`UsageMeasurement.row` and :meth:`TokenMeter.totals` are the only
  usage-row builders in the process.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Mapping, Sequence

__all__ = [
    "TokenMeter",
    "UsageMeasurement",
    "compare_usage_payloads",
    "extract_provider_usage",
    "measure_usage",
    "ttft_stage_durations",
    "usage_row",
]

#: Keys that carry a provider-reported cache *read* (hit) count.
_CACHE_READ_KEYS = (
    "prompt_cache_hit_tokens",      # DeepSeek
    "cache_read_input_tokens",      # Anthropic
    "cached_input_tokens",
    "cached_tokens",                # OpenAI prompt_tokens_details
    "cache_read",
)
#: Keys that carry a provider-reported cache *write* (creation) count.
_CACHE_WRITE_KEYS = (
    "cache_creation_input_tokens",  # Anthropic
    "cache_write_input_tokens",
    "cache_write_tokens",
)
_REASONING_KEYS = (
    "reasoning_tokens",
    "reasoning_output_tokens",
)
_DETAIL_CONTAINERS = (
    "prompt_tokens_details",
    "input_tokens_details",
    "completion_tokens_details",
    "output_tokens_details",
)
_INPUT_KEYS = ("prompt_tokens", "input_tokens", "input")
_OUTPUT_KEYS = ("completion_tokens", "output_tokens", "output")
_TOTAL_KEYS = ("total_tokens", "total")


def _as_mapping(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if isinstance(payload, Mapping):
        return dict(payload)
    dump = getattr(payload, "model_dump", None)
    if callable(dump):
        try:
            result = dump(exclude_none=True)
            if isinstance(result, Mapping):
                return dict(result)
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
            pass
    result = {}
    for key in (*_INPUT_KEYS, *_OUTPUT_KEYS, *_TOTAL_KEYS, *_CACHE_READ_KEYS,
                *_CACHE_WRITE_KEYS, *_REASONING_KEYS, *_DETAIL_CONTAINERS):
        try:
            value = getattr(payload, key, None)
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
            continue
        if value is None:
            continue
        nested = getattr(value, "model_dump", None)
        result[key] = nested(exclude_none=True) if callable(nested) else value
    return result


def _count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if not math.isfinite(number) or number < 0:
            return None
        return int(number)
    return None


def _first_count(mapping: Mapping[str, Any], keys: Sequence[str]) -> tuple[int | None, str]:
    for key in keys:
        count = _count(mapping.get(key))
        if count is not None:
            return count, key
    return None, ""


def _details(mapping: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for key in _DETAIL_CONTAINERS:
        value = mapping.get(key)
        if isinstance(value, Mapping):
            merged.update(value)
        elif value is not None:
            merged.update(_as_mapping(value))
    return merged


def extract_provider_usage(payload: Any) -> dict[str, Any]:
    """Provider payload -> canonical counters, with the reported field names.

    The return value keeps every bucket disjoint and records which fields the
    provider actually reported (``cache_fields``/``reasoning_reported``), so a
    caller can tell "reported 0 cache hits" from "said nothing about cache".
    """
    mapping = _as_mapping(payload)
    details = _details(mapping)
    combined = {**details, **mapping}

    prompt, prompt_key = _first_count(combined, _INPUT_KEYS)
    output, output_key = _first_count(combined, _OUTPUT_KEYS)
    total, total_key = _first_count(combined, _TOTAL_KEYS)
    cache_read, read_key = _first_count(combined, _CACHE_READ_KEYS)
    cache_write, write_key = _first_count(combined, _CACHE_WRITE_KEYS)
    reasoning, reasoning_key = _first_count(combined, _REASONING_KEYS)

    cache_fields: list[str] = [key for key in (read_key, write_key) if key]
    cache_buckets_folded = bool(
        prompt_key in {"prompt_tokens", "input"}
        and (read_key or write_key)
    )
    reported = prompt is not None or output is not None
    prompt_total = int(prompt or 0)
    cache_read_tokens = int(cache_read or 0)
    cache_write_tokens = int(cache_write or 0)
    if cache_buckets_folded:
        # OpenAI/DeepSeek aggregate prompt count contains the cache hits; the
        # disjoint uncached bucket is the remainder. Anthropic's input_tokens
        # is already exclusive of its cache buckets, so it is not subtracted.
        # Clamp defensively: a relay that miscounts one bucket must not make
        # the three buckets exceed the prompt total it also reported.
        cache_write_tokens = min(cache_write_tokens, prompt_total)
        cache_read_tokens = min(cache_read_tokens, prompt_total - cache_write_tokens)
        uncached = prompt_total - cache_read_tokens - cache_write_tokens
    else:
        uncached = prompt_total
        prompt_total = uncached + cache_read_tokens + cache_write_tokens

    output_tokens = int(output or 0)
    reasoning_tokens = int(reasoning or 0)
    if reasoning_tokens > output_tokens:
        reasoning_tokens = output_tokens
    derived_total = prompt_total + output_tokens
    if total is not None and total < derived_total:
        # A provider total smaller than prompt+output contradicts the buckets;
        # report the derived total rather than a number no arithmetic explains.
        total = None
    total_tokens = int(total) if total is not None else derived_total

    return {
        "reported": bool(reported),
        "prompt_tokens": prompt_total,
        "uncached_input_tokens": int(uncached),
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "total_tokens": int(total_tokens),
        "cache_fields": tuple(cache_fields),
        "cache_buckets_folded": cache_buckets_folded,
        "prompt_field": prompt_key,
        "output_field": output_key,
        "total_field": total_key,
        "reasoning_field": reasoning_key,
    }


@dataclass(frozen=True, slots=True)
class UsageMeasurement:
    """One attempt's exact token accounting (DSH ``TokenUsage`` + Atlas fields)."""

    input_tokens: int                 # total prompt tokens (billed input)
    uncached_input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_tokens: int
    image_tokens: int                 # route-priced visual tokens (estimate side)
    estimated_input_tokens: int
    source: str                       # "provider" | "estimated"
    cache_fields: tuple[str, ...] = ()
    reasoning_reported: bool = False

    @property
    def reported(self) -> bool:
        return self.source == "provider"

    @property
    def cache_usage_available(self) -> bool:
        return bool(self.cache_fields)

    def as_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "total_tokens": self.total_tokens,
            "image_tokens": self.image_tokens,
            "estimated_input_tokens": self.estimated_input_tokens,
            "source": self.source,
            "usage_available": self.reported,
            "cache_usage_available": self.cache_usage_available,
            "cache_fields": list(self.cache_fields),
            "reasoning_reported": self.reasoning_reported,
        }

    def row(
        self, *, request_id: str = "", purpose: str = "", model: str = "",
        provider: str = "", wire_model: str = "", duration_ms: int = 0,
        extra: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The one Atlas usage row (budget, ledger and audit all consume this)."""
        row: dict[str, Any] = {
            "request_id": str(request_id),
            "purpose": str(purpose),
            "model": str(model),
            "provider": str(provider),
            "wire_model": str(wire_model),
            "input_tokens": self.input_tokens,
            "uncached_input_tokens": self.uncached_input_tokens,
            "cached_input_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "image_tokens": self.image_tokens,
            "total_tokens": self.total_tokens,
            "context_tokens": self.input_tokens or self.estimated_input_tokens,
            "estimated_input_tokens": self.estimated_input_tokens,
            "usage_available": self.reported,
            "cache_usage_available": self.cache_usage_available,
            "cache_usage_fields": list(self.cache_fields),
            "duration_ms": int(duration_ms or 0),
        }
        if extra:
            for key, value in extra.items():
                if key not in row and isinstance(value, (str, int, float, bool)):
                    row[key] = value
        return row


def measure_usage(
    payload: Any, *, estimated_input_tokens: int = 0, image_tokens: int = 0,
    source: str = "",
) -> UsageMeasurement:
    """Price one attempt: provider usage when reported, request estimate otherwise.

    ``image_tokens`` is route-priced visual token accounting from
    :mod:`atlas.models.image_tokens`. A provider that reports usage has already
    billed those images in its prompt count, so the visual tokens are recorded
    for transparency but never added to the reported input; they only extend
    the *estimate* used for budget reservation before a reply exists.
    """
    counters = extract_provider_usage(payload)
    estimate = max(0, int(estimated_input_tokens or 0))
    images = max(0, int(image_tokens or 0))
    if counters["reported"]:
        measured_source = str(source or "provider")
        return UsageMeasurement(
            input_tokens=counters["prompt_tokens"],
            uncached_input_tokens=counters["uncached_input_tokens"],
            cache_read_tokens=counters["cache_read_tokens"],
            cache_write_tokens=counters["cache_write_tokens"],
            output_tokens=counters["output_tokens"],
            reasoning_tokens=counters["reasoning_tokens"],
            total_tokens=counters["total_tokens"],
            image_tokens=images,
            estimated_input_tokens=estimate,
            source=measured_source,
            cache_fields=tuple(counters["cache_fields"]),
            reasoning_reported=bool(counters["reasoning_field"]),
        )
    return UsageMeasurement(
        input_tokens=estimate,
        uncached_input_tokens=estimate,
        cache_read_tokens=0,
        cache_write_tokens=0,
        output_tokens=0,
        reasoning_tokens=0,
        total_tokens=estimate,
        image_tokens=images,
        estimated_input_tokens=estimate,
        source="estimated",
        cache_fields=(),
        reasoning_reported=False,
    )


def ttft_stage_durations(
    *,
    queued_at: float | None = None,
    request_sent_at: float | None = None,
    first_provider_event_at: float | None = None,
    first_content_at: float | None = None,
    completed_at: float | None = None,
) -> dict[str, int]:
    """Stage durations in ms from monotonic marks for one model attempt.

    Stages follow the local TTFT contract without inventing provider-internal
    time: ``queued`` (attempt admitted -> request sent), ``network`` (request
    sent -> first provider event), ``first_content`` (attempt admitted -> first
    non-empty output) and ``decode`` (first content -> completion). Missing
    marks leave the stage absent, never zero-filled.
    """
    marks = {
        "queued_at": queued_at,
        "request_sent_at": request_sent_at,
        "first_provider_event_at": first_provider_event_at,
        "first_content_at": first_content_at,
        "completed_at": completed_at,
    }

    def elapsed(start: str, finish: str) -> int | None:
        first, last = marks.get(start), marks.get(finish)
        if first is None or last is None or last < first:
            return None
        return max(0, int(round((last - first) * 1000)))

    stages: dict[str, int] = {}
    for name, start, finish in (
        ("queued_ms", "queued_at", "request_sent_at"),
        ("network_ms", "request_sent_at", "first_provider_event_at"),
        ("first_content_ms", "queued_at", "first_content_at"),
        ("decode_ms", "first_content_at", "completed_at"),
    ):
        value = elapsed(start, finish)
        if value is not None:
            stages[name] = value
    return stages


#: Row-level shim kept for call sites that already own a raw payload.
def usage_row(
    payload: Any, *, request_id: str = "", purpose: str = "", model: str = "",
    provider: str = "", wire_model: str = "", duration_ms: int = 0,
    estimated_input_tokens: int = 0, image_tokens: int = 0,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return measure_usage(
        payload, estimated_input_tokens=estimated_input_tokens, image_tokens=image_tokens,
    ).row(
        request_id=request_id, purpose=purpose, model=model, provider=provider,
        wire_model=wire_model, duration_ms=duration_ms, extra=extra,
    )


def compare_usage_payloads(left: Any, right: Any) -> bool:
    """Whether two provider payloads bill identically (retry/fallback dedupe)."""
    return extract_provider_usage(left) == extract_provider_usage(right)


@dataclass
class TokenMeter:
    """Per-call meter: one measurement per billed attempt id, never two.

    A streamed attempt reports usage in a terminal SSE packet; the retry or the
    non-stream fallback that replaces it must not add that attempt's tokens a
    second time. Entries are keyed by the attempt id the kernel minted for the
    request, and a repeated report for the same id *replaces* the earlier
    measurement instead of summing it.
    """

    model: str = ""
    wire_model: str = ""
    purpose: str = "conversation"
    pricing: Callable[..., Decimal | None] | None = None
    nodes: list[dict[str, Any]] = field(default_factory=list)
    _by_attempt: dict[str, int] = field(default_factory=dict)
    #: Optional identity carried into the canonical model_usage fact.
    session_id: str = ""
    turn_id: str = ""
    query_source: str = ""
    provider: str = ""
    #: ``False`` keeps unit tests or tooling from touching the agent DB.
    persist_facts: bool = True
    _started_monotonic: float = field(default_factory=time.monotonic)
    _started_at: str = field(
        default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds")
    )

    # -- recording ---------------------------------------------------------
    def record(
        self, attempt_id: str, payload: Any, *,
        estimated_input_tokens: int = 0, image_tokens: int = 0,
        kind: str = "attempt", endpoint: str = "",
        first_token_ms: int | None = None,
        stage_timings: Mapping[str, int] | None = None,
        status: str = "completed",
        duration_ms: int | None = None,
    ) -> bool:
        """Upsert one attempt's measurement; ``True`` when it was new."""
        measurement = measure_usage(
            payload, estimated_input_tokens=estimated_input_tokens, image_tokens=image_tokens,
        )
        node = {
            "attempt_id": str(attempt_id or ""),
            "kind": str(kind or "attempt"),
            "endpoint": str(endpoint or ""),
            "model": str(self.model or ""),
            "wire_model": str(self.wire_model or ""),
            "purpose": str(self.purpose or ""),
            "status": str(status or "completed"),
            **measurement.as_dict(),
            **({
                "first_token_ms": max(0, int(first_token_ms)),
            } if first_token_ms is not None else {}),
            **({
                "stage_timings": {
                    str(key): max(0, int(value))
                    for key, value in stage_timings.items()
                    if isinstance(value, (int, float)) and not isinstance(value, bool)
                },
            } if stage_timings else {}),
            "cost_usd": _cost_str(
                self.pricing, self.model, measurement,
            ),
        }
        key = str(attempt_id or "")
        index = self._by_attempt.get(key)
        if index is not None:
            self.nodes[index] = node
            self._emit_fact(node, measurement, attempt_id=key, duration_ms=duration_ms)
            return False
        self._by_attempt[key] = len(self.nodes)
        self.nodes.append(node)
        self._emit_fact(node, measurement, attempt_id=key, duration_ms=duration_ms)
        return True

    def _emit_fact(
        self, node: Mapping[str, Any], measurement: UsageMeasurement, *,
        attempt_id: str, duration_ms: int | None = None,
    ) -> None:
        """Best-effort canonical per-request row for a completed attempt."""
        if not self.persist_facts or not measurement.reported or not self.model:
            return
        try:
            from atlas.project_context import current_session_id
            from atlas.usage import record_model_usage

            query_source = (
                self.query_source
                or ("main_turn" if self.purpose == "conversation" else self.purpose)
                or "conversation"
            )
            resolved_duration = int(
                duration_ms if duration_ms is not None
                else (time.monotonic() - self._started_monotonic) * 1000
            )
            first_token_at = ""
            if node.get("first_token_ms") is not None:
                try:
                    first_token_at = (
                        datetime.fromisoformat(self._started_at)
                        + timedelta(milliseconds=int(node["first_token_ms"]))
                    ).isoformat(timespec="milliseconds")
                except (TypeError, ValueError):
                    first_token_at = ""
            record_model_usage(
                usage_id=f"usage_model_{query_source}_{attempt_id}",
                logical_request_id=attempt_id,
                attempt_index=max(0, len(self.nodes) - 1),
                session_id=self.session_id or current_session_id() or "",
                turn_id=self.turn_id,
                query_source=query_source,
                provider_id=self.provider,
                model_id=self.model,
                status=str(node.get("status") or "completed"),
                started_at=self._started_at,
                first_token_at=first_token_at,
                completed_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
                duration_ms=resolved_duration,
                time_to_first_token_ms=(
                    int(node["first_token_ms"]) if node.get("first_token_ms") is not None else None
                ),
                input_tokens=measurement.input_tokens,
                output_tokens=measurement.output_tokens,
                reasoning_tokens=measurement.reasoning_tokens,
                cache_creation_input_tokens=measurement.cache_write_tokens,
                cache_read_input_tokens=measurement.cache_read_tokens,
                computed_total_tokens=measurement.total_tokens,
                raw_usage={
                    "input_tokens": measurement.input_tokens,
                    "output_tokens": measurement.output_tokens,
                    "reasoning_tokens": measurement.reasoning_tokens,
                    "cache_read_tokens": measurement.cache_read_tokens,
                    "cache_write_tokens": measurement.cache_write_tokens,
                    "total_tokens": measurement.total_tokens,
                },
                stage_timings=node.get("stage_timings"),
            )
        except Exception:  # noqa: BLE001 - fact collection never breaks a model call
            return

    def record_measurement(
        self, attempt_id: str, measurement: UsageMeasurement, *, kind: str = "attempt",
        endpoint: str = "",
    ) -> bool:
        node = {
            "attempt_id": str(attempt_id or ""),
            "kind": str(kind or "attempt"),
            "endpoint": str(endpoint or ""),
            "model": str(self.model or ""),
            "wire_model": str(self.wire_model or ""),
            "purpose": str(self.purpose or ""),
            **measurement.as_dict(),
            "cost_usd": _cost_str(self.pricing, self.model, measurement),
        }
        key = str(attempt_id or "")
        index = self._by_attempt.get(key)
        if index is not None:
            self.nodes[index] = node
            self._emit_fact(node, measurement, attempt_id=key)
            return False
        self._by_attempt[key] = len(self.nodes)
        self.nodes.append(node)
        self._emit_fact(node, measurement, attempt_id=key)
        return True

    # -- inspection --------------------------------------------------------
    def attempt_count(self) -> int:
        return len(self.nodes)

    def billed_input_tokens(self) -> int:
        return sum(int(node.get("input_tokens") or 0) for node in self.nodes)

    def totals(self) -> dict[str, Any]:
        """Disjoint aggregate across attempts (DSH ``TurnTokenUsage`` shape)."""
        if not self.nodes:
            return {
                "attempts": 0, "input_tokens": 0, "uncached_input_tokens": 0,
                "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 0,
                "reasoning_tokens": 0, "image_tokens": 0, "total_tokens": 0,
                "usage_available": False, "cache_usage_available": False,
                "cost_usd": None, "routes": [],
            }
        nodes = self.nodes
        cache_read = sum(int(node.get("cache_read_tokens") or 0) for node in nodes)
        cache_write = sum(int(node.get("cache_write_tokens") or 0) for node in nodes)
        totals = {
            "attempts": len(nodes),
            "input_tokens": sum(int(node.get("input_tokens") or 0) for node in nodes),
            "uncached_input_tokens": sum(int(node.get("uncached_input_tokens") or 0) for node in nodes),
            "cache_read_tokens": cache_read,
            "cache_write_tokens": cache_write,
            "output_tokens": sum(int(node.get("output_tokens") or 0) for node in nodes),
            "reasoning_tokens": sum(int(node.get("reasoning_tokens") or 0) for node in nodes),
            "image_tokens": sum(int(node.get("image_tokens") or 0) for node in nodes),
            "total_tokens": sum(int(node.get("total_tokens") or 0) for node in nodes),
            "usage_available": any(bool(node.get("usage_available")) for node in nodes),
            "cache_usage_available": all(
                bool(node.get("cache_usage_available")) for node in nodes),
            "routes": sorted({
                f"{node.get('model') or ''}\0{node.get('wire_model') or ''}"
                for node in nodes if node.get("usage_available")
            }),
        }
        costs = [node.get("cost_usd") for node in nodes]
        if costs and all(isinstance(item, str) and item for item in costs):
            totals["cost_usd"] = str(sum(Decimal(item) for item in costs))
        else:
            totals["cost_usd"] = None
        totals["routes"] = [route.replace("\0", "/") for route in totals["routes"]]
        return totals

    def snapshot(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "wire_model": self.wire_model,
            "purpose": self.purpose,
            "nodes": [dict(node) for node in self.nodes],
            "totals": self.totals(),
        }


def _cost_str(
    pricing: Callable[..., Decimal | None] | None, model: str, measurement: UsageMeasurement,
) -> str | None:
    if not measurement.reported:
        return None
    estimator = pricing
    if estimator is None:
        try:
            from atlas.usage_pricing import estimate_cost as estimator  # noqa: N813
        except Exception:  # noqa: BLE001 - pricing is advisory; accounting must not fail
            return None
    try:
        cost = estimator(
            model,
            input_tokens=measurement.input_tokens,
            output_tokens=measurement.output_tokens,
            cached_input_tokens=measurement.cache_read_tokens,
            cache_write_tokens=measurement.cache_write_tokens,
        )
    except (TypeError, ValueError, KeyError, ArithmeticError, RuntimeError):
        return None
    if cost is None:
        return None
    try:
        return str(Decimal(cost))
    except (TypeError, ValueError, ArithmeticError):
        return None