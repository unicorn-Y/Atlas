"""Resilience for the model streaming channel.

The relay used by the desktop app occasionally drops a TLS stream mid-handshake
or mid-response with ``SSL: UNEXPECTED_EOF_WHILE_READING`` / ``EOF occurred in
violation of protocol``. The plain pooled transport retries a failed
``send()``, but once the SSE body has started ``iter_lines()`` raises and the
whole call dies. This module adds three layers above the transport:

* bounded retry of *transport* failures with exponential backoff and jitter;
* one controlled non-stream fallback after consecutive streaming transport
  failures, recorded as a structured degradation marker;
* a per-route circuit breaker (closed → open → half-open → closed) so an
  unavailable relay fails fast instead of burning the run budget.

Only transport errors are retried. Authentication, invalid request, content
filter and HTTP status errors propagate untouched. Clock, sleep and jitter
source are injectable so tests are deterministic and fast.
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Iterable, Iterator

import httpx

logger = logging.getLogger("atlas.models.stream_resilience")

# Message fragments observed when a TLS relay terminates a chunked stream.
# ``httpx`` surfaces these as ReadError/RemoteProtocolError, but the message is
# the only stable discriminator across httpx/OpenSSL versions, so we match both
# the type and the text.
_TLS_EOF_MARKERS = (
    "unexpected_eof_while_reading",
    "unexpected eof",
    "eof occurred in violation",
    "record layer failure",
    "wrong version number",
    "[ssl:",
    "ssl handshake",
)
_TRANSPORT_TYPES: tuple[type[BaseException], ...] = (
    httpx.NetworkError,
    httpx.ProtocolError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteError,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    ConnectionError,
    TimeoutError,
    OSError,
)


def is_transport_stream_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a transient transport failure worth retrying.

    ``httpx.HTTPStatusError`` is explicitly excluded: a 401/400/429 is an
    answer from the provider, not a broken stream, and the caller's error
    classifier owns those retry decisions.
    """
    if isinstance(exc, (httpx.HTTPStatusError, httpx.InvalidURL, ValueError, TypeError)):
        return False
    if isinstance(exc, _TRANSPORT_TYPES):
        return True
    text = f"{type(exc).__name__}: {exc}".casefold()
    return any(marker in text for marker in _TLS_EOF_MARKERS) or any(
        marker in text for marker in (
            "connection reset", "broken pipe", "incomplete chunked read",
            "server disconnected", "stream closed", "connection aborted",
        )
    )


def stream_failure_reason(exc: BaseException) -> str:
    """Stable, log-friendly classification of a streaming transport failure."""
    text = f"{type(exc).__name__}: {exc}".casefold()
    if "unexpected_eof_while_reading" in text:
        return "tls_unexpected_eof_while_reading"
    if "eof occurred in violation" in text:
        return "tls_eof_violation"
    if "record layer failure" in text:
        return "tls_record_layer_failure"
    if "wrong version number" in text:
        return "tls_wrong_version"
    if "timed out" in text or "timeout" in text:
        return "stream_timeout"
    if "connection reset" in text or "connection reset" in type(exc).__name__.casefold():
        return "connection_reset"
    if "incomplete chunked read" in text:
        return "incomplete_chunked_read"
    if isinstance(exc, httpx.RemoteProtocolError):
        return "remote_protocol_error"
    return "transport_stream_error"


