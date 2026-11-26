"""HPACK-21 — Discord Ed25519 interaction signatures and the redelivery guard."""

from __future__ import annotations

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from atlas.channels.adapters.discord_matrix.signatures import (
    DISCORD_SIGNATURE_TOLERANCE_SECONDS,
    InteractionDedup,
    interaction_dedup,
    verify_interaction_signature,
)

pytestmark = pytest.mark.unit

NOW = 1_700_000_000.0


def _keypair() -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    public_hex = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()
    return private, public_hex


def _sign(private: Ed25519PrivateKey, timestamp: str, body: bytes) -> str:
    # Discord signs "timestamp header string + raw body" with the application key.
    return private.sign(str(timestamp).encode("utf-8") + body).hex()


def test_ed25519_valid_signature() -> None:
    private, public_hex = _keypair()
    body = b'{"type": 1}'
    signature = _sign(private, str(int(NOW)), body)
    assert verify_interaction_signature(
        public_hex, signature, str(int(NOW)), body, now=NOW
    )


def test_ed25519_wrong_body_signature_and_key() -> None:
    private, public_hex = _keypair()
    other_private, other_public = _keypair()
    body = b'{"id": "1", "type": 2}'
    signature = _sign(private, str(int(NOW)), body)
    assert not verify_interaction_signature(
        public_hex, signature, str(int(NOW)), b'{"id": "1", "type": 3}', now=NOW
    )
    assert not verify_interaction_signature(
        public_hex, _sign(other_private, str(int(NOW)), body), str(int(NOW)), body, now=NOW
    )
    assert not verify_interaction_signature(
        other_public, signature, str(int(NOW)), body, now=NOW
    )


def test_ed25519_stale_and_future_timestamps() -> None:
    private, public_hex = _keypair()
    body = b"{}"
    signature = _sign(private, str(int(NOW)), body)
    tolerance = DISCORD_SIGNATURE_TOLERANCE_SECONDS
    assert not verify_interaction_signature(
        public_hex, signature, str(int(NOW)), body, now=NOW + tolerance + 1
    )
    assert not verify_interaction_signature(
        public_hex, signature, str(int(NOW)), body, now=NOW - tolerance - 1
    )
    assert verify_interaction_signature(
        public_hex, signature, str(int(NOW)), body, now=NOW + tolerance
    )


def test_ed25519_millisecond_timestamp_accepted() -> None:
    private, public_hex = _keypair()
    body = b"ping"
    signature = _sign(private, str(int(NOW * 1000)), body)
    assert verify_interaction_signature(
        public_hex, signature, str(int(NOW * 1000)), body, now=NOW
    )


@pytest.mark.parametrize(
    ("public_key", "signature", "timestamp", "body"),
    [
        ("", "", "1700000000", b"{}"),
        ("zz-not-hex", "00" * 64, "1700000000", b"{}"),
        ("00" * 31, "00" * 64, "1700000000", b"{}"),
        ("00" * 32, "00" * 63, "1700000000", b"{}"),
        ("00" * 32, "zz" * 64, "1700000000", b"{}"),
        ("00" * 32, "00" * 64, "not-a-number", b"{}"),
        ("00" * 32, "00" * 64, "", b"{}"),
        ("00" * 32, "", "1700000000", b"{}"),
    ],
)
def test_ed25519_malformed_inputs_return_false(
    public_key: str, signature: str, timestamp: str, body: bytes
) -> None:
    assert not verify_interaction_signature(
        public_key, signature, timestamp, body, now=NOW
    )


def test_interaction_dedup_ttl_and_eviction() -> None:
    clock = [0.0]
    dedup = InteractionDedup(
        max_entries=2, ttl_seconds=10.0, clock=lambda: clock[0]
    )
    assert dedup.claim("a")
    assert not dedup.claim("a")
    clock[0] = 5.0
    assert dedup.claim("b")
    assert dedup.claim("c")  # evicts "a" (oldest)
    assert dedup.claim("a")
    clock[0] = 30.0
    assert dedup.claim("a")  # every prior entry is now past the TTL
    assert len(dedup) == 1


def test_interaction_dedup_factory_and_empty_ids() -> None:
    dedup = interaction_dedup(max_entries=4)
    assert isinstance(dedup, InteractionDedup)
    assert not dedup.claim("")
    assert dedup.claim("id-1")
