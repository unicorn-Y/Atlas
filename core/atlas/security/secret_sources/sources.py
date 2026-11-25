"""External secret sources: a narrow read-only contract plus built-in backends.

A secret source resolves a credential from somewhere outside the process —
an environment prefix, a JSON/dotenv file, the OS keyring, or a custom provider
registered by an extension. The contract is deliberately small and synchronous:

``get(name) -> str | None``
    The credential, or None when this source does not know *name*. Values are
    registered with the redaction registries on the way out.
``names() -> list[str]``
    The names this source can resolve (empty when it cannot enumerate).
``describe() -> dict``
    Metadata only, never a value.

``register_secret_source`` / ``get_secret`` / ``load_secret_sources_from_config``
are the orchestration surface. The default configuration is empty: no source is
registered or probed unless the profile opts in.
"""

from __future__ import annotations

import json
import logging
import os
import re
import stat
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from atlas.security.secret_sources._memory import remember_secret

logger = logging.getLogger(__name__)

__all__ = [
    "CustomSecretSource",
    "EnvSecretSource",
    "FileSecretSource",
    "KeyringSecretSource",
    "SecretSource",
    "clear_secret_sources",
    "describe_secret_sources",
    "get_secret",
    "load_secret_sources_from_config",
    "register_secret_source",
    "secret_source_names",
    "unregister_secret_source",
]


@runtime_checkable
class SecretSource(Protocol):
    """One external credential provider (read-only, synchronous, non-prompting)."""

    def get(self, name: str) -> str | None: ...

    def names(self) -> list[str]: ...

    def describe(self) -> dict: ...


_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*)$")


def _dotenv_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        quote = value[0]
        inner = value[1:-1]
        return inner.replace("\\n", "\n") if quote == '"' else inner
    # An unquoted value ends at an inline comment introduced by whitespace + '#'.
    return re.split(r"\s+#", value, maxsplit=1)[0].strip()


