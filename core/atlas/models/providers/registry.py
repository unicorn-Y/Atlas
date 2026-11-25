"""Provider-profile registry (cheap import; zero network I/O).

The registry owns id/alias resolution and the catalog-id bridge the router and
``atlas.models.catalog`` consume. Profiles register themselves at import time
from :mod:`atlas.models.providers.profiles_data`; this module deliberately does
NOT import :mod:`atlas.models.catalog` (no cycle: catalog may import US later).
"""

from __future__ import annotations

import threading
from typing import Iterable, Iterator

from atlas.models.providers.profile import ProviderProfile

_LOCK = threading.RLock()
_PROFILES: dict[str, ProviderProfile] = {}
_ALIASES: dict[str, str] = {}

#: Catalog ids (``atlas.models.catalog.PROVIDERS[].id``) whose behaviour is not
#: a profile of its own: no readable model list / generic OpenAI-compatible
#: fallback. Explicit table so the bridge never guesses.
CATALOG_PROFILE_IDS: dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "google": "gemini",
    "deepseek": "deepseek",
    "qwen": "alibaba",
    "kimi": "kimi-coding",
    "zai": "zai",
    "minimax": "minimax",
    "stepfun": "stepfun",
    "xiaomi": "xiaomi",
    "openrouter": "openrouter",
    "ollama": "custom",
    "lmstudio": "lmstudio",
    "custom": "custom",
    # siliconflow / volcengine-ark: no provider profile in the reference
    # library — the generic custom/OpenAI-compatible path applies.
}


def register_profile(profile: ProviderProfile, *, replace: bool = False) -> ProviderProfile:
    """Register *profile* by id and every alias (case-insensitive).

    Raises ``ValueError`` on an id/alias collision unless ``replace=True``
    (a collision means two families would answer to the same name — that is a
    data bug, not a user error).
    """
    if not isinstance(profile, ProviderProfile):
        raise TypeError("register_profile expects a ProviderProfile")
    with _LOCK:
        names = profile.names
        for name in names:
            if not replace and (name in _PROFILES or name in _ALIASES):
                owner = _PROFILES.get(name)
                raise ValueError(f"provider name {name!r} is already registered (by {owner.id!r})")
        _PROFILES[profile.id] = profile
        for alias in profile.aliases:
            _ALIASES[alias] = profile.id
        _ALIASES.pop(profile.id, None)
    return profile


def get_profile(name_or_alias: str | None) -> ProviderProfile | None:
    """Profile for a provider id/alias (case-insensitive), else ``None``."""
    candidate = str(name_or_alias or "").strip().lower()
    if not candidate:
        return None
    with _LOCK:
        profile = _PROFILES.get(candidate)
        if profile is not None:
            return profile
        canonical = _ALIASES.get(candidate)
        return _PROFILES.get(canonical) if canonical else None


def resolve_alias(name: str | None) -> str | None:
    """Canonical profile id for an accepted spelling, else ``None``."""
    profile = get_profile(name)
    return profile.id if profile is not None else None


def all_profiles() -> tuple[ProviderProfile, ...]:
    """Every registered profile, in registration order."""
    with _LOCK:
        return tuple(_PROFILES.values())


def profile_ids() -> tuple[str, ...]:
    return tuple(profile.id for profile in all_profiles())


def profile_for_catalog_id(pid: str | None) -> ProviderProfile | None:
    """Profile a catalog id routes to (``None`` = generic fallback path).

    Accepts a catalog id, a provider family id, or an alias. Never imports
    ``atlas.models.catalog`` — the mapping is declared here so the dependency
    direction stays providers ← catalog.
    """
    candidate = str(pid or "").strip().lower()
    if not candidate:
        return None
    profile = get_profile(CATALOG_PROFILE_IDS.get(candidate, candidate))
    return profile


def clear_registry() -> None:
    """Drop every registration (tests only; profiles_data re-registers on import)."""
    with _LOCK:
        _PROFILES.clear()
        _ALIASES.clear()


def register_many(profiles: Iterable[ProviderProfile]) -> None:
    for profile in profiles:
        register_profile(profile)


__all__ = [
    "CATALOG_PROFILE_IDS",
    "all_profiles",
    "clear_registry",
    "get_profile",
    "profile_for_catalog_id",
    "profile_ids",
    "register_many",
    "register_profile",
    "resolve_alias",
]