class StreamCircuitOpen(RuntimeError):
    """Raised without touching the network while a route's breaker is open."""

    def __init__(self, key: str, retry_in_s: float) -> None:
        self.key = key
        self.retry_in_s = max(0.0, float(retry_in_s))
        super().__init__(
            f"Model stream circuit is open for {key}; retry in {self.retry_in_s:.0f}s"
        )


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class StreamCircuitBreaker:
    """One breaker per provider/base_url/model route.

    ``failure_threshold`` counts *exhausted stream calls* (all transport
    attempts and the fallback failed), not individual attempts: one bad run
    should not open the circuit in the middle of its own retry budget.
    """

    failure_threshold: int = 3
    open_seconds: float = 45.0
    clock: Callable[[], float] = time.monotonic
    state: CircuitState = CircuitState.CLOSED
    failures: int = 0
    opened_at: float | None = None
    half_open_probe: bool = False
    last_failure_at: float | None = None
    last_success_at: float | None = None

    def _lock(self) -> threading.Lock:
        lock = getattr(self, "_guard", None)
        if lock is None:
            lock = threading.Lock()
            object.__setattr__(self, "_guard", lock)
        return lock

    def allow_request(self) -> bool:
        with self._lock():
            if self.state is CircuitState.CLOSED:
                return True
            now = self.clock()
            if self.state is CircuitState.OPEN:
                if self.opened_at is not None and now - self.opened_at < self.open_seconds:
                    return False
                self.state = CircuitState.HALF_OPEN
                self.half_open_probe = True
                return True
            # HALF_OPEN: exactly one probe at a time.
            if self.half_open_probe:
                return False
            self.half_open_probe = True
            return True

    def retry_after(self) -> float:
        with self._lock():
            if self.state is not CircuitState.OPEN or self.opened_at is None:
                return 0.0
            return max(0.0, self.open_seconds - (self.clock() - self.opened_at))

    def record_success(self) -> None:
        with self._lock():
            self.state = CircuitState.CLOSED
            self.failures = 0
            self.opened_at = None
            self.half_open_probe = False
            self.last_success_at = self.clock()

    def record_failure(self) -> None:
        with self._lock():
            self.failures += 1
            self.last_failure_at = self.clock()
            self.half_open_probe = False
            if self.state is CircuitState.HALF_OPEN or self.failures >= self.failure_threshold:
                self.state = CircuitState.OPEN
                self.opened_at = self.clock()

    def snapshot(self) -> dict[str, Any]:
        with self._lock():
            retry_in = 0.0
            if self.state is CircuitState.OPEN and self.opened_at is not None:
                retry_in = max(0.0, self.open_seconds - (self.clock() - self.opened_at))
            return {
                "state": self.state.value,
                "failures": self.failures,
                "opened_at": self.opened_at,
                "retry_in_s": round(retry_in, 3),
                "failure_threshold": self.failure_threshold,
                "open_seconds": self.open_seconds,
            }


@dataclass(frozen=True)
class StreamResiliencePolicy:
    # Whole-stream attempts at this layer (the transport has its own pre-body retries).
    max_stream_attempts: int = 3
    # Consecutive streaming transport failures before one non-stream fallback.
    fallback_after: int = 2
    enable_fallback: bool = True
    base_delay_s: float = 0.5
    max_delay_s: float = 4.0
    jitter_ratio: float = 0.25
    total_budget_s: float = 25.0
    circuit_failure_threshold: int = 3
    circuit_open_seconds: float = 45.0


@dataclass
class StreamDegradation:
    """Structured marker for one controlled stream → non-stream fallback."""

    reason: str
    attempts: int
    fallback_used: bool
    elapsed_ms: int
    provider: str = ""
    model: str = ""
    transport_failures: int = 0
    error: str = ""
    circuit_state: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "attempts": self.attempts,
            "fallback_used": self.fallback_used,
            "elapsed_ms": self.elapsed_ms,
            "provider": self.provider,
            "model": self.model,
            "transport_failures": self.transport_failures,
            "error": self.error,
            "circuit_state": self.circuit_state,
        }


