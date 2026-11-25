"""Single outbound policy for Atlas web access (proxy, SSRF, protocol, content, timeouts).

One module decides, for every web search / fetch request, the questions that used to be
answered in several places:

* **Which proxy** a URL goes through. ``HTTP_PROXY`` / ``HTTPS_PROXY`` / ``NO_PROXY`` and
  their lowercase spellings are parsed here, in undici order (lowercase first, blank counts
  as unset), with ``ALL_PROXY`` as the per-scheme fallback and HTTPS falling back to the
  HTTP proxy last. Entries support an exact host, a domain suffix, ``*`` and an optional
  port; loopback is always bypassed so a local server never becomes a proxy routing loop.
  A SOCKS/PAC or unparseable value is reported and leaves that scheme **direct** instead of
  silently falling back to another scheme's proxy.
* **Which protocols** are allowed: http and https only. ``file://``, ``gopher://``,
  ``ftp://``, ``data:``, ``javascript:`` and friends are refused by name.
* **Which addresses** may be dialled. After DNS every answer is checked (private,
  loopback, link-local, cloud metadata, CGNAT, IPv6 ULA/link-local, this-network,
  multicast, reserved); redirect hops are re-checked by the caller before each dial. The
  only exception is an explicit loopback ``host:port`` entry from
  ``ATLAS_WEB_ALLOW_LOOPBACK`` (test fixtures) or the legacy ``allow_local`` caller opt-in.
* **Which Content-Types** are decodable text; binary/hazardous bodies are refused before a
  byte is read.
* **How a timeout** is classified: connect / read / write / pool / total, all mapping onto
  the shared :data:`FETCH_ERROR_CATEGORIES` taxonomy.

The address rule and the proxy fake-IP exception (:data:`PROXY_FAKE_IP_NETWORK`) are the
same objects the connect-time guard in :mod:`atlas.tools.ssrf_transport` uses, so the
preflight check and the pinned connect cannot drift apart.

This module has no Atlas imports beyond that constant: it is pure policy that both
:mod:`atlas.tools.web_extract` (the one HTTP fetch engine) and the provider layer share.
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

from atlas.tools.ssrf_transport import PROXY_FAKE_IP_NETWORK, is_public_address

#: The only URL schemes a web fetch may use.
ALLOWED_SCHEMES = frozenset({"http", "https"})
#: Schemes refused by name so the error says what was actually attempted.
DENIED_SCHEMES = frozenset({
    "file", "gopher", "ftp", "ftps", "sftp", "data", "javascript", "vbscript", "blob",
    "ws", "wss", "mailto", "about", "chrome", "jar", "ldap", "tftp",
})

#: Shared fetch-failure taxonomy (the structured ``error_category`` a tool returns).
FETCH_ERROR_CATEGORIES = (
    "validation", "blocked", "network", "timeout", "too_large", "upstream",
)
#: The tool envelope additionally keeps the legacy ``policy`` category for a blocked request.
TOOL_ERROR_CATEGORIES = (*FETCH_ERROR_CATEGORIES, "policy")

#: Environment name holding the test-only loopback allow-list (``host:port[,host:port]``).
LOOPBACK_ALLOWLIST_ENV = "ATLAS_WEB_ALLOW_LOOPBACK"
#: Every environment variable that carries proxy configuration.
PROXY_ENV_NAMES = (
    "http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY",
    "no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY",
)
#: Loopback entries merged into every resolved ``NO_PROXY`` list.
LOOPBACK_NO_PROXY = ("localhost", "127.0.0.1", "::1", "[::1]")

DEFAULT_FETCH_TIMEOUT_SECONDS = 20.0
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0

#: Hostnames that resolve to a cloud metadata endpoint on at least one provider.
METADATA_HOSTNAMES = frozenset({
    "metadata.google.internal", "metadata.goog", "metadata", "instance-data",
})
#: Cloud metadata / credential endpoints, including their IPv4-mapped IPv6 spellings.
METADATA_IPS = frozenset(
    {ipaddress.ip_address(ip) for ip in (
        "169.254.169.254",  # AWS/GCP/Azure/Oracle IMDS
        "169.254.170.2",    # AWS ECS task metadata
        "169.254.169.253",  # Azure IMDS wire server
        "100.100.100.200",  # Alibaba Cloud metadata
    )}
    | {ipaddress.ip_address("::ffff:" + ip) for ip in (
        "169.254.169.254", "169.254.170.2", "169.254.169.253", "100.100.100.200",
    )}
    | {ipaddress.ip_address("fd00:ec2::254")}
)
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")
_UNIQUE_LOCAL_V6 = ipaddress.ip_network("fc00::/7")
_LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

#: Resolver seam: ``resolver(host, port) -> iterable of IP strings (or getaddrinfo records)``.
AddressResolver = Callable[[str, int], Iterable[Any]]


# --- failure taxonomy ---------------------------------------------------------


class WebFetchError(ValueError):
    """A web request failed in a classifiable way."""

    category = "validation"
    status_code: int | None = None
    timeout_kind: str | None = None

    def __init__(self, message: str, *, category: str | None = None,
                 status_code: int | None = None,
                 timeout_kind: str | None = None) -> None:
        super().__init__(message)
        if category is not None:
            if category not in FETCH_ERROR_CATEGORIES:
                raise ValueError(f"unknown web fetch error category: {category}")
            self.category = category
        if status_code is not None:
            self.status_code = status_code
        self.timeout_kind = timeout_kind


class WebFetchValidationError(WebFetchError):
    """The caller supplied a URL or limit the fetcher cannot accept."""

    category = "validation"


class WebFetchPolicyError(WebFetchError):
    """A web request was rejected by Atlas URL, address or redirect policy."""

    category = "blocked"


class WebFetchTimeoutError(WebFetchError):
    """The request exceeded the configured deadline (see ``timeout_kind``)."""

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


class WebFetchContentTypeError(WebFetchValidationError):
    """The response body is binary or otherwise not decodable text."""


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
        "网页没有返回内容", "不支持的内容类型",
    )):
        return "validation"
    return "network"


# --- URL canonicalisation -----------------------------------------------------


def _split_and_validate(url: str) -> tuple[str, Any]:
    raw = str(url or "").strip()
    if not raw:
        raise WebFetchValidationError("网址不能为空。")
    parsed = urlsplit(raw)
    scheme = parsed.scheme.casefold()
    if scheme in DENIED_SCHEMES:
        raise WebFetchValidationError(
            f"只支持 http 或 https 网页地址（收到 {scheme}: 协议）。",
        )
    if scheme not in ALLOWED_SCHEMES or not parsed.hostname:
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


# --- proxy policy -------------------------------------------------------------


@dataclass(frozen=True)
class ProxyDiagnostic:
    """Why one candidate proxy value was not used (it never carries a credential)."""

    kind: str  # "socks" | "invalid"
    origin: str
    message: str


@dataclass(frozen=True)
class ProxyPolicy:
    """One resolved outbound proxy policy; ``source`` says who supplied it."""

    http_proxy: str | None = None
    https_proxy: str | None = None
    no_proxy: str = ""
    source: str = "none"

    @property
    def configured(self) -> bool:
        return bool(self.http_proxy or self.https_proxy)


@dataclass(frozen=True)
class ProxyResolution:
    policy: ProxyPolicy
    diagnostics: tuple[ProxyDiagnostic, ...] = ()


DIRECT_POLICY = ProxyPolicy()


class _Absent:
    __slots__ = ()


_ABSENT = _Absent()
_REJECTED = object()


def redact_proxy_url(value: str | None) -> str:
    """A proxy URL safe for logs and diagnostics: userinfo replaced by ``***``."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return "***"
    if parsed.username is None and parsed.password is None:
        return raw
    host = parsed.hostname or ""
    authority = f"***@{host}"
    if parsed.port is not None:
        authority = f"{authority}:{parsed.port}"
    return urlunsplit((parsed.scheme, authority, parsed.path, parsed.query, ""))


