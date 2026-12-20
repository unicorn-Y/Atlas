"""Bounded anonymous public HTTPS reader and plugin contract."""
from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
import ssl
import time
import zlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies, proxy_bypass

from ..db import canonicalize_url
from ..models import RadarItem, utcnow

MAX_BYTES = 2 * 1024 * 1024
PLUGINS = {}


class SourceError(Exception):
    """Only internally selected codes may be returned in health records."""


class RateLimit(SourceError):
    def __init__(self, status, retry_after):
        super().__init__(f"http_{int(status)}")
        self.not_before = 0
        try:
            if retry_after and retry_after.isascii() and retry_after.isdigit():
                self.not_before = time.time() + int(retry_after)
            elif retry_after:
                self.not_before = parsedate_to_datetime(retry_after).timestamp()
        except (TypeError, ValueError, OverflowError):
            pass


class QuietSkip(Exception):
    pass


def define_source(kind):
    def register(cls):
        PLUGINS[kind] = cls
        return cls
    return register


def _public_ip(address):
    ip = ipaddress.ip_address(address)
    # Reject non-global and transition/embedded address ranges, even if a
    # particular Python version classifies them as global.
    return (ip.is_global and not ip.is_multicast and not ip.is_reserved and
            not getattr(ip, "ipv4_mapped", None) and not getattr(ip, "sixtofour", None) and
            not getattr(ip, "teredo", None) and not ip.is_link_local)


def public_url(url):
    p = urlsplit(url)
    h = p.hostname or ""
    if (not canonicalize_url(url) or p.scheme != "https" or p.port not in (None, 443)
            or p.fragment or not h.isascii() or len(h) > 253 or "%" in h
            or any(h.lower().rstrip(".").endswith(s) for s in (".localhost", ".local", ".internal", ".onion"))
            or any(re.search(r"token|auth|secret|credential|password|signature|api.?key|^key$|^sig$", k, re.I)
                   for k, _ in parse_qsl(p.query, keep_blank_values=True))):
        raise ValueError("invalid_public_url")
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+", h):
            raise ValueError("invalid_public_host") from None
    else:
        if not _public_ip(ip):
            raise ValueError("invalid_public_host")
    return url


def _proxy_for(host):
    env = getproxies()
    return None if proxy_bypass(host) else (env.get("https") or env.get("http"))


