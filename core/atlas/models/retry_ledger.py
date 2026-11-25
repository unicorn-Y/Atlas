"""Durable, provider-neutral retry accounting for every Atlas model call path.

DSH parity: ``@deepseek-ai/dsh-llm-retry`` records one durable ``llm/retry``
event *before* each scheduled retry wait (``retryId``, ``provider``, ``mode``,
``policyKey``, ``retry``, ``maxRetries``, ``delayMs``, ``failure``) and an
``llm/retry-started`` event after the wait, and it classifies the failure with
the provider-neutral ``LlmFailure`` code before deciding. ``dsh-llm`` owns the
retryable-code policy (``RATE_LIMIT``, ``SERVER``, ``TIMEOUT``, ``TRANSPORT``,
``EMPTY_RESPONSE``; never ``AUTH``/``CONTEXT_WINDOW_EXCEEDED``).

This module is Atlas's single definition of that contract:

* :func:`classify_retry_reason` maps an Atlas provider-error category + HTTP
  status onto one retry reason and the four-way fault class;
* :func:`plan_delay` derives one bounded, Retry-After-aware delay;
* :class:`RetryLedger` records one durable entry per attempt (index, kind,
  endpoint, model, status, fault, reason, delay, decision) plus the terminal
  outcome and the usage the provider billed for the attempt;
* the process registry (:func:`latest_retry_state`) exposes the most recent
  ledger snapshots so tests and diagnostics can assert on them without
  reaching into a running turn.

Only ``atlas.engine.kernel.model_call`` schedules retries. Everything else
(``atlas.models.resilient``, auxiliary multi-step features) delegates to it;
there is exactly one retry policy and one ledger in the process.

Classification contract (HPACK-04): the category vocabulary is owned by
``atlas.agent.error_classifier.classify_error`` (and its structured sibling
``classify_api_error``). :func:`classify_retry_reason` is the one mapping from
that vocabulary onto a durable retry reason and :func:`classify_exception`
derives the reason straight from an exception. The module stays importable on
its own (no ``atlas.agent`` import at module scope); the mapping is validated
against ``atlas.agent.error_classifier.retry_reason_for_category`` by the unit
tests so the two tables can never drift.
"""

from __future__ import annotations

import math
import random
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

__all__ = [
    "DEFAULT_BASE_DELAY_S",
    "DEFAULT_MAX_DELAY_MS",
    "DelayPlan",
    "FAULT_AUTH",
    "FAULT_CONTEXT_OVERFLOW",
    "FAULT_FATAL",
    "FAULT_RATE_LIMIT",
    "FAULT_TRANSIENT_NETWORK",
    "REASON_AUTH",
    "REASON_CONTENT",
    "REASON_CONTEXT_OVERFLOW",
    "REASON_FATAL",
    "REASON_INVALID_REQUEST",
    "REASON_OVERLOADED",
    "REASON_QUOTA",
    "REASON_RATE_LIMIT",
    "REASON_SERVER_ERROR",
    "REASON_TIMEOUT",
    "REASON_TRANSPORT",
    "RETRYABLE_REASONS",
    "RetryAttempt",
    "RetryLedger",
    "ADVANCING_REASONS",
    "backoff_delay",
    "classify_exception",
    "classify_retry_reason",
    "endpoint_host",
    "get_retry_state",
    "is_retryable_reason",
    "latest_retry_state",
    "plan_delay",
    "record_retry_state",
    "reset_retry_states",
    "scrub_error_text",
]

# --- fault classes (DSH llm-retry parity, four-way plus fatal) --------------
#
# ``atlas.engine.kernel.model_call`` re-exports these names; callers that used
# ``from atlas.engine.kernel.model_call import FAULT_AUTH`` keep working while
# the definition lives in one place.

