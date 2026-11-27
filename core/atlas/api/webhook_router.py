"""Signed provider webhook ingress (PACK-47).

Exports:

* :data:`GITHUB_WEBHOOK_PATH` — exact ingress path (``/api/webhooks/github``);
* :data:`router` — a FastAPI ``APIRouter`` that works in a standalone app and
  honours the full contract: 202 accepted (including a replayed delivery that
  was already claimed), 400 missing headers/bad JSON, 401 invalid signature,
  405 non-POST, 413 oversized body, 415 non-JSON content type, 503 missing
  secret or unavailable automation runtime;
* :class:`WebhookIngressMiddleware` — a narrow ASGI shim for the composition
  root.  Real GitHub deliveries are non-loopback and carry no Atlas token, so
  ``OriginGuard`` would answer 403 before the route's HMAC check ever runs.
  The middleware owns a **separate** ASGI sub-application containing only this
  router, bypasses the guard **only** for ``POST`` on the exact path, and
  forwards every other request untouched; the route still performs signature,
  header, content-type and body-size validation.  The sub-app reference is
  built lazily inside this module, so callers never pass the main FastAPI app
  (doing so would re-enter the same middleware stack and recurse).

Composition-root wiring (total-control integration)::

    from atlas.api.webhook_router import router as webhook_router
    app.include_router(webhook_router)
    ...
    app.add_middleware(RemoteAccessSurfaceGuard)
    app.add_middleware(OriginGuard, extra_origins=lambda: configured_origins)
    app.add_middleware(NullOriginTokenCors)
    # Added last => outermost. It has its own ingress sub-app; no argument is
    # needed and the main app must never be passed as ``webhook_app``.
    app.add_middleware(WebhookIngressMiddleware)

__all__ = [
    "GENERIC_WEBHOOK_PATH",
    "GITHUB_WEBHOOK_PATH",
    "GITLAB_WEBHOOK_PATH",
    "LINEAR_WEBHOOK_PATH",
    "WEBHOOK_INGRESS_PATHS",
    "SlidingWindowRateLimiter",
    "WebhookIngressMiddleware",
    "get_webhook_dispatcher",
    "router",
    "set_webhook_dispatcher",
    "set_webhook_rate_limiter",
]
"""

from __future__ import annotations

import math
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from copy import copy
from typing import Any

import structlog
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from atlas.webhooks import (
    WebhookDelivery,
    WebhookHttpError,
    WebhookRuntimeUnavailable,
    get_github_webhook_provider,
    get_webhook_delivery_store,
    get_webhook_registry,
)

log = structlog.get_logger()

GITHUB_WEBHOOK_PATH = "/api/webhooks/github"
GITLAB_WEBHOOK_PATH = "/api/webhooks/gitlab"
LINEAR_WEBHOOK_PATH = "/api/webhooks/linear"
GENERIC_WEBHOOK_PATH = "/api/webhooks/generic"
_WEBHOOK_PATHS: dict[str, str] = {
    "github": GITHUB_WEBHOOK_PATH,
    "gitlab": GITLAB_WEBHOOK_PATH,
    "linear": LINEAR_WEBHOOK_PATH,
    "generic": GENERIC_WEBHOOK_PATH,
}
#: Every provider path the narrow ingress bypass covers (kept as a frozenset so
#: the composition root's ``OriginGuard`` exemption stays one lookup).
WEBHOOK_INGRESS_PATHS = frozenset(_WEBHOOK_PATHS.values())

DEFAULT_RATE_LIMIT = 60
DEFAULT_RATE_WINDOW_SECONDS = 60.0
DEFAULT_RATE_MAX_KEYS = 4_096
_BOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_BOT_HEALTH: dict[str, dict[str, Any]] = {}


class SlidingWindowRateLimiter:
    """Per-provider/per-source sliding-window limiter (pure, in-process)."""

    def __init__(
        self,
        limit: int = DEFAULT_RATE_LIMIT,
        window_seconds: float = DEFAULT_RATE_WINDOW_SECONDS,
        *,
        max_keys: int = DEFAULT_RATE_MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window_seconds = max(0.001, float(window_seconds))
        self.max_keys = max(1, int(max_keys))
        self._clock = clock
        self._hits: dict[str, list[float]] = {}
        self._last_seen: dict[str, float] = {}

    def allow(self, key: str, *, now: float | None = None) -> tuple[bool, float]:
        """``(allowed, retry_after_seconds)``; a rejected key is not recorded."""
        current = self._clock() if now is None else float(now)
        bucket = self._hits.setdefault(str(key), [])
        cutoff = current - self.window_seconds
        if bucket and bucket[0] < cutoff:
            self._hits[str(key)] = bucket = [stamp for stamp in bucket if stamp >= cutoff]
        if len(bucket) >= self.limit:
            retry_after = self.window_seconds - (current - bucket[0])
            return False, max(0.0, retry_after)
        bucket.append(current)
        self._last_seen[str(key)] = current
        if len(self._hits) > self.max_keys:
            oldest = min(self._last_seen, key=lambda name: self._last_seen[name])
            self._hits.pop(oldest, None)
            self._last_seen.pop(oldest, None)
        return True, 0.0

    def reset(self) -> None:
        self._hits.clear()
        self._last_seen.clear()


_rate_limiter_override: SlidingWindowRateLimiter | None = None


def set_webhook_rate_limiter(limiter: SlidingWindowRateLimiter | None) -> SlidingWindowRateLimiter | None:
    """Process-wide override for tests / alternate runtimes. Returns the old one."""
    global _rate_limiter_override
    previous = _rate_limiter_override
    _rate_limiter_override = limiter
    return previous


def _rate_limiter(request: Request) -> SlidingWindowRateLimiter:
    if _rate_limiter_override is not None:
        return _rate_limiter_override
    limiter = getattr(request.app.state, "webhook_rate_limiter", None)
    if not isinstance(limiter, SlidingWindowRateLimiter):
        limiter = SlidingWindowRateLimiter()
        request.app.state.webhook_rate_limiter = limiter
    return limiter


def _rate_rejection(request: Request, provider: str) -> JSONResponse | None:
    """Refuse an over-limit delivery **before** the body is read."""
    client = getattr(request, "client", None)
    source = str(getattr(client, "host", "") or "unknown")
    allowed, retry_after = _rate_limiter(request).allow(f"{provider}:{source}")
    if allowed:
        return None
    return JSONResponse(
        status_code=429,
        content={"detail": "webhook rate limit exceeded"},
        headers={"Retry-After": str(max(1, math.ceil(retry_after)))},
    )


def _record_health(key: str, *, ok: bool, error: str = "") -> None:
    row = _BOT_HEALTH.setdefault(key, {"accepted": 0, "failed": 0, "last_error": "", "last_delivery_at": None})
    if ok:
        row["accepted"] += 1
        row["last_error"] = ""
    else:
        row["failed"] += 1
        row["last_error"] = str(error)[:240]
    row["last_delivery_at"] = time.time()


def get_webhook_bot_health() -> dict[str, dict[str, Any]]:
    """Return a copy of per-bot delivery health for authenticated/admin surfaces."""
    return {key: dict(value) for key, value in _BOT_HEALTH.items()}


def _provider_for_bot(provider: Any, bot_id: str) -> Any:
    """Bind a provider adapter to its own bot secret without mutating the registry."""
    if not _BOT_ID_RE.fullmatch(bot_id):
        raise WebhookHttpError(404, "unknown webhook bot")
    secret_name = f"ATLAS_{provider.name.upper()}_BOT_{bot_id.upper().replace('-', '_').replace('.', '_')}_WEBHOOK_SECRET"
    secret = str(os.environ.get(secret_name, "") or "").strip()
    if not secret:
        raise WebhookHttpError(503, f"webhook secret is unavailable; set {secret_name}")
    bound = copy(provider)
    if hasattr(bound, "_secret_resolver"):
        if hasattr(bound, "_secret"):
            bound._secret = ""
        bound._secret_resolver = lambda: secret
    else:
        bound._secret = secret
    return bound

router = APIRouter(tags=["webhooks"])

WebhookDispatcher = Callable[[WebhookDelivery], Awaitable[Any]]

_dispatcher: WebhookDispatcher | None = None


def set_webhook_dispatcher(dispatcher: WebhookDispatcher | None) -> WebhookDispatcher | None:
    """Replace the delivery sink (tests / alternate runtimes). Returns the old one."""
    global _dispatcher
    previous = _dispatcher
    _dispatcher = dispatcher
    return previous


def get_webhook_dispatcher() -> WebhookDispatcher:
    return _dispatcher or _default_dispatcher


async def _default_dispatcher(delivery: WebhookDelivery) -> dict[str, Any]:
    """Hand a verified delivery to the live automation event trigger."""
    from atlas.automation import get_automation_engine

    engine = get_automation_engine()
    if engine is None or not bool(getattr(engine, "started", False)):
        raise WebhookRuntimeUnavailable("automation engine is not running")
    manager = getattr(engine, "triggers", None)
    if manager is None:
        from atlas.automation.triggers import EventTriggerManager

        # Webhook ingress does not need the watchdog observer; constructing the
        # manager only gives the fan-out method its engine/store binding.
        manager = EventTriggerManager(engine)
    return await manager.trigger_webhook_events(
        delivery.to_trigger_payload(),
        provider=delivery.provider,
        event=delivery.event,
    )


async def read_bounded_body(request: Request, limit: int) -> bytes:
    """Read at most *limit* bytes, rejecting an oversized chunked body early."""
    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.strip().isdecimal():
            raise WebhookHttpError(400, "invalid Content-Length header")
        if int(declared) > limit:
            raise WebhookHttpError(413, "webhook body exceeds the configured limit")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > limit:
            raise WebhookHttpError(413, "webhook body exceeds the configured limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _summary(delivery: WebhookDelivery, result: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "status": "accepted",
        "provider": delivery.provider,
        "event": delivery.event,
        "delivery_id": delivery.delivery_id,
    }
    if isinstance(result, Mapping):
        summary["matched"] = int(result.get("matched") or 0)
        fired = result.get("fired")
        if isinstance(fired, list):
            summary["triggered"] = [
                str(row.get("automation_id", ""))
                for row in fired
                if isinstance(row, Mapping)
            ]
        errors = result.get("errors")
        if isinstance(errors, list):
            summary["errors"] = len(errors)
    return summary


async def _handle_delivery_request(
    request: Request, provider: Any, path: str, *, bot_id: str | None = None,
) -> JSONResponse:
    """Authenticate, de-duplicate and dispatch one provider delivery."""
    delivery: WebhookDelivery | None = None
    store: Any = None
    claimed = False
    try:
        health_key = f"{provider.name}/{bot_id}" if bot_id else provider.name
        reject = _rate_rejection(request, health_key)
        if reject is not None:
            log.warning("webhook.rate_limited", provider=provider.name, path=path)
            return reject
        provider.validate_content_type(request.headers)
        body = await read_bounded_body(request, provider.max_body_bytes)
        delivery = provider.verify(request.headers, body)
        if bot_id:
            delivery = replace(delivery, provider=f"{delivery.provider}:{bot_id}", payload={**delivery.payload, "bot_id": bot_id})
        store = get_webhook_delivery_store()
        if not store.claim(delivery.provider, delivery.delivery_id):
            log.info(
                "webhook.duplicate_delivery",
                provider=delivery.provider,
                delivery_id=delivery.delivery_id,
                webhook_event=delivery.event,
            )
            return JSONResponse(
                status_code=202,
                content={
                    "status": "duplicate",
                    "provider": delivery.provider,
                    "event": delivery.event,
                    "delivery_id": delivery.delivery_id,
                },
            )
        claimed = True
        result = await get_webhook_dispatcher()(delivery)
        _record_health(health_key, ok=True)
        log.info(
            "webhook.delivery_accepted",
            provider=delivery.provider,
            delivery_id=delivery.delivery_id,
            webhook_event=delivery.event,
        )
        return JSONResponse(status_code=202, content=_summary(delivery, result))
    except WebhookHttpError as exc:
        if bot_id:
            _record_health(f"{provider.name}/{bot_id}", ok=False, error=exc.detail)
        # A 5xx after the claim means the runtime never accepted the delivery;
        # release it so a provider retry is not swallowed as a duplicate.
        if claimed and exc.status_code >= 500 and delivery is not None and store is not None:
            _release_claim(store, delivery)
        log.warning(
            "webhook.delivery_rejected",
            status=exc.status_code,
            detail=exc.detail,
            path=path,
        )
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    except Exception as exc:  # noqa: BLE001 - stable ingress failure, never a traceback
        if bot_id:
            _record_health(f"{provider.name}/{bot_id}", ok=False, error=str(exc))
        if claimed and delivery is not None and store is not None:
            _release_claim(store, delivery)
        log.exception("webhook.ingress_failed", error=str(exc))
        failure = WebhookRuntimeUnavailable("webhook ingress is unavailable")
        return JSONResponse(
            status_code=failure.status_code, content={"detail": failure.detail},
        )


@router.post(GITHUB_WEBHOOK_PATH, status_code=202)
async def receive_github_webhook(request: Request) -> JSONResponse:
    """Authenticate, de-duplicate and dispatch one GitHub delivery."""
    return await _handle_delivery_request(
        request, get_github_webhook_provider(), GITHUB_WEBHOOK_PATH)


@router.post(GITLAB_WEBHOOK_PATH, status_code=202)
async def receive_gitlab_webhook(request: Request) -> JSONResponse:
    """Authenticate, de-duplicate and dispatch one GitLab delivery."""
    return await _handle_delivery_request(
        request, get_webhook_registry().resolve_http("gitlab"), GITLAB_WEBHOOK_PATH)


@router.post(LINEAR_WEBHOOK_PATH, status_code=202)
async def receive_linear_webhook(request: Request) -> JSONResponse:
    """Authenticate, de-duplicate and dispatch one Linear delivery."""
    return await _handle_delivery_request(
        request, get_webhook_registry().resolve_http("linear"), LINEAR_WEBHOOK_PATH)


@router.post(GENERIC_WEBHOOK_PATH, status_code=202)
async def receive_generic_webhook(request: Request) -> JSONResponse:
    """Authenticate, de-duplicate and dispatch one generic HMAC V2 delivery."""
    return await _handle_delivery_request(
        request, get_webhook_registry().resolve_http("generic"), GENERIC_WEBHOOK_PATH)


@router.post("/api/webhooks/{provider_name}/bots/{bot_id}", status_code=202)
async def receive_bot_webhook(request: Request, provider_name: str, bot_id: str) -> JSONResponse:
    """Receive a provider delivery for a distinct bot identity and secret."""
    provider = get_webhook_registry().resolve_http(provider_name)
    try:
        provider = _provider_for_bot(provider, bot_id)
    except WebhookHttpError as exc:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await _handle_delivery_request(
        request, provider, request.url.path, bot_id=bot_id)


@router.get("/api/webhooks/bots/status")
async def webhook_bot_status() -> dict[str, Any]:
    """Operational counters only; never includes configured signing secrets."""
    return {"bots": get_webhook_bot_health()}


def _release_claim(store: Any, delivery: WebhookDelivery) -> None:
    try:
        store.release(delivery.provider, delivery.delivery_id)
    except Exception as exc:  # noqa: BLE001 - the 5xx response must still be sent
        log.warning(
            "webhook.claim_release_failed",
            provider=delivery.provider,
            delivery_id=delivery.delivery_id,
            error=str(exc),
        )


_ingress_app: FastAPI | None = None


def get_webhook_ingress_app() -> FastAPI:
    """The dedicated ASGI app the middleware dispatches the exact path to.

    It contains only :data:`router`, so a bypassed delivery reaches the
    HMAC/body/header checks without passing ``OriginGuard`` again — and it is
    *not* the caller's main app, which is what prevents the middleware from
    re-entering its own stack.
    """
    global _ingress_app
    if _ingress_app is None:
        ingress = FastAPI(title="Atlas webhook ingress")
        ingress.include_router(router)
        _ingress_app = ingress
    return _ingress_app


class WebhookIngressMiddleware:
    """Narrow ASGI bypass for signed provider deliveries.

    ``app`` is the next application in the stack (normally the
    ``OriginGuard``-protected app).  For a ``POST`` to any
    :data:`WEBHOOK_INGRESS_PATHS` entry (GitHub/GitLab/Linear/Generic) the
    request is sent to a dedicated ingress sub-app built in this module; every
    other request is forwarded to ``app`` unchanged: no Origin/token/client
    header is read, rewritten or fabricated.

    ``webhook_app`` exists only for tests that need to inspect a custom ingress
    app.  It must be an *independent* ASGI application; passing the protected
    ``app`` itself is rejected because it would re-enter the same middleware
    stack and recurse.  Omitting it is the production form and always safe.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        webhook_app: ASGIApp | None = None,
        path: str | None = None,
        paths: frozenset[str] | set[str] | None = None,
    ) -> None:
        if webhook_app is app:
            raise ValueError(
                "webhook_app must be a separate ingress app; passing the protected "
                "app back into its own middleware stack would recurse"
            )
        self.app = app
        if paths is not None:
            self.paths = frozenset(str(item) for item in paths)
        elif path is not None:
            self.paths = frozenset({str(path)})
        else:
            self.paths = WEBHOOK_INGRESS_PATHS
        self.path = str(path) if path is not None else GITHUB_WEBHOOK_PATH
        self.webhook_app = webhook_app or get_webhook_ingress_app()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope.get("type") == "http"
            and str(scope.get("method") or "").upper() == "POST"
            and (
                scope.get("path") in self.paths
                or bool(re.fullmatch(r"/api/webhooks/[a-z0-9_-]+/bots/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", str(scope.get("path") or "")))
            )
        ):
            await self.webhook_app(scope, receive, send)
            return
        await self.app(scope, receive, send)


__all__ = [
    "GENERIC_WEBHOOK_PATH",
    "GITHUB_WEBHOOK_PATH",
    "GITLAB_WEBHOOK_PATH",
    "LINEAR_WEBHOOK_PATH",
    "WEBHOOK_INGRESS_PATHS",
    "SlidingWindowRateLimiter",
    "WebhookDispatcher",
    "WebhookIngressMiddleware",
    "get_webhook_dispatcher",
    "get_webhook_ingress_app",
    "get_webhook_bot_health",
    "read_bounded_body",
    "router",
    "set_webhook_dispatcher",
    "set_webhook_rate_limiter",
]
