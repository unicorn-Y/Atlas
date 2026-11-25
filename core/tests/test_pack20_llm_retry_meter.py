"""PACK-20 — one retry authority, one token meter, no stream leaks.

Coverage map (DSH contracts in parentheses):

* retry reason classification and the four-way fault routing (dsh-llm/retry-policy,
  dsh-llm/error);
* Retry-After honoured inside a cap and refused beyond it (dsh-llm-retry localDelay /
  providerRetryAfterMs), bounded exponential backoff;
* durable attempt ledger fields and secret scrubbing (dsh-llm-retry llm/retry event);
* stream→non-stream fallback recorded in that ledger (dsh-llm-retry + stream resilience);
* token meter: disjoint cache read/write buckets, reasoning as an output subset,
  route-priced image tokens, one measurement per attempt so a retry or fallback never
  double-counts usage (dsh-token-meter estimate/turn-usage);
* stream close on stall, cancellation, and consumer abandonment;
* a credential verdict advances the fallback chain instead of truncating it;
* route resolution has no UnboundLocalError and the custom-model PUT/DELETE routes
  are registered exactly once.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.engine.kernel import model_call as mc
from atlas.models import retry_ledger as ledger_module
from atlas.models import usage_meter
from atlas.models.retry_ledger import (
    FAULT_AUTH,
    FAULT_CONTEXT_OVERFLOW,
    FAULT_RATE_LIMIT,
    FAULT_TRANSIENT_NETWORK,
    RetryLedger,
    backoff_delay,
    classify_retry_reason,
    fault_for_reason,
    latest_retry_state,
    plan_delay,
    reset_retry_states,
)
from atlas.models.router import CompletionResult, ModelRouter, RouteSpec
from atlas.models.stream_resilience import (
    StreamResilienceManager,
    StreamResiliencePolicy,
    configure_stream_resilience,
    reset_stream_resilience,
    resilient_stream,
)
from atlas.models.usage_meter import TokenMeter, measure_usage
from tests.fakes.fake_llm_provider import (
    Error,
    FakeLLMServer,
    Text,
    write_atlas_home,
)

pytestmark = pytest.mark.unit

OK_USAGE = {"prompt_tokens": 120, "completion_tokens": 7, "total_tokens": 127}

#: Non-empty tool list so a loopback provider sees this as a main-turn request.
_TOOL = {
    "type": "function",
    "function": {
        "name": "noop", "description": "does nothing",
        "parameters": {"type": "object", "properties": {}},
    },
}


# ---------------------------------------------------------------------------
# environment helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_retry_state(tmp_path, monkeypatch):
    """Keep every test off machine config, cooldowns and the global registry."""
    from atlas.models.credential_pool import cooldown as model_breaker

    model_breaker.clear()
    reset_retry_states()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("atlas.config.load_user_settings", lambda: {})
    reset_stream_resilience()
    yield
    model_breaker.clear()
    reset_retry_states()
    reset_stream_resilience()


def _route(
    model: str = "primary", *, provider: str = "p-one", base_url: str = "https://relay.one/v1",
    model_id: str | None = None, key: str | None = "sk-live-secret", wire_model: str = "",
) -> RouteSpec:
    return RouteSpec(
        provider=provider, api_mode="chat_completions", model=model, base_url=base_url,
        key=key, purpose="conversation", wire_model=wire_model or model,
        model_id=model_id or model, missing_credential=False,
    )


def _chunk(text: str = "", finish_reason: str | None = None, usage: dict | None = None) -> dict:
    payload: dict[str, Any] = {
        "choices": [{"index": 0, "delta": ({"content": text} if text else {}),
                     "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return payload


class _FakeAgent:
    source = "foreground"
    run_id = "pack20"

    def __init__(self, router: Any) -> None:
        self._model_router = router


class _FakeRouter:
    """Router seam driving the REAL ``complete_stream`` recovery machine."""

    def __init__(self, routes: dict[str, RouteSpec], streams: dict[str, Any]) -> None:
        self.routes = routes
        self.streams = streams
        self.stream_calls: list[str] = []
        self.allow_flags: list[bool] = []

    async def resolve(self, model_id: str, purpose: str) -> RouteSpec:
        route = self.routes.get(str(model_id))
        if route is None:
            raise ValueError(f"Unknown model route: {model_id}")
        return route

    def stream(self, route: RouteSpec, messages: Any, **kwargs: Any) -> Any:
        self.stream_calls.append(str(route.model_id))
        self.allow_flags.append(bool(kwargs.get("_atlas_allow_transport_retries")))
        handler = self.streams[str(route.model_id)]
        return handler() if callable(handler) else handler


def _stream_of(*chunks: dict) -> Any:
    return list(chunks)


class _StatusError(RuntimeError):
    """Provider HTTP failure shaped like httpx's status error."""

    def __init__(self, status: int, message: str = "provider rejected the request") -> None:
        super().__init__(message)
        self.status_code = status
        self.response = SimpleNamespace(
            status_code=status,
            headers={},
            text=f'{{"error": {{"message": "{message}"}}}}',
            json=lambda: {"error": {"message": message, "type": "provider_error"}},
        )


