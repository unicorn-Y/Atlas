"""``[web]`` settings in ``config/atlas.toml`` plus provider credentials.

Replaces Hermes ``web.backend`` / ``web.search_backend`` / ``web.provider_tier`` (config.yaml)
and ``get_provider_env`` (~/.hermes/.env). Example::

    [web]
    search_order = ["bocha", "exa", "brave", "parallel", "tavily", "keyless", "ddgs"]
    search_order_zh = ["bocha", "keyless", "ddgs"]   # used when the query is mostly Chinese
    extract_order = ["local", "exa", "parallel", "tavily", "keyless"]
    keyless = true             # anonymous free tiers (Exa / Parallel / Keenable / Tavily)
    cache_ttl_minutes = 20
    extract_char_limit = 15000

    [web.keys]
    bocha = "sk-..."           # or env BOCHA_API_KEY
    exa = ""                   # EXA_API_KEY
    parallel = ""              # PARALLEL_API_KEY

    # Search provider selection (DSH rc.5 parity). Empty = automatic: the provider the
    # route of the model request that called web_search prefers leads the chain
    # (DeepSeek server-side search on official/account routes, the DeepSeek Search API
    # elsewhere). Setting an id pins that provider and fails clearly when it is
    # unavailable instead of silently searching through another service.
    search_provider = ""                         # deepseek-official | deepseek-search-api | ...
    deepseek_base_url = ""                       # server-side search base (default: official)
    deepseek_search_base_url = ""                # Search API base (default: official /v1/tools)
    deepseek_model = "deepseek-v4-flash"
    deepseek_max_uses = 5
    deepseek_search_count = 10

Every key may also come from its environment variable; the TOML value wins when both are set.
The Web search settings page stores the same fields in ``data/user-settings.json`` and those
values win over ``atlas.toml`` (like every other settings-UI preference).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

# provider name -> environment variable holding its credential (or instance URL for searxng).
KEY_ENV = {
    "bocha": "BOCHA_API_KEY",
    "exa": "EXA_API_KEY",
    "parallel": "PARALLEL_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "brave": "BRAVE_SEARCH_API_KEY",
    "keenable": "KEENABLE_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "searxng": "SEARXNG_URL",
    # DeepSeek search providers share the DeepSeek API key. The model settings keyring is
    # consulted as a fallback (see providers/deepseek.py), so users who already store a
    # DeepSeek model key do not have to duplicate it here.
    "deepseek": "DEEPSEEK_API_KEY",
    "deepseek-official": "DEEPSEEK_API_KEY",
    "deepseek-search-api": "DEEPSEEK_API_KEY",
}

# English / other queries: keyed western engines first (a key means the user registered it),
# then the anonymous ring (Exa / Parallel quality, rate-limited), then Bocha — its index is
# Chinese-first and answers English queries with Chinese reposts — and the scraping fallback
# last. Providers without a key are skipped, so a fresh install degrades to keyless -> ddgs.
DEFAULT_SEARCH_ORDER = ("exa", "brave", "parallel", "perplexity", "tavily", "keenable", "searxng",
                        "keyless", "bocha", "ddgs")
# Chinese queries: Bocha has a native Chinese index; the western engines index Chinese sites
# (zhihu, weixin, bilibili, csdn) poorly, so they only back it up.
DEFAULT_SEARCH_ORDER_ZH = ("bocha", "keyless", "exa", "brave", "parallel", "tavily", "searxng", "ddgs")
DEFAULT_EXTRACT_ORDER = ("local", "exa", "parallel", "tavily", "keenable", "keyless")


@dataclass
class WebSettings:
    search_order: tuple[str, ...] = DEFAULT_SEARCH_ORDER
    search_order_zh: tuple[str, ...] = DEFAULT_SEARCH_ORDER_ZH
    extract_order: tuple[str, ...] = DEFAULT_EXTRACT_ORDER
    keyless: bool = True
    cache_enabled: bool = True
    cache_ttl_minutes: float = 20.0
    extract_char_limit: int = 15000
    parallel_mode: str = "fast"
    keys: dict[str, str] = field(default_factory=dict)
    # Explicit search provider id. Empty = automatic (the route of the model request
    # that called web_search decides which provider leads the chain).
    search_provider: str = ""
    # DeepSeek search providers. Both share the DeepSeek API key.
    deepseek_base_url: str = ""
    deepseek_search_base_url: str = ""
    deepseek_model: str = "deepseek-v4-flash"
    deepseek_max_uses: int = 5
    deepseek_search_count: int = 10

    def key(self, provider: str) -> str:
        value = (self.keys.get(provider) or "").strip()
        if value:
            return value
        env = KEY_ENV.get(provider)
        return (os.environ.get(env, "") if env else "").strip()


def _order(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        names = tuple(str(item).strip().lower() for item in value if str(item).strip())
        if names:
            return names
    return default


def _url(value: Any) -> str:
    return str(value or "").strip().rstrip("/")


# Keys the settings UI may store in ``user-settings.json`` under ``web``. Only this
# allow-list is overlaid; secrets stay in ``[web.keys]``/the keyring.
_UI_WEB_FIELDS = frozenset({
    "search_provider", "deepseek_base_url", "deepseek_search_base_url",
    "deepseek_model", "deepseek_max_uses", "deepseek_search_count",
})


def _ui_web_overrides() -> dict[str, Any]:
    """Read the Web search settings page's values (they win over atlas.toml)."""
    try:
        from atlas.config import load_user_settings

        web = (load_user_settings() or {}).get("web")
    except (ImportError, OSError, ValueError):
        return {}
    if not isinstance(web, dict):
        return {}
    return {key: value for key, value in web.items() if key in _UI_WEB_FIELDS}


