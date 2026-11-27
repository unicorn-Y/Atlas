"""Vault backends: a small key/value contract over external credential stores.

``VaultBackend`` is the storage surface a vault-aware tool needs:

``get(name) -> str | None``
    The secret, or None when absent. Values are registered with the redaction
    registries before they are returned.
``set(name, value)``
    Store/update a value (optional capability; read-only backends raise).
``delete(name) -> bool``
    Remove a value; True when it is gone.
``list_names() -> list[str]``
    The names this backend can enumerate (metadata only, never values).

Built-ins: ``EnvVaultBackend`` (a prefixed environment namespace),
``FileVaultBackend`` (JSON with atomic writes and tightened permissions),
``KeychainVaultBackend`` (OS keyring, optional dependency), and
``CustomVaultBackendRegistry`` for extension-provided stores.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

from atlas.security.secret_sources._memory import remember_secret

logger = logging.getLogger(__name__)

__all__ = [
    "CUSTOM_VAULT_BACKENDS",
    "CustomVaultBackendRegistry",
    "EnvVaultBackend",
    "FileVaultBackend",
    "KeychainVaultBackend",
    "VaultBackend",
    "VaultBackendReadOnly",
    "VaultCorruptedError",
    "resolve_vault_secret",
]


class VaultBackendReadOnly(PermissionError):
    """Raised by a read-only backend's ``set``/``delete``."""


class VaultCorruptedError(ValueError):
    """Raised when an existing file vault cannot be safely decoded."""


