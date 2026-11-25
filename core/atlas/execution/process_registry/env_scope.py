"""Environment-scope snapshots for spawned background processes.

A process record must say which environment it ran under without copying
credentials into a checkpoint file.  :func:`environment_scope` therefore keeps
only an allowlist of non-secret keys (and the ``ATLAS_`` prefix), so a ledger or
checkpoint entry stays diagnostic rather than sensitive.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

__all__ = [
    "DEFAULT_ALLOWED_KEYS",
    "DEFAULT_ALLOWED_PREFIXES",
    "environment_scope",
    "is_secret_key",
    "merge_environment",
]

DEFAULT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "COMSPEC",
        "WINDIR",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "VIRTUAL_ENV",
        "SHELL",
        "PWD",
    }
)

DEFAULT_ALLOWED_PREFIXES: tuple[str, ...] = ("ATLAS_",)

_SECRET_SUFFIXES = ("_API_KEY", "_TOKEN", "_SECRET", "_PASSWORD", "_CREDENTIALS", "_KEY")


def is_secret_key(key: str) -> bool:
    """Whether ``key`` names a credential that must never enter a snapshot."""
    return key.upper().endswith(_SECRET_SUFFIXES)


def environment_scope(
    env: Mapping[str, object],
    *,
    allow_keys: Iterable[str] | None = None,
    allow_prefixes: Iterable[str] | None = None,
) -> dict[str, str]:
    """Return the non-secret allowlisted subset of ``env``.

    Values are coerced with ``str`` because Windows environments mix types in
    callers' dicts; a scope entry is informational, never replayed as-is.
    """
    keys = DEFAULT_ALLOWED_KEYS if allow_keys is None else frozenset(allow_keys)
    prefixes = DEFAULT_ALLOWED_PREFIXES if allow_prefixes is None else tuple(allow_prefixes)
    scope: dict[str, str] = {}
    for key, value in env.items():
        name = str(key)
        if is_secret_key(name):
            continue
        if name in keys or (prefixes and name.startswith(prefixes)):
            scope[name] = str(value)
    return scope


def merge_environment(
    base: Mapping[str, object] | None,
    extra: Mapping[str, object] | None,
) -> dict[str, str]:
    """Overlay ``extra`` on ``base`` with string keys and values (Popen's contract)."""
    merged = {str(key): str(value) for key, value in (base or {}).items()}
    merged.update({str(key): str(value) for key, value in (extra or {}).items()})
    return merged
