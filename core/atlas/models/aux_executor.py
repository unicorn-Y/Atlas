"""Reliability helpers for one auxiliary model attempt.

Auxiliary calls (compression, titles, summaries, review) get one request per call from
their SDK, so the recovery ladder owns the waiting. This module supplies the pieces the
ladder used to duplicate:

* :class:`AuxAttemptExecutor` retries a rate-limited attempt on the SAME credential,
  honouring ``Retry-After`` or a free-text ``retry after N`` inside a small cap, and never
  sits through a provider cooldown longer than that cap (rotation is cheaper).
* :class:`AttemptWatchdog` wakes a blocked stream read by shutting down only that
  attempt's socket: ``shutdown(SHUT_RDWR)`` is FD-safe from a stranger thread, the owner
  closes its own stream, and the pool drops the dead connection instead of recycling it.
* :func:`bounded_read` caps an error body at 64 KiB and a hard deadline.
* :class:`ReasoningFloorMemory` remembers routes that refuse to disable reasoning and
  lifts the next call to ``low`` instead of paying the guaranteed 400.
* :class:`StructuredOutputMemory` remembers ``(endpoint, model, type)`` response_format
  rejections (DeepSeek implements only ``json_object``) and strips the field up front.
"""

from __future__ import annotations

import contextlib
import logging
import re
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

RETRY_AFTER_CAP_S = 5.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_S = 0.25
ERROR_BODY_MAX_BYTES = 64 * 1024
ERROR_BODY_DEADLINE_S = 10.0
REASONING_FLOOR_EFFORT = "low"
DEFAULT_WATCHDOG_WINDOW_S = 60.0

_RETRY_AFTER_PATTERNS = (
    (
        re.compile(r"retry[\s_-]*after\s*[:=]?\s*(\d+(?:\.\d+)?)\s*(ms|s|secs?|seconds?)?", re.I),
        None,
    ),
    (
        re.compile(
            r"try\s+again\s+in\s*(\d+(?:\.\d+)?)\s*(ms|s|secs?|seconds?|mins?|minutes?)", re.I
        ),
        None,
    ),
    (
        re.compile(r"retry\s+in\s*(\d+(?:\.\d+)?)\s*(ms|s|secs?|seconds?|mins?|minutes?)", re.I),
        None,
    ),
)

_REASONING_FLOOR_MARKERS = (
    "reasoning cannot be disabled",
    "cannot disable reasoning",
    "reasoning is required",
    "reasoning is mandatory",
    "thinking is required",
    "cannot turn off reasoning",
    "reasoning cannot be turned off",
    "must have reasoning enabled",
    "reasoning must be enabled",
)

_STRUCTURED_REJECTION_MARKERS = (
    "unavailable",
    "does not support",
    "doesn't support",
    "not supported",
    "unsupported parameter",
    "unsupported_parameter",
    "unknown parameter",
    "unrecognized request argument",
    "unrecognized parameter",
    "extra inputs are not permitted",
)

_DISABLED_EFFORTS = frozenset({"none", "off", "disabled", "false", "0"})
_DEEPSEEK_HOST_MARKERS = ("deepseek",)
_DEEPSEEK_UNSUPPORTED_FORMATS = frozenset({"json_schema"})


def retry_after_from_text(text: str | None) -> float | None:
    """Seconds requested by free-text provider wording, or None."""
    if not isinstance(text, str) or not text:
        return None
    for pattern, _ in _RETRY_AFTER_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        value = float(match.group(1))
        unit = (match.group(2) or "s").lower()
        if unit == "ms":
            return value / 1000.0
        if unit.startswith("min"):
            return value * 60.0
        return value
    return None


