"""Password hashing for the local dashboard (stdlib only).

PBKDF2-HMAC-SHA256 with a per-password random salt, encoded in one versioned,
self-describing string::

    pbkdf2_sha256$<iterations>$<salt_b64url>$<digest_b64url>

Verification recomputes the digest from the parameters stored in the string and
compares it with :func:`hmac.compare_digest`, so it is constant-time with respect
to the expected digest. A missing hash still runs one full derivation before
returning ``False`` so "not configured" does not answer faster than "wrong
password".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

ALGORITHM = "pbkdf2_sha256"
DEFAULT_ITERATIONS = 210_000
MIN_PASSWORD_LENGTH = 8
_SALT_BYTES = 16
_KEY_BYTES = 32
_MAX_ITERATIONS = 10_000_000
_PARTS = 4
_DUMMY_SALT = b"\x00" * _SALT_BYTES
_DUMMY_DIGEST = bytes(_KEY_BYTES)


class WeakPasswordError(ValueError):
    """The candidate password does not meet the minimum policy."""


def password_strength_error(password: str) -> str | None:
    """Return a Chinese reason when *password* is unusable, else ``None``."""
    if not isinstance(password, str):
        return "密码必须是字符串"
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"密码至少需要 {MIN_PASSWORD_LENGTH} 个字符"
    if not password.strip():
        return "密码不能只包含空白字符"
    if password == password[0] * len(password):
        return "密码不能是同一个字符的重复"
    return None


def hash_password(password: str, *, iterations: int = DEFAULT_ITERATIONS) -> str:
    """Return the encoded hash of *password*; weak input raises :class:`WeakPasswordError`."""
    reason = password_strength_error(password)
    if reason is not None:
        raise WeakPasswordError(reason)
    if not 1 <= int(iterations) <= _MAX_ITERATIONS:
        raise ValueError("invalid PBKDF2 iteration count")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations),
                                 dklen=_KEY_BYTES)
    return "$".join((
        ALGORITHM,
        str(int(iterations)),
        _b64encode(salt),
        _b64encode(digest),
    ))


def verify_password(password: str, encoded: str | None) -> bool:
    """Constant-time verify; any malformed or missing *encoded* hash returns ``False``."""
    parsed = _parse(encoded)
    if parsed is None:
        _derivation(password, _DUMMY_SALT, DEFAULT_ITERATIONS, _KEY_BYTES)
        return False
    salt, expected, iterations = parsed
    actual = _derivation(password, salt, iterations, len(expected))
    return hmac.compare_digest(actual, expected)


def _parse(encoded: str | None) -> tuple[bytes, bytes, int] | None:
    if not encoded or not isinstance(encoded, str):
        return None
    parts = encoded.split("$")
    if len(parts) != _PARTS or parts[0] != ALGORITHM:
        return None
    try:
        iterations = int(parts[1])
    except (TypeError, ValueError):
        return None
    if not 1 <= iterations <= _MAX_ITERATIONS:
        return None
    try:
        salt = _b64decode(parts[2])
        digest = _b64decode(parts[3])
    except (ValueError, TypeError):
        return None
    if not salt or len(digest) != _KEY_BYTES:
        return None
    return salt, digest, iterations


def _derivation(password: str, salt: bytes, iterations: int, length: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt, iterations,
                               dklen=length)


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


__all__ = [
    "ALGORITHM",
    "DEFAULT_ITERATIONS",
    "MIN_PASSWORD_LENGTH",
    "WeakPasswordError",
    "hash_password",
    "password_strength_error",
    "verify_password",
]
