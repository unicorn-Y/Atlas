"""Structured failures shared by forge providers, the review queue and the HTTP surface.

The codes mirror the DSH forge failure vocabulary (``not-found``, ``unauthenticated``,
``too-large``, ``stale``, ``rate-limited``, ``unsupported``, ``unavailable``) and add the
queue-only blocking states PACK-48 needs (``empty_content``, ``busy``, ``conflict``).
Every code maps to one HTTP status so routers never invent their own mapping.
"""
from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any


class ForgeErrorCode(StrEnum):
    """One machine-readable forge failure reason."""

    NOT_FOUND = "not_found"
    UNAUTHENTICATED = "unauthenticated"
    TOO_LARGE = "too_large"
    STALE = "stale"
    RATE_LIMITED = "rate_limited"
    UNSUPPORTED = "unsupported"
    UNAVAILABLE = "unavailable"
    INVALID_INPUT = "invalid_input"
    EMPTY_CONTENT = "empty_content"
    BUSY = "busy"
    CONFLICT = "conflict"
    CONFIRMATION_REQUIRED = "confirmation_required"
    NOT_CONFIGURED = "not_configured"
    UNKNOWN = "unknown"


_STATUS_BY_CODE: dict[ForgeErrorCode, int] = {
    ForgeErrorCode.NOT_FOUND: 404,
    ForgeErrorCode.UNAUTHENTICATED: 401,
    ForgeErrorCode.TOO_LARGE: 413,
    ForgeErrorCode.STALE: 409,
    ForgeErrorCode.RATE_LIMITED: 429,
    ForgeErrorCode.UNSUPPORTED: 501,
    ForgeErrorCode.UNAVAILABLE: 503,
    ForgeErrorCode.INVALID_INPUT: 422,
    ForgeErrorCode.EMPTY_CONTENT: 422,
    ForgeErrorCode.BUSY: 409,
    ForgeErrorCode.CONFLICT: 409,
    ForgeErrorCode.CONFIRMATION_REQUIRED: 403,
    ForgeErrorCode.NOT_CONFIGURED: 503,
    ForgeErrorCode.UNKNOWN: 502,
}


class ForgeError(Exception):
    """A forge failure carrying a stable code, message and optional details."""

    def __init__(
        self,
        code: ForgeErrorCode | str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
        retryable: bool = False,
        status_code: int | None = None,
    ) -> None:
        try:
            resolved = code if isinstance(code, ForgeErrorCode) else ForgeErrorCode(str(code))
        except ValueError:
            resolved = ForgeErrorCode.UNAVAILABLE
        self.code = resolved
        self.message = str(message or resolved.value)
        self.details = dict(details or {})
        self.retryable = bool(retryable)
        self.status_code = int(status_code or _STATUS_BY_CODE[resolved])
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe body used by every router and test."""
        body: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            body["details"] = self.details
        return body

    def __str__(self) -> str:  # pragma: no cover - Exception already formats the message
        return f"{self.code.value}: {self.message}"


def error_from_http(
    status: int,
    operation: str,
    *,
    message: str | None = None,
    details: Mapping[str, Any] | None = None,
) -> ForgeError:
    """Map one non-2xx host response onto the stable forge code set."""
    status = int(status)
    if status in (401, 403):
        code = ForgeErrorCode.UNAUTHENTICATED
    elif status == 404:
        code = ForgeErrorCode.NOT_FOUND
    elif status == 409:
        code = ForgeErrorCode.CONFLICT
    elif status in (413, 414):
        code = ForgeErrorCode.TOO_LARGE
    elif status == 429:
        code = ForgeErrorCode.RATE_LIMITED
    elif status in (400, 405, 415, 422):
        code = ForgeErrorCode.INVALID_INPUT
    elif 300 <= status < 400:
        # A redirect would leave the configured base URL; refuse it instead of following it.
        code = ForgeErrorCode.UNAVAILABLE
    else:
        code = ForgeErrorCode.UNAVAILABLE
    payload = dict(details or {})
    payload.setdefault("operation", operation)
    payload.setdefault("status", status)
    final_message = message or f"{operation} failed with HTTP {status}"
    return ForgeError(code, final_message, details=payload,
                      retryable=code in (ForgeErrorCode.RATE_LIMITED, ForgeErrorCode.UNAVAILABLE))
