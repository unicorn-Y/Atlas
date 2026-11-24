# Ported from NousResearch/hermes-agent@c9e076b41f2163445b506b1cb79862d0dab0eecd: agent/web_search_provider.py (MIT)
"""Provider contracts (translated from Hermes ``agent/web_search_provider.py``).

There are exactly two provider contracts, one per capability:

* :class:`WebProvider` — the **Search Provider**: ``search(query, limit, settings)``,
  registered in :data:`atlas.websearch.providers.PROVIDERS` and walked by
  :class:`atlas.websearch.service.WebSearchService`.
* :class:`WebFetchProvider` — the **HTTP Fetch Provider**: ``fetch(url, settings)``,
  implemented once by :class:`atlas.websearch.providers.local.LocalProvider`, which
  delegates the wire work to :func:`atlas.tools.web_extract.extract_web` (the one
  SSRF-guarded HTTP fetcher). ``provider_id`` is the id reported in metadata.

A provider never raises for an ordinary failure: failures come back in the result
shapes from :mod:`atlas.websearch.common` (search) or as a
:class:`atlas.websearch.outbound.WebFetchError` the fetch layer maps to a page
error (extract).
"""

from __future__ import annotations

import logging
from typing import Any
from collections.abc import Awaitable, Callable

from atlas.websearch.common import (
    VENDOR_ERRORS, WebSearchCancelledError, describe, extract_fail, search_fail,
)
from atlas.websearch.settings import WebSettings

logger = logging.getLogger("atlas.websearch")


class WebProvider:
    name: str = ""
    display_name: str = ""
    needs_key: bool = True
    can_search: bool = True
    can_extract: bool = False
    signup_url: str = ""

    def available(self, settings: WebSettings) -> bool:
        """Cheap check, no network: is this provider usable right now?"""
        return bool(settings.key(self.name)) if self.needs_key else True

    async def search(self, query: str, limit: int, settings: WebSettings, *,
                     cancel_event: Any | None = None) -> dict[str, Any]:
        return search_fail(f"{self.display_name} does not support search")

    async def extract(self, urls: list[str], settings: WebSettings) -> list[dict[str, Any]]:
        return extract_fail(urls, f"{self.display_name} does not support extract")

    # --- guarded execution: uniform failure messages ---

    async def guard_search(self, body: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        try:
            return await body()
        except WebSearchCancelledError:
            raise
        except ValueError as exc:
            return search_fail(f"{self.display_name} search failed: {exc}")
        except VENDOR_ERRORS as exc:
            logger.warning("%s search error: %s", self.display_name, describe(exc))
            return search_fail(f"{self.display_name} search failed: {describe(exc)}")

    async def guard_extract(self, urls: list[str],
                            body: Callable[[], Awaitable[list[dict[str, Any]]]]) -> list[dict[str, Any]]:
        try:
            return await body()
        except ValueError as exc:
            return extract_fail(urls, f"{self.display_name} extract failed: {exc}")
        except VENDOR_ERRORS as exc:
            logger.warning("%s extract error: %s", self.display_name, describe(exc))
            return extract_fail(urls, f"{self.display_name} extract failed: {describe(exc)}")

    def missing_key(self) -> str:
        from atlas.websearch.settings import KEY_ENV

        where = f"[web.keys] {self.name} or env {KEY_ENV.get(self.name, '')}".strip()
        hint = f" ({self.signup_url})" if self.signup_url else ""
        return f"{self.display_name} key is not set: put it in config/atlas.toml {where}{hint}"


class WebFetchProvider(WebProvider):
    """HTTP Fetch Provider contract: one URL in, one normalized page dict out.

    ``fetch`` returns the unified page document (``url`` / ``url_final`` /
    ``title`` / ``content`` / ``metadata`` where metadata carries ``served_by``,
    ``content_type``, ``bytes``, ``truncated``, ``status_code``) or raises a
    :class:`atlas.websearch.outbound.WebFetchError` subclass. The single
    implementation is ``LocalProvider``; callers must not open their own HTTP
    client for page fetching.
    """

    provider_id: str = ""
    can_search = False
    can_extract = True

    async def fetch(self, url: str, settings: WebSettings) -> dict[str, Any]:
        raise NotImplementedError(f"{self.display_name or self.name} has no HTTP fetch")