FAULT_RATE_LIMIT = "rate_limit"
FAULT_CONTEXT_OVERFLOW = "context_overflow"
FAULT_AUTH = "auth_error"
FAULT_TRANSIENT_NETWORK = "transient_network"
FAULT_FATAL = "fatal"

# --- retry reasons ----------------------------------------------------------
#
# DSH separates failures into codes that a provider retry policy may opt into
# (RATE_LIMIT, SERVER, TIMEOUT, TRANSPORT, EMPTY_RESPONSE) and codes that are
# never retryable (AUTH, CONTEXT_WINDOW_EXCEEDED, content refusals, invalid
# requests, quota). The reason is what the durable ledger records; the fault
# is what routes the decision (fail fast / advance a candidate / retry).

REASON_RATE_LIMIT = "rate_limit"           # HTTP 429
REASON_OVERLOADED = "overloaded"           # HTTP 529
REASON_SERVER_ERROR = "server_error"       # HTTP 5xx from a healthy hop
REASON_TRANSPORT = "transport"             # reset / TLS EOF / DNS / broken pipe
REASON_TIMEOUT = "timeout"                 # read/connect timeout, stalled stream
REASON_AUTH = "auth"                       # 401/402/403 credential verdict
REASON_CONTEXT_OVERFLOW = "context_overflow"  # prompt does not fit the window
REASON_CONTENT = "content_filter"          # provider safety refusal
REASON_QUOTA = "quota"                     # exhausted account quota/billing
REASON_INVALID_REQUEST = "invalid_request"  # 400/422 shape the provider rejects
REASON_FATAL = "fatal"                     # unknown / model_not_found / route

RETRYABLE_REASONS = frozenset({
    REASON_RATE_LIMIT, REASON_OVERLOADED, REASON_SERVER_ERROR,
    REASON_TRANSPORT, REASON_TIMEOUT,
})

#: Reasons whose fault class stops a candidate and advances the chain.
ADVANCING_REASONS = frozenset({REASON_AUTH, REASON_QUOTA, REASON_CONTEXT_OVERFLOW})

DEFAULT_BASE_DELAY_S = 0.2
DEFAULT_MAX_DELAY_MS = 30_000.0
DEFAULT_MAX_DELAY_S = 30.0
MAX_LEDGER_ENTRIES = 64
MAX_ERROR_CHARS = 500
_MAX_REGISTERED_STATES = 32

_RATE_LIMIT_RETRY_RE = re.compile(
    r"try again in\s*(\d+(?:\.\d+)?)\s*(s|ms|seconds?)", re.IGNORECASE,
)
_SECRET_PATTERNS = (
    re.compile(r"\bsk-[\w-]+", re.IGNORECASE),
    re.compile(r"\bBearer\s+[^\s,;\"']+", re.IGNORECASE),
    re.compile(
        r"(\b(?:api[_-]?key|access[_-]?token|token|password|secret)[\"']?\s*[=:]\s*)"
        r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s&;,\"'}\]]+)",
        re.IGNORECASE,
    ),
)


# --- classification ---------------------------------------------------------


