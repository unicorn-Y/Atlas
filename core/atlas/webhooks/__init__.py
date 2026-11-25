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
from atlas.webhooks.providers import (
    GENERIC_DELIVERY_HEADER,
    GENERIC_EVENT_HEADER,
    GENERIC_PROVIDER_NAME,
    GENERIC_SECRET_ENV,
    GENERIC_SIGNATURE_HEADER,
    GENERIC_TIMESTAMP_HEADER,
    GITLAB_DELIVERY_HEADER,
    GITLAB_EVENT_HEADER,
    GITLAB_PROVIDER_NAME,
    GITLAB_SECRET_ENV,
    GITLAB_SIGNATURE_HEADER,
    GITLAB_TOKEN_HEADER,
    LINEAR_DELIVERY_HEADER,
    LINEAR_EVENT_HEADER,
    LINEAR_PROVIDER_NAME,
    LINEAR_SECRET_ENV,
    LINEAR_SIGNATURE_HEADER,
    GenericHmacV2Provider,
    GitLabWebhookProvider,
    LinearWebhookProvider,
    ProviderRegistry,
    providers_from_env,
)

_STORE: DeliveryStore | None = None
_GITHUB_PROVIDER: GitHubWebhookProvider | None = None
_REGISTRY: ProviderRegistry | None = None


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


def get_webhook_registry() -> ProviderRegistry:
    """Registry with GitHub + GitLab + Linear + generic HMAC V2.

    Provider secrets resolve lazily from ``ATLAS_<PROVIDER>_WEBHOOK_SECRET``, so
    an unconfigured provider fails closed with 503 at verification time rather
    than disappearing from the route table.  The module-level GitHub provider is
    reused (a test/alternate instance installed via
    :func:`set_github_webhook_provider` stays authoritative).
    """
    global _REGISTRY
    if _REGISTRY is None:
        registry = providers_from_env()
        registry.register(get_github_webhook_provider(), replace=True)
        _REGISTRY = registry
    return _REGISTRY


def resolve_webhook_provider(name: str = GITHUB_PROVIDER_NAME) -> WebhookProvider:
    return get_webhook_registry().resolve(name)


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "DeliveryStore",
    "GENERIC_DELIVERY_HEADER",
    "GENERIC_EVENT_HEADER",
    "GENERIC_PROVIDER_NAME",
    "GENERIC_SECRET_ENV",
    "GENERIC_SIGNATURE_HEADER",
    "GENERIC_TIMESTAMP_HEADER",
    "GITHUB_DELIVERY_HEADER",
    "GITHUB_EVENT_HEADER",
    "GITHUB_MAX_BODY_ENV",
    "GITHUB_PROVIDER_NAME",
    "GITHUB_SECRET_ENV",
    "GITHUB_SECRET_ENV_ALIASES",
    "GITHUB_SIGNATURE_HEADER",
    "GITLAB_DELIVERY_HEADER",
    "GITLAB_EVENT_HEADER",
    "GITLAB_PROVIDER_NAME",
    "GITLAB_SECRET_ENV",
    "GITLAB_SIGNATURE_HEADER",
    "GITLAB_TOKEN_HEADER",
    "GitHubWebhookProvider",
    "GitLabWebhookProvider",
    "GenericHmacV2Provider",
    "LINEAR_DELIVERY_HEADER",
    "LINEAR_EVENT_HEADER",
    "LINEAR_PROVIDER_NAME",
    "LINEAR_SECRET_ENV",
    "LINEAR_SIGNATURE_HEADER",
    "LinearWebhookProvider",
    "ProviderRegistry",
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
    "providers_from_env",
    "require_json_object",
    "required_header",
    "resolve_webhook_provider",
    "set_github_webhook_provider",
    "set_webhook_delivery_store",
    "verify_github_signature",
]