"""Provider-neutral webhook ingress contracts (PACK-47).

A provider authenticates one raw HTTP delivery and returns a
:class:`WebhookDelivery`.  Provider-specific header rules, signing schemes and
payload shapes stay in their adapter (``github.py``); delivery-id dedup,
routing to automations and HTTP status mapping stay provider-neutral.

Nothing here imports FastAPI, the automation engine or Atlas config at module
import time, so the adapters are unit-testable in isolation.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

DEFAULT_MAX_BODY_BYTES = 1024 * 1024
#: Upper bounds that keep a malicious delivery id/event from becoming ledger or
#: log memory growth.  GitHub ids are UUID-ish and event names short.
MAX_DELIVERY_ID_CHARS = 256
MAX_EVENT_CHARS = 128


class WebhookError(RuntimeError):
    """Base class for webhook ingress failures."""


class WebhookHttpError(WebhookError):
    """A failure with the exact HTTP status the ingress must answer."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.detail = str(detail)


class WebhookSecretUnavailable(WebhookHttpError):
    """The provider secret is not configured; fail closed with 503."""

    def __init__(self, detail: str = "webhook secret is unavailable") -> None:
        super().__init__(503, detail)


class WebhookRuntimeUnavailable(WebhookHttpError):
    """The automation runtime cannot accept deliveries right now."""

    def __init__(self, detail: str = "webhook runtime is unavailable") -> None:
        super().__init__(503, detail)


class WebhookStorageUnavailable(WebhookHttpError):
    """The persistent delivery-id store cannot be read/written."""

    def __init__(self, detail: str = "webhook delivery store is unavailable") -> None:
        super().__init__(503, detail)


@dataclass(frozen=True)
class WebhookDelivery:
    """One authenticated provider delivery, safe to hand to automations."""

    provider: str
    delivery_id: str
    event: str
    payload: dict[str, Any]
    received_at: float
    source: str = ""
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)

    def to_trigger_payload(self) -> dict[str, Any]:
        """The dict shape stored on the automation run receipt."""
        return {
            "provider": self.provider,
            "source": self.source or self.provider,
            "event": self.event,
            "delivery_id": self.delivery_id,
            "received_at": self.received_at,
            "payload": dict(self.payload),
        }


@runtime_checkable
class WebhookProvider(Protocol):
    """Adapter contract: authenticate headers+raw body into a delivery."""

    name: str
    max_body_bytes: int

    def verify(
        self,
        headers: Mapping[str, Any],
        body: bytes,
        *,
        received_at: float | None = None,
    ) -> WebhookDelivery: ...


def header_values(headers: Mapping[str, Any], name: str) -> list[str]:
    """Case-insensitive header values, including duplicate delivery headers."""
    lowered = name.lower()
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        try:
            return [str(value) for value in getlist(lowered)]
        except (TypeError, ValueError, KeyError):
            pass
    value = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(lowered)
        if value is None:
            value = getter(name)
    if value is None and isinstance(headers, Mapping):
        for key, item in headers.items():
            if str(key).lower() == lowered:
                value = item
                break
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def required_header(headers: Mapping[str, Any], name: str) -> str:
    """One unambiguous, non-empty header (duplicates are rejected)."""
    values = header_values(headers, name)
    if len(values) != 1 or not values[0].strip():
        raise WebhookHttpError(400, f"missing {name} header")
    return values[0]


def is_json_content_type(value: str | None) -> bool:
    """``application/json`` with at most one ``charset=utf-8`` parameter."""
    if not value:
        return False
    parts = [part.strip() for part in value.split(";")]
    media_type = parts[0].lower()
    if media_type != "application/json":
        return False
    parameters = parts[1:]
    if not parameters:
        return True
    if len(parameters) != 1:
        return False
    return parameters[0].lower().replace('"', "") in {"charset=utf-8"}


def require_json_object(payload: Any) -> dict[str, Any]:
    """Reject arrays/scalars so every automation sees the same object shape."""
    if not isinstance(payload, dict):
        raise WebhookHttpError(400, "webhook payload must be a JSON object")
    return payload


class WebhookProviderRegistry:
    """Name → adapter resolution; registration is explicit and duplicate-safe."""

    def __init__(self, providers: Iterable[WebhookProvider] = ()) -> None:
        self._providers: dict[str, WebhookProvider] = {}
        for provider in providers:
            self.register(provider)

    def register(self, provider: WebhookProvider, *, replace: bool = False) -> None:
        name = str(getattr(provider, "name", "") or "").strip()
        if not name:
            raise ValueError("webhook provider needs a non-empty name")
        if not replace and name in self._providers:
            raise ValueError(f"webhook provider already registered: {name}")
        if not callable(getattr(provider, "verify", None)):
            raise TypeError(f"webhook provider {name!r} has no verify()")
        self._providers[name] = provider

    def resolve(self, name: str) -> WebhookProvider:
        key = str(name or "").strip()
        provider = self._providers.get(key)
        if provider is None:
            raise KeyError(f"unknown webhook provider: {key!r}")
        return provider

    def names(self) -> list[str]:
        return sorted(self._providers)


__all__ = [
    "DEFAULT_MAX_BODY_BYTES",
    "MAX_DELIVERY_ID_CHARS",
    "MAX_EVENT_CHARS",
    "WebhookDelivery",
    "WebhookError",
    "WebhookHttpError",
    "WebhookProvider",
    "WebhookProviderRegistry",
    "WebhookRuntimeUnavailable",
    "WebhookSecretUnavailable",
    "WebhookStorageUnavailable",
    "header_values",
    "is_json_content_type",
    "required_header",
    "require_json_object",
]