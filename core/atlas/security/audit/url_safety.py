"""URL / SSRF policy: pure structural checks plus a real DNS answer classification.

Two kinds of confusion make URL filters bypassable, and both are handled here.
*Parser* confusion: ``urlsplit`` and a WHATWG client can disagree about which host
a string names (backslashes, userinfo, percent-encoded or IDNA hosts, control
characters), so anything ambiguous is refused rather than guessed at.
*Address* confusion: ``127.0.0.1`` has many spellings — ``2130706433``, ``0x7f000001``,
``0177.0.0.1``, ``127.1``, ``::ffff:7f00:1`` — so hosts that decode as non-canonical
IPv4 are refused outright and every literal/mapped address is classified by its
embedded IPv4.

The decision is a value (``UrlDecision``), not a single boolean, so callers can log
*why* a target was refused and see the addresses the resolver actually returned.
DNS resolution is a real ``socket.getaddrinfo`` call; redirect chains are re-checked
hop by hop because a first hop being public says nothing about the second.
"""

from __future__ import annotations

import ipaddress
import socket
import string
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

#: Longest URL accepted; anything longer is a filter-evasion attempt, not a link.
MAX_URL_LENGTH = 2048
#: Redirects followed before the chain is declared a loop/abuse.
DEFAULT_MAX_REDIRECTS = 5
_HTTP_SCHEMES = frozenset({"http", "https"})
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_URL_EDGE_WHITESPACE = " \t\n\r\x0b\x0c"

#: Cloud metadata host names: blocked whatever the allowlist says (the floor).
METADATA_HOSTNAMES = frozenset({"metadata.google.internal", "metadata.goog"})
#: Host names that mean "this machine": blocked by default, allowlistable by an
#: operator who really does mean to fetch from their own dev server.
LOCAL_HOSTNAMES = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)
#: Every blocked-by-default host name (metadata floor plus local-only names).
BLOCKED_HOSTNAMES = frozenset(METADATA_HOSTNAMES | LOCAL_HOSTNAMES)
#: Local-only DNS suffixes (RFC 6761/6762, RFC 8375, and the ICANN-reserved .internal).
_BLOCKED_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".localdomain",
    ".internal",
    ".home.arpa",
    ".lan",
    ".intranet",
)

#: Cloud metadata endpoints, blocked even when private targets are allowed.
_METADATA_IPS = frozenset(
    ipaddress.ip_address(value)
    for value in (
        "169.254.169.254",  # AWS / GCP / Azure / DO / Oracle metadata
        "169.254.170.2",  # AWS ECS task metadata
        "169.254.169.253",  # Azure IMDS wire server
        "100.100.100.200",  # Alibaba Cloud metadata
        "fd00:ec2::254",  # AWS metadata (IPv6)
    )
)
_LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
#: 100.64.0.0/10 (RFC 6598 CGNAT) is neither ``is_private`` nor ``is_global``.
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_IPV4_TRANSLATED = ipaddress.ip_network("::ffff:0:0:0/96")
#: Special-use IPv6 space that carries an IPv4 target but tests as global.
_SPECIAL_USE_V6 = tuple(
    ipaddress.ip_network(value)
    for value in (
        "100::/64",  # discard-only
        "2001:2::/48",  # benchmarking
        "2001:20::/28",  # ORCHIDv2
        "2002::/16",  # 6to4 (embeds an IPv4 address)
        "64:ff9b::/96",  # NAT64 well-known prefix
        "64:ff9b:1::/48",  # NAT64 local-use prefix
        "fec0::/10",  # deprecated site-local
    )
)
_IDNA_DOTS = str.maketrans(dict.fromkeys("。．｡", "."))
_ASCII_DIGITS = frozenset(string.digits)
_HEX_DIGITS = frozenset(string.hexdigits)
_OCTAL_DIGITS = frozenset("01234567")

__all__ = [
    "BLOCKED_HOSTNAMES",
    "DEFAULT_MAX_REDIRECTS",
    "LOCAL_HOSTNAMES",
    "MAX_URL_LENGTH",
    "METADATA_HOSTNAMES",
    "RedirectChainDecision",
    "RedirectHop",
    "UrlDecision",
    "blocked_ip_reason",
    "is_safe_url",
    "iter_blocked_addresses",
    "resolve_ips",
    "scan_redirect_chain",
    "scan_url",
]


@dataclass(frozen=True)
class UrlDecision:
    """Verdict for one URL, with the evidence behind it."""

    allowed: bool
    reason: str
    resolved_ips: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "resolved_ips": list(self.resolved_ips),
        }


@dataclass(frozen=True)
class RedirectHop:
    """One validated hop of a redirect chain."""

    url: str
    status: int
    location: str | None
    decision: UrlDecision