def parse_retry_after(value) -> float | None:
    """``Retry-After`` value -> seconds (numeric or HTTP-date), None when absent."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    text = str(value).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except (TypeError, ValueError):
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def retry_after_from_response(response: Any) -> float | None:
    """Provider-declared cooldown for ``response``: header first, then a bounded body scan."""
    headers = getattr(response, "headers", None)
    declared = parse_retry_after(headers.get("retry-after") if headers is not None else None)
    if declared is not None:
        return declared
    text = _readable_body(response)
    return retry_after_from_text(text)


def _readable_body(response: Any) -> str:
    """Body text without consuming a stream twice; best-effort and never raises."""
    try:
        if getattr(response, "is_stream_consumed", False):
            return str(response.text or "")
        if getattr(response, "is_closed", False):
            return ""
        return bounded_read(response)
    except Exception:  # noqa: BLE001 - a diagnostic read must never mask the status
        return ""


def bounded_read(
    response: httpx.Response,
    max_bytes: int = ERROR_BODY_MAX_BYTES,
    deadline_s: float = ERROR_BODY_DEADLINE_S,
) -> str:
    """Read an error body with a byte cap and a hard wall-clock deadline; never raises.

    ``httpx.iter_bytes()`` blocks inside the socket read, so the drain runs on a daemon
    thread. On timeout the response is closed (unblocking the read) and the partial bytes
    are returned. Oversize bodies stop at ``max_bytes``.
    """
    max_bytes = max(0, int(max_bytes))
    deadline_s = max(0.0, float(deadline_s))
    chunks: list[bytes] = []
    state = {"truncated": False}
    done = threading.Event()

    def drain() -> None:
        total = 0
        try:
            for chunk in response.iter_bytes():
                if not chunk:
                    continue
                remaining = max_bytes - total
                if len(chunk) > remaining:
                    if remaining > 0:
                        chunks.append(chunk[:remaining])
                    state["truncated"] = True
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total >= max_bytes:
                    state["truncated"] = True
                    break
        except Exception as exc:  # noqa: BLE001 - transport errors yield partial text
            logger.debug("bounded error-body read failed: %s", exc)
        finally:
            done.set()

    threading.Thread(target=drain, name="bounded-error-body-read", daemon=True).start()
    if not done.wait(timeout=deadline_s):
        logger.debug("bounded error-body read: deadline %.2fs reached", deadline_s)
    try:
        response.close()
    except Exception:  # noqa: BLE001, S110 - closing is best-effort
        pass
    return b"".join(chunks).decode("utf-8", "replace")


def is_reasoning_floor_rejection(text: str | None) -> bool:
    """True when provider wording rejects switching reasoning off."""
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in _REASONING_FLOOR_MARKERS)


def reasoning_floor_effort() -> str:
    """Lowest effort every reasoning wire accepts (``minimal`` is rejected by o-series/Claude)."""
    return REASONING_FLOOR_EFFORT


@dataclass(frozen=True)
class _FloorKey:
    route: str
    model: str


class ReasoningFloorMemory:
    """Capped memory of ``(route, model)`` pairs that refused a reasoning disable."""

    def __init__(self, cap: int = 256) -> None:
        self.cap = max(1, int(cap))
        self._order: list[_FloorKey] = []
        self._keys: set[_FloorKey] = set()

    def remember(self, route: str | None, model: str | None) -> None:
        key = _FloorKey(str(route or "").strip().lower(), str(model or ""))
        if key in self._keys:
            return
        self._keys.add(key)
        self._order.append(key)
        while len(self._order) > self.cap:
            self._keys.discard(self._order.pop(0))

    def known(self, route: str | None, model: str | None) -> bool:
        return _FloorKey(str(route or "").strip().lower(), str(model or "")) in self._keys

    def apply(self, reasoning, route: str | None, model: str | None):
        """Lifted reasoning config when this route refused a disable, else None."""
        if not self.known(route, model) or not isinstance(reasoning, dict):
            return None
        effort = str(reasoning.get("effort") or "").strip().lower()
        if reasoning.get("enabled") is not False and effort not in _DISABLED_EFFORTS:
            return None
        return {"enabled": True, "effort": REASONING_FLOOR_EFFORT}

    def __len__(self) -> int:
        return len(self._keys)


_DEFAULT_REASONING_FLOORS = ReasoningFloorMemory()


def apply_reasoning_floor(
    reasoning,
    route: str | None,
    model: str | None,
    memory: ReasoningFloorMemory | None = None,
):
    """Reasoning config lifted to ``low`` for a route known to refuse the disable."""
    chosen = memory if memory is not None else _DEFAULT_REASONING_FLOORS
    lifted = chosen.apply(reasoning, route, model)
    return lifted if lifted is not None else reasoning


def _is_deepseek_endpoint(endpoint: str | None) -> bool:
    source = str(endpoint or "").strip().lower()
    if not source:
        return False
    if any(marker in source for marker in _DEEPSEEK_HOST_MARKERS):
        return True
    try:
        host = (urlparse(source).hostname or "").lower()
    except ValueError:
        return False
    return host == "api.deepseek.com" or host.endswith(".deepseek.com")


def is_structured_output_rejection(text: str | None) -> bool:
    """Capability rejection of a ``response_format`` type (schema errors do not count)."""
    lowered = str(text or "").lower()
    if "invalid schema" in lowered:
        return False
    return any(marker in lowered for marker in _STRUCTURED_REJECTION_MARKERS)


@dataclass(frozen=True)
class _FormatKey:
    endpoint: str
    model: str
    format_type: str


class StructuredOutputMemory:
    """Capped memory of ``(endpoint, model, response_format type)`` rejections.

    DeepSeek's native API implements only ``json_object`` (``json_schema`` answers HTTP
    400), so that rejection is known without a round trip. Learned rejections apply to any
    endpoint and only to the rejected type.
    """

    def __init__(self, cap: int = 256) -> None:
        self.cap = max(1, int(cap))
        self._order: list[_FormatKey] = []
        self._keys: set[_FormatKey] = set()

    def remember(self, endpoint: str | None, model: str | None, format_type: str | None) -> None:
        format_type = str(format_type or "").strip()
        if not format_type:
            return
        key = _FormatKey(str(endpoint or "").strip().lower(), str(model or ""), format_type)
        if key in self._keys:
            return
        self._keys.add(key)
        self._order.append(key)
        while len(self._order) > self.cap:
            self._keys.discard(self._order.pop(0))

    def rejects(self, endpoint: str | None, model: str | None, format_type: str | None) -> bool:
        format_type = str(format_type or "").strip()
        if not format_type:
            return False
        if format_type in _DEEPSEEK_UNSUPPORTED_FORMATS and _is_deepseek_endpoint(endpoint):
            return True
        return (
            _FormatKey(str(endpoint or "").strip().lower(), str(model or ""), format_type)
            in self._keys
        )

    def prepare(self, endpoint: str | None, model: str | None, response_format):
        """``response_format`` when accepted, None when it should be dropped."""
        if not isinstance(response_format, dict):
            return response_format
        if self.rejects(endpoint, model, response_format.get("type")):
            return None
        return response_format

    def __len__(self) -> int:
        return len(self._keys)


_DEFAULT_STRUCTURED_OUTPUTS = StructuredOutputMemory()


def prepare_response_format(
    response_format,
    *,
    endpoint: str | None,
    model: str | None,
    memory: StructuredOutputMemory | None = None,
):
    """Drop a ``response_format`` whose type this endpoint/model is known to reject."""
    chosen = memory if memory is not None else _DEFAULT_STRUCTURED_OUTPUTS
    return chosen.prepare(endpoint, model, response_format)


def _is_raw_socket(candidate: Any) -> bool:
    return isinstance(candidate, socket.socket) or (
        hasattr(candidate, "recv")
        and hasattr(candidate, "shutdown")
        and hasattr(candidate, "fileno")
    )


def _socket_from_candidate(candidate: Any, depth: int = 0):
    if candidate is None or depth > 6:
        return None
    if _is_raw_socket(candidate):
        return candidate
    for attribute in ("_sock", "_connection", "_network_stream", "stream", "_stream"):
        child = getattr(candidate, attribute, None)
        if child is None:
            continue
        found = _socket_from_candidate(child, depth + 1)
        if found is not None:
            return found
    getter = getattr(candidate, "get_extra_info", None)
    if callable(getter):
        with contextlib.suppress(Exception):
            info = getter("socket")
        if info is not None:
            return _socket_from_candidate(info, depth + 1)
    return None


def socket_from_response(response: Any):
    """Raw socket behind an httpx response, or None."""
    if response is None:
        return None
    extensions = getattr(response, "extensions", None) or {}
    stream = extensions.get("network_stream") if isinstance(extensions, dict) else None
    found = _socket_from_candidate(stream)
    if found is not None:
        return found
    return _socket_from_candidate(getattr(response, "stream", None))


def shutdown_socket(sock: Any) -> bool:
    """Wake a blocked read on this attempt's socket; the client/pool object is untouched.

    ``shutdown(SHUT_RDWR)`` alone wakes the owner's ``recv`` on POSIX, but Winsock keeps
    a blocked ``recv`` asleep until ``closesocket``; the close therefore follows the
    shutdown. Only the raw FD pinned to this attempt is closed, so a later request never
    receives a deliberately killed connection (the owner's own stream teardown is
    idempotent).
    """
    if sock is None:
        return False
    try:
        settimeout = getattr(sock, "settimeout", None)
        if callable(settimeout):
            with contextlib.suppress(OSError, ValueError):
                settimeout(0)
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, ValueError):
        pass
    closer = getattr(sock, "close", None)
    if callable(closer):
        with contextlib.suppress(OSError, ValueError):
            closer()
    return True


class AttemptWatchdog:
    """Socket watchdog for one streamed attempt.

    Re-arm with :meth:`progress` on every substantive chunk. When the window expires it
    shuts down only the pinned socket, so the owner's blocked read wakes and its own
    ``finally`` closes the stream; the connection pool can never hand a deliberately
    killed socket to a later request.
    """

    def __init__(
        self,
        window: float,
        *,
        response: Any = None,
        sock: Any = None,
        timer_factory: Callable[..., Any] = threading.Timer,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window = max(0.0, float(window))
        self._clock = clock
        self._timer_factory = timer_factory
        self._sock = sock if sock is not None else socket_from_response(response)
        self._lock = threading.Lock()
        self._deadline: float | None = None
        self._timer: Any = None
        self._generation = 0
        self._done = False
        self.fired = False
        if self._sock is not None and self.window > 0:
            self._rearm(self.window)

    @property
    def armed(self) -> bool:
        return self._sock is not None and not self._done

    def _rearm(self, window: float) -> None:
        previous, self._deadline = self._deadline, self._clock() + window
        if self._timer is None or (previous is not None and self._deadline < previous):
            if self._timer is not None:
                self._timer.cancel()
            self._schedule(window)

    def _schedule(self, delay: float) -> None:
        self._generation += 1
        timer = self._timer_factory(max(delay, 0.0), self._fire, args=(self._generation,))
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _fire(self, generation: int) -> None:
        with self._lock:
            if self._done or self._deadline is None or generation != self._generation:
                return
            remaining = self._deadline - self._clock()
            if remaining > 0:
                self._schedule(remaining)
                return
            self.fired = True
            sock = self._sock
        shutdown_socket(sock)

    def progress(self) -> None:
        with self._lock:
            if self._done or self._sock is None:
                return
            self._rearm(self.window)

    def finish(self) -> None:
        with self._lock:
            self._done = True
            timer = self._timer
            self._timer = None
        if timer is not None:
            timer.cancel()


class AuxAttemptExecutor:
    """Drive one auxiliary attempt with same-credential retries and rejection learning."""

    def __init__(
        self,
        *,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_after_cap: float = RETRY_AFTER_CAP_S,
        backoff_base: float = DEFAULT_BACKOFF_BASE_S,
        sleep: Callable[[float], Any] | None = None,
        error_body_max_bytes: int = ERROR_BODY_MAX_BYTES,
        error_body_deadline_s: float = ERROR_BODY_DEADLINE_S,
        reasoning_floors: ReasoningFloorMemory | None = None,
        structured_outputs: StructuredOutputMemory | None = None,
    ) -> None:
        self.max_attempts = max(1, int(max_attempts))
        self.retry_after_cap = max(0.0, float(retry_after_cap))
        self.backoff_base = max(0.0, float(backoff_base))
        self._sleep = sleep or time.sleep
        self.error_body_max_bytes = max(1, int(error_body_max_bytes))
        self.error_body_deadline_s = max(0.0, float(error_body_deadline_s))
        self.reasoning_floors = reasoning_floors or ReasoningFloorMemory()
        self.structured_outputs = structured_outputs or StructuredOutputMemory()

    def _backoff(self, attempt: int) -> float:
        return min(self.backoff_base * (2 ** max(0, attempt - 1)), self.retry_after_cap)

    def body_text(self, response: Any) -> str:
        """Bounded error-body text (uses the byte/deadline caps configured on the executor)."""
        try:
            if getattr(response, "is_stream_consumed", False):
                return str(response.text or "")[: self.error_body_max_bytes]
        except Exception:  # noqa: BLE001 - diagnostics are best-effort
            return ""
        if getattr(response, "is_closed", False):
            return ""
        return bounded_read(
            response,
            max_bytes=self.error_body_max_bytes,
            deadline_s=self.error_body_deadline_s,
        )

    def observe_failure(
        self,
        route_key: str | None,
        model: str | None,
        *,
        text: str | None,
        reasoning=None,
        response_format=None,
    ) -> dict[str, Any]:
        """Record rejections and return the adjustments a resend should apply."""
        adjustments: dict[str, Any] = {}
        if is_reasoning_floor_rejection(text):
            self.reasoning_floors.remember(route_key, model)
            lifted = self.reasoning_floors.apply(reasoning, route_key, model)
            if lifted is not None:
                adjustments["reasoning"] = lifted
        if is_structured_output_rejection(text) and isinstance(response_format, dict):
            format_type = str(response_format.get("type") or "").strip()
            if format_type:
                self.structured_outputs.remember(route_key, model, format_type)
                adjustments["drop_response_format"] = format_type
        return adjustments

    def apply_reasoning_floor(self, reasoning, route_key: str | None, model: str | None):
        return apply_reasoning_floor(reasoning, route_key, model, self.reasoning_floors)

    def prepare_response_format(self, response_format, *, endpoint: str | None, model: str | None):
        return prepare_response_format(
            response_format,
            endpoint=endpoint,
            model=model,
            memory=self.structured_outputs,
        )

    def watch(self, response: Any, *, window: float = DEFAULT_WATCHDOG_WINDOW_S) -> AttemptWatchdog:
        """Arm the attempt-local stream watchdog on ``response``'s socket."""
        return AttemptWatchdog(window, response=response)

    def execute(
        self,
        send: Callable[[], httpx.Response],
        *,
        model: str | None = None,
        route_key: str | None = None,
        reasoning=None,
        response_format=None,
        resend: Callable[[dict[str, Any]], Any] | None = None,
    ) -> httpx.Response:
        """Run ``send`` until success, exhaustion, or a wait longer than the cap.

        A 429 is retried on the same credential with the provider's declared wait (or a
        jitter-free exponential backoff) capped by ``retry_after_cap``. A 400 that names a
        rejected capability is remembered; when ``resend`` is supplied the request is
        re-issued once with the returned adjustments (lifted reasoning, dropped
        ``response_format``) instead of forcing the caller to loop.
        """
        last: httpx.Response | None = None
        for attempt in range(1, self.max_attempts + 1):
            response = send()
            last = response
            if response.status_code == 400:
                text = self.body_text(response)
                adjustments = self.observe_failure(
                    route_key,
                    model,
                    text=text,
                    reasoning=reasoning,
                    response_format=response_format,
                )
                if adjustments and resend is not None:
                    with contextlib.suppress(Exception):
                        response.close()
                    return resend(adjustments)
                return response
            if response.status_code != 429:
                return response
            wait = retry_after_from_response(response)
            if wait is None:
                wait = self._backoff(attempt)
            if wait > self.retry_after_cap:
                logger.info(
                    "Auxiliary %s: provider asked for a %.1fs cooldown; "
                    "rotating instead of waiting",
                    route_key or "call",
                    wait,
                )
                return response
            with contextlib.suppress(Exception):
                response.close()
            if attempt < self.max_attempts:
                self._sleep(wait)
        assert last is not None
        return last