@runtime_checkable
class VaultBackend(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> bool: ...

    def list_names(self) -> list[str]: ...


def _validate_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("vault entry name must be a non-empty string")
    if any(ch in name for ch in ("\x00", "\r", "\n")):
        raise ValueError("vault entry name contains a control character")
    return name


def _secure_file(path: Path, mode: int) -> None:
    """Best-effort 0600: POSIX honours the mode; Windows only maps the read-only bit, so the
    directory ACL remains the real boundary there (documented, not pretended)."""
    try:
        os.chmod(path, mode)
    except OSError:
        logger.debug("could not tighten permissions on %s", path, exc_info=True)


def _fsync_dir(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class EnvVaultBackend:
    """A prefixed environment namespace as a vault (read/write, process-local).

    Writes are visible to child processes but do not survive the process; use it
    for ephemeral, injected credentials, not for persistence.
    """

    kind = "env"

    def __init__(self, prefix: str = "ATLAS_VAULT_", environ: Mapping[str, str] | None = None):
        self.prefix = prefix
        self._environ = environ

    def _env(self):
        return self._environ if self._environ is not None else os.environ

    def get(self, name: str) -> str | None:
        name = _validate_name(name)
        value = self._env().get(self.prefix + name)
        if value:
            remember_secret(value)
            return value
        return None

    def set(self, name: str, value: str) -> None:
        name = _validate_name(name)
        if not isinstance(value, str):
            raise TypeError("vault value must be a string")
        remember_secret(value)
        self._env()[self.prefix + name] = value

    def delete(self, name: str) -> bool:
        name = _validate_name(name)
        env = self._env()
        existed = self.prefix + name in env
        env.pop(self.prefix + name, None)
        return existed

    def list_names(self) -> list[str]:
        return sorted(k[len(self.prefix):] for k in self._env() if k.startswith(self.prefix))


class FileVaultBackend:
    """A JSON object of named secrets with atomic, permission-tightened writes.

    Every write goes to a temporary file in the target directory, is fsynced,
    and replaces the target with ``os.replace``; a crash can therefore leave the
    old file or the new file, never a torn JSON document. POSIX mode is 0600.
    """

    kind = "file"

    def __init__(self, path: str | os.PathLike[str], *, mode: int = 0o600):
        self.path = Path(path).expanduser()
        self.mode = mode

    def _read(self) -> dict[str, str]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            self._backup_corrupt_file()
            raise VaultCorruptedError(f"vault file {self.path} is unreadable or invalid") from exc
        if not isinstance(raw, dict):
            self._backup_corrupt_file()
            raise VaultCorruptedError(f"vault file {self.path} must contain a JSON object")
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}

    def _backup_corrupt_file(self) -> None:
        """Best-effort preserve the original bytes before refusing a write."""
        if not self.path.exists():
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        backup = self.path.with_name(f"{self.path.name}.corrupt.{stamp}.bak")
        try:
            shutil.copy2(self.path, backup)
            _secure_file(backup, 0o600)
        except OSError:
            logger.warning("could not back up corrupt vault file %s", self.path, exc_info=True)

    def _write(self, values: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent))
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(values, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            _secure_file(tmp, self.mode)
            os.replace(tmp, self.path)
            _secure_file(self.path, self.mode)
            _fsync_dir(self.path.parent)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get(self, name: str) -> str | None:
        name = _validate_name(name)
        value = self._read().get(name)
        if value:
            remember_secret(value)
            return value
        return None

    def set(self, name: str, value: str) -> None:
        name = _validate_name(name)
        if not isinstance(value, str):
            raise TypeError("vault value must be a string")
        values = self._read()
        values[name] = value
        self._write(values)
        remember_secret(value)

    def delete(self, name: str) -> bool:
        name = _validate_name(name)
        values = self._read()
        if name not in values:
            return False
        del values[name]
        self._write(values)
        return True

    def list_names(self) -> list[str]:
        return sorted(self._read())

    def available(self) -> bool:
        try:
            return self.path.parent.exists()
        except OSError:
            return False


class KeychainVaultBackend:
    """The OS credential store via the optional ``keyring`` package.

    A missing dependency or unusable backend makes every operation a no-op (get
    returns None, set raises ``VaultBackendReadOnly``); it is never a hard
    dependency. ``keyring`` cannot enumerate entries, so ``list_names`` returns
    the names the caller declared as known.
    """

    kind = "keyring"

    def __init__(self, service: str = "atlas", known_names: tuple[str, ...] = ()):
        self.service = service
        self._known_names = tuple(known_names)
        self._module: Any = None
        self._checked = False

    def _keyring(self):
        if self._checked:
            return self._module
        self._checked = True
        try:
            import keyring
            backend = keyring.get_keyring()
            self._module = keyring if getattr(backend, "priority", 0) > 0 else None
        except Exception:  # health: backend discovery runs third-party entry points
            self._module = None
        return self._module

    def available(self) -> bool:
        return self._keyring() is not None

    def get(self, name: str) -> str | None:
        name = _validate_name(name)
        module = self._keyring()
        if module is None:
            return None
        try:
            value = module.get_password(self.service, name)
        except Exception:  # health: a locked/dismissed keychain raises backend-specific types
            return None
        if value:
            remember_secret(value)
            return value
        return None

    def set(self, name: str, value: str) -> None:
        name = _validate_name(name)
        module = self._keyring()
        if module is None:
            raise VaultBackendReadOnly("no OS keychain is available in this session")
        if not isinstance(value, str):
            raise TypeError("vault value must be a string")
        module.set_password(self.service, name, value)
        remember_secret(value)

    def delete(self, name: str) -> bool:
        name = _validate_name(name)
        module = self._keyring()
        if module is None:
            return False
        try:
            module.delete_password(self.service, name)
        except Exception:  # health: a missing entry raises a backend-specific error
            return self.get(name) is None
        return self.get(name) is None

    def list_names(self) -> list[str]:
        return list(self._known_names)


class CustomVaultBackendRegistry:
    """A name→backend registry for stores supplied by extensions or tests."""

    def __init__(self) -> None:
        self._backends: dict[str, VaultBackend] = {}

    def register(self, name: str, backend: VaultBackend, *, replace: bool = False) -> bool:
        if not isinstance(name, str) or not name.strip():
            return False
        if not all(callable(getattr(backend, attr, None)) for attr in ("get", "set", "delete", "list_names")):
            logger.warning("refusing vault backend %r: incomplete contract", name)
            return False
        if name in self._backends and not replace:
            return False
        self._backends[name] = backend
        return True

    def unregister(self, name: str) -> bool:
        return self._backends.pop(name, None) is not None

    def get_backend(self, name: str) -> VaultBackend | None:
        return self._backends.get(name)

    def list_names(self) -> list[str]:
        return sorted(self._backends)

    def clear(self) -> None:
        self._backends.clear()


CUSTOM_VAULT_BACKENDS = CustomVaultBackendRegistry()


def resolve_vault_secret(backend: VaultBackend, name: str) -> str | None:
    """Read *name* from *backend* and register the value for egress redaction.

    The registration also covers a custom backend whose own ``get`` does not call
    the built-in helper.
    """
    value = backend.get(name)
    if value:
        remember_secret(value)
        return value
    return None
