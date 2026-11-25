# Ported from NousResearch/hermes-agent@663362680b6ffa4fbffeb58f6682564239a1953b:
# agent/error_classifier.py (MIT, (c) Nous Research); Atlas keeps the
# provider-neutral taxonomy and recovery hints, with Atlas-native transport
# classification and no provider-plugin/account-tier coupling.
"""One classifier for every model-call failure in Atlas.

Two entry points, one taxonomy:

* :func:`classify_api_error` — structured :class:`ClassifiedError` carrying the
  failover reason and the recovery hints (retry / rotate credential / fallback /
  compress). The credential pool and the conversation retry loop consult these
  hints instead of re-matching strings themselves.
* :func:`classify_error` — the transport-aware ``(category, retryable, status)``
  triple consumed by ``atlas.engine.kernel.model_call`` and
  ``atlas.models.retry_ledger``. It used to live inside ``model_call`` next to a
  second, subtly different classifier; it now calls the one implementation here.

``atlas.models.retry_ledger.classify_retry_reason`` maps the categories this
module returns onto the durable ledger's retry reasons. That table is kept in
``retry_ledger`` so the ledger stays importable on its own; the mapping is
validated against :func:`retry_reason_for_category` (below) by the unit tests.

No provider brand, plugin hook or account-tier table is consulted: every rule
below is a provider-neutral HTTP status, structured error code, wire wording or
Python exception type.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Any, Mapping, Sequence

__all__ = [
    "CATEGORY_BY_REASON",
    "ClassifiedError",
    "FailoverReason",
    "POLICY_REFUSAL_REASONS",
    "TRANSIENT_REASONS",
    "classify_api_error",
    "classify_error",
    "retry_reason_for_category",
]


# ---------------------------------------------------------------------------
# Taxonomy
# ---------------------------------------------------------------------------


class FailoverReason(str, Enum):
    """Why a model call failed — determines the recovery strategy."""

    auth = "auth"  # 401/403 credential refusal — rotate/refresh
    auth_permanent = "auth_permanent"  # still refused after a refresh — abort
    billing = "billing"  # 402 or confirmed credit exhaust — rotate immediately
    quota = "quota"  # exhausted usage window/plan allowance — rotate, no blind retry
    rate_limit = "rate_limit"  # 429 throttling — back off, then rotate
    upstream_rate_limit = "upstream_rate_limit"  # aggregator's upstream 429 — key healthy
    overloaded = "overloaded"  # 503/529 provider busy — back off on the same key
    server_error = "server_error"  # 500/502 internal failure — retry
    timeout = "timeout"  # read/connect timeout — rebuild client + retry
    ssl_cert_verification = "ssl_cert_verification"  # deterministic TLS chain failure
    context_overflow = "context_overflow"  # prompt too large — compress, not failover
    payload_too_large = "payload_too_large"  # 413 request body cap — compress
    image_too_large = "image_too_large"  # per-image limit — shrink and retry
    image_corrupt = "image_corrupt"  # undecodable image bytes — strip and retry
    model_not_found = "model_not_found"  # 404 / unknown slug — fall back
    model_entitlement = "model_entitlement"  # account cannot use this model — rotate
    content_blocked = "content_blocked"  # provider safety filter — deterministic
    guardrail_blocked = "guardrail_blocked"  # aggregator guardrail — account setting
    format_error = "format_error"  # 400 malformed request — fall back
    role_alternation = "role_alternation"  # strict template rejected same-role runs
    multimodal_tool_content_unsupported = "multimodal_tool_content_unsupported"
    reasoning_mandatory = "reasoning_mandatory"  # route refuses a reasoning disable
    thinking_signature = "thinking_signature"  # thinking/encrypted replay rejected
    invalid_encrypted_content = "invalid_encrypted_content"  # Responses replay blob
    network = "network"  # connect/DNS/TLS-stream transport failure
    unknown = "unknown"  # unclassifiable — bounded retry with backoff


#: Verdicts the provider is expected to recover from on its own.
TRANSIENT_REASONS = frozenset({
    FailoverReason.timeout, FailoverReason.overloaded, FailoverReason.server_error,
    FailoverReason.network,
})
#: A refusal of the request's content or data policy: no resend changes it.
POLICY_REFUSAL_REASONS = frozenset({
    FailoverReason.content_blocked, FailoverReason.guardrail_blocked,
})


@dataclass(frozen=True)
class ClassifiedError:
    """Structured classification of one model-call failure.

    The first six fields keep the pre-HPACK-04 positional contract (existing
    callers construct and read them in this order). ``error_context`` carries
    facts only the recovery layer reads and never contains a credential.
    """

    reason: FailoverReason
    status_code: int | None = None
    retryable: bool = False
    should_fallback: bool = False
    should_compress: bool = False
    message: str = ""
    should_rotate_credential: bool = False
    error_context: dict[str, Any] = field(default_factory=dict)

    @property
    def is_auth(self) -> bool:
        return self.reason in {FailoverReason.auth, FailoverReason.auth_permanent}

    @property
    def billing_unverified(self) -> bool:
        """``billing`` verdict resting on an ambiguous body (content-filter twin)."""
        return bool(self.error_context.get("billing_unverified"))

    @property
    def model_scoped(self) -> bool:
        """Failure benches only ``(credential, model)``, not the whole credential."""
        return bool(self.error_context.get("model_scoped"))

    @property
    def retry_after_s(self) -> float | None:
        value = self.error_context.get("retry_after_s")
        return float(value) if isinstance(value, (int, float)) else None


# ---------------------------------------------------------------------------
# Pattern tables (lowercased substrings unless noted)
# ---------------------------------------------------------------------------

_BILLING_PATTERNS = (
    "insufficient credits", "insufficient_quota", "insufficient balance", "credit balance",
    "credits exhausted", "credits have been exhausted", "requires available credits",
    "account balance is too low", "no usable credits", "top up your credits", "payment required",
    "billing hard limit", "hard billing limit", "exceeded your current quota",
    "account is deactivated", "plan does not include", "out of extra usage", "out of funds",
    "run out of funds", "balance_depleted", "insufficient funds", "can only afford",
    "budget limit exceeded", "spending limit", "spend limit", "key limit exceeded",
    "model_not_supported_on_free_tier", "not available on the free tier",
    "isn't available on the free tier", "requires a subscription", "upgrade for access",
)
_UNVERIFIED_BILLING_PATTERNS = ("out of extra usage",)
_LONG_QUOTA_WINDOW_PATTERNS = (
    "tokens per day", "daily limit", "daily quota", "weekly usage limit", "weekly limit",
    "reached your session usage limit", "usage limit", "quota exceeded", "quota_exceeded",
    "upgrade for higher limits", "resource exhausted", "resource_exhausted",
)
_ACCOUNT_WALL_PATTERNS = _BILLING_PATTERNS + _LONG_QUOTA_WINDOW_PATTERNS

_BILLING_ERROR_CODES = frozenset({
    "insufficient_quota", "billing_not_active", "payment_required", "insufficient_credits",
    "no_usable_credits", "balance_depleted", "model_not_supported_on_free_tier",
    "member_spend_cap_exceeded", "terminal_quota_exhausted", "credit_balance_exhausted",
    "organization_spend_limit_exceeded", "organization_usage_limit_exceeded",
    "project_spend_limit_exceeded", "usage_limit_reached",
})

_RATE_LIMIT_PATTERNS = (
    "rate limit", "rate_limit", "too many requests", "throttled", "requests per minute",
    "tokens per minute", "requests per day", "try again in", "please retry after",
    "resource exhausted", "resource_exhausted", "resource-exhausted", "rate increased too quickly",
    "throttlingexception", "too many concurrent requests", "servicequotaexceededexception",
    "throttling", "slow_down",
)
_RATE_LIMIT_ERROR_CODES = frozenset({
    "resource_exhausted", "throttled", "rate_limit_exceeded", "rate_limit_error",
    "servicequotaexceededexception", "throttlingexception",
})
_USAGE_LIMIT_TRANSIENT_SIGNALS = (
    "try again", "retry", "resets at", "reset in", "resets in", "reset after", "available in",
    "wait", "requests remaining", "periodic", "window", "per minute", "per second",
)

_OVERLOADED_PATTERNS = (
    "overloaded", "temporarily overloaded", "service is temporarily overloaded",
    "server is overloaded", "server overloaded", "server_overload", "service overloaded",
    "upstream overloaded", "currently overloaded", "at capacity", "over capacity",
    "upstream model provider is temporarily unavailable",
)

_MEMORY_CEILING_PATTERNS = (
    "memory guard", "memory limit exceeded", "memory ceiling", "out of memory",
    "insufficient memory", "prefill would require", "predicted peak would",
    "prefill safety cap",
)
_MEMORY_CEILING_ERROR_CODES = frozenset({
    "prefill_memory_exceeded", "prefill_memory_aborted", "omlx_prefill_memory_exceeded",
})

_CONTEXT_OVERFLOW_PATTERNS = (
    "context length", "context size", "maximum context", "token limit", "too many tokens",
    "reduce the length", "exceeds the limit", "context window", "prompt is too long",
    "prompt exceeds max length", "max_tokens", "maximum number of tokens",
    "exceeds the max_model_len", "max_model_len", "prompt length", "input is too long",
    "maximum model length", "context length exceeded", "truncating input",
    "tokens in request more than max tokens allowed", "max input token",
    "exceeds the maximum number of input tokens", "maximum allowed input length",
)
_CONTEXT_OVERFLOW_ERROR_CODES = frozenset({
    "context_length_exceeded", "context_window_exceeded", "max_tokens_exceeded",
    "context_length_error", "request_too_large",
})

_PAYLOAD_TOO_LARGE_PATTERNS = (
    "request entity too large", "payload too large", "error code: 413", "request_too_large",
    "request exceeds the maximum size",
)
_BYTE_SIZE_SUBJECT = re.compile(
    r"(?<!response )\b(?:(?:request ?size|(?:request )?(?:body|payload) size)(?: is)? "
    r"(?:exceed|too large|too big)|request body(?: is)? too large|(?:request )?payload(?: is)? "
    r"too large)"
)
_BYTE_SIZE_OVERFLOW = re.compile(r"exceed|too large|too big")

_IMAGE_TOO_LARGE_PATTERNS = (
    "image exceeds", "image too large", "image_too_large", "image size exceeds",
    "image dimensions exceed", "dimensions exceed max allowed size", "media exceeds",
    "media too large", "patches after processing", "make sure your payload is below",
    "streamreadconstraints.getmaxstringlength",
)
_IMAGE_CORRUPT_PATTERNS = (
    "invalid png image", "invalid jpeg image",
    "base64 string of provided image cannot be decoded",
    "downloaded response does not contain a valid jpg, png, webp, or ico image",
)
_MULTIMODAL_TOOL_CONTENT_PATTERNS = (
    "text is not set", "tool message content must be a string", "tool content must be a string",
    "tool message must be a string", "expected string, got list", "expected string, got array",
    "tool_call.content must be string", "tool.content.str", "input should be a valid string",
    "chatcompletionrequesttoolmessagecontent",
)

_ROLE_ALTERNATION_PATTERNS = (
    "roles must alternate", "role must alternate", "must alternate between",
    "consecutive user messages", "consecutive messages with the same role",
    "consecutive messages of the same role", "same role in a row",
    "multiple user messages in a row", "adjacent messages with the same role",
)
_MALFORMED_TOOL_ARGS_PATTERNS = (
    "invalid tool call arguments", "invalid tool_call arguments", "invalid tool_calls arguments",
    "invalid function call arguments", "invalid function_call arguments",
    "tool call arguments are invalid", "tool_call arguments are invalid",
)
_REQUEST_VALIDATION_PATTERNS = (
    "unknown parameter", "unsupported parameter", "unrecognized request argument",
    "invalid_request_error", "unknown_parameter", "unsupported_parameter",
)
_INVALID_MESSAGE_BODY_PATTERNS = (
    "must have non-empty content", "messages must have non-empty", "invalid_request_body",
    "text content blocks must be non-empty", "content field is required",
    "messages: at least one message is required", "no user query found",
)

_MODEL_NOT_FOUND_PATTERNS = (
    "is not a valid model", "invalid model", "model not found", "model_not_found",
    "does not exist", "no such model", "unknown model", "unsupported model",
    "model_not_available", "invalid_model",
)
_MODEL_ENTITLEMENT_MARKERS = (
    "model is not supported when using codex with a chatgpt account",
    "is not supported for this account",
    "is not supported when using",
    "does not support this model",
    "your account is not entitled",
    "not entitled to use this model",
)

_AUTH_PATTERNS = (
    "invalid api key", "invalid_api_key", "gateway_auth_failed", "authentication",
    "unauthorized", "error code: 401", "forbidden", "invalid token", "token expired",
    "token revoked", "access denied", "permission_denied", "authentication failed",
)

_CONTENT_BLOCKED_PATTERNS = (
    "flagged for possible cybersecurity risk", "trusted access for cyber",
    "violates our usage policies", "violates openai's usage policies",
    "your request was flagged by", "prompt was flagged by our safety",
    "responses cannot be generated due to safety", "content_filter",
    "responsibleaipolicyviolation", "new_sensitive", "content exists risk",
    "data may contain inappropriate content", "data_inspection_failed",
    "content policy", "safety filter", "content was blocked", "moderation_blocked",
    "blocked by policy",
)
_GUARDRAIL_PATTERNS = ("prompt injection patterns detected", "guardrail")

_THINKING_MUTATION_WORDS = ("signature", "cannot be modified", "must remain as they were")
_REASONING_MANDATORY_PATTERN = "reasoning is mandatory"
_REASONING_FIELD_TOKEN = re.compile(
    r"(?<![\w\-/])(?:reasoning_effort|thinking_config|thinking_budget|enable_thinking"
    r"|thinkingconfig|thinkingbudget|reasoning|thinking|think)(?![\w\-/])(?!\s+models?\b)"
)
_REASONING_PARAM_REJECTION = re.compile(
    r"""['"]param['"]\s*:\s*['"](?:reasoning(?:[._]effort)?|thinking(?:_config|_budget)?"""
    r"""|enable_thinking)['"]|invalid_reasoning_effort"""
)
_UNSUPPORTED_PARAM_MARKERS = (
    "unsupported parameter", "unsupported_parameter", "not supported", "does not support",
    "doesn't support", "is deprecated for this model", "unknown parameter",
    "unrecognized request argument", "unrecognized parameter", "invalid parameter",
    "extra inputs are not permitted", "invalid option: expected one of",
)

