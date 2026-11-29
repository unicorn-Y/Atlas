"""Bounded in-memory HTTP/WebSocket request registry and access middleware.

The resource manager needs a live list of what this backend is doing right now
and what it just finished. This module owns that list:

* :class:`AccessLogMiddleware` wraps every HTTP request and WebSocket session,
  records an in-flight entry when it starts and a completed entry when the
  response (or socket close) settles.
* The registry is a process-local, bounded ring: memory cannot grow with
  traffic, and nothing is written to disk other than the structured access log
  line emitted through structlog.
* Query strings and headers are sensitive. Only a redacted query string and a
  small, scrubbed request summary (origin host, content type, user agent) are
  kept; cookies, authorization and arbitrary headers never enter the registry.
* Every request gets a correlation id (honouring a safe caller-supplied
  ``X-Atlas-Correlation-Id``/``X-Atlas-Request-Id``) that is echoed in the
  ``X-Atlas-Request-Id`` response header and stamped onto log records.

The registry is deliberately independent from FastAPI so a bare ASGI app can
mount the middleware in tests and so the resource router can import
:func:`snapshot_requests` without creating an application.
"""

from __future__ import annotations

import re
import time
import uuid
from collections import deque
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from threading import Lock
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

#: Completed requests kept for the UI. Small enough that a snapshot is cheap.
MAX_RECENT_REQUESTS = 200
#: Requests that may be in flight before new entries are collapsed into a count
#: (still tracked as a number, just not individually).
MAX_IN_FLIGHT_REQUESTS = 200
MAX_PATH_CHARS = 512
MAX_QUERY_CHARS = 1024
MAX_QUERY_VALUE_CHARS = 160
MAX_USER_AGENT_CHARS = 160
MAX_ORIGIN_CHARS = 200

#: High-frequency polling endpoints are logged at debug level so the access log
#: does not become a second copy of the resource manager's own polls.
_QUIET_PATH_PREFIXES = (
    "/api/resources/snapshot",
    "/api/resources/storage",
    "/api/resources/network",
    "/api/resources/requests",
)

#: Query keys whose values are credentials or one-time codes.
_SENSITIVE_QUERY_KEY = re.compile(
    r"(?i)(?:^|[_-])(?:token|key|secret|password|passwd|auth|code|sig|signature|"
    r"session|credential|api[_-]?key|access[_-]?token|refresh[_-]?token)(?:$|[_-])"
)
_BEARER_VALUE = re.compile(r"(?i)^bearer\s+\S+$")
_SAFE_CALLER_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")

request_id_var: ContextVar[str] = ContextVar("atlas_request_id", default="")


def current_request_id() -> str:
    """Correlation id of the request being handled (empty outside a request)."""
    return request_id_var.get()


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _safe_caller_id(value: str | None) -> str:
    candidate = (value or "").strip()
    return candidate if _SAFE_CALLER_ID.fullmatch(candidate) else ""


def _new_request_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def redact_query(query: str) -> str:
    """Redact credential-looking query parameters, preserving other values.

    The result is a ``k=v`` string in the original order, capped in length. A
    sensitive key keeps its name but its value becomes ``[redacted]``; a bare
    bearer token is redacted wherever it appears.
    """
    if not query:
        return ""
    try:
        pairs = parse_qsl(query, keep_blank_values=True)
    except (ValueError, UnicodeError):
        return "[redacted]"
    rendered: list[str] = []
    for key, value in pairs:
        if _SENSITIVE_QUERY_KEY.search(key) or _BEARER_VALUE.match(value):
            value = "[redacted]"
        elif len(value) > MAX_QUERY_VALUE_CHARS:
            value = value[:MAX_QUERY_VALUE_CHARS] + "…"
        rendered.append(f"{key}={value}")
    text = "&".join(rendered)
    return text[:MAX_QUERY_CHARS]


def _safe_origin(scope: Scope) -> str:
    """Scheme/host of the Origin header; userinfo, path and query are dropped."""
    raw = ""
    for name, value in scope.get("headers", ()):
        if name.lower() == b"origin":
            raw = value.decode("latin-1", errors="replace")
            break
    if not raw or raw == "null":
        return "null" if raw == "null" else ""
    try:
        parts = urlsplit(raw)
    except (ValueError, UnicodeError):
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"[:MAX_ORIGIN_CHARS]


