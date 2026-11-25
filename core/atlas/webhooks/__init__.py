"""Unified webhook providers for Atlas (PACK-47).

* :class:`atlas.webhooks.github.GitHubWebhookProvider` — GitHub
  ``X-Hub-Signature-256`` HMAC-SHA256 over the raw body.
* :class:`atlas.webhooks.delivery_store.DeliveryStore` — persistent, bounded
  delivery-id replay protection.
* :class:`atlas.webhooks.base.WebhookProviderRegistry` — name → adapter.

The HTTP ingress lives in :mod:`atlas.api.webhook_router`.  The composition root
includes its ``router`` and adds ``WebhookIngressMiddleware`` outside
``OriginGuard`` so a real (non-loopback, tokenless) GitHub delivery reaches the
route's HMAC/body/header checks.
"""

from __future__ import annotations

from atlas.webhooks.base import (
    DEFAULT_MAX_BODY_BYTES,
    WebhookDelivery,
    WebhookError,
    WebhookHttpError,
    WebhookProvider,
    WebhookProviderRegistry,
    WebhookRuntimeUnavailable,
    WebhookSecretUnavailable,
    WebhookStorageUnavailable,
    is_json_content_type,
    require_json_object,
    required_header,
)
from atlas.webhooks.delivery_store import DeliveryStore
from atlas.webhooks.github import (
    GITHUB_DELIVERY_HEADER,
    GITHUB_EVENT_HEADER,
    GITHUB_MAX_BODY_ENV,
    GITHUB_PROVIDER_NAME,
    GITHUB_SECRET_ENV,
    GITHUB_SECRET_ENV_ALIASES,
    GITHUB_SIGNATURE_HEADER,
    GitHubWebhookProvider,
    github_webhook_secret,
    max_body_bytes_from_env,
    verify_github_signature,
)

_STORE: DeliveryStore | None = None
_GITHUB_PROVIDER: GitHubWebhookProvider | None = None
_REGISTRY: WebhookProviderRegistry | None = None


def get_webhook_delivery_store() -> DeliveryStore:
    """Process-wide default store under ``DATA_ROOT/data`` (config imported lazily)."""
    global _STORE
    if _STORE is None:
        _STORE = DeliveryStore()
    return _STORE


def set_webhook_delivery_store(store: DeliveryStore | None) -> DeliveryStore | None:
    """Replace the default store (tests / alternate data dirs). Returns the old one."""
    global _STORE
    previous = _STORE
    _STORE = store
    return previous


def get_github_webhook_provider() -> GitHubWebhookProvider:
    global _GITHUB_PROVIDER
    if _GITHUB_PROVIDER is None:
        _GITHUB_PROVIDER = GitHubWebhookProvider()
    return _GITHUB_PROVIDER


def set_github_webhook_provider(
    provider: GitHubWebhookProvider | None,
) -> GitHubWebhookProvider | None:
    global _GITHUB_PROVIDER, _REGISTRY
    previous = _GITHUB_PROVIDER
    _GITHUB_PROVIDER = provider
    # The registry caches the provider instance; rebuild lazily on next resolve.
    _REGISTRY = None
    return previous


def get_webhook_registry() -> WebhookProviderRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = WebhookProviderRegistry([get_github_webhook_provider()])
    return _REGISTRY


def resolve_webhook_provider(name: str = GITHUB_PROVIDER_NAME) -> WebhookProvider:
    return get_webhook_registry().resolve(name)


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "DeliveryStore",
    "GITHUB_DELIVERY_HEADER",
    "GITHUB_EVENT_HEADER",
    "GITHUB_MAX_BODY_ENV",
    "GITHUB_PROVIDER_NAME",
    "GITHUB_SECRET_ENV",
    "GITHUB_SECRET_ENV_ALIASES",
    "GITHUB_SIGNATURE_HEADER",
    "GitHubWebhookProvider",
    "WebhookDelivery",
    "WebhookError",
    "WebhookHttpError",
    "WebhookProvider",
    "WebhookProviderRegistry",
    "WebhookRuntimeUnavailable",
    "WebhookSecretUnavailable",
    "WebhookStorageUnavailable",
    "get_github_webhook_provider",
    "get_webhook_delivery_store",
    "get_webhook_registry",
    "github_webhook_secret",
    "is_json_content_type",
    "max_body_bytes_from_env",
    "require_json_object",
    "required_header",
    "resolve_webhook_provider",
    "set_github_webhook_provider",
    "set_webhook_delivery_store",
    "verify_github_signature",
]