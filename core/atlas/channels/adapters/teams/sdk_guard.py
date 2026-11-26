"""Import guard for the optional ``microsoft_teams`` SDK.

The Microsoft Teams SDK calls ``load_dotenv(find_dotenv(usecwd=True))`` at
import time, which mutates process-global ``os.environ`` from whatever
``.env`` happens to sit in the current working directory.  Atlas owns its own
configuration, so the SDK is imported behind :func:`isolate_dotenv`: a no-op
``dotenv`` module is injected into ``sys.modules`` (or the already-imported
real module is temporarily neutered), the SDK is imported lazily, and the
original module table is restored afterwards.  Nothing here ever writes
``os.environ``.

:func:`teams_sdk_available` only probes with ``importlib.util.find_spec`` — it
must never import the package, because importing is the side effect we are
guarding against.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import logging
import os
import sys
import types
from collections.abc import Iterator
from contextlib import contextmanager

logger = logging.getLogger(__name__)

_SDK_MODULE = "microsoft_teams"
_CACHED_SDK: types.ModuleType | None = None


def _spec_exists(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        # A namespace-package parent or a test stub without ``__spec__``.
        return name in sys.modules


def teams_sdk_available() -> bool:
    """True when ``microsoft_teams`` is importable; never imports it."""
    return _spec_exists(_SDK_MODULE)


def _noop_load_dotenv(*args, **kwargs) -> bool:
    return False


def _noop_find_dotenv(*args, **kwargs) -> str:
    return ""


def _noop_dotenv_values(*args, **kwargs) -> dict[str, str]:
    return {}


@contextmanager
def isolate_dotenv() -> Iterator[None]:
    """Make ``dotenv.load_dotenv`` a no-op for the duration of the block."""
    existing = sys.modules.get("dotenv")
    if existing is not None:
        had_load = hasattr(existing, "load_dotenv")
        had_find = hasattr(existing, "find_dotenv")
        original_load = getattr(existing, "load_dotenv", None)
        original_find = getattr(existing, "find_dotenv", None)
        existing.load_dotenv = _noop_load_dotenv  # type: ignore[attr-defined]
        existing.find_dotenv = _noop_find_dotenv  # type: ignore[attr-defined]
        try:
            yield
        finally:
            if had_load:
                existing.load_dotenv = original_load  # type: ignore[attr-defined]
            else:
                delattr(existing, "load_dotenv")
            if had_find:
                existing.find_dotenv = original_find  # type: ignore[attr-defined]
            else:
                delattr(existing, "find_dotenv")
        return
    stub = types.ModuleType("dotenv")
    stub.load_dotenv = _noop_load_dotenv  # type: ignore[attr-defined]
    stub.find_dotenv = _noop_find_dotenv  # type: ignore[attr-defined]
    stub.dotenv_values = _noop_dotenv_values  # type: ignore[attr-defined]
    sys.modules["dotenv"] = stub
    try:
        yield
    finally:
        if sys.modules.get("dotenv") is stub:
            del sys.modules["dotenv"]


def load_teams_sdk() -> types.ModuleType | None:
    """Import (once) and return the Teams SDK behind the dotenv guard."""
    global _CACHED_SDK
    if _CACHED_SDK is not None:
        return _CACHED_SDK
    if not teams_sdk_available():
        return None
    with isolate_dotenv():
        module = importlib.import_module(_SDK_MODULE)
    _CACHED_SDK = module
    logger.debug("[teams] imported %s behind a dotenv no-op", _SDK_MODULE)
    return module


def reset_sdk_cache() -> None:
    """Forget the cached SDK module (tests that swap ``sys.path`` between cases)."""
    global _CACHED_SDK
    _CACHED_SDK = None


def env_snapshot() -> dict[str, str]:
    """Plain copy of ``os.environ`` for before/after comparisons."""
    return dict(os.environ)


def env_fingerprint() -> str:
    """Stable digest of the process environment (detects any mutation)."""
    digest = hashlib.sha256()
    for key in sorted(os.environ):
        digest.update(key.encode("utf-8", errors="replace"))
        digest.update(b"\x00")
        digest.update(str(os.environ.get(key, "")).encode("utf-8", errors="replace"))
        digest.update(b"\x1f")
    return digest.hexdigest()


def env_diff(before: dict[str, str], after: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Keys whose value was added/removed/changed between two snapshots."""
    changed: dict[str, tuple[str, str]] = {}
    for key in set(before) | set(after):
        old, new = before.get(key, "<absent>"), after.get(key, "<absent>")
        if old != new:
            changed[key] = (old, new)
    return changed


__all__ = [
    "env_diff",
    "env_fingerprint",
    "env_snapshot",
    "isolate_dotenv",
    "load_teams_sdk",
    "reset_sdk_cache",
    "teams_sdk_available",
]
