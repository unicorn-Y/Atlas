"""GitHub webhook adapter: ``X-Hub-Signature-256`` over the raw body (PACK-47).

Mirrors the DSH ``webhook-github`` ingress contract:

* ``POST`` only (the router answers 405 for other methods);
* ``Content-Type: application/json`` with at most one ``charset=utf-8``;
* raw-body ceiling (default 1 MiB, configurable);
* required ``X-Hub-Signature-256``, ``X-GitHub-Delivery`` and ``X-GitHub-Event``;
* HMAC-SHA256 over the **exact bytes received** with ``hmac.compare_digest``;
* JSON object payload;
* the shared secret comes from ``ATLAS_GITHUB_WEBHOOK_SECRET`` (alias
  ``ATLAS_WEBHOOK_GITHUB_SECRET``) — never a hard-coded/default value.
  An unconfigured secret fails closed with 503.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from atlas.webhooks.base import (
    DEFAULT_MAX_BODY_BYTES,
    MAX_DELIVERY_ID_CHARS,
    MAX_EVENT_CHARS,
    WebhookDelivery,
    WebhookHttpError,
    WebhookSecretUnavailable,
    header_values,
    is_json_content_type,
    require_json_object,
    required_header,
)

GITHUB_SIGNATURE_HEADER = "x-hub-signature-256"
GITHUB_DELIVERY_HEADER = "x-github-delivery"
GITHUB_EVENT_HEADER = "x-github-event"
GITHUB_SECRET_ENV = "ATLAS_GITHUB_WEBHOOK_SECRET"
GITHUB_SECRET_ENV_ALIASES = (GITHUB_SECRET_ENV, "ATLAS_WEBHOOK_GITHUB_SECRET")
GITHUB_MAX_BODY_ENV = "ATLAS_GITHUB_WEBHOOK_MAX_BYTES"
GITHUB_PROVIDER_NAME = "github"
_SIGNATURE_PREFIX = "sha256="


def github_webhook_secret() -> str:
    """Resolve the ingress secret from the environment, or raise 503."""
    for name in GITHUB_SECRET_ENV_ALIASES:
        value = str(os.environ.get(name, "") or "").strip()
        if value:
            return value
    raise WebhookSecretUnavailable(
        f"GitHub webhook secret is unavailable; set {GITHUB_SECRET_ENV}"
    )


def max_body_bytes_from_env(default: int = DEFAULT_MAX_BODY_BYTES) -> int:
    """Operator-tunable ceiling; invalid values keep the safe default."""
    try:
        value = int(os.environ.get(GITHUB_MAX_BODY_ENV, ""))
    except (TypeError, ValueError):
        return int(default)
    return value if value > 0 else int(default)


def verify_github_signature(secret: str, body: bytes, signature: str) -> bool:
    """Constant-time HMAC-SHA256 verification over the exact raw body."""
    if not signature or not signature.lower().startswith(_SIGNATURE_PREFIX):
        return False
    provided = signature[len(_SIGNATURE_PREFIX):].strip()
    if len(provided) != 64:
        return False
    try:
        int(provided, 16)
    except ValueError:
        return False
    expected = hmac.new(
        str(secret).encode("utf-8"), bytes(body), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, provided.lower())


class GitHubWebhookProvider:
    """Authenticate one GitHub delivery; no routing/dedup side effects."""

    name = GITHUB_PROVIDER_NAME
    source = GITHUB_PROVIDER_NAME

    def __init__(
        self,
        *,
        secret: str | None = None,
        secret_resolver: Callable[[], str] | None = None,
        max_body_bytes: int | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._secret = str(secret).strip() if secret else ""
        self._secret_resolver = secret_resolver or github_webhook_secret
        self._max_body_bytes = int(
            max_body_bytes if max_body_bytes is not None else max_body_bytes_from_env()
        )
        if self._max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be > 0")
        self._clock = clock

    @property
    def max_body_bytes(self) -> int:
        return self._max_body_bytes

    def resolve_secret(self) -> str:
        if self._secret:
            return self._secret
        secret = str(self._secret_resolver() or "").strip()
        if not secret:
            raise WebhookSecretUnavailable(
                f"GitHub webhook secret is unavailable; set {GITHUB_SECRET_ENV}"
            )
        return secret

    def validate_content_type(self, headers: Mapping[str, Any]) -> None:
        values = header_values(headers, "content-type")
        if len(values) != 1 or not is_json_content_type(values[0]):
            raise WebhookHttpError(415, "content type must be application/json")

    def verify(
        self,
        headers: Mapping[str, Any],
        body: bytes,
        *,
        received_at: float | None = None,
    ) -> WebhookDelivery:
        self.validate_content_type(headers)
        if len(body) > self._max_body_bytes:
            raise WebhookHttpError(413, "webhook body exceeds the configured limit")
        signature = required_header(headers, GITHUB_SIGNATURE_HEADER)
        delivery_id = required_header(headers, GITHUB_DELIVERY_HEADER)
        event = required_header(headers, GITHUB_EVENT_HEADER)
        if len(delivery_id) > MAX_DELIVERY_ID_CHARS:
            raise WebhookHttpError(400, "X-GitHub-Delivery header is too long")
        if len(event) > MAX_EVENT_CHARS:
            raise WebhookHttpError(400, "X-GitHub-Event header is too long")
        secret = self.resolve_secret()
        if not verify_github_signature(secret, body, signature):
            raise WebhookHttpError(401, "invalid webhook signature")
        try:
            parsed: Any = json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WebhookHttpError(400, "request body is not valid JSON") from exc
        payload = require_json_object(parsed)
        return WebhookDelivery(
            provider=self.name,
            source=self.source,
            delivery_id=delivery_id,
            event=event,
            payload=payload,
            received_at=float(
                received_at if received_at is not None else self._clock()
            ),
        )


__all__ = [
    "GITHUB_DELIVERY_HEADER",
    "GITHUB_EVENT_HEADER",
    "GITHUB_MAX_BODY_ENV",
    "GITHUB_PROVIDER_NAME",
    "GITHUB_SECRET_ENV",
    "GITHUB_SECRET_ENV_ALIASES",
    "GITHUB_SIGNATURE_HEADER",
    "GitHubWebhookProvider",
    "github_webhook_secret",
    "max_body_bytes_from_env",
    "verify_github_signature",
]