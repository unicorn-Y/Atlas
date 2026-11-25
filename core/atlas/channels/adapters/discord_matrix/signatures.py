"""Discord interaction signature verification and webhook redelivery guard.

Discord signs every HTTP interaction delivery with Ed25519: the
``X-Signature-Ed25519`` header carries a hex signature over
``X-Signature-Timestamp + raw_body`` and the application's public key is shown
in the developer portal.  Verification fails closed: malformed hex, wrong key
length, a signature of the wrong size, a stale timestamp and a bad signature
all return ``False`` instead of raising, so the HTTP route can answer 401.

:class:`InteractionDedup` is only a bounded in-process re-delivery guard.
Cross-process/restart dedupe is owned by :mod:`atlas.channels.ingress` (the
``channel+account+event_id`` unique index plus its completion tombstones);
this set merely stops Discord's short retry window from dispatching the same
interaction twice.
"""

from __future__ import annotations

import hmac
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)

#: Discord interaction signature headers.
DISCORD_SIGNATURE_HEADER = "x-signature-ed25519"
DISCORD_TIMESTAMP_HEADER = "x-signature-timestamp"
#: Reject deliveries older/newer than this many seconds (replay window).
DISCORD_SIGNATURE_TOLERANCE_SECONDS = 300.0
DEFAULT_DEDUP_ENTRIES = 2_048
DEFAULT_DEDUP_TTL_SECONDS = 900.0


def _normalize_timestamp(value: Any) -> float | None:
    """Parse a seconds (or millisecond) timestamp; ``None`` when unparseable."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        stamp = float(text)
    except (TypeError, ValueError):
        return None
    if stamp != stamp or stamp in (float("inf"), float("-inf")):  # NaN / infinity
        return None
    if stamp > 10_000_000_000:  # milliseconds since the epoch
        stamp /= 1000.0
    return stamp


def verify_interaction_signature(
    public_key_hex: str,
    signature_hex: str,
    timestamp: Any,
    body: bytes | str,
    *,
    now: float | None = None,
    tolerance: float = DISCORD_SIGNATURE_TOLERANCE_SECONDS,
) -> bool:
    """Validate one Discord interaction request (good signature, fresh timestamp).

    ``public_key_hex``/``signature_hex`` are Discord's hex-encoded Ed25519 keys
    (32 and 64 bytes).  The timestamp must be within *tolerance* seconds of
    *now* so a captured delivery cannot be replayed.  Any malformed input is a
    plain ``False`` — this helper never raises on attacker-controlled data.
    """
    key_hex = str(public_key_hex or "").strip()
    signature_hex_value = str(signature_hex or "").strip()
    timestamp_text = str(timestamp or "").strip()
    if not key_hex or not signature_hex_value or not timestamp_text:
        return False
    stamp = _normalize_timestamp(timestamp_text)
    if stamp is None:
        return False
    current = time.time() if now is None else float(now)
    if abs(current - stamp) > float(tolerance):
        return False

    lowered = signature_hex_value.lower()
    try:
        key_bytes = bytes.fromhex(key_hex)
        signature = bytes.fromhex(lowered)
    except ValueError:
        return False
    if len(key_bytes) != 32 or len(signature) != 64:
        return False

    raw = body if isinstance(body, bytes) else str(body or "").encode("utf-8")
    # Discord signs the exact timestamp header string followed by the raw body.
    signed_payload = timestamp_text.encode("utf-8") + raw
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        logger.warning("Discord interaction verification requires cryptography")
        return False
    try:
        Ed25519PublicKey.from_public_bytes(key_bytes).verify(signature, signed_payload)
    except InvalidSignature:
        return False
    except (TypeError, ValueError):
        return False
    # Constant-time canonical-form check of the supplied hex against the bytes
    # actually verified; the Ed25519 verifier compares digests internally.
    return hmac.compare_digest(signature.hex(), lowered)


class InteractionDedup:
    """Bounded TTL set for Discord webhook redeliveries (in-process only).

    Discord retries an interaction when the endpoint is slow or the response is
    lost.  ``claim(interaction_id)`` returns ``True`` only for the first
    sighting inside ``ttl_seconds``; the oldest entry is evicted when
    ``max_entries`` is exceeded.  Durable dedupe across processes is the
    gateway ingress queue's unique index, not this class.
    """

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_DEDUP_ENTRIES,
        ttl_seconds: float = DEFAULT_DEDUP_TTL_SECONDS,
        clock=time.monotonic,
    ) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._seen: dict[str, float] = {}

    def claim(self, interaction_id: str) -> bool:
        """Return ``True`` for the first sighting of *interaction_id* in the window."""
        identifier = str(interaction_id or "").strip()
        if not identifier:
            return False
        now = float(self._clock())
        if self._seen:
            self._seen = {
                key: stamp
                for key, stamp in self._seen.items()
                if now - stamp <= self.ttl_seconds
            }
        if identifier in self._seen:
            return False
        self._seen[identifier] = now
        while len(self._seen) > self.max_entries:
            self._seen.pop(next(iter(self._seen)))
        return True

    def __len__(self) -> int:
        return len(self._seen)


def interaction_dedup(**kwargs: Any) -> InteractionDedup:
    """Build an :class:`InteractionDedup` (short factory name used by callers)."""
    return InteractionDedup(**kwargs)


__all__ = [
    "DEFAULT_DEDUP_ENTRIES",
    "DEFAULT_DEDUP_TTL_SECONDS",
    "DISCORD_SIGNATURE_HEADER",
    "DISCORD_SIGNATURE_TOLERANCE_SECONDS",
    "DISCORD_TIMESTAMP_HEADER",
    "InteractionDedup",
    "interaction_dedup",
    "verify_interaction_signature",
]