def _read_public(url, headers, timeout):
    import urllib3  # already in Atlas requirements.lock, requests transport

    current = url
    for _hop in range(4):
        public_url(current)
        p = urlsplit(current)
        host = p.hostname
        proxy = _proxy_for(host)
        opts = dict(server_hostname=host, assert_hostname=host, cert_reqs=ssl.CERT_REQUIRED,
                    retries=False, timeout=urllib3.Timeout(total=timeout))
        if proxy:
            pp = urlsplit(proxy)
            if pp.scheme not in ("http", "https") or not pp.hostname:
                raise SourceError("unsupported_proxy")
            proxy_headers = {}
            if pp.username is not None:
                proxy_headers = urllib3.make_headers(proxy_basic_auth=f"{unquote(pp.username)}:{unquote(pp.password or '')}")
            clean_proxy = urlunsplit((pp.scheme, pp.netloc.rsplit("@", 1)[-1], "", "", ""))
            manager = urllib3.ProxyManager(clean_proxy, proxy_headers=proxy_headers, **opts)
            # Let the proxy perform remote DNS resolution so local DNS poisoning/Fake-IP does not break HTTPS.
            dest = current
        else:
            answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            ips = [row[4][0] for row in answers]
            if not ips or not all(_public_ip(ip) for ip in ips):
                raise SourceError("unsafe_destination")
            ip = ips[0]
            dest = urlunsplit(("https", f"[{ip}]" if ":" in ip else ip, p.path or "/", p.query, ""))
            manager = urllib3.PoolManager(**opts)
        req_headers = {"Host": host, "User-Agent": "Atlas-Radar/1.0", "Accept-Encoding": "gzip, deflate, identity"}
        if headers:
            if set(headers) != {"Authorization"} or host not in {"api.github.com", "api.x.com"}:
                raise SourceError("invalid_headers")
            req_headers.update(headers)
        try:
            with manager.request("GET", dest, headers=req_headers, redirect=False, retries=False,
                                 preload_content=False, decode_content=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    loc = response.headers.get("Location")
                    if loc and _hop < 3:
                        current = urljoin(current, loc)
                        continue
                    raise SourceError(f"http_{int(response.status)}")
                if response.status in (403, 429, 503):
                    raise RateLimit(response.status, response.headers.get("Retry-After"))
                if response.status != 200:
                    raise SourceError(f"http_{int(response.status)}")
                enc = response.headers.get("Content-Encoding", "identity").strip().lower()
                if enc not in ("", "identity", "gzip", "x-gzip", "deflate"):
                    raise SourceError("unsupported_encoding")
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > MAX_BYTES:
                    raise SourceError("response_too_large")
                raw = bytearray()
                end = time.monotonic() + timeout
                while len(raw) <= MAX_BYTES:
                    if time.monotonic() > end:
                        raise SourceError("timeout")
                    chunk = response.read1(min(65536, MAX_BYTES + 1 - len(raw)), decode_content=False)
                    if not chunk:
                        break
                    raw.extend(chunk)
                if len(raw) > MAX_BYTES:
                    raise SourceError("response_too_large")
                if enc in ("", "identity"):
                    return bytes(raw)
                wbits = 16 + zlib.MAX_WBITS if enc in ("gzip", "x-gzip") else zlib.MAX_WBITS
                try:
                    decomp = zlib.decompressobj(wbits)
                    out = decomp.decompress(bytes(raw), MAX_BYTES + 1)
                    if len(out) > MAX_BYTES or decomp.unconsumed_tail:
                        raise SourceError("response_too_large")
                    tail = decomp.flush(MAX_BYTES + 1 - len(out))
                    if len(out) + len(tail) > MAX_BYTES:
                        raise SourceError("response_too_large")
                    return out + tail
                except zlib.error:
                    raise SourceError("unsupported_encoding") from None
        finally:
            manager.clear()
    raise SourceError("http_302")


async def public_fetch(url, *, headers=None, timeout=12):
    return await asyncio.wait_for(asyncio.to_thread(_read_public, url, headers, timeout), timeout=timeout)


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def plain(value, maximum=2000):
    if not isinstance(value, str):
        return ""
    parser = PlainText()
    parser.feed(value[:maximum * 5])
    return " ".join(" ".join(parser.parts).split())[:maximum]


def stamp(value, default):
    if not value:
        return default
    try:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            dt = parsedate_to_datetime(str(value))
        return dt.replace(tzinfo=dt.tzinfo or timezone.utc).astimezone(timezone.utc).isoformat(timespec="seconds")
    except (AttributeError, TypeError, ValueError, OverflowError):
        return default


class BaseRadarSource:
    def __init__(self, config, fetcher=None):
        self.src = config
        self.fetcher = fetcher

    async def get(self, url, headers=None):
        timeout = self.src.config_json.get("timeout_sec", 12)
        public_url(url)
        if self.fetcher is None:
            body = await public_fetch(url, headers=headers, timeout=timeout)
        else:
            body = await asyncio.wait_for(self.fetcher(url, headers=headers), timeout=timeout)
        if not isinstance(body, bytes) or len(body) > MAX_BYTES:
            raise SourceError("response_too_large")
        return body

    async def json(self, url, headers=None):
        return json.loads(await self.get(url, headers))

    def item(self, external, url, title, *, summary="", author="", published=None, metrics=None, tags=None):
        link = canonicalize_url(url)
        title = plain(title, 400)
        if not link or not title or not external:
            return None
        now = utcnow()
        return RadarItem(source_id=self.src.id,platform=self.src.kind,external_id=str(external)[:512],
                         url=link,title=title,summary=plain(summary),author=plain(author,128),
                         published_at=stamp(published, now),fetched_at=now,metrics_json=metrics or {},
                         tags=tags or [],category=self.src.category)

    async def collect(self):
        raise NotImplementedError