def _read_env(env: Mapping[str, str], lower: str) -> tuple[str, str] | None:
    """Read one proxy variable in undici order: lowercase first, uppercase fallback.

    A blank value counts as unset — an empty lowercase name must not shadow a
    populated uppercase one.
    """
    for name in (lower, lower.upper()):
        value = str(env.get(name) or "").strip()
        if value:
            return value, name
    return None


def is_supported_proxy_url(value: str) -> bool:
    """Parseable, with an ``http:`` or ``https:`` scheme (the only ones routed)."""
    try:
        parsed = urlsplit(str(value or "").strip())
        parsed.port  # noqa: B018 - malformed ports raise here
    except ValueError:
        return False
    return parsed.scheme.casefold() in ALLOWED_SCHEMES and bool(parsed.hostname)


def _accept_proxy(candidate: tuple[str, str] | None,
                  diagnostics: list[ProxyDiagnostic]) -> Any:
    if candidate is None:
        return _ABSENT
    value, origin = candidate
    try:
        parsed = urlsplit(value)
        parsed.port  # noqa: B018 - malformed ports raise here
    except ValueError:
        parsed = None
    scheme = (parsed.scheme.casefold() if parsed is not None else "")
    if scheme.startswith("socks") or value.casefold().startswith("pac+"):
        diagnostics.append(ProxyDiagnostic(
            kind="socks", origin=origin,
            message=(
                f"{origin} names a SOCKS/PAC proxy, which Atlas does not route; "
                f"{scheme or 'that scheme'}:// stays direct — set an http:// or https:// "
                "proxy URL instead"
            ),
        ))
        return _REJECTED
    if not is_supported_proxy_url(value):
        diagnostics.append(ProxyDiagnostic(
            kind="invalid", origin=origin,
            message=f"{origin} is not a valid http(s) proxy URL; that scheme stays direct",
        ))
        return _REJECTED
    return value


