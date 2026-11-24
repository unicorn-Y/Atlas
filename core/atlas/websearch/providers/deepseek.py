"""DeepSeek search providers: server-side Messages search and the Search API.

Two providers mirror the official harness's rc.5 split:

``deepseek-official``
    One auxiliary Anthropic-compatible Messages request with the native
    ``web_search_20250305`` server tool. It has no per-search charge but consumes
    model tokens, and its endpoint is configured separately from the chat model.

``deepseek-search-api``
    One direct ``/v1/tools/search`` request. It is charged per search and does not
    start a model turn.

Both share the DeepSeek API key: ``[web.keys] deepseek`` or the provider id, the
``DEEPSEEK_API_KEY`` environment variable, or (fallback) the DeepSeek key already
stored for Atlas model routing. The key is never logged or returned.

The rc.5 response rules are kept: a server-side source's snippet is the item's
own ``snippet``, else the URL-keyed citation excerpt; a Search API summary falls
back to the result ``snippet``; duplicate URLs keep their first occurrence.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import sys
import threading
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from atlas.websearch.common import (
    VENDOR_ERRORS,
    WebSearchCancelledError,
    describe,
    post_json,
    search_fail,
    search_ok,
    wait_or_cancel,
)
from atlas.websearch.providers.base import WebProvider
from atlas.websearch.settings import WebSettings

DEEPSEEK_OFFICIAL = "deepseek-official"
DEEPSEEK_SEARCH_API = "deepseek-search-api"

DEEPSEEK_OFFICIAL_DEFAULT_BASE = "https://api.deepseek.com/anthropic/v1"
DEEPSEEK_SEARCH_API_DEFAULT_BASE = "https://api.deepseek.com/v1/tools"
DEEPSEEK_DEFAULT_MODEL = "deepseek-v4-flash"
DEEPSEEK_DEFAULT_MAX_USES = 5
DEEPSEEK_DEFAULT_MAX_TOKENS = 4096
DEEPSEEK_DEFAULT_SEARCH_COUNT = 10
DEEPSEEK_SEARCH_REQUESTS_PER_SECOND = 5

_USER_AGENT = "Atlas/1.0 (+web-search)"
_KEY_CACHE_TTL_SECONDS = 15.0

_KEY_CACHE: dict[str, tuple[float, str]] = {}
_KEY_CACHE_LOCK = threading.Lock()


def valid_base_url(base_url: str) -> bool:
    """Accept only an absolute http(s) URL with a host."""
    try:
        parsed = urlsplit(str(base_url or "").strip())
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname)


def _keyring_deepseek_key() -> str:
    """Read the DeepSeek API key Atlas already stores for model routing (best effort)."""
    module = sys.modules.get("atlas.server")
    manager = getattr(module, "model_mgr", None) if module is not None else None
    resolve = getattr(manager, "resolve_api_key", None) if manager is not None else None
    if not callable(resolve):
        return ""
    try:
        return str(resolve("deepseek") or "").strip()
    except Exception:  # noqa: BLE001 - a keyring failure must not break search availability
        return ""


def resolve_deepseek_key(settings: WebSettings, provider_name: str) -> str:
    """Resolve the shared DeepSeek search key without retaining it in settings."""
    key = settings.key("deepseek") or settings.key(provider_name)
    if key:
        return key
    now = time.monotonic()
    with _KEY_CACHE_LOCK:
        cached_at, cached = _KEY_CACHE.get("deepseek", (0.0, ""))
        if cached and now - cached_at < _KEY_CACHE_TTL_SECONDS:
            return cached
    key = _keyring_deepseek_key()
    with _KEY_CACHE_LOCK:
        _KEY_CACHE["deepseek"] = (now, key)
    return key


def deepseek_key_available(settings: WebSettings) -> bool:
    """Cheap presence check for settings UIs and provider availability."""
    return bool(resolve_deepseek_key(settings, DEEPSEEK_OFFICIAL) or _account_token())


def clear_deepseek_key_cache() -> None:
    """Drop the short-lived keyring fallback cache (tests and key changes)."""
    with _KEY_CACHE_LOCK:
        _KEY_CACHE.clear()


# --- DeepSeek account seam ----------------------------------------------------
# The account service (atlas.credentials.deepseek_account) is the only source of
# a sign-in grant. Installed by the server lifespan; ``None`` keeps API-key-only
# behaviour so a standalone provider still works in tests and tools.

_ACCOUNT_TOKEN_SOURCE: Any = None
_ACCOUNT_TOKEN_REJECT: Any = None


def set_account_token_source(read: Any, *, reject: Any = None) -> None:
    """Install (or with ``read=None`` remove) the account inference-token seam."""
    global _ACCOUNT_TOKEN_SOURCE, _ACCOUNT_TOKEN_REJECT
    _ACCOUNT_TOKEN_SOURCE = read
    _ACCOUNT_TOKEN_REJECT = reject if read is not None else None


def _account_token() -> str:
    if _ACCOUNT_TOKEN_SOURCE is None:
        return ""
    try:
        token = _ACCOUNT_TOKEN_SOURCE()
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        return ""
    return token.strip() if isinstance(token, str) else ""


def _reject_account_token(token: str) -> None:
    if _ACCOUNT_TOKEN_REJECT is None:
        return
    try:
        _ACCOUNT_TOKEN_REJECT(token)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError):
        pass


def _missing_key_message(provider_label: str) -> str:
    return (
        f"{provider_label}没有可用的 DeepSeek API Key。请在 Atlas 设置 → 网页搜索 检查密钥状态，"
        "或在 config/atlas.toml 的 [web.keys] deepseek / 环境变量 DEEPSEEK_API_KEY 配置；"
        "模型设置里已保存的 DeepSeek 密钥也会被复用。"
    )


def _endpoint_hint(provider_label: str, field: str) -> str:
    return (
        f"搜索 endpoint 与对话模型分开配置。在 Atlas 设置 → 网页搜索 中修改「{provider_label}」"
        f"的 Base URL 并保存，或在 config/atlas.toml 的 [web] {field} 设置。"
        "只有用户应选择和修改 endpoint。"
    )


def _endpoint_error(endpoint: str, message: str, provider_label: str, field: str) -> str:
    return (
        f"{message}\n\n本次请求使用的 endpoint 是 {endpoint!r}。"
        f"{_endpoint_hint(provider_label, field)}"
    )


# ---------------------------------------------------------------------------
# Response mapping (pure, unit-tested)
# ---------------------------------------------------------------------------


def map_messages_response(payload: Any) -> list[dict[str, Any]]:
    """Map a DeepSeek Anthropic Messages response to Atlas search rows.

    Args:
        payload: parsed Messages response body.

    Returns:
        Rows in provider order, deduplicated by URL. Each row's ``description`` is
        the result item's own ``snippet`` when non-empty, else the citation excerpt
        keyed by that URL.

    Raises:
        ValueError: no ``web_search_tool_result`` block, a server-side search error
            block, or an unprocessable body.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("DeepSeek returned an unprocessable response body")
    blocks = payload.get("content")
    if not isinstance(blocks, list):
        raise ValueError("DeepSeek returned an unprocessable response body")
    result_blocks = [
        block for block in blocks
        if isinstance(block, Mapping) and block.get("type") == "web_search_tool_result"
    ]
    if not result_blocks:
        raise ValueError(
            "DeepSeek returned no web_search_tool_result blocks; "
            "the request may not have triggered native web search"
        )

    citations: dict[str, str] = {}
    for block in blocks:
        if not isinstance(block, Mapping) or block.get("type") != "text":
            continue
        for citation in block.get("citations") or []:
            if not isinstance(citation, Mapping):
                continue
            url = str(citation.get("url") or "")
            text = str(citation.get("cited_text") or "")
            if url and text and url not in citations:
                citations[url] = text

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for block in result_blocks:
        items = block.get("content")
        if isinstance(items, Mapping):
            code = str(items.get("error_code") or items.get("type") or "unknown error")
            raise ValueError(f"DeepSeek web search failed: {code}")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping) or item.get("type") != "web_search_result":
                continue
            url = str(item.get("url") or "")
            if not url or url in seen:
                continue
            seen.add(url)
            snippet = str(item.get("snippet") or "").strip() or citations.get(url, "")
            row: dict[str, Any] = {
                "title": str(item.get("title") or ""),
                "url": url,
                "description": snippet,
                "position": len(rows) + 1,
            }
            published = str(item.get("page_age") or "").strip()
            if published:
                row["published"] = published
            rows.append(row)
    return rows


