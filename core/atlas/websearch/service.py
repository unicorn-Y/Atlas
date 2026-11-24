# Ported from NousResearch/hermes-agent@c9e076b41f2163445b506b1cb79862d0dab0eecd: tools/web_tools.py (MIT)
"""Atlas web search service: ordered provider chain with per-call failover, caching, routing.

Translated from the dispatch half of Hermes ``tools/web_tools.py`` and
``tools/web_tools_rescue.py`` (NousResearch/hermes-agent@c9e076b), reshaped for Atlas:

* Hermes resolves ONE backend and, on failure, does a one-shot keyless rescue. Atlas walks the
  whole configured chain: every available provider is tried in order until one returns results,
  so a dead key, an exhausted quota or a vendor outage costs one hop, not the answer.
* Chinese queries use ``[web] search_order_zh`` (Bocha first); see :mod:`.router`.
* Page reads start with the free local reader and fall back to vendor extractors per URL.
* Every answer says which provider served it and which ones failed on the way, so a bad
  result can be traced in the run log.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Mapping, Sequence
from typing import Any

from atlas.websearch import cache
from atlas.websearch.common import WebSearchCancelledError, clamp_limit, search_fail
from atlas.websearch.providers import get_provider
from atlas.websearch.router import is_chinese_query
from atlas.websearch.routing import (
    auto_search_order,
    describe_route,
    preferred_search_provider,
    route_kind,
)
from atlas.websearch.settings import WebSettings, load_settings

logger = logging.getLogger("atlas.websearch")


def _host(url: str) -> str:
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").casefold()
    return host[4:] if host.startswith("www.") else host


def _domain_matches(host: str, domains: Sequence[str]) -> bool:
    for entry in domains:
        pattern = str(entry or "").strip().casefold().removeprefix("*.").removeprefix("www.")
        if pattern and (host == pattern or host.endswith("." + pattern)):
            return True
    return False


def _filter_rows(rows: list[dict], allowed: list[str], blocked: list[str]) -> list[dict]:
    kept = []
    for row in rows:
        host = _host(str(row.get("url") or ""))
        if allowed and not _domain_matches(host, allowed):
            continue
        if blocked and _domain_matches(host, blocked):
            continue
        kept.append(row)
    return kept


def _dedupe(rows: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out = []
    for row in rows:
        key = str(row.get("url") or "").rstrip("/").split("#", 1)[0]
        if key and key not in seen:
            seen.add(key)
            out.append(row)
    for i, row in enumerate(out):
        row["position"] = i + 1
    return out


class WebSearchService:
    def __init__(self, settings: WebSettings | None = None) -> None:
        self._settings = settings

    @property
    def settings(self) -> WebSettings:
        # Re-read each call so editing [web] in atlas.toml (and reload_config) takes effect live.
        return self._settings or load_settings()

    def chain(self, kind: str, *, chinese: bool = False,
              llm_route: Mapping[str, object] | None = None) -> list[str]:
        """Usable provider ids for one capability.

        ``extract`` keeps the configured page-reader order. ``search`` honours an
        explicit ``search_provider`` or, in automatic mode, puts the provider the
        calling model route prefers in front (DSH rc.5 parity); the rest of the
        configured chain follows and still fails over.
        """
        s = self.settings
        if kind == "extract":
            order = s.extract_order
        else:
            explicit = (s.search_provider or "").strip().lower()
            if explicit:
                provider = get_provider(explicit)
                if provider is None or not provider.can_search or not provider.available(s):
                    return []
                return [provider.name]
            order = s.search_order_zh if chinese else s.search_order
        names: list[str] = []
        for name in order:
            provider = get_provider(name)
            if provider is None or provider.name in names:
                continue
            capable = provider.can_extract if kind == "extract" else provider.can_search
            if capable and provider.available(s):
                names.append(provider.name)
        if kind == "search":
            # The two DeepSeek providers are route-specific built-ins, not part of
            # the default order: add them while usable so automatic mode can put
            # the route's preferred one first even for a legacy search_order.
            for name in ("deepseek-official", "deepseek-search-api"):
                candidate = get_provider(name)
                if candidate is not None and candidate.can_search and candidate.available(s) \
                        and candidate.name not in names:
                    names.append(candidate.name)
            names = auto_search_order(names, preferred_search_provider(route_kind(llm_route)))
        return names

    def _search_plan(
        self, chinese: bool, llm_route: Mapping[str, object] | None,
    ) -> tuple[list[str], str]:
        """Resolve the search chain, or the actionable reason it cannot run."""
        s = self.settings
        explicit = (s.search_provider or "").strip().lower()
        if explicit:
            provider = get_provider(explicit)
            if provider is None or not provider.can_search:
                return [], (
                    f"web search provider {explicit!r} is not a known Atlas search provider; "
                    "在 Atlas 设置 → 网页搜索 重新选择，或清空该选择以按模型路由自动选择"
                )
            if not provider.available(s):
                reason = (provider.missing_key() if provider.needs_key else
                          f"{provider.display_name} 当前不可用（缺少密钥或 endpoint 无效）")
                return [], (
                    f"web search provider {provider.name!r} is selected in Atlas 设置 → 网页搜索 "
                    f"but is unavailable: {reason}. Atlas 不会改投其它搜索服务，以免把查询和密钥"
                    "发到未选择的 endpoint。"
                )
            return [provider.name], ""
        names = self.chain("search", chinese=chinese, llm_route=llm_route)
        if not names:
            return [], (
                "no web search provider is available — 在 Atlas 设置 → 网页搜索 选择提供方，"
                "或在 config/atlas.toml 设置 [web] search_order / [web.keys]"
                "（DeepSeek 可用 DEEPSEEK_API_KEY，模型设置里的 DeepSeek 密钥也会复用），"
                "或启用 [web] keyless = true"
            )
        return names, ""

    # --- search -----------------------------------------------------------------

    async def search(self, query: str, limit: int = 5, *, allowed_domains: Sequence[str] = (),
                     blocked_domains: Sequence[str] = (),
                     llm_route: Mapping[str, object] | None = None,
                     cancel_event: Any | None = None,
                     event_sink: Any | None = None) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            return search_fail("query is required")
        limit = clamp_limit(limit)
        allowed = [d for d in (str(x).strip() for x in allowed_domains or []) if d]
        blocked = [d for d in (str(x).strip() for x in blocked_domains or []) if d]
        chinese = is_chinese_query(query, allowed)
        names, reason = self._search_plan(chinese, llm_route)
        if not names:
            return search_fail(reason)
        if cancel_event is not None and cancel_event.is_set():
            return search_fail("web search cancelled by the caller")
        vendor_query = query
        if allowed and len(allowed) == 1:
            vendor_query = f"{query} site:{allowed[0]}"
        # Over-fetch when results will be filtered client-side.
        fetch = min(20, limit * 3) if (allowed or blocked) else limit

        s = self.settings
        # Selection identity is part of the key: the model route (official, account
        # or other) and the resolved provider chain an explicit choice yields. A
        # different route or selection must never be served a cached result from
        # another provider, which would silently defeat the selection.
        route_identity = describe_route(llm_route)
        key = cache.search_memo.key(
            (
                f"{'zh' if chinese else 'en'}|{route_identity['model_route']}"
                f"|{route_identity['model_route_provider']}"
            ),
            f"{vendor_query}|{','.join(blocked)}|{','.join(names)}",
            fetch,
        )
        if s.cache_enabled and (hit := cache.search_memo.lookup(key)) is not None:
            hit.setdefault("data", {})["cached"] = True
            return cache.slice_rows(hit, limit)
        async with cache.search_memo.lock(key):
            if s.cache_enabled and (hit := cache.search_memo.lookup(key)) is not None:
                hit.setdefault("data", {})["cached"] = True
                return cache.slice_rows(hit, limit)
            result = await self._walk_search(
                names, vendor_query, fetch, allowed, blocked, cancel_event, event_sink,
            )
            if s.cache_enabled and "cancelled by the caller" not in str(result.get("error") or ""):
                cache.search_memo.store(key, result, s.cache_ttl_minutes * 60)
        return cache.slice_rows(result, limit)

    async def _walk_search(self, names: list[str], query: str, limit: int,
                           allowed: list[str], blocked: list[str],
                           cancel_event: Any | None = None,
                           event_sink: Any | None = None) -> dict[str, Any]:
        s = self.settings
        failures: list[str] = []
        attempted: list[str] = []
        recorder = _durable_event_recorder(event_sink)
        for name in names:
            if cancel_event is not None and cancel_event.is_set():
                return search_fail("web search cancelled by the caller")
            provider = get_provider(name)
            attempted.append(name)
            started = time.monotonic()
            try:
                kwargs: dict[str, Any] = {}
                if cancel_event is not None and _accepts_keyword(provider, "cancel_event"):
                    kwargs["cancel_event"] = cancel_event
                if recorder is not None and _accepts_keyword(provider, "request_recorder"):
                    kwargs["request_recorder"] = recorder
                result = await provider.search(query, limit, s, **kwargs)
            except WebSearchCancelledError:
                return search_fail("web search cancelled by the caller")
            elapsed = time.monotonic() - started
            if result.get("success"):
                data = result.get("data") or {}
                rows = _dedupe(_filter_rows(list(data.get("web") or []), allowed, blocked))
                if rows:
                    served = str(data.get("served_by") or name)
                    logger.info(
                        "web_search ok via %s in %.1fs (%d results): %r",
                        served, elapsed, len(rows), query,
                    )
                    for row in rows:
                        row.setdefault("provider", served)
                    extra: dict[str, Any] = {"served_by": served, "attempts": len(attempted)}
                    if data.get("billing"):
                        extra["billing"] = str(data["billing"])
                    if failures:
                        extra["fallbacks"] = failures
                    return {"success": True, "data": {"web": rows, **extra}}
                failures.append(f"{name}: no results")
            else:
                # Keep the provider's actionable endpoint guidance intact: the model
                # sees this text, and a truncated Base URL field hint is useless.
                failures.append(f"{name}: {str(result.get('error') or 'failed')}")
            logger.info(
                "web_search %s failed in %.1fs (%s); trying next",
                name, elapsed, failures[-1][:160],
            )
        if len(failures) == 1:
            # An explicitly selected provider has no chain behind it; report its
            # own actionable failure instead of an "every provider" aggregate.
            return search_fail(failures[0])
        return search_fail("every web search provider failed — " + " | ".join(failures))

    # --- extract ----------------------------------------------------------------

    async def extract(self, urls: Sequence[str], *, char_limit: int | None = None) -> list[dict[str, Any]]:
        s = self.settings
        limit = max(200, min(int(char_limit or s.extract_char_limit), 500_000))
        urls = [str(u).strip() for u in urls if str(u).strip()]
        results: dict[str, dict[str, Any]] = {}
        policy_errors: dict[str, dict[str, Any]] = {}
        pending: list[str] = []
        for url in urls:
            if s.cache_enabled and (hit := cache.extract_cache_get(url, s.cache_ttl_minutes * 60)):
                results[url] = hit
            else:
                pending.append(url)
        failures: dict[str, list[str]] = {u: [] for u in pending}
        attempts: dict[str, list[str]] = {u: [] for u in pending}
        for name in self.chain("extract"):
            if not pending:
                break
            provider = get_provider(name)
            pages = await provider.extract(list(pending), s)
            by_url = {str(p.get("url") or ""): p for p in pages}
            still: list[str] = []
            for index, url in enumerate(pending):
                page = by_url.get(url) or (pages[index] if index < len(pages) and len(pages) == len(pending) else None)
                attempts[url].append(name)
                if page and not page.get("error") and (page.get("content") or "").strip():
                    meta = page.setdefault("metadata", {})
                    meta.setdefault("served_by", name)
                    meta.setdefault("url_final", str(page.get("url") or url))
                    # Unified provider metadata: which providers this URL walked and what
                    # each earlier one said, so a bad page is traceable in the tool payload.
                    meta["attempts"] = len(attempts[url])
                    if failures[url]:
                        # ``failures`` is the unified key; ``fallbacks`` stays for cached
                        # pages and callers written before the provider metadata was unified.
                        meta["failures"] = list(failures[url])
                        meta["fallbacks"] = list(failures[url])
                    results[url] = page
                    if s.cache_enabled:
                        cache.extract_cache_put(url, page)
                else:
                    if page and page.get("error_category") == "policy":
                        policy_errors[url] = page
                    else:
                        failures[url].append(f"{name}: {str((page or {}).get('error') or 'no content')[:200]}")
                        still.append(url)
            pending = still
        out = []
        for url in urls:
            if url in policy_errors:
                page = policy_errors[url]
                out.append({"url": url, "title": "", "content": "",
                            "error": str(page.get("error") or "web request rejected by policy"),
                            "error_category": "policy"})
                continue
            page = results.get(url)
            if page is None:
                reason = " | ".join(failures.get(url) or ["no web extract provider is available"])
                logger.info("web_fetch failed for %s: %s", url, reason[:300])
                out.append({"url": url, "title": "", "content": "", "error": f"could not read the page — {reason}"})
                continue
            text = cache.strip_base64_images(str(page.get("content") or ""))
            text, truncated = cache.truncate(text, url, limit)
            meta = dict(page.get("metadata") or {})
            logger.info("web_fetch ok via %s: %s (%d chars%s)", meta.get("served_by"), url, len(text),
                        ", truncated" if truncated else "")
            out.append({"url": str(page.get("url") or url), "title": str(page.get("title") or ""), "content": text,
                        "truncated": truncated or bool(meta.get("truncated")), "metadata": meta,
                        **({"status_code": meta["status_code"]} if isinstance(meta.get("status_code"), int) else {})})
        return out


def _accepts_cancel_event(provider: Any) -> bool:
    """Third-party providers written before this change have no ``cancel_event``."""
    return _accepts_keyword(provider, "cancel_event")


def _accepts_keyword(provider: Any, name: str) -> bool:
    """True when ``provider.search`` accepts ``name`` (or ``**kwargs``)."""
    try:
        parameters = inspect.signature(provider.search).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.name == name or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )


def _durable_event_recorder(event_sink: Any | None) -> Any | None:
    """Adapt a session-event sink to the provider's request recorder.

    The provider calls the recorder immediately before dispatch. The sink writes
    the event through ``append_session_event`` (async in production); a synchronous
    sink works too, which keeps the routing tests small.
    """
    if event_sink is None:
        return None

    async def record(payload: dict[str, Any]) -> None:
        outcome = event_sink("web/deepseek-search-llm-request", payload)
        if inspect.isawaitable(outcome):
            await outcome

    return record


_service: WebSearchService | None = None


def get_service() -> WebSearchService:
    global _service
    if _service is None:
        _service = WebSearchService()
    return _service