def _header_summary(scope: Scope) -> dict[str, str]:
    """A deliberately small header projection; no cookies or credentials."""
    summary: dict[str, str] = {}
    user_agent = ""
    content_type = ""
    for name, value in scope.get("headers", ()):
        lowered = name.lower()
        if lowered == b"user-agent" and not user_agent:
            user_agent = value.decode("latin-1", errors="replace")[:MAX_USER_AGENT_CHARS]
        elif lowered == b"content-type" and not content_type:
            content_type = value.decode("latin-1", errors="replace")[:80]
    origin = _safe_origin(scope)
    if origin:
        summary["origin"] = origin
    if content_type:
        summary["content_type"] = content_type
    if user_agent:
        summary["user_agent"] = user_agent
    return summary


class _Registry:
    """Thread-safe bounded store of in-flight and recently completed requests."""

    def __init__(
        self,
        *,
        max_recent: int = MAX_RECENT_REQUESTS,
        max_in_flight: int = MAX_IN_FLIGHT_REQUESTS,
    ) -> None:
        self._lock = Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_recent)))
        self._in_flight: dict[str, dict[str, Any]] = {}
        self._max_in_flight = max(1, int(max_in_flight))
        self._dropped_in_flight = 0
        self._total = 0

    def begin(
        self,
        *,
        request_id: str,
        method: str,
        path: str,
        query: str,
        ws: bool,
        scope: Scope,
    ) -> bool:
        """Register one request; returns ``False`` when the cap collapsed it."""
        entry = {
            "id": request_id,
            "ws": ws,
            "method": method,
            "path": path[:MAX_PATH_CHARS],
            "query": redact_query(query),
            "started_at": _now_iso(),
            "_started": time.perf_counter(),
            "headers": _header_summary(scope),
        }
        with self._lock:
            self._total += 1
            if len(self._in_flight) >= self._max_in_flight:
                self._dropped_in_flight += 1
                return False
            self._in_flight[request_id] = entry
        return True

    def finish(
        self,
        *,
        request_id: str,
        status: int | None,
        outcome: str = "completed",
        detail: str = "",
    ) -> dict[str, Any] | None:
        with self._lock:
            entry = self._in_flight.pop(request_id, None)
            if entry is None:
                return None
            duration = time.perf_counter() - float(entry.pop("_started", time.perf_counter()))
            entry.update({
                "status": int(status) if status is not None else None,
                "duration_ms": round(max(0.0, duration) * 1000.0, 1),
                "completed_at": _now_iso(),
                "outcome": outcome,
            })
            if detail:
                entry["detail"] = detail[:300]
            self._recent.append(entry)
            return dict(entry)

    def snapshot(self, limit: int = 100) -> dict[str, Any]:
        bounded = min(MAX_RECENT_REQUESTS, max(1, int(limit)))
        now = time.perf_counter()
        with self._lock:
            in_flight = []
            for entry in self._in_flight.values():
                row = {key: value for key, value in entry.items() if not key.startswith("_")}
                row["elapsed_ms"] = round(
                    max(0.0, now - float(entry.get("_started", now))) * 1000.0, 1
                )
                in_flight.append(row)
            recent = list(self._recent)[-bounded:]
            total = self._total
            dropped = self._dropped_in_flight
        in_flight.sort(key=lambda row: row.get("started_at", ""))
        recent.reverse()  # newest first
        return {
            "generated_at": _now_iso(),
            "in_flight": in_flight,
            "recent": recent,
            "counts": {
                "in_flight": len(in_flight),
                "recent": len(recent),
                "recorded": len(recent),
                "total_seen": total,
                "dropped_in_flight": dropped,
            },
            "limits": {
                "max_in_flight": self._max_in_flight,
                "max_recent": MAX_RECENT_REQUESTS,
                "limit": bounded,
            },
        }

    def clear(self) -> None:
        """Drop everything (tests and explicit operator resets)."""
        with self._lock:
            self._in_flight.clear()
            self._recent.clear()
            self._dropped_in_flight = 0
            self._total = 0


REGISTRY = _Registry()