_UPSTREAM_BLOCKED_PATTERNS = (
    "your request was blocked", "request blocked", "sorry, you have been blocked",
    "enable javascript and cookies to continue", "cdn-cgi/challenge-platform",
    "cf-browser-verification", "challenge-error-text", "__cf_chl", "cf-error-details",
    "attention required! | cloudflare",
)
_UPSTREAM_RATE_LIMIT_MESSAGE = "provider returned error"

_SSL_CERT_VERIFY_PATTERNS = (
    "certificate verify failed", "certificate_verify_failed",
    "unable to get local issuer certificate", "self-signed certificate",
    "self signed certificate", "certificate has expired",
    "hostname mismatch, certificate is not valid", "unable to verify the first certificate",
)
_SSL_TRANSIENT_PATTERNS = (
    "bad record mac", "ssl alert", "tls alert", "ssl handshake failure", "tlsv1 alert",
    "sslv3 alert", "bad_record_mac", "ssl_alert", "tls_alert", "[ssl:",
)

_TIMEOUT_MESSAGE_PATTERNS = (
    "timed out", "turn timed out", "request timed out", "deadline exceeded",
    "operation timed out", "upstream timed out",
)
_CONNECTION_MESSAGE_PATTERNS = (
    "connection refused", "econnrefused", "no route to host", "network is unreachable",
    "network unreachable", "name or service not known", "temporary failure in name resolution",
    "nodename nor servname provided", "getaddrinfo failed", "getaddrinfo enotfound", "eai_again",
    "fetch failed", "failed to fetch", "upstream connect error",
)
_SERVER_DISCONNECT_PATTERNS = (
    "server disconnected", "peer closed connection", "connection reset by peer",
    "connection was closed", "network connection lost", "unexpected eof",
    "incomplete chunked read",
)
_PREMATURE_CLOSE_PATTERNS = (
    "connection reset", "response ended prematurely", "remoteprotocolerror",
    "localprotocolerror",
)
_TRANSPORT_ERROR_TYPES = frozenset({
    "ReadTimeout", "ConnectTimeout", "PoolTimeout", "ConnectError", "RemoteProtocolError",
    "ConnectionError", "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError",
    "TimeoutError", "ReadError", "ServerDisconnectedError", "SSLError", "SSLZeroReturnError",
    "SSLWantReadError", "SSLWantWriteError", "SSLEOFError", "SSLSyscallError",
    "APIConnectionError", "APITimeoutError",
})
_TRANSPORT_TYPE_MARKERS = ("Connection", "Timeout", "DNS", "SSL")