def _resolve_scheme(own: Any, *fallbacks: str | None) -> str | None:
    """One scheme's proxy from its own slot, then the fallbacks only when it was absent.

    A rejected slot keeps the scheme direct, so the diagnostic and the route agree.
    """
    if isinstance(own, str):
        return own
    if own is _REJECTED:
        return None
    return next((value for value in fallbacks if value is not None), None)


def _merge_loopback_no_proxy(value: str | None) -> str:
    entries = [entry for entry in re.split(r"[,\s]+", value or "") if entry]
    if "*" in entries:
        return "*"
    present = {entry.casefold() for entry in entries}
    merged = entries + [entry for entry in LOOPBACK_NO_PROXY if entry not in present]
    return ",".join(merged)


def resolve_proxy_policy(env: Mapping[str, str] | None = None) -> ProxyResolution:
    """Resolve the outbound proxy policy from an environment snapshot.

    Resolution order per scheme: its own variable, then ``ALL_PROXY``, then — for
    HTTPS only — the HTTP proxy (matching undici). No proxy anywhere means
    :data:`DIRECT_POLICY`: zero configuration, a plain direct connection.
    """
    source_env = os.environ if env is None else env
    diagnostics: list[ProxyDiagnostic] = []
    all_proxy = _accept_proxy(_read_env(source_env, "all_proxy"), diagnostics)
    http_own = _accept_proxy(_read_env(source_env, "http_proxy"), diagnostics)
    https_own = _accept_proxy(_read_env(source_env, "https_proxy"), diagnostics)
    all_value = all_proxy if isinstance(all_proxy, str) else None
    http_proxy = _resolve_scheme(http_own, all_value)
    https_proxy = _resolve_scheme(https_own, all_value, http_proxy)
    if http_proxy is None and https_proxy is None:
        return ProxyResolution(policy=DIRECT_POLICY, diagnostics=tuple(diagnostics))
    resolved_no_proxy = _read_env(source_env, "no_proxy")
    return ProxyResolution(
        policy=ProxyPolicy(
            http_proxy=http_proxy, https_proxy=https_proxy,
            no_proxy=_merge_loopback_no_proxy(resolved_no_proxy[0] if resolved_no_proxy else ""),
            source="env",
        ),
        diagnostics=tuple(diagnostics),
    )