def classify_retry_reason(
    category: str, *, status: int | None = None, retryable: bool = False,
) -> str:
    """Map one provider failure onto the ledger's retry reason.

    ``category`` is Atlas's ``classify_error`` category (wire-level wording);
    ``status`` is the HTTP status when the failure carried a response. The
    result is stable, provider-neutral and what the durable ledger stores: a
    retryable transport/429/5xx/overloaded failure is distinguishable from a
    non-retryable auth/context/content/quota verdict.

    Precedence is category first, status second. A classified billing/quota
    verdict therefore stays non-retryable even when it arrived as a 429, and a
    model-not-found/entitlement verdict stays fatal (it advances the candidate
    chain instead of retrying the same route).
    """
    normalized = str(category or "").strip().lower()
    if normalized in {
        "billing", "quota", "insufficient_quota", "billing_error",
        "spend_limit_exceeded", "credit_balance_exhausted", "usage_limit_reached",
    } or status == 402:
        return REASON_QUOTA
    if normalized in {
        "authentication", "auth", "auth_permanent", "authentication_error",
        "permission_denied",
    }:
        return REASON_AUTH
    if normalized in {
        "content_filter", "content_policy", "refusal", "content_blocked",
        "guardrail_blocked",
    }:
        return REASON_CONTENT
    if normalized in {
        "invalid_request", "bad_request", "unsupported_option", "format_error",
        "role_alternation", "multimodal_tool_content_unsupported",
        "reasoning_mandatory", "thinking_signature", "invalid_encrypted_content",
        "image_corrupt",
    }:
        return REASON_INVALID_REQUEST
    if normalized in {
        "model_not_found", "model_not_available", "invalid_model", "model_entitlement",
        "max_output_tokens", "ssl_cert_verification", "model", "route",
    }:
        return REASON_FATAL
    if normalized in {
        "context_window_exceeded", "context_budget", "request_too_large",
        "context_overflow", "payload_too_large", "image_too_large",
    } or status == 413:
        return REASON_CONTEXT_OVERFLOW
    if normalized in {"overloaded", "server_overloaded"} or status == 529:
        return REASON_OVERLOADED
    if normalized in {
        "rate_limit", "rate_limit_exceeded", "upstream_rate_limit",
    } or status == 429:
        return REASON_RATE_LIMIT
    if normalized in {"timeout", "stream_timeout"} or status in {408, 425, 504}:
        return REASON_TIMEOUT
    if normalized in {
        "connection", "stream", "transport", "network", "incomplete_read",
        "remote_protocol", "upstream_rejection",
    }:
        return REASON_TRANSPORT
    if normalized in {"provider", "server", "server_error"}:
        return REASON_SERVER_ERROR if (status is None or status >= 500) else REASON_FATAL
    if normalized in {"malformed_response", "empty_response"}:
        return REASON_TRANSPORT if retryable else REASON_FATAL
    if status is not None and status >= 500:
        return REASON_SERVER_ERROR
    if status in {401, 403}:
        return REASON_AUTH
    return REASON_FATAL


def classify_exception(exc: BaseException) -> str:
    """Classify an exception straight into the ledger's retry reason.

    The category comes from the unified ``atlas.agent.error_classifier`` (its
    transport-aware triple); this module only maps it. The import is function
    local so ``retry_ledger`` never depends on the agent package at import
    time (``atlas.models.router`` imports this module at module scope).
    """
    from atlas.agent.error_classifier import classify_error

    category, retryable, status = classify_error(exc)
    return classify_retry_reason(category, status=status, retryable=retryable)


def is_retryable_reason(reason: str) -> bool:
    return str(reason or "") in RETRYABLE_REASONS


def fault_for_reason(reason: str) -> str:
    """Fault class that routes the candidate decision for one reason."""
    normalized = str(reason or "")
    if normalized in {REASON_RATE_LIMIT, REASON_OVERLOADED}:
        return FAULT_RATE_LIMIT
    if normalized in {REASON_AUTH, REASON_QUOTA}:
        return FAULT_AUTH
    if normalized == REASON_CONTEXT_OVERFLOW:
        return FAULT_CONTEXT_OVERFLOW
    if normalized in {REASON_TRANSPORT, REASON_TIMEOUT, REASON_SERVER_ERROR}:
        return FAULT_TRANSIENT_NETWORK
    return FAULT_FATAL


# --- delays -----------------------------------------------------------------