@dataclass(frozen=True)
class RedirectChainDecision:
    """Verdict for a redirect walk; every hop was validated before it was fetched."""

    allowed: bool
    reason: str
    hops: tuple[RedirectHop, ...]
    final_url: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "hops": [
                {
                    "url": hop.url,
                    "status": hop.status,
                    "location": hop.location,
                    "decision": hop.decision.as_dict(),
                }
                for hop in self.hops
            ],
            "final_url": self.final_url,
        }


# ---------------------------------------------------------------------------
# address classification
# ---------------------------------------------------------------------------


def _embedded_ipv4(address: ipaddress.IPv4Address | ipaddress.IPv6Address):
    """The IPv4 an IPv6 wrapper stands for (mapped or translated), else ``address``."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return address.ipv4_mapped
        if address in _IPV4_TRANSLATED:
            return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    return address


def _is_floor_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Cloud metadata / link-local: never dialable, whatever the private allowance."""
    embedded = _embedded_ipv4(address)
    if embedded in _METADATA_IPS:
        return True
    return isinstance(embedded, ipaddress.IPv4Address) and embedded in _LINK_LOCAL_V4


def blocked_ip_reason(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Why this address must not be dialled, or ``None`` for a public destination."""
    if _is_floor_ip(address):
        return "cloud-metadata"
    embedded = _embedded_ipv4(address)
    if embedded.is_loopback:
        return "loopback"
    if embedded.is_link_local:
        return "link-local"
    if embedded.is_unspecified:
        return "unspecified"
    if embedded.is_multicast:
        return "multicast"
    if isinstance(embedded, ipaddress.IPv4Address) and embedded in _CGNAT:
        return "cgnat"
    if isinstance(embedded, ipaddress.IPv6Address) and any(
        embedded in network for network in _SPECIAL_USE_V6
    ):
        return "special-use"
    if embedded.is_private:
        return "private"
    if embedded.is_reserved:
        return "reserved"
    return None


def _parse_ip(hostname: str):
    """``ipaddress`` object for a literal address, else ``None``."""
    try:
        return ipaddress.ip_address(hostname)
    except ValueError:
        return None


def _decode_ipv4_numeric(hostname: str) -> ipaddress.IPv4Address | None:
    """Decode an ``inet_aton``-style IPv4 spelling (decimal, octal, hex, shorthand).

    ``None`` when the host is not one of these at all. A returned address that does
    *not* stringify back to ``hostname`` is a non-canonical spelling and callers
    refuse it: two different clients can disagree about what it points at.
    """
    parts = hostname.split(".")
    if not parts or len(parts) > 4 or any(part == "" for part in parts):
        return None
    numbers: list[int] = []
    for part in parts:
        if part[:2].lower() == "0x":
            digits = part[2:]
            if not digits or not set(digits) <= _HEX_DIGITS:
                return None
            numbers.append(int(digits, 16))
        elif len(part) > 1 and part.startswith("0"):
            digits = part[1:]
            if not set(digits) <= _OCTAL_DIGITS:
                return None
            numbers.append(int(digits, 8))
        elif set(part) <= _ASCII_DIGITS and part:
            numbers.append(int(part, 10))
        else:
            return None
    if any(number > 0xFFFFFFFF for number in numbers):
        return None
    if any(number > 0xFF for number in numbers[:-1]):
        return None
    if len(numbers) == 1:
        value = numbers[0]
    else:
        value = 0
        for number in numbers[:-1]:
            value = (value << 8) | number
        remaining_bits = (4 - (len(numbers) - 1)) * 8
        if numbers[-1] >= (1 << remaining_bits):
            return None
        value = (value << remaining_bits) | numbers[-1]
    try:
        return ipaddress.IPv4Address(value)
    except (ipaddress.AddressValueError, ValueError):
        return None


def _normalize_hostname(hostname: str | None) -> str:
    """IDNA-encode, lowercase, and drop a trailing root dot."""
    host = (hostname or "").strip(_URL_EDGE_WHITESPACE)
    if not host:
        return ""
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        host = host.translate(_IDNA_DOTS)
    return host.lower().rstrip(".")


# ---------------------------------------------------------------------------
# DNS
# ---------------------------------------------------------------------------


def resolve_ips(
    hostname: str,
    *,
    port: int | None = None,
    resolver: Callable[..., list] | None = None,
) -> tuple[str, ...]:
    """Every address ``getaddrinfo`` returns for ``hostname``, deduplicated in order.

    Raises :class:`socket.gaierror` (or the resolver's own error) when the lookup
    fails; callers fail closed on that. Scope IDs (``%eth0``) are stripped so the
    result is a plain address string.
    """
    getaddrinfo = resolver or socket.getaddrinfo
    answers = getaddrinfo(hostname, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    seen: list[str] = []
    for _family, _type, _proto, _canonname, sockaddr in answers:
        address = str(sockaddr[0]).split("%")[0]
        if address and address not in seen:
            seen.append(address)
    return tuple(seen)


# ---------------------------------------------------------------------------
# URL structure
# ---------------------------------------------------------------------------


def _reject_reason(url: str) -> str | None:
    """Structural refusal reason for ``url``, before any name/address check."""
    if not isinstance(url, str):
        return "url-not-a-string"
    text = url.strip(_URL_EDGE_WHITESPACE)
    if not text:
        return "url-empty"
    if len(text) > MAX_URL_LENGTH:
        return f"url-too-long: {len(text)} > {MAX_URL_LENGTH}"
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        return "control-character-in-url"
    if any(char.isspace() for char in text):
        return "whitespace-in-url"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "url-unparseable"
    scheme = (parts.scheme or "").lower()
    if scheme not in _HTTP_SCHEMES:
        return f"scheme-not-allowed: {scheme or '<empty>'}"
    if not parts.netloc:
        return "authority-missing"
    if "\\" in parts.netloc:
        return "backslash-in-authority"
    _userinfo, at, host_part = parts.netloc.rpartition("@")
    if at:
        return "userinfo-in-authority"
    if "%" in host_part:
        return "percent-encoded-host"
    if host_part.count("[") != host_part.count("]"):
        return "invalid-ipv6-literal"
    try:
        port = parts.port
    except ValueError:
        return "invalid-port"
    if port is not None and port <= 0:
        return "invalid-port"
    return None


def _hostname_of(url: str) -> str | None:
    """The normalized host of ``url``, or ``None`` when it cannot be read."""
    try:
        hostname = urlsplit(url.strip(_URL_EDGE_WHITESPACE)).hostname
    except ValueError:
        return None
    if hostname is None:
        return None
    return _normalize_hostname(hostname)


def _metadata_host_reason(host: str) -> str | None:
    """Refusal reason for a cloud metadata host name (never allowlistable)."""
    if host in METADATA_HOSTNAMES:
        return f"hostname-blocked: {host}"
    return None


def _local_host_reason(host: str) -> str | None:
    """Refusal reason for a name that is local by construction (allowlistable)."""
    if host in LOCAL_HOSTNAMES:
        return f"hostname-blocked: {host}"
    if any(host.endswith(suffix) for suffix in _BLOCKED_HOST_SUFFIXES):
        return f"hostname-blocked: {host}"
    return None


def _allowlisted(host: str, allowlist: Sequence[str] | None) -> bool:
    """Exact host match, or a ``.suffix`` entry matching a subdomain."""
    if not allowlist:
        return False
    candidate = host.lower().rstrip(".")
    for entry in allowlist:
        value = str(entry).strip().lower().rstrip(".")
        if not value:
            continue
        if value.startswith("."):
            if candidate.endswith(value):
                return True
        elif candidate == value:
            return True
    return False


def _ip_decision(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    allow_private: bool,
    resolved: tuple[str, ...],
) -> UrlDecision:
    reason = blocked_ip_reason(address)
    if reason is None:
        return UrlDecision(True, "allowed", resolved)
    if allow_private and reason != "cloud-metadata":
        return UrlDecision(True, f"allowed-private-target: {reason}", resolved)
    return UrlDecision(False, f"address-blocked: {reason} ({address})", resolved)


def scan_url(
    url: str,
    *,
    allowlist: Sequence[str] | None = None,
    allow_private: bool = False,
    resolve: bool = True,
    resolver: Callable[..., list] | None = None,
) -> UrlDecision:
    """Decide whether ``url`` is a safe outbound target.

    Order matters. Structure first (scheme, authority, controls), then the cloud
    metadata floor, then non-canonical IPv4 spellings, then the optional operator
    allowlist (which may name a local host), and only then literal-IP
    classification and DNS answers. A resolver failure is a refusal: "I could not
    find out where this goes" is not permission. ``allow_private=True`` exempts
    ordinary private ranges but never the cloud-metadata / link-local floor.
    """
    reason = _reject_reason(url)
    if reason is not None:
        return UrlDecision(False, reason)
    host = _hostname_of(url)
    if not host:
        return UrlDecision(False, "host-missing")
    metadata = _metadata_host_reason(host)
    if metadata is not None:
        return UrlDecision(False, metadata)
    literal = _parse_ip(host)
    if literal is None:
        decoded = _decode_ipv4_numeric(host)
        if decoded is not None:
            if str(decoded) != host:
                return UrlDecision(False, f"numeric-host-obfuscation: {host} -> {decoded}")
            literal = decoded
    if literal is not None and _is_floor_ip(literal):
        return UrlDecision(False, f"address-blocked: cloud-metadata ({literal})", (str(literal),))
    allowlisted = _allowlisted(host, allowlist)
    if literal is None:
        local = _local_host_reason(host)
        if local is not None and not allowlisted:
            return UrlDecision(False, local)
        if "." not in host and not allowlisted:
            return UrlDecision(False, f"single-label-hostname: {host}")
    if allowlisted:
        resolved: tuple[str, ...] = ()
        if resolve:
            try:
                resolved = resolve_ips(host, resolver=resolver)
            except (OSError, socket.gaierror, UnicodeError):
                resolved = ()
        return UrlDecision(True, f"allowlisted-host: {host}", resolved)
    if literal is not None:
        return _ip_decision(literal, allow_private=allow_private, resolved=(str(literal),))
    if not resolve:
        return UrlDecision(True, f"allowed-unresolved: {host}")
    try:
        resolved = resolve_ips(host, resolver=resolver)
    except (OSError, socket.gaierror, UnicodeError) as exc:
        return UrlDecision(False, f"dns-resolution-failed: {host} ({type(exc).__name__})")
    if not resolved:
        return UrlDecision(False, f"dns-empty: {host}")
    for address_text in resolved:
        address = _parse_ip(address_text)
        if address is None:
            return UrlDecision(False, f"unparseable-dns-answer: {address_text}", resolved)
        decision = _ip_decision(address, allow_private=allow_private, resolved=resolved)
        if not decision.allowed:
            return UrlDecision(False, f"{decision.reason} for {host}", resolved)
    if allow_private:
        return UrlDecision(True, f"allowed-private-resolution: {host}", resolved)
    return UrlDecision(True, "allowed", resolved)


def is_safe_url(url: str, **kwargs) -> bool:
    """Boolean convenience wrapper around :func:`scan_url`."""
    return scan_url(url, **kwargs).allowed


# ---------------------------------------------------------------------------
# redirects
# ---------------------------------------------------------------------------


def _http_fetch_redirect(url: str, *, timeout: float = 5.0) -> tuple[int, str | None]:
    """GET ``url`` without following, returning ``(status, Location)``.

    Imports ``httpx`` lazily so this module stays stdlib-only for pure checks.
    """
    import httpx

    with httpx.Client(timeout=timeout, follow_redirects=False) as client:
        response = client.get(url)
        location = response.headers.get("location")
        return int(response.status_code), (str(location) if location else None)


def scan_redirect_chain(
    url: str,
    *,
    fetch: Callable[[str], tuple[int, str | None]] | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    allowlist: Sequence[str] | None = None,
    allow_private: bool = False,
    resolver: Callable[..., list] | None = None,
) -> RedirectChainDecision:
    """Validate and walk a redirect chain, re-checking every hop.

    A hop is validated *before* it is fetched, so a 302 aimed at an internal
    address is refused without Atlas ever connecting to it. Loops are detected by
    URL recurrence and bounded by ``max_redirects``; both end the walk as refused.
    ``fetch`` is an injectable seam — the default performs a real, non-following
    HTTP GET.
    """
    fetcher = fetch or _http_fetch_redirect
    limit = max(0, int(max_redirects))
    visited: list[str] = []
    hops: list[RedirectHop] = []
    current = url
    for _step in range(limit + 1):
        if current in visited:
            return RedirectChainDecision(False, "redirect-loop-detected", tuple(hops), None)
        visited.append(current)
        decision = scan_url(
            current, allowlist=allowlist, allow_private=allow_private, resolver=resolver
        )
        if not decision.allowed:
            hops.append(RedirectHop(current, 0, None, decision))
            return RedirectChainDecision(
                False, f"hop-not-allowed: {decision.reason}", tuple(hops), None
            )
        try:
            status, location = fetcher(current)
        except Exception as exc:  # noqa: BLE001 - a transport failure is a refusal, not a crash
            hops.append(RedirectHop(current, 0, None, decision))
            return RedirectChainDecision(
                False, f"hop-fetch-failed: {type(exc).__name__}", tuple(hops), None
            )
        hops.append(RedirectHop(current, int(status), location, decision))
        if int(status) in _REDIRECT_STATUSES and location:
            current = urljoin(current, location)
            continue
        return RedirectChainDecision(True, "allowed", tuple(hops), current)
    return RedirectChainDecision(
        False, f"redirect-limit-exceeded: {limit}", tuple(hops), None
    )


def iter_blocked_addresses(
    addresses: Iterable[str],
) -> Iterable[tuple[str, str]]:
    """Yield ``(address, reason)`` for each entry that must not be dialled.

    Small helper for callers that already resolved a name at connect time and need
    to re-apply the same policy without rebuilding a whole decision.
    """
    for address_text in addresses:
        address = _parse_ip(str(address_text).split("%")[0])
        if address is None:
            yield str(address_text), "unparseable-address"
            continue
        reason = blocked_ip_reason(address)
        if reason is not None:
            yield str(address_text), reason
