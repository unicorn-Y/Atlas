"""HPACK-04 — one provider-neutral error taxonomy for every Atlas model call.

Covers the enriched :class:`ClassifiedError` contract (reason + rotation /
fallback / compression hints + ``error_context``) and the transport-aware
``classify_error`` triple that ``model_call`` and ``retry_ledger`` consume.
No HTTP is involved here; the loopback acceptance lives in the HPACK-36 tests.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from atlas.agent.error_classifier import (
    CATEGORY_BY_REASON,
    CATEGORY_RETRY_REASON,
    ClassifiedError,
    FailoverReason,
    classify_api_error,
    classify_error,
    retry_reason_for_category,
)
from atlas.models.retry_ledger import classify_retry_reason, classify_exception

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Minimal exception shapes the classifier understands
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, text: str = "", headers: dict | None = None) -> None:
        self.status_code = status_code
        self.text = text
        self.headers = dict(headers or {})


class _APIError(Exception):
    def __init__(
        self, status_code: int | None, message: str = "", *,
        headers: dict | None = None, body: dict | None = None,
        text: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.body = dict(body or {})
        self.response = _Response(status_code or 0, text, headers)


# ---------------------------------------------------------------------------
# Taxonomy and back-compatibility
# ---------------------------------------------------------------------------

_CONTRACT_REASONS = {
    "auth", "auth_permanent", "billing", "quota", "rate_limit", "upstream_rate_limit",
    "overloaded", "server_error", "timeout", "ssl_cert_verification", "context_overflow",
    "payload_too_large", "image_too_large", "image_corrupt", "model_not_found",
    "model_entitlement", "content_blocked", "guardrail_blocked", "format_error",
    "role_alternation", "multimodal_tool_content_unsupported", "reasoning_mandatory",
    "thinking_signature", "invalid_encrypted_content", "network", "unknown",
}


def test_reason_taxonomy_covers_the_contract() -> None:
    assert _CONTRACT_REASONS <= {reason.value for reason in FailoverReason}


def test_classified_error_keeps_the_positional_contract() -> None:
    error = ClassifiedError(FailoverReason.auth, 401, False, True, False, "refused")
    assert error.reason is FailoverReason.auth
    assert error.status_code == 401
    assert error.should_rotate_credential is False
    assert error.error_context == {}
    assert error.is_auth


# ---------------------------------------------------------------------------
# Reason + recovery-hint matrix
# ---------------------------------------------------------------------------


def test_usage_window_quota_is_a_distinct_reason() -> None:
    verdict = classify_api_error(_APIError(429, "weekly usage limit reached"))
    assert verdict.reason is FailoverReason.quota
    assert verdict.should_rotate_credential is True
    assert verdict.model_scoped is False

    statusless = classify_api_error(Exception("daily quota exhausted"))
    assert statusless.reason is FailoverReason.quota


def test_billing_rotates_and_marks_ambiguous_bodies() -> None:
    plain = classify_api_error(_APIError(402, "payment required"))
    assert plain.reason is FailoverReason.billing
    assert plain.should_rotate_credential and plain.should_fallback
    assert plain.retryable is False
    assert plain.billing_unverified is False

    ambiguous = classify_api_error(_APIError(400, "out of extra usage"))
    assert ambiguous.reason is FailoverReason.billing
    assert ambiguous.billing_unverified is True
    assert ambiguous.error_context["billing_unverified"] is True


def test_quota_wall_as_429_is_billing_not_rate_limit() -> None:
    verdict = classify_api_error(_APIError(429, "insufficient credits for this account"))
    assert verdict.reason is FailoverReason.billing
    assert verdict.should_rotate_credential is True
    assert verdict.model_scoped is False

    window = classify_api_error(_APIError(429, "daily limit reached, try again in 10 minutes"))
    assert window.reason is FailoverReason.rate_limit
    assert window.error_context["retry_after_s"] == pytest.approx(600.0)


def test_rate_limit_is_model_scoped_and_reads_retry_after() -> None:
    verdict = classify_api_error(_APIError(429, "rate limit exceeded", headers={"Retry-After": "30"}))
    assert verdict.reason is FailoverReason.rate_limit
    assert verdict.retryable and verdict.should_rotate_credential
    assert verdict.model_scoped is True
    assert verdict.error_context["model_scoped"] is True
    assert verdict.retry_after_s == pytest.approx(30.0)


def test_upstream_rate_limit_does_not_rotate() -> None:
    verdict = classify_api_error(_APIError(
        429, "Provider returned error",
        body={"error": {"message": "Provider returned error",
                        "metadata": {"provider_name": "upstream"}}},
    ))
    # The wrapper wording routes to the upstream 429 verdict: the key is healthy.
    assert verdict.reason is FailoverReason.upstream_rate_limit
    assert verdict.should_rotate_credential is False


def test_auth_401_and_403_rotate_the_credential() -> None:
    unauthorized = classify_api_error(_APIError(401, "invalid api key"))
    assert unauthorized.reason is FailoverReason.auth
    assert unauthorized.should_rotate_credential is True
    assert unauthorized.retryable is False and unauthorized.should_fallback

    forbidden = classify_api_error(_APIError(403, "permission denied"))
    assert forbidden.reason is FailoverReason.auth
    assert forbidden.should_rotate_credential is True


def test_403_upstream_waf_block_is_not_a_bad_key() -> None:
    verdict = classify_api_error(_APIError(403, "Request blocked by Cloudflare"))
    assert verdict.reason is FailoverReason.unknown
    assert verdict.should_rotate_credential is False
    assert verdict.should_fallback is True


def test_model_entitlement_is_model_scoped_and_rotates() -> None:
    verdict = classify_api_error(_APIError(
        400, "The model gpt-6 is not supported when using codex with a chatgpt account",
    ))
    assert verdict.reason is FailoverReason.model_entitlement
    assert verdict.should_rotate_credential is True
    assert verdict.model_scoped is True
    assert verdict.should_fallback is True


def test_context_overflow_compresses_without_fallback() -> None:
    verdict = classify_api_error(Exception("maximum context length exceeded"))
    assert verdict.reason is FailoverReason.context_overflow
    assert verdict.should_compress is True
    assert verdict.should_fallback is False

    large = classify_api_error(_APIError(413, "request entity too large"))
    assert large.reason is FailoverReason.payload_too_large
    assert large.should_compress is True


def test_image_and_multimodal_rejections_have_specific_reasons() -> None:
    too_large = classify_api_error(_APIError(400, "image exceeds 5 MB maximum"))
    assert too_large.reason is FailoverReason.image_too_large
    assert too_large.retryable is True

    corrupt = classify_api_error(_APIError(400, "invalid png image received"))
    assert corrupt.reason is FailoverReason.image_corrupt

    tool_content = classify_api_error(_APIError(400, "tool message content must be a string"))
    assert tool_content.reason is FailoverReason.multimodal_tool_content_unsupported


def test_format_role_alternation_and_reasoning_shapes() -> None:
    assert classify_api_error(_APIError(400, "bad request")).reason is FailoverReason.format_error
    assert classify_api_error(_APIError(400, "roles must alternate")).reason is FailoverReason.role_alternation
    assert classify_api_error(
        _APIError(400, "Reasoning is mandatory for this endpoint and cannot be disabled"),
    ).reason is FailoverReason.reasoning_mandatory
    assert classify_api_error(
        _APIError(400, "thinking block signature cannot be modified"),
    ).reason is FailoverReason.thinking_signature
    assert classify_api_error(
        _APIError(400, "encrypted content for item could not be verified"),
    ).reason is FailoverReason.invalid_encrypted_content


def test_content_and_guardrail_blocks_are_deterministic() -> None:
    content = classify_api_error(_APIError(400, "Your request was flagged by our safety system"))
    assert content.reason is FailoverReason.content_blocked
    assert content.retryable is False and content.should_fallback is False

    guardrail = classify_api_error(
        _APIError(403, "Request blocked: prompt injection patterns detected"),
    )
    assert guardrail.reason is FailoverReason.guardrail_blocked
    assert guardrail.should_rotate_credential is False


def test_overloaded_server_timeout_network_and_ssl() -> None:
    overloaded = classify_api_error(_APIError(503, "busy"))
    assert overloaded.reason is FailoverReason.overloaded
    assert overloaded.retryable and overloaded.should_fallback

    server = classify_api_error(_APIError(500, "internal error"))
    assert server.reason is FailoverReason.server_error

    timeout = classify_api_error(TimeoutError("request timed out"))
    assert timeout.reason is FailoverReason.timeout

    network = classify_api_error(ConnectionResetError("connection reset by peer"))
    assert network.reason is FailoverReason.network

    ssl = classify_api_error(_APIError(None, "certificate verify failed: unable to get local issuer certificate"))
    assert ssl.reason is FailoverReason.ssl_cert_verification
    assert ssl.should_fallback is True and ssl.retryable is False


def test_model_not_found_and_unknown() -> None:
    missing = classify_api_error(_APIError(404, "model not found"))
    assert missing.reason is FailoverReason.model_not_found
    assert missing.should_rotate_credential is False and missing.should_fallback is True

    opaque = classify_api_error(RuntimeError("something odd happened"))
    assert opaque.reason is FailoverReason.unknown
    assert opaque.retryable is True


# ---------------------------------------------------------------------------
# Transport-aware triple (the logic moved out of model_call)
# ---------------------------------------------------------------------------


def test_classify_error_keeps_the_legacy_category_vocabulary() -> None:
    assert classify_error(RuntimeError("HTTP 429 too many requests")) == ("rate_limit", True, 429)
    assert classify_error(RuntimeError("HTTP 529 server overloaded")) == ("overloaded", True, 529)
    assert classify_error(RuntimeError("HTTP 402 payment required")) == ("billing", False, 402)
    assert classify_error(RuntimeError("HTTP 401 unauthorized")) == ("authentication", False, 401)
    assert classify_error(RuntimeError("HTTP 404 model not found")) == ("model_not_found", False, 404)
    assert classify_error(RuntimeError("HTTP 422 unprocessable entity")) == ("invalid_request", False, 422)


def test_classify_error_non_json_5xx_is_a_broken_hop() -> None:
    html = _APIError(502, "bad gateway", text="<html><body>bad gateway</body></html>")
    assert classify_error(html) == ("connection", True, 502)

    json_error = _APIError(502, "bad gateway", text='{"error": "upstream"}')
    assert classify_error(json_error) == ("provider", True, 502)


def test_classify_error_upstream_rejection_and_content_filter() -> None:
    assert classify_error(_APIError(403, "request illegal")) == ("upstream_rejection", True, 403)
    assert classify_error(_APIError(400, "content_filter triggered")) == ("content_filter", True, 400)


def test_classify_error_output_token_cap_and_context_window() -> None:
    assert classify_error(_APIError(400, "max_output_tokens reached")) == ("max_output_tokens", False, 400)
    assert classify_error(_APIError(400, "context_length_exceeded")) == ("context_window_exceeded", False, 400)
    assert classify_error(_APIError(413, "payload too large")) == ("context_window_exceeded", False, 413)


# ---------------------------------------------------------------------------
# Single classification contract with the durable ledger
# ---------------------------------------------------------------------------


def test_every_reason_normalizes_to_the_ledger_reason() -> None:
    for reason in FailoverReason:
        expected = CATEGORY_BY_REASON[reason.value]
        assert retry_reason_for_category(reason.value) == expected
        assert classify_retry_reason(reason.value) == expected


def test_category_table_is_consistent_with_the_ledger() -> None:
    for category, expected in CATEGORY_RETRY_REASON.items():
        assert classify_retry_reason(category) == expected
        assert retry_reason_for_category(category) == expected


def test_classify_exception_derives_the_reason_from_the_classifier() -> None:
    assert classify_exception(_APIError(429, "too many requests")) == "rate_limit"
    assert classify_exception(_APIError(402, "payment required")) == "quota"
    assert classify_exception(_APIError(401, "invalid api key")) == "auth"
    assert classify_exception(_APIError(404, "model not found")) == "fatal"
    assert classify_exception(_APIError(400, "malformed request")) == "invalid_request"
    assert classify_exception(TimeoutError("request timed out")) == "timeout"
    assert classify_exception(SimpleNamespace(status_code=503, body="overloaded")) == "overloaded"


def test_retry_ledger_billing_429_is_quota_not_rate_limit() -> None:
    assert classify_retry_reason("billing", status=429) == "quota"
    assert classify_retry_reason("billing", status=402) == "quota"
    assert classify_retry_reason("rate_limit", status=429) == "rate_limit"


# ---------------------------------------------------------------------------
# Real loopback acceptance: classify real httpx wire errors (no mocking)
# ---------------------------------------------------------------------------


class _ClassifierServer:
    """Real HTTP server emitting 429/401/400 with provider-shaped bodies."""

    def __init__(self) -> None:
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def __enter__(self) -> "_ClassifierServer":
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    payload = json.loads(self.rfile.read(length) or b"{}")
                except ValueError:
                    payload = {}
                model = str(payload.get("model") or "")
                if model == "rate":
                    status, body, extra = 429, {"error": {"message": "rate limit exceeded"}}, {"Retry-After": "2"}
                elif model == "auth":
                    status, body, extra = 401, {"error": {"message": "invalid api key"}}, {}
                else:
                    status, body, extra = 400, {"error": {"message": "invalid request body"}}, {}
                encoded = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                for name, value in extra.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, *_args) -> None:
                return

        return Handler


def _post_error(base_url: str, model: str) -> httpx.HTTPStatusError:
    response = httpx.post(
        f"{base_url}/chat/completions",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        timeout=10.0,
        trust_env=False,  # loopback only: never through the operator's proxy
    )
    with pytest.raises(httpx.HTTPStatusError) as info:
        response.raise_for_status()
    return info.value


def test_loopback_real_http_errors_classify_end_to_end() -> None:
    with _ClassifierServer() as server:
        rate = classify_api_error(_post_error(server.base_url, "rate"))
        assert rate.reason is FailoverReason.rate_limit
        assert rate.status_code == 429
        assert rate.should_rotate_credential is True and rate.model_scoped is True
        assert rate.retry_after_s == pytest.approx(2.0)
        assert classify_error(_post_error(server.base_url, "rate")) == ("rate_limit", True, 429)

        auth = classify_api_error(_post_error(server.base_url, "auth"))
        assert auth.reason is FailoverReason.auth
        assert auth.status_code == 401 and auth.should_rotate_credential is True
        assert classify_error(_post_error(server.base_url, "auth")) == ("authentication", False, 401)

        bad = classify_api_error(_post_error(server.base_url, "bad"))
        assert bad.reason is FailoverReason.format_error
        assert bad.should_rotate_credential is False
        assert classify_error(_post_error(server.base_url, "bad")) == ("invalid_request", False, 400)