def _split_host_port(entry: str) -> tuple[str, str | None]:
    """Split one bypass entry into host and optional port.

    A bare IPv6 literal has several colons and no port, so only a single-colon
    entry splits; a bracketed literal takes its port from after the bracket.
    """
    value = entry.strip()
    if value.startswith("["):
        close = value.find("]")
        if close != -1:
            rest = value[close + 1:]
            return value[1:close], (rest[1:] if rest.startswith(":") else None)
    colon = value.find(":")
    if colon != -1 and value.find(":", colon + 1) == -1:
        return value[:colon], value[colon + 1:]
    return value, None


def bypasses_proxy(no_proxy: str, host: str, port: int | None) -> bool:
    """Whether a bypass list exempts one URL.

    An entry names a host and matches it together with every subdomain under it
    (``example.com`` also bypasses ``api.example.com``); a leading ``.`` or ``*.``
    is accepted as the same thing, an entry may carry a ``:port``, and ``*``
    bypasses everything. CIDR notation is not matched — rewrite it as suffixes.
    """
    target = (host or "").strip().strip("[]").rstrip(".").casefold()
    port_text = str(port) if port is not None else ""
    for raw in re.split(r"[,\s]+", no_proxy or ""):
        entry = raw.strip().casefold()
        if not entry:
            continue
        if entry == "*":
            return True
        entry_host, entry_port = _split_host_port(entry)
        if entry_port is not None and port_text and entry_port != port_text:
            continue
        candidate = entry_host.removeprefix("*.").removeprefix(".").rstrip(".")
        if not candidate:
            continue
        if target == candidate or target.endswith("." + candidate):
            return True
    return False


def is_loopback_host(hostname: str) -> bool:
    """Whether a host names this machine (loopback, ``localhost`` or the unspecified address)."""
    host = (hostname or "").strip().strip("[]").rstrip(".").casefold()
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return is_loopback_address(address) or address.is_unspecified


def proxy_for_url(policy: ProxyPolicy, url: str) -> str | None:
    """The proxy URL one request must use, or ``None`` for a direct connection."""
    try:
        parsed = urlsplit(str(url or "").strip())
        scheme = parsed.scheme.casefold()
        if scheme not in ALLOWED_SCHEMES:
            return None
        if is_loopback_host(parsed.hostname or ""):
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    proxy = policy.https_proxy if scheme == "https" else policy.http_proxy
    if not proxy:
        return None
    if bypasses_proxy(policy.no_proxy, parsed.hostname or "", port):
        return None
    return proxy


def proxy_transport_url(policy: ProxyPolicy, url: str) -> str | None:
    """:func:`proxy_for_url` for a single request, named for the transport boundary."""
    return proxy_for_url(policy, url)


# --- loopback test allow-list ---------------------------------------------------


def parse_loopback_allowlist(value: str | None) -> frozenset[tuple[str, int]]:
    """Parse ``host:port[,host:port]`` into exact ``(host, port)`` entries.

    A port is required, so an entry can never widen a whole block (``127.0.0.0/8``);
    unparseable or portless entries are ignored. IPv6 hosts need brackets
    (``[::1]:8765``) because a bare literal's colons are otherwise ambiguous.
    """
    entries: set[tuple[str, int]] = set()
    for raw in re.split(r"[,\s]+", value or ""):
        entry = raw.strip()
        if not entry:
            continue
        host, port_text = _split_host_port(entry)
        if port_text is None:
            continue
        try:
            port = int(port_text)
        except ValueError:
            continue
        if not 1 <= port <= 65535:
            continue
        normalized = host.strip().strip("[]").rstrip(".").casefold()
        if normalized:
            entries.add((normalized, port))
    return frozenset(entries)


