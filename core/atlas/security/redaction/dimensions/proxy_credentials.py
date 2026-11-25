"""Proxy credential masking: proxy URL userinfo and proxy-token assignments.

A sandbox or egress proxy is configured as ``HTTPS_PROXY=http://user:pass@proxy:8080``
or ``proxy = "socks5://user:pass@host:1080"``. The userinfo is a live credential
for the hop, so an egress text that echoes the environment must not carry it.
The rule is context-bound on purpose: a plain ``https://user:pass@host`` URL is
left untouched because OAuth-callback / magic-link flows deliberately pass
userinfo through, while proxy context (a ``*PROXY`` assignment or a host named
``proxy``) is unambiguous.

Also masks a registered proxy token by exact value (the sandbox tokens minted by
``atlas.engine.agent.proxy_sources`` are opaque and carry no vendor prefix).
"""

from __future__ import annotations

import re
import threading

_PROXY_URL_RE = re.compile(
    r"(?i)\b((?:https?|socks(?:4a?|5h?)?)://)([^/\s:@\"'<>]+):([^/\s@\"'<>]+)@"
)
_PROXY_CONTEXT_RE = re.compile(r"(?i)proxy")
_PROXY_ASSIGN_RE = re.compile(
    r"(?im)(?P<key>\b(?:[A-Za-z0-9_]*proxy[A-Za-z0-9_]*)\s*=\s*[\"']?)(?P<value>[^\s\"']+)"
)

_TOKEN_LOCK = threading.Lock()
_TOKEN_VALUES: dict = {}  # exact registered proxy token -> None (bounded)
_TOKEN_MAX = 32


def register_proxy_credential(value) -> None:
    """Register an exact proxy/sandbox token so every later egress scrub masks it."""
    if not isinstance(value, str) or len(value) < 8:
        return
    with _TOKEN_LOCK:
        _TOKEN_VALUES.pop(value, None)
        _TOKEN_VALUES[value] = None
        while len(_TOKEN_VALUES) > _TOKEN_MAX:
            del _TOKEN_VALUES[next(iter(_TOKEN_VALUES))]


def clear_proxy_credentials() -> None:
    with _TOKEN_LOCK:
        _TOKEN_VALUES.clear()


def _mask_url_userinfo(text: str) -> str:
    def _sub(m: re.Match) -> str:
        # Proxy context: a ``*proxy*`` assignment just before the URL, or a host that
        # names the proxy (``curl -x http://u:p@proxy.local:8080``).
        before = m.string[max(0, m.start() - 96):m.start()]
        if not _PROXY_CONTEXT_RE.search(before) and not _PROXY_CONTEXT_RE.search(m.group(0)):
            return m.group(0)
        return f"{m.group(1)}***:***@"
    return _PROXY_URL_RE.sub(_sub, text)


def _mask_proxy_assignment(m: re.Match) -> str:
    value = m.group("value")
    if "@" not in value:
        return m.group(0)
    masked = _mask_url_userinfo(value)
    return m.group("key") + masked if masked != value else m.group(0)


def redact_proxy_credentials(text: str) -> str:
    """Mask proxy URL userinfo and registered proxy tokens in *text*."""
    if not isinstance(text, str) or not text:
        return text
    if "proxy" in text.lower():
        text = _mask_url_userinfo(text)
        text = _PROXY_ASSIGN_RE.sub(_mask_proxy_assignment, text)
    with _TOKEN_LOCK:
        values = sorted(_TOKEN_VALUES, key=len, reverse=True)
    for value in values:
        if value in text:
            text = text.replace(value, "«redacted:proxy-token»")
    return text


__all__ = [
    "clear_proxy_credentials",
    "redact_proxy_credentials",
    "register_proxy_credential",
]