_BYTE_SIZE_REQUEST_WORDS = {"request", "requestsize", "byte", "bytes"}


# ---------------------------------------------------------------------------
# Verdict table
# ---------------------------------------------------------------------------

_Verdict = dict[str, Any]


def _v(reason: FailoverReason, **hints: Any) -> _Verdict:
    return {"reason": reason, **hints}


_V_BILLING = _v(FailoverReason.billing, retryable=False, should_fallback=True,
                should_rotate_credential=True)
_V_QUOTA = _v(FailoverReason.quota, retryable=False, should_fallback=True,
              should_rotate_credential=True)
_V_AUTH = _v(FailoverReason.auth, retryable=False, should_fallback=True,
             should_rotate_credential=True)
_V_RATE_LIMIT = _v(FailoverReason.rate_limit, retryable=True, should_fallback=True,
                   should_rotate_credential=True,
                   error_context={"model_scoped": True})
_V_UPSTREAM_RATE_LIMIT = _v(FailoverReason.upstream_rate_limit, retryable=True,
                            should_fallback=True)
_V_OVERLOADED = _v(FailoverReason.overloaded, retryable=True, should_fallback=True)
_V_SERVER_ERROR = _v(FailoverReason.server_error, retryable=True, should_fallback=True)
_V_TIMEOUT = _v(FailoverReason.timeout, retryable=True, should_fallback=True)
_V_NETWORK = _v(FailoverReason.network, retryable=True, should_fallback=True)
_V_SSL_CERT = _v(FailoverReason.ssl_cert_verification, retryable=False, should_fallback=True)
_V_CONTEXT_OVERFLOW = _v(FailoverReason.context_overflow, retryable=False, should_compress=True)
_V_PAYLOAD_TOO_LARGE = _v(FailoverReason.payload_too_large, retryable=False,
                          should_compress=True)
_V_IMAGE_TOO_LARGE = _v(FailoverReason.image_too_large, retryable=True)
_V_IMAGE_CORRUPT = _v(FailoverReason.image_corrupt, retryable=True)
_V_MULTIMODAL = _v(FailoverReason.multimodal_tool_content_unsupported, retryable=True)
_V_INVALID_ENCRYPTED = _v(FailoverReason.invalid_encrypted_content, retryable=True)
_V_THINKING_SIGNATURE = _v(FailoverReason.thinking_signature, retryable=True)
_V_REASONING_MANDATORY = _v(FailoverReason.reasoning_mandatory, retryable=True)
_V_MODEL_NOT_FOUND = _v(FailoverReason.model_not_found, retryable=False,
                        should_fallback=True)
_V_MODEL_ENTITLEMENT = _v(FailoverReason.model_entitlement, retryable=False,
                          should_fallback=True, should_rotate_credential=True,
                          error_context={"model_scoped": True})
_V_CONTENT_BLOCKED = _v(FailoverReason.content_blocked, retryable=False)
_V_GUARDRAIL_BLOCKED = _v(FailoverReason.guardrail_blocked, retryable=False)
_V_FORMAT_ERROR = _v(FailoverReason.format_error, retryable=False, should_fallback=True)
_V_ROLE_ALTERNATION = _v(FailoverReason.role_alternation, retryable=False,
                         should_fallback=True)