def backoff_delay(
    retry_index: int, *, base_delay_s: float = DEFAULT_BASE_DELAY_S,
    max_delay_s: float = DEFAULT_MAX_DELAY_S, rng: random.Random | None = None,
) -> float:
    """Bounded exponential backoff with up to 10% symmetric jitter.

    ``retry_index`` starts at 0 for the first retry. The cap is enforced
    *after* jitter so a jittered delay can never exceed ``max_delay_s`` (the
    DSH ``localDelay`` contract: ``min(exponential * jitter, maxDelayMs)``).
    """
    exponent = max(0, int(retry_index))
    try:
        base = float(base_delay_s) * (2 ** min(exponent, 16))
    except (OverflowError, TypeError, ValueError):
        base = float(max_delay_s)
    if not math.isfinite(base) or base <= 0:
        base = DEFAULT_BASE_DELAY_S
    spread = (rng or random).uniform(0.9, 1.1)
    return float(min(base * spread, max(0.0, float(max_delay_s))))


@dataclass(frozen=True, slots=True)
class DelayPlan:
    """One derived retry delay and where it came from."""

    delay_s: float
    source: str            # "retry_after" | "backoff" | "none"
    within_cap: bool       # False: provider asked for longer than the cap
    retry_after_s: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "delay_s": round(float(self.delay_s), 6),
            "source": self.source,
            "within_cap": bool(self.within_cap),
            "retry_after_s": self.retry_after_s,
        }


def plan_delay(
    *,
    retry_index: int,
    retry_after_s: float | None = None,
    max_delay_s: float = DEFAULT_MAX_DELAY_S,
    base_delay_s: float = DEFAULT_BASE_DELAY_S,
    rng: random.Random | None = None,
) -> DelayPlan:
    """Derive the one delay a retry may wait, honouring ``Retry-After``.

    A provider delay inside the cap is used verbatim (no jitter: the provider
    owns that timing). A provider delay beyond the cap is refused — the caller
    advances the fallback chain instead of idling on a quota that will not
    clear — and the ledger records ``within_cap=False`` with the local backoff
    as the alternative.
    """
    provider_delay: float | None = None
    if retry_after_s is not None:
        try:
            candidate = float(retry_after_s)
        except (TypeError, ValueError, OverflowError):
            candidate = None
        if candidate is not None and math.isfinite(candidate) and candidate >= 0:
            provider_delay = candidate
    cap = max(0.0, float(max_delay_s))
    if provider_delay is not None:
        if provider_delay <= cap:
            return DelayPlan(float(provider_delay), "retry_after", True, provider_delay)
        local = backoff_delay(retry_index, base_delay_s=base_delay_s,
                              max_delay_s=cap, rng=rng)
        return DelayPlan(float(min(local, cap)), "backoff", False, provider_delay)
    local = backoff_delay(retry_index, base_delay_s=base_delay_s,
                          max_delay_s=cap, rng=rng)
    return DelayPlan(float(local), "backoff", True, None)


def retry_after_from_text(text: str) -> float | None:
    """Extract "try again in 3.5s" wording when a provider sends no header."""
    match = _RATE_LIMIT_RETRY_RE.search(str(text or ""))
    if not match:
        return None
    try:
        value = float(match.group(1))
    except (TypeError, ValueError, OverflowError):
        return None
    return max(0.0, value / 1000 if match.group(2).lower() == "ms" else value)


# --- scrubbing --------------------------------------------------------------


def scrub_error_text(value: Any, extra_secrets: Iterable[str] = ()) -> str:
    """Bound and redact one failure reason before it becomes durable state.

    A retry ledger is persisted/streamed, so it may never carry a credential,
    an ``Authorization`` value, or an unbounded provider response document.
    """
    text = str(value if value is not None else "")
    for secret in extra_secrets:
        if secret:
            text = text.replace(str(secret), "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(
            lambda match: (
                f"{match.group(1)}[REDACTED]" if match.re.groups and match.group(1) else "[REDACTED]"
            ),
            text,
        )
    return " ".join(text.split())[:MAX_ERROR_CHARS]


def endpoint_host(base_url: Any) -> str:
    """``host:port`` of an endpoint: no path, query or userinfo may leak."""
    try:
        parts = urlsplit(str(base_url or ""))
    except ValueError:
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    return f"{host}:{parts.port}" if parts.port else host


