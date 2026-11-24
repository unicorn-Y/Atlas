"""The one HTTP fetch engine for Atlas web access: SSRF-checked, bounded, proxy-aware.

The public surface is deliberately small:

* :func:`normalize_url` canonicalises a URL (scheme/host case, default port and
  path, fragment removal) without touching query semantics.
* :func:`extract_web` fetches one page through an SSRF-safe client and returns
  clean text, Markdown, the extracted title, and the transport metadata
  (``url_final`` / ``content_type`` / ``bytes`` / ``truncated``). Refusals raise a
  :class:`WebFetchError` subclass carrying a stable ``category``.
* :func:`classify_fetch_error_message` maps a persisted provider failure string
  onto the shared error taxonomy.

Every policy decision lives in :mod:`atlas.websearch.outbound` (proxy resolution,
protocol allow-list, address classes, loopback test allow-list, Content-Type gate,
timeout profiles, error taxonomy).  This module owns only the wire mechanics:
same-origin redirects, the byte cap, decoding, and text/Markdown extraction.
The functions below that used to implement policy themselves are kept as thin
forwards so existing importers (tools, tests) keep working:

=====================  =====================================================
public name            now lives in
=====================  =====================================================
``normalize_url``      :func:`atlas.websearch.outbound.normalize_url`
``address_block_reason``  :func:`atlas.websearch.outbound.address_block_reason`
``classify_fetch_error*``  :func:`atlas.websearch.outbound.classify_fetch_error`
``WebFetch*Error``     :mod:`atlas.websearch.outbound`
``_validate_url`` / ``validate_fetch_url``  :func:`...outbound.validate_url`
=====================  =====================================================

SSRF defence beyond the shared transport guard
----------------------------------------------
:func:`atlas.tools.ssrf_transport.create_ssrf_safe_async_client` validates the
connect-time DNS answer for the *first* connection but has no redirect API: it
cannot tell us whether a hop is being followed.  This module therefore checks
every hop itself before dialling it (and the shared guard still pins the DNS
answer at connect time, which covers the preflight/connect rebinding window).
Hostnames are resolved through an injectable ``resolver(host, port)`` so the
whole path is testable without touching a real resolver.

A request routed through an outbound proxy is dialled through that proxy with
``trust_env=False``: :mod:`atlas.websearch.outbound` has already read the proxy
environment once, so httpx must not read it a second time (and the SSRF connect
guard deliberately does not pin a proxied dial — the proxy resolves and connects).
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_module
import ipaddress
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from atlas.tools.ssrf_transport import create_ssrf_safe_async_client
from atlas.websearch.outbound import (
    DEFAULT_FETCH_TIMEOUT_SECONDS,
    FETCH_ERROR_CATEGORIES,
    TOOL_ERROR_CATEGORIES,
    ProxyPolicy,
    TimeoutProfile,
    WebFetchContentTypeError,
    WebFetchError,
    WebFetchNetworkError,
    WebFetchPolicyError,
    WebFetchTimeoutError,
    WebFetchTooLargeError,
    WebFetchUpstreamError,
    WebFetchValidationError,
    address_block_reason,
    build_timeout_profile,
    classify_content_type,
    classify_fetch_error,
    classify_fetch_error_message,
    content_type_mime,
    content_type_reject_reason,
    httpx_timeout,
    is_loopback_address,
    is_loopback_allowlisted,
    normalize_url,
    proxy_for_url,
    resolve_proxy_policy,
    timeout_kind,
    validate_url,
)

MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_TEXT_LENGTH = 60_000
# trafilatura and HTMLParser are pure Python and CPU-bound: a 10 MB page holds the
# interpreter for seconds. Running that inline froze the whole asyncio event loop, so
# the desktop health probe timed out and Electron taskkilled a perfectly healthy
# backend. Both stages now run in a worker thread and each one is bounded.
EXTRACT_TIMEOUT_SECONDS = 15.0
# Above this size trafilatura is measured to take tens of seconds (24 s at 9.9 MB), so we
# go straight to the fast path rather than waste the budget on an attempt we know fails.
CHEAP_PATH_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 6
USER_AGENT = "Atlas/1.0"

#: Resolver seam: ``resolver(host, port) -> iterable of IP strings (or getaddrinfo records)``.
AddressResolver = Callable[[str, int], Iterable[Any]]


#: The factory Atlas ships. A test (or an embedding host) that replaces the module
#: attribute for a mock transport owns transport selection; the outbound proxy policy
#: must not silently swap that client for a proxied one.
_DEFAULT_CLIENT_FACTORY = create_ssrf_safe_async_client


def _validate_url(url: str, allow_local: bool = False,
                  resolver: AddressResolver | None = None,
                  policy: ProxyPolicy | None = None) -> str:
    """Compatibility forward to :func:`atlas.websearch.outbound.validate_url`.

    Kept (and called by the fetch loop / the parity tests) because the positional
    ``(url, allow_local, resolver)`` signature predates the policy module.
    """
    return validate_url(url, allow_local=allow_local, resolver=resolver, policy=policy)


def validate_fetch_url(url: str, *, allow_local: bool = False,
                       resolver: AddressResolver | None = None,
                       policy: ProxyPolicy | None = None) -> str:
    """Public alias for the preflight check used before a fetch."""
    return _validate_url(url, allow_local, resolver, policy)


# --- HTML to text / Markdown ------------------------------------------------


class _TextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg"}:
            self.skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "nav", "footer", "header", "aside", "noscript", "svg"}:
            self.skip = max(0, self.skip - 1)
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "br", "article", "section"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


_SKIP_TAGS = frozenset({
    "script", "style", "nav", "footer", "header", "aside", "noscript", "svg",
    "template", "iframe", "object", "embed", "form", "head", "title",
})
_BLOCK_TAGS = frozenset({
    "p", "div", "article", "section", "main", "br", "table", "tr", "hr",
    "blockquote", "pre", "ul", "ol", "dl",
})
_HEADING_TAGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ",
                 "h5": "##### ", "h6": "###### "}


class _MarkdownParser(HTMLParser):
    """Small, dependency-free HTML→Markdown converter.

    It covers the constructs Atlas pages actually use: headings, paragraphs,
    emphasis, lists, fenced code, blockquotes and links.  It is intentionally
    conservative: unknown tags contribute their text, skipped tags contribute
    nothing, and links keep an absolute ``href`` when one is present.
    """

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: list[str] = []
        self.skip = 0
        self.pre_depth = 0
        self.blockquote_depth = 0
        self._list_stack: list[str] = []
        self._link_stack: list[tuple[int, str]] = []
        self._pending_prefix = ""

    def _newline(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n\n"):
            self.parts.append("\n\n" if self.parts[-1].endswith("\n") else "\n")
            if not self.parts[-1].endswith("\n\n"):
                self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self.skip += 1
            return
        if self.skip:
            return
        if tag in _HEADING_TAGS:
            self._newline()
            self.parts.append(_HEADING_TAGS[tag])
            self._pending_prefix = "heading"
        elif tag in {"p", "div", "article", "section", "main", "table", "tr", "hr"}:
            self._newline()
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "blockquote":
            self._newline()
            self.blockquote_depth += 1
            self.parts.append("> " * self.blockquote_depth)
        elif tag in {"ul", "ol"}:
            self._newline()
            self._list_stack.append(tag)
        elif tag == "li":
            self._newline()
            marker = "1. " if self._list_stack and self._list_stack[-1] == "ol" else "- "
            self.parts.append("  " * max(0, len(self._list_stack) - 1) + marker)
        elif tag == "pre":
            self._newline()
            self.parts.append("```\n")
            self.pre_depth += 1
        elif tag == "code" and not self.pre_depth:
            self.parts.append("`")
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a":
            href = dict(attrs).get("href") or ""
            href = urljoin(self.base_url, href) if self.base_url else href
            self._link_stack.append((len(self.parts), href))
            self.parts.append("[")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in _HEADING_TAGS:
            self._newline()
            self._pending_prefix = ""
        elif tag in {"p", "div", "article", "section", "main", "table", "tr"}:
            self._newline()
        elif tag == "blockquote":
            self.blockquote_depth = max(0, self.blockquote_depth - 1)
            self._newline()
        elif tag in {"ul", "ol"}:
            if self._list_stack:
                self._list_stack.pop()
            self._newline()
        elif tag == "li":
            self._newline()
        elif tag == "pre":
            self.pre_depth = max(0, self.pre_depth - 1)
            if not self.parts[-1].endswith("\n"):
                self.parts.append("\n")
            self.parts.append("```\n\n")
        elif tag == "code" and not self.pre_depth:
            self.parts.append("`")
        elif tag in {"strong", "b"}:
            self.parts.append("**")
        elif tag in {"em", "i"}:
            self.parts.append("*")
        elif tag == "a" and self._link_stack:
            start, href = self._link_stack.pop()
            # Text already sits after the "[" marker; append the target.
            text = "".join(self.parts[start + 1:]).replace("\n", " ").strip()
            del self.parts[start:]
            self.parts.append(f"[{text or href}]({href})" if href else (text or ""))

    def handle_data(self, data: str) -> None:
        if self.skip:
            return
        if self.pre_depth:
            self.parts.append(data)
            return
        text = re.sub(r"[ \t\r\n]+", " ", data)
        if not text.strip():
            if self.parts and not self.parts[-1].endswith((" ", "\n")):
                self.parts.append(" ")
            return
        if self._pending_prefix == "heading":
            text = text.lstrip()
            self._pending_prefix = ""
        self.parts.append(text)

    def markdown(self) -> str:
        text = "".join(self.parts)
        text = re.sub(r"[ \t]+\n", "\n", text)
        text = re.sub(r"\n{3,}", "\n\n", text)
        return text.strip()


def html_to_markdown(html: str, *, base_url: str = "") -> str:
    """Convert an HTML document to a compact Markdown representation."""
    parser = _MarkdownParser(base_url=base_url)
    # Malformed markup: keep whatever was parsed before the parser gave up.
    with contextlib.suppress(Exception):
        parser.feed(html)
    return parser.markdown()


class _TitleParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.og_title = ""
        self.h1 = ""
        self._capture: str | None = None
        self._seen = {"title": False, "og": False, "h1": False}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.casefold(): (value or "") for key, value in attrs}
        if tag == "meta" and not self._seen["og"]:
            prop = values.get("property", "").casefold()
            if prop in {"og:title", "twitter:title"}:
                self.og_title = values.get("content", "")
                self._seen["og"] = True
        elif tag == "title" and not self._seen["title"]:
            self._capture = "title"
        elif tag == "h1" and not self._seen["h1"]:
            self._capture = "h1"

    def handle_endtag(self, tag: str) -> None:
        if self._capture == tag:
            self._seen[self._capture] = True
            self._capture = None

    def handle_data(self, data: str) -> None:
        if self._capture == "title":
            self.title += data
        elif self._capture == "h1":
            self.h1 += data


_TAG_RE = re.compile(r"(?s)<[^>]+>")


def _clean_title(value: str) -> str:
    text = html_module.unescape(_TAG_RE.sub(" ", value or ""))
    return re.sub(r"\s+", " ", text).strip()[:500]


def extract_html_title(html: str, fallback: str = "") -> str:
    """``<title>``, then ``og:title``/``twitter:title``, then the first ``<h1>``."""
    parser = _TitleParser()
    # Malformed markup: the regex fallback below still gets a chance.
    with contextlib.suppress(Exception):
        parser.feed(html)
    for candidate in (parser.title, parser.og_title, parser.h1):
        cleaned = _clean_title(candidate)
        if cleaned:
            return cleaned
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if match:
        cleaned = _clean_title(match.group(1))
        if cleaned:
            return cleaned
    return fallback


def _extract_main_text(html: str) -> str:
    """CPU-bound: caller must run this in a thread, never on the event loop."""
    # Navigation is boilerplate on every page; trafilatura 2.3 keeps a bare
    # <nav> on very short documents, which leaked menu text into the body.
    html = re.sub(r"(?is)<nav\b[^>]*>.*?</nav>", " ", html)
    try:
        import trafilatura
        text = trafilatura.extract(html, include_comments=False, include_tables=True) or ""
    except ImportError:
        text = ""
    # trafilatura finds nothing on short or unusual pages; fall back to plain text extraction.
    if not text.strip():
        parser = _TextParser()
        parser.feed(html)
        text = re.sub(r"[ \t]+", " ", "".join(parser.parts))
        text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return text


def _cheap_text(html: str) -> str:
    """Regex tag stripping: C-level, ~150x faster than trafilatura on huge pages."""
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


async def _extract_with_fallback(html: str) -> tuple[str, str]:
    """Return (text, how). Degradation must be visible, never a silent empty string.

    trafilatura is accurate but slow — 24 s on a 9.9 MB page. Dropping straight to ""
    when it overruns would mean a research run silently loses the page it did fetch,
    so instead we fall back to regex stripping (0.15 s, and it keeps more text).
    Every CPU-bound stage runs in a worker thread: the whole point is that this
    coroutine must never pin the event loop.
    """
    async def cheap() -> str:
        return await asyncio.to_thread(_cheap_text, html)

    if len(html) > CHEAP_PATH_BYTES:
        # Known-slow input: skip the doomed attempt instead of burning the whole budget.
        return await cheap(), "cheap_large_page"
    try:
        text = await asyncio.wait_for(
            asyncio.to_thread(_extract_main_text, html), timeout=EXTRACT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return await cheap(), "cheap_timeout"
    if text.strip():
        return text, "full"
    return await cheap(), "cheap_empty"


async def _markdown_with_fallback(html: str, *, base_url: str = "") -> tuple[str, str]:
    """Markdown counterpart of :func:`_extract_with_fallback`."""
    if len(html) > CHEAP_PATH_BYTES:
        return await asyncio.to_thread(_cheap_text, html), "cheap_large_page"
    try:
        markdown = await asyncio.wait_for(
            asyncio.to_thread(html_to_markdown, html, base_url=base_url),
            timeout=EXTRACT_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return await asyncio.to_thread(_cheap_text, html), "cheap_timeout"
    if markdown.strip():
        return markdown, "markdown"
    return await asyncio.to_thread(_cheap_text, html), "cheap_empty"


# --- fetching -----------------------------------------------------------------


def _origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(url)
    scheme = parsed.scheme.casefold()
    host = (parsed.hostname or "").rstrip(".").casefold()
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def _is_redirect(status_code: int) -> bool:
    return status_code in {301, 302, 303, 307, 308}


def _active_policy(policy: ProxyPolicy | None) -> ProxyPolicy:
    return resolve_proxy_policy().policy if policy is None else policy


def _host_port(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".").casefold()
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    return host, port


def _direct_loopback_literal(url: str) -> bool:
    """A literal loopback address the shared connect guard cannot exempt by name.

    The guard's ``allow_local`` covers ``localhost`` / ``127.0.0.1`` only (it is
    pinned to those names on purpose).  ``::1`` or ``127.0.0.2`` are still valid
    *allow-listed* targets: the preflight already matched the exact host:port, and
    a literal needs no DNS, so a plain direct client is dialled without the guard.
    """
    host, _port = _host_port(url)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return is_loopback_address(address) and host != "127.0.0.1"


@contextlib.asynccontextmanager
async def _open_fetch_client(
    url: str, *, timeout: httpx.Timeout, policy: ProxyPolicy, allow_local: bool,
    client_factory: Any | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """One client for one fetch, routed by the unified outbound policy.

    * An injected ``client_factory`` (tests) keeps full control and receives the
      same keyword arguments it always has; no proxy policy is applied to it.
    * A replaced module-level factory (the historical test seam) behaves the same
      way: the replaced client owns transport selection.
    * A URL the policy sends through a proxy is dialled with ``proxy=`` and
      ``trust_env=False`` — the environment was already read once by
      :func:`atlas.websearch.outbound.resolve_proxy_policy`.
    * Everything else goes direct through the SSRF connect guard, with loopback
      opened only for an exact allow-listed ``host:port``.
    """
    if client_factory is not None:
        async with client_factory(timeout=timeout, follow_redirects=False) as client:
            yield client
        return
    factory = create_ssrf_safe_async_client
    if factory is not _DEFAULT_CLIENT_FACTORY:
        async with factory(timeout=timeout, follow_redirects=False) as client:
            yield client
        return
    proxy = proxy_for_url(policy, url)
    if proxy is not None:
        async with httpx.AsyncClient(
            proxy=proxy, timeout=timeout, follow_redirects=False, trust_env=False,
        ) as client:
            yield client
        return
    host, port = _host_port(url)
    if _direct_loopback_literal(url):
        async with httpx.AsyncClient(
            timeout=timeout, follow_redirects=False, trust_env=False,
        ) as client:
            yield client
        return
    local = allow_local or is_loopback_allowlisted(host, port)
    async with create_ssrf_safe_async_client(
        allow_local=local, timeout=timeout, follow_redirects=False, trust_env=False,
    ) as client:
        yield client


async def _video_captions(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").casefold()
    if hostname == "youtube.com" or hostname.endswith(".youtube.com") or hostname == "youtu.be":
        video_id = parsed.path.rsplit("/", 1)[-1] if parsed.hostname == "youtu.be" else dict(
            item.split("=", 1) for item in parsed.query.split("&") if "=" in item
        ).get("v", "")
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            transcript = await asyncio.to_thread(
                YouTubeTranscriptApi().fetch, video_id,
            )
            return "\n".join(str(item.text) for item in transcript), ""
        except Exception:  # noqa: BLE001 - an optional transcript backend must not fail the fetch
            return "", "这个视频没有可读取的字幕。"
    return "", "这个视频没有可读取的字幕。"


async def _bilibili_captions(
    url: str, *, client_factory=None, resolver: AddressResolver | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES, timeout_seconds: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
    policy: ProxyPolicy | None = None,
) -> tuple[str, str]:
    timeout = httpx_timeout(build_timeout_profile(timeout_seconds))
    active = _active_policy(policy)
    try:
        async def fetch_bounded(target: str) -> tuple[str, bytes]:
            current = target
            response = None
            async with _open_fetch_client(
                current, timeout=timeout, policy=active, allow_local=False,
                client_factory=client_factory,
            ) as client:
                for _ in range(MAX_REDIRECTS):
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            _validate_url, current, False, resolver, active,
                        ),
                        timeout=3.0,
                    )
                    response = await client.get(
                        current, headers={"User-Agent": USER_AGENT},
                    )
                    if not _is_redirect(response.status_code):
                        break
                    location = response.headers.get("location")
                    if not location:
                        break
                    current = urljoin(current, location)
                else:
                    raise WebFetchValidationError("网页跳转次数过多。")
                if response is None:
                    raise WebFetchValidationError("网页没有返回内容。")
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise WebFetchTooLargeError(
                            f"视频字幕内容超过 {max_bytes} 字节。",
                        )
                return current, bytes(data)

        _page_url, page = await fetch_bounded(url)
        html = page.decode("utf-8", errors="replace")
        marker = re.search(r"window\.__INITIAL_STATE__\s*=", html)
        state: dict[str, object] = {}
        if marker:
            try:
                parsed, _end = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
                if isinstance(parsed, dict):
                    state = parsed
            except json.JSONDecodeError:
                pass
        video = state.get("videoData")
        video = video if isinstance(video, dict) else {}
        subtitle = video.get("subtitle")
        subtitle = subtitle if isinstance(subtitle, dict) else {}
        entries = subtitle.get("list")
        entries = entries if isinstance(entries, list) else []
        if not entries and video.get("cid") and video.get("bvid"):
            query = f"bvid={video['bvid']}&cid={int(video['cid'])}"
            _api_url, payload = await fetch_bounded(
                f"https://api.bilibili.com/x/player/v2?{query}",
            )
            api = json.loads(payload.decode("utf-8", errors="replace"))
            api_data = api.get("data") if isinstance(api, dict) else {}
            api_subtitle = api_data.get("subtitle") if isinstance(api_data, dict) else {}
            entries = (
                api_subtitle.get("subtitles", [])
                if isinstance(api_subtitle, dict) else []
            )
        if not entries:
            return "", "这个视频没有可读取的字幕。"
        entry = next((item for item in entries if isinstance(item, dict)
                      and str(item.get("lan", "")).casefold().startswith("zh")), entries[0])
        if not isinstance(entry, dict) or not entry.get("subtitle_url"):
            return "", "这个视频没有可读取的字幕。"
        caption_url = urljoin("https:", str(entry["subtitle_url"]))
        _caption_url, payload = await fetch_bounded(caption_url)
        caption = json.loads(payload.decode("utf-8", errors="replace"))
        body = caption.get("body", []) if isinstance(caption, dict) else []
        text = "\n".join(
            str(item.get("content", "")) for item in body if isinstance(item, dict)
        )
        return (text, "") if text else ("", "这个视频没有可读取的字幕。")
    except asyncio.CancelledError:
        raise
    except WebFetchError:
        raise
    except Exception:  # noqa: BLE001 - a caption backend failure degrades to "no captions"
        return "", "这个视频没有可读取的字幕。"


async def extract_web(url: str, *, allow_local: bool = False,
                      client_factory=None,
                      resolver: AddressResolver | None = None,
                      timeout_seconds: float = DEFAULT_FETCH_TIMEOUT_SECONDS,
                      max_bytes: int = MAX_RESPONSE_BYTES,
                      connect_timeout: float | None = None,
                      read_timeout: float | None = None,
                      policy: ProxyPolicy | None = None) -> dict[str, object]:
    """Fetch one URL and return ``text``/``markdown`` plus the transport metadata.

    Raises a :class:`WebFetchError` subclass on refusal or failure so callers can
    branch on ``exc.category`` (and ``exc.timeout_kind``) instead of matching
    message text. The result carries ``url_final``, ``content_type``, ``bytes``
    and ``truncated`` for the unified provider metadata.
    """
    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise WebFetchValidationError("网页读取超时必须是正数。")
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise WebFetchValidationError("网页大小上限必须是正整数。")
    active = _active_policy(policy)
    profile = build_timeout_profile(
        timeout_seconds, connect=connect_timeout, read=read_timeout,
    )
    try:
        checked = await asyncio.wait_for(
            asyncio.to_thread(
                validate_url, url, allow_local=allow_local, resolver=resolver, policy=active,
            ),
            timeout=3.0,
        )
    except TimeoutError as exc:
        raise WebFetchTimeoutError("网址校验超时。", timeout_kind="total") from exc
    host = (urlsplit(checked).hostname or "").casefold()
    is_bilibili = host == "bilibili.com" or host.endswith(".bilibili.com")
    if (host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be"
            or is_bilibili):
        if is_bilibili:
            text, note = await asyncio.wait_for(
                _bilibili_captions(
                    checked, client_factory=client_factory, resolver=resolver,
                    max_bytes=max_bytes, timeout_seconds=timeout_seconds, policy=active,
                ),
                timeout=timeout_seconds,
            )
        else:
            text, note = await _video_captions(checked)
        if note:
            text = note
        clipped = text[:MAX_TEXT_LENGTH]
        payload: dict[str, object] = {
            "url": checked, "url_final": checked, "title": "视频字幕", "kind": "video",
            "text": clipped, "markdown": clipped, "length": len(clipped),
            "content_type": "", "bytes": len(text.encode("utf-8")),
            "truncated": len(text) > MAX_TEXT_LENGTH,
        }
        return payload

    async def fetch_page() -> dict[str, object]:
        timeout = httpx_timeout(profile)
        async with _open_fetch_client(
            checked, timeout=timeout, policy=active, allow_local=allow_local,
            client_factory=client_factory,
        ) as client:
            current = checked
            response = None
            try:
                for _ in range(MAX_REDIRECTS):
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            _validate_url, current, allow_local, resolver, active,
                        ),
                        timeout=3.0,
                    )
                    # Streamed: client.get() would buffer the body before the size cap applies.
                    response = await client.send(
                        client.build_request(
                            "GET", current, headers={"User-Agent": USER_AGENT},
                        ),
                        stream=True,
                    )
                    location = response.headers.get("location")
                    if not _is_redirect(response.status_code) or not location:
                        break
                    target = urljoin(current, location)
                    try:
                        cross_origin = _origin(target) != _origin(current)
                    except WebFetchError:
                        await response.aclose()
                        raise
                    if cross_origin:
                        await response.aclose()
                        raise WebFetchPolicyError("跨源网页跳转已拒绝。")
                    # Same-origin hop: the target is re-validated by the next loop
                    # iteration before it is dialled, so a DNS change cannot slip in.
                    await response.aclose()
                    current = target
                else:
                    raise WebFetchValidationError("网页跳转次数过多。")
                if response is None:
                    raise WebFetchValidationError("网页没有返回内容。")
                raw_headers = response.headers
                content_type = content_type_mime(raw_headers.get("content-type"))
                kind = classify_content_type(raw_headers.get("content-type"))
                if kind is None:
                    await response.aclose()
                    raise WebFetchContentTypeError(
                        content_type_reject_reason(raw_headers.get("content-type")),
                    )
                body = bytearray()
                byte_truncated = False
                try:
                    response.raise_for_status()
                    declared = raw_headers.get("content-length")
                    try:
                        declared_bytes = int(declared) if declared else 0
                    except ValueError:
                        declared_bytes = 0
                    if declared_bytes > max_bytes:
                        raise WebFetchTooLargeError(
                            f"网页内容超过 {max_bytes} 字节，已停止读取。",
                        )
                    async for chunk in response.aiter_bytes():
                        remaining = max_bytes - len(body)
                        if remaining <= 0:
                            byte_truncated = True
                            break
                        if len(chunk) > remaining:
                            # A server that under-reports its size: keep a bounded usable
                            # body instead of discarding a page we already paid for.
                            body.extend(chunk[:remaining])
                            byte_truncated = True
                            break
                        body.extend(chunk)
                finally:
                    await response.aclose()
            except httpx.HTTPStatusError as exc:
                response_status = exc.response.status_code if exc.response is not None else None
                raise WebFetchUpstreamError(
                    f"上游返回 HTTP {response_status}。", status_code=response_status,
                ) from exc
            except httpx.TimeoutException as exc:
                kind_name = timeout_kind(exc) or "total"
                raise WebFetchTimeoutError(
                    _timeout_message(kind_name, profile), timeout_kind=kind_name,
                ) from exc
            except httpx.HTTPError as exc:
                raise WebFetchNetworkError("无法连接网页。") from exc
            raw = bytes(body)
            html = raw.decode(response.encoding or "utf-8", errors="replace")
            title = extract_html_title(html, fallback=current)
            # Off the event loop: see EXTRACT_TIMEOUT_SECONDS. wait_for keeps a pathological
            # page from pinning a worker thread forever.
            text, degraded = await _extract_with_fallback(html)
            markdown, markdown_degraded = await _markdown_with_fallback(html, base_url=current)
            clipped = text[:MAX_TEXT_LENGTH]
            clipped_markdown = markdown[:MAX_TEXT_LENGTH]
            return {
                "url": current, "url_final": current, "title": title[:500], "kind": "page",
                "text": clipped, "markdown": clipped_markdown, "length": len(clipped),
                "content_type": content_type, "bytes": len(raw),
                "truncated": len(text) > MAX_TEXT_LENGTH or byte_truncated,
                "byte_truncated": byte_truncated,
                "markdown_truncated": len(markdown) > MAX_TEXT_LENGTH,
                "extraction": degraded, "markdown_extraction": markdown_degraded,
                "status_code": response.status_code,
            }

    try:
        return await asyncio.wait_for(fetch_page(), timeout=profile.total)
    except TimeoutError as exc:
        raise WebFetchTimeoutError(
            f"网页读取超时（{profile.total:.1f} 秒）。", timeout_kind="total",
        ) from exc
    except WebFetchError:
        raise


def _timeout_message(kind: str, profile: TimeoutProfile) -> str:
    if kind == "connect":
        return f"网页连接超时（{profile.connect:.1f} 秒）。"
    if kind == "read":
        return f"网页读取超时（{profile.read:.1f} 秒）。"
    if kind == "write":
        return f"网页发送超时（{profile.write:.1f} 秒）。"
    if kind == "pool":
        return f"连接池等待超时（{profile.pool:.1f} 秒）。"
    return f"网页读取超时（{profile.total:.1f} 秒）。"


__all__ = [
    "FETCH_ERROR_CATEGORIES", "MAX_RESPONSE_BYTES", "MAX_TEXT_LENGTH", "TOOL_ERROR_CATEGORIES",
    "WebFetchContentTypeError", "WebFetchError", "WebFetchNetworkError", "WebFetchPolicyError",
    "WebFetchTimeoutError", "WebFetchTooLargeError", "WebFetchUpstreamError",
    "WebFetchValidationError", "address_block_reason", "classify_fetch_error",
    "classify_fetch_error_message", "extract_html_title", "extract_web", "html_to_markdown",
    "normalize_url", "validate_fetch_url",
]