def _parse_dotenv(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE_RE.match(line)
        if m:
            values[m.group(1)] = _dotenv_value(m.group(2))
    return values


def _warn_insecure_mode(path: Path) -> None:
    """Warn when a secret file is group/other readable. Compatibility: the read still happens."""
    if os.name == "nt":
        return
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if mode & 0o077:
        logger.warning(
            "secret file %s is readable by group/other (mode %o); tighten it to 0600",
            path, mode,
        )


class EnvSecretSource:
    """Credentials carried in the process environment under a dedicated prefix.

    ``EnvSecretSource(prefix="ATLAS_SECRET_")`` exposes ``ATLAS_SECRET_<NAME>`` as
    the logical name ``<NAME>``. The prefix keeps the source from claiming every
    unrelated environment variable.
    """

    kind = "env"

    def __init__(self, prefix: str = "ATLAS_SECRET_", environ: Mapping[str, str] | None = None):
        self.prefix = prefix
        self._environ = environ

    def _env(self) -> Mapping[str, str]:
        return self._environ if self._environ is not None else os.environ

    def get(self, name: str) -> str | None:
        if not isinstance(name, str) or not name:
            return None
        key = name if name.startswith(self.prefix) else self.prefix + name
        value = self._env().get(key)
        if value:
            remember_secret(value)
            return value
        return None

    def names(self) -> list[str]:
        return sorted(
            key[len(self.prefix):] for key in self._env()
            if key.startswith(self.prefix) and len(key) > len(self.prefix)
        )

    def describe(self) -> dict:
        return {"kind": self.kind, "prefix": self.prefix, "names": len(self.names())}

    def available(self) -> bool:
        return True


class FileSecretSource:
    """A JSON object or dotenv file of named credentials.

    ``format="json"`` expects ``{"NAME": "value"}``; ``format="dotenv"`` parses
    ``NAME=value`` lines (``export`` and quotes supported). The file is re-read
    when its mtime/size changes, so an external manager's drop-in file is picked
    up without a restart. Permissions are checked and warned about, not enforced:
    an existing 0644 file still works for compatibility.
    """

    kind = "file"

    def __init__(self, path: str | os.PathLike[str], format: str = "json"):
        self.path = Path(path).expanduser()
        self.format = "dotenv" if format in {"dotenv", "env"} else "json"
        self._cache_key: tuple[int, int] | None = None
        self._cache: dict[str, str] = {}

    def available(self) -> bool:
        try:
            return self.path.is_file()
        except OSError:
            return False

    def _load(self) -> dict[str, str]:
        try:
            st = self.path.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            return {}
        if self._cache_key == key:
            return self._cache
        _warn_insecure_mode(self.path)
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except OSError:
            return {}
        values: dict[str, str] = {}
        if self.format == "json":
            try:
                raw = json.loads(text)
            except ValueError:
                raw = {}
            if isinstance(raw, dict):
                values = {str(k): str(v) for k, v in raw.items() if isinstance(v, (str, int, float))}
        else:
            values = _parse_dotenv(text)
        self._cache_key, self._cache = key, values
        return values

    def get(self, name: str) -> str | None:
        if not isinstance(name, str) or not name:
            return None
        value = self._load().get(name)
        if value:
            remember_secret(value)
            return value
        return None

    def names(self) -> list[str]:
        return sorted(self._load())

    def describe(self) -> dict:
        return {
            "kind": self.kind, "path": str(self.path), "format": self.format,
            "available": self.available(), "names": len(self._load()),
        }


class KeyringSecretSource:
    """Credentials in the OS credential store, via the optional ``keyring`` package.

    Missing dependency or no usable backend never raises: ``available()`` is
    False and every read returns None. An OS keychain cannot enumerate its
    entries, so ``names()`` only returns what the caller declared in
    ``known_names``.
    """

    kind = "keyring"

    def __init__(self, service: str = "atlas", known_names: Sequence[str] = ()):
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
            if getattr(backend, "priority", 0) <= 0:
                self._module = None
            else:
                self._module = keyring
        except Exception:  # health: keyring discovery runs third-party entry points
            self._module = None
        return self._module

    def available(self) -> bool:
        return self._keyring() is not None

    def get(self, name: str) -> str | None:
        module = self._keyring()
        if module is None or not isinstance(name, str) or not name:
            return None
        try:
            value = module.get_password(self.service, name)
        except Exception:  # health: a locked/dismissed keychain raises backend-specific types
            return None
        if value:
            remember_secret(value)
            return value
        return None

    def names(self) -> list[str]:
        return list(self._known_names)

    def describe(self) -> dict:
        return {"kind": self.kind, "service": self.service, "available": self.available(),
                "names": len(self._known_names)}


class CustomSecretSource:
    """A caller-supplied source: a name→value mapping and/or a resolver callable."""

    kind = "custom"

    def __init__(self, name: str, values: Mapping[str, str] | None = None,
                 loader: Callable[[str], str | None] | None = None):
        self.name = name
        self._values = {str(k): str(v) for k, v in (values or {}).items()}
        self._loader = loader

    def get(self, name: str) -> str | None:
        if name in self._values:
            remember_secret(self._values[name])
            return self._values[name]
        if self._loader is not None:
            try:
                value = self._loader(name)
            except Exception:  # health: a custom resolver must not break the chain
                return None
            if value is not None:
                remember_secret(value)
                return value
        return None

    def names(self) -> list[str]:
        return sorted(self._values)

    def describe(self) -> dict:
        return {"kind": self.kind, "name": self.name, "names": len(self._values)}


# ---------------------------------------------------------------------------
# Registry + orchestration
# ---------------------------------------------------------------------------

_SOURCES: dict[str, SecretSource] = {}


def _valid_source(source: object) -> bool:
    return all(callable(getattr(source, attr, None)) for attr in ("get", "names", "describe"))


def register_secret_source(source: SecretSource, *, name: str | None = None,
                           replace: bool = False) -> bool:
    """Register *source*; True on success. Invalid objects are refused, never raised on."""
    if not _valid_source(source):
        logger.warning("refusing secret source %r: it does not implement get/names/describe", source)
        return False
    key = str(name or getattr(source, "name", "") or getattr(source, "kind", "") or "")
    if not key:
        logger.warning("refusing secret source %r: no name", source)
        return False
    if key in _SOURCES and not replace:
        logger.warning("secret source %r already registered", key)
        return False
    _SOURCES[key] = source
    return True


def unregister_secret_source(name: str) -> bool:
    """Drop a source; also unregisters the exact values it handed out."""
    removed = _SOURCES.pop(name, None) is not None
    if removed:
        try:
            from atlas.security.redaction.values import clear_secret_source_values
            clear_secret_source_values()
        except Exception:  # health: teardown is best-effort
            pass
    return removed


def clear_secret_sources() -> None:
    """Drop every registered source (tests/teardown)."""
    _SOURCES.clear()
    try:
        from atlas.security.redaction.values import clear_secret_source_values
        clear_secret_source_values()
    except Exception:  # health: teardown is best-effort
        pass


def secret_source_names() -> list[str]:
    return list(_SOURCES)


def describe_secret_sources() -> list[dict]:
    """Metadata for every registered source; no value is ever included."""
    out = []
    for key, source in _SOURCES.items():
        try:
            meta = dict(source.describe())
        except Exception:  # health: a broken describe must not break status
            meta = {"kind": getattr(source, "kind", "unknown")}
        meta.setdefault("name", key)
        out.append(meta)
    return out


def get_secret(name: str, default: str | None = None) -> str | None:
    """First non-empty value from the registered sources, in registration order."""
    if not isinstance(name, str) or not name:
        return default
    for source in list(_SOURCES.values()):
        try:
            value = source.get(name)
        except Exception:  # health: one broken source must not block the chain
            continue
        if value:
            remember_secret(value)
            return value
    return default


def _make_source(spec: Mapping[str, Any]) -> SecretSource | None:
    kind = str(spec.get("type") or spec.get("kind") or "").strip().lower()
    if kind == "env":
        return EnvSecretSource(prefix=str(spec.get("prefix") or "ATLAS_SECRET_"))
    if kind in {"file", "json", "dotenv"}:
        raw_path = spec.get("path")
        if not raw_path:
            logger.warning("secret source file entry has no path")
            return None
        fmt = str(spec.get("format") or ("dotenv" if kind == "dotenv" else "json"))
        return FileSecretSource(str(Path(str(raw_path)).expanduser()), format=fmt)
    if kind == "keyring":
        return KeyringSecretSource(service=str(spec.get("service") or "atlas"))
    if kind == "custom":
        values = spec.get("values")
        return CustomSecretSource(
            str(spec.get("name") or "custom"),
            values=values if isinstance(values, Mapping) else None,
        )
    logger.warning("unknown secret source type %r", kind)
    return None


def _config_specs(config: Mapping[str, Any] | None = None) -> list[Mapping[str, Any]]:
    raw_env = os.environ.get("ATLAS_SECRET_SOURCES")
    if raw_env:
        try:
            parsed = json.loads(raw_env)
        except ValueError:
            parsed = None
        if isinstance(parsed, list):
            return [entry for entry in parsed if isinstance(entry, Mapping)]
    if config is None:
        try:
            from atlas.engine.config import load_config_readonly
            config = load_config_readonly()
        except Exception:  # health: an unreadable config means "no configured sources"
            config = {}
    section = (config or {}).get("security") or {}
    specs = section.get("secret_sources") if isinstance(section, Mapping) else None
    return [entry for entry in specs if isinstance(entry, Mapping)] if isinstance(specs, list) else []


def load_secret_sources_from_config(config: Mapping[str, Any] | None = None) -> list[str]:
    """Register the sources a profile configured; returns the registry keys added.

    Configuration comes from ``security.secret_sources`` in config.yaml or the
    ``ATLAS_SECRET_SOURCES`` JSON env var (a list of objects with ``type`` plus
    type-specific fields). The default is empty: nothing is registered, so no
    external manager is ever probed without an explicit opt-in.
    """
    added: list[str] = []
    for index, spec in enumerate(_config_specs(config)):
        source = _make_source(spec)
        if source is None:
            continue
        key = str(spec.get("name") or f"{getattr(source, 'kind', 'source')}_{index}")
        if register_secret_source(source, name=key, replace=True):
            added.append(key)
    return added