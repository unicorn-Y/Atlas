"""Bounded web page and caption extraction with redirect-time SSRF checks.

The public surface is deliberately small:

* :func:`normalize_url` canonicalises a URL (scheme/host case, default port and
  path, fragment removal) without touching query semantics.
* :func:`extract_web` fetches one page through an SSRF-safe client and returns
  clean text, Markdown, the extracted title and a classified error if the
  request is refused.
* :func:`classify_fetch_error_message` maps a persisted provider failure string
  onto the shared error taxonomy.

Every network error leaves this module as a :class:`WebFetchError` subclass
carrying a stable ``category`` (``validation`` / ``blocked`` / ``network`` /
``timeout`` / ``too_large`` / ``upstream``), except for the legacy
:class:`WebFetchPolicyError` which keeps its historical message so existing
callers and tests stay valid.

SSRF defence beyond the shared transport guard
----------------------------------------------
:func:`atlas.tools.ssrf_transport.create_ssrf_safe_async_client` validates the
connect-time DNS answer for the *first* connection but has no redirect API: it
cannot tell us whether a hop is being followed.  This module therefore checks
every hop itself before dialling it (and the shared guard still pins the DNS
answer at connect time, which covers the preflight/connect rebinding window).
Hostnames are resolved through an injectable ``resolver(host, port)`` so the
whole path is testable without touching a real resolver.
"""

from __future__ import annotations

import asyncio
import contextlib
import html as html_module
import ipaddress
import json
import re
import socket
from collections.abc import Callable, Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from atlas.tools.ssrf_transport import (
    PROXY_FAKE_IP_NETWORK,
    create_ssrf_safe_async_client,
    is_public_address,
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
DEFAULT_FETCH_TIMEOUT_SECONDS = 20.0
MAX_REDIRECTS = 6
USER_AGENT = "Atlas/1.0"

#: Hostnames that resolve to a cloud metadata endpoint on at least one provider.
BLOCKED_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
})

METADATA_IP = ipaddress.ip_address("169.254.169.254")
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")
_UNIQUE_LOCAL_V6 = ipaddress.ip_network("fc00::/7")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")

#: The shared taxonomy.  ``policy`` is the legacy alias used by web.py/tests.
FETCH_ERROR_CATEGORIES = (
    "validation", "blocked", "network", "timeout", "too_large", "upstream",
)

#: Resolver seam: ``resolver(host, port) -> iterable of IP strings (or getaddrinfo records)``.
AddressResolver = Callable[[str, int], Iterable[Any]]


class WebFetchError(ValueError):
    """A web request failed in a classifiable way."""

    category = "validation"
    status_code: int | None = None

    def __init__(self, message: str, *, category: str | None = None,
                 status_code: int | None = None) -> None:
        super().__init__(message)
        if category is not None:
            if category not in FETCH_ERROR_CATEGORIES:
                raise ValueError(f"unknown web fetch error category: {category}")
            self.category = category
        if status_code is not None:
            self.status_code = status_code


class WebFetchValidationError(WebFetchError):
    """The caller supplied a URL or limit the fetcher cannot accept."""

    category = "validation"


class WebFetchPolicyError(WebFetchError):
    """A web request was rejected by Atlas URL or redirect policy."""

    category = "blocked"


class WebFetchTimeoutError(WebFetchError):
    """The request exceeded the configured deadline."""

    category = "timeout"


class WebFetchTooLargeError(WebFetchError):
    """The response body exceeded the configured byte cap."""

    category = "too_large"


class WebFetchNetworkError(WebFetchError):
    """DNS, connect, TLS or an interrupted response."""

    category = "network"


class WebFetchUpstreamError(WebFetchError):
    """The upstream answered with a 4xx/5xx status."""

    category = "upstream"

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message, status_code=status_code)


def classify_fetch_error(exc: BaseException) -> str:
    """Category for an exception raised anywhere on the fetch path."""
    if isinstance(exc, WebFetchError):
        return exc.category
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return "upstream"
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return "network"
    return "validation"


_STATUS_RE = re.compile(r"(?:http(?:\s+status)?|status(?:\s+code)?)\s*[:=]?\s*(\d{3})\b", re.I)


def classify_fetch_error_message(message: str) -> str:
    """Classify a provider failure string that survived the failover chain.

    The search service reduces every provider failure to text before handing it
    back, so the only structured fact left is the wording.  This is a
    classification fallback, not a retry decision: the message is never parsed
    for content, only for the failure class.
    """
    text = (message or "").strip()
    lowered = text.casefold()
    if any(token in lowered for token in (
        "too large", "exceeds", "超过 10 mb", "超过10mb", "size limit", "too big",
        "网页内容超过", "视频字幕内容超过", "内容超过", "已停止读取",
    )):
        return "too_large"
    if any(token in lowered for token in (
        "timed out", "timeout", "time out", "deadline", "超时",
    )):
        return "timeout"
    if any(token in lowered for token in (
        "跨源", "内网", "本机", "私有地址", "blocked", "policy", "forbidden host",
        "不能读取", "安全考虑",
    )):
        return "blocked"
    match = _STATUS_RE.search(text)
    if match:
        status = int(match.group(1))
        if 400 <= status <= 599:
            return "upstream"
    if any(token in lowered for token in (
        "无法解析", "只支持 http", "不能包含登录凭据", "网址不能为空", "invalid url",
        "must start with http", "url is required", "端口无效", "跳转次数过多",
        "网页没有返回内容",
    )):
        return "validation"
    return "network"


