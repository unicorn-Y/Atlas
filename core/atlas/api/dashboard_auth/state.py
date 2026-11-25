"""Persistent dashboard-auth state: password hash and HMAC signing secrets.

Layout under the caller-provided data root (default ``ATLAS_DATA_DIR``)::

    dashboard-auth/password.json   {"version", "algorithm", "password_hash", "updated_at"}
    dashboard-auth/secret.key      base64url 32-byte HMAC secret (mode 0600)
    dashboard-auth/secret.key.prev the previous secret after a rotation
    dashboard-auth/audit.jsonl     best-effort audit trail (no secrets)

Files are written with :func:`atlas.atomic_io.atomic_write_text`, which creates a
mode-0600 temp file in the same directory and renames it into place. Only the
salted hash is persisted; a plaintext password never reaches disk.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from typing import Any

from atlas.api.dashboard_auth import passwords
from atlas.atomic_io import atomic_write_text

AUTH_DIRECTORY = "dashboard-auth"
PASSWORD_FILE = "password.json"
SECRET_FILE = "secret.key"
PREVIOUS_SECRET_FILE = "secret.key.prev"
AUDIT_FILE = "audit.jsonl"
PASSWORD_FILE_VERSION = 1
SECRET_BYTES = 32
_MIN_SECRET_BYTES = 16


class AuthStateError(RuntimeError):
    """The auth state files exist but cannot be trusted (corrupt or unreadable)."""


class AuthState:
    """File-backed auth state for one data root."""

    def __init__(
        self,
        data_root: str | Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
        password_iterations: int = passwords.DEFAULT_ITERATIONS,
    ) -> None:
        self.root = Path(data_root) if data_root is not None else default_data_root()
        self._clock = clock
        self._password_iterations = int(password_iterations)
        self._secret_cache: dict[Path, tuple[tuple[int, int], bytes]] = {}
        self._lock = Lock()

    @property
    def auth_dir(self) -> Path:
        return self.root / AUTH_DIRECTORY

    @property
    def password_path(self) -> Path:
        return self.auth_dir / PASSWORD_FILE

    @property
    def secret_path(self) -> Path:
        return self.auth_dir / SECRET_FILE

    @property
    def previous_secret_path(self) -> Path:
        return self.auth_dir / PREVIOUS_SECRET_FILE

    @property
    def audit_path(self) -> Path:
        return self.auth_dir / AUDIT_FILE

    @property
    def configured(self) -> bool:
        """Whether a usable password hash is on disk."""
        return self.read_password_record() is not None

    def read_password_record(self) -> dict[str, Any] | None:
        try:
            raw = self.password_path.read_text(encoding="utf-8")
        except OSError:
            return None
        try:
            record = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(record, dict):
            return None
        encoded = record.get("password_hash")
        if not isinstance(encoded, str) or not encoded.startswith(passwords.ALGORITHM + "$"):
            return None
        return {
            "version": int(record.get("version") or 0),
            "algorithm": str(record.get("algorithm") or ""),
            "password_hash": encoded,
            "updated_at": record.get("updated_at"),
        }

    def set_password(self, password: str) -> dict[str, Any]:
        """Hash and persist *password*; weak input raises :class:`passwords.WeakPasswordError`."""
        encoded = passwords.hash_password(password, iterations=self._password_iterations)
        record = {
            "version": PASSWORD_FILE_VERSION,
            "algorithm": passwords.ALGORITHM,
            "password_hash": encoded,
            "updated_at": self._clock(),
        }
        atomic_write_text(
            self.password_path, json.dumps(record, ensure_ascii=False, indent=2) + "\n",
            mode=0o600, create_parents=True,
        )
        return record

    def verify_password(self, password: str) -> bool:
        """Constant-time verify against the persisted hash; missing hash still hashes."""
        record = self.read_password_record()
        encoded = record["password_hash"] if record else None
        return passwords.verify_password(password, encoded)

    def read_signature_secrets(self) -> tuple[bytes, ...]:
        """Current then previous signing secret; ``()`` when none is provisioned yet."""
        found: list[bytes] = []
        for path in (self.secret_path, self.previous_secret_path):
            secret = self._read_secret_cached(path)
            if secret is not None:
                found.append(secret)
        return tuple(found)

    def set_signature_secret(self) -> bytes:
        """Return the current secret, creating it on first use."""
        existing = self._read_secret_cached(self.secret_path)
        if existing is not None:
            return existing
        if self.secret_path.exists():
            raise AuthStateError(f"签名密钥文件损坏: {self.secret_path}")
        raw = secrets.token_bytes(SECRET_BYTES)
        self._write_secret(self.secret_path, raw)
        return raw

    def rotate_signature_secret(self) -> bytes:
        """Move the current secret to ``.prev`` and install a fresh one."""
        current = self._read_secret_cached(self.secret_path)
        if current is None:
            return self.set_signature_secret()
        self._write_secret(self.previous_secret_path, current)
        raw = secrets.token_bytes(SECRET_BYTES)
        self._write_secret(self.secret_path, raw)
        return raw

    def _write_secret(self, path: Path, raw: bytes) -> None:
        encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") + "\n"
        atomic_write_text(path, encoded, mode=0o600, create_parents=True)
        with self._lock:
            self._secret_cache.pop(path, None)

    def _read_secret_cached(self, path: Path) -> bytes | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        identity = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._secret_cache.get(path)
        if cached is not None and cached[0] == identity:
            return cached[1]
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not text:
            raise AuthStateError(f"签名密钥文件为空: {path}")
        raw = _decode_secret(text)
        if raw is None:
            raise AuthStateError(f"签名密钥文件格式无效: {path}")
        with self._lock:
            self._secret_cache[path] = (identity, raw)
        return raw


def default_data_root() -> Path:
    """``ATLAS_DATA_DIR`` when set, else Atlas's own project root."""
    configured = os.environ.get("ATLAS_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    from atlas.config import DATA_ROOT

    return DATA_ROOT


def _decode_secret(text: str) -> bytes | None:
    """Accept a hex string or base64url text; anything shorter than 16 bytes is refused."""
    candidates: list[bytes] = []
    is_hex = len(text) % 2 == 0 and all(character in "0123456789abcdefABCDEF" for character in text)
    if is_hex:
        try:
            candidates.append(bytes.fromhex(text))
        except ValueError:
            pass
    padding = "=" * (-len(text) % 4)
    try:
        candidates.append(base64.urlsafe_b64decode(text + padding))
    except (binascii.Error, ValueError):
        pass
    for candidate in candidates:
        if len(candidate) >= _MIN_SECRET_BYTES:
            return candidate
    return None


__all__ = [
    "AUTH_DIRECTORY",
    "AUDIT_FILE",
    "AuthState",
    "AuthStateError",
    "PASSWORD_FILE",
    "SECRET_FILE",
    "default_data_root",
]
