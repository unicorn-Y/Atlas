"""Capability-driven request pruning and token-billing hand-off for media providers."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Optional

from atlas.tools.media_providers.base import (
    BILLING_TOKEN,
    FAMILY_IMAGE,
    FAMILY_VIDEO,
    MediaGenProvider,
)
from atlas.tools.media_providers.registry import get_provider

logger = logging.getLogger(__name__)

_EXPLICIT_MARKERS = ("explicit", "_explicit_override")

# Params kept regardless of the family: they are the request's identity, not a
# capability-gated extra.
_CORE_PARAMS = frozenset({
    "model", "prompt", "text", "input", "request_id", "operation",
})

_COMMON_PARAMS: dict[str, str] = {
    "negative_prompt": "supports_negative_prompt",
    "negative": "supports_negative_prompt",
    "seed": "supports_seed",
    "duration": "supports_duration",
    "duration_seconds": "supports_duration",
    "aspect_ratio": "supports_aspect_ratio",
    "audio": "supports_audio",
    "generate_audio": "supports_audio",
    "size": "supports_size",
    "resolution": "supports_resolution",
    "n": "supports_n",
    "quality": "supports_quality",
    "style": "supports_style",
}
_IMAGE_PARAMS: dict[str, str] = {
    "image": "supports_edit",
    "image_url": "supports_edit",
    "image_path": "supports_edit",
    "image_data_url": "supports_edit",
}
_VIDEO_PARAMS: dict[str, str] = {
    "image": "supports_i2v",
    "image_url": "supports_i2v",
    "start_image_url": "supports_i2v",
    "video": "supports_edit",
    "video_url": "supports_edit",
    "video_path": "supports_edit",
}


def _param_capability(provider: MediaGenProvider, key: str) -> Optional[str]:
    if key in _CORE_PARAMS:
        return None
    family_map = _IMAGE_PARAMS if provider.family == FAMILY_IMAGE else _VIDEO_PARAMS
    return family_map.get(key) or _COMMON_PARAMS.get(key)


@dataclass(frozen=True)
class PruneResult:
    """Outcome of one capability prune (dropped keys are auditable)."""

    provider_id: str
    family: str
    params: dict[str, Any]
    dropped: tuple[str, ...] = ()
    overrides: tuple[str, ...] = ()
    explicit: bool = False

    def __getitem__(self, key: str) -> Any:
        return self.params[key]


def _coerce_provider(provider: str | MediaGenProvider) -> MediaGenProvider:
    if isinstance(provider, MediaGenProvider):
        return provider
    resolved = get_provider(str(provider))
    if resolved is None:
        raise KeyError(f"unknown media provider: {provider!r}")
    return resolved


def _explicit_override_keys(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value} if value else set()
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item) for item in value if str(item or "").strip()}
    return set()


def prune_params(provider: str | MediaGenProvider, params: Mapping[str, Any], *,
                 explicit_keys: Optional[Iterable[str]] = None) -> PruneResult:
    """Drop parameters the provider family does not support.

    ``explicit=True`` / ``_explicit_override=True`` keeps every key (an explicit
    operator override is never silently degraded) and records it; a list value
    exempts only the named keys. Everything kept despite a missing capability is
    reported in ``overrides`` for logging/tests.
    """
    descriptor = _coerce_provider(provider)
    source = dict(params)
    explicit_all = False
    override_keys: set[str] = set()
    for marker in _EXPLICIT_MARKERS:
        value = source.pop(marker, None)
        if value is True:
            explicit_all = True
        elif value not in (None, False):
            override_keys |= _explicit_override_keys(value)
    override_keys |= _explicit_override_keys(explicit_keys)

    kept: dict[str, Any] = {}
    dropped: list[str] = []
    overrides: list[str] = []
    for key, value in source.items():
        capability = _param_capability(descriptor, key)
        if capability is None or descriptor.supports(capability):
            kept[key] = value
        elif explicit_all or key in override_keys:
            kept[key] = value
            overrides.append(key)
        else:
            dropped.append(key)
    if dropped:
        logger.info(
            "media provider %s (%s) pruned unsupported params: %s",
            descriptor.provider_id, descriptor.family, ", ".join(sorted(dropped)))
    if overrides:
        logger.info(
            "media provider %s (%s) kept explicit unsupported params: %s",
            descriptor.provider_id, descriptor.family, ", ".join(sorted(overrides)))
    return PruneResult(
        provider_id=descriptor.provider_id,
        family=descriptor.family,
        params=kept,
        dropped=tuple(dropped),
        overrides=tuple(overrides),
        explicit=explicit_all,
    )


def _usage_hook(usage_meter: Any):
    if usage_meter is None:
        return None
    hook = getattr(usage_meter, "record_usage", None)
    if callable(hook):
        return hook
    return usage_meter if callable(usage_meter) else None


def record_provider_usage(usage_meter: Any, *, provider: str | MediaGenProvider,
                          operation: str, model: str, usage: Mapping[str, Any],
                          ) -> bool:
    """Hand token-billed usage to the duck-typed meter; never blocks the request.

    Only token-billed providers are recorded. A missing hook or a failing hook
    returns False (and logs) instead of failing the media operation.
    """
    try:
        descriptor = _coerce_provider(provider)
    except KeyError:
        return False
    if descriptor.billing != BILLING_TOKEN or not isinstance(usage, Mapping) or not usage:
        return False
    hook = _usage_hook(usage_meter)
    if hook is None:
        return False
    payload = {
        "provider": descriptor.provider_id,
        "family": descriptor.family,
        "operation": str(operation),
        "model": str(model or ""),
        "usage": dict(usage),
        "billing": descriptor.billing,
    }
    try:
        hook(payload)
        return True
    except Exception as exc:  # noqa: BLE001 - metering must never fail the tool
        logger.warning("media usage meter failed for %s: %s", descriptor.provider_id, exc)
        return False


__all__ = ["PruneResult", "prune_params", "record_provider_usage"]