# --- URL canonicalisation ---------------------------------------------------


def _split_and_validate(url: str) -> tuple[str, Any]:
    raw = str(url or "").strip()
    if not raw:
        raise WebFetchValidationError("网址不能为空。")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.casefold()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise WebFetchValidationError("只支持 http 或 https 网页地址。")
    if parsed.username is not None or parsed.password is not None:
        raise WebFetchValidationError("网址不能包含登录凭据。")
    try:
        parsed.port  # noqa: B018 - parsing raises ValueError on a malformed port
    except ValueError as exc:
        raise WebFetchValidationError("网址端口无效。") from exc
    if "%" in (parsed.hostname or ""):
        raise WebFetchValidationError("网址主机名不能包含区域标识。")
    return scheme, parsed


def normalize_url(url: str) -> str:
    """Return the canonical form used for fetching, dedupe and SSRF checks.

    Scheme and host are case-folded, the default port is dropped, an empty path
    becomes ``/`` and the fragment is removed (it is never sent on the wire).
    The query is preserved verbatim: reordering or unquoting it can change what
    the server returns.
    """
    scheme, parsed = _split_and_validate(url)
    host = parsed.hostname.rstrip(".").casefold()
    if not host:
        raise WebFetchValidationError("网址不能为空。")
    authority = f"[{host}]" if ":" in host else host
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    if port is not None and port != default_port:
        authority = f"{authority}:{port}"
    path = parsed.path or "/"
    return urlunsplit((scheme, authority, path, parsed.query, ""))


def _blocked_hostname_reason(host: str) -> str | None:
    host = (host or "").rstrip(".").casefold()
    if not host:
        return "empty host"
    if host in BLOCKED_HOSTNAMES:
        return "cloud-metadata hostname"
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".internal"):
        return "local hostname"
    return None