def loopback_allowlist(env: Mapping[str, str] | None = None) -> frozenset[tuple[str, int]]:
    """The explicit loopback allow-list from ``ATLAS_WEB_ALLOW_LOOPBACK`` (empty by default)."""
    source_env = os.environ if env is None else env
    return parse_loopback_allowlist(source_env.get(LOOPBACK_ALLOWLIST_ENV))


def is_loopback_allowlisted(host: str, port: int, *, allow_local: bool = False,
                            allowlist: frozenset[tuple[str, int]] | None = None) -> bool:
    """Whether this exact ``host:port`` may reach loopback.

    ``allow_local`` is the legacy per-call opt-in used by the ``web_extract`` tool
    and the project importer: it exempts the *host named by the request* at its
    own port when that host is ``localhost`` / ``127.0.0.1`` / ``::1`` — never a
    whole loopback range. The environment allow-list remains the only way to
    exempt a non-canonical loopback literal such as ``127.0.0.2:8765``.
    """
    normalized = (host or "").strip().strip("[]").rstrip(".").casefold()
    if not normalized:
        return False
    if allow_local and normalized in _LOOPBACK_HOSTS:
        return True
    table = loopback_allowlist() if allowlist is None else allowlist
    if (normalized, int(port)) not in table:
        return False
    return normalized in _LOOPBACK_HOSTS or is_loopback_host(normalized)


# --- address policy -------------------------------------------------------------


