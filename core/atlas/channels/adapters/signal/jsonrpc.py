"""JSON-RPC 2.0 client and SSE reader for a signal-cli daemon.

signal-cli in HTTP mode exposes ``POST /api/v1/rpc`` (one JSON-RPC 2.0 call per
request) and ``GET /api/v1/events?account=...`` (server-sent events).  Inbound
events are read incrementally line by line; a dropped connection reconnects with
jittered exponential backoff that is injectable so tests can assert the delay
sequence without sleeping.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from atlas.channels.adapters.signal.rate_limit import extract_retry_after_seconds

logger = logging.getLogger(__name__)

SSE_INITIAL_BACKOFF = 1.0
SSE_MAX_BACKOFF = 30.0
SSE_JITTER_RATIO = 0.2
DEFAULT_RPC_TIMEOUT = 30.0

SleepFn = Callable[[float], Awaitable[None]]
RandomFn = Callable[[], float]

INVALID_REQUEST_CODE = -32600


class SignalRpcError(RuntimeError):
    """A JSON-RPC/protocol failure; ``code`` mirrors the server's error code."""

    def __init__(
        self,
        code: int | str,
        message: str,
        *,
        data: Any = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = str(message)
        self.data = data
        self.retry_after = retry_after


def _normalize_rpc_url(rpc_url: str) -> str:
    """Accept a daemon root (``http://host:8080``) or a full RPC endpoint."""
    raw = str(rpc_url or "").rstrip("/")
    parts = urlsplit(raw)
    if not parts.path:
        return raw + "/api/v1/rpc"
    return raw


def derive_events_url(rpc_url: str) -> str:
    """``.../api/v1/rpc`` → ``.../api/v1/events``; anything else gets ``/api/v1/events``."""
    base = str(rpc_url or "").rstrip("/")
    for suffix in ("/api/v1/rpc", "/api/v1/json-rpc"):
        if base.endswith(suffix):
            return base[: -len(suffix)] + "/api/v1/events"
    if base.endswith("/rpc"):
        return base[:-4] + "/events"
    return base + "/api/v1/events"


def derive_base_url(rpc_url: str) -> str:
    """Server root behind a full RPC URL (attachments live beside it)."""
    base = str(rpc_url or "").rstrip("/")
    for suffix in ("/api/v1/rpc", "/api/v1/json-rpc", "/rpc", "/events", "/api/v1/events"):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


class SignalRpcClient:
    """Thin JSON-RPC/SSE transport over httpx (ownership of the client is explicit).

    ``client`` is normally a shared :class:`httpx.AsyncClient`; when omitted the
    transport creates one and :meth:`close` tears it down.  ``sleep_fn`` backs
    SSE reconnects and ``random_fn`` supplies the jitter draw.
    """

    def __init__(
        self,
        rpc_url: str,
        *,
        events_url: str = "",
        account: str = "",
        client: httpx.AsyncClient | None = None,
        timeout: float = DEFAULT_RPC_TIMEOUT,
        sleep_fn: SleepFn | None = None,
        random_fn: RandomFn | None = None,
    ) -> None:
        self.rpc_url = _normalize_rpc_url(rpc_url)
        self.events_url = str(events_url or "") or derive_events_url(self.rpc_url)
        self.base_url = derive_base_url(self.rpc_url)
        self.account = str(account or "")
        self.timeout = float(timeout)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient()
        self._sleep_fn: SleepFn = sleep_fn or asyncio.sleep
        self._random_fn: RandomFn = random_fn or random.random
        self._ids = itertools.count(1)
        self._closed = False
        self.last_rpc_id: int = 0

    @property
    def client(self) -> httpx.AsyncClient:
        return self._client

    @property
    def closed(self) -> bool:
        return self._closed

    # -- RPC -----------------------------------------------------------------

    async def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Perform one JSON-RPC call and return ``result`` (raise on ``error``)."""
        if self._closed:
            raise SignalRpcError(INVALID_REQUEST_CODE, "transport is closed")
        rpc_id = next(self._ids)
        self.last_rpc_id = rpc_id
        payload = {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": str(method),
            "params": dict(params or {}),
        }
        try:
            response = await self._client.post(
                self.rpc_url,
                json=payload,
                timeout=self.timeout if timeout is None else float(timeout),
            )
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            raise SignalRpcError(-32000, f"transport error: {type(exc).__name__}") from exc
        if response.status_code == 429:
            retry_after = _retry_after_from_headers(response.headers)
            raise SignalRpcError(
                429, "rate limited by signal-cli", retry_after=retry_after
            )
        if response.status_code >= 400:
            raise SignalRpcError(
                response.status_code,
                f"HTTP {response.status_code} from signal-cli",
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise SignalRpcError(INVALID_REQUEST_CODE, "response is not JSON") from exc
        if not isinstance(data, dict):
            raise SignalRpcError(INVALID_REQUEST_CODE, "response is not a JSON object")
        if data.get("jsonrpc") != "2.0":
            raise SignalRpcError(
                INVALID_REQUEST_CODE,
                "response does not declare jsonrpc 2.0",
            )
        if "error" in data and data["error"] is not None:
            error = data["error"]
            if isinstance(error, dict):
                code = error.get("code", INVALID_REQUEST_CODE)
                message = str(error.get("message") or "signal-cli error")
                retry_after = extract_retry_after_seconds(error)
                data_value: Any = error.get("data")
            else:
                code, message, retry_after, data_value = (
                    INVALID_REQUEST_CODE,
                    str(error),
                    None,
                    None,
                )
            raise SignalRpcError(code, message, data=data_value, retry_after=retry_after)
        return data.get("result")

    # -- SSE -----------------------------------------------------------------

    def backoff_delay(self, attempt: int) -> float:
        """Jittered exponential reconnect delay; ``attempt`` starts at 1."""
        exponent = max(0, int(attempt) - 1)
        base = min(SSE_MAX_BACKOFF, SSE_INITIAL_BACKOFF * (2**exponent))
        jitter = base * SSE_JITTER_RATIO * float(self._random_fn())
        return min(SSE_MAX_BACKOFF, base + jitter)

    async def events(
        self, sleep_fn: SleepFn | None = None
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield decoded SSE ``data:`` payloads, reconnecting on transport errors.

        Keepalive comments (``:``) are ignored.  Invalid JSON payloads are
        logged and skipped; the stream keeps going.  The generator stops when
        :meth:`close` is called or the task is cancelled.  ``sleep_fn``
        overrides the injected reconnect sleep for this iteration.
        """
        attempt = 0
        while not self._closed:
            params = {"account": self.account} if self.account else None
            try:
                async with self._client.stream(
                    "GET",
                    self.events_url,
                    params=params,
                    headers={"Accept": "text/event-stream"},
                    timeout=None,
                ) as response:
                    response.raise_for_status()
                    attempt = 0
                    buffer = ""
                    async for chunk in response.aiter_text():
                        if self._closed:
                            return
                        buffer += chunk
                        while "\n" in buffer:
                            line, buffer = buffer.split("\n", 1)
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if not raw:
                                continue
                            try:
                                event = json.loads(raw)
                            except ValueError:
                                logger.warning("signal SSE: dropping invalid JSON payload")
                                continue
                            if isinstance(event, dict):
                                yield event
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                if self._closed:
                    return
                logger.warning(
                    "signal SSE: server rejected the stream (%s)", exc.response.status_code
                )
            except httpx.HTTPError as exc:
                if self._closed:
                    return
                logger.warning("signal SSE: connection error: %s", type(exc).__name__)
            attempt += 1
            if self._closed:
                return
            delay = self.backoff_delay(attempt)
            logger.debug("signal SSE: reconnecting in %.2fs (attempt %d)", delay, attempt)
            await (sleep_fn or self._sleep_fn)(delay)

    # -- lifecycle -----------------------------------------------------------

    async def close(self) -> None:
        """Stop streaming and close the owned HTTP client (idempotent)."""
        self._closed = True
        if self._owns_client:
            await self._client.aclose()


def _retry_after_from_headers(headers: Any) -> float | None:
    """``Retry-After`` header (seconds form) from an httpx/plain mapping."""
    raw = ""
    for key, value in headers.items():
        if str(key).lower() == "retry-after":
            raw = str(value)
            break
    if not raw:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


__all__ = [
    "DEFAULT_RPC_TIMEOUT",
    "INVALID_REQUEST_CODE",
    "SSE_INITIAL_BACKOFF",
    "SSE_JITTER_RATIO",
    "SSE_MAX_BACKOFF",
    "SignalRpcClient",
    "SignalRpcError",
    "derive_base_url",
    "derive_events_url",
]
