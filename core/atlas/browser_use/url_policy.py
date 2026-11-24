"""Fail-closed navigation policy for every browser driver.

Browser automation is driven by model output, so a navigation target must be
proven to be an ordinary ``http``/``https`` URL *before* it reaches a driver and
again for the URL the browser actually landed on after redirects.  Everything
else -- ``file:``, ``javascript:``, ``data:``, ``vbscript:``, ``blob:``,
``about:``, ``chrome:``, ``view-source:``, ``filesystem:`` and the extension
schemes -- is rejected with ``BROWSER_URL_REJECTED``.

Ambiguity is rejected too: a scheme-less ``example.com``, a backslash that
browsers normalise into a path separator, raw control characters (``java\\nscript:``)
or an unbounded URL all fail closed instead of being repaired.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from atlas.browser_use.errors import BrowserSessionError

#: Schemes a page navigation may use.
ALLOWED_NAVIGATION_SCHEMES = frozenset({"http", "https"})

#: Local/pseudo protocols that must never be reached through the runtime.
DANGEROUS_SCHEMES = frozenset(
    {
        "file",
        "filesystem",
        "javascript",
        "vbscript",
        "data",
        "blob",
        "about",
        "chrome",
        "chrome-extension",
        "moz-extension",
        "edge-extension",
        "devtools",
        "view-source",
        "resource",
        "jar",
        "gopher",
        "ftp",
        "ftps",
        "ws",
        "wss",
        "mailto",
        "tel",
        "sms",
        "intent",
        "content",
        "android-app",
    }
)

_MAX_URL_LENGTH = 8192
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


def _reject(
    url: object,
    message: str,
    *,
    cause: BaseException | None = None,
    **details: object,
) -> BrowserSessionError:
    return BrowserSessionError(
        message,
        "BROWSER_URL_REJECTED",
        cause=cause,
        url=str(url or ""),
        **details,
    )


def normalize_navigation_url(url: object) -> str:
    """Return a canonical safe URL or raise ``BROWSER_URL_REJECTED``.

    The returned value is what the driver receives: scheme lower-cased and
    surrounding whitespace removed.  Fragments are preserved; credentials are
    preserved (they are not a local-protocol escape, and stripping them would
    silently change the target).
    """
    if not isinstance(url, str):
        raise _reject(url, "浏览器地址必须是字符串（navigation URL must be a string）")
    candidate = url.strip()
    if not candidate:
        raise _reject(url, "浏览器地址不能为空（empty navigation URL）")
    if len(candidate) > _MAX_URL_LENGTH:
        raise _reject(
            candidate[:128], "浏览器地址过长（navigation URL is too long）", length=len(candidate)
        )
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in candidate):
        raise _reject(
            candidate, "浏览器地址包含控制字符（navigation URL contains control characters）"
        )

    match = _SCHEME_RE.match(candidate)
    if match is None:
        raise _reject(candidate, "浏览器地址缺少 http(s) 协议（navigation URL has no scheme）")
    scheme = match.group(1).lower()
    if scheme in DANGEROUS_SCHEMES or scheme not in ALLOWED_NAVIGATION_SCHEMES:
        raise _reject(
            candidate,
            f"不允许导航到 {scheme}: 地址（navigation scheme is not allowed）",
            scheme=scheme,
        )
    if "\\" in candidate:
        raise _reject(candidate, "浏览器地址包含反斜杠（navigation URL contains a backslash）")

    try:
        parsed = urlsplit(candidate)
    except ValueError as exc:
        raise _reject(
            candidate, "浏览器地址无法解析（malformed navigation URL）", cause=exc
        ) from exc
    # Re-check after parsing: urlsplit normalises some inputs.
    if parsed.scheme.lower() != scheme:
        raise _reject(candidate, "浏览器地址协议不一致（navigation scheme changed while parsing）")
    hostname = parsed.hostname
    if not hostname:
        raise _reject(candidate, "浏览器地址缺少主机名（navigation URL has no host）")
    if any(char.isspace() for char in hostname) or any(char in hostname for char in "/\\"):
        raise _reject(candidate, "浏览器地址主机名非法（invalid navigation host）")
    try:
        parsed.port  # noqa: B018 - validates the port range and raises ValueError
    except ValueError as exc:
        raise _reject(
            candidate, "浏览器地址端口非法（invalid navigation port）", cause=exc
        ) from exc

    normalized = urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc,
            parsed.path,
            parsed.query,
            parsed.fragment,
        )
    )
    return normalized


def is_safe_navigation_url(url: object) -> bool:
    """Boolean probe (never raises); used by health/status surfaces."""
    try:
        normalize_navigation_url(url)
    except BrowserSessionError:
        return False
    return True


__all__ = [
    "ALLOWED_NAVIGATION_SCHEMES",
    "DANGEROUS_SCHEMES",
    "is_safe_navigation_url",
    "normalize_navigation_url",
]