def is_loopback_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Loopback for the address itself and for its IPv4-mapped IPv6 spelling."""
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        return mapped.is_loopback or mapped.is_unspecified
    return address.is_loopback


def address_block_reason(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> str | None:
    """Why an address must not be dialled, or ``None`` when it is public.

    The explicit range checks name every class the task book calls out; the
    final :func:`is_public_address` check keeps this policy consistent with the
    shared connect-time guard (including its proxy fake-IP exception).
    """
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        # IPv6 wrappers (::ffff:a.b.c.d) are classified by the IPv4 they stand for.
        address = mapped
    if address.version == 4 and address in PROXY_FAKE_IP_NETWORK:
        return None
    if address in METADATA_IPS:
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


def hostname_block_reason(host: str) -> str | None:
    """Why a hostname is refused before DNS (metadata names, local/internal TLDs)."""
    normalized = (host or "").rstrip(".").casefold()
    if not normalized:
        return "empty host"
    if normalized in METADATA_HOSTNAMES:
        return "cloud-metadata hostname"
    if normalized == "localhost" or normalized.endswith(".localhost"):
        return "local hostname"
    if normalized == "internal" or normalized.endswith(".internal"):
        return "internal hostname"
    return None


def _coerce_address(value: Any) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    if isinstance(value, (tuple, list)):
        # getaddrinfo record: (family, type, proto, canonname, sockaddr)
        if len(value) >= 5 and isinstance(value[4], (tuple, list)) and value[4]:
            value = value[4][0]
        else:
            raise WebFetchValidationError("DNS 返回了无法识别的地址。")
    try:
        return ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError as exc:
        raise WebFetchValidationError("DNS 返回了无效的 IP 地址。") from exc


def resolve_host_addresses(host: str, port: int,
                           resolver: AddressResolver | None) -> list[Any]:
    """Every address *host* resolves to (injected resolver wins over getaddrinfo)."""
    try:
        if resolver is not None:
            return [_coerce_address(value) for value in resolver(host, port)]
        return [
            ipaddress.ip_address(record[4][0])
            for record in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ]
    except WebFetchError:
        raise
    except (OSError, IndexError, TypeError, ValueError) as exc:
        raise WebFetchValidationError("无法解析这个网址。") from exc


def validate_url(url: str, *, allow_local: bool = False,
                 resolver: AddressResolver | None = None,
                 policy: ProxyPolicy | None = None) -> str:
    """Normalise *url* and refuse it when policy forbids reaching the target.

    The check is repeated for every redirect hop by the fetch engine. Resolution
    failure is tolerated only when an outbound proxy (not bypassed for this URL)
    owns the lookup — the proxy resolves the name and dials it, exactly like
    :func:`atlas.engine.tools.url_safety.is_safe_url` treats a proxy host. Every
    answer that *is* returned locally is still validated.
    """
    normalized = normalize_url(url)
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").rstrip(".").casefold()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if host in METADATA_HOSTNAMES:
        raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
    allowed = is_loopback_allowlisted(host, port, allow_local=allow_local)
    reason = hostname_block_reason(host)
    if reason is not None and not allowed:
        raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
    try:
        literal: Any = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if address_block_reason(literal) is not None and not (
                allowed and is_loopback_address(literal)):
            raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
        return normalized
    try:
        addresses = resolve_host_addresses(host, port, resolver)
    except WebFetchValidationError:
        active = resolve_proxy_policy().policy if policy is None else policy
        if proxy_for_url(active, normalized) is not None:
            return normalized
        raise
    if not addresses:
        raise WebFetchValidationError("无法解析这个网址。")
    for address in addresses:
        if address_block_reason(address) is None:
            continue
        if allowed and is_loopback_address(address):
            continue
        raise WebFetchPolicyError("出于安全考虑，不能读取内网或本机地址。")
    return normalized


# --- Content-Type policy ---------------------------------------------------------

_HTML_MIME = frozenset({"text/html", "application/xhtml+xml"})
_STRUCTURED_MIME = frozenset({
    "application/json", "application/xml", "application/rss+xml", "application/atom+xml",
    "application/ld+json", "application/problem+json", "application/activity+json",
})
_STRUCTURED_SUFFIXES = ("+json", "+xml")
#: Binary or hazardous body types refused before reading: the local reader cannot
#: represent them, and vendor extractors (which parse PDFs) own that case.
REJECTED_CONTENT_TYPES = frozenset({
    "application/pdf", "application/zip", "application/gzip", "application/x-gzip",
    "application/x-tar", "application/x-7z-compressed", "application/x-rar-compressed",
    "application/vnd.rar", "application/java-archive",
    "application/octet-stream", "application/x-msdownload", "application/x-msdos-program",
    "application/vnd.microsoft.portable-executable", "application/x-executable",
    "application/x-sh", "application/x-shellscript", "application/wasm",
})
_REJECTED_MIME_PREFIXES = ("image/", "audio/", "video/", "font/")


def content_type_mime(value: str | None) -> str:
    """``text/html; charset=utf-8`` -> ``text/html`` (lowercase, parameters stripped)."""
    return (value or "").split(";", 1)[0].strip().casefold()


def classify_content_type(value: str | None) -> str | None:
    """``html`` / ``text`` for a decodable body, ``None`` when the type is refused.

    A missing or blank header is treated as text: many small servers and test
    fixtures omit it, and no body is more dangerous for being unlabelled — the
    byte cap, SSRF checks and the HTML parser still apply.
    """
    mime = content_type_mime(value)
    if not mime:
        return "text"
    if mime in _HTML_MIME:
        return "html"
    if mime.startswith("text/"):
        return "text"
    if mime in _STRUCTURED_MIME or mime.endswith(_STRUCTURED_SUFFIXES):
        return "text"
    return None


def content_type_allowed(value: str | None) -> bool:
    """Whether a ``Content-Type`` header names a decodable text body."""
    return classify_content_type(value) is not None


def content_type_reject_reason(value: str | None) -> str:
    """Operator-facing reason a body type is refused."""
    mime = content_type_mime(value) or "unknown"
    return f"不支持的内容类型 {mime!r}，网页抓取只处理文本内容。"


# --- timeout policy -------------------------------------------------------------


@dataclass(frozen=True)
class TimeoutProfile:
    """One fetch's phase deadlines; ``total`` is enforced by the caller's deadline."""

    total: float
    connect: float
    read: float
    write: float
    pool: float


def build_timeout_profile(total: float = DEFAULT_FETCH_TIMEOUT_SECONDS, *,
                          connect: float | None = None,
                          read: float | None = None) -> TimeoutProfile:
    """Resolve connect/read/write/pool deadlines from one total budget.

    An unset connect deadline defaults to the smaller of the total and
    :data:`DEFAULT_CONNECT_TIMEOUT_SECONDS`: a black-holed connect must not eat
    the whole budget the reader could have used.
    """
    if not isinstance(total, (int, float)) or total <= 0:
        raise WebFetchValidationError("网页读取超时必须是正数。")
    budget = float(total)
    connect_value = float(connect) if connect is not None else min(
        DEFAULT_CONNECT_TIMEOUT_SECONDS, budget,
    )
    read_value = float(read) if read is not None else budget
    write_value = min(DEFAULT_CONNECT_TIMEOUT_SECONDS, budget)
    if connect_value <= 0 or read_value <= 0:
        raise WebFetchValidationError("网页读取超时必须是正数。")
    return TimeoutProfile(
        total=budget, connect=connect_value, read=read_value, write=write_value,
        pool=budget,
    )


def httpx_timeout(profile: TimeoutProfile) -> httpx.Timeout:
    """The ``httpx.Timeout`` for one profile (every phase named, none left implicit)."""
    return httpx.Timeout(
        profile.total, connect=profile.connect, read=profile.read,
        write=profile.write, pool=profile.pool,
    )


def timeout_kind(exc: BaseException) -> str | None:
    """Which deadline fired: ``connect`` / ``read`` / ``write`` / ``pool`` / ``total``."""
    if isinstance(exc, httpx.ConnectTimeout):
        return "connect"
    if isinstance(exc, httpx.ReadTimeout):
        return "read"
    if isinstance(exc, httpx.WriteTimeout):
        return "write"
    if isinstance(exc, httpx.PoolTimeout):
        return "pool"
    if isinstance(exc, httpx.TimeoutException):
        return "total"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "total"
    return None


__all__ = [
    "ALLOWED_SCHEMES", "DENIED_SCHEMES", "DIRECT_POLICY", "DEFAULT_CONNECT_TIMEOUT_SECONDS",
    "DEFAULT_FETCH_TIMEOUT_SECONDS", "FETCH_ERROR_CATEGORIES", "LOOPBACK_ALLOWLIST_ENV",
    "LOOPBACK_NO_PROXY", "METADATA_HOSTNAMES", "METADATA_IPS", "PROXY_ENV_NAMES",
    "ProxyDiagnostic", "ProxyPolicy", "ProxyResolution", "REJECTED_CONTENT_TYPES",
    "TOOL_ERROR_CATEGORIES", "TimeoutProfile", "WebFetchContentTypeError", "WebFetchError",
    "WebFetchNetworkError", "WebFetchPolicyError", "WebFetchTimeoutError",
    "WebFetchTooLargeError", "WebFetchUpstreamError", "WebFetchValidationError",
    "address_block_reason", "build_timeout_profile", "bypasses_proxy",
    "classify_content_type", "classify_fetch_error", "classify_fetch_error_message",
    "content_type_allowed", "content_type_mime", "content_type_reject_reason",
    "hostname_block_reason", "httpx_timeout", "is_loopback_address",
    "is_loopback_allowlisted", "is_loopback_host", "is_supported_proxy_url",
    "loopback_allowlist", "normalize_url", "parse_loopback_allowlist", "proxy_for_url",
    "proxy_transport_url", "redact_proxy_url", "resolve_host_addresses",
    "resolve_proxy_policy", "timeout_kind", "validate_url",
]
