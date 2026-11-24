"""Wave 8 W8-4: model stream resilience.

All tests are unit-marked (``addopts = -m unit``): fake transports, fake clock
and fake sleep only. They exercise the exact exception shapes the real relay
produced in Wave 7 (``SSL: UNEXPECTED_EOF_WHILE_READING`` surfaced as
``httpx.ReadError``).
"""

from __future__ import annotations

from typing import Any, Iterator

import httpx
import pytest

from atlas.models import router as router_module
from atlas.models.router import ModelRouter, RouteSpec
from atlas.models.stream_resilience import (
    StreamCircuitOpen,
    StreamDegradation,
    StreamResiliencePolicy,
    configure_stream_resilience,
    get_stream_resilience_manager,
    is_transport_stream_error,
    reset_stream_resilience,
    resilient_stream,
    stream_failure_reason,
)

TLS_EOF = "SSL: UNEXPECTED_EOF_WHILE_READING"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _policy(**overrides: Any) -> StreamResiliencePolicy:
    values = dict(
        max_stream_attempts=3, fallback_after=2, enable_fallback=True,
        base_delay_s=0.5, max_delay_s=4.0, jitter_ratio=0.0,
        total_budget_s=25.0, circuit_failure_threshold=3, circuit_open_seconds=45.0,
    )
    values.update(overrides)
    return StreamResiliencePolicy(**values)


def _manager(clock: FakeClock, **overrides: Any):
    return configure_stream_resilience(_policy(**overrides), clock=clock.clock, sleep=clock.sleep)


@pytest.fixture(autouse=True)
def _restore_global_manager():
    yield
    reset_stream_resilience()


def test_transport_classification_matches_wave7_error_shapes() -> None:
    eof = httpx.ReadError(TLS_EOF)
    assert is_transport_stream_error(eof) is True
    assert stream_failure_reason(eof) == "tls_unexpected_eof_while_reading"
    assert is_transport_stream_error(httpx.RemoteProtocolError("peer closed connection")) is True
    assert stream_failure_reason(
        httpx.ReadError("[SSL: RECORD_LAYER_FAILURE] EOF occurred in violation of protocol")
    ) == "tls_eof_violation"
    request = httpx.Request("POST", "https://relay.invalid/v1/chat/completions")
    auth = httpx.HTTPStatusError(
        "401", request=request, response=httpx.Response(401, request=request),
    )
    assert is_transport_stream_error(auth) is False
    assert is_transport_stream_error(ValueError("bad payload")) is False