def snapshot_requests(limit: int = 100) -> dict[str, Any]:
    """One bounded snapshot of the live + recently completed request list."""
    return REGISTRY.snapshot(limit)


def clear_requests() -> None:
    REGISTRY.clear()


def _access_level(path: str, status: int | None) -> int:
    """10 (debug) for the panel's own polls, 20 (info) otherwise, 30 on errors."""
    if status is not None and status >= 400:
        return 30
    return 10 if path.startswith(_QUIET_PATH_PREFIXES) else 20


class AccessLogMiddleware:
    """Pure ASGI middleware recording HTTP and WebSocket request lifetimes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            await self._http(scope, receive, send)
        elif scope["type"] == "websocket":
            await self._websocket(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path") or "")
        caller_id = ""
        for name, value in scope.get("headers", ()):
            lowered = name.lower()
            if lowered in (b"x-atlas-correlation-id", b"x-atlas-request-id"):
                caller_id = _safe_caller_id(value.decode("latin-1", errors="replace"))
                if caller_id:
                    break
        request_id = caller_id or _new_request_id("req")
        token: Token[str] = request_id_var.set(request_id)
        tracked = REGISTRY.begin(
            request_id=request_id,
            method=str(scope.get("method") or "GET").upper(),
            path=path,
            query=str(scope.get("query_string", b"").decode("latin-1", errors="replace")),
            ws=False,
            scope=scope,
        )
        state: dict[str, Any] = {"status": None, "headers_sent": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                state["status"] = int(message.get("status") or 0)
                if not state["headers_sent"]:
                    try:
                        headers = MutableHeaders(scope=message)
                        headers.append("x-atlas-request-id", request_id)
                    except (KeyError, TypeError, ValueError):
                        pass
                state["headers_sent"] = True
            await send(message)

        failed = False
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            failed = True
            state["status"] = state["status"] or 500
            raise
        finally:
            request_id_var.reset(token)
            if tracked:
                entry = REGISTRY.finish(
                    request_id=request_id,
                    status=state["status"],
                    outcome=(
                        "exception" if failed
                        else "completed" if state["headers_sent"]
                        else "incomplete"
                    ),
                    detail="request handler raised" if failed else "",
                )
                if entry is not None:
                    _log_access(entry)

    async def _websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path") or "")
        request_id = _new_request_id("ws")
        token: Token[str] = request_id_var.set(request_id)
        tracked = REGISTRY.begin(
            request_id=request_id,
            method="WS",
            path=path,
            query=str(scope.get("query_string", b"").decode("latin-1", errors="replace")),
            ws=True,
            scope=scope,
        )
        state: dict[str, Any] = {"status": None, "accepted": False}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "websocket.accept":
                state["accepted"] = True
                state["status"] = 101
            elif message["type"] == "websocket.close":
                state["status"] = int(message.get("code") or 1000)
            await send(message)

        failed = False
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            failed = True
            raise
        finally:
            request_id_var.reset(token)
            if tracked:
                entry = REGISTRY.finish(
                    request_id=request_id,
                    status=state.get("status"),
                    outcome=(
                        "disconnected" if failed
                        else "closed" if state.get("accepted")
                        else "rejected"
                    ),
                )
                if entry is not None:
                    _log_access(entry)


def _log_access(entry: dict[str, Any]) -> None:
    """One structured access line; never raises out of the middleware."""
    try:
        import structlog

        log = structlog.get_logger("atlas.access")
        payload = {
            "request_id": entry.get("id"),
            "method": entry.get("method"),
            "path": entry.get("path"),
            "query": entry.get("query") or "",
            "status": entry.get("status"),
            "duration_ms": entry.get("duration_ms"),
            "ws": entry.get("ws"),
            "outcome": entry.get("outcome"),
        }
        level = _access_level(str(entry.get("path") or ""), entry.get("status"))
        if level >= 30:
            log.warning("http.access", **payload)
        elif level >= 20:
            log.info("http.access", **payload)
        else:
            log.debug("http.access", **payload)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError, AttributeError):
        pass


__all__ = [
    "AccessLogMiddleware",
    "MAX_IN_FLIGHT_REQUESTS",
    "MAX_RECENT_REQUESTS",
    "REGISTRY",
    "clear_requests",
    "current_request_id",
    "redact_query",
    "snapshot_requests",
]