class _StallingStream:
    """Yield one chunk, then read like a wedged relay until the close releases it."""

    def __init__(self, text: str = "partial") -> None:
        self._text = text
        self._served = False
        self.released = __import__("threading").Event()
        self.close_calls = 0
        self.aclose_calls = 0

    def __iter__(self) -> "_StallingStream":
        return self

    def __next__(self) -> dict:
        if not self._served:
            self._served = True
            return _chunk(self._text)
        self.released.wait(5.0)
        raise StopIteration

    async def aclose(self) -> None:
        self.aclose_calls += 1
        self.released.set()


class _AsyncOnlyStream:
    """An async transport surface: only ``aclose`` releases the response."""

    def __init__(self) -> None:
        self.aclose_calls = 0

    async def aclose(self) -> None:
        self.aclose_calls += 1


async def _run_complete_stream(router: Any, **kwargs: Any) -> Any:
    return await mc.complete_stream(
        _FakeAgent(router), "primary", [{"role": "user", "content": "hi"}], [], **kwargs,
    )


def _patch_estimate(monkeypatch, value: int = 42) -> None:
    monkeypatch.setattr(mc, "_budget_input_estimate", lambda *a, **k: value)


# ---------------------------------------------------------------------------
# 1. classification / retry policy (dsh-llm retry-policy + error taxonomy)
# ---------------------------------------------------------------------------


def test_retry_reason_separates_retryable_transport_from_terminal_verdicts() -> None:
    assert classify_retry_reason("rate_limit", status=429, retryable=True) == "rate_limit"
    assert classify_retry_reason("overloaded", status=529, retryable=True) == "overloaded"
    assert classify_retry_reason("provider", status=503, retryable=True) == "server_error"
    assert classify_retry_reason("connection", retryable=True) == "transport"
    assert classify_retry_reason("timeout", retryable=True) == "timeout"
    # Non-retryable verdicts stay distinguishable from the transient ones.
    assert classify_retry_reason("authentication", status=401) == "auth"
    assert classify_retry_reason("billing", status=402) == "quota"
    assert classify_retry_reason("context_window_exceeded", status=413) == "context_overflow"
    assert classify_retry_reason("content_filter", retryable=True) == "content_filter"
    assert classify_retry_reason("invalid_request", status=400) == "invalid_request"
    # Fault routing agrees with the kernel's four-way classes.
    assert fault_for_reason("rate_limit") == FAULT_RATE_LIMIT
    assert fault_for_reason("auth") == FAULT_AUTH
    assert fault_for_reason("quota") == FAULT_AUTH
    assert fault_for_reason("context_overflow") == FAULT_CONTEXT_OVERFLOW
    assert fault_for_reason("transport") == FAULT_TRANSIENT_NETWORK
    assert fault_for_reason("server_error") == FAULT_TRANSIENT_NETWORK


def test_retry_after_is_honoured_inside_the_cap_and_refused_beyond_it() -> None:
    honoured = plan_delay(retry_index=0, retry_after_s=7.5, max_delay_s=30.0)
    assert honoured.source == "retry_after"
    assert honoured.within_cap is True
    assert honoured.delay_s == pytest.approx(7.5)

    refused = plan_delay(retry_index=0, retry_after_s=3600.0, max_delay_s=30.0)
    assert refused.within_cap is False
    assert refused.source == "backoff"
    assert 0.0 <= refused.delay_s <= 30.0
    assert refused.retry_after_s == pytest.approx(3600.0)

    local = plan_delay(retry_index=3, max_delay_s=1.0)
    assert local.source == "backoff"
    assert local.delay_s <= 1.0


def test_backoff_is_exponential_and_capped_after_jitter() -> None:
    import random

    rng = random.Random(7)
    early = backoff_delay(0, base_delay_s=0.2, max_delay_s=10.0, rng=rng)
    later = backoff_delay(2, base_delay_s=0.2, max_delay_s=10.0, rng=rng)
    assert 0.18 <= early <= 0.22
    assert later > early
    capped = backoff_delay(64, base_delay_s=0.2, max_delay_s=3.0, rng=random.Random(1))
    assert capped <= 3.0


