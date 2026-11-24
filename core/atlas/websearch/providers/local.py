"""Free providers that need no vendor account: the local page reader and the keyless ring.

``local`` is Atlas's **HTTP Fetch Provider** (:class:`WebFetchProvider`): ``fetch()`` reads one
URL through :func:`atlas.tools.web_extract.extract_web`, the only SSRF-guarded HTTP fetcher, and
``extract()`` wraps that per-URL in the stable page-document shape the service walks. The page
document carries the unified metadata (``served_by`` / ``url_final`` / ``content_type`` /
``bytes`` / ``truncated`` / ``status_code``) all the way to the ``web_fetch`` tool. It costs
nothing and is tried first; JavaScript-only or bot-walled pages come back empty and fall through
to a vendor extractor.
"""

from __future__ import annotations

from typing import Any

from atlas.websearch import keyless
from atlas.websearch.common import VENDOR_ERRORS, page_error
from atlas.websearch.outbound import WebFetchPolicyError
from atlas.websearch.providers.base import WebFetchProvider
from atlas.websearch.settings import WebSettings

# Below this much text a "successful" local read is usually a cookie wall, a JS shell or a
# login page; let a vendor renderer try.
MIN_LOCAL_TEXT = 200


def _looks_binary(text: str) -> bool:
    head = text[:2000]
    if head.lstrip().startswith(("%PDF", "PK\x03\x04")):
        return True
    return bool(head) and (head.count("�") + head.count("\x00")) / len(head) > 0.05


def _int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def page_document(url: str, page: dict[str, Any], *, provider: str = "local") -> dict[str, Any]:
    """One unified page document from an :func:`extract_web` result.

    The metadata keys are the contract the ``web_fetch`` tool exposes: provider,
    final URL, content type, body bytes, truncation and status.
    """
    final_url = str(page.get("url") or page.get("url_final") or url)
    metadata: dict[str, Any] = {
        "served_by": provider,
        "kind": str(page.get("kind") or "page"),
        "url_final": final_url,
        "content_type": str(page.get("content_type") or ""),
        "bytes": _int(page.get("bytes")),
        "truncated": bool(page.get("truncated")),
        "byte_truncated": bool(page.get("byte_truncated")),
    }
    if isinstance(page.get("status_code"), int):
        metadata["status_code"] = page["status_code"]
    if page.get("extraction"):
        metadata["extraction"] = str(page["extraction"])
    result: dict[str, Any] = {
        "url": final_url,
        "title": str(page.get("title") or ""),
        "content": str(page.get("text") or ""),
        "metadata": metadata,
    }
    if isinstance(page.get("markdown"), str):
        result["markdown"] = page["markdown"]
    return result


class LocalProvider(WebFetchProvider):
    name, display_name = "local", "Local reader"
    provider_id = "local"
    needs_key = False
    can_search = False
    can_extract = True

    async def fetch(self, url: str, settings: WebSettings) -> dict[str, Any]:
        """Read one URL through the single HTTP fetch engine (SSRF-checked, bounded)."""
        from atlas.tools.web_extract import extract_web

        return await extract_web(url)

    async def extract(self, urls: list[str], settings: WebSettings) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for url in urls:
            try:
                page = await self.fetch(url, settings)
            except WebFetchPolicyError as exc:
                out.append({"url": url, "title": "", "content": "",
                            "error": str(exc), "error_category": "policy"})
                continue
            except VENDOR_ERRORS as exc:
                out.append(page_error(url, f"local read failed: {exc}"))
                continue
            text = str(page.get("text") or "")
            if _looks_binary(text):
                # PDFs and other files: the local reader would hand back decoded bytes. Vendor
                # extractors (Exa / Parallel / Tavily) parse PDFs properly.
                out.append(page_error(url, "local reader cannot parse this file type (PDF/binary)"))
                continue
            if page.get("kind") != "video" and len(text.strip()) < MIN_LOCAL_TEXT:
                out.append(page_error(
                    url,
                    f"local read got only {len(text.strip())} chars "
                    "(JS-rendered or blocked page)",
                ))
                continue
            out.append(page_document(url, page, provider=self.provider_id))
        return out


class KeylessProvider(WebFetchProvider):
    name, display_name = "keyless", "Free tier (Exa / Parallel / Keenable / Tavily)"
    provider_id = "keyless"
    needs_key = False
    can_search = True
    can_extract = True

    def available(self, settings: WebSettings) -> bool:
        return settings.keyless

    async def search(self, query: str, limit: int, settings: WebSettings, *,
                     cancel_event: Any | None = None) -> dict[str, Any]:
        return await self.guard_search(lambda: keyless.search(query, limit))

    async def fetch(self, url: str, settings: WebSettings) -> dict[str, Any]:
        pages = await keyless.extract([url])
        page = pages[0] if pages else page_error(url, "keyless extract returned no page")
        if page.get("error"):
            raise ValueError(str(page["error"]))
        return {
            "url": str(page.get("url") or url),
            "title": str(page.get("title") or ""),
            "content": str(page.get("content") or ""),
            "metadata": dict(page.get("metadata") or {}),
        }

    async def extract(self, urls: list[str], settings: WebSettings) -> list[dict[str, Any]]:
        return await self.guard_extract(urls, lambda: keyless.extract(urls))


__all__ = ["KeylessProvider", "LocalProvider", "MIN_LOCAL_TEXT", "page_document"]
