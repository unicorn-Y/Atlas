"""Model-route-aware search-provider preference (DSH rc.5 parity).

The official rc.5 web seam selects a search provider by the provider route of the
model request that called the tool: DeepSeek server-side Messages search on the
official and account routes, the independent DeepSeek Search API on every other
route and outside a model request. Atlas keeps its ordered provider chain, so this
module only decides which provider leads the chain; the chain still fails over.

Classification is deliberately narrow. Only the canonical catalog provider ids
``deepseek`` and ``deepseek-account`` qualify, and only when the effective route
base URL is the official ``https://api.deepseek.com`` host. A model whose *name*
mentions DeepSeek, a relay/gateway that happens to forward DeepSeek models, or a
custom provider alias such as ``deepseek-official`` pointed at an official-looking
path is classified as "other": it must never receive the server-side-search
preference that belongs to an official DeepSeek account.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from urllib.parse import urlsplit

#: Provider ids. These are also the ids registered in ``atlas.websearch.providers``.
DEEPSEEK_OFFICIAL = "deepseek-official"
DEEPSEEK_SEARCH_API = "deepseek-search-api"

#: Model provider routes that the official harness treats as DeepSeek.
DEEPSEEK_MODEL_ROUTES: frozenset[str] = frozenset({"deepseek-official", "deepseek-account"})

#: Canonical Atlas catalog provider ids that map onto those routes.
_ATLAS_DEEPSEEK_PROVIDERS: frozenset[str] = frozenset({"deepseek", "deepseek-account"})

_OFFICIAL_DEEPSEEK_HOST = "api.deepseek.com"


def _official_deepseek_host(base_url: str) -> bool:
    """True only for an ``https`` URL whose exact host is ``api.deepseek.com``."""
    try:
        parsed = urlsplit(str(base_url or "").strip())
    except ValueError:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() == _OFFICIAL_DEEPSEEK_HOST


def route_kind(llm_route: Mapping[str, object] | None) -> str:
    """Classify the route of the model request that called the search.

    Args:
        llm_route: descriptor with the effective ``provider`` and ``base_url`` of
            the model request, as recorded when the request was routed.

    Returns:
        ``"deepseek-official"`` for the official DeepSeek API-key route,
        ``"deepseek-account"`` for an official account route, else ``"other"``
        (including unknown or absent routes).
    """
    if not isinstance(llm_route, Mapping):
        return "other"
    provider = str(llm_route.get("provider") or "").strip().lower()
    if provider not in _ATLAS_DEEPSEEK_PROVIDERS:
        return "other"
    if not _official_deepseek_host(str(llm_route.get("base_url") or "")):
        return "other"
    return "deepseek-official" if provider == "deepseek" else "deepseek-account"


def preferred_search_provider(kind: str) -> str:
    """Search provider preferred for one route while no provider is configured."""
    return DEEPSEEK_OFFICIAL if kind in DEEPSEEK_MODEL_ROUTES else DEEPSEEK_SEARCH_API


def auto_search_order(available: Sequence[str], preferred: str) -> list[str]:
    """Put the route's preferred provider first, then its DeepSeek sibling, then the chain.

    The DeepSeek sibling stays available as the rc.5 "one usable provider" fallback
    when the route's preferred provider is not usable, and as Atlas's normal
    next hop if it fails. Every other configured provider keeps its order.

    Args:
        available: usable provider ids in the user's configured order.
        preferred: id the route prefers; it may be absent from ``available``.

    Returns:
        The ordered provider ids, without duplicates.
    """
    deepseek_pair = (DEEPSEEK_OFFICIAL, DEEPSEEK_SEARCH_API)
    ordered: list[str] = []
    if preferred in available:
        ordered.append(preferred)
    for name in deepseek_pair:
        if name != preferred and name in available:
            ordered.append(name)
    ordered.extend(name for name in available if name not in ordered)
    return ordered


def describe_route(llm_route: Mapping[str, object] | None) -> dict[str, str]:
    """Secret-free route descriptor for logs and tool payloads."""
    kind = route_kind(llm_route)
    route = llm_route if isinstance(llm_route, Mapping) else {}
    return {
        "model_route": kind,
        "model_route_provider": str(route.get("provider") or ""),
        "preferred_search_provider": preferred_search_provider(kind),
    }


__all__ = [
    "DEEPSEEK_MODEL_ROUTES",
    "DEEPSEEK_OFFICIAL",
    "DEEPSEEK_SEARCH_API",
    "auto_search_order",
    "describe_route",
    "preferred_search_provider",
    "route_kind",
]
