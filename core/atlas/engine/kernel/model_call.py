# Ported from openai/codex@6c0c6759d0617d7670826b61aca0a931bbb6db1f: codex-rs/core/src/responses_retry.rs (Apache-2.0)
# Claude Code v2.1.296 retry settings are modeled from https://code.claude.com/docs/en/env-vars.
# SPDX-License-Identifier: Apache-2.0
"""Routed streaming model calls with classified retries and partial response retention."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from atlas.engine.kernel.repair import normalize_tool_results
from atlas.engine.kernel.stream_guards import (
    DEFAULT_STREAM_EVENT_HIGH_WATER,
    ModelStreamEventQueue,
    StreamEventQueueWriteError,
    StreamRecoveryController,
    select_recovery_anchor,
    wait_task_or_cancel,
)
from atlas.models.request_admission import admission_key, get_request_admission

# One retry authority: the ledger, reason classification, backoff cap and the
# provider-neutral fault classes live in ``atlas.models.retry_ledger``. This
# module re-exports the fault names every caller already imports from here.
from atlas.models.provider_tool_rounds import (
    ProviderToolRoundTracker,
    provider_tool_events_from_chunk,
)
from atlas.models.retry_ledger import (
    DEFAULT_MAX_DELAY_S,
    FAULT_AUTH,
    FAULT_CONTEXT_OVERFLOW,
    FAULT_FATAL,
    FAULT_RATE_LIMIT,
    FAULT_TRANSIENT_NETWORK,
    REASON_INVALID_REQUEST,
    REASON_TRANSPORT,
    RetryLedger,
    classify_retry_reason,
    endpoint_host as _retry_endpoint_host,
    fault_for_reason,
    is_retryable_reason,
    plan_delay,
    record_retry_state,
)
from atlas.models.usage_meter import TokenMeter, measure_usage


def _stable_wire_value(value: Any) -> Any:
    """Canonicalize JSON objects so equivalent tool schemas serialize identically."""
    if isinstance(value, dict):
        return {key: _stable_wire_value(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_stable_wire_value(item) for item in value]
    return value


def _stable_tool_definitions(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Keep the provider-visible tool prefix stable across turns and retries."""
    normalized = [_stable_wire_value(tool) for tool in (tools or [])]
    return sorted(normalized, key=lambda tool: (
        str(((tool.get("function") or {}).get("name") or "")),
        json.dumps(tool, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    ))


def _budget_input_estimate(
    messages: list[dict[str, Any]], *, route: Any, wire_model: str,
) -> int:
    """Input-token estimate for one request, metering image payloads separately.

    Text-only histories keep the original JSON estimate exactly. Image turns
    project the base64 payload out of the text side; DeepSeek routes add the
    published v41 grid price per occurrence, so an image is never charged both
    as text and as vision tokens. Estimation must never block a request, so any
    failure falls back to the original estimate.
    """
    import logging

    from atlas.models.image_tokens import strip_image_payloads
    from atlas.models.tokens import estimate_tokens

    def _estimate(items: Any) -> int:
        return max(1, estimate_tokens(
            json.dumps(items, ensure_ascii=False, default=str), model=wire_model,
        ))

    if not _has_images(messages):
        return _estimate(messages)
    try:
        return _estimate(strip_image_payloads(messages)) + _image_token_estimate(
            messages, route,
        )
    except Exception:  # noqa: BLE001 - estimation must never block the request
        logging.getLogger(__name__).warning(
            "model_call.image_token_estimate_failed", exc_info=True,
        )
        return _estimate(messages)


def _image_token_estimate(messages: list[dict[str, Any]], route: Any) -> int:
    """Route-priced visual tokens for one history (0 on non-DeepSeek routes)."""
    from atlas.models.image_tokens import (
        deepseek_message_image_tokens,
        is_deepseek_route,
    )

    if not _has_images(messages):
        return 0
    try:
        if not is_deepseek_route(route):
            return 0
        return max(0, int(deepseek_message_image_tokens(messages)))
    except Exception:  # noqa: BLE001 - an unreadable image is simply "no price"
        return 0


def _has_images(messages: list[dict[str, Any]]) -> bool:
    from atlas.models.image_tokens import iter_image_parts

    try:
        return any(iter_image_parts(messages))
    except (AttributeError, TypeError, ValueError, KeyError):  # unreadable shape = no images
        return False


@dataclass(slots=True)
class ModelCallResult:
    text: str
    tool_calls: list[dict[str, Any]]
    usage: dict[str, Any]
    attempts: int
    duration_ms: int
    model: str
    provider: str
    reasoning_content: str = ""
    reasoning_details: list[dict[str, Any]] = field(default_factory=list)
    finish_reason: str | None = None
    # Durable retry ledger snapshot for this call (attempts, reasons, delays,
    # fallback decisions and metered tokens); empty only for manual construction.
    retry_state: dict[str, Any] = field(default_factory=dict)
    # Ordered provider-executed builtin tool rounds observed in this response.
    # Each entry is a persisted part snapshot with ``providerExecuted`` metadata.
    provider_tool_rounds: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class _ToolDelta:
    call_id: str = ""
    name: str = ""
    arguments: str = ""


class ModelCallError(RuntimeError):
    def __init__(self, detail: str, *, category: str, status: int | None = None,
                 retryable: bool = False, service: str = "",
                 retry_after_seconds: float | None = None) -> None:
        super().__init__(detail)
        self.category = category
        self.status = status
        self.retryable = retryable
        self.service = service
        self.retry_after_seconds = retry_after_seconds
        # Filled by complete_stream from classify_fault; empty on manually built errors.
        self.fault = ""
        # Provider/CLI-supplied turn fault code (``x-turn-fault``), preserved so
        # an external host's cancellation/fault taxonomy survives the retry
        # ledger instead of being flattened into a local category.
        self.external_fault_code = ""


_RATE_LIMIT_RETRY_RE = re.compile(
    r"try again in\s*(\d+(?:\.\d+)?)\s*(s|ms|seconds?)", re.IGNORECASE,
)


def _retry_environment(
    max_retries: int | None,
    retry_watchdog: bool | None,
    retry_watchdog_max_wait_s: float | None,
    overloaded_retry_base_delay_s: float | None,
) -> tuple[int, bool, float | None, float]:
    watchdog = (
        os.environ.get("CLAUDE_CODE_RETRY_WATCHDOG") == "1"
        if retry_watchdog is None else bool(retry_watchdog)
    )
    env_retry_count: int | None = None
    if max_retries is None:
        try:
            raw_retries = os.environ.get("CLAUDE_CODE_MAX_RETRIES")
            if raw_retries is not None:
                parsed_retries = float(raw_retries.replace("_", ""))
                if (
                    math.isfinite(parsed_retries)
                    and parsed_retries >= 0
                    and parsed_retries.is_integer()
                ):
                    env_retry_count = int(parsed_retries)
        except (TypeError, ValueError, OverflowError):
            pass
        retries = env_retry_count if env_retry_count is not None else (300 if watchdog else 10)
        if env_retry_count is not None and not watchdog:
            retries = min(retries, 15)
    else:
        retries = max(0, int(max_retries))

    if retry_watchdog_max_wait_s is None:
        try:
            raw_wait_ms = os.environ.get("CLAUDE_CODE_RETRY_WATCHDOG_MAX_WAIT_MS", "")
            wait_ms = int(raw_wait_ms) if raw_wait_ms.isdigit() else 0
            max_wait = wait_ms / 1000 if wait_ms > 0 else None
        except (TypeError, ValueError, OverflowError):
            max_wait = None
    else:
        try:
            value = float(retry_watchdog_max_wait_s)
            max_wait = value if math.isfinite(value) and value > 0 else None
        except (TypeError, ValueError, OverflowError):
            max_wait = None

    if overloaded_retry_base_delay_s is None:
        try:
            raw_base_ms = os.environ.get("CLAUDE_CODE_OVERLOADED_RETRY_BASE_DELAY_MS", "")
            base_ms = int(raw_base_ms) if raw_base_ms.isdigit() else 0
            base_delay = base_ms / 1000 if 500 <= base_ms <= 32000 else 0.5
        except (TypeError, ValueError, OverflowError):
            base_delay = 0.5
    else:
        try:
            value = float(overloaded_retry_base_delay_s)
            base_delay = value if math.isfinite(value) and 0.5 <= value <= 32.0 else 0.5
        except (TypeError, ValueError, OverflowError):
            base_delay = 0.5
    return retries, watchdog, max_wait, base_delay


def _get(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def _overlap_merge(old: str, new: str) -> str:
    """Merge a restarted stream without dropping its already observed prefix."""
    if not old:
        return new
    if not new or old.startswith(new):
        return old
    if new.startswith(old):
        return new
    limit = min(len(old), len(new))
    if limit < 8:
        return old + new
    for size in range(limit, 7, -1):
        if old.endswith(new[:size]):
            return old + new[size:]
    return old + new


def _status(exc: BaseException) -> int | None:
    current: Any = exc
    seen: set[int] = set()
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        response = _get(current, "response")
        for value in (
            _get(response, "status_code"), _get(response, "status"), _get(current, "status_code"),
            _get(current, "status"), _get(current, "http_status"),
        ):
            try:
                if value is not None:
                    return int(value)
            except (TypeError, ValueError):
                continue
        current = _get(current, "__cause__") or _get(current, "__context__")
    match = re.search(r"\b(?:http|status|code|error)[-_\s:]*([45]\d{2})\b", str(exc).lower())
    if match:
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            pass
    return None


def _error_text(exc: BaseException) -> str:
    parts: list[str] = [str(exc)]
    current: Any = exc
    seen: set[int] = set()
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        parts.append(type(current).__name__)
        for key in ("message", "body", "code", "type", "error", "detail"):
            try:
                value = _get(current, key)
                if value is None:
                    continue
                if isinstance(value, (dict, list, tuple)):
                    parts.append(json.dumps(value, ensure_ascii=False, default=str))
                else:
                    parts.append(str(value))
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                continue
        response = _get(current, "response")
        try:
            response_text = _get(response, "text")
            if response_text:
                parts.append(str(response_text))
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
            pass
        current = _get(current, "__cause__") or _get(current, "__context__")
    return " ".join(parts).lower()


def _provider_error_detail(exc: BaseException, *, secret: str = "") -> str:
    """Keep a bounded provider reason, never raw response documents or headers."""
    response = _get(exc, "response")
    details: list[str] = []
    try:
        body = response.json() if response is not None else None
        error = body.get("error", body) if isinstance(body, dict) else None
        if isinstance(error, dict):
            for key in ("message", "type", "code", "request_id"):
                value = error.get(key)
                if isinstance(value, (str, int)):
                    details.append(f"{key}: {value}")
            if isinstance(body.get("request_id"), str):
                details.append(f"request_id: {body['request_id']}")
        if response is not None:
            request_id = response.headers.get("x-request-id") or response.headers.get("request-id")
            if request_id:
                details.insert(0, f"request_id: {request_id}")
    except (AttributeError, ValueError, RuntimeError):
        pass
    # Redact before truncating so a credential straddling the limit cannot leak.
    detail = str(exc) + ("; " + "; ".join(details) if details else "")
    if secret:
        detail = detail.replace(secret, "[REDACTED]")
    detail = re.sub(r"\bsk-[\w-]+", "[REDACTED]", detail, flags=re.IGNORECASE)
    detail = re.sub(r"\bBearer\s+[^\s,;\"']+", "Bearer [REDACTED]", detail,
                    flags=re.IGNORECASE)
    detail = re.sub(
        r"(\b(?:api[_-]?key|access[_-]?token|token|password|secret)[\"']?\s*[=:]\s*)"
        r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s&;,\"'}\]]+)",
        r"\1[REDACTED]", detail, flags=re.IGNORECASE,
    )
    return " ".join(detail.split())[:1500]


def classify_error(exc: BaseException) -> tuple[str, bool, int | None]:
    """Delegate to Atlas's one provider-neutral classifier (HPACK-04)."""
    from atlas.agent.error_classifier import classify_error as _classify_error

    return _classify_error(exc)


def _header(exc: BaseException, name: str) -> str | None:
    current: Any = exc
    for _ in range(4):
        response = _get(current, "response")
        headers = _get(response, "headers")
        if headers is not None:
            try:
                value = headers.get(name)
                if value is None and callable(getattr(headers, "items", None)):
                    value = next((v for k, v in headers.items() if str(k).lower() == name.lower()), None)
                if value is not None:
                    return str(value).strip()
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                pass
        current = _get(current, "__cause__") or _get(current, "__context__")
        if current is None:
            break
    return None


def _retry_after_value(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            numeric = float(value)
            return max(0.0, numeric) if math.isfinite(numeric) else None
        except (TypeError, ValueError, OverflowError):
            return None
    seconds = getattr(value, "total_seconds", None)
    if callable(seconds):
        try:
            numeric = float(seconds())
            return max(0.0, numeric) if math.isfinite(numeric) else None
        except (TypeError, ValueError, OverflowError):
            return None
    raw = str(value).strip()
    try:
        numeric = float(raw)
        return max(0.0, numeric) if math.isfinite(numeric) else None
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        retry_at = parsedate_to_datetime(raw)
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=timezone.utc)
        return max(0.0, retry_at.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError, IndexError):
        return None


def _retry_after(exc: BaseException) -> float | None:
    status = _status(exc)
    reset_headers = (
        "anthropic-ratelimit-requests-reset",
        "anthropic-ratelimit-tokens-reset",
        "anthropic-ratelimit-input-tokens-reset",
        "anthropic-ratelimit-output-tokens-reset",
        "anthropic-priority-input-tokens-reset",
        "anthropic-priority-output-tokens-reset",
    )
    current: Any = exc
    seen: set[int] = set()
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        response = _get(current, "response")
        headers = _get(response, "headers")
        raw = None
        if headers is not None:
            try:
                raw = headers.get("Retry-After")
                if raw is None:
                    raw = headers.get("retry-after")
                if raw is None and callable(getattr(headers, "items", None)):
                    raw = next((value for key, value in headers.items()
                                if str(key).lower() == "retry-after"), None)
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                raw = None
        delay = _retry_after_value(raw)
        if delay is not None:
            return delay
        if status in {429, 529} and headers is not None:
            try:
                items = headers.items() if callable(getattr(headers, "items", None)) else ()
                lowered = {str(key).lower(): value for key, value in items}
                for header in reset_headers:
                    reset = lowered.get(header)
                    if reset is None:
                        continue
                    try:
                        reset_at = datetime.fromisoformat(str(reset).strip().replace("Z", "+00:00"))
                        if reset_at.tzinfo is None:
                            reset_at = reset_at.replace(tzinfo=timezone.utc)
                        return max(0.0, reset_at.timestamp() - time.time())
                    except (TypeError, ValueError, OverflowError):
                        continue
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                pass
        delay = _retry_after_value(_get(current, "retry_after"))
        if delay is not None:
            return delay
        current = _get(current, "__cause__") or _get(current, "__context__")
    match = _RATE_LIMIT_RETRY_RE.search(_error_text(exc))
    if match:
        try:
            value = float(match.group(1))
            return max(0.0, value / 1000 if match.group(2).lower() == "ms" else value)
        except (TypeError, ValueError, OverflowError):
            pass
    return None


def _backoff(retry_index: int) -> float:
    """Codex's shared 200 ms exponential backoff with up to 10% jitter."""
    base = 0.2 * (2 ** max(0, retry_index))
    return base * random.uniform(0.9, 1.1)


# --- Fault classes (DSH llm-retry parity, four-way) -------------------------
#
# FAULT_RATE_LIMIT / FAULT_CONTEXT_OVERFLOW / FAULT_AUTH /
# FAULT_TRANSIENT_NETWORK / FAULT_FATAL are imported above from
# ``atlas.models.retry_ledger``; that module is their single definition.

DEFAULT_TRANSIENT_NETWORK_MAX_RETRIES = 10
DEFAULT_RATE_LIMIT_FALLBACK_WAIT_S = 30.0


@dataclass(frozen=True, slots=True)
class FaultProfile:
    """Routing action implied by one provider failure."""

    fault: str
    retryable: bool
    fail_fast: bool = False


def classify_fault(
    category: str,
    *,
    status: int | None = None,
    retryable: bool = False,
    retry_after_s: float | None = None,
) -> FaultProfile:
    """Map Atlas' provider error categories onto the four routing fault classes.

    ``rate_limit`` honours a provider ``Retry-After`` or falls over to the next
    candidate; ``context_overflow`` gets one compaction-and-retry; ``auth_error``
    fails immediately (no blind retries); transient transport failures retry
    with bounded backoff. Everything else is fatal for retry purposes.

    The classification itself lives in :mod:`atlas.models.retry_ledger` so the
    durable ledger, the auxiliary path and this kernel path can never disagree.
    """
    del retry_after_s  # callers read the delay from ModelCallError directly
    reason = classify_retry_reason(category, status=status, retryable=retryable)
    fault = fault_for_reason(reason)
    return FaultProfile(fault, is_retryable_reason(reason) or bool(retryable),
                        fault == FAULT_AUTH)


def _transient_retry_limit() -> int:
    try:
        value = int(os.environ.get(
            "ATLAS_TRANSIENT_NETWORK_MAX_RETRIES", DEFAULT_TRANSIENT_NETWORK_MAX_RETRIES,
        ))
    except (TypeError, ValueError):
        return DEFAULT_TRANSIENT_NETWORK_MAX_RETRIES
    return min(100, max(0, value))


def _rate_limit_fallback_wait_s() -> float:
    try:
        value = float(os.environ.get(
            "ATLAS_RATE_LIMIT_FALLBACK_WAIT_S", DEFAULT_RATE_LIMIT_FALLBACK_WAIT_S,
        ))
    except (TypeError, ValueError):
        return DEFAULT_RATE_LIMIT_FALLBACK_WAIT_S
    return value if math.isfinite(value) and value >= 0 else DEFAULT_RATE_LIMIT_FALLBACK_WAIT_S


async def _invoke_overflow_recovery(agent: Any) -> Any:
    """Run the agent-owned compaction hook once for a context-overflow retry."""
    recovery = getattr(agent, "compact_for_context_overflow", None)
    if not callable(recovery):
        return None
    result = recovery()
    if asyncio.iscoroutine(result):
        result = await result
    return result


def _task_retry_budget() -> tuple[int, float]:
    """Bound retries across every fallback candidate in one model task."""
    def read(name: str, default: float, minimum: float, maximum: float) -> float:
        try:
            value = float(os.environ.get(name, default))
            if math.isfinite(value):
                return min(maximum, max(minimum, value))
        except (TypeError, ValueError, OverflowError):
            pass
        return default

    attempts = int(read("ATLAS_MODEL_RETRY_BUDGET_ATTEMPTS", 20, 0, 100))
    wait_seconds = read("ATLAS_MODEL_RETRY_BUDGET_SECONDS", 300, 0, 3600)
    return attempts, wait_seconds


def _overloaded_backoff(retry_index: int, base_delay_s: float) -> float:
    """Claude Code's 500 ms exponential 529 backoff with 32 s cap and positive jitter."""
    from atlas.agent.retry_utils import jittered_backoff

    return jittered_backoff(retry_index + 1, base_delay=base_delay_s, max_delay=32.0)


async def _publish(
    callback: Callable[[dict[str, Any]], Awaitable[None] | None] | None,
    event: dict[str, Any],
) -> None:
    if callback is None:
        return
    await _invoke_consumer_callback(callback, event)


async def _invoke_consumer_callback(callback: Callable[..., Any], *args: Any) -> None:
    try:
        published = callback(*args)
        if asyncio.iscoroutine(published):
            await published
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise ModelCallError(
            "Model stream consumer callback failed",
            category="consumer_callback",
            retryable=False,
        ) from exc


def _choice_auxiliary_delta(chunk: Any) -> tuple[str, str]:
    choices = _get(chunk, "choices") or []
    if not choices:
        return "", ""
    delta = _get(choices[0], "delta") or _get(choices[0], "message") or {}
    reasoning = _get(delta, "reasoning_content") or _get(delta, "reasoning") or ""
    if isinstance(reasoning, (list, tuple)):
        pieces = []
        for item in reasoning:
            item_type = str(_get(item, "type") or "").lower()
            if item_type in {"reasoning.text", "text", "summary_text"}:
                value = _get(item, "text") or _get(item, "content") or ""
                if isinstance(value, str):
                    pieces.append(value)
        reasoning = "".join(pieces)
    if not isinstance(reasoning, str):
        reasoning = ""
    refusal = _get(delta, "refusal") or ""
    return reasoning, refusal if isinstance(refusal, str) else ""


def _env_seconds(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) and value > 0 else default


def _stream_limits() -> tuple[float, float]:
    """(first chunk, idle between chunks) seconds before a silent stream is abandoned and retried.

    The first limit covers prefill of a long uncached prompt; the idle limit catches a
    relay that stops sending mid-response (seen: 297s of silence, then a TLS error).
    """
    return (_env_seconds("ATLAS_MODEL_FIRST_CHUNK_TIMEOUT", 180.0),
            _env_seconds("ATLAS_MODEL_STREAM_IDLE_TIMEOUT", 90.0))


def _discard_task(task: "asyncio.Task[Any]") -> None:
    """Let an abandoned stream read finish in its thread without an unretrieved-exception warning."""
    task.add_done_callback(lambda done: done.cancelled() or done.exception())


# Streams abandoned on a stall are closed from a background task: the read that
# timed out is still blocked in a worker thread holding the HTTP socket, so a
# fire-and-forget close is what actually releases it. Strong references keep the
# close task alive until it finishes.
_BACKGROUND_CLOSE_TASKS: set["asyncio.Task[Any]"] = set()

#: Close entry points in preference order: aborting a live response is the
#: fastest way to unblock a read; ``aclose`` covers async transports and
#: ``close`` the blocking iterators Atlas normally uses.
_STREAM_CLOSE_METHODS = ("abort", "aclose", "close")


def _stream_close_callable(stream: Any) -> Callable[[], Any] | None:
    for name in _STREAM_CLOSE_METHODS:
        close = getattr(stream, name, None)
        if callable(close):
            return close
    return None


async def _invoke_stream_close(close: Callable[[], Any]) -> None:
    """Run one close entry point whether it is sync, threaded or awaitable."""
    if inspect.iscoroutinefunction(close):
        await close()
        return
    result = await asyncio.to_thread(close)
    if inspect.isawaitable(result):
        await result


async def _close_stream_async(stream: Any) -> bool:
    """Close/abort *stream* on the event loop; ``True`` when a closer existed.

    A stalled or cancelled model stream must release its HTTP response and
    socket. Dropping the reference is not enough: the read is blocked in a
    worker thread and the connection slot stays held for the process lifetime.
    """
    close = _stream_close_callable(stream)
    if close is None:
        return False
    try:
        await _invoke_stream_close(close)
        return True
    except Exception:  # noqa: BLE001 - closing must never mask the stream failure
        logging.getLogger(__name__).debug("model stream close failed", exc_info=True)
        return False


def _close_stream_in_background(stream: Any) -> None:
    """Ask the transport to abort/close *stream* without blocking the event loop."""
    if _stream_close_callable(stream) is None:
        return

    async def _close() -> None:
        await _close_stream_async(stream)

    try:
        task = asyncio.get_running_loop().create_task(_close())
    except RuntimeError:
        return
    _BACKGROUND_CLOSE_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_CLOSE_TASKS.discard)


def _stream_next(stream: Any) -> tuple[bool, Any]:
    try:
        return True, next(stream)
    except StopIteration:
        return False, None


def _choice_delta(chunk: Any) -> tuple[Any, Any, Any]:
    choices = _get(chunk, "choices") or []
    if not choices:
        return None, None, _get(chunk, "usage")
    choice = choices[0]
    delta = _get(choice, "delta") or _get(choice, "message") or {}
    return _get(delta, "content"), _get(delta, "tool_calls"), _get(chunk, "usage")


def _usage_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        try:
            result = dump(exclude_none=True)
            if isinstance(result, dict):
                return result
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
            pass
    fields = (
        "prompt_tokens", "completion_tokens", "input_tokens", "output_tokens",
        "total_tokens", "prompt_tokens_details", "completion_tokens_details",
        "input_tokens_details", "output_tokens_details", "cache_read_input_tokens",
        "cache_creation_input_tokens",
    )
    result = {}
    for key in fields:
        try:
            item = getattr(value, key, None)
        except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
            continue
        if item is not None:
            result[key] = item.model_dump(exclude_none=True) if callable(
                getattr(item, "model_dump", None)
            ) else item
    return result


def _merge_delta(previous: str, piece: str) -> str:
    if not piece:
        return previous
    return _overlap_merge(previous, piece)


def _repair_arguments(raw: str) -> dict[str, Any] | None:
    """Best-effort repair of a broken JSON object; None when it cannot be trusted.

    Only closed objects are repaired (bad escapes, trailing commas, quote styles). An
    object that never closes was cut off, and "repairing" it would silently run the
    call with truncated content, e.g. write half a file.
    """
    if not raw.rstrip().endswith("}"):
        return None
    try:
        import json_repair
    except ImportError:
        return None
    try:
        repaired = json_repair.loads(raw)
    except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
        return None
    return repaired if isinstance(repaired, dict) and repaired else None


def _endpoint(base_url: Any) -> str:
    """host:port of a provider URL (no path, query or credentials)."""
    try:
        parts = urlsplit(str(base_url or ""))
        host = parts.hostname or ""
        return f"{host}:{parts.port}" if parts.port else host
    except ValueError:
        return ""


def _arg_diagnostics(raw: str, exc: Exception, finish_reason: str | None,
                     endpoint: str) -> dict[str, Any]:
    """Structure-only facts about broken arguments, for finding the cause in run logs.

    Never includes argument text: only sizes, the json module's fixed error wording,
    the class of the final character, the finish reason and the endpoint host:port.
    """
    stripped = raw.rstrip()
    last = stripped[-1:] if stripped else ""
    tail = ("close_brace" if last == "}" else "quote" if last == '"' else
            "backslash" if last == "\\" else "comma" if last == "," else
            "empty" if not last else "other")
    return {
        "length": len(raw),
        "error_kind": str(getattr(exc, "msg", type(exc).__name__))[:60],
        "error_pos": getattr(exc, "pos", None),
        "tail": tail,
        "finish_reason": finish_reason or "",
        "endpoint": endpoint,
    }


def _tool_calls(values: dict[int, _ToolDelta], *, truncated: bool = False,
                finish_reason: str | None = None, endpoint: str = "") -> list[dict[str, Any]]:
    """Parse streamed tool calls without discarding the whole response for one bad call.

    Broken arguments are repaired when possible (``args_repaired``). A call that cannot
    be repaired, or whose arguments were cut off by the output limit, comes back with
    ``arg_error`` so the kernel answers it with a tool error and the model resends just
    that call. Both carry ``arg_diag`` (structure only) for the run log.
    """
    result: list[dict[str, Any]] = []
    ordered = [index for index in sorted(values) if values[index].name]
    for position, index in enumerate(ordered):
        item = values[index]
        call: dict[str, Any] = {"id": item.call_id or f"call-{uuid.uuid4().hex}",
                                "name": item.name, "args": {}}
        raw = item.arguments or "{}"
        cut_off = truncated and position == len(ordered) - 1
        try:
            arguments = json.loads(raw)
        except (TypeError, ValueError) as exc:
            call["arg_diag"] = _arg_diagnostics(raw, exc, finish_reason, endpoint)
            arguments = None if cut_off else _repair_arguments(raw)
            if arguments is None:
                call["arg_error"] = (
                    f"The arguments for {item.name} were cut off by the output length limit "
                    f"after {len(raw)} characters, so the call was not run. Resend it with "
                    "smaller content: split a large file into several edits or appends."
                    if cut_off else
                    f"The arguments for {item.name} were not valid JSON ({exc}), so the call "
                    "was not run. Resend this call with valid JSON arguments; if the content "
                    "is large, split it into several smaller calls."
                )
                result.append(call)
                continue
            call["args_repaired"] = True
        if not isinstance(arguments, dict):
            call["arg_error"] = (
                f"The arguments for {item.name} must be a JSON object, so the call was not run. "
                "Resend it with an object of named arguments."
            )
        else:
            call["args"] = arguments
        result.append(call)
    return result


def _wire_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep SessionDB identity/compaction metadata out of provider request messages."""
    allowed = {
        "role", "content", "tool_calls", "tool_call_id", "name", "refusal",
        "reasoning", "reasoning_content", "reasoning_details",
    }
    result = []
    for message in messages:
        wire = {key: value for key, value in message.items() if key in allowed}
        if wire.get("role") == "tool" and not wire.get("name") and message.get("tool_name"):
            wire["name"] = message["tool_name"]
        result.append(wire)
    return result


def _project_messages_for_modalities(
    messages: list[dict[str, Any]], capabilities: Any, *, api_mode: str = "",
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Replace media blocks a route cannot accept with visible text placeholders.

    The projection is applied per candidate route so a fallback model never
    receives attachments that only the primary model supports. A route without
    declared modalities keeps the message unchanged (fail-open). Tool-role
    messages additionally pass through the tool-result media policy: video/PDF
    become text for chat-completions wires and paired image refs get a text
    citation even when the image itself is sent natively.
    """
    from atlas.models.modalities import project_content_for_modalities
    from atlas.models.tool_result_media_projection import project_tool_result_messages

    projected: list[dict[str, Any]] = []
    omitted: dict[str, int] = {}
    for message in messages:
        candidates = [message]
        if isinstance(message, dict) and str(message.get("role") or "") == "tool":
            candidates = project_tool_result_messages(
                message, capabilities=capabilities, api_mode=api_mode,
            )
        for candidate in candidates:
            content = candidate.get("content") if isinstance(candidate, dict) else None
            if not isinstance(content, list):
                projected.append(candidate)
                continue
            projection = project_content_for_modalities(content, capabilities)
            if not projection.changed:
                projected.append(candidate)
                continue
            projected.append({**candidate, "content": projection.blocks})
            for kind, count in projection.summary().items():
                omitted[kind] = omitted.get(kind, 0) + count
    return projected, omitted


def _option_map_patch_for_route(
    agent: Any,
    route: Any,
    *,
    reasoning_level: str | None,
    max_output_tokens: int | None,
) -> dict[str, Any]:
    """Evaluate declared model-config option maps for one route.

    The patch is applied to the final provider request body by the router. This
    keeps Atlas' provider-profile code as the default and lets per-model rules
    override reasoning/max-output shaping without a new hard-coded family.
    """
    model_mgr = getattr(agent, "_model_mgr", None)
    model_id = str(getattr(route, "model_id", "") or "")
    resolver = getattr(model_mgr, "model_option_map_patches", None)
    if not model_id or not callable(resolver):
        return {}
    try:
        result = resolver(
            model_id,
            reasoning_level=reasoning_level,
            max_output_tokens=max_output_tokens,
        )
    except Exception:  # noqa: BLE001 - optional shaping must not break a request
        logging.getLogger(__name__).debug("model_call.option_map_failed", exc_info=True)
        return {}
    body = result.get("body") if isinstance(result, dict) else None
    if not isinstance(body, dict) or not body:
        return {}
    # A first-party Anthropic route owns its thinking contract (manual budget
    # matrix or adaptive + output_config). A declarative legacy budget map must
    # not override the family-aware wire shaping.
    if str(getattr(route, "api_mode", "")) == "anthropic_messages":
        provider = str(getattr(route, "provider", "") or "").lower()
        try:
            from atlas.models.anthropic_wire import thinking_policy

            policy = thinking_policy(
                getattr(route, "wire_model", "") or getattr(route, "model", ""),
                provider,
            )
        except Exception:  # noqa: BLE001 - policy is optional
            policy = None
        first_party = provider in {"anthropic", "claude"} or (
            policy is not None and policy.mode == "adaptive"
        )
        if first_party:
            body = {key: value for key, value in body.items()
                    if key not in {"thinking", "output_config"}}
    return body


def _structured_output_for_route(
    route: Any,
    schema: dict[str, Any] | None,
    *,
    mode: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Structured-output kwargs for one route; empty when its wire has no channel."""
    if schema is None and str(mode or "auto").strip().lower() == "auto":
        return {}, []
    api_mode = str(getattr(route, "api_mode", "") or "")
    if api_mode not in {"openai", "chat_completions", "codex_responses", "gemini_native"}:
        if api_mode == "anthropic_messages" and schema is not None:
            return {}, [{
                "code": "structured-output-wire-unsupported",
                "message": "Anthropic Messages 路由没有 response_format 通道；已忽略结构化输出要求。",
                "severity": "warning",
            }]
        return {}, []
    from atlas.models.structured_output import resolve_structured_output

    decision = resolve_structured_output(
        getattr(route, "capabilities", {}) or {},
        schema,
        mode=mode,
    )
    return decision.kwargs, decision.issues


def _trace_tool_names(tools: Any) -> list[str]:
    """Flat tool names for the optional model-IO record."""
    names: list[str] = []
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        function = tool.get("function") if isinstance(tool.get("function"), dict) else {}
        name = function.get("name") or tool.get("name")
        if name:
            names.append(str(name))
    return names


def _trace_response_payload(
    *, finish_reason: str | None, text: str, reasoning: str, refusal: str,
    tool_deltas: dict[int, "_ToolDelta"], usage: dict[str, Any] | None,
) -> dict[str, Any]:
    """Normalized success/partial payload handed to ``observability.model_io``."""
    return {
        "finish_reason": finish_reason,
        "text": text,
        "reasoning_text": reasoning,
        "refusal": refusal,
        "tool_calls": [
            {"id": call.call_id, "name": call.name, "arguments": call.arguments}
            for _, call in sorted(tool_deltas.items()) if call.name
        ],
        "usage": usage or {},
    }


async def complete_stream(
    agent: Any,
    model_id: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    *,
    reasoning_effort: str | None = None,
    max_output_tokens: int | None = None,
    response_json_schema: dict[str, Any] | None = None,
    response_schema: dict[str, Any] | None = None,
    structured_output_mode: str = "auto",
    sdk_betas: Any = None,
    cancel_event: asyncio.Event | None = None,
    max_retries: int | None = None,
    fallback_models: list[str] | None = None,
    on_text: Callable[[str], Awaitable[None] | None] | None = None,
    on_attempt: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    on_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    unbounded_connection_retries: bool = True,
    run_id: str = "",
    retry_watchdog: bool | None = None,
    retry_watchdog_max_wait_s: float | None = None,
    overloaded_retry_base_delay_s: float | None = None,
    retry_source: str | None = None,
    usage_budget: Any = None,
    bypass_prompt_cache: bool = False,
    cache_bypass_nonce: str | None = None,
    stream_event_sink: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
    stream_event_high_water: int = DEFAULT_STREAM_EVENT_HIGH_WATER,
) -> ModelCallResult:
    """Stream one model response through Atlas ModelRouter and HTTPX transport.

    ``stream_event_sink`` turns on the ordered model-stream journal: every
    lifecycle/delta event published on ``on_event`` is also appended through a
    bounded :class:`ModelStreamEventQueue` before the call returns.  The sink is
    the persistence boundary (for example ``append_session_event`` offloaded to
    a thread); the queue applies high-water backpressure to the provider read
    loop so a slow journal can never grow memory without bound.  Omitting the
    sink keeps the previous zero-overhead behaviour.

    ``response_json_schema`` (alias ``response_schema``) enables main-turn
    structured output: the decision is gated on the resolved route's
    ``supports_json_schema_output`` fact and becomes a ``response_format`` (or
    provider-native equivalent) request field. ``structured_output_mode`` is
    ``auto``/``json_schema``/``json_object``/``none``.
    """
    from atlas.models.credential_pool.cooldown import is_cooling, record_failure, record_success

    router = agent._model_router
    if response_json_schema is None:
        inherited_schema = getattr(agent, "response_json_schema", None)
        if isinstance(inherited_schema, dict):
            response_json_schema = inherited_schema
    if str(structured_output_mode or "auto") == "auto":
        structured_output_mode = str(
            getattr(agent, "structured_output_mode", None) or "auto"
        )
    retry_source = str(retry_source or getattr(agent, "source", "foreground")).lower()
    from atlas.config import load_user_settings
    fast_requested = load_user_settings().get("fast_mode") is True
    foreground_retry_sources = {"foreground", "cli", "desktop", "web", "telegram", "discord", "slack"}
    unattended_retry = retry_source not in foreground_retry_sources
    candidates = [model_id, *(fallback_models or [])]
    candidates = list(dict.fromkeys(str(item) for item in candidates if item))
    max_retries, retry_watchdog, retry_watchdog_max_wait_s, overloaded_retry_base_delay_s = (
        _retry_environment(
            max_retries, retry_watchdog, retry_watchdog_max_wait_s,
            overloaded_retry_base_delay_s,
        )
    )
    try:
        request_messages = normalize_tool_results(messages)
    except ValueError as exc:
        raise ModelCallError(str(exc), category="invalid_history", retryable=False) from exc
    if bypass_prompt_cache:
        # DeepSeek and some relays cache by exact prefix and ignore cache-control
        # fields. A per-run system prefix makes the prior turn's prefix impossible
        # to reuse while staying byte-stable across retries/fallbacks in this run.
        nonce = str(cache_bypass_nonce or uuid.uuid4().hex)
        request_messages.insert(0, {
            "role": "system",
            "content": f"[Atlas prompt-cache diagnostic nonce: {nonce}]",
        })
    content_filter_guidance_added = False
    last_error: ModelCallError | None = None
    total_attempts = 0
    overall_started = time.monotonic()
    last_usage: dict[str, Any] = {}
    retry_budget_attempts, retry_budget_wait_s = _task_retry_budget()
    task_retry_count = 0
    task_retry_wait_s = 0.0
    fast_downgrade_notified = False
    # One durable ledger and one token meter per model call. Every attempt,
    # retry decision, fallback and stream→non-stream degradation is recorded
    # here; nothing else in the process schedules or meters a conversation call.
    call_id = f"{run_id or 'call'}:{uuid.uuid4().hex[:12]}"
    ledger = RetryLedger(call_id=call_id, purpose="conversation", model=str(model_id))
    meter = TokenMeter(purpose="conversation")
    stream_fallback_seen = 0

    def _publish_retry_state() -> None:
        snapshot = ledger.snapshot()
        snapshot["tokens"] = meter.totals()
        record_retry_state(call_id, snapshot)

    stream_queue = (
        ModelStreamEventQueue(
            stream_event_sink,
            high_water=stream_event_high_water,
            name=call_id,
        )
        if stream_event_sink is not None else None
    )
    stream_recovery = StreamRecoveryController()

    async def _publish_event(event: dict[str, Any]) -> None:
        """Journal first, then publish to the kernel callback in the same order."""
        if stream_queue is not None:
            await stream_queue.put(event)
        await _publish(on_event, event)

    # A 401/402 is a credential verdict for THIS provider endpoint, not for every
    # configured candidate. Remember which one failed so the outer loop can still
    # reach a fallback hosted elsewhere while never retrying the same endpoint.
    auth_failed_provider: str | None = None

    def _route_identity(value: Any) -> str:
        return (
            f"{getattr(value, 'provider', '') or ''}\0"
            f"{urlsplit(str(getattr(value, 'base_url', '') or '')).hostname or ''}"
        )

    def _admission_key(value: Any) -> str:
        return admission_key(
            getattr(value, "provider", "default"), getattr(value, "base_url", ""),
        )

    def _admission_limit(value: Any) -> int:
        from atlas.config import get_config

        configured = get_config().get("models.provider_concurrency", {}) or {}
        provider = str(getattr(value, "provider", "default") or "default").lower()
        return get_request_admission().limit_for(
            _admission_key(value),
            configured.get(provider, 8) if isinstance(configured, dict) else 8,
        )

    def _stream_retry_sink(record: dict[str, Any]) -> None:
        """Record a stream-layer retry/degradation in the one durable ledger."""
        nonlocal stream_fallback_seen
        event = str(record.get("event") or "")
        if event == "degradation":
            stream_fallback_seen += 1
            ledger.record(
                kind="stream_fallback",
                model=str(record.get("model") or candidate),
                endpoint=str(record.get("endpoint") or ""),
                base_url=str(record.get("base_url") or ""),
                reason=str(record.get("reason") or "transport"),
                fault=FAULT_TRANSIENT_NETWORK,
                retryable=True,
                will_retry=True,
                retry=int(record.get("attempts") or 0),
                error=str(record.get("error") or ""),
                denied_reason="stream_degraded_to_non_stream",
            )
            return
        if event == "retry_scheduled":
            ledger.record(
                kind="retry",
                model=str(record.get("model") or candidate),
                endpoint=str(record.get("endpoint") or ""),
                base_url=str(record.get("base_url") or ""),
                reason=str(record.get("reason") or REASON_TRANSPORT),
                fault=FAULT_TRANSIENT_NETWORK,
                retryable=True,
                will_retry=True,
                retry=int(record.get("attempt") or 0),
                delay_s=float(record.get("delay_s") or 0.0),
                error=str(record.get("error") or ""),
                denied_reason="stream_transport_retry",
            )
            # The stream layer notifies before it sleeps; persist the parked
            # decision here so the retry is durable during the wait.
            _publish_retry_state()

    for candidate_index, candidate in enumerate(candidates):
        if last_error is not None and last_error.category == "consumer_callback":
            break
        if candidate_index and is_cooling(candidate):
            continue
        if candidate_index and last_error is not None and on_attempt is not None:
            await _invoke_consumer_callback(on_attempt, {
                "ok": False, "fallback": True,
                "from_model": candidates[candidate_index - 1],
                "model": candidate,
                "category": last_error.category,
                "status": last_error.status,
                "detail": str(last_error),
            })
        if candidate_index and last_error is not None:
            # A fallback is a new transport, not a retry of the same stream.
            # Publish the same safe resume anchor a stream recovery would use
            # so the client can drop unreferenced partial state and the journal
            # records why the primary was abandoned.
            anchor = select_recovery_anchor(request_messages)
            await _publish_event({
                "type": "ModelFallbackStarted",
                "attempt": total_attempts + 1,
                "from_model": candidates[candidate_index - 1],
                "model": candidate,
                "reason": last_error.category or "stream_error",
                "error": str(last_error),
                "anchor": anchor.as_dict() if anchor is not None else None,
                "tailDiscarded": True,
                "policy": "partial_output_never_enters_assistant_history",
            })
        try:
            route = await router.resolve(candidate, "conversation")
        except Exception as exc:
            last_error = ModelCallError(str(exc), category="route", retryable=False)
            if candidate_index + 1 < len(candidates):
                continue
            raise last_error from exc
        # Tool calls made after this response need the effective route of the model
        # request that produced them (not merely the model id), so route-aware web
        # search can classify official DeepSeek routes without guessing from a name.
        try:
            agent._last_model_route = {
                "provider": str(route.provider or ""),
                "model": str(route.model_id or candidate),
                "base_url": str(route.base_url or ""),
                "api_mode": str(getattr(route, "api_mode", "") or ""),
            }
        except (AttributeError, TypeError):  # a foreign/frozen agent object must not break model calls
            logging.getLogger(__name__).debug("model.route_attr_unavailable")
        wire_model = route.wire_model or route.model
        route_capabilities = getattr(route, "capabilities", {})
        service_tiers = route_capabilities.get("service_tiers", []) if isinstance(route_capabilities, dict) else []
        fast_tier_supported = isinstance(service_tiers, list) and "priority" in service_tiers
        if (auth_failed_provider is not None
                and _route_identity(route) == auth_failed_provider):
            # This endpoint already rejected the credentials: do not spend
            # another request on it; keep walking to a different provider.
            continue
        if fast_requested and not fast_tier_supported and not fast_downgrade_notified:
            fast_downgrade_notified = True
            await _publish_event({
                "type": "service_tier_downgraded", "model": route.model_id or candidate,
                "requested": "priority", "used": "default",
            })
        structured_schema = response_json_schema if response_json_schema is not None else response_schema
        structured_kwargs, structured_issues = _structured_output_for_route(
            route, structured_schema, mode=structured_output_mode,
        )
        if structured_issues:
            await _publish_event({
                "type": "structured_output_issue",
                "model": route.model_id or candidate,
                "issues": structured_issues,
            })
        option_map_patch = _option_map_patch_for_route(
            agent, route,
            reasoning_level=reasoning_effort,
            max_output_tokens=max_output_tokens,
        )
        media_projection_notified = False
        if getattr(route, "missing_credential", False) and not route.key:
            last_error = ModelCallError(
                "Model route has no credential and no anonymous endpoint; the request was not sent",
                category="authentication", retryable=False,
            )
            last_error.fault = FAULT_AUTH
            auth_failed_provider = _route_identity(route)
            if candidate_index + 1 < len(candidates):
                continue
            raise last_error
        retry_index = 0
        connection_retry_count = 0
        connection_retry_delay = 5.0
        overloaded_retry_count = 0
        auth_rotation_count = 0
        persistent_retry_delay = 0.5
        watchdog_capacity_wait_s = 0.0
        overflow_retry_used = False
        network_retry_count = 0
        transient_retry_limit = _transient_retry_limit()
        # The request kwargs are rebuilt on every while-loop iteration, so a
        # flag popped inside the loop was re-added by the next attempt and the
        # downgrade never reached the provider. This lives outside the loop.
        stream_options_enabled = True

        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise asyncio.CancelledError
            total_attempts += 1
            request_id = uuid.uuid4().hex
            attempt_messages, media_omitted = _project_messages_for_modalities(
                request_messages, route_capabilities,
                api_mode=str(getattr(route, "api_mode", "") or ""),
            )
            if media_omitted and not media_projection_notified:
                media_projection_notified = True
                await _publish_event({
                    "type": "media_projected",
                    "model": route.model_id or candidate,
                    "omitted": media_omitted,
                })
            estimated = _budget_input_estimate(
                attempt_messages, route=route, wire_model=wire_model,
            )
            attempt_image_tokens = _image_token_estimate(attempt_messages, route)
            if usage_budget is not None and not usage_budget.reserve(
                request_id, estimated, purpose="conversation",
                model=route.model_id or candidate, wire_model=wire_model,
            ):
                raise ModelCallError(
                    "本次任务的 Token 或费用预算已达上限；下一次模型请求未发送。调整运行上限后可以继续。",
                    category="budget",
                )
            await _publish_event({
                "type": "attempt_started", "attempt": total_attempts,
                "attempt_id": request_id,
                "model": route.model_id or candidate, "provider": route.provider,
            })
            stream = None
            admission_ticket = None
            admission_route_key = _admission_key(route)
            attempt_text = ""
            attempt_reasoning = ""
            attempt_refusal = ""
            # Keep overlap handling within this transport attempt. A partial
            # answer from a failed stream is audit-only and must never prefix
            # the next retry/fallback result.
            combined_text = ""
            combined_reasoning = ""
            combined_refusal = ""
            attempt_tools: dict[int, _ToolDelta] = {}
            attempt_usage: dict[str, Any] = {}
            attempt_reasoning_details: list[dict[str, Any]] = []
            # Provider-executed builtin tools are server-side rounds: they are
            # observed per attempt and settled to ``interrupted`` when this
            # attempt is cancelled or fails before reporting a result.
            attempt_rounds = ProviderToolRoundTracker(
                provider=str(route.provider or ""),
                attempt_id=request_id,
                id_namespace=f"{request_id}:",
            )

            async def _publish_round_transition(
                transition: Any, *, attempt_number: int, attempt_id: str,
            ) -> None:
                await _publish_event({
                    "type": "provider_tool_round",
                    "attempt": attempt_number,
                    "attempt_id": attempt_id,
                    "phase": transition.status,
                    "previous_status": transition.previous_status,
                    "round": transition.round.as_part(),
                    "ui_event": transition.round.as_timeline_event(),
                })

            async def _settle_open_rounds(reason: str) -> None:
                for transition in attempt_rounds.settle_interrupted(reason):
                    try:
                        await _publish_round_transition(
                            transition, attempt_number=total_attempts,
                            attempt_id=request_id,
                        )
                    except Exception:  # noqa: BLE001 - never mask the real failure
                        logging.getLogger(__name__).debug(
                            "provider_tool_round_settlement_publish_failed",
                            exc_info=True,
                        )

            finish_reason: str | None = None
            attempt_started = time.monotonic()
            trace_started_at = datetime.now(timezone.utc).isoformat()
            first_token_ms: int | None = None
            got_chunk = False
            first_chunk_limit, idle_limit = _stream_limits()
            # Snapshots for the optional model-IO diagnostic record. They stay
            # empty until the provider-visible messages are constructed, so an
            # early transport failure can still record whatever was known.
            trace_messages: list[dict[str, Any]] = []
            trace_tool_names: list[str] = []
            try:
                wire_messages = _wire_messages(attempt_messages)
                wire_tools = _stable_tool_definitions(tools)
                trace_messages = wire_messages
                trace_tool_names = _trace_tool_names(wire_tools)
                if route.api_mode == "anthropic_messages" and not bypass_prompt_cache:
                    from atlas.agent.prompt_cache_boundary import find_stable_prefix
                    from atlas.agent.prompt_caching import build_prompt_cache_plan

                    system_content = next((
                        item.get("content") for item in wire_messages
                        if item.get("role") == "system" and isinstance(item.get("content"), str)
                    ), None)
                    cache_plan = build_prompt_cache_plan(
                        wire_messages, wire_tools, native_anthropic=True,
                        static_system_prefix=find_stable_prefix(system_content) if system_content else None,
                        direct_native_tool_cache=True,
                    )
                    wire_messages, wire_tools = cache_plan.messages, cache_plan.tools
                kwargs: dict[str, Any] = {
                    "tools": wire_tools or None, "stream": True,
                }
                if stream_options_enabled:
                    kwargs["stream_options"] = {"include_usage": True}
                if sdk_betas is not None:
                    kwargs["sdk_betas"] = sdk_betas
                if max_output_tokens:
                    kwargs["max_tokens"] = max_output_tokens
                if reasoning_effort:
                    kwargs["reasoning_config"] = {"effort": reasoning_effort}
                if structured_kwargs:
                    kwargs.update(structured_kwargs)
                if option_map_patch:
                    kwargs["_atlas_option_map_patch"] = option_map_patch
                if fast_requested and fast_tier_supported:
                    kwargs["service_tier"] = "priority"
                try:
                    from atlas.diagnostic_store import record_model_request
                    parts = urlsplit(str(route.base_url or ""))
                    record_model_request(
                        request_id=request_id,
                        run_id=str(run_id or getattr(agent, "run_id", "") or ""),
                        model=route.model_id or candidate, provider=route.provider,
                        endpoint=f"{parts.scheme}://{parts.hostname or ''}{':' + str(parts.port) if parts.port else ''}",
                        params={"api_mode": route.api_mode, "message_count": len(wire_messages),
                                "tool_count": len(wire_tools), "stream": True,
                                "max_tokens": kwargs.get("max_tokens"),
                                "reasoning_effort": reasoning_effort or None,
                                "service_tier": kwargs.get("service_tier"),
                                "estimated_input_tokens": estimated},
                        started_at=trace_started_at,
                    )
                except Exception:
                    logging.getLogger(__name__).debug("model request trace write failed", exc_info=True)
                # ZCode's request admission: every attempt (including a retry)
                # acquires one provider slot before the transport is opened and
                # releases it when the attempt ends. Queue waits are reported as
                # their own events so a slow provider is visible instead of
                # looking like a stalled stream.
                admission = get_request_admission()

                async def _queued(payload: dict[str, Any]) -> None:
                    await _publish_event({
                        "type": "model_request_queued",
                        "attempt": total_attempts,
                        "attempt_id": request_id,
                        **payload,
                    })

                async def _admitted(payload: dict[str, Any]) -> None:
                    await _publish_event({
                        "type": "model_request_admitted",
                        "attempt": total_attempts,
                        "attempt_id": request_id,
                        **payload,
                    })

                acquire_task = asyncio.create_task(admission.acquire(
                    admission_route_key,
                    limit=_admission_limit(route),
                    on_queued=_queued,
                    on_admitted=_admitted,
                ))
                if not await wait_task_or_cancel(acquire_task, cancel_event):
                    raise asyncio.CancelledError
                admission_ticket = acquire_task.result()
                stream = await asyncio.to_thread(
                    router.stream, route, wire_messages,
                    _atlas_allow_transport_retries=usage_budget is None,
                    _atlas_retry_sink=_stream_retry_sink,
                    _atlas_retry_model=route.model_id or candidate,
                    **kwargs,
                )
                if hasattr(stream, "choices"):
                    chunks = iter((stream,))
                else:
                    chunks = iter(stream)
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise asyncio.CancelledError
                    next_task = asyncio.create_task(asyncio.to_thread(_stream_next, chunks))
                    waiters: set[asyncio.Task[Any]] = {next_task}
                    cancel_task = None
                    if cancel_event is not None:
                        cancel_task = asyncio.create_task(cancel_event.wait())
                        waiters.add(cancel_task)
                    limit = idle_limit if got_chunk else first_chunk_limit
                    done, _ = await asyncio.wait(
                        waiters, timeout=limit, return_when=asyncio.FIRST_COMPLETED,
                    )
                    if cancel_task is not None and cancel_task in done and cancel_event.is_set():
                        await _close_stream_async(stream)
                        stream = None
                        next_task.cancel()
                        await asyncio.gather(next_task, return_exceptions=True)
                        raise asyncio.CancelledError
                    if cancel_task is not None:
                        cancel_task.cancel()
                        await asyncio.gather(cancel_task, return_exceptions=True)
                    if next_task not in done:
                        # The read is blocked in a worker thread; leave it to the socket's own
                        # backstop timeout and retry now instead of waiting on a dead stream.
                        # The stream itself must still be closed/aborted in the background: the
                        # old code only dropped the reference, leaking the HTTP socket and its
                        # connection slot for the life of the process.
                        _discard_task(next_task)
                        _close_stream_in_background(stream)
                        stream = None
                        raise ModelCallError(
                            f"Model stream stalled: no data for {int(limit)}s "
                            f"({'before the first chunk' if not got_chunk else 'mid-response'})",
                            category="timeout", retryable=True,
                        )
                    has_chunk, chunk = next_task.result()
                    got_chunk = True
                    if not has_chunk:
                        break
                    choices = _get(chunk, "choices") or []
                    if choices:
                        terminal_reason = _get(choices[0], "finish_reason")
                        if terminal_reason is not None:
                            finish_reason = str(terminal_reason).lower()
                    text_delta, tool_deltas, usage = _choice_delta(chunk)
                    choices = _get(chunk, "choices") or []
                    delta_payload = (_get(choices[0], "delta") or _get(choices[0], "message") or {}) if choices else {}
                    details = _get(delta_payload, "reasoning_details")
                    if isinstance(details, list):
                        attempt_reasoning_details = [item for item in details if isinstance(item, dict)]
                    reasoning_delta, refusal_delta = _choice_auxiliary_delta(chunk)
                    if first_token_ms is None and (text_delta or reasoning_delta or tool_deltas):
                        first_token_ms = int((time.monotonic() - attempt_started) * 1000)
                    if usage is not None:
                        attempt_usage = _usage_dict(usage)
                    # Provider-executed builtin tools arrive as explicit
                    # server_tool_use / web_search_call markers on the chunk.
                    # Ordinary client tool calls are never classified here.
                    for provider_event in provider_tool_events_from_chunk(chunk):
                        for transition in attempt_rounds.observe(provider_event):
                            await _publish_round_transition(
                                transition, attempt_number=total_attempts,
                                attempt_id=request_id,
                            )
                    if text_delta is not None:
                        piece = str(text_delta)
                        attempt_text += piece
                        merged = _merge_delta(combined_text, attempt_text)
                        if merged.startswith(combined_text) and len(merged) > len(combined_text):
                            delta = merged[len(combined_text):]
                            combined_text = merged
                            if on_text is not None:
                                await _invoke_consumer_callback(on_text, delta)
                            await _publish_event({
                                "type": "text_delta", "delta": delta, "attempt": total_attempts,
                                "attempt_id": request_id,
                            })
                    if reasoning_delta:
                        attempt_reasoning += reasoning_delta
                        merged = _merge_delta(combined_reasoning, attempt_reasoning)
                        if merged.startswith(combined_reasoning) and len(merged) > len(combined_reasoning):
                            delta = merged[len(combined_reasoning):]
                            combined_reasoning = merged
                            await _publish_event({
                                "type": "reasoning_delta", "delta": delta, "attempt": total_attempts,
                                "attempt_id": request_id,
                            })
                    if refusal_delta:
                        attempt_refusal += refusal_delta
                        merged = _merge_delta(combined_refusal, attempt_refusal)
                        if merged.startswith(combined_refusal) and len(merged) > len(combined_refusal):
                            delta = merged[len(combined_refusal):]
                            combined_refusal = merged
                            await _publish_event({
                                "type": "refusal_delta", "delta": delta, "attempt": total_attempts,
                                "attempt_id": request_id,
                            })
                    if isinstance(tool_deltas, list):
                        for delta in tool_deltas:
                            try:
                                index = int(_get(delta, "index", 0) or 0)
                            except (TypeError, ValueError) as exc:
                                raise ModelCallError(
                                    "Model returned an invalid tool-call index",
                                    category="malformed_response", retryable=True,
                                ) from exc
                            current = attempt_tools.setdefault(index, _ToolDelta())
                            function = _get(delta, "function") or {}
                            call_id = str(_get(delta, "id") or "")
                            name = str(_get(function, "name") or "")
                            arguments = str(_get(function, "arguments") or "")
                            if call_id and not current.call_id:
                                current.call_id = call_id
                            # Some compatible gateways repeat the full function name
                            # alongside every argument delta. Do not concatenate it.
                            if name and current.name:
                                if name == current.name:
                                    name = ""
                                elif name.startswith(current.name):
                                    name = name[len(current.name):]
                            current.name += name
                            current.arguments += arguments
                            if call_id or name or arguments:
                                await _publish_event({
                                    "type": "tool_call_delta", "attempt": total_attempts,
                                    "attempt_id": request_id,
                                    "index": index,
                                    **({"id": call_id} if call_id else {}),
                                    **({"name": name} if name else {}),
                                    **({"arguments": arguments} if arguments else {}),
                                })
                if finish_reason == "content_filter":
                    raise ModelCallError(
                        "Model response stopped by the content filter",
                        category="content_filter", retryable=True,
                    )
                if finish_reason is None:
                    raise ModelCallError(
                        "Model stream ended before a completion marker",
                        category="connection", retryable=True,
                    )
                if (not combined_text.strip() and not attempt_tools
                        and not combined_refusal.strip() and not len(attempt_rounds)):
                    raise ModelCallError(
                        "Model completed without assistant text, refusal, or tool call",
                        category="empty_response", retryable=True,
                    )
                record_success(route.model_id or candidate)
                last_usage = attempt_usage or last_usage
                duration_ms = int((time.monotonic() - overall_started) * 1000)
                try:
                    from atlas.diagnostic_store import finish_model_request
                    finish_model_request(request_id, duration_ms=int((time.monotonic() - attempt_started) * 1000), status="ok")
                except Exception:
                    logging.getLogger(__name__).debug("model request trace update failed", exc_info=True)
                try:
                    from atlas.observability import model_io as model_io_trace
                    model_io_trace.record_model_io(
                        request_id=request_id,
                        run_id=str(run_id or getattr(agent, "run_id", "") or ""),
                        session_id=str(getattr(agent, "conversation_id", "") or ""),
                        attempt=total_attempts,
                        started_at=trace_started_at,
                        duration_ms=int((time.monotonic() - attempt_started) * 1000),
                        model_id=route.model_id or candidate,
                        provider_id=route.provider,
                        query_source=model_io_trace.infer_query_source(
                            trace_messages or request_messages,
                            retry_source=retry_source,
                            purpose=str(getattr(route, "purpose", "") or ""),
                        ),
                        status="ok",
                        messages=trace_messages or request_messages,
                        tool_names=trace_tool_names,
                        response=_trace_response_payload(
                            finish_reason=finish_reason,
                            text=combined_text,
                            reasoning=combined_reasoning,
                            refusal=combined_refusal,
                            tool_deltas=attempt_tools,
                            usage=attempt_usage or last_usage,
                        ),
                    )
                except Exception:
                    logging.getLogger(__name__).debug("model io trace write failed", exc_info=True)
                result_usage = dict(last_usage)
                if bypass_prompt_cache:
                    cache_hit_value = next((last_usage.get(key) for key in (
                        "prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens", "cache_read",
                    ) if last_usage.get(key) is not None), None)
                    if cache_hit_value is None:
                        details = last_usage.get("prompt_tokens_details") or last_usage.get("input_tokens_details") or {}
                        if isinstance(details, dict):
                            cache_hit_value = next((details.get(key) for key in (
                                "cached_tokens", "cache_read", "cache_read_input_tokens",
                            ) if details.get(key) is not None), None)
                    try:
                        cache_hit_tokens = max(0, int(cache_hit_value)) if cache_hit_value is not None else None
                    except (TypeError, ValueError):
                        cache_hit_tokens = None
                    result_usage["atlas_cache_debug"] = {
                        "bypass_requested": True,
                        "strategy": "unique-system-prefix; cache-control markers omitted",
                        "cache_control_markers": 0,
                        "cache_hit_tokens": cache_hit_tokens,
                        "cache_hit_reported": cache_hit_tokens is not None,
                    }
                # A provider round still open after a *successful* finish means
                # the provider omitted its result block. Settle it as
                # interrupted once instead of losing the card or replaying it.
                for transition in attempt_rounds.settle_interrupted(
                    "provider stream ended without a result",
                ):
                    await _publish_round_transition(
                        transition, attempt_number=total_attempts,
                        attempt_id=request_id,
                    )
                result = ModelCallResult(
                    combined_text,
                    _tool_calls(attempt_tools, truncated=finish_reason in {"length", "max_tokens"},
                                finish_reason=finish_reason, endpoint=_endpoint(route.base_url)),
                    result_usage, total_attempts, duration_ms, route.model_id or candidate,
                    route.provider, combined_reasoning, attempt_reasoning_details,
                    finish_reason,
                    provider_tool_rounds=attempt_rounds.parts(),
                )
                usage_details = last_usage.get("input_tokens_details") or last_usage.get("prompt_tokens_details") or {}
                # DeepSeek 及其中转（如 d1api）用 prompt_cache_hit_tokens 报命中，优先读取。
                cached_tokens = next((last_usage.get(key) for key in (
                    "prompt_cache_hit_tokens", "cache_read_input_tokens", "cached_tokens", "cache_read",
                ) if last_usage.get(key) is not None), None)
                if cached_tokens is None and isinstance(usage_details, dict):
                    cached_tokens = next((usage_details.get(key) for key in (
                        "cached_tokens", "cache_read", "cache_read_input_tokens",
                    ) if usage_details.get(key) is not None), None)
                logging.getLogger(__name__).info(
                    "model.cache_usage provider=%s model=%s cached_tokens=%s cache_read=%s usage=%s",
                    route.provider, route.model_id or candidate, cached_tokens,
                    last_usage.get("cache_read"), last_usage,
                )
                if usage_budget is not None:
                    usage_row = _usage_row(result, request_id, wire_model, estimated,
                                          image_tokens=attempt_image_tokens)
                    usage_row["usage_available"] = bool(
                        last_usage and any(key in last_usage for key in (
                            "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens",
                        ))
                    )
                    usage_budget.record(usage_row)
                # The committed attempt is metered once, keyed by the attempt id
                # the kernel minted for this request; a repeated usage packet can
                # only replace it, never add to it.
                meter.model = route.model_id or candidate
                meter.wire_model = wire_model
                meter.record(
                    request_id, last_usage, estimated_input_tokens=estimated,
                    image_tokens=attempt_image_tokens,
                    kind="stream_fallback" if stream_fallback_seen else "committed",
                    endpoint=_retry_endpoint_host(route.base_url),
                )
                ledger.commit(
                    model=route.model_id or candidate, base_url=str(route.base_url or ""),
                    usage=meter.totals(),
                )
                result.retry_state = ledger.snapshot()
                result.retry_state["tokens"] = meter.totals()
                record_retry_state(call_id, result.retry_state)
                await _publish_event(ledger.event())
                if on_attempt is not None:
                    event = {"ok": True, "attempt": total_attempts,
                             "model": route.model_id or candidate,
                             "provider": route.provider,
                             "duration_ms": int((time.monotonic() - attempt_started) * 1000),
                             "first_token_ms": first_token_ms,
                             "reasoning_chars": len(attempt_reasoning),
                             "usage": result_usage}
                    await _invoke_consumer_callback(on_attempt, event)
                await _publish_event({
                    "type": "attempt_committed", "attempt": total_attempts,
                    "attempt_id": request_id,
                    "model": route.model_id or candidate,
                })
                stream_recovery.reset()
                if stream_queue is not None:
                    # A committed reply is only returned after every streamed
                    # event behind it is durable in order.
                    await stream_queue.flush()
                return result
            except StreamEventQueueWriteError:
                # The journal, not the provider, failed. Retrying the provider
                # would duplicate output; surface the persistence failure.
                raise
            except asyncio.CancelledError:
                # Settlement is idempotent and happens before the attempt is
                # reported as discarded: every open provider round becomes an
                # interrupted part exactly once.
                await _settle_open_rounds("cancelled")
                try:
                    from atlas.diagnostic_store import finish_model_request
                    finish_model_request(request_id, duration_ms=int((time.monotonic() - attempt_started) * 1000), status="cancelled")
                except Exception:
                    logging.getLogger(__name__).debug("model request trace update failed", exc_info=True)
                if usage_budget is not None:
                    usage_budget.release(request_id)
                ledger.record(
                    kind="cancelled", model=route.model_id or candidate,
                    base_url=str(route.base_url or ""), reason="cancelled",
                    denied_reason="cancelled", will_retry=False,
                    error="operation cancelled",
                )
                ledger.fail(
                    model=route.model_id or candidate, base_url=str(route.base_url or ""),
                    fault="cancelled", reason="cancelled", error="operation cancelled",
                )
                _publish_retry_state()
                await _publish_event({
                    "type": "attempt_discarded", "attempt": total_attempts,
                    "attempt_id": request_id, "category": "cancelled", "fault": "cancelled",
                    "retry": False, "retry_denied_reason": "cancelled",
                    "partial_text": attempt_text,
                })
                raise
            except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError, ImportError, AssertionError, TimeoutError) as exc:
                # Never BaseException: KeyboardInterrupt/SystemExit are operator
                # control flow, not provider failures, and must not be converted
                # into retries (or swallowed by the fallback loop).
                if cancel_event is not None and cancel_event.is_set():
                    await _settle_open_rounds("cancelled")
                    try:
                        from atlas.diagnostic_store import finish_model_request
                        finish_model_request(
                            request_id,
                            duration_ms=int((time.monotonic() - attempt_started) * 1000),
                            status="cancelled",
                        )
                    except Exception:
                        logging.getLogger(__name__).debug(
                            "model request trace update failed", exc_info=True,
                        )
                    if usage_budget is not None:
                        usage_budget.release(request_id)
                    await _publish_event({
                        "type": "attempt_discarded", "attempt": total_attempts,
                        "attempt_id": request_id, "category": "cancelled", "fault": "cancelled",
                        "retry": False, "retry_denied_reason": "cancelled",
                        "partial_text": attempt_text,
                    })
                    raise asyncio.CancelledError from None
                if usage_budget is not None:
                    usage_budget.record({
                        "request_id": request_id, "purpose": "conversation",
                        "model": route.model_id or candidate, "wire_model": wire_model,
                        "usage_available": False, "input_tokens": None,
                    })
                category, retryable, status = classify_error(exc)
                error = exc if isinstance(exc, ModelCallError) else ModelCallError(
                    _provider_error_detail(exc, secret=str(_get(route, "key") or "")),
                    category=category, status=status, retryable=retryable,
                )
                # An attempt that dies mid-round leaves the provider round
                # interrupted; publish the settlement before the retry loop
                # starts the next attempt.
                await _settle_open_rounds(f"model attempt failed: {category}")
                try:
                    from atlas.diagnostic_store import finish_model_request
                    finish_model_request(request_id, duration_ms=int((time.monotonic() - attempt_started) * 1000),
                                         status="error", error_category=category, error_detail=str(error))
                except Exception:
                    logging.getLogger(__name__).debug("model request trace update failed", exc_info=True)
                try:
                    from atlas.observability import model_io as model_io_trace
                    model_io_trace.record_model_io(
                        request_id=request_id,
                        run_id=str(run_id or getattr(agent, "run_id", "") or ""),
                        session_id=str(getattr(agent, "conversation_id", "") or ""),
                        attempt=total_attempts,
                        started_at=trace_started_at,
                        duration_ms=int((time.monotonic() - attempt_started) * 1000),
                        model_id=route.model_id or candidate,
                        provider_id=route.provider,
                        query_source=model_io_trace.infer_query_source(
                            trace_messages or request_messages,
                            retry_source=retry_source,
                            purpose=str(getattr(route, "purpose", "") or ""),
                        ),
                        status="error",
                        messages=trace_messages or request_messages,
                        tool_names=trace_tool_names,
                        response=_trace_response_payload(
                            finish_reason=finish_reason,
                            text=combined_text or attempt_text,
                            reasoning=combined_reasoning or attempt_reasoning,
                            refusal=combined_refusal or attempt_refusal,
                            tool_deltas=attempt_tools,
                            usage=attempt_usage,
                        ),
                        error={"category": category, "detail": str(error), "status": error.status},
                    )
                except Exception:
                    logging.getLogger(__name__).debug("model io trace write failed", exc_info=True)
                unsupported_tier_text = str(error).casefold()
                if (kwargs.get("service_tier") == "priority" and error.status in {400, 422}
                        and "service_tier" in unsupported_tier_text):
                    kwargs.pop("service_tier", None)
                    fast_tier_supported = False
                    ledger.record(
                        kind="service_tier_downgrade", model=route.model_id or candidate,
                        base_url=str(route.base_url or ""), status=error.status,
                        category=error.category, fault=FAULT_FATAL,
                        reason=REASON_INVALID_REQUEST, retryable=False,
                        will_retry=True, retry=1, delay_s=0.0,
                        denied_reason="service_tier_unsupported",
                        error=str(error),
                        extra_secrets=(str(_get(route, "key") or ""),),
                    )
                    await _publish_event({
                        "type": "service_tier_downgraded", "model": route.model_id or candidate,
                        "requested": "priority", "used": "default",
                    })
                    continue
                stream_options_compat_retry = bool(
                    kwargs.get("stream_options") and error.status in {400, 422}
                    and "stream_options" in unsupported_tier_text
                    and any(marker in unsupported_tier_text for marker in (
                        "unexpected extra field", "unknown field", "not supported",
                        "unsupported field",
                    ))
                )
                last_error = error
                host = urlsplit(str(route.base_url or "")).hostname or ""
                error.service = host or route.provider
                error.retry_after_seconds = _retry_after(exc)
                error.external_fault_code = str(
                    _header(exc, "x-turn-fault")
                    or _header(exc, "x-atlas-turn-fault")
                    or ""
                ).strip()
                fault = classify_fault(
                    error.category, status=error.status, retryable=error.retryable,
                    retry_after_s=error.retry_after_seconds,
                )
                error.fault = fault.fault
                if error.retryable:
                    record_failure(route.model_id or candidate, seconds=60.0)
                retry_after = _retry_after(exc)
                retry_directive = (_header(exc, "x-should-retry") or "").lower()
                server_retry_override = retry_directive in {"true", "1", "yes"}
                server_no_retry = retry_directive in {"false", "0", "no"}
                auth_rotation = False
                if (status in {401, 403} and error.category != "upstream_rejection"
                        and route.credential_pool is not None and auth_rotation_count < 5):
                    refresh = getattr(route.credential_pool, "try_refresh_matching", None)
                    refreshed = refresh(api_key_hint=route.key) if callable(refresh) else None
                    if refreshed is not None:
                        route = await router.resolve(candidate, "conversation")
                        wire_model = route.wire_model or route.model
                        auth_rotation = True
                        auth_rotation_count += 1
                    rotate = getattr(route.credential_pool, "mark_exhausted_and_rotate", None)
                    if not auth_rotation and callable(rotate):
                        next_entry = rotate(
                            status_code=status,
                            error_context={"message": str(error)},
                            api_key_hint=route.key,
                            model=route.model_id or candidate,
                        )
                        auth_rotation = next_entry is not None
                        auth_rotation_count += int(auth_rotation)
                        if auth_rotation:
                            route = await router.resolve(candidate, "conversation")
                            wire_model = route.wire_model or route.model
                overflow_retry = False
                recovery = getattr(agent, "compact_for_context_overflow", None)
                if fault.fault == FAULT_CONTEXT_OVERFLOW and not overflow_retry_used and callable(recovery):
                    overflow_retry_used = True
                    try:
                        recovered = await _invoke_overflow_recovery(agent)
                    except asyncio.CancelledError:
                        raise
                    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                            ImportError, AssertionError, TimeoutError) as recovery_error:  # best-effort
                        logging.getLogger(__name__).warning(
                            "context overflow compaction failed: %s", recovery_error,
                        )
                        recovered = False
                    if recovered is not False:
                        overflow_retry = True
                        replacement = recovered if isinstance(recovered, list) and recovered else messages
                        try:
                            request_messages = normalize_tool_results(replacement)
                        except ValueError as history_error:
                            logging.getLogger(__name__).warning(
                                "compacted history is invalid after context overflow recovery: %s",
                                history_error,
                            )
                            overflow_retry = False
                connection_retry = bool(
                    error.retryable and error.category == "connection"
                    and unbounded_connection_retries
                    and network_retry_count < transient_retry_limit
                    and "bedrock" not in str(route.provider).lower()
                )
                watchdog_capacity_retry = bool(
                    error.retryable and retry_watchdog and status in {429, 529}
                    and error.category in {"rate_limit", "overloaded"}
                    and (status != 529 or (
                        retry_source in foreground_retry_sources and overloaded_retry_count < 3
                    ))
                )
                is_529 = status == 529 or error.category == "overloaded"
                retry_529 = is_529 and retry_source in foreground_retry_sources and overloaded_retry_count < 3
                persistent_retry = (unattended_retry and error.retryable and not is_529
                                    and error.category != "upstream_rejection"
                                    and (fault.fault != FAULT_TRANSIENT_NETWORK
                                         or network_retry_count < transient_retry_limit))
                upstream_retry = error.category == "upstream_rejection" and retry_index == 0
                standard_retry = bool(
                    error.retryable and retry_index < max_retries and not is_529
                    and (fault.fault != FAULT_TRANSIENT_NETWORK
                         or network_retry_count < transient_retry_limit)
                )
                will_retry = stream_options_compat_retry or upstream_retry or auth_rotation or connection_retry or watchdog_capacity_retry or retry_529 or persistent_retry or standard_retry
                if server_retry_override and not server_no_retry and not is_529:
                    will_retry = True
                if server_no_retry:
                    will_retry = False
                if error.category == "upstream_rejection":
                    # Exactly one immediate retry on this same route, then let
                    # the outer candidate loop advance to the configured fallback.
                    will_retry = upstream_retry
                auth_fail_fast = fault.fault == FAULT_AUTH and not auth_rotation
                if auth_fail_fast:
                    # No blind retries for credentials: rotating to another
                    # stored key is the only same-route recovery.
                    will_retry = False
                if fault.fault == FAULT_CONTEXT_OVERFLOW:
                    # DSH allows exactly one compaction-and-retry per request.
                    will_retry = overflow_retry
                rate_limit_fallback = bool(
                    fault.fault == FAULT_RATE_LIMIT and not overflow_retry
                    and candidate_index + 1 < len(candidates)
                    and retry_after is not None
                    and retry_after > _rate_limit_fallback_wait_s()
                )
                if rate_limit_fallback:
                    # A provider asking us to wait longer than the budget is a
                    # reason to switch candidates now, not to idle.
                    will_retry = False
                # DSH llm-retry refuses a provider delay beyond the local cap
                # instead of sleeping through it (normal mode -> no retry).
                # Without the cap a single ``Retry-After: 3600`` on the last
                # candidate parked the turn for an hour.
                retry_after_cap = _rate_limit_fallback_wait_s()
                retry_after_beyond_cap = bool(
                    retry_after is not None and retry_after > retry_after_cap
                    and (will_retry or rate_limit_fallback)
                )
                if retry_after_beyond_cap:
                    will_retry = False
                retry_policy_candidate = will_retry
                retry_denied_reason = None
                if auth_fail_fast:
                    retry_denied_reason = "auth_error_fail_fast"
                elif rate_limit_fallback or (retry_after_beyond_cap
                                             and candidate_index + 1 < len(candidates)):
                    retry_denied_reason = "rate_limit_fallback"
                elif retry_after_beyond_cap:
                    retry_denied_reason = "retry_after_beyond_cap"
                elif fault.fault == FAULT_CONTEXT_OVERFLOW and not overflow_retry:
                    retry_denied_reason = "context_overflow_no_recovery"
                if task_retry_count >= retry_budget_attempts:
                    if retry_policy_candidate:
                        retry_denied_reason = "attempt_budget_exhausted"
                    will_retry = False
                if watchdog_capacity_retry and retry_watchdog_max_wait_s is not None:
                    remaining_wait = retry_watchdog_max_wait_s - watchdog_capacity_wait_s
                    if remaining_wait <= 0:
                        will_retry = False

                delay = connection_retry_delay if connection_retry else retry_after
                if overflow_retry:
                    # The agent already compacted; retry immediately.
                    delay = 0.0
                if will_retry and delay is None:
                    if persistent_retry and not retry_529 and not connection_retry:
                        delay = min(300.0, persistent_retry_delay)
                    elif status == 529 or error.category == "overloaded":
                        delay = _overloaded_backoff(
                            overloaded_retry_count, overloaded_retry_base_delay_s,
                        )
                    else:
                        delay = _backoff(retry_index)
                if watchdog_capacity_retry and will_retry and retry_watchdog_max_wait_s is not None:
                    remaining_wait = max(0.0, retry_watchdog_max_wait_s - watchdog_capacity_wait_s)
                    delay = min(delay or 0.0, remaining_wait)
                if will_retry:
                    remaining_task_wait = retry_budget_wait_s - task_retry_wait_s
                    if remaining_task_wait <= 0:
                        will_retry = False
                        retry_denied_reason = "wait_budget_exhausted"
                    else:
                        delay = min(delay if delay is not None else 0.0, remaining_task_wait)
                if will_retry:
                    # The admission layer records the same cooldown the retry
                    # sleeps, so a queued request can report why it is parked.
                    get_request_admission().note_retry(
                        admission_route_key, float(delay or 0.0),
                    )
                if not will_retry and retry_denied_reason is None:
                    retry_denied_reason = "retry_policy_denied"
                attempts_used_after_decision = task_retry_count + int(will_retry)
                reserved_wait = (delay or 0.0) if will_retry else 0.0
                wait_used_after_decision = task_retry_wait_s + reserved_wait
                retry_kind = (
                    "stream_options_compat" if stream_options_compat_retry and will_retry else
                    "upstream_rejection" if upstream_retry and will_retry else
                    "auth_rotation" if auth_rotation else
                    "context_compaction" if overflow_retry and will_retry else
                    "persistent" if persistent_retry and not retry_529 and not connection_retry else
                    "connection" if connection_retry else
                    "watchdog_capacity" if watchdog_capacity_retry and will_retry else
                    "overloaded" if status == 529 or error.category == "overloaded" else
                    "standard" if will_retry else None
                )
                retry_number = (
                    1 if overflow_retry and will_retry else
                    auth_rotation_count if auth_rotation else
                    connection_retry_count + 1 if connection_retry else
                    overloaded_retry_count + 1 if status == 529 or error.category == "overloaded" else
                    retry_index + 1
                )
                retry_reason = classify_retry_reason(
                    error.category, status=error.status, retryable=error.retryable,
                )
                ledger_kind = retry_kind or (
                    "auth_fallback" if fault.fault == FAULT_AUTH
                    and candidate_index + 1 < len(candidates) else
                    "fallback" if candidate_index + 1 < len(candidates) else
                    "initial"
                )
                if attempt_usage and any(key in attempt_usage for key in (
                    "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens",
                )):
                    # A failed attempt that reported usage was still billed by the
                    # provider; DSH meters every attempt, so record it once under
                    # this attempt id before the retry replaces the transport.
                    meter.model = route.model_id or candidate
                    meter.wire_model = wire_model
                    meter.record(
                        request_id, attempt_usage, estimated_input_tokens=estimated,
                        image_tokens=attempt_image_tokens,
                        kind=f"discarded:{error.category or 'error'}",
                        endpoint=_retry_endpoint_host(route.base_url),
                    )
                ledger.record(
                    kind=ledger_kind,
                    model=route.model_id or candidate,
                    base_url=str(route.base_url or ""),
                    status=error.status if isinstance(error.status, int) else None,
                    category=error.category,
                    fault=fault.fault,
                    reason=retry_reason,
                    retryable=bool(error.retryable),
                    retry=retry_number if will_retry else 0,
                    delay_s=delay if will_retry else 0.0,
                    will_retry=will_retry,
                    denied_reason=retry_denied_reason,
                    error=str(error),
                    usage=_usage_dict(attempt_usage) or None,
                    extra_secrets=(str(_get(route, "key") or ""),),
                )
                if not will_retry:
                    ledger.fail(
                        model=route.model_id or candidate, base_url=str(route.base_url or ""),
                        fault=fault.fault, reason=retry_reason, status=error.status,
                        error=str(error), denied_reason=retry_denied_reason,
                        extra_secrets=(str(_get(route, "key") or ""),),
                    )
                    _publish_retry_state()
                else:
                    # Persist the scheduled retry before the wait: the parked
                    # decision is durable while the delay is in progress, exactly
                    # as dsh-llm-retry appends ``llm/retry`` before its wait.
                    _publish_retry_state()
                if will_retry and error.category in {
                    "connection", "timeout", "empty_response",
                    "malformed_response", "stream",
                }:
                    recovered = stream_recovery.recover(
                        attempt=total_attempts,
                        reason=error.category or "stream_error",
                        error=str(error),
                        messages=request_messages,
                        partial_text=attempt_text,
                        partial_reasoning=attempt_reasoning,
                        partial_tool_call_ids=[
                            call.call_id for call in attempt_tools.values() if call.call_id
                        ],
                    )
                    if recovered is not None:
                        for recovery_event in recovered.events:
                            await _publish_event(recovery_event)
                    elif stream_recovery.remaining == 0:
                        await _publish_event(stream_recovery.exhausted_event(
                            attempt=total_attempts,
                            reason=error.category or "stream_error",
                            error=str(error),
                        ))
                await _publish_event({
                    "type": "attempt_discarded", "attempt": total_attempts,
                    "attempt_id": request_id,
                    "category": error.category, "fault": fault.fault,
                    "external_fault_code": error.external_fault_code,
                    "retry_reason": retry_reason,
                    "retry": will_retry,
                    "retry_kind": retry_kind,
                    "retry_number": retry_number if will_retry else None,
                    "retry_delay_s": delay if will_retry else None,
                    "retry_denied_reason": retry_denied_reason,
                    "retry_budget_attempt_limit": retry_budget_attempts,
                    "retry_budget_attempts_used_after_decision": attempts_used_after_decision,
                    "retry_budget_attempts_remaining": max(
                        0, retry_budget_attempts - attempts_used_after_decision,
                    ),
                    "retry_budget_wait_s_limit": retry_budget_wait_s,
                    "retry_budget_wait_s_used_after_decision": wait_used_after_decision,
                    "retry_budget_wait_s_remaining": max(
                        0.0, retry_budget_wait_s - wait_used_after_decision,
                    ),
                    "partial_text": attempt_text,
                })
                if on_attempt is not None:
                    event = {"ok": False, "attempt": total_attempts,
                             "model": route.model_id or candidate,
                             "provider": route.provider, "category": error.category,
                             "fault": fault.fault,
                             "external_fault_code": error.external_fault_code,
                             "status": error.status, "detail": str(error),
                             "duration_ms": int((time.monotonic() - attempt_started) * 1000),
                             "retry": will_retry,
                             "retry_kind": retry_kind,
                             "retry_number": retry_number if will_retry else None,
                             "retry_delay_s": delay,
                             "retry_after_s": retry_after}
                    await _invoke_consumer_callback(on_attempt, event)
                if not will_retry:
                    break
                if fault.fault == FAULT_TRANSIENT_NETWORK:
                    network_retry_count += 1
                if stream_options_compat_retry:
                    stream_options_enabled = False
                if error.category == "content_filter" and not content_filter_guidance_added:
                    # Expert mode hands back "reissue it and continue"; the stock
                    # Atlas path keeps its original wording.
                    from atlas.expert_harness import filter_guidance

                    request_messages.insert(0, {
                        "role": "system",
                        "content": filter_guidance(),
                    })
                    content_filter_guidance_added = True
                assert delay is not None
                task_retry_count += 1
                task_retry_wait_s += delay
                if cancel_event is not None:
                    try:
                        await asyncio.wait_for(cancel_event.wait(), timeout=delay)
                        raise asyncio.CancelledError
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(delay)
                if auth_rotation:
                    continue
                if connection_retry:
                    connection_retry_count += 1
                    connection_retry_delay = min(60.0, connection_retry_delay * 2)
                elif watchdog_capacity_retry:
                    watchdog_capacity_wait_s += delay
                    if status == 529 or error.category == "overloaded":
                        overloaded_retry_count += 1
                elif persistent_retry and not retry_529:
                    persistent_retry_delay = min(300.0, persistent_retry_delay * 2)
                else:
                    retry_index += 1
                    if status == 529 or error.category == "overloaded":
                        overloaded_retry_count += 1
            finally:
                if admission_ticket is not None:
                    try:
                        get_request_admission().release(admission_ticket)
                    except Exception:  # noqa: BLE001 - admission bookkeeping never masks an attempt error
                        logging.getLogger(__name__).debug(
                            "model admission release failed", exc_info=True,
                        )
                    admission_ticket = None
                if stream is not None:
                    await _close_stream_async(stream)
                    stream = None
        if last_error and getattr(last_error, "fault", "") == FAULT_AUTH:
            # Authentication/billing failures skip only this provider endpoint;
            # another provider's fallback candidate may still work. The next
            # iteration checks auth_failed_provider before issuing a request.
            auth_failed_provider = _route_identity(route)
            continue
        if last_error and last_error.status not in {429, 529} and candidate_index + 1 >= len(candidates):
            break
        if last_error and last_error.category == "consumer_callback":
            break

    if last_error is not None:
        if not ledger.outcome:
            ledger.fail(
                model=str(getattr(last_error, "service", "") or model_id),
                fault=str(getattr(last_error, "fault", "") or FAULT_FATAL),
                reason=classify_retry_reason(
                    last_error.category, status=last_error.status,
                    retryable=last_error.retryable,
                ),
                status=last_error.status, error=str(last_error),
            )
            _publish_retry_state()
            await _publish_event(ledger.event())
        raise last_error
    raise ModelCallError("No available model route", category="route")


def _usage_row(result: ModelCallResult, request_id: str, wire_model: str,
               estimated_input_tokens: int, image_tokens: int = 0) -> dict[str, Any]:
    """Atlas usage row for one conversation request, from the one token meter.

    The bucket arithmetic (cache read/write disjoint from uncached input,
    reasoning as an output subset, image tokens as an estimate-side price) lives
    in :mod:`atlas.models.usage_meter`; this function no longer recomputes it.
    """
    measurement = measure_usage(
        result.usage, estimated_input_tokens=estimated_input_tokens,
        image_tokens=image_tokens,
    )
    usage = result.usage if isinstance(result.usage, dict) else {}
    row = measurement.row(
        request_id=request_id, purpose="conversation", model=result.model,
        provider=result.provider, wire_model=wire_model, duration_ms=result.duration_ms,
        extra={
            key: value for key, value in usage.items()
            if key not in {"prompt_tokens", "completion_tokens", "input_tokens", "output_tokens"}
            and isinstance(value, (str, int, float, bool))
        },
    )
    # ``usage_available`` keeps the kernel's historical contract: a provider
    # reply that carried no prompt/output counters is an estimate, not usage.
    row["usage_available"] = bool(
        usage and any(key in usage for key in (
            "prompt_tokens", "input_tokens", "completion_tokens", "output_tokens",
        ))
    )
    return row


async def complete_with_retry(
    router: Any,
    model: str,
    purpose: str,
    messages: list[dict[str, Any]],
    *,
    fallback_models: list[str] | None = None,
    delays: tuple[float, ...] = (0, 3, 8),
    max_delay_s: float = DEFAULT_MAX_DELAY_S,
    ledger: RetryLedger | None = None,
    secret: str = "",
    **kwargs: Any,
) -> Any:
    """One retry authority for auxiliary multi-step model calls.

    ``atlas.models.resilient.complete_resilient`` used to keep its own copy of
    the retry policy: a private static delay schedule, its own fault
    classification and — the real defect — an unconditional ``raise`` on
    ``FAULT_AUTH``/``FAULT_CONTEXT_OVERFLOW`` *inside* the candidate loop, so a
    401 on the primary silently aborted the configured fallback chain that
    had been resolved two lines above. Collapsing it here makes the same
    classification, Retry-After cap, backoff and durable ledger the kernel
    uses apply to every caller, and makes a credential verdict advance the
    chain instead of ending it.

    The chain is ``[model, *fallback_models or user fallback_chain]`` with
    duplicates removed. Non-retryable faults (auth/quota/context/content/
    invalid request) skip the candidate immediately; retryable transport,
    429, 5xx and overloaded faults retry on the same candidate while
    ``delays`` has budget, honouring ``Retry-After`` inside the cap. A
    provider delay beyond the cap advances the chain instead of idling.
    """
    from atlas.models.credential_pool.cooldown import record_failure, record_success

    chain = [str(item) for item in (fallback_models or []) if item]
    if not chain:
        try:
            from atlas.config import load_user_settings

            chain = [
                str(item) for item in (load_user_settings().get("fallback_chain") or [])
                if item
            ]
        except Exception:  # noqa: BLE001 - no configured chain is simply no fallbacks
            chain = []
    ordered = [str(model or ""), *chain]
    candidates = [
        item for index, item in enumerate(ordered)
        if item and item not in ordered[:index]
    ]
    if not candidates:
        raise ModelCallError("No available model route", category="route")

    retries_per_candidate = max(0, len(delays) - 1)
    active = ledger or RetryLedger(
        call_id=f"aux:{uuid.uuid4().hex[:12]}", purpose=str(purpose), model=str(model),
        max_retries=retries_per_candidate, max_delay_s=max_delay_s,
    )
    last_error: Exception | None = None

    for candidate in candidates:
        attempt = 0
        while True:
            try:
                result = await router.complete_for(candidate, purpose, messages, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - provider/transport errors vary
                last_error = exc
                category, retryable, status = classify_error(exc)
                fault = classify_fault(category, status=status, retryable=retryable)
                reason = classify_retry_reason(category, status=status, retryable=retryable)
                retry_after = getattr(exc, "retry_after_seconds", None)
                if retry_after is None:
                    retry_after = _retry_after(exc)
                base_url = str(getattr(exc, "base_url", "") or "")
                if is_retryable_reason(reason) and attempt < retries_per_candidate:
                    plan = plan_delay(
                        retry_index=attempt, retry_after_s=retry_after,
                        max_delay_s=max_delay_s,
                    )
                    if not plan.within_cap:
                        # DSH normal policy refuses a provider delay beyond the
                        # local cap; advance instead of sleeping through it.
                        active.record(
                            kind="fallback", model=candidate, base_url=base_url,
                            status=status, category=category, fault=fault.fault,
                            reason=reason, retryable=True, retry=attempt,
                            will_retry=False, denied_reason="retry_after_beyond_cap",
                            error=str(exc), extra_secrets=(secret,),
                        )
                        break
                    active.record(
                        kind="retry" if attempt else "initial", model=candidate,
                        base_url=base_url, status=status, category=category,
                        fault=fault.fault, reason=reason, retryable=True,
                        retry=attempt + 1, delay_s=plan.delay_s, will_retry=True,
                        error=str(exc), extra_secrets=(secret,),
                    )
                    # DSH persists the retry event *before* the cancellable wait:
                    # the parked decision must be observable while we sleep.
                    record_retry_state(active.call_id, active.snapshot())
                    record_failure(candidate)
                    if plan.delay_s > 0:
                        await asyncio.sleep(plan.delay_s)
                    attempt += 1
                    continue
                # Non-retryable on this candidate: auth/quota/context/content/
                # invalid request (or the retry budget ran out). Record the
                # decision and walk to the next configured fallback rather than
                # aborting the chain.
                active.record(
                    kind="fallback" if candidates.index(candidate) + 1 < len(candidates)
                    else "initial",
                    model=candidate, base_url=base_url, status=status,
                    category=category, fault=fault.fault, reason=reason,
                    retryable=bool(retryable), retry=0, will_retry=False,
                    denied_reason=(
                        "auth_error_fallback" if fault.fault == FAULT_AUTH else
                        "context_overflow_fallback" if fault.fault == FAULT_CONTEXT_OVERFLOW
                        else "retry_budget_exhausted" if is_retryable_reason(reason)
                        else f"{reason}_fallback"
                    ),
                    error=str(exc), extra_secrets=(secret,),
                )
                if retryable:
                    record_failure(candidate)
                break
            record_success(candidate)
            active.commit(
                model=candidate, base_url=str(getattr(result, "base_url", "") or ""),
                usage=getattr(result, "usage", None) if isinstance(
                    getattr(result, "usage", None), dict) else None,
            )
            snapshot = active.snapshot()
            try:
                from dataclasses import replace as _dataclass_replace

                result = _dataclass_replace(result, retry_state=snapshot)
            except (TypeError, ValueError, AttributeError):
                try:
                    result.retry_state = snapshot
                except (AttributeError, TypeError):  # frozen legacy result
                    pass
            record_retry_state(active.call_id, snapshot)
            return result

    if last_error is not None:
        if not active.outcome:
            active.fail(
                model=str(model),
                fault=str(getattr(last_error, "fault", "") or FAULT_FATAL),
                reason=classify_retry_reason(
                    str(getattr(last_error, "category", "") or "model"),
                    status=getattr(last_error, "status", None),
                    retryable=bool(getattr(last_error, "retryable", False)),
                ),
                status=getattr(last_error, "status", None), error=str(last_error),
                extra_secrets=(secret,),
            )
        record_retry_state(active.call_id, active.snapshot())
        raise last_error
    raise ModelCallError("No available model route", category="route")
