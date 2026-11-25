"""HPACK-04 — the durable retry ledger on the unified classification contract.

The seven task-book failure categories (quota / transient / format / context /
auth / billing / overloaded) each land on one stable ledger reason, fault class
and retry decision. ``classify_exception`` derives that reason straight from the
one classifier, so this file also proves the ledger carries the classifier's
verdict verbatim (reason included) into its durable entries.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.agent.error_classifier import (
    CATEGORY_BY_REASON,
    FailoverReason,
    classify_api_error,
)
from atlas.models.retry_ledger import (
    ADVANCING_REASONS,
    FAULT_AUTH,
    FAULT_CONTEXT_OVERFLOW,
    FAULT_FATAL,
    FAULT_RATE_LIMIT,
    FAULT_TRANSIENT_NETWORK,
    REASON_AUTH,
    REASON_CONTENT,
    REASON_CONTEXT_OVERFLOW,
    REASON_FATAL,
    REASON_INVALID_REQUEST,
    REASON_OVERLOADED,
    REASON_QUOTA,
    REASON_RATE_LIMIT,
    REASON_SERVER_ERROR,
    REASON_TIMEOUT,
    REASON_TRANSPORT,
    RETRYABLE_REASONS,
    RetryLedger,
    classify_exception,
    classify_retry_reason,
    fault_for_reason,
    is_retryable_reason,
)

pytestmark = pytest.mark.unit


class _Response:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text
        self.headers = {}


class _APIError(Exception):
    def __init__(self, status_code: int | None, message: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = _Response(status_code or 0)


# ---------------------------------------------------------------------------
# The seven task-book categories -> one ledger reason each
# ---------------------------------------------------------------------------


def test_quota_category_is_non_retryable_and_advancing() -> None:
    assert classify_retry_reason("quota", status=429) == REASON_QUOTA
    assert REASON_QUOTA not in RETRYABLE_REASONS
    assert REASON_QUOTA in ADVANCING_REASONS
    assert fault_for_reason(REASON_QUOTA) == FAULT_AUTH


def test_transient_category_is_retryable() -> None:
    assert classify_retry_reason("timeout") == REASON_TIMEOUT
    assert classify_retry_reason("connection") == REASON_TRANSPORT
    assert classify_retry_reason("provider", status=503) == REASON_SERVER_ERROR
    for reason in (REASON_TIMEOUT, REASON_TRANSPORT, REASON_SERVER_ERROR):
        assert is_retryable_reason(reason)
        assert fault_for_reason(reason) == FAULT_TRANSIENT_NETWORK


def test_format_category_is_fatal_and_not_retryable() -> None:
    assert classify_retry_reason("invalid_request", status=400) == REASON_INVALID_REQUEST
    assert classify_retry_reason("format_error", status=400) == REASON_INVALID_REQUEST
    assert REASON_INVALID_REQUEST not in RETRYABLE_REASONS
    assert fault_for_reason(REASON_INVALID_REQUEST) == FAULT_FATAL


def test_context_category_compacts_and_advances() -> None:
    assert classify_retry_reason("context_window_exceeded", status=413) == REASON_CONTEXT_OVERFLOW
    assert classify_retry_reason("context_overflow", status=400) == REASON_CONTEXT_OVERFLOW
    assert classify_retry_reason("payload_too_large", status=413) == REASON_CONTEXT_OVERFLOW
    assert REASON_CONTEXT_OVERFLOW not in RETRYABLE_REASONS
    assert REASON_CONTEXT_OVERFLOW in ADVANCING_REASONS
    assert fault_for_reason(REASON_CONTEXT_OVERFLOW) == FAULT_CONTEXT_OVERFLOW


def test_auth_category_advances_without_blind_retry() -> None:
    assert classify_retry_reason("authentication", status=401) == REASON_AUTH
    assert classify_retry_reason("authentication", status=403) == REASON_AUTH
    assert classify_retry_reason("permission_denied") == REASON_AUTH
    assert REASON_AUTH not in RETRYABLE_REASONS
    assert REASON_AUTH in ADVANCING_REASONS
    assert fault_for_reason(REASON_AUTH) == FAULT_AUTH


def test_billing_category_is_quota_even_on_429() -> None:
    assert classify_retry_reason("billing", status=402) == REASON_QUOTA
    # A billing wall surfaced as 429 must not be mistaken for a throttle.
    assert classify_retry_reason("billing", status=429) == REASON_QUOTA
    assert classify_retry_reason("insufficient_quota", status=400) == REASON_QUOTA


def test_overloaded_category_backs_off_on_the_same_key() -> None:
    assert classify_retry_reason("overloaded", status=529) == REASON_OVERLOADED
    assert classify_retry_reason("server_overloaded", status=503) == REASON_OVERLOADED
    assert REASON_OVERLOADED in RETRYABLE_REASONS
    assert fault_for_reason(REASON_OVERLOADED) == FAULT_RATE_LIMIT


def test_content_refusal_is_not_retryable() -> None:
    assert classify_retry_reason("content_filter", status=400) == REASON_CONTENT
    assert classify_retry_reason("content_blocked") == REASON_CONTENT
    assert REASON_CONTENT not in RETRYABLE_REASONS


def test_model_not_found_is_fatal() -> None:
    assert classify_retry_reason("model_not_found", status=404) == REASON_FATAL
    assert classify_retry_reason("model_entitlement", status=400) == REASON_FATAL
    assert fault_for_reason(REASON_FATAL) == FAULT_FATAL


# ---------------------------------------------------------------------------
# classify_exception: one call from exception to durable reason
# ---------------------------------------------------------------------------


def test_classify_exception_matches_the_classifier_reason() -> None:
    assert classify_exception(_APIError(429, "rate limit exceeded")) == REASON_RATE_LIMIT
    assert classify_exception(_APIError(402, "payment required")) == REASON_QUOTA
    assert classify_exception(_APIError(401, "invalid api key")) == REASON_AUTH
    assert classify_exception(_APIError(404, "model not found")) == REASON_FATAL
    assert classify_exception(_APIError(400, "invalid request body")) == REASON_INVALID_REQUEST
    assert classify_exception(_APIError(413, "request entity too large")) == REASON_CONTEXT_OVERFLOW
    assert classify_exception(_APIError(529, "overloaded")) == REASON_OVERLOADED
    assert classify_exception(_APIError(502, "bad gateway", )) == REASON_SERVER_ERROR


def test_classify_exception_transport_failures() -> None:
    assert classify_exception(TimeoutError("request timed out")) == REASON_TIMEOUT
    assert classify_exception(ConnectionResetError("connection reset by peer")) == REASON_TRANSPORT


def test_every_ledger_reason_derives_from_a_classified_category() -> None:
    # Every FailoverReason value has a ledger reason in the classifier table,
    # and the ledger agrees with it (no orphan reason in either direction).
    assert set(CATEGORY_BY_REASON) == {reason.value for reason in FailoverReason}
    for reason in FailoverReason:
        expected = CATEGORY_BY_REASON[reason.value]
        assert classify_retry_reason(reason.value) == expected


# ---------------------------------------------------------------------------
# Durable entries carry the unified verdict
# ---------------------------------------------------------------------------


def test_ledger_records_the_unified_reason_and_fault() -> None:
    ledger = RetryLedger(call_id="hpack04:1", purpose="conversation", model="m1", max_retries=2)
    exc = _APIError(402, "insufficient_quota: payment required")
    reason = classify_exception(exc)
    fault = fault_for_reason(reason)
    attempt = ledger.record(
        kind="initial", model="m1", base_url="https://relay.example/v1",
        status=402, category="billing", fault=fault, reason=reason,
        retryable=is_retryable_reason(reason), will_retry=False,
        denied_reason="quota_fallback", error=str(exc),
    )
    assert reason == REASON_QUOTA
    assert attempt.endpoint == "relay.example"
    assert attempt.reason == REASON_QUOTA
    assert attempt.fault == FAULT_AUTH
    snapshot = ledger.snapshot()
    assert snapshot["reasons"] == [REASON_QUOTA]
    assert snapshot["attempts"][0]["status"] == 402
    assert snapshot["retries"] == 0


def test_ledger_committed_after_transient_retry() -> None:
    ledger = RetryLedger(call_id="hpack04:2", model="m1")
    exc = TimeoutError("request timed out")
    reason = classify_exception(exc)
    assert reason == REASON_TIMEOUT
    ledger.record(
        kind="retry", model="m1", status=None, category="timeout",
        fault=fault_for_reason(reason), reason=reason, retryable=True,
        retry=1, delay_s=0.2, will_retry=True, error=str(exc),
    )
    ledger.commit(model="m1")
    snapshot = ledger.snapshot()
    assert snapshot["retries"] == 1
    assert snapshot["reasons"] == [REASON_TIMEOUT]
    assert snapshot["outcome"]["ok"] is True


def test_ledger_scrubs_a_secret_from_the_classified_error() -> None:
    ledger = RetryLedger(call_id="hpack04:3", model="m1")
    secret = "sk-live-abcdef123456"
    exc = _APIError(401, f"invalid api key: {secret}")
    ledger.fail(
        model="m1", status=401, fault=FAULT_AUTH, reason=classify_exception(exc),
        error=str(exc), extra_secrets=(secret,),
    )
    assert secret not in ledger.entries[0].error
    assert "[REDACTED]" in ledger.entries[0].error


def test_unknown_category_falls_back_to_status_then_fatal() -> None:
    assert classify_retry_reason("something-new", status=503) == REASON_SERVER_ERROR
    assert classify_retry_reason("something-new", status=401) == REASON_AUTH
    assert classify_retry_reason("something-new", status=400) == REASON_FATAL
    assert classify_retry_reason("something-new") == REASON_FATAL


def test_simple_namespace_status_only_signals_map_to_the_seven_categories() -> None:
    matrix = {
        402: REASON_QUOTA,
        401: REASON_AUTH,
        403: REASON_AUTH,
        429: REASON_RATE_LIMIT,
        503: REASON_SERVER_ERROR,
        529: REASON_OVERLOADED,
        500: REASON_SERVER_ERROR,
        413: REASON_CONTEXT_OVERFLOW,
    }
    for status, reason in matrix.items():
        assert classify_exception(SimpleNamespace(status_code=status)) == reason