# --- durable entries --------------------------------------------------------


@dataclass(slots=True)
class RetryAttempt:
    """One durable request attempt in the retry ledger.

    Field names follow DSH's ``LlmRetryEventData`` where they overlap
    (``retry``, ``delayMs``->``delay_s``, ``failure``->``error``) and add the
    Atlas-specific routing facts (endpoint host, model, status, decision).
    """

    index: int
    kind: str
    model: str = ""
    endpoint: str = ""
    status: int | None = None
    category: str = ""
    fault: str = ""
    reason: str = ""
    retryable: bool = False
    retry: int = 0
    delay_s: float = 0.0
    will_retry: bool = False
    denied_reason: str | None = None
    error: str = ""
    usage: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": int(self.index),
            "kind": str(self.kind),
            "model": str(self.model),
            "endpoint": str(self.endpoint),
            "status": self.status,
            "category": str(self.category),
            "fault": str(self.fault),
            "reason": str(self.reason),
            "retryable": bool(self.retryable),
            "retry": int(self.retry),
            "delay_s": round(float(self.delay_s), 6),
            "will_retry": bool(self.will_retry),
            "denied_reason": self.denied_reason,
            "error": str(self.error),
            "usage": dict(self.usage) if isinstance(self.usage, dict) else None,
        }


#: Kinds a ledger entry may carry. ``initial``/``retry`` stay on the same
#: candidate; ``fallback``/``stream_fallback`` change transport or candidate.
ATTEMPT_KINDS = frozenset({
    "initial", "retry", "connection", "overloaded", "watchdog_capacity",
    "persistent", "auth_rotation", "context_compaction", "stream_options_compat",
    "upstream_rejection", "rate_limit_fallback", "auth_fallback", "fallback",
    "stream_fallback", "service_tier_downgrade", "committed", "cancelled", "failed",
})


