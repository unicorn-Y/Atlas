"""Opaque, request-bound continuation cursors for session query pages.

The token carries no session content. It binds an offset to a normalized query,
provider instance, result scope, and corpus generation so callers can reject a
cursor after filters change, a process restarts, or the indexed corpus advances.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from typing import Any

CURSOR_VERSION = 1
MAX_CURSOR_CHARS = 4096


class SessionCursorError(ValueError):
    """Invalid or stale session query continuation token."""

    def __init__(self, message: str, code: str = "SESSION_QUERY_INVALID_CURSOR") -> None:
        super().__init__(message)
        self.code = code


def request_fingerprint(request: Mapping[str, Any]) -> str:
    """Return a stable SHA-256 identity for a normalized query request."""
    try:
        canonical = json.dumps(
            request, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ValueError("session query request must contain canonical JSON values") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def encode_cursor(
    *, instance: str, scope: str, request: Mapping[str, Any], generation: str, offset: int,
) -> str:
    """Encode the continuation offset for one exact query view."""
    _validate_context(instance, scope, generation)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("cursor offset must be a non-negative integer")
    return _encode_payload({
        "version": CURSOR_VERSION,
        "instance": instance,
        "scope": scope,
        "fingerprint": request_fingerprint(request),
        "generation": generation,
        "offset": offset,
    })


def decode_cursor(
    cursor: str, *, instance: str, scope: str, request: Mapping[str, Any], generation: str,
) -> int:
    """Validate a cursor against the active query and return its continuation offset."""
    _validate_context(instance, scope, generation)
    payload = _decode_payload(
        cursor, instance=instance, scope=scope, request=request, generation=generation,
    )
    offset = payload.get("offset")
    if not _valid_offset(offset):
        raise SessionCursorError("cursor does not belong to this normalized query")
    return offset


def encode_compound_cursor(
    *, instance: str, scope: str, term: str, session: str, limit: int,
    generation: str, offsets: Mapping[str, int],
) -> str:
    """Encode named offsets bound to the exact term, session, scope, and page limit.

    This supports legacy pages whose continuation position spans multiple axes,
    such as section index plus character offset. The plain integer cursor API
    remains available for single-axis query pages.
    """
    _validate_compound_context(instance, scope, term, session, limit, generation)
    normalized_offsets = _normalize_offsets(offsets)
    request = {"term": term, "session": session, "limit": limit}
    return _encode_payload({
        "version": CURSOR_VERSION,
        "instance": instance,
        "scope": scope,
        "fingerprint": request_fingerprint(request),
        "generation": generation,
        "offset": normalized_offsets,
    })


def decode_compound_cursor(
    cursor: str, *, instance: str, scope: str, term: str, session: str, limit: int,
    generation: str,
) -> dict[str, int]:
    """Validate a compound cursor and return its named, non-negative offsets."""
    _validate_compound_context(instance, scope, term, session, limit, generation)
    request = {"term": term, "session": session, "limit": limit}
    payload = _decode_payload(
        cursor, instance=instance, scope=scope, request=request, generation=generation,
    )
    try:
        return _normalize_offsets(payload.get("offset"))
    except ValueError as exc:
        raise SessionCursorError("cursor does not belong to this normalized query") from exc


def _encode_payload(payload: Mapping[str, Any]) -> str:
    encoded = base64.urlsafe_b64encode(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
    ).decode("ascii").rstrip("=")
    if len(encoded) > MAX_CURSOR_CHARS:
        raise ValueError("session query cursor exceeds the size limit")
    return encoded


def _decode_payload(
    cursor: str, *, instance: str, scope: str, request: Mapping[str, Any], generation: str,
) -> dict[str, Any]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > MAX_CURSOR_CHARS:
        raise SessionCursorError("session query cursor is invalid")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SessionCursorError("session query cursor is invalid") from exc
    if not isinstance(payload, dict):
        raise SessionCursorError("session query cursor is invalid")
    fingerprint = request_fingerprint(request)
    if (
        payload.get("version") != CURSOR_VERSION
        or payload.get("instance") != instance
        or payload.get("scope") != scope
        or not hmac.compare_digest(str(payload.get("fingerprint", "")), fingerprint)
    ):
        raise SessionCursorError("cursor does not belong to this normalized query")
    if payload.get("generation") != generation:
        raise SessionCursorError(
            "session query cursor is stale because the relevant corpus changed",
            "SESSION_QUERY_STALE_CURSOR",
        )
    return payload


def _valid_offset(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _normalize_offsets(offsets: Any) -> dict[str, int]:
    if not isinstance(offsets, Mapping) or not offsets:
        raise ValueError("cursor offsets must be a non-empty mapping")
    normalized: dict[str, int] = {}
    for name, offset in offsets.items():
        if not isinstance(name, str) or not name or not _valid_offset(offset):
            raise ValueError("cursor offsets must have non-empty names and non-negative integer values")
        normalized[name] = offset
    return normalized


def _validate_compound_context(
    instance: str, scope: str, term: str, session: str, limit: int, generation: str,
) -> None:
    _validate_context(instance, scope, generation)
    if not isinstance(term, str) or not isinstance(session, str) or not session:
        raise ValueError("cursor term and session must be text, and session must be non-empty")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("cursor limit must be a positive integer")


def next_cursor(
    *, instance: str, scope: str, request: Mapping[str, Any], generation: str,
    offset: int, has_more: bool,
) -> str | None:
    """Return the next-page cursor only when a lookahead row proves more results exist."""
    return encode_cursor(
        instance=instance, scope=scope, request=request, generation=generation, offset=offset,
    ) if has_more else None


def _validate_context(instance: str, scope: str, generation: str) -> None:
    if not all(isinstance(value, str) and value for value in (instance, scope, generation)):
        raise ValueError("cursor instance, scope, and generation must be non-empty text")


__all__ = [
    "CURSOR_VERSION", "MAX_CURSOR_CHARS", "SessionCursorError", "decode_compound_cursor",
    "decode_cursor", "encode_compound_cursor", "encode_cursor", "next_cursor",
    "request_fingerprint",
]
