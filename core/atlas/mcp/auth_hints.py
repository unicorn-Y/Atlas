"""Shared classification and redaction for MCP authorization failures.

Both the startup bridge and the management router turn a failed connection into
an ``mcp.oauth.required`` hint. The classifier must not match a bare ``401``
inside a port (``127.0.0.1:4010``) or a request id, and the hint must never
forward upstream headers or tokens. This module owns one regex and one scrub
call so the two call sites cannot drift.
"""

from __future__ import annotations

import re
from urllib.parse import quote

__all__ = ["looks_like_auth_failure", "oauth_paths", "scrubbed_detail"]

#: Status codes only as standalone tokens, never as a substring of a port/id.
_AUTH_STATUS = re.compile(r"\b(401|403)\b")
_AUTH_MARKERS = (
    "authoriz",
    "unauthorized",
    "oauth",
    "credential",
    "bearer token",
    "www-authenticate",
)


def looks_like_auth_failure(value: object) -> bool:
    """True when text names an authorization failure, not a random status digit."""
    text = str(value or "").casefold()
    if not text:
        return False
    if _AUTH_STATUS.search(text) is not None:
        return True
    return any(marker in text for marker in _AUTH_MARKERS)


def scrubbed_detail(value: object, *, limit: int = 500) -> str:
    """Redact known secrets and header material before a frame leaves the process."""
    text = str(value or "")[: max(1, int(limit))]
    try:
        from atlas.secrets_store import scrub

        scrubbed = scrub(text)
    except (ImportError, OSError, ValueError, TypeError, RuntimeError):
        return text
    return scrubbed if isinstance(scrubbed, str) else text


def oauth_paths(server_name: str) -> tuple[str, str]:
    """URL-encoded authorize/status paths for one (possibly non-simple) name."""
    safe_name = quote(str(server_name or ""), safe="")
    return (
        f"/api/mcp/servers/{safe_name}/oauth/authorize",
        f"/api/mcp/servers/{safe_name}/oauth/status",
    )