def load_settings(raw: dict[str, Any] | None = None) -> WebSettings:
    """Read ``[web]`` from the given dict, else from the live Atlas config singleton.

    Live reads overlay the settings page's values from ``user-settings.json`` so a
    choice made in the UI applies to the next search without a restart. Passing
    ``raw`` explicitly keeps the read pure for tests and fixtures.
    """
    explicit = raw is not None
    if raw is None:
        try:
            from atlas.config import get_config

            raw = get_config().raw
        except (ImportError, OSError, ValueError):
            raw = {}
    web = raw.get("web") if isinstance(raw, dict) else None
    web = dict(web) if isinstance(web, dict) else {}
    if not explicit:
        web.update(_ui_web_overrides())
    keys_raw = web.get("keys") if isinstance(web.get("keys"), dict) else {}
    keys = {str(k).strip().lower(): str(v) for k, v in keys_raw.items() if isinstance(v, str)}

    def _float(name: str, default: float) -> float:
        try:
            return float(web.get(name, default))
        except (TypeError, ValueError):
            return default

    def _int(name: str, default: int) -> int:
        try:
            return int(web.get(name, default))
        except (TypeError, ValueError):
            return default

    mode = str(web.get("parallel_mode") or "fast").strip().lower()
    return WebSettings(
        search_order=_order(web.get("search_order"), DEFAULT_SEARCH_ORDER),
        search_order_zh=_order(web.get("search_order_zh"), DEFAULT_SEARCH_ORDER_ZH),
        extract_order=_order(web.get("extract_order"), DEFAULT_EXTRACT_ORDER),
        keyless=bool(web.get("keyless", True)),
        cache_enabled=bool(web.get("cache_enabled", True)),
        cache_ttl_minutes=max(1.0, min(_float("cache_ttl_minutes", 20.0), 1440.0)),
        extract_char_limit=max(2000, min(_int("extract_char_limit", 15000), 500_000)),
        parallel_mode=mode if mode in {"turbo", "fast", "basic", "advanced"} else "fast",
        keys=keys,
        search_provider=str(web.get("search_provider") or "").strip().lower(),
        deepseek_base_url=_url(web.get("deepseek_base_url")),
        deepseek_search_base_url=_url(web.get("deepseek_search_base_url")),
        deepseek_model=str(web.get("deepseek_model") or "deepseek-v4-flash").strip(),
        deepseek_max_uses=max(1, min(_int("deepseek_max_uses", 5), 20)),
        deepseek_search_count=max(1, min(_int("deepseek_search_count", 10), 50)),
    )