def address_block_reason(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Why an address must not be dialled, or ``None`` when it is public.

    The explicit range checks name every class the task book calls out; the
    final :func:`is_public_address` check keeps this module consistent with the
    shared transport guard (including its proxy fake-IP exception).
    """
    if address.version == 4 and address in PROXY_FAKE_IP_NETWORK:
        return None
    if address == METADATA_IP:
        return "cloud-metadata address"
    if address.is_loopback:
        return "loopback"
    if address.is_link_local:
        return "link-local"
    if address.is_unspecified:
        return "unspecified"
    if address.is_multicast:
        return "multicast"
    if address.is_private:
        return "private"
    if address.version == 4:
        if address in _THIS_NETWORK:
            return "this-network"
        if address in _SHARED_ADDRESS_SPACE:
            return "shared-address"
    else:
        if address in _UNIQUE_LOCAL_V6:
            return "unique-local"
        if address in _LINK_LOCAL_V6:
            return "link-local"
    if address.is_reserved:
        return "reserved"
    if not is_public_address(address):
        return "non-public"
    return None


def _coerce_address(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(value, (tuple, list)):
        # getaddrinfo record: (family, type, proto, canonname, sockaddr)
        if len(value) >= 5 and isinstance(value[4], (tuple, list)) and value[4]:
            value = value[4][0]
        else:
            raise WebFetchValidationError("DNS 返回了无法识别的地址。")
    try:
        return ipaddress.ip_address(str(value))
    except ValueError as exc:
        raise WebFetchValidationError("DNS 返回了无效的 IP 地址。") from exc


def _resolve_addresses(host: str, port: int, resolver: AddressResolver | None) -> list[Any]:
    try:
        return [_coerce_address(value) for value in resolver(host, port)] if resolver is not None \
            else [ipaddress.ip_address(record[4][0]) for record in socket.getaddrinfo(
                host, port, type=socket.SOCK_STREAM,
            )]
    except WebFetchError:
        raise
    except (OSError, IndexError, TypeError, ValueError) as exc:
        raise WebFetchValidationError("无法解析这个网址。") from exc


def _validate_url(url: str, allow_local: bool = False,
                  resolver: AddressResolver | None = None) -> str:
    """Normalise *url* and refuse it when any resolved address is not public.

    ``allow_local`` keeps its historical exception for ``localhost`` and
    ``127.0.0.1`` only.  The return value is the normalised URL.
    """
    normalized = normalize_url(url)
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").rstrip(".").casefold()
    local_exception = bool(allow_local and host in {"localhost", "127.0.0.1"})
    host_reason = _blocked_hostname_reason(host)
    if host_reason and not local_exception:
        raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        addresses = _resolve_addresses(host, port, resolver)
    else:
        addresses = [literal]
    if not addresses:
        raise WebFetchValidationError("无法解析这个网址。")
    for address in addresses:
        reason = address_block_reason(address)
        if reason is not None and not (local_exception and address.is_loopback):
            raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
    return normalized


def validate_fetch_url(url: str, *, allow_local: bool = False,
                       resolver: AddressResolver | None = None) -> str:
    """Public alias for the preflight check used before a fetch."""
    return _validate_url(url, allow_local, resolver)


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
        if tag == self._capture:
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
) -> tuple[str, str]:
    try:
        factory = client_factory or create_ssrf_safe_async_client
        async with factory(
            timeout=httpx.Timeout(timeout_seconds), follow_redirects=False,
        ) as client:
            async def fetch_bounded(target: str) -> tuple[str, bytes]:
                current = target
                response = None
                for _ in range(MAX_REDIRECTS):
                    await asyncio.wait_for(
                        asyncio.to_thread(_validate_url, current, False, resolver), timeout=3.0,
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
                      max_bytes: int = MAX_RESPONSE_BYTES) -> dict[str, object]:
    """Fetch one URL and return ``text``/``markdown`` plus title and status.

    Raises a :class:`WebFetchError` subclass on refusal or failure so callers can
    branch on ``exc.category`` instead of matching message text.
    """
    if not isinstance(timeout_seconds, (int, float)) or timeout_seconds <= 0:
        raise WebFetchValidationError("网页读取超时必须是正数。")
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise WebFetchValidationError("网页大小上限必须是正整数。")
    try:
        checked = await asyncio.wait_for(
            asyncio.to_thread(_validate_url, url, allow_local, resolver), timeout=3.0,
        )
    except TimeoutError as exc:
        raise WebFetchTimeoutError("网址校验超时。") from exc
    host = (urlsplit(checked).hostname or "").casefold()
    is_bilibili = host == "bilibili.com" or host.endswith(".bilibili.com")
    if (host == "youtube.com" or host.endswith(".youtube.com") or host == "youtu.be"
            or is_bilibili):
        if is_bilibili:
            text, note = await asyncio.wait_for(
                _bilibili_captions(
                    checked, client_factory=client_factory, resolver=resolver,
                    max_bytes=max_bytes, timeout_seconds=timeout_seconds,
                ),
                timeout=timeout_seconds,
            )
        else:
            text, note = await _video_captions(checked)
        if note:
            text = note
        clipped = text[:MAX_TEXT_LENGTH]
        payload: dict[str, object] = {
            "url": checked, "title": "视频字幕", "kind": "video", "text": clipped,
            "markdown": clipped, "length": len(clipped),
            "truncated": len(text) > MAX_TEXT_LENGTH,
        }
        return payload

    async def fetch_page() -> dict[str, object]:
        timeout = httpx.Timeout(timeout_seconds)
        factory = client_factory or create_ssrf_safe_async_client
        client_options = {"timeout": timeout, "follow_redirects": False}
        if client_factory is None:
            client_options["allow_local"] = allow_local
        async with factory(**client_options) as client:
            current = checked
            response = None
            try:
                for _ in range(MAX_REDIRECTS):
                    await asyncio.wait_for(
                        asyncio.to_thread(
                            _validate_url, current, allow_local, resolver,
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
                body = bytearray()
                try:
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise WebFetchTooLargeError(
                                f"网页内容超过 {max_bytes} 字节，已停止读取。",
                            )
                finally:
                    await response.aclose()
            except httpx.HTTPStatusError as exc:
                response_status = exc.response.status_code if exc.response is not None else None
                raise WebFetchUpstreamError(
                    f"上游返回 HTTP {response_status}。", status_code=response_status,
                ) from exc
            except httpx.TimeoutException as exc:
                raise WebFetchTimeoutError("网页读取超时。") from exc
            except httpx.HTTPError as exc:
                raise WebFetchNetworkError("无法连接网页。") from exc
            html = bytes(body).decode(response.encoding or "utf-8", errors="replace")
            title = extract_html_title(html, fallback=current)
            # Off the event loop: see EXTRACT_TIMEOUT_SECONDS. wait_for keeps a pathological
            # page from pinning a worker thread forever.
            text, degraded = await _extract_with_fallback(html)
            markdown, markdown_degraded = await _markdown_with_fallback(html, base_url=current)
            clipped = text[:MAX_TEXT_LENGTH]
            clipped_markdown = markdown[:MAX_TEXT_LENGTH]
            return {
                "url": current, "title": title[:500], "kind": "page", "text": clipped,
                "markdown": clipped_markdown, "length": len(clipped),
                "truncated": len(text) > MAX_TEXT_LENGTH,
                "markdown_truncated": len(markdown) > MAX_TEXT_LENGTH,
                "extraction": degraded, "markdown_extraction": markdown_degraded,
                "status_code": response.status_code,
            }

    try:
        return await asyncio.wait_for(fetch_page(), timeout=timeout_seconds)
    except TimeoutError as exc:
        raise WebFetchTimeoutError(
            f"网页读取超时（{timeout_seconds:.1f} 秒）。",
        ) from exc
    except WebFetchError:
        raise