def map_search_api_response(payload: Any) -> list[dict[str, Any]]:
    """Map a DeepSeek Search API response to Atlas search rows.

    Raises:
        ValueError: the body does not contain valid results.
    """
    if not isinstance(payload, Mapping) or not isinstance(payload.get("results"), list):
        raise ValueError("DeepSeek returned an invalid response body")
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in payload["results"]:
        if not isinstance(item, Mapping):
            raise ValueError("DeepSeek returned an invalid response body")
        url = item.get("url")
        title = item.get("title")
        snippet = item.get("snippet")
        summary = item.get("summary")
        date = item.get("date")
        if (
            not isinstance(url, str) or not url
            or not isinstance(title, str)
            or not isinstance(snippet, str)
            or (summary is not None and not isinstance(summary, str))
            or (date is not None and not isinstance(date, str))
        ):
            raise ValueError("DeepSeek returned an invalid response body")
        if url in seen:
            continue
        seen.add(url)
        row: dict[str, Any] = {
            "title": title,
            "url": url,
            "description": snippet.strip() or (summary or "").strip(),
            "position": len(rows) + 1,
        }
        if date:
            row["published"] = date
        if summary and summary.strip() and summary.strip() != row["description"]:
            row["summary"] = summary.strip()
        rows.append(row)
    return rows


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------


