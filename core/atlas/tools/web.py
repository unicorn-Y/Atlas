"""Web access tools for the normal Agent: ``web_search`` + ``web_fetch``.

Both delegate to :mod:`atlas.websearch`, which walks a configured provider chain (Bocha for
Chinese queries, Exa / Brave / Parallel / Tavily / … with keys, the anonymous free tiers, ddgs)
and reads pages locally first, falling back to vendor renderers. Failures come back as
structured errors instead of raising into the agent loop.

This module also exposes explicit ToolRegistry helpers
(:func:`web_tool_registrations`).  Nothing is registered at import time: the API
layer decides when (and in which toolset) the web tools exist.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from atlas.websearch import WebSearchService, get_service
from atlas.websearch.outbound import TOOL_ERROR_CATEGORIES

WEB_TOOLSET = "web"

#: Error categories a fetch failure may carry.  ``policy`` is retained as the
#: legacy name for a blocked request (existing tool consumers branch on it).
#: The taxonomy itself lives in :mod:`atlas.websearch.outbound` so the fetch
#: engine, the providers and this envelope cannot drift apart.
FETCH_ERROR_CATEGORIES = TOOL_ERROR_CATEGORIES


class WebPolicyError(RuntimeError):
    """A web request was denied by URL or redirect policy."""


def session_event_sink(home: Any, conversation_id: str) -> Any:
    """Build the durable session-event sink for web search requests.

    DSH rc.5 records ``web/deepseek-search-llm-request`` before dispatching a
    server-side DeepSeek search. Atlas keeps that log-only event in its
    append-only ``session_events`` table. Returns None when there is no session
    to attach the event to, so an ad-hoc search still runs.
    """
    session_id = str(conversation_id or "").strip()
    if not session_id:
        return None

    async def record(event_type: str, payload: dict[str, Any]) -> None:
        from atlas.engine.session_sync import append_session_event

        await asyncio.to_thread(
            append_session_event, home, session_id, event_type, payload,
        )

    return record


def _str_list(value: Any) -> list[str]:
    return [
        str(item).strip() for item in (value or [])
        if isinstance(item, str) and str(item).strip()
    ]


def _error_category(value: Any) -> str | None:
    category = str(value or "").strip().casefold()
    return category if category in FETCH_ERROR_CATEGORIES else None


def _int(value: Any, *, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class WebRuntime:
    """Agent-facing web tools over the shared :class:`WebSearchService`."""

    def __init__(self, service: WebSearchService | None = None) -> None:
        self._service = service

    @property
    def service(self) -> WebSearchService:
        return self._service or get_service()

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *,
                        llm_route: dict[str, Any] | None = None,
                        cancel_event: Any = None,
                        event_sink: Any = None) -> dict[str, Any]:
        from atlas.tools.web_extract import WebFetchError
        args = arguments or {}
        try:
            if name == "web_search":
                data = await self.web_search(
                    str(args.get("query", "")), int(args.get("max_results", 5) or 5),
                    allowed_domains=args.get("allowed_domains"),
                    blocked_domains=args.get("blocked_domains"),
                    mode=str(args.get("mode") or "balanced"),
                    llm_route=llm_route,
                    cancel_event=cancel_event,
                    event_sink=event_sink,
                )
            elif name == "web_fetch":
                data = await self.web_fetch(
                    str(args.get("url", "")), int(args.get("max_chars", 15000) or 15000),
                )
            else:
                return self._error(f"Unknown web tool: {name}")
        except WebPolicyError as exc:
            return self._error(f"{name} failed: {exc}", error_category="policy")
        except WebFetchError as exc:
            return self._error(f"{name} failed: {exc}", error_category=exc.category)
        except (ValueError, RuntimeError, OSError, TypeError) as exc:
            category = "validation" if isinstance(exc, (ValueError, TypeError)) else "upstream"
            return self._error(f"{name} failed: {exc}", error_category=category)
        return {
            "data": data,
            "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
            "is_error": False,
        }

    async def web_search(self, query: str, max_results: int = 5, *,
                         allowed_domains: Any = None,
                         blocked_domains: Any = None,
                         mode: str = "balanced",
                         llm_route: dict[str, Any] | None = None,
                         cancel_event: Any = None,
                         event_sink: Any = None) -> dict[str, Any]:
        if not query.strip():
            raise ValueError("query is required")
        allowed, blocked = _str_list(allowed_domains), _str_list(blocked_domains)
        search_mode = str(mode or "balanced").strip().casefold()
        if search_mode not in {"balanced", "strict", "long"}:
            search_mode = "balanced"
        # "long" asks for a wider sweep; "strict" keeps the list short and on-target.
        count = {
            "long": max(max_results, 10),
            "strict": min(max_results, 5),
        }.get(search_mode, max_results)
        result = await self.service.search(
            query, count, allowed_domains=allowed, blocked_domains=blocked,
            llm_route=llm_route, cancel_event=cancel_event, event_sink=event_sink,
        )
        if not result.get("success"):
            raise RuntimeError(str(result.get("error") or "web search failed"))
        data = result.get("data") or {}
        provider = str(data.get("served_by") or "")
        results: list[dict[str, Any]] = []
        for row in data.get("web") or []:
            normalized = _search_row(row, rank=len(results) + 1, provider=provider)
            if normalized is not None:
                results.append(normalized)
        payload: dict[str, Any] = {
            "query": query, "mode": search_mode,
            "allowed_domains": allowed, "blocked_domains": blocked,
            "provider": provider,
            "attempts": _int(data.get("attempts"), default=len(data.get("fallbacks") or []) + 1),
            "result_count": len(results[: max(1, count)]),
            "results": results[: max(1, count)],
        }
        if data.get("fallbacks"):
            payload["fallbacks"] = data["fallbacks"]
            # Unified metadata: which providers failed before this answer was served.
            payload["failures"] = list(data["fallbacks"])
        if data.get("cached"):
            payload["cached"] = True
        if data.get("billing"):
            # Server-side search is billed as model tokens even though the search
            # itself has no per-search charge; keep that visible to the model.
            payload["billing"] = data["billing"]
        return payload

    async def web_fetch(self, url: str, max_chars: int = 15000) -> dict[str, Any]:
        from atlas.tools.web_extract import (
            WebFetchError,
            classify_fetch_error_message,
            normalize_url,
        )

        try:
            target = normalize_url(url)
        except WebFetchError as exc:
            if exc.category == "blocked":
                raise WebPolicyError(str(exc)) from exc
            raise
        page = (await self.service.extract([target], char_limit=max_chars))[0]
        if page.get("error"):
            message = str(page["error"])
            category = _error_category(page.get("error_category"))
            if category == "policy":
                # Legacy provider category: preserved verbatim for existing consumers.
                raise WebPolicyError(message)
            if category is None:
                category = classify_fetch_error_message(message)
            if category == "blocked":
                raise WebPolicyError(message)
            raise WebFetchError(message, category=category)
        text = str(page.get("content") or "")
        meta = page.get("metadata") or {}
        payload: dict[str, Any] = {
            "url": page.get("url") or target,
            "url_final": str(meta.get("url_final") or page.get("url") or target),
            "title": page.get("title", ""), "text": text,
            "length": len(text),
            "truncated": bool(page.get("truncated") or meta.get("truncated")),
            "provider": meta.get("served_by", ""),
            # Unified provider metadata (task PACK-37): body type, raw byte count and the
            # number of providers this URL walked before it was served.
            "content_type": str(meta.get("content_type") or ""),
            "bytes": _int(meta.get("bytes")),
            "attempts": _int(meta.get("attempts"), default=1),
        }
        if meta.get("failures") or meta.get("fallbacks"):
            payload["failures"] = list(meta.get("failures") or meta.get("fallbacks") or [])
        if isinstance(page.get("status_code"), int):
            payload["status_code"] = page["status_code"]
        if isinstance(meta.get("kind"), str):
            payload["kind"] = meta["kind"]
        if isinstance(page.get("markdown"), str):
            payload["markdown"] = page["markdown"]
        if meta.get("fallbacks"):
            payload["fallbacks"] = meta["fallbacks"]
        category = _error_category(page.get("error_category"))
        if category:
            payload["error_category"] = category
        return payload

    @staticmethod
    def _error(message: str, *, error_category: str | None = None) -> dict[str, Any]:
        data = {"error": message}
        if error_category:
            data["error_category"] = error_category
        return {
            "data": data,
            "content": [{"type": "text", "text": message}],
            "is_error": True,
        }


def _search_row(row: Any, *, rank: int, provider: str) -> dict[str, Any] | None:
    """Normalise one provider row; ``None`` drops a row whose URL is unusable."""
    from atlas.tools.web_extract import WebFetchError, normalize_url

    if not isinstance(row, dict):
        return None
    reference = str(row.get("url") or "").strip()
    try:
        url = normalize_url(reference)
    except WebFetchError:
        return None
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").casefold()
    item: dict[str, Any] = {
        "rank": rank,
        "title": str(row.get("title") or "").strip(),
        "url": url,
        "domain": host,
        "description": str(row.get("description") or "").strip(),
    }
    for key in ("published", "site"):
        value = str(row.get(key) or "").strip()
        if value:
            item[key] = value
    row_provider = str(row.get("provider") or provider).strip()
    if row_provider:
        item["provider"] = row_provider
    return item


WEB_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the live web and return ranked results (title, url, snippet, "
                "publish date). Chinese queries are routed to a Chinese index automatically. "
                "Use web_fetch to read a result. For questions that need several searches "
                "and cross-checked sources (comparisons, prices, market or product state, "
                "'latest' anything), call deep_research once instead of many web_search calls."
            ),
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string",
                    "description": (
                        "Search query. Operators such as \"exact phrase\" or -term "
                        "work on most backends."
                    )},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 20},
                "allowed_domains": {"type": "array", "items": {"type": "string"},
                    "description": "Restrict results to these hosts and their subdomains."},
                "blocked_domains": {"type": "array", "items": {"type": "string"},
                    "description": "Drop results served by these hosts and their subdomains."},
                "mode": {"type": "string", "enum": ["balanced", "strict", "long"],
                    "description": (
                        "balanced (default), strict (few on-target results) or "
                        "long (wide sweep, 10+)."
                    )},
            }, "required": ["query"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": (
                "Read a web page (or PDF / video captions) and return its main text as "
                "markdown. Long pages return head + tail with a footer naming the saved "
                "full text for read_file."
            ),
            "parameters": {"type": "object", "properties": {
                "url": {"type": "string"},
                "max_chars": {"type": "integer", "minimum": 200, "maximum": 100000},
            }, "required": ["url"], "additionalProperties": False},
        },
    },
]


# --- ToolRegistry helpers -----------------------------------------------------


def web_tool_definitions() -> list[dict[str, Any]]:
    """The two web function schemas, without registering anything."""
    return [dict(tool["function"]) for tool in WEB_TOOLS]


def build_web_tool_handlers(
    runtime: WebRuntime | None = None,
) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]]:
    """``{tool_name: handler(args, **kwargs)}`` over one runtime.

    Handlers return the ToolRegistry multimodal envelope expected by
    ``registry.register(..., is_async=True)``: callers that already use
    ``WebRuntime.call_tool`` get the same payload plus ``_multimodal``.
    """
    active = runtime or WebRuntime()

    def make_handler(name: str) -> Callable[..., Awaitable[dict[str, Any]]]:
        async def handler(args: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
            result = await active.call_tool(name, args or {})
            return {**result, "_multimodal": True}
        return handler

    return {tool["function"]["name"]: make_handler(tool["function"]["name"])
            for tool in WEB_TOOLS}


def web_tool_registrations(
    runtime: WebRuntime | None = None,
) -> list[dict[str, Any]]:
    """Keyword dicts ready for ``atlas.engine.tools.registry.registry.register``."""
    handlers = build_web_tool_handlers(runtime)
    return [
        {
            "name": tool["function"]["name"],
            "toolset": WEB_TOOLSET,
            "schema": tool["function"],
            "handler": handlers[tool["function"]["name"]],
            "is_async": True,
            "description": tool["function"].get("description", ""),
        }
        for tool in WEB_TOOLS
    ]
