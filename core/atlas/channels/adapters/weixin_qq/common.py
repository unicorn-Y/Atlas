"""Shared helpers for the Weixin (WeChat) and QQBot channel adapters.

Everything here is transport-agnostic: bounded TTL dedupe for duplicate
callbacks, UTF-8-safe byte splitting (WeChat's customer-service text cap is
2048 **bytes**, not characters), WeChat callback signatures and small header /
timestamp utilities.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

_AT_PREFIX_RE = re.compile(r"^(?:@\S+\s*)+")
_AT_MENTION_RE = re.compile(r"@([^\s@,，:：]{1,80})")


def utf8_len(text: str) -> int:
    return len(str(text).encode("utf-8"))


def split_utf8_chunks(text: str, max_bytes: int) -> list[str]:
    """Split into pieces of at most *max_bytes* UTF-8 bytes, never cutting a character.

    Platforms that cap on bytes silently drop the tail of an over-long body
    (WeChat keeps the first 2048 bytes), so this splitter is the safe fallback
    after the character-based reply plan.
    """
    limit = max(1, int(max_bytes))
    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for char in str(text or ""):
        size = len(char.encode("utf-8"))
        if current and used + size > limit:
            chunks.append("".join(current))
            current, used = [], 0
        current.append(char)
        used += size
    if current:
        chunks.append("".join(current))
    return chunks or [""]


def sha1_signature(token: str, timestamp: str, nonce: str, extra: str = "") -> str:
    """WeChat callback signature: sha1 of the lexicographically sorted parts.

    Plaintext mode signs ``token/timestamp/nonce``; the encrypted envelope adds
    the ciphertext as a fourth part.  ``extra=""`` keeps the plaintext form
    (an empty fourth element would change the digest).
    """
    parts = [str(token), str(timestamp), str(nonce)]
    if extra:
        parts.append(str(extra))
    return hashlib.sha1("".join(sorted(parts)).encode("utf-8")).hexdigest()


def header_value(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup over a plain mapping."""
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def strip_at_mention(text: str) -> str:
    """Drop leading ``@Bot`` mentions that platforms prepend to group messages."""
    return _AT_PREFIX_RE.sub("", str(text or "").strip()).strip()


def extract_mentions(text: str) -> list[str]:
    """Unique ``@name`` mentions in *text* (order preserved)."""
    return list(dict.fromkeys(_AT_MENTION_RE.findall(str(text or ""))))


def parse_timestamp(value: Any) -> float:
    """QQ/WeChat timestamps: epoch seconds, epoch milliseconds, or ISO-8601."""
    if value is None or value == "":
        return time.time()
    if isinstance(value, (int, float)):
        stamp = float(value)
        return stamp / 1000.0 if stamp > 10_000_000_000 else stamp
    text = str(value).strip()
    if not text:
        return time.time()
    try:
        stamp = float(text)
    except ValueError:
        pass
    else:
        return stamp / 1000.0 if stamp > 10_000_000_000 else stamp
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return time.time()


def iso_now() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def json_loads_object(body: bytes | str) -> dict[str, Any] | None:
    """Parse a JSON object body, tolerating bytes and returning ``None`` on junk."""
    try:
        value = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class BoundedDedup:
    """Bounded LRU + TTL replay guard for inbound event ids.

    This is **per process**; the cross-restart, cross-process duplicate index is
    the gateway ingress queue (``channel+account+event_id`` unique).  The local
    guard only stops the platform's own retries from starting two turns before
    ingress sees them.
    """

    def __init__(
        self,
        *,
        max_entries: int = 4_096,
        ttl_seconds: float = 600.0,
        clock=time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._seen: OrderedDict[str, float] = OrderedDict()

    def claim(self, event_id: str) -> bool:
        """True on first sighting, ``False`` for a duplicate retry."""
        key = str(event_id or "").strip()
        if not key:
            return False
        now = float(self._clock())
        with self._lock:
            # Insertion order is chronological, so expired keys only sit at the front.
            while self._seen:
                _, oldest_at = next(iter(self._seen.items()))
                if now - oldest_at <= self.ttl_seconds:
                    break
                self._seen.popitem(last=False)
            if key in self._seen:
                return False
            self._seen[key] = now
            while len(self._seen) > self.max_entries:
                self._seen.popitem(last=False)
            return True

    def __len__(self) -> int:
        with self._lock:
            return len(self._seen)


__all__ = [
    "BoundedDedup",
    "extract_mentions",
    "header_value",
    "iso_now",
    "json_loads_object",
    "parse_timestamp",
    "sha1_signature",
    "split_utf8_chunks",
    "strip_at_mention",
    "utf8_len",
]