class DeepSeekOfficialProvider(WebProvider):
    """DeepSeek server-side search through an auxiliary Messages request."""

    name = DEEPSEEK_OFFICIAL
    display_name = "DeepSeek 服务端搜索"
    needs_key = False
    can_search = True
    can_extract = False

    def available(self, settings: WebSettings) -> bool:
        base = settings.deepseek_base_url or DEEPSEEK_OFFICIAL_DEFAULT_BASE
        return bool(resolve_deepseek_key(settings, self.name) or _account_token()) and valid_base_url(base)

    async def search(self, query: str, limit: int, settings: WebSettings, *,
                     cancel_event: Any | None = None,
                     request_recorder: Any = None) -> dict[str, Any]:
        account_token = _account_token()
        key = resolve_deepseek_key(settings, self.name) if not account_token else ""
        if not account_token and not key:
            return search_fail(_missing_key_message(self.display_name))
        base = (settings.deepseek_base_url or DEEPSEEK_OFFICIAL_DEFAULT_BASE).rstrip("/")
        endpoint = f"{base}/messages"
        body = {
            "model": settings.deepseek_model or DEEPSEEK_DEFAULT_MODEL,
            "max_tokens": DEEPSEEK_DEFAULT_MAX_TOKENS,
            "messages": [{
                "role": "user",
                "content": [{
                    "type": "text",
                    "text": f"Perform a web search for the query: {query}",
                }],
            }],
            "tools": [{
                "type": "web_search_20250305",
                "name": "web_search",
                "max_uses": max(
                    1, min(int(settings.deepseek_max_uses or DEEPSEEK_DEFAULT_MAX_USES), 20),
                ),
            }],
            "thinking": {"type": "disabled"},
        }
        # DSH rc.5 records the exact secret-free auxiliary request immediately
        # before dispatch; a recorder failure must stop the dispatch so a query
        # can never leave without its durable session record.
        if request_recorder is not None:
            try:
                recorded = request_recorder({
                    "endpoint": endpoint,
                    "apiVersion": "2023-06-01",
                    "body": body,
                })
                if inspect.isawaitable(recorded):
                    await recorded
            except Exception as exc:  # noqa: BLE001 - fail closed before the external call
                return search_fail(
                    "DeepSeek 服务端搜索请求未能写入会话事件，已停止发送本次搜索："
                    f"{describe(exc)}。请检查 Atlas 会话存储后重试。"
                )
        if cancel_event is not None and cancel_event.is_set():
            raise WebSearchCancelledError("web search cancelled by the caller")
        try:
            headers = {
                "anthropic-version": "2023-06-01",
                "accept": "application/json",
                "user-agent": _USER_AGENT,
            }
            if account_token:
                headers["x-dsh-auth-token"] = account_token
            else:
                headers["x-api-key"] = key
                headers["authorization"] = f"Bearer {key}"
            payload = await post_json(
                endpoint, body,
                headers=headers,
                timeout=90.0,
                cancel_event=cancel_event,
                reject_redirects=True,
            )
        except WebSearchCancelledError:
            raise
        except VENDOR_ERRORS as exc:
            detail = describe(exc)
            if account_token and re.search(r"\b401\b", detail):
                # The service released this token only for its inference origin;
                # invalidate exactly the token the status rejected and tell the
                # model to ask for a fresh sign-in rather than an endpoint change.
                _reject_account_token(account_token)
                return search_fail(
                    "DeepSeek 拒绝了本次搜索使用的账户登录，请在 Atlas 设置中重新登录 DeepSeek 账户"
                    "（搜索 endpoint 无需修改）。"
                )
            return search_fail(_endpoint_error(
                endpoint, f"DeepSeek 服务端搜索请求失败：{detail}",
                self.display_name, "deepseek_base_url",
            ))
        try:
            rows = map_messages_response(payload)
        except ValueError as exc:
            return search_fail(_endpoint_error(
                endpoint, str(exc), self.display_name, "deepseek_base_url",
            ))
        return search_ok(rows[: max(1, int(limit))], billing="model_tokens")