_V_UNKNOWN = _v(FailoverReason.unknown, retryable=True)


def _billing_hints(text: str) -> _Verdict:
    """Billing verdict carrying the ambiguous-body marker when applicable."""
    if any(pattern in text for pattern in _UNVERIFIED_BILLING_PATTERNS):
        return {**_V_BILLING, "error_context": {"billing_unverified": True}}
    return _V_BILLING


def _wall_verdict(text: str) -> _Verdict:
    """An account wall: ``billing`` for credit/payment exhaustion, ``quota`` for a
    named usage window (daily/weekly/session limits). Both bench the credential."""
    if any(pattern in text for pattern in _BILLING_PATTERNS):
        return _billing_hints(text)
    return _V_QUOTA


# ---------------------------------------------------------------------------
# Classification helpers
# ---------------------------------------------------------------------------


def _get(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def _safe_int(value: Any) -> int | None:
    try:
        numeric = int(value)
    except (TypeError, ValueError):
        return None
    return numeric if 100 <= numeric < 600 else None


def _from_chain(error: BaseException, pick: Any, default: Any) -> Any:
    """First non-None ``pick(exc)`` over the error and its cause/context chain."""
    current: Any = error
    seen: set[int] = set()
    for _ in range(5):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        found = pick(current)
        if found is not None:
            return found
        current = _get(current, "__cause__") or _get(current, "__context__")
    return default


def _status_of(exc: Any) -> int | None:
    for key in ("status_code", "status", "http_status"):
        status = _safe_int(_get(exc, key))
        if status is not None:
            return status
    response = _get(exc, "response")
    for key in ("status_code", "status"):
        status = _safe_int(_get(response, key))
        if status is not None:
            return status
    return None


def _extract_status(error: BaseException) -> int | None:
    status = _from_chain(error, _status_of, None)
    if status is None:
        body = _from_chain(error, _body_of, {})
        if isinstance(body, Mapping):
            err = body.get("error") if isinstance(body.get("error"), Mapping) else body
            for key in ("status_code", "status", "http_status", "code"):
                status = _safe_int(err.get(key) if isinstance(err, Mapping) else None)
                if status is not None:
                    return status
    return status


def _body_of(exc: Any) -> dict[str, Any] | None:
    body = _get(exc, "body")
    if isinstance(body, Mapping):
        return dict(body)
    response = _get(exc, "response")
    try:
        payload = response.json() if response is not None else None
    except (AttributeError, ValueError, TypeError, RuntimeError):
        return None
    return dict(payload) if isinstance(payload, Mapping) else None


def _extract_body(error: BaseException) -> dict[str, Any]:
    return _from_chain(error, _body_of, {})


def _headers_of(exc: Any) -> Any:
    headers = _get(exc, "headers")
    if headers is not None and hasattr(headers, "get"):
        return headers
    response = _get(exc, "response")
    headers = _get(response, "headers")
    return headers if headers is not None and hasattr(headers, "get") else None


def _extract_headers(error: BaseException) -> Any:
    return _from_chain(error, _headers_of, None)


def _extract_code(body: Mapping[str, Any]) -> str:
    if not isinstance(body, Mapping):
        return ""
    err = body.get("error") if isinstance(body.get("error"), Mapping) else body
    for key in ("code", "type", "error_code", "status"):
        value = err.get(key) if isinstance(err, Mapping) else None
        if isinstance(value, str) and value.strip() and value.strip() != "400":
            return value.strip().lower()
        if isinstance(value, int) and not isinstance(value, bool):
            continue
    for key in ("code", "error_code", "errorCode"):
        value = body.get(key)
        if isinstance(value, (str, int)) and str(value).strip() not in {"", "400"}:
            return str(value).strip().lower()
    return ""


def _build_text(error: BaseException, body: Mapping[str, Any]) -> str:
    parts: list[str] = [str(error)]
    parts.append(type(error).__name__)
    message = _get(error, "message")
    if message is not None:
        parts.append(str(message))
    if body:
        try:
            parts.append(json.dumps(body, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            parts.append(str(body))
    response = _get(error, "response")
    try:
        response_text = _get(response, "text")
    except (AttributeError, ValueError, TypeError, RuntimeError):
        response_text = None
    if response_text:
        parts.append(str(response_text))
    return " ".join(parts).lower()


def _first_match(text: str, rules: Sequence[tuple[Sequence[str], Any]]) -> _Verdict | None:
    for patterns, verdict in rules:
        if any(pattern in text for pattern in patterns):
            return verdict(text) if callable(verdict) else verdict
    return None


def _has_usage_limit_transient_signal(text: str, body: Mapping[str, Any], headers: Any) -> bool:
    if any(pattern in text for pattern in _USAGE_LIMIT_TRANSIENT_SIGNALS):
        return True
    payloads = [body, body.get("error") if isinstance(body.get("error"), Mapping) else None]
    for payload in payloads:
        if isinstance(payload, Mapping) and any(
            payload.get(key) not in (None, "")
            for key in ("resets_in_seconds", "resets_at", "reset_at", "retry_after")
        ):
            return True
    if headers is not None:
        return any(headers.get(name) not in (None, "") for name in (
            "retry-after", "Retry-After", "x-ratelimit-reset", "X-RateLimit-Reset",
        ))
    return False


_RETRY_AFTER_TEXT = re.compile(
    r"(?:retry|try again)\s*(?:after|in)?\s*(\d+(?:\.\d+)?)\s*(s|ms|seconds?|minutes?|m\b)",
    re.IGNORECASE,
)


def _retry_after_seconds(error: BaseException, body: Mapping[str, Any], headers: Any) -> float | None:
    """Seconds until the provider window reopens; never a credential or a raw header dump."""
    attribute = _get(error, "retry_after_seconds")
    if isinstance(attribute, (int, float)):
        return max(0.0, float(attribute))
    payloads = [body, body.get("error") if isinstance(body.get("error"), Mapping) else None]
    for payload in payloads:
        if not isinstance(payload, Mapping):
            continue
        for key in ("resets_in_seconds", "retry_after", "resets_in"):
            value = payload.get(key)
            if isinstance(value, bool) or value in (None, ""):
                continue
            try:
                return max(0.0, float(value))
            except (TypeError, ValueError):
                continue
        for key in ("reset_at", "resets_at", "retry_until"):
            value = payload.get(key)
            if isinstance(value, bool) or value in (None, ""):
                continue
            try:
                numeric = float(value)
                return max(0.0, (numeric / 1000.0 if numeric > 1_000_000_000_000 else numeric)
                           - datetime.now(tz=timezone.utc).timestamp())
            except (TypeError, ValueError):
                try:
                    return max(0.0, datetime.fromisoformat(
                        str(value).replace("Z", "+00:00")).timestamp()
                        - datetime.now(tz=timezone.utc).timestamp())
                except ValueError:
                    continue
    if headers is not None:
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw not in (None, ""):
            try:
                return max(0.0, float(raw))
            except (TypeError, ValueError):
                try:
                    when = parsedate_to_datetime(str(raw))
                    if when.tzinfo is None:
                        when = when.replace(tzinfo=timezone.utc)
                    return max(0.0, when.timestamp() - datetime.now(tz=timezone.utc).timestamp())
                except (TypeError, ValueError, IndexError, OverflowError):
                    pass
    match = _RETRY_AFTER_TEXT.search(str(error))
    if match:
        try:
            value = float(match.group(1))
        except (TypeError, ValueError, OverflowError):
            return None
        unit = match.group(2).lower()
        return max(0.0, value / 1000.0 if unit == "ms" else
                   value * 60.0 if unit.startswith("m") else value)
    return None


def _is_byte_size_limit_message(text: str) -> bool:
    if not _BYTE_SIZE_OVERFLOW.search(text) or re.search(r"\btokens?\b", text):
        return False
    if _BYTE_SIZE_SUBJECT.search(text):
        return True
    content_length = "content length" in text or "content-length" in text
    return content_length and bool(
        _BYTE_SIZE_REQUEST_WORDS & set(re.split(r"[^a-z0-9_]+", text)))


def _is_anthropic_thinking_rejection(text: str) -> bool:
    return "thinking" in text and (
        any(word in text for word in _THINKING_MUTATION_WORDS)
        or ("redacted_thinking" in text and "invalid" in text)
    )


def _is_reasoning_field_rejection(text: str) -> bool:
    if _REASONING_PARAM_REJECTION.search(text):
        return True
    token = _REASONING_FIELD_TOKEN.search(text)
    if token is None:
        return False
    near = text[max(0, token.start() - 32):token.end() + 32]
    return "unsupported" in near or any(marker in text for marker in _UNSUPPORTED_PARAM_MARKERS)


def _account_gates_model(text: str) -> bool:
    return any(marker in text for marker in _MODEL_ENTITLEMENT_MARKERS)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


def _special_case(text: str, code: str) -> _Verdict | None:
    """Deterministic, status-independent shapes checked before the status rules."""
    if any(pattern in text for pattern in _GUARDRAIL_PATTERNS):
        return _V_GUARDRAIL_BLOCKED
    if any(pattern in text for pattern in _CONTENT_BLOCKED_PATTERNS):
        return _V_CONTENT_BLOCKED
    if "thinking_signature_invalid" in text or "invalid_encrypted_content" in text or (
        "encrypted content" in text and (
            "could not be verified" in text or "could not be decrypted" in text
            or "was not issued to this caller" in text
            or "encrypted content could not be decrypted or parsed" in text
        )
    ):
        return _V_INVALID_ENCRYPTED
    if _is_anthropic_thinking_rejection(text):
        return _V_THINKING_SIGNATURE
    if _REASONING_MANDATORY_PATTERN in text or (
        _REASONING_FIELD_TOKEN.search(text) and any(
            marker in text for marker in ("mandatory", "cannot be disabled", "must be enabled"))):
        return _V_REASONING_MANDATORY
    if any(pattern in text for pattern in _ROLE_ALTERNATION_PATTERNS):
        return _V_ROLE_ALTERNATION
    verdict = _first_match(text, (
        (_MULTIMODAL_TOOL_CONTENT_PATTERNS, _V_MULTIMODAL),
        (_IMAGE_CORRUPT_PATTERNS, _V_IMAGE_CORRUPT),
        (_IMAGE_TOO_LARGE_PATTERNS, _V_IMAGE_TOO_LARGE),
    ))
    if verdict is not None:
        return verdict
    if _account_gates_model(text):
        return _V_MODEL_ENTITLEMENT
    if any(pattern in text for pattern in _SSL_CERT_VERIFY_PATTERNS):
        return _V_SSL_CERT
    return None


def _classify_402(text: str, body: Mapping[str, Any], headers: Any) -> _Verdict:
    transient = any(pattern in text for pattern in _USAGE_LIMIT_TRANSIENT_SIGNALS)
    return _V_RATE_LIMIT if transient else _billing_hints(text)


def _classify_400(text: str, code: str, body: Mapping[str, Any]) -> _Verdict:
    if _is_byte_size_limit_message(text):
        return _V_PAYLOAD_TOO_LARGE
    if any(pattern in text for pattern in _MALFORMED_TOOL_ARGS_PATTERNS):
        return _V_FORMAT_ERROR
    # A reasoning-control rejection must beat request-validation: both carry
    # "unsupported"/"not supported" wording, but this recovery keeps the field
    # (drop the disable) instead of aborting as a malformed request.
    if _is_reasoning_field_rejection(text):
        return _V_REASONING_MANDATORY
    if any(pattern in text for pattern in _REQUEST_VALIDATION_PATTERNS) or (
        code in {"unknown_parameter", "unsupported_parameter"}
    ):
        return _V_FORMAT_ERROR
    if any(pattern in text for pattern in _INVALID_MESSAGE_BODY_PATTERNS):
        return _V_FORMAT_ERROR
    if code in _MEMORY_CEILING_ERROR_CODES:
        return _V_OVERLOADED
    if any(pattern in text for pattern in _MODEL_NOT_FOUND_PATTERNS):
        return _V_MODEL_NOT_FOUND
    if any(pattern in text for pattern in _CONTEXT_OVERFLOW_PATTERNS):
        return _V_CONTEXT_OVERFLOW
    if any(pattern in text for pattern in _MODEL_ENTITLEMENT_MARKERS):
        return _V_MODEL_ENTITLEMENT
    if any(pattern in text for pattern in _ACCOUNT_WALL_PATTERNS):
        return _wall_verdict(text)
    return _V_FORMAT_ERROR


def _is_upstream_wrapped(body: Mapping[str, Any]) -> bool:
    """An aggregator's "Provider returned error" wrapper: the key is healthy."""
    error = body.get("error") if isinstance(body, Mapping) else None
    if not isinstance(error, Mapping):
        return False
    if str(error.get("message") or "").strip().lower() != _UPSTREAM_RATE_LIMIT_MESSAGE:
        return False
    metadata = error.get("metadata")
    return isinstance(metadata, Mapping) and (
        "raw" in metadata or "provider_name" in metadata)


def _by_status(
    status: int | None, text: str, code: str, body: Mapping[str, Any], headers: Any,
) -> _Verdict | None:
    if status is None:
        return None
    if status == 400:
        return _classify_400(text, code, body)
    if status == 401:
        return _V_AUTH
    if status == 402:
        return _classify_402(text, body, headers)
    if status == 403:
        if code in _BILLING_ERROR_CODES or any(
            pattern in text for pattern in _ACCOUNT_WALL_PATTERNS
        ):
            return _wall_verdict(text)
        if any(pattern in text for pattern in _UPSTREAM_BLOCKED_PATTERNS):
            return _v(FailoverReason.unknown, retryable=False, should_fallback=True)
        return _V_AUTH
    if status == 404:
        if code in _BILLING_ERROR_CODES or any(
            pattern in text for pattern in _ACCOUNT_WALL_PATTERNS
        ):
            return _wall_verdict(text)
        return _V_MODEL_NOT_FOUND
    if status in {408, 425}:
        return _V_TIMEOUT
    if status == 409:
        return _V_SERVER_ERROR
    if status == 413:
        return _V_PAYLOAD_TOO_LARGE
    if status == 422:
        return _V_FORMAT_ERROR
    if status == 429:
        if code in _BILLING_ERROR_CODES or code in {"usage_limit_reached", "quota_exhausted"}:
            return _billing_hints(text)
        if _is_upstream_wrapped(body):
            # Aggregator-wrapped upstream 429: fall back, but the key is healthy.
            return _V_UPSTREAM_RATE_LIMIT
        transient = _has_usage_limit_transient_signal(text, body, headers)
        wall = any(pattern in text for pattern in _BILLING_PATTERNS) or any(
            pattern in text for pattern in _LONG_QUOTA_WINDOW_PATTERNS)
        if wall and not transient:
            # A quota/billing wall surfaced as 429 is not a throttle.
            return _wall_verdict(text)
        return _V_RATE_LIMIT
    if status in {500, 502}:
        verdict = _first_match(text, (
            (_MEMORY_CEILING_PATTERNS, _V_OVERLOADED),
            (_CONTEXT_OVERFLOW_PATTERNS, _V_CONTEXT_OVERFLOW),
        ))
        return verdict or _V_SERVER_ERROR
    if status in {503, 529}:
        verdict = _first_match(text, (
            (_MEMORY_CEILING_PATTERNS, _V_OVERLOADED),
            (_CONTEXT_OVERFLOW_PATTERNS, _V_CONTEXT_OVERFLOW),
        ))
        return verdict or _V_OVERLOADED
    if 500 <= status < 600:
        return _V_SERVER_ERROR
    if 400 <= status < 500:
        return _V_FORMAT_ERROR
    return None


def _by_code(code: str, text: str) -> _Verdict | None:
    if not code:
        return None
    if code in _BILLING_ERROR_CODES:
        return _billing_hints(text)
    if code in _RATE_LIMIT_ERROR_CODES:
        return _V_RATE_LIMIT
    if code in {"model_not_found", "model_not_available", "invalid_model"}:
        return _V_MODEL_NOT_FOUND
    if code in _CONTEXT_OVERFLOW_ERROR_CODES:
        return _V_CONTEXT_OVERFLOW
    if code in _MEMORY_CEILING_ERROR_CODES:
        return _V_OVERLOADED
    if code in {"invalid_encrypted_content", "thinking_signature_invalid"}:
        return _V_INVALID_ENCRYPTED
    if code == "model_not_supported_on_free_tier":
        return _billing_hints(text)
    return None


def _by_message(text: str) -> _Verdict | None:
    head = _first_match(text, (
        (_MEMORY_CEILING_PATTERNS, _V_OVERLOADED),
        (_PAYLOAD_TOO_LARGE_PATTERNS, _V_PAYLOAD_TOO_LARGE),
    ))
    if head is not None:
        return head
    if _is_byte_size_limit_message(text):
        return _V_PAYLOAD_TOO_LARGE
    if any(pattern in text for pattern in _LONG_QUOTA_WINDOW_PATTERNS):
        return _V_RATE_LIMIT if any(
            signal in text for signal in _USAGE_LIMIT_TRANSIENT_SIGNALS
        ) else _V_QUOTA
    tail = _first_match(text, (
        (_OVERLOADED_PATTERNS, _V_OVERLOADED),
        (_ACCOUNT_WALL_PATTERNS, lambda value: _wall_verdict(value)),
        (_RATE_LIMIT_PATTERNS, _V_RATE_LIMIT),
        (_CONTEXT_OVERFLOW_PATTERNS, _V_CONTEXT_OVERFLOW),
        (_AUTH_PATTERNS, _V_AUTH),
        (_MODEL_NOT_FOUND_PATTERNS, _V_MODEL_NOT_FOUND),
        (_TIMEOUT_MESSAGE_PATTERNS, _V_TIMEOUT),
        (_CONNECTION_MESSAGE_PATTERNS, _V_NETWORK),
        (_UPSTREAM_BLOCKED_PATTERNS, _v(FailoverReason.unknown, retryable=False,
                                        should_fallback=True)),
    ))
    return tail


def _by_transport(error: BaseException, text: str, status: int | None) -> _Verdict | None:
    if any(pattern in text for pattern in _SSL_TRANSIENT_PATTERNS) and not any(
        pattern in text for pattern in _SSL_CERT_VERIFY_PATTERNS
    ):
        return _V_TIMEOUT
    if status is None and any(pattern in text for pattern in _SERVER_DISCONNECT_PATTERNS):
        return _V_NETWORK
    if status is None and any(pattern in text for pattern in _PREMATURE_CLOSE_PATTERNS):
        return _V_NETWORK
    name = type(error).__name__
    if name in _TRANSPORT_ERROR_TYPES or any(
        marker in name for marker in _TRANSPORT_TYPE_MARKERS
    ) or isinstance(error, (TimeoutError, ConnectionError, OSError)):
        return _V_NETWORK
    return None


def _shape_context(
    verdict: _Verdict, *, status: int | None, body: Mapping[str, Any], headers: Any,
    error: BaseException, text: str,
) -> dict[str, Any]:
    """Facts the credential pool / retry loop reads; never a credential."""
    context = dict(verdict.get("error_context") or {})
    retry_after = _retry_after_seconds(error, body, headers)
    if retry_after is not None:
        context["retry_after_s"] = float(retry_after)
    reason = verdict["reason"]
    if reason == FailoverReason.rate_limit:
        context.setdefault("model_scoped", True)
    elif reason in {FailoverReason.billing, FailoverReason.quota}:
        context["model_scoped"] = False
    elif reason == FailoverReason.model_entitlement:
        context.setdefault("model_scoped", True)
    if reason in {FailoverReason.billing, FailoverReason.quota} and any(
        pattern in text for pattern in _UNVERIFIED_BILLING_PATTERNS
    ):
        context.setdefault("billing_unverified", True)
    return context


def classify_api_error(
    error: Exception,
    *,
    provider: str = "",
    model: str = "",
    approx_tokens: int = 0,
    context_length: int = 200_000,
    num_messages: int = 0,
    base_url: str = "",
    api_key: Any = None,
) -> ClassifiedError:
    """Classify one provider or transport error into a recovery recommendation.

    ``provider``/``model``/``base_url`` are accepted for call-site compatibility
    and never influence the verdict (no per-brand rule tables). ``approx_tokens``
    and ``num_messages`` let a bare 4xx/5xx on an already-large session read as
    context overflow instead of an opaque format error. ``api_key`` is accepted
    and ignored: it must never be recorded in the returned context.
    """
    del provider, base_url, api_key
    status = _extract_status(error)
    body = _extract_body(error)
    text = _build_text(error, body)
    code = _extract_code(body)
    headers = _extract_headers(error)

    verdict = _special_case(text, code)
    if verdict is None:
        verdict = _by_status(status, text, code, body, headers)
    if verdict is None:
        verdict = _by_code(code, text)
    if verdict is None:
        verdict = _by_message(text)
    if verdict is None:
        verdict = _by_transport(error, text, status)
    if verdict is None and status is not None and 400 <= status < 500 and (
        approx_tokens > context_length * 0.4 or num_messages > 80
    ):
        verdict = _V_CONTEXT_OVERFLOW
    if verdict is None:
        verdict = _V_UNKNOWN

    context = _shape_context(
        verdict, status=status, body=body, headers=headers, error=error, text=text,
    )
    return ClassifiedError(
        reason=verdict["reason"],
        status_code=status,
        retryable=bool(verdict.get("retryable", False)),
        should_fallback=bool(verdict.get("should_fallback", False)),
        should_compress=bool(verdict.get("should_compress", False)),
        message=_extract_message(error, body),
        should_rotate_credential=bool(verdict.get("should_rotate_credential", False)),
        error_context=context,
    )


def _extract_message(error: Exception, body: Mapping[str, Any]) -> str:
    if isinstance(body, Mapping):
        err = body.get("error") if isinstance(body.get("error"), Mapping) else body
        for holder in (err, body):
            if isinstance(holder, Mapping):
                for key in ("message", "errorMessage", "detail"):
                    value = holder.get(key)
                    if isinstance(value, str) and value.strip():
                        return value.strip()[:500]
    return str(error)[:500]


# ---------------------------------------------------------------------------
# Transport-aware category triple (was model_call.classify_error)
# ---------------------------------------------------------------------------


def _transport_status(exc: BaseException) -> int | None:
    current: Any = exc
    seen: set[int] = set()
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        status = _status_of(current)
        if status is not None:
            return status
        current = _get(current, "__cause__") or _get(current, "__context__")
    match = re.search(r"\b(?:http|status|code|error)[-_\s:]*([45]\d{2})\b", str(exc).lower())
    if match:
        try:
            return int(match.group(1))
        except (TypeError, ValueError):
            pass
    return None


def _transport_text(exc: BaseException) -> str:
    parts: list[str] = [str(exc)]
    current: Any = exc
    seen: set[int] = set()
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        parts.append(type(current).__name__)
        for key in ("message", "body", "code", "type", "error", "detail"):
            value = _get(current, key)
            if value is None:
                continue
            if isinstance(value, (dict, list, tuple)):
                try:
                    parts.append(json.dumps(value, ensure_ascii=False, default=str))
                except (TypeError, ValueError):
                    parts.append(str(value))
            else:
                parts.append(str(value))
        response = _get(current, "response")
        if response is not None:
            try:
                response_text = _get(response, "text")
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                response_text = None
            if response_text:
                parts.append(str(response_text))
        current = _get(current, "__cause__") or _get(current, "__context__")
    return " ".join(parts).lower()


def _is_non_json_server_error(exc: BaseException) -> bool:
    """An HTML/plain-text 5xx page from a proxy is a broken hop, not provider JSON."""
    current: Any = exc
    for _ in range(4):
        response = _get(current, "response")
        if response is not None:
            headers = _get(response, "headers") or {}
            try:
                content_type = str(headers.get("content-type", "")).lower()
            except (ValueError, TypeError, KeyError, AttributeError, RuntimeError, OSError):
                content_type = ""
            if content_type and "json" not in content_type:
                return True
            payload = _get(response, "text")
            if payload is None:
                payload = _get(response, "content")
            if isinstance(payload, bytes):
                payload = payload[:2048].decode("utf-8", errors="replace")
            if isinstance(payload, str) and payload.strip():
                try:
                    json.loads(payload)
                except (TypeError, ValueError):
                    return True
            return False
        current = _get(current, "__cause__") or _get(current, "__context__")
        if current is None:
            break
    return False


def classify_error(exc: BaseException) -> tuple[str, bool, int | None]:
    """Classify one failure into ``(category, retryable, status)``.

    The category vocabulary is the one ``atlas.models.retry_ledger`` maps onto
    durable retry reasons (rate_limit, overloaded, timeout, connection,
    provider, invalid_request, authentication, billing, model_not_found,
    context_window_exceeded, max_output_tokens, content_filter,
    upstream_rejection). The order matters: the most specific wire wording wins
    over the generic status.
    """
    generic = classify_api_error(exc)
    status = _transport_status(exc)
    text = _transport_text(exc)
    if any(marker in text for marker in (
        "max_output_tokens", "max output tokens", "output token limit",
        "maximum output tokens", "output_tokens_exceeded",
    )):
        return "max_output_tokens", False, status
    if status == 413 or any(marker in text for marker in (
        "context_length_exceeded", "context_window_exceeded", "context_length_error",
        "context window", "context length", "maximum context", "prompt is too long",
        "prompt_too_long", "input is too long", "too many tokens", "request_too_large",
    )):
        return "context_window_exceeded", False, status
    if any(marker in text for marker in (
        "content_filter", "content filter", "safety filter", "content was blocked",
        "content policy", "moderation_blocked", "blocked by policy",
    )):
        return "content_filter", True, status
    if status == 403 and any(marker in text for marker in (
        "request illegal", "bad_response_status_code",
    )):
        # A relay rejecting one request with 403 while the account is valid:
        # keep ordinary 403s (and every 401) on the non-retryable auth path.
        return "upstream_rejection", True, status
    if status == 402 or any(marker in text for marker in (
        "insufficient_quota", "credit_balance_exhausted", "spend_limit_exceeded",
        "usage_limit_reached", "billing_error", "billing limit", "spend limit",
        "usage limit", "credit balance is too low", "insufficient balance",
        "quota exhausted", "exceeded your current quota",
    )):
        return "billing", False, status
    if status in {401, 403} or any(marker in text for marker in (
        "authentication_error", "invalid_api_key", "unauthorized", "permission_denied",
        "authentication failed",
    )):
        return "authentication", False, status
    if status == 404 or any(marker in text for marker in (
        "model_not_found", "model not found", "unknown model",
    )):
        return "model_not_found", False, status
    if status == 429 or any(marker in text for marker in (
        "rate_limit_error", "rate_limit_exceeded", "rate limit", "too many requests",
        "slow_down", "http 429", "(429)",
    )) or re.search(r"(?<!\d)429(?!\d)", text):
        # Boundary match: a bare substring test matched identifiers such as
        # "request_id=142900" and classified unrelated failures as rate limits.
        return "rate_limit", True, status or 429
    if status == 529 or "overload" in text or "server_is_overloaded" in text:
        return "overloaded", True, status
    if status in {408, 425, 504} or "timeout" in type(exc).__name__.lower() or "timed out" in text:
        return "timeout", True, status
    if status is not None and status >= 500 and _is_non_json_server_error(exc):
        return "connection", True, status
    if status is not None and (status >= 500 or status == 409):
        return "provider", True, status
    if any(marker in type(exc).__name__.lower() or marker in text for marker in (
        "connection", "connecterror", "incompleteread", "streamclosed", "remoteprotocol",
        "network", "unexpected eof", "server disconnected", "connection reset", "broken pipe",
        "incomplete chunked read", "streamerror", "response stream", "readerror", "writeerror",
        "[ssl", "record layer", "eof occurred",
    )):
        return "connection", True, status
    if status in {400, 422}:
        return "invalid_request", False, status
    if generic.retryable:
        return generic.reason.value, True, status
    return "model", False, status


# ---------------------------------------------------------------------------
# Durable-ledger normalization (mirror of retry_ledger.classify_retry_reason)
# ---------------------------------------------------------------------------

#: Failover reason -> retry-ledger reason. Kept here as the pure, importable
#: contract; ``atlas.models.retry_ledger`` keeps its own copy so the ledger
#: module stays importable without the agent package, and the unit tests assert
#: both tables agree for every reason and category below.
CATEGORY_BY_REASON: dict[str, str] = {
    FailoverReason.auth.value: "auth",
    FailoverReason.auth_permanent.value: "auth",
    FailoverReason.billing.value: "quota",
    FailoverReason.quota.value: "quota",
    FailoverReason.rate_limit.value: "rate_limit",
    FailoverReason.upstream_rate_limit.value: "rate_limit",
    FailoverReason.overloaded.value: "overloaded",
    FailoverReason.server_error.value: "server_error",
    FailoverReason.timeout.value: "timeout",
    FailoverReason.ssl_cert_verification.value: "fatal",
    FailoverReason.context_overflow.value: "context_overflow",
    FailoverReason.payload_too_large.value: "context_overflow",
    FailoverReason.image_too_large.value: "context_overflow",
    FailoverReason.image_corrupt.value: "invalid_request",
    FailoverReason.model_not_found.value: "fatal",
    FailoverReason.model_entitlement.value: "fatal",
    FailoverReason.content_blocked.value: "content_filter",
    FailoverReason.guardrail_blocked.value: "content_filter",
    FailoverReason.format_error.value: "invalid_request",
    FailoverReason.role_alternation.value: "invalid_request",
    FailoverReason.multimodal_tool_content_unsupported.value: "invalid_request",
    FailoverReason.reasoning_mandatory.value: "invalid_request",
    FailoverReason.thinking_signature.value: "invalid_request",
    FailoverReason.invalid_encrypted_content.value: "invalid_request",
    FailoverReason.network.value: "transport",
    FailoverReason.unknown.value: "fatal",
}

#: ``classify_error`` category -> retry-ledger reason (the subset the transport
#: classifier emits, plus the structured reasons it may pass through).
CATEGORY_RETRY_REASON: dict[str, str] = {
    "rate_limit": "rate_limit",
    "rate_limit_exceeded": "rate_limit",
    "upstream_rate_limit": "rate_limit",
    "overloaded": "overloaded",
    "server_overloaded": "overloaded",
    "timeout": "timeout",
    "stream_timeout": "timeout",
    "connection": "transport",
    "stream": "transport",
    "transport": "transport",
    "network": "transport",
    "incomplete_read": "transport",
    "remote_protocol": "transport",
    "upstream_rejection": "transport",
    "provider": "server_error",
    "server": "server_error",
    "server_error": "server_error",
    "context_window_exceeded": "context_overflow",
    "context_budget": "context_overflow",
    "request_too_large": "context_overflow",
    "context_overflow": "context_overflow",
    "payload_too_large": "context_overflow",
    "image_too_large": "context_overflow",
    "image_corrupt": "invalid_request",
    "authentication": "auth",
    "auth": "auth",
    "auth_permanent": "auth",
    "permission_denied": "auth",
    "billing": "quota",
    "quota": "quota",
    "insufficient_quota": "quota",
    "content_filter": "content_filter",
    "content_policy": "content_filter",
    "refusal": "content_filter",
    "content_blocked": "content_filter",
    "guardrail_blocked": "content_filter",
    "invalid_request": "invalid_request",
    "bad_request": "invalid_request",
    "unsupported_option": "invalid_request",
    "format_error": "invalid_request",
    "role_alternation": "invalid_request",
    "multimodal_tool_content_unsupported": "invalid_request",
    "reasoning_mandatory": "invalid_request",
    "thinking_signature": "invalid_request",
    "invalid_encrypted_content": "invalid_request",
    "malformed_response": "fatal",
    "empty_response": "fatal",
    "model_not_found": "fatal",
    "model_entitlement": "fatal",
    "model": "fatal",
    "max_output_tokens": "fatal",
    "ssl_cert_verification": "fatal",
    "unknown": "fatal",
}


def retry_reason_for_category(
    category: str, *, status: int | None = None, retryable: bool = False,
) -> str:
    """Pure category -> durable retry-reason normalization.

    Mirrors ``atlas.models.retry_ledger.classify_retry_reason`` exactly; the
    ledger keeps its own copy so it stays importable without ``atlas.agent``.
    Unknown categories fall back to the status/HTTP shape, then ``fatal``.
    """
    normalized = str(category or "").strip().lower()
    reason = CATEGORY_RETRY_REASON.get(normalized)
    if reason is not None:
        if normalized in {"provider", "server", "server_error"} and (
            status is not None and status < 500
        ):
            return "fatal"
        if normalized in {"malformed_response", "empty_response"} and not retryable:
            return "fatal"
        return reason
    if status is not None and status >= 500:
        return "server_error"
    if status in {401, 403}:
        return "auth"
    if status == 402:
        return "quota"
    if status == 413:
        return "context_overflow"
    if status == 429:
        return "rate_limit"
    return "fatal"