"""Provider registry and the Atlas media capability matrix.

The default gateway provider ids are the exact strings the existing media tools
already report (``atlas_model_gateway`` / ``openai`` / ``xai``), so adding the
matrix does not change any default route. Additional descriptors (fal,
openrouter, deepinfra, xai) describe the capabilities of those families.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Optional

from atlas.tools.media_providers.base import (
    BILLING_REQUEST,
    BILLING_TOKEN,
    FAMILY_IMAGE,
    FAMILY_VIDEO,
    MediaGenProvider,
)

DEFAULT_IMAGE_PROVIDER = "atlas_model_gateway"
OPENAI_IMAGE_PROVIDER = "openai"
DEFAULT_VIDEO_PROVIDER = "xai"

_IMAGE_EDIT_CAPS = frozenset({
    "supports_edit", "supports_size", "supports_n", "supports_quality",
})
_IMAGE_SEED_CAPS = frozenset({"supports_size", "supports_n", "supports_seed"})
_XAI_VIDEO_CAPS = frozenset({
    "supports_edit", "supports_duration", "supports_resolution", "supports_i2v",
})
_FAL_VIDEO_CAPS = frozenset({
    "supports_edit", "supports_duration", "supports_resolution", "supports_aspect_ratio",
    "supports_i2v", "supports_seed", "supports_audio", "supports_negative_prompt",
})


class MediaProviderRegistry:
    """Provider descriptors keyed by id; lookups never raise for unknown ids."""

    def __init__(self, providers: Iterable[MediaGenProvider] = ()) -> None:
        self._providers: dict[str, MediaGenProvider] = {}
        for provider in providers:
            self.register(provider)

    def register(self, provider: MediaGenProvider, *, override: bool = False) -> None:
        if not isinstance(provider, MediaGenProvider):
            raise TypeError("provider must be a MediaGenProvider")
        existing = self._providers.get(provider.provider_id)
        if existing is not None and existing != provider and not override:
            raise ValueError(f"media provider already registered: {provider.provider_id}")
        self._providers[provider.provider_id] = provider

    def get(self, provider_id: str) -> Optional[MediaGenProvider]:
        return self._providers.get(str(provider_id or ""))

    def require(self, provider_id: str) -> MediaGenProvider:
        provider = self.get(provider_id)
        if provider is None:
            raise KeyError(f"unknown media provider: {provider_id!r}")
        return provider

    def for_family(self, family: str) -> list[MediaGenProvider]:
        return [provider for provider in self._providers.values() if provider.family == family]

    def all(self) -> list[MediaGenProvider]:
        return list(self._providers.values())

    def capability_matrix(self) -> dict[str, dict[str, dict[str, bool]]]:
        """``{family: {provider_id: {capability: bool}}}`` for every registered provider."""
        matrix: dict[str, dict[str, dict[str, bool]]] = {FAMILY_IMAGE: {}, FAMILY_VIDEO: {}}
        for provider in self._providers.values():
            matrix.setdefault(provider.family, {})[provider.provider_id] = provider.capability_matrix()
        return matrix


registry = MediaProviderRegistry([
    MediaGenProvider(
        provider_id=DEFAULT_IMAGE_PROVIDER,
        label="Atlas model gateway (OpenAI-compatible images)",
        family=FAMILY_IMAGE,
        capabilities=_IMAGE_EDIT_CAPS,
        default_model="gpt-image-2.5-sunburst",
        billing=BILLING_TOKEN,
    ),
    MediaGenProvider(
        provider_id=OPENAI_IMAGE_PROVIDER,
        label="OpenAI Images",
        family=FAMILY_IMAGE,
        capabilities=_IMAGE_EDIT_CAPS,
        default_model="gpt-image-2.5-sunburst",
        api_base="https://api.openai.com/v1",
        billing=BILLING_TOKEN,
    ),
    MediaGenProvider(
        provider_id="openrouter",
        label="OpenRouter image models",
        family=FAMILY_IMAGE,
        capabilities=frozenset({"supports_size", "supports_n", "supports_seed", "supports_quality"}),
        billing=BILLING_TOKEN,
    ),
    MediaGenProvider(
        provider_id="deepinfra",
        label="DeepInfra image models",
        family=FAMILY_IMAGE,
        capabilities=_IMAGE_SEED_CAPS,
        billing=BILLING_TOKEN,
    ),
    MediaGenProvider(
        provider_id=DEFAULT_VIDEO_PROVIDER,
        label="xAI video (grok-imagine)",
        family=FAMILY_VIDEO,
        capabilities=_XAI_VIDEO_CAPS,
        default_model="grok-imagine-video-1.5",
        api_base="https://api.x.ai",
        billing=BILLING_REQUEST,
    ),
    MediaGenProvider(
        provider_id="fal",
        label="fal.ai video families",
        family=FAMILY_VIDEO,
        capabilities=_FAL_VIDEO_CAPS,
        billing=BILLING_REQUEST,
    ),
])


def get_provider(provider_id: str) -> Optional[MediaGenProvider]:
    return registry.get(provider_id)


def capability_matrix(media_registry: Optional[MediaProviderRegistry] = None,
                      ) -> dict[str, dict[str, dict[str, bool]]]:
    """Family → provider → capability map (all registered descriptors)."""
    return (media_registry or registry).capability_matrix()


def resolve_provider(family: str, *, explicit: Optional[str] = None, model: str = "",
                     default: Optional[str] = None) -> MediaGenProvider:
    """Provider descriptor for a request: explicit id → model prefix → family default."""
    if explicit:
        provider = registry.get(explicit)
        if provider is not None and provider.family == family:
            return provider
    lowered = (model or "").strip().lower()
    for prefix, provider_id in (
        ("openrouter/", "openrouter"),
        ("deepinfra/", "deepinfra"),
        ("fal-ai/", "fal"),
        ("fal/", "fal"),
        ("xai/", DEFAULT_VIDEO_PROVIDER),
        ("grok-imagine", DEFAULT_VIDEO_PROVIDER),
    ):
        if lowered.startswith(prefix):
            provider = registry.get(provider_id)
            if provider is not None and provider.family == family:
                return provider
    fallback = default or (DEFAULT_IMAGE_PROVIDER if family == FAMILY_IMAGE else DEFAULT_VIDEO_PROVIDER)
    provider = registry.get(fallback)
    if provider is None:
        raise KeyError(f"default media provider is not registered: {fallback!r}")
    return provider


__all__ = [
    "DEFAULT_IMAGE_PROVIDER",
    "DEFAULT_VIDEO_PROVIDER",
    "MediaProviderRegistry",
    "OPENAI_IMAGE_PROVIDER",
    "capability_matrix",
    "get_provider",
    "registry",
    "resolve_provider",
]