class DeepSeekSearchApiProvider(WebProvider):
    """DeepSeek Search API: one direct, per-search-charged request."""

    name = DEEPSEEK_SEARCH_API
    display_name = "DeepSeek Search API"
    needs_key = False
    can_search = True
    can_extract = False

    def __init__(self) -> None:
        self._starts: list[float] = []
        self._slot_lock = asyncio.Lock()

    def available(self, settings: WebSettings) -> bool:
        base = settings.deepseek_search_base_url or DEEPSEEK_SEARCH_API_DEFAULT_BASE
        return bool(resolve_deepseek_key(settings, self.name)) and valid_base_url(base)

    async def search(self, query: str, limit: int, settings: WebSettings, *,
                     cancel_event: Any | None = None) -> dict[str, Any]:
        key = resolve_deepseek_key(settings, self.name)
        if not key:
            return search_fail(_missing_key_message(self.display_name))
        base = (settings.deepseek_search_base_url or DEEPSEEK_SEARCH_API_DEFAULT_BASE).rstrip("/")
        endpoint = f"{base}/search"
        count = max(1, min(
            int(settings.deepseek_search_count or DEEPSEEK_DEFAULT_SEARCH_COUNT),
            int(limit),
        ))
        await self._wait_for_slot(cancel_event)
        try:
            payload = await post_json(
                endpoint,
                {"query": query, "count": count, "need_content": False},
                headers={
                    "authorization": f"Bearer {key}",
                    "accept": "application/json",
                    "user-agent": _USER_AGENT,
                },
                timeout=60.0,
                cancel_event=cancel_event,
                reject_redirects=True,
            )
        except WebSearchCancelledError:
            raise
        except VENDOR_ERRORS as exc:
            return search_fail(_endpoint_error(
                endpoint, f"DeepSeek Search API 请求失败：{describe(exc)}", self.display_name,
                "deepseek_search_base_url",
            ))
        try:
            rows = map_search_api_response(payload)
        except ValueError as exc:
            return search_fail(_endpoint_error(
                endpoint, str(exc), self.display_name, "deepseek_search_base_url",
            ))
        return search_ok(rows[: max(1, int(limit))], billing="per_search")

    async def _wait_for_slot(self, cancel_event: Any | None) -> None:
        """Keep starts within the Search API's account-wide 5 QPS limit."""
        async with self._slot_lock:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise WebSearchCancelledError("web search cancelled by the caller")
                now = time.monotonic()
                while self._starts and self._starts[0] < now - 1.0:
                    self._starts.pop(0)
                if len(self._starts) < DEEPSEEK_SEARCH_REQUESTS_PER_SECOND:
                    self._starts.append(now)
                    return
                await wait_or_cancel(self._starts[0] + 1.001 - now, cancel_event)


__all__ = [
    "DEEPSEEK_OFFICIAL",
    "DEEPSEEK_OFFICIAL_DEFAULT_BASE",
    "DEEPSEEK_SEARCH_API",
    "DEEPSEEK_SEARCH_API_DEFAULT_BASE",
    "DeepSeekOfficialProvider",
    "DeepSeekSearchApiProvider",
    "clear_deepseek_key_cache",
    "deepseek_key_available",
    "map_messages_response",
    "map_search_api_response",
    "resolve_deepseek_key",
    "valid_base_url",
]
