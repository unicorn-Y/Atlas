"""Atlas-native provider profiles.

Cheap import (data classes + tables only, no HTTP, no client construction):

* :class:`ProviderProfile` — declarative behaviour contract.
* :func:`get_profile` / :func:`all_profiles` / :func:`profile_for_catalog_id`.
* Anthropic-style cursor pagination helpers (:func:`iter_model_pages`).
* Reasoning carrier policy + session rejection memory.

The router (integration commit) consumes these instead of provider branches;
``atlas.models.catalog`` may import :func:`profile_for_catalog_id` without
creating a cycle (this package never imports the catalog).
"""

from atlas.models.providers.pagination import (
    ANTHROPIC_DEFAULT_PAGE_SIZE,
    ANTHROPIC_MAX_PAGES,
    anthropic_models_url,
    collect_model_ids,
    iter_model_pages,
    model_ids_from_page,
    next_cursor,
    paginate_offset_items,
)
from atlas.models.providers.profile import (
    API_KEY_AUTH_TYPES,
    API_MODES,
    AUTH_TYPES,
    PAGINATION_STYLES,
    ProviderProfile,
    crop_lmstudio_effort,
    host_from_base_url,
    is_local_base_url,
    is_ollama_endpoint,
    looks_like_credential_file_path,
)
from atlas.models.providers.reasoning_carriers import (
    REASONING_CARRIER_ROUTES,
    REASONING_ECHO_RULES,
    RejectedCarrierMemory,
    ReasoningReplayRoute,
    apply_reasoning_content_policy,
    needs_reasoning_echo,
    reasoning_echo_family,
    reasoning_replay_route,
    rejected_reasoning_fields,
    route_reasoning_carriers,
)
from atlas.models.providers.registry import (
    CATALOG_PROFILE_IDS,
    all_profiles,
    get_profile,
    profile_for_catalog_id,
    profile_ids,
    register_profile,
    resolve_alias,
)

# Populate the registry (import-time data construction only — zero network).
from atlas.models.providers import profiles_data as _profiles_data  # noqa: E402,F401

__all__ = [
    "ANTHROPIC_DEFAULT_PAGE_SIZE",
    "ANTHROPIC_MAX_PAGES",
    "API_KEY_AUTH_TYPES",
    "API_MODES",
    "AUTH_TYPES",
    "CATALOG_PROFILE_IDS",
    "PAGINATION_STYLES",
    "ProviderProfile",
    "REASONING_CARRIER_ROUTES",
    "REASONING_ECHO_RULES",
    "RejectedCarrierMemory",
    "ReasoningReplayRoute",
    "all_profiles",
    "anthropic_models_url",
    "apply_reasoning_content_policy",
    "collect_model_ids",
    "crop_lmstudio_effort",
    "get_profile",
    "host_from_base_url",
    "is_local_base_url",
    "is_ollama_endpoint",
    "iter_model_pages",
    "looks_like_credential_file_path",
    "model_ids_from_page",
    "needs_reasoning_echo",
    "next_cursor",
    "paginate_offset_items",
    "profile_for_catalog_id",
    "profile_ids",
    "reasoning_echo_family",
    "reasoning_replay_route",
    "register_profile",
    "rejected_reasoning_fields",
    "resolve_alias",
    "route_reasoning_carriers",
]