@pytest.mark.unit
def test_retry_uses_exponential_backoff_and_jitter() -> None:
    clock = FakeClock()
    calls = {"opened": 0}

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        if calls["opened"] < 3:
            raise httpx.ReadError(TLS_EOF)
        yield {"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]}

    chunks = list(resilient_stream(
        open_stream, None, _policy(fallback_after=3),
        key="relay|m", manager=_manager(clock, fallback_after=3),
    ))

    assert calls["opened"] == 3
    assert clock.sleeps == [0.5, 1.0]  # 0.5 * 2^0, 0.5 * 2^1, no jitter
    assert chunks == [{"choices": [{"delta": {"content": "OK"}, "finish_reason": "stop"}]}]


@pytest.mark.unit
def test_retry_budget_stops_before_sleeping_past_deadline() -> None:
    clock = FakeClock()
    calls = {"opened": 0}

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        raise httpx.ReadError(TLS_EOF)

    policy = _policy(max_stream_attempts=5, fallback_after=99, enable_fallback=False,
                     base_delay_s=10.0, max_delay_s=10.0, total_budget_s=12.0)
    manager = configure_stream_resilience(policy, clock=clock.clock, sleep=clock.sleep)
    with pytest.raises(httpx.ReadError):
        list(resilient_stream(open_stream, None, policy, key="relay|budget", manager=manager))

    # First retry sleep (10s) fits; the second would exceed the 12s budget.
    assert clock.sleeps == [10.0]
    assert calls["opened"] == 2


@pytest.mark.unit
def test_stream_to_non_stream_fallback_happens_once_and_records_marker() -> None:
    clock = FakeClock()
    calls = {"opened": 0, "fallback": 0}
    observed: list[StreamDegradation] = []

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        raise httpx.ReadError(TLS_EOF)

    def fallback() -> dict[str, Any]:
        calls["fallback"] += 1
        return {
            "choices": [{
                "message": {"content": "real answer", "reasoning_content": "thought"},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }

    manager = _manager(clock)
    manager.add_observer(observed.append)
    chunks = list(resilient_stream(
        open_stream, fallback, manager.policy, key="relay|fallback", manager=manager,
    ))

    assert calls == {"opened": 2, "fallback": 1}
    assert chunks[0]["choices"][0]["delta"]["content"] == "real answer"
    assert chunks[0]["choices"][0]["delta"]["reasoning_content"] == "thought"
    assert chunks[0]["choices"][0]["finish_reason"] == "stop"
    assert chunks[0]["usage"]["total_tokens"] == 5
    marker = manager.last_degradation()
    assert marker is not None
    assert marker.reason == "tls_unexpected_eof_while_reading"
    assert marker.attempts == 2
    assert marker.fallback_used is True
    assert marker.transport_failures == 2
    assert marker.elapsed_ms == 500  # one 0.5s retry sleep
    assert marker.circuit_state == "closed"
    assert observed == [marker]
    assert manager.snapshot("relay|fallback")["relay|fallback"]["state"] == "closed"


@pytest.mark.unit
def test_fallback_failure_is_not_retried_again() -> None:
    clock = FakeClock()
    calls = {"opened": 0, "fallback": 0}

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        raise httpx.ReadError(TLS_EOF)

    def fallback() -> dict[str, Any]:
        calls["fallback"] += 1
        raise httpx.ReadTimeout("fallback timed out")

    manager = _manager(clock, circuit_failure_threshold=2)
    with pytest.raises(httpx.ReadError, match="UNEXPECTED_EOF"):
        list(resilient_stream(
            open_stream, fallback, manager.policy, key="relay|fallback-fail", manager=manager,
        ))

    assert calls == {"opened": 2, "fallback": 1}
    # One exhausted call counts as one breaker failure, so a threshold of 2
    # is not reached yet.
    assert manager.snapshot("relay|fallback-fail")["relay|fallback-fail"]["failures"] == 1


@pytest.mark.unit
def test_circuit_opens_half_opens_and_closes() -> None:
    clock = FakeClock()
    calls = {"opened": 0}
    manager = _manager(clock, max_stream_attempts=1, fallback_after=99,
                       enable_fallback=False, circuit_failure_threshold=2,
                       circuit_open_seconds=10.0)

    def failing() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        raise httpx.ReadError(TLS_EOF)

    for _ in range(2):
        with pytest.raises(httpx.ReadError):
            list(resilient_stream(failing, None, manager.policy, key="relay|circuit", manager=manager))
    assert manager.snapshot("relay|circuit")["relay|circuit"]["state"] == "open"

    # Open: fail fast without touching the network.
    with pytest.raises(StreamCircuitOpen):
        list(resilient_stream(failing, None, manager.policy, key="relay|circuit", manager=manager))
    assert calls["opened"] == 2

    # Half-open after the cooldown: one probe is allowed and success closes it.
    clock.now += 10.0

    def healthy() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        yield {"choices": [{"delta": {"content": "back"}, "finish_reason": "stop"}]}

    chunks = list(resilient_stream(healthy, None, manager.policy, key="relay|circuit", manager=manager))
    assert chunks[0]["choices"][0]["delta"]["content"] == "back"
    assert calls["opened"] == 3
    snapshot = manager.snapshot("relay|circuit")["relay|circuit"]
    assert snapshot["state"] == "closed"
    assert snapshot["failures"] == 0


@pytest.mark.unit
def test_half_open_failure_reopens_the_circuit() -> None:
    clock = FakeClock()
    manager = _manager(clock, max_stream_attempts=1, fallback_after=99,
                       enable_fallback=False, circuit_failure_threshold=1,
                       circuit_open_seconds=5.0)

    def failing() -> Iterator[dict[str, Any]]:
        raise httpx.ReadError(TLS_EOF)

    with pytest.raises(httpx.ReadError):
        list(resilient_stream(failing, None, manager.policy, key="relay|reopen", manager=manager))
    clock.now += 5.0
    with pytest.raises(httpx.ReadError):
        list(resilient_stream(failing, None, manager.policy, key="relay|reopen", manager=manager))
    snapshot = manager.snapshot("relay|reopen")["relay|reopen"]
    assert snapshot["state"] == "open"
    assert snapshot["failures"] == 2


@pytest.mark.unit
def test_non_transport_errors_are_not_retried_and_do_not_fallback() -> None:
    clock = FakeClock()
    calls = {"opened": 0, "fallback": 0}
    request = httpx.Request("POST", "https://relay.invalid/v1/chat/completions")
    auth_error = httpx.HTTPStatusError(
        "401", request=request, response=httpx.Response(401, request=request),
    )

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        raise auth_error

    def fallback() -> dict[str, Any]:
        calls["fallback"] += 1
        return {"choices": [{"message": {"content": "nope"}, "finish_reason": "stop"}]}

    manager = _manager(clock)
    with pytest.raises(httpx.HTTPStatusError):
        list(resilient_stream(open_stream, fallback, manager.policy,
                              key="relay|auth", manager=manager))

    assert calls == {"opened": 1, "fallback": 0}
    assert manager.last_degradation() is None


@pytest.mark.unit
def test_mid_stream_transport_failure_is_not_replayed_or_fallbacked() -> None:
    clock = FakeClock()
    calls = {"opened": 0, "fallback": 0}

    def open_stream() -> Iterator[dict[str, Any]]:
        calls["opened"] += 1
        yield {"choices": [{"delta": {"content": "part"}, "finish_reason": None}]}
        raise httpx.ReadError(TLS_EOF)

    def fallback() -> dict[str, Any]:
        calls["fallback"] += 1
        return {"choices": [{"message": {"content": "duplicate"}, "finish_reason": "stop"}]}

    manager = _manager(clock)
    stream = resilient_stream(open_stream, fallback, manager.policy,
                              key="relay|partial", manager=manager)
    assert next(stream)["choices"][0]["delta"]["content"] == "part"
    with pytest.raises(httpx.ReadError):
        next(stream)

    assert calls == {"opened": 1, "fallback": 0}
    assert manager.snapshot("relay|partial")["relay|partial"]["failures"] == 1


# --------------------------------------------------------------------------
# ModelRouter integration: the production sync stream path, not just the helper.
# --------------------------------------------------------------------------


class _DummySemaphore:
    def acquire(self) -> None:
        return None

    def release(self) -> None:
        return None


def _route() -> RouteSpec:
    return RouteSpec(
        provider="test-relay", api_mode="chat_completions", model="test-model",
        base_url="https://relay.invalid/v1", purpose="conversation",
        wire_model="test-model", model_id="test-model",
    )


@pytest.mark.unit
def test_router_stream_retries_tls_eof_then_succeeds(monkeypatch) -> None:
    clock = FakeClock()
    manager = _manager(clock, fallback_after=3)
    attempts = {"count": 0}

    def fake_stream(route, messages, kwargs, network, *, allow_transport_retries=True,
                    on_response=None, retry_allowed=None):
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise httpx.ReadError(TLS_EOF)
        yield {"choices": [{"delta": {"content": "recovered"}, "finish_reason": "stop"}]}

    monkeypatch.setattr(router_module, "_stream_completion", fake_stream)
    monkeypatch.setattr(router_module, "_provider_semaphore", lambda route: _DummySemaphore())
    monkeypatch.setattr(router_module, "_provider_timeout", lambda route, *, streaming: 5.0)

    router = ModelRouter(object())
    stream = router.stream(_route(), [{"role": "user", "content": "hi"}])
    chunks = list(stream)

    assert attempts["count"] == 3
    assert clock.sleeps == [0.5, 1.0]
    assert chunks[0]["choices"][0]["delta"]["content"] == "recovered"


@pytest.mark.unit
def test_router_stream_falls_back_to_non_stream_once(monkeypatch) -> None:
    clock = FakeClock()
    manager = _manager(clock)
    calls = {"stream": 0, "nonstream": 0}

    def fake_stream(route, messages, kwargs, network, *, allow_transport_retries=True,
                    on_response=None, retry_allowed=None):
        calls["stream"] += 1
        raise httpx.ReadError(TLS_EOF)

    def fake_post(route, messages, kwargs, network, *, allow_transport_retries=True):
        calls["nonstream"] += 1
        assert kwargs.get("stream") is None
        assert "stream_options" not in kwargs
        return {
            "choices": [{"message": {"content": "non-stream answer"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        }

    monkeypatch.setattr(router_module, "_stream_completion", fake_stream)
    monkeypatch.setattr(router_module, "_post_completion", fake_post)
    monkeypatch.setattr(router_module, "_provider_semaphore", lambda route: _DummySemaphore())
    monkeypatch.setattr(router_module, "_provider_timeout", lambda route, *, streaming: 5.0)

    router = ModelRouter(object())
    chunks = list(router.stream(_route(), [{"role": "user", "content": "hi"}]))

    assert calls == {"stream": 2, "nonstream": 1}
    assert chunks[0]["choices"][0]["delta"]["content"] == "non-stream answer"
    marker = get_stream_resilience_manager().last_degradation()
    assert marker is not None and marker.fallback_used is True
    assert marker.attempts == 2


@pytest.mark.unit
def test_router_stream_circuit_open_skips_network(monkeypatch) -> None:
    clock = FakeClock()
    _manager(clock, max_stream_attempts=1, fallback_after=99, enable_fallback=False,
             circuit_failure_threshold=1, circuit_open_seconds=30.0)
    calls = {"count": 0}

    def fake_stream(route, messages, kwargs, network, *, allow_transport_retries=True,
                    on_response=None, retry_allowed=None):
        calls["count"] += 1
        raise httpx.ReadError(TLS_EOF)

    monkeypatch.setattr(router_module, "_stream_completion", fake_stream)
    monkeypatch.setattr(router_module, "_provider_semaphore", lambda route: _DummySemaphore())
    monkeypatch.setattr(router_module, "_provider_timeout", lambda route, *, streaming: 5.0)

    router = ModelRouter(object())
    with pytest.raises(httpx.ReadError):
        list(router.stream(_route(), [{"role": "user", "content": "hi"}]))
    with pytest.raises(StreamCircuitOpen):
        list(router.stream(_route(), [{"role": "user", "content": "hi"}]))
    assert calls["count"] == 1