# ---------------------------------------------------------------------------
# 2. durable ledger
# ---------------------------------------------------------------------------


def test_durable_ledger_records_fields_and_scrubs_secrets() -> None:
    ledger = RetryLedger(call_id="call-1", purpose="conversation", model="m1", max_retries=3)
    ledger.record(
        kind="retry", model="m1",
        base_url="https://user:pass@relay.example:8443/v1?api_key=sk-query",
        status=429, category="rate_limit", fault=FAULT_RATE_LIMIT,
        reason="rate_limit", retryable=True, retry=1, delay_s=2.5, will_retry=True,
        error="429 from relay: api_key=sk-live-secret Authorization: Bearer abc.def",
    )
    ledger.commit(model="m1", base_url="https://relay.example:8443/v1", usage={"input_tokens": 12})
    state = ledger.snapshot()

    attempt = state["attempts"][0]
    assert attempt["index"] == 0
    assert attempt["kind"] == "retry"
    assert attempt["status"] == 429
    assert attempt["fault"] == FAULT_RATE_LIMIT
    assert attempt["reason"] == "rate_limit"
    assert attempt["retryable"] is True
    assert attempt["retry"] == 1
    assert attempt["delay_s"] == pytest.approx(2.5)
    assert attempt["will_retry"] is True
    # Endpoint is host:port only; no userinfo, path or query ever reaches durable state.
    assert attempt["endpoint"] == "relay.example:8443"
    # Both the raw key and the bearer token are redacted.
    assert "sk-live-secret" not in attempt["error"]
    assert "abc.def" not in attempt["error"]
    assert "[REDACTED]" in attempt["error"]
    assert state["outcome"]["ok"] is True
    assert state["retries"] == 1
    assert state["attempt_count"] == 2
    assert state["reasons"] == ["rate_limit"]


def test_ledger_registry_exposes_the_latest_snapshot() -> None:
    first = RetryLedger(call_id="a")
    first.record(kind="initial", reason="transport")
    ledger_module.record_retry_state(first.call_id, first.snapshot())
    second = RetryLedger(call_id="b")
    second.fail(fault=FAULT_AUTH, reason="auth", status=401, error="bad key")
    ledger_module.record_retry_state(second.call_id, second.snapshot())

    assert ledger_module.get_retry_state("a")["attempt_count"] == 1
    latest = latest_retry_state()
    assert latest["call_id"] == "b"
    assert latest["outcome"]["fault"] == FAULT_AUTH


# ---------------------------------------------------------------------------
# 3. token meter (dsh-token-meter contracts)
# ---------------------------------------------------------------------------


def test_usage_meter_cache_buckets_are_disjoint_from_uncached_input() -> None:
    measurement = measure_usage({
        "prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100,
        "prompt_tokens_details": {"cached_tokens": 400, "reasoning_tokens": 25},
    })
    assert measurement.reported is True
    assert measurement.input_tokens == 1000          # billed prompt total
    assert measurement.cache_read_tokens == 400
    assert measurement.uncached_input_tokens == 600  # disjoint remainder
    assert measurement.output_tokens == 100
    assert measurement.reasoning_tokens == 25        # output subset
    assert measurement.total_tokens == 1100
    assert "cached_tokens" in measurement.cache_fields


def test_usage_meter_anthropic_cache_buckets_are_additive() -> None:
    measurement = measure_usage({
        "input_tokens": 10, "output_tokens": 3,
        "cache_read_input_tokens": 90, "cache_creation_input_tokens": 5,
    })
    # Anthropic's input_tokens excludes both cache buckets, so billed input is the sum.
    assert measurement.input_tokens == 105
    assert measurement.uncached_input_tokens == 10
    assert measurement.cache_read_tokens == 90
    assert measurement.cache_write_tokens == 5
    assert measurement.total_tokens == 108


def test_usage_meter_reasoning_cannot_exceed_output() -> None:
    measurement = measure_usage({"prompt_tokens": 10, "completion_tokens": 4,
                                 "completion_tokens_details": {"reasoning_tokens": 99}})
    assert measurement.output_tokens == 4
    assert measurement.reasoning_tokens == 4