class StreamResilienceManager:
    """Owns the policy, breaker registry, clock/sleep seams and degradation log."""

    def __init__(
        self,
        policy: StreamResiliencePolicy | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.policy = policy or StreamResiliencePolicy()
        self.clock = clock
        self.sleep = sleep
        self.rng = rng or random.Random()
        self._breakers: dict[str, StreamCircuitBreaker] = {}
        self._lock = threading.Lock()
        self._observers: list[Callable[[StreamDegradation], None]] = []
        self._degradations: list[StreamDegradation] = []

    def breaker(self, key: str) -> StreamCircuitBreaker:
        with self._lock:
            breaker = self._breakers.get(key)
            if breaker is None:
                breaker = StreamCircuitBreaker(
                    failure_threshold=self.policy.circuit_failure_threshold,
                    open_seconds=self.policy.circuit_open_seconds,
                    clock=self.clock,
                )
                self._breakers[key] = breaker
            return breaker

    def snapshot(self, key: str | None = None) -> dict[str, Any]:
        with self._lock:
            keys = [key] if key is not None else sorted(self._breakers)
        return {str(item): self.breaker(str(item)).snapshot() for item in keys}

    def reset(self) -> None:
        with self._lock:
            self._breakers.clear()
            self._degradations.clear()

    def add_observer(self, callback: Callable[[StreamDegradation], None]) -> Callable[[], None]:
        with self._lock:
            self._observers.append(callback)

        def remove() -> None:
            with self._lock:
                if callback in self._observers:
                    self._observers.remove(callback)

        return remove

    def degradations(self) -> list[StreamDegradation]:
        with self._lock:
            return list(self._degradations)

    def last_degradation(self) -> StreamDegradation | None:
        with self._lock:
            return self._degradations[-1] if self._degradations else None

    def _record(self, marker: StreamDegradation) -> None:
        payload = marker.as_dict()
        logger.warning(
            "model_stream_degraded %s",
            json.dumps(payload, ensure_ascii=False, sort_keys=True),
            extra={**payload, "event": "model_stream_degraded"},
        )
        with self._lock:
            self._degradations.append(marker)
            self._degradations = self._degradations[-50:]
            observers = list(self._observers)
        for callback in observers:
            try:
                callback(marker)
            except Exception:
                logger.debug("stream degradation observer failed", exc_info=True)

    def delay_for_attempt(self, attempt_index: int) -> float:
        """Exponential backoff with symmetric jitter. ``attempt_index`` starts at 0."""
        base = min(self.policy.max_delay_s, self.policy.base_delay_s * (2 ** max(0, attempt_index)))
        if self.policy.jitter_ratio <= 0:
            return max(0.0, base)
        jitter = base * self.policy.jitter_ratio * (self.rng.random() * 2.0 - 1.0)
        return max(0.0, base + jitter)


def _close_iterator(iterator: Any) -> None:
    close = getattr(iterator, "close", None)
    if callable(close):
        try:
            close()
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
            pass


def _notify(observer: Callable[[dict[str, Any]], None] | None, event: dict[str, Any]) -> None:
    """Hand one structured retry fact to the durable-ledger sink, never raise."""
    if observer is None:
        return
    try:
        observer(event)
    except Exception:  # noqa: BLE001 - accounting must never break the stream
        logger.debug("stream resilience observer failed", exc_info=True)


def resilient_stream(
    open_stream: Callable[[], Iterable[Any]],
    fallback: Callable[[], Any] | None,
    policy: StreamResiliencePolicy,
    *,
    key: str,
    provider: str = "",
    model: str = "",
    endpoint: str = "",
    retry_allowed: Callable[[], bool] | None = None,
    manager: StreamResilienceManager,
    observer: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[Any]:
    """Iterate one model stream with retry, one fallback and a circuit breaker.

    Retries happen only before the first chunk is handed to the consumer. A
    transport failure after partial output cannot be replayed here: the caller
    (kernel.model_call) owns attempt-level overlap merging and would otherwise
    duplicate the answer on screen. Mid-stream failures therefore propagate
    unchanged after recording the circuit failure.

    Every transport attempt and the one controlled non-stream fallback is
    reported to ``observer`` (the kernel's durable ``RetryLedger`` sink), and
    the underlying iterator is closed on *every* exit path — including a
    consumer that abandons the generator mid-chunk (``GeneratorExit``), which
    previously left the HTTP response and its socket open.
    """
    breaker = manager.breaker(key)
    started = manager.clock()
    if not breaker.allow_request():
        raise StreamCircuitOpen(key, breaker.retry_after())

    attempts = 0
    transport_failures = 0
    emitted = False
    last_error: BaseException | None = None

    while attempts < policy.max_stream_attempts:
        if retry_allowed is not None and not retry_allowed():
            # The consumer aborted (user stop). End quietly; the managed stream
            # turns this into StopIteration. Never start a new network attempt
            # for a cancelled run.
            if last_error is None:
                return
            raise last_error
        if attempts:
            delay = manager.delay_for_attempt(attempts - 1)
            elapsed = manager.clock() - started
            if elapsed + delay > policy.total_budget_s:
                break
            _notify(observer, {
                "event": "retry_scheduled",
                "attempt": attempts,
                "delay_s": delay,
                "reason": stream_failure_reason(last_error) if last_error is not None else "transport",
                "provider": provider,
                "model": model,
                "endpoint": endpoint,
                "error": f"{type(last_error).__name__}: {last_error}" if last_error is not None else "",
            })
            manager.sleep(delay)
        attempts += 1
        iterator: Any = None
        try:
            iterator = open_stream()
            try:
                for chunk in iterator:
                    emitted = True
                    yield chunk
            finally:
                # Also runs for GeneratorExit: a consumer that stops early
                # (or a `close()` from the kernel) must release the underlying
                # HTTP response, not leak it until the garbage collector runs.
                _close_iterator(iterator)
            breaker.record_success()
            return
        except Exception as exc:  # noqa: BLE001 - transport errors are provider/httpx specific
            _close_iterator(iterator)
            if not is_transport_stream_error(exc):
                # A real answer arrived (or the caller is at fault): close a
                # half-open circuit and let the existing classifier decide.
                breaker.record_success()
                raise
            last_error = exc
            transport_failures += 1
            if emitted:
                breaker.record_failure()
                raise
            if (policy.enable_fallback and fallback is not None
                    and transport_failures >= policy.fallback_after):
                break

    # Every streaming attempt either failed before the first chunk or the
    # budget ran out. Use the one controlled non-stream fallback, if allowed.
    if (policy.enable_fallback and fallback is not None and not emitted
            and transport_failures >= policy.fallback_after):
        assert last_error is not None
        try:
            result = fallback()
            fallback_iterator = _fallback_chunks(result)
            try:
                for chunk in fallback_iterator:
                    emitted = True
                    yield chunk
            finally:
                _close_iterator(fallback_iterator)
            breaker.record_success()
            elapsed_ms = int((manager.clock() - started) * 1000)
            _notify(observer, {
                "event": "degradation",
                "reason": stream_failure_reason(last_error),
                "attempts": attempts,
                "elapsed_ms": elapsed_ms,
                "provider": provider,
                "model": model,
                "endpoint": endpoint,
                "transport_failures": transport_failures,
                "error": f"{type(last_error).__name__}: {last_error}"[:500],
            })
            manager._record(StreamDegradation(
                reason=stream_failure_reason(last_error),
                attempts=attempts,
                fallback_used=True,
                elapsed_ms=elapsed_ms,
                provider=provider,
                model=model,
                transport_failures=transport_failures,
                error=f"{type(last_error).__name__}: {last_error}"[:500],
                circuit_state=breaker.state.value,
            ))
            return
        except Exception as fallback_error:
            breaker.record_failure()
            if last_error is not None:
                try:
                    setattr(last_error, "fallback_error", fallback_error)
                except (AttributeError, TypeError):
                    pass
            raise last_error from fallback_error

    if last_error is not None:
        breaker.record_failure()
        if emitted:
            raise last_error
        raise last_error
    raise StreamCircuitOpen(key, breaker.retry_after())


def _fallback_chunks(result: Any) -> Iterator[dict[str, Any]]:
    """Shape one non-stream completion into the OpenAI SSE chunk contract."""

    def get(value: Any, name: str, default: Any = None) -> Any:
        if isinstance(value, dict):
            return value.get(name, default)
        return getattr(value, name, default)

    choices = get(result, "choices") or []
    choice = choices[0] if choices else {}
    message = get(choice, "message", None) or choice or {}
    content = get(message, "content", None)
    if content is None:
        content = get(result, "content", "") or ""
    delta: dict[str, Any] = {"content": str(content or "")}
    reasoning = get(message, "reasoning_content", None)
    if reasoning:
        delta["reasoning_content"] = str(reasoning)
    reasoning_details = get(message, "reasoning_details", None)
    if reasoning_details:
        delta["reasoning_details"] = reasoning_details
    raw_calls = get(message, "tool_calls", None) or []
    tool_calls: list[dict[str, Any]] = []
    for index, call in enumerate(raw_calls):
        function = get(call, "function", None) or {}
        tool_calls.append({
            "index": index,
            "id": str(get(call, "id", "") or ""),
            "type": "function",
            "function": {
                "name": str(get(function, "name", "") or ""),
                "arguments": str(get(function, "arguments", "") or ""),
            },
        })
    if tool_calls:
        delta["tool_calls"] = tool_calls
    finish_reason = get(choice, "finish_reason", None) or "stop"
    chunk: dict[str, Any] = {
        "choices": [{"index": 0, "delta": delta, "finish_reason": str(finish_reason)}],
    }
    usage = get(result, "usage", None)
    if usage is not None:
        if isinstance(usage, dict):
            converted = dict(usage)
        else:
            converted = {}
            for name in (
                "prompt_tokens", "completion_tokens", "total_tokens",
                "input_tokens", "output_tokens", "cache_read_input_tokens",
                "cache_creation_input_tokens",
            ):
                value = get(usage, name, None)
                if value is not None:
                    converted[name] = value
        if converted:
            chunk["usage"] = converted
    yield chunk


_GLOBAL_MANAGER = StreamResilienceManager()


def get_stream_resilience_manager() -> StreamResilienceManager:
    return _GLOBAL_MANAGER


def configure_stream_resilience(
    policy: StreamResiliencePolicy | None = None,
    *,
    clock: Callable[[], float] | None = None,
    sleep: Callable[[float], None] | None = None,
    rng: random.Random | None = None,
) -> StreamResilienceManager:
    """Replace the process-wide manager (tests; also a safe runtime re-config).

    Kept module-level because the model router is a sync transport shared by
    worker threads; passing a manager through every call would leak test
    scaffolding into production signatures.
    """
    global _GLOBAL_MANAGER
    _GLOBAL_MANAGER = StreamResilienceManager(
        policy, clock=clock or time.monotonic, sleep=sleep or time.sleep, rng=rng,
    )
    return _GLOBAL_MANAGER


def reset_stream_resilience() -> None:
    global _GLOBAL_MANAGER
    _GLOBAL_MANAGER = StreamResilienceManager()