@dataclass
class RetryLedger:
    """Ordered, bounded, scrubbed record of one model call's recovery path."""

    call_id: str
    purpose: str = "conversation"
    model: str = ""
    max_retries: int = 0
    max_delay_s: float = DEFAULT_MAX_DELAY_S
    entries: list[RetryAttempt] = field(default_factory=list)
    outcome: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)

    # -- recording ---------------------------------------------------------
    def record(
        self,
        *,
        kind: str,
        model: str = "",
        base_url: str = "",
        endpoint: str = "",
        status: int | None = None,
        category: str = "",
        fault: str = "",
        reason: str = "",
        retryable: bool = False,
        retry: int | None = None,
        delay_s: float = 0.0,
        will_retry: bool = False,
        denied_reason: str | None = None,
        error: Any = "",
        usage: Mapping[str, Any] | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> RetryAttempt:
        attempt = RetryAttempt(
            index=len(self.entries),
            kind=str(kind),
            model=str(model or self.model),
            endpoint=str(endpoint or endpoint_host(base_url)),
            status=int(status) if isinstance(status, (int, float)) and status else None,
            category=str(category or ""),
            fault=str(fault or ""),
            reason=str(reason or ""),
            retryable=bool(retryable),
            retry=int(retry if retry is not None else sum(
                1 for item in self.entries if item.will_retry)),
            delay_s=max(0.0, float(delay_s or 0.0)),
            will_retry=bool(will_retry),
            denied_reason=denied_reason,
            error=scrub_error_text(error, extra_secrets),
            usage={str(key): value for key, value in usage.items()} if isinstance(usage, Mapping) else None,
        )
        self.entries.append(attempt)
        if len(self.entries) > MAX_LEDGER_ENTRIES:
            del self.entries[:-MAX_LEDGER_ENTRIES]
        return attempt

    def commit(
        self, *, model: str = "", base_url: str = "", usage: Mapping[str, Any] | None = None,
        endpoint: str = "",
    ) -> RetryAttempt:
        attempt = self.record(
            kind="committed", model=model, base_url=base_url, endpoint=endpoint,
            reason="ok", usage=usage, will_retry=False, retry=0,
        )
        self.outcome = {
            "ok": True, "kind": "committed", "model": attempt.model,
            "endpoint": attempt.endpoint, "reason": "ok",
        }
        return attempt

    def fail(
        self, *, model: str = "", base_url: str = "", fault: str = "", reason: str = "",
        status: int | None = None, error: Any = "", denied_reason: str | None = None,
        extra_secrets: Sequence[str] = (),
    ) -> RetryAttempt:
        attempt = self.record(
            kind="failed", model=model, base_url=base_url, status=status,
            fault=fault, reason=reason, error=error, denied_reason=denied_reason,
            extra_secrets=extra_secrets,
        )
        self.outcome = {
            "ok": False, "kind": "failed", "model": attempt.model,
            "endpoint": attempt.endpoint, "fault": fault, "reason": reason,
            "status": status, "error": attempt.error,
        }
        return attempt

    # -- inspection --------------------------------------------------------
    def attempted(self) -> bool:
        return bool(self.entries)

    def retry_count(self) -> int:
        return sum(1 for item in self.entries if item.will_retry)

    def fallback_count(self) -> int:
        return sum(1 for item in self.entries if item.kind in {"fallback", "auth_fallback"})

    def stream_fallback_count(self) -> int:
        return sum(1 for item in self.entries if item.kind == "stream_fallback")

    def reasons(self) -> list[str]:
        return [item.reason for item in self.entries if item.reason and item.reason != "ok"]

    def snapshot(self) -> dict[str, Any]:
        """Detached, JSON-safe state: the shape tests and diagnostics assert on."""
        return {
            "call_id": str(self.call_id),
            "purpose": str(self.purpose),
            "model": str(self.model),
            "policy": {
                "max_retries": int(self.max_retries),
                "max_delay_s": round(float(self.max_delay_s), 6),
                "base_delay_s": DEFAULT_BASE_DELAY_S,
            },
            "attempts": [item.as_dict() for item in self.entries],
            "attempt_count": len(self.entries),
            "retries": self.retry_count(),
            "fallbacks": self.fallback_count(),
            "stream_fallbacks": self.stream_fallback_count(),
            "reasons": self.reasons(),
            "outcome": dict(self.outcome),
            "started_at": self.started_at,
            "updated_at": time.time(),
        }

    def event(self, event_type: str = "retry_state") -> dict[str, Any]:
        payload = self.snapshot()
        return {"type": str(event_type), "retry_state": payload}


# --- process registry (durable enough to assert on) -------------------------

_STATES: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_STATES_LOCK = threading.Lock()
_LAST_CALL_ID: list[str] = [""]


def record_retry_state(call_id: str, state: Mapping[str, Any]) -> dict[str, Any]:
    """Register one finished/parked ledger snapshot; bounded to 32 call ids."""
    key = str(call_id or "")
    payload = dict(state)
    with _STATES_LOCK:
        _STATES.pop(key, None)
        _STATES[key] = payload
        while len(_STATES) > _MAX_REGISTERED_STATES:
            _STATES.popitem(last=False)
        _LAST_CALL_ID[0] = key
    return payload


def get_retry_state(call_id: str) -> dict[str, Any] | None:
    with _STATES_LOCK:
        state = _STATES.get(str(call_id or ""))
        return dict(state) if state is not None else None


def latest_retry_state() -> dict[str, Any] | None:
    with _STATES_LOCK:
        if not _LAST_CALL_ID[0]:
            return None
        state = _STATES.get(_LAST_CALL_ID[0])
        return dict(state) if state is not None else None


def reset_retry_states() -> None:
    """Test seam: drop every registered snapshot."""
    with _STATES_LOCK:
        _STATES.clear()
        _LAST_CALL_ID[0] = ""