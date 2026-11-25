"""Multi-provider webhook authentication (HPACK-23 / E-20).

The ingress was GitHub-only.  This module keeps the GitHub adapter untouched
(:class:`atlas.webhooks.github.GitHubWebhookProvider` is registered, not
rewritten) and adds the providers the audit calls for:

* **GitLab** — ``X-Gitlab-Token`` constant-time comparison, ``X-Gitlab-Event``,
  ``X-Gitlab-Event-UUID`` as the delivery id, and an optional
  ``X-Gitlab-Signature`` HMAC over the raw body.
* **Linear** — ``Linear-Signature`` HMAC-SHA256 over the raw body,
  ``Linear-Delivery`` / ``Linear-Event``, and freshness when
  ``Linear-Timestamp`` is present.
* **Generic HMAC V2** — ``X-Atlas-Timestamp`` +
  ``X-Atlas-Signature-256: sha256=HMAC(secret, f"{timestamp}.{body}")``.
  A missing/expired timestamp and a V1 body-only signature are rejected with an
  explicit 401 reason: a body-only signature never expires, so replaying it is
  trivial.

``providers_from_env`` builds the registry used by the HTTP routes; every
provider resolves its secret lazily from ``ATLAS_<PROVIDER>_WEBHOOK_SECRET`` and
fails closed with 503 when unset.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from atlas.webhooks.base import (
    DEFAULT_MAX_BODY_BYTES,
    MAX_DELIVERY_ID_CHARS,
    MAX_EVENT_CHARS,
    WebhookDelivery,
    WebhookHttpError,
    WebhookProvider,
    WebhookProviderRegistry,
    WebhookSecretUnavailable,
    header_values,
    is_json_content_type,
    require_json_object,
    required_header,
)
from atlas.webhooks.github import GitHubWebhookProvider

GITLAB_PROVIDER_NAME = "gitlab"
LINEAR_PROVIDER_NAME = "linear"
GENERIC_PROVIDER_NAME = "generic"

GITLAB_TOKEN_HEADER = "x-gitlab-token"
GITLAB_SIGNATURE_HEADER = "x-gitlab-signature"
GITLAB_EVENT_HEADER = "x-gitlab-event"
GITLAB_DELIVERY_HEADER = "x-gitlab-event-uuid"
GITLAB_SECRET_ENV = "ATLAS_GITLAB_WEBHOOK_SECRET"
GITLAB_SIGNING_SECRET_ENV = "ATLAS_GITLAB_WEBHOOK_SIGNING_SECRET"

LINEAR_SIGNATURE_HEADER = "linear-signature"
LINEAR_DELIVERY_HEADER = "linear-delivery"
LINEAR_EVENT_HEADER = "linear-event"
LINEAR_TIMESTAMP_HEADER = "linear-timestamp"
LINEAR_SECRET_ENV = "ATLAS_LINEAR_WEBHOOK_SECRET"

GENERIC_TIMESTAMP_HEADER = "x-atlas-timestamp"
GENERIC_SIGNATURE_HEADER = "x-atlas-signature-256"
GENERIC_DELIVERY_HEADER = "x-atlas-delivery"
GENERIC_EVENT_HEADER = "x-atlas-event"
GENERIC_SECRET_ENV = "ATLAS_GENERIC_WEBHOOK_SECRET"
GENERIC_TOLERANCE_SECONDS = 300.0
SHA256_PREFIX = "sha256="


class ProviderRegistry(WebhookProviderRegistry):
    """Multi-provider registry with HTTP-shaped resolution helpers."""

    def resolve_http(self, name: str) -> WebhookProvider:
        """Resolve or raise the exact 404 the ingress should answer."""
        try:
            return self.resolve(name)
        except KeyError as exc:
            raise WebhookHttpError(404, f"unknown webhook provider: {name}") from exc

    def register_many(self, providers: Iterable[WebhookProvider]) -> None:
        for provider in providers:
            self.register(provider)


def _secret_from_env(names: Iterable[str], label: str) -> Callable[[], str]:
    names = tuple(names)

    def resolve() -> str:
        for name in names:
            value = str(os.environ.get(name, "") or "").strip()
            if value:
                return value
        raise WebhookSecretUnavailable(
            f"{label} webhook secret is unavailable; set {names[0]}")

    return resolve


def _optional_secret_from_env(names: Iterable[str]) -> Callable[[], str]:
    names = tuple(names)

    def resolve() -> str:
        for name in names:
            value = str(os.environ.get(name, "") or "").strip()
            if value:
                return value
        return ""

    return resolve


def hmac_sha256_hex(secret: str, body: bytes) -> str:
    return hmac.new(str(secret).encode("utf-8"), bytes(body), hashlib.sha256).hexdigest()


def signature_matches(secret: str, body: bytes, provided: str) -> bool:
    """Constant-time HMAC check; accepts ``<hex>`` or ``sha256=<hex>``."""
    value = str(provided or "").strip().lower()
    if not value:
        return False
    if value.startswith(SHA256_PREFIX):
        value = value[len(SHA256_PREFIX):].strip()
    if len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return hmac.compare_digest(hmac_sha256_hex(secret, body), value)


def parse_timestamp(value: str) -> float | None:
    try:
        stamp = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if stamp > 10_000_000_000:  # milliseconds
        stamp /= 1000.0
    return stamp


def timestamp_is_fresh(
    value: str, *, now: float, tolerance: float = GENERIC_TOLERANCE_SECONDS
) -> bool:
    stamp = parse_timestamp(value)
    return stamp is not None and abs(float(now) - stamp) <= float(tolerance)


class _ProviderBase:
    """Shared content-type / body-size / JSON-object verification."""

    name = "provider"
    source = "provider"

    def __init__(self, *, max_body_bytes: int | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self._max_body_bytes = int(
            max_body_bytes if max_body_bytes is not None else DEFAULT_MAX_BODY_BYTES)
        if self._max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be > 0")
        self._clock = clock

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    def validate_content_type(self, headers: Mapping[str, Any]) -> None:
        values = header_values(headers, "content-type")
        if len(values) != 1 or not is_json_content_type(values[0]):
            raise WebhookHttpError(415, "content type must be application/json")

    def _guard_common(self, headers: Mapping[str, Any], body: bytes) -> None:
        self.validate_content_type(headers)
        if len(body) > self._max_body_bytes:
            raise WebhookHttpError(413, "webhook body exceeds the configured limit")

    @staticmethod
    def _delivery_headers(headers: Mapping[str, Any], delivery_name: str,
                          event_name: str) -> tuple[str, str]:
        delivery_id = required_header(headers, delivery_name)
        event = required_header(headers, event_name)
        if len(delivery_id) > MAX_DELIVERY_ID_CHARS:
            raise WebhookHttpError(400, f"{delivery_name} header is too long")
        if len(event) > MAX_EVENT_CHARS:
            raise WebhookHttpError(400, f"{event_name} header is too long")
        return delivery_id, event

    @staticmethod
    def _payload(body: bytes) -> dict[str, Any]:
        try:
            parsed: Any = json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookHttpError(400, "request body is not valid JSON") from exc
        return require_json_object(parsed)

    def _delivery(self, delivery_id: str, event: str, payload: dict[str, Any],
                  received_at: float | None) -> WebhookDelivery:
        return WebhookDelivery(
            provider=self.name,
            source=self.source,
            delivery_id=delivery_id,
            event=event,
            payload=payload,
            received_at=float(received_at if received_at is not None else self._clock()),
        )


class GitLabWebhookProvider(_ProviderBase):
    """``X-Gitlab-Token`` (and optional body HMAC) over one GitLab delivery."""

    name = GITLAB_PROVIDER_NAME
    source = GITLAB_PROVIDER_NAME

    def __init__(
        self,
        *,
        secret: str | None = None,
        secret_resolver: Callable[[], str] | None = None,
        signing_secret: str | None = None,
        signing_secret_resolver: Callable[[], str] | None = None,
        max_body_bytes: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(max_body_bytes=max_body_bytes, clock=clock)
        self._secret = str(secret).strip() if secret else ""
        self._secret_resolver = secret_resolver or _secret_from_env(
            (GITLAB_SECRET_ENV,), "GitLab")
        self._signing_secret = str(signing_secret).strip() if signing_secret else ""
        self._signing_secret_resolver = signing_secret_resolver or _optional_secret_from_env(
            (GITLAB_SIGNING_SECRET_ENV,))

    def resolve_secret(self) -> str:
        if self._secret:
            return self._secret
        return str(self._secret_resolver() or "").strip()

    def resolve_signing_secret(self) -> str:
        if self._signing_secret:
            return self._signing_secret
        return str(self._signing_secret_resolver() or "").strip()

    def verify(self, headers: Mapping[str, Any], body: bytes,
               *, received_at: float | None = None) -> WebhookDelivery:
        self._guard_common(headers, body)
        token = required_header(headers, GITLAB_TOKEN_HEADER)
        secret = self.resolve_secret()
        if not secret:
            raise WebhookSecretUnavailable(
                f"GitLab webhook secret is unavailable; set {GITLAB_SECRET_ENV}")
        if not hmac.compare_digest(str(secret).encode("utf-8"), token.encode("utf-8")):
            raise WebhookHttpError(401, "invalid GitLab webhook token")
        signing_secret = self.resolve_signing_secret()
        if signing_secret:
            values = header_values(headers, GITLAB_SIGNATURE_HEADER)
            signature = values[0] if len(values) == 1 else ""
            if not signature_matches(signing_secret, body, signature):
                raise WebhookHttpError(401, "invalid GitLab webhook signature")
        delivery_id, event = self._delivery_headers(
            headers, GITLAB_DELIVERY_HEADER, GITLAB_EVENT_HEADER)
        return self._delivery(delivery_id, event, self._payload(body), received_at)


class LinearWebhookProvider(_ProviderBase):
    """``Linear-Signature`` HMAC-SHA256 over the raw body."""

    name = LINEAR_PROVIDER_NAME
    source = LINEAR_PROVIDER_NAME

    def __init__(
        self,
        *,
        secret: str | None = None,
        secret_resolver: Callable[[], str] | None = None,
        max_body_bytes: int | None = None,
        tolerance: float = GENERIC_TOLERANCE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(max_body_bytes=max_body_bytes, clock=clock)
        self._secret = str(secret).strip() if secret else ""
        self._secret_resolver = secret_resolver or _secret_from_env(
            (LINEAR_SECRET_ENV,), "Linear")
        self.tolerance = float(tolerance)

    def resolve_secret(self) -> str:
        if self._secret:
            return self._secret
        secret = str(self._secret_resolver() or "").strip()
        if not secret:
            raise WebhookSecretUnavailable(
                f"Linear webhook secret is unavailable; set {LINEAR_SECRET_ENV}")
        return secret

    def verify(self, headers: Mapping[str, Any], body: bytes,
               *, received_at: float | None = None) -> WebhookDelivery:
        self._guard_common(headers, body)
        signature = required_header(headers, LINEAR_SIGNATURE_HEADER)
        secret = self.resolve_secret()
        if not signature_matches(secret, body, signature):
            raise WebhookHttpError(401, "invalid Linear webhook signature")
        stamps = header_values(headers, LINEAR_TIMESTAMP_HEADER)
        if stamps:
            current = float(self._clock())
            if not timestamp_is_fresh(stamps[0], now=current, tolerance=self.tolerance):
                raise WebhookHttpError(401, "Linear webhook timestamp is stale")
        delivery_id, event = self._delivery_headers(
            headers, LINEAR_DELIVERY_HEADER, LINEAR_EVENT_HEADER)
        return self._delivery(delivery_id, event, self._payload(body), received_at)


class GenericHmacV2Provider(_ProviderBase):
    """``X-Atlas-Timestamp`` + ``X-Atlas-Signature-256`` V2 over one delivery.

    V2 binds the timestamp into the signed material so a captured request has a
    bounded replay life.  A body-only V1 signature is rejected outright: it
    never expires, and accepting it would silently undo the replay protection.
    """

    name = GENERIC_PROVIDER_NAME
    source = GENERIC_PROVIDER_NAME

    def __init__(
        self,
        *,
        secret: str | None = None,
        secret_resolver: Callable[[], str] | None = None,
        max_body_bytes: int | None = None,
        tolerance: float = GENERIC_TOLERANCE_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(max_body_bytes=max_body_bytes, clock=clock)
        self._secret = str(secret).strip() if secret else ""
        self._secret_resolver = secret_resolver or _secret_from_env(
            (GENERIC_SECRET_ENV,), "Generic")
        self.tolerance = float(tolerance)

    def resolve_secret(self) -> str:
        if self._secret:
            return self._secret
        secret = str(self._secret_resolver() or "").strip()
        if not secret:
            raise WebhookSecretUnavailable(
                f"Generic webhook secret is unavailable; set {GENERIC_SECRET_ENV}")
        return secret

    def verify(self, headers: Mapping[str, Any], body: bytes,
               *, received_at: float | None = None) -> WebhookDelivery:
        self._guard_common(headers, body)
        stamps = header_values(headers, GENERIC_TIMESTAMP_HEADER)
        if len(stamps) != 1 or not stamps[0].strip():
            raise WebhookHttpError(
                401,
                "missing X-Atlas-Timestamp; V1 body-only signatures are rejected "
                "(no replay protection)")
        timestamp = stamps[0].strip()
        current = float(self._clock())
        if not timestamp_is_fresh(timestamp, now=current, tolerance=self.tolerance):
            raise WebhookHttpError(401, "webhook timestamp is outside the replay window")
        signatures = header_values(headers, GENERIC_SIGNATURE_HEADER)
        provided = signatures[0].strip() if len(signatures) == 1 else ""
        if not provided:
            raise WebhookHttpError(401, "missing X-Atlas-Signature-256 header")
        if not provided.lower().startswith(SHA256_PREFIX):
            raise WebhookHttpError(
                401,
                "only V2 signatures are accepted (sha256=HMAC(secret, timestamp.body)); "
                "V1 body-only signatures are rejected")
        secret = self.resolve_secret()
        expected = hmac.new(
            secret.encode("utf-8"),
            str(timestamp).encode("utf-8") + b"." + bytes(body),
            hashlib.sha256,
        ).hexdigest()
        supplied = provided[len(SHA256_PREFIX):].strip().lower()
        if len(supplied) != 64 or not hmac.compare_digest(expected, supplied):
            raise WebhookHttpError(
                401,
                "invalid V2 webhook signature (a body-only V1 signature is not accepted)")
        delivery_id, event = self._delivery_headers(
            headers, GENERIC_DELIVERY_HEADER, GENERIC_EVENT_HEADER)
        return self._delivery(delivery_id, event, self._payload(body), received_at)


def providers_from_env(
    *,
    max_body_bytes: int | None = None,
    clock: Callable[[], float] = time.time,
) -> ProviderRegistry:
    """Registry with GitHub + GitLab + Linear + Generic; unset secrets 503 later."""
    registry = ProviderRegistry()
    registry.register(GitHubWebhookProvider(max_body_bytes=max_body_bytes, clock=clock))
    registry.register(GitLabWebhookProvider(max_body_bytes=max_body_bytes, clock=clock))
    registry.register(LinearWebhookProvider(max_body_bytes=max_body_bytes, clock=clock))
    registry.register(GenericHmacV2Provider(max_body_bytes=max_body_bytes, clock=clock))
    return registry


__all__ = [
    "GENERIC_DELIVERY_HEADER",
    "GENERIC_EVENT_HEADER",
    "GENERIC_PROVIDER_NAME",
    "GENERIC_SECRET_ENV",
    "GENERIC_SIGNATURE_HEADER",
    "GENERIC_TIMESTAMP_HEADER",
    "GENERIC_TOLERANCE_SECONDS",
    "GITLAB_DELIVERY_HEADER",
    "GITLAB_EVENT_HEADER",
    "GITLAB_PROVIDER_NAME",
    "GITLAB_SECRET_ENV",
    "GITLAB_SIGNATURE_HEADER",
    "GITLAB_SIGNING_SECRET_ENV",
    "GITLAB_TOKEN_HEADER",
    "GenericHmacV2Provider",
    "GitLabWebhookProvider",
    "LINEAR_DELIVERY_HEADER",
    "LINEAR_EVENT_HEADER",
    "LINEAR_PROVIDER_NAME",
    "LINEAR_SECRET_ENV",
    "LINEAR_SIGNATURE_HEADER",
    "LINEAR_TIMESTAMP_HEADER",
    "LinearWebhookProvider",
    "ProviderRegistry",
    "SHA256_PREFIX",
    "hmac_sha256_hex",
    "parse_timestamp",
    "providers_from_env",
    "signature_matches",
    "timestamp_is_fresh",
]