def test_usage_meter_image_tokens_never_add_to_reported_prompt() -> None:
    estimate_side = measure_usage(None, estimated_input_tokens=500, image_tokens=800)
    assert estimate_side.source == "estimated"
    assert estimate_side.input_tokens == 500
    assert estimate_side.image_tokens == 800          # priced separately in the estimate

    reported = measure_usage({"prompt_tokens": 500, "completion_tokens": 9}, image_tokens=800)
    assert reported.input_tokens == 500               # provider already billed the images
    assert reported.image_tokens == 800                # recorded, not added


def test_token_meter_replaces_same_attempt_instead_of_double_counting() -> None:
    meter = TokenMeter(model="deepseek-v4", wire_model="deepseek-v4")
    payload = {"prompt_tokens": 300, "completion_tokens": 30}

    assert meter.record("attempt-1", payload) is True
    assert meter.record("attempt-1", payload) is False   # same attempt re-reported
    totals = meter.totals()
    assert totals["attempts"] == 1
    assert totals["input_tokens"] == 300
    assert totals["output_tokens"] == 30
    assert totals["total_tokens"] == 330


def test_token_meter_counts_each_retry_and_fallback_attempt_once() -> None:
    meter = TokenMeter(model="deepseek-v4")
    meter.record("a1", {"prompt_tokens": 100, "completion_tokens": 10}, kind="discarded:timeout")
    meter.record("a2", {"prompt_tokens": 120, "completion_tokens": 7}, kind="stream_fallback")
    totals = meter.totals()
    assert totals["attempts"] == 2
    assert totals["input_tokens"] == 220
    assert totals["output_tokens"] == 17
    assert totals["total_tokens"] == 237


def test_token_meter_cost_is_priced_once_per_attempt() -> None:
    meter = TokenMeter(model="deepseek-v4.1-flash", wire_model="deepseek-v4.1-flash")
    payload = {
        "prompt_tokens": 1000, "completion_tokens": 100,
        "prompt_tokens_details": {"cached_tokens": 400},
    }
    assert meter.record("a1", payload) is True
    cost = meter.totals()["cost_usd"]
    # 600 uncached * 0.30 + 400 cached * 0.006 + 100 output * 1.20 (USD / M tokens)
    assert cost == "0.0003024", cost
    # A repeated report for the same attempt replaces it: cost stays single-billed.
    assert meter.record("a1", payload) is False
    assert meter.totals()["cost_usd"] == cost


def test_usage_row_from_the_meter_flags_provider_usage() -> None:
    row = usage_meter.usage_row(
        {"prompt_tokens": 80, "completion_tokens": 20, "prompt_tokens_details": {"cached_tokens": 60}},
        request_id="r1", purpose="conversation", model="m", provider="p", wire_model="m",
    )
    assert row["input_tokens"] == 80
    assert row["cached_input_tokens"] == 60
    assert row["uncached_input_tokens"] == 20
    assert row["usage_available"] is True
    assert row["cache_usage_available"] is True

    estimated = usage_meter.usage_row(None, estimated_input_tokens=64, request_id="r2")
    assert estimated["input_tokens"] == 64
    assert estimated["usage_available"] is False
    assert estimated["cache_usage_available"] is False


# ---------------------------------------------------------------------------
# 4. routing (no UnboundLocalError, single custom-model route)
# ---------------------------------------------------------------------------


async def test_route_wire_model_resolves_both_branches_without_unbound_local() -> None:
    from atlas.engine.atlas_runtime import _route_wire_model

    models = [{"id": "m1", "litellm_model": "openai/wire-x", "native_model": "wire-x"}]

    class _Manager:
        model_router = None

        def list_models(self):
            return models

    # Legacy test-double branch (no ModelRouter): native id, never the prefix.
    assert await _route_wire_model(_Manager(), "m1", "conversation") == "wire-x"
    # Unknown id still answers deterministically instead of raising.
    assert await _route_wire_model(_Manager(), "missing", "conversation") == "missing"

    class _Router:
        async def resolve(self, model_id: str, purpose: str) -> SimpleNamespace:
            return SimpleNamespace(wire_model="", model="wired-model")

    class _Routed:
        model_router = _Router()

        def list_models(self):
            return models

    assert await _route_wire_model(_Routed(), "m1", "conversation") == "wired-model"


