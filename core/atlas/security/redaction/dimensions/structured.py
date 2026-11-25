"""Structure-aware, fail-closed secret redaction for dict/list payloads.

``redact_structured`` walks a JSON-shaped value and redacts every string leaf,
while a mapping field whose NAME is credential-bearing is masked outright —
the value under ``password`` / ``api_key`` / ``authorization`` is a secret
whatever it looks like, so a short human password is not left readable. The
walk is depth-bounded and fails closed: a payload it cannot finish becomes a
``[redaction-unverified]`` marker instead of leaking.
"""

from __future__ import annotations

import json
from typing import Any

_MASK = "***"
_SENTINEL = "[redaction-unverified]"
_MAX_DEPTH = 320
_DEPTH_MARKER = "[redacted: nesting limit]"

# Field names that are credential-bearing by themselves (not merely containing a
# credential word): the values are masked whatever their shape.
_STRONG_FIELD_NAMES = frozenset({
    "authorization", "proxy-authorization", "cookie", "set-cookie",
    "password", "passwd", "passphrase", "secret", "token",
    "api_key", "apikey", "api-key", "access_token", "refresh_token", "id_token",
    "auth_token", "bearer", "client_secret", "private_key", "key_material",
    "credentials", "credential", "secret_value", "raw_secret", "secret_input",
})


def _is_sensitive_key(key: object) -> bool:
    from atlas.security.redaction.engine import is_secret_field_name
    if not isinstance(key, str):
        return False
    folded = key.strip().casefold()
    return folded in _STRONG_FIELD_NAMES or is_secret_field_name(key)


def _already_masked(value: Any) -> bool:
    if isinstance(value, str):
        text = value.strip()
        return text == _MASK or text.startswith("«redacted") or text.startswith("[REDACTED")
    return False


def _redact_leaf(value: str) -> str:
    from atlas.security.redaction.engine import redact_for_egress
    return redact_for_egress(value)


def _walk(value: Any, depth: int) -> Any:
    if depth > _MAX_DEPTH:
        return _DEPTH_MARKER
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            safe_key = _redact_leaf(key) if isinstance(key, str) else key
            if _is_sensitive_key(key):
                out[safe_key] = _MASK if not _already_masked(item) else item
            else:
                out[safe_key] = _walk(item, depth + 1)
        return out
    if isinstance(value, list):
        return [_walk(item, depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(_walk(item, depth + 1) for item in value)
    if isinstance(value, str):
        return _redact_leaf(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (bytes, bytearray)):
        return _MASK
    return _redact_leaf(str(value))


def redact_structured(payload: Any) -> Any:
    """Redact a JSON-shaped payload: string leaves through the egress scrub, sensitive
    field names masked outright. Fails closed with a sentinel when the walk raises."""
    try:
        return _walk(payload, 0)
    except Exception:  # health: the boundary never returns raw input on an internal error
        if isinstance(payload, dict):
            return {"_redaction": _SENTINEL}
        if isinstance(payload, (list, tuple)):
            return [_SENTINEL]
        return _SENTINEL


def is_settled(payload: Any) -> bool:
    """True when serializing *payload* and re-scrubbing it changes nothing (test/verification aid)."""
    try:
        serialized = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return False
    from atlas.security.redaction.engine import redact_for_egress
    return redact_for_egress(serialized) == serialized


__all__ = ["is_settled", "redact_structured"]