def test_custom_model_put_and_delete_are_registered_exactly_once() -> None:
    from atlas.api.model_routes_router import router as maintenance_router
    from atlas.api.models_settings_router import router as settings_router
    from atlas.models.routes import models_router

    path = "/api/models/custom/{model_id}"
    registrations = {"PUT": [], "DELETE": []}
    for router in (settings_router, models_router, maintenance_router):
        for route in router.routes:
            methods = getattr(route, "methods", set()) or set()
            if getattr(route, "path", "") == path:
                for method in methods:
                    if method in registrations:
                        registrations[method].append(route.endpoint.__module__)

    assert registrations["PUT"] == ["atlas.models.routes"], registrations
    assert registrations["DELETE"] == ["atlas.models.routes"], registrations


# ---------------------------------------------------------------------------
# 5. stream close on stall / cancellation / abandonment
# ---------------------------------------------------------------------------


async def test_close_stream_async_awaits_an_async_transport_aclose() -> None:
    stream = _AsyncOnlyStream()
    assert await mc._close_stream_async(stream) is True
    assert stream.aclose_calls == 1
    assert await mc._close_stream_async(None) is False


async def test_stalled_stream_is_closed_and_recorded(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("ATLAS_MODEL_FIRST_CHUNK_TIMEOUT", "0.05")
    monkeypatch.setenv("ATLAS_MODEL_STREAM_IDLE_TIMEOUT", "0.05")
    _patch_estimate(monkeypatch)
    stream = _StallingStream()
    router = _FakeRouter(
        {"primary": _route(model_id="primary")},
        {"primary": lambda: stream},
    )

    with pytest.raises(mc.ModelCallError):
        await _run_complete_stream(router, max_retries=0)

    for _ in range(100):
        if stream.aclose_calls:
            break
        await asyncio.sleep(0.005)
    assert stream.aclose_calls >= 1, "a stalled stream must release its HTTP response"
    assert stream.released.is_set()
    state = latest_retry_state()
    assert state is not None
    assert state["attempts"][0]["reason"] == "timeout"
    assert state["outcome"]["ok"] is False


async def test_cancelled_stream_is_closed_and_recorded(tmp_path, monkeypatch) -> None:
    _patch_estimate(monkeypatch)
    cancel_event = asyncio.Event()
    stream = _StallingStream()

    def handler() -> Any:
        cancel_event.set()  # user stop arrives right after the first chunk
        return stream

    router = _FakeRouter({"primary": _route(model_id="primary")}, {"primary": handler})
    with pytest.raises(asyncio.CancelledError):
        await _run_complete_stream(router, cancel_event=cancel_event, max_retries=0)

    assert stream.aclose_calls >= 1
    state = latest_retry_state()
    assert state["outcome"]["fault"] == "cancelled"


def test_resilient_stream_closes_the_iterator_when_the_consumer_abandons_it() -> None:
    closed: list[bool] = []

    class _Iterator:
        def __iter__(self):
            return self

        def __next__(self):
            return _chunk("streaming")

        def close(self) -> None:
            closed.append(True)

    manager = StreamResilienceManager(
        StreamResiliencePolicy(base_delay_s=0.0, jitter_ratio=0.0),
        sleep=lambda _seconds: None,
    )
    stream = resilient_stream(
        lambda: _Iterator(), None, manager.policy, key="relay|abandon", manager=manager,
    )
    assert next(stream)["choices"][0]["delta"]["content"] == "streaming"
    stream.close()
    assert closed == [True], "abandoning the stream must close the HTTP iterator"


# ---------------------------------------------------------------------------
# 6. FAULT_AUTH advances the fallback chain
# ---------------------------------------------------------------------------


async def test_auth_failure_advances_to_a_fallback_on_another_provider(
    tmp_path, monkeypatch,
) -> None:
    _patch_estimate(monkeypatch)
    primary = _route(model_id="primary", provider="p-one", base_url="https://one.example/v1")
    fallback = _route(model_id="fallback", provider="p-two", base_url="https://two.example/v1")

    def primary_stream() -> Any:
        raise _StatusError(401, "invalid api key")

    router = _FakeRouter(
        {"primary": primary, "fallback": fallback},
        {"primary": primary_stream,
         "fallback": _stream_of(_chunk("fallback ok"), _chunk("", "stop", OK_USAGE))},
    )
    result = await _run_complete_stream(
        router, fallback_models=["fallback"], max_retries=0,
    )

    assert result.text == "fallback ok"
    assert result.model == "fallback"
    assert router.stream_calls == ["primary", "fallback"]
    state = result.retry_state
    assert state["outcome"]["ok"] is True
    auth_attempt = state["attempts"][0]
    assert auth_attempt["fault"] == FAULT_AUTH
    assert auth_attempt["reason"] == "auth"
    assert auth_attempt["will_retry"] is False
    assert auth_attempt["denied_reason"] == "auth_error_fail_fast"
    assert state["attempts"][-1]["kind"] == "committed"


async def test_auth_verdict_pins_only_the_failed_endpoint_not_the_chain(
    tmp_path, monkeypatch,
) -> None:
    _patch_estimate(monkeypatch)
    # The credited provider hosts both the primary and the first fallback; after
    # a 401 neither must receive another request, but the next provider must.
    primary = _route(model_id="primary", provider="p-one", base_url="https://one.example/v1")
    same_provider = _route(
        model_id="same-provider", provider="p-one", base_url="https://one.example/v1",
        key="sk-other",
    )
    other = _route(model_id="other", provider="p-two", base_url="https://two.example/v1")

    def primary_stream() -> Any:
        raise _StatusError(401, "invalid api key")

    router = _FakeRouter(
        {"primary": primary, "same-provider": same_provider, "other": other},
        {"primary": primary_stream, "same-provider": _stream_of(_chunk("wrong")),
         "other": _stream_of(_chunk("right"), _chunk("", "stop", OK_USAGE))},
    )
    result = await _run_complete_stream(
        router, fallback_models=["same-provider", "other"], max_retries=0,
    )

    assert result.text == "right"
    assert router.stream_calls == ["primary", "other"], router.stream_calls


async def test_complete_with_retry_advances_on_auth_instead_of_raising() -> None:
    calls: list[str] = []

    class _Router:
        async def complete_for(self, model: str, purpose: str, messages: Any, **kwargs: Any):
            calls.append(model)
            if model == "primary":
                raise mc.ModelCallError("invalid api key", category="authentication", status=401)
            return CompletionResult(text=f"reply from {model}", usage={"prompt_tokens": 5,
                                                                       "completion_tokens": 1})

    result = await mc.complete_with_retry(
        _Router(), "primary", "repository_review", [{"role": "user", "content": "x"}],
        fallback_models=["fallback"], delays=(0,),
    )

    assert result.text == "reply from fallback"
    assert calls == ["primary", "fallback"]
    state = result.retry_state
    assert state["attempts"][0]["denied_reason"] == "auth_error_fallback"
    assert state["attempts"][0]["will_retry"] is False
    assert state["outcome"]["ok"] is True


async def test_complete_resilient_delegates_to_the_single_authority(monkeypatch) -> None:
    from atlas.models.resilient import complete_resilient

    monkeypatch.setattr("atlas.config.load_user_settings",
                        lambda: {"fallback_chain": ["configured-fallback"]})
    calls: list[str] = []

    class _Router:
        async def complete_for(self, model: str, purpose: str, messages: Any, **kwargs: Any):
            calls.append(model)
            if model == "primary":
                raise mc.ModelCallError("invalid api key", category="authentication", status=401)
            return CompletionResult(text="configured reply")

    result = await complete_resilient(
        _Router(), "primary", "repository_review", [{"role": "user", "content": "x"}],
    )

    assert result.text == "configured reply"
    assert calls == ["primary", "configured-fallback"]
    state = latest_retry_state()
    assert state["call_id"].startswith("aux:")
    assert state["attempts"][0]["fault"] == FAULT_AUTH
    assert state["outcome"]["ok"] is True


async def test_parked_retry_state_is_durable_during_the_wait(monkeypatch) -> None:
    """DSH appends the retry event *before* its wait; the ledger must too."""
    sleeps: list[tuple[float, dict | None]] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append((seconds, latest_retry_state()))

    monkeypatch.setattr(mc.asyncio, "sleep", fake_sleep)
    calls: list[str] = []
    primary_attempts = [0]

    class _Router:
        async def complete_for(self, model: str, purpose: str, messages: Any, **kwargs: Any):
            calls.append(model)
            if model == "primary":
                primary_attempts[0] += 1
                if primary_attempts[0] == 1:
                    raise mc.ModelCallError(
                        "slow down", category="rate_limit", status=429,
                        retryable=True, retry_after_seconds=1.25,
                    )
            return CompletionResult(text="done on retry")

    result = await mc.complete_with_retry(
        _Router(), "primary", "review", [{"role": "user", "content": "x"}],
        fallback_models=["fallback"], delays=(0, 3),
    )

    assert result.text == "done on retry"
    assert calls == ["primary", "primary"]
    assert len(sleeps) == 1
    waited, parked = sleeps[0]
    assert waited == pytest.approx(1.25)          # Retry-After honoured verbatim
    assert parked is not None, "the retry must be durable while the wait runs"
    assert parked["outcome"] == {}, "the parked state is not a terminal outcome"
    entry = parked["attempts"][-1]
    assert entry["reason"] == "rate_limit"
    assert entry["will_retry"] is True
    assert entry["delay_s"] == pytest.approx(1.25)


async def test_retry_after_beyond_the_cap_advances_instead_of_idling(monkeypatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(mc.asyncio, "sleep", fake_sleep)
    calls: list[str] = []

    class _Router:
        async def complete_for(self, model: str, purpose: str, messages: Any, **kwargs: Any):
            calls.append(model)
            if model == "primary":
                raise mc.ModelCallError(
                    "quota window closed", category="rate_limit", status=429,
                    retryable=True, retry_after_seconds=3600.0,
                )
            return CompletionResult(text="fallback reply")

    result = await mc.complete_with_retry(
        _Router(), "primary", "review", [{"role": "user", "content": "x"}],
        fallback_models=["fallback"], delays=(0, 3, 8),
    )

    # The authority's default cap is 30s (DSH maxDelayMs); 3600s must not park.
    assert mc.DEFAULT_MAX_DELAY_S == 30.0
    assert result.text == "fallback reply"
    assert sleeps == [], "a Retry-After beyond the cap must not park the call"
    assert calls == ["primary", "fallback"]
    first = result.retry_state["attempts"][0]
    assert first["reason"] == "rate_limit"
    assert first["denied_reason"] == "retry_after_beyond_cap"


# ---------------------------------------------------------------------------
# 7. end-to-end through the real ModelRouter + a real loopback provider
# ---------------------------------------------------------------------------


class _KeyManager:
    """Minimal model manager the real ModelRouter resolves against."""

    def __init__(self, base_url: str, rows: list[dict]) -> None:
        self._base_url = base_url
        self.rows = rows
        self.model_router = ModelRouter(self)
        self.gateway_base_url = ""
        self.gateway_api_key = ""

    def list_models(self):
        return list(self.rows)

    def provider_config(self, provider_id: str) -> dict:
        return {"base_url": self._base_url, "keys": [{"id": "fixture-key"}]}

    def resolve_api_key(self, provider_id: str):
        return "sk-fixture-key"

    def credential_pool(self, provider_id: str):
        return None

    def get_api_mode_override(self, provider_id: str):
        return None

    def get_api_mode_probe(self, provider_id: str):
        return None

    def set_api_mode_probe(self, provider_id: str, value: dict) -> None:
        pass


def _manager(base_url: str) -> _KeyManager:
    return _KeyManager(base_url, [{
        "id": "fake-model", "provider": "atlas-fixture", "atlas_provider": "atlas-fixture",
        "litellm_model": "openai/fake-model", "native_model": "fake-model",
        "max_output_tokens": 256,
    }])


async def test_retry_after_429_is_honoured_and_usage_is_metered_once(
    tmp_path, monkeypatch,
) -> None:
    import random

    _patch_estimate(monkeypatch, 64)
    monkeypatch.setattr(mc, "_backoff", lambda _index: 0.0)
    monkeypatch.setattr(random, "uniform", lambda _a, _b: 1.0)
    parked_during_wait: list[dict | None] = []

    async def fake_sleep(seconds: float) -> None:
        parked_during_wait.append(latest_retry_state())

    monkeypatch.setattr(mc.asyncio, "sleep", fake_sleep)

    with FakeLLMServer([
        Error(429, "slow down", retry_after=0.01),
        Text("hello from the retry", prompt_tokens=120, completion_tokens=7, cached_tokens=100),
    ]) as fake:
        home = tmp_path / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        manager = _manager(fake.base_url)
        agent = _FakeAgent(manager.model_router)

        result = await mc.complete_stream(
            agent, "fake-model", [{"role": "user", "content": "hi"}], [_TOOL],
            max_retries=2, fallback_models=[],
        )

        assert result.text == "hello from the retry"
        assert result.attempts == 2
        assert len(fake.main_requests()) == 2

    state = result.retry_state
    assert [item["reason"] for item in state["attempts"]] == ["rate_limit", "ok"]
    retry = state["attempts"][0]
    assert retry["status"] == 429
    assert retry["will_retry"] is True
    assert retry["delay_s"] == pytest.approx(0.01), "Retry-After must set the delay"
    assert state["outcome"]["ok"] is True
    assert state["retries"] == 1
    # The kernel persisted the scheduled retry before the wait itself.
    assert parked_during_wait, "the kernel must sleep after persisting the decision"
    assert parked_during_wait[0] is not None
    assert parked_during_wait[0]["attempts"][0]["reason"] == "rate_limit"
    assert parked_during_wait[0]["attempts"][0]["will_retry"] is True
    assert parked_during_wait[0]["outcome"] == {}

    tokens = state["tokens"]
    assert tokens["attempts"] == 1
    assert tokens["input_tokens"] == 120
    assert tokens["cache_read_tokens"] == 100
    assert tokens["uncached_input_tokens"] == 20
    assert tokens["output_tokens"] == 7


class _ScriptedProvider:
    """Loopback OpenAI provider: break the SSE body before any chunk, then reply JSON.

    ``script`` entries are ``"break"`` (send SSE headers + a keep-alive comment,
    then close the socket with no data chunk — a relay that dies mid-handshake)
    or ``"json"``. The non-stream fallback request is answered by ``"json"``.
    ``connections_closed`` is server-side evidence that each connection was
    actually released rather than parked.
    """

    def __init__(self, script: list[str], reply: str = "fallback reply text") -> None:
        import json as _json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self._script = list(script)
        self.reply = reply
        self.requests: list[dict[str, Any]] = []
        self.connections_closed = 0
        self._lock = threading.Lock()
        provider = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                try:
                    body = _json.loads(raw or b"{}")
                except ValueError:
                    body = {}
                with provider._lock:
                    provider.requests.append(body)
                    mode = provider._script.pop(0) if provider._script else "json"
                if mode == "break":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    # Abrupt reset (SO_LINGER 0 -> RST), exactly what a relay does
                    # when it drops a half-open TLS stream: the client must see a
                    # transport failure, not a clean end-of-body.
                    import socket
                    import struct

                    self.connection.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0),
                    )
                    self.connection.close()
                    self.close_connection = True
                    return
                payload = {
                    "id": "chatcmpl-local", "object": "chat.completion",
                    "choices": [{"index": 0, "message": {
                        "role": "assistant", "content": provider.reply,
                    }, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 90, "completion_tokens": 6,
                              "total_tokens": 96,
                              "prompt_tokens_details": {"cached_tokens": 40}},
                }
                data = _json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
                self.close_connection = True

            def finish(self) -> None:
                try:
                    super().finish()
                finally:
                    with provider._lock:
                        provider.connections_closed += 1

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "_ScriptedProvider":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


async def test_stream_break_degrades_to_non_stream_and_records_the_fallback(
    tmp_path, monkeypatch,
) -> None:
    _patch_estimate(monkeypatch, 64)
    # Bound the kernel's own retry machinery: this test is about the stream
    # layer's single degradation, and a broken relay must not spend the run
    # budget in 5s/10s connection backoffs.
    monkeypatch.setenv("ATLAS_MODEL_RETRY_BUDGET_SECONDS", "0")
    monkeypatch.setenv("ATLAS_TRANSIENT_NETWORK_MAX_RETRIES", "0")
    configure_stream_resilience(StreamResiliencePolicy(
        max_stream_attempts=2, fallback_after=2, enable_fallback=True,
        base_delay_s=0.0, jitter_ratio=0.0, total_budget_s=5.0,
    ))
    with _ScriptedProvider(["break", "break", "json"]) as provider:
        home = tmp_path / "engine"
        write_atlas_home(home, provider.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        manager = _manager(provider.base_url)
        agent = _FakeAgent(manager.model_router)

        result = await mc.complete_stream(
            agent, "fake-model", [{"role": "user", "content": "hi"}], [_TOOL],
            max_retries=0, fallback_models=[],
        )

        assert result.text == "fallback reply text"
        # Two broken streams, then one non-stream request.
        assert len(provider.requests) == 3, provider.requests
        assert provider.requests[0].get("stream") is True
        assert provider.requests[-1].get("stream") is False
        assert provider.connections_closed >= 3, provider.connections_closed

    state = result.retry_state
    assert state["stream_fallbacks"] == 1
    fallback_entries = [item for item in state["attempts"] if item["kind"] == "stream_fallback"]
    assert fallback_entries, state["attempts"]
    assert fallback_entries[0]["denied_reason"] == "stream_degraded_to_non_stream"
    assert fallback_entries[0]["reason"], "the degradation reason is recorded"
    assert state["outcome"]["ok"] is True
    # The single non-stream reply is metered once, with its cache hit bucket.
    assert state["tokens"]["attempts"] == 1
    assert state["tokens"]["input_tokens"] == 90
    assert state["tokens"]["cache_read_tokens"] == 40
    assert state["tokens"]["uncached_input_tokens"] == 50