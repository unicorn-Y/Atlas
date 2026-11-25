"""Exact-version dependency discovery from the repository's own lock files.

Only *exact* pins are auditable: an OSV query names one ecosystem, one package and
one version, so a range such as ``>=2`` has no single subject. Atlas locks both
halves of its supply chain — ``core/uv.lock`` (PyPI) and the npm
``package-lock.json`` files — and this module reads those, nothing else. No venv,
plugin or MCP scan is performed: the shipped artifact is what the lock file says,
and scanning the developer's environment instead would report packages the user
never runs.
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass
from pathlib import Path

#: uv lock file, relative to the repository root.
PYPI_LOCKFILE = "core/uv.lock"
#: npm lock files, in precedence order; the first hit for a name+version wins.
NPM_LOCKFILES: tuple[str, ...] = ("frontend/package-lock.json", "package-lock.json")

__all__ = [
    "NPM_LOCKFILES",
    "PYPI_LOCKFILE",
    "LockedDependency",
    "discover_dependencies",
    "normalize_version",
    "package_key",
]


@dataclass(frozen=True)
class LockedDependency:
    """One (ecosystem, name, version) triple found in a lock file."""

    ecosystem: str
    name: str
    version: str
    lockfile: str

    @property
    def key(self) -> str:
        """Snapshot index key: ``ecosystem|lowercase-name|version``."""
        return package_key(self.ecosystem, self.name, self.version)

    def as_dict(self) -> dict[str, str]:
        """The four public fields, for report rendering."""
        return {
            "ecosystem": self.ecosystem,
            "name": self.name,
            "version": self.version,
            "lockfile": self.lockfile,
        }


def normalize_version(value: object) -> str:
    """Strip surrounding whitespace and a leading ``=``/``v`` marker.

    Lock files spell versions inconsistently (``=1.2.3``, ``v1.2.3``, ``1.2.3``);
    OSV only matches the bare form. The leading-character strip is kept exactly as
    the original implementation had it, because snapshot keys written by an older
    Atlas must keep matching.
    """
    return str(value or "").strip().lstrip("=v")


def package_key(ecosystem: str, name: str, version: str) -> str:
    """Snapshot index key for one dependency."""
    return "|".join((ecosystem, name.lower(), version))


def _pypi_dependencies(root: Path) -> list[LockedDependency]:
    lock = root / PYPI_LOCKFILE
    if not lock.is_file():
        return []
    try:
        data = tomllib.loads(lock.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError):
        return []
    rows = data.get("package", [])
    if not isinstance(rows, list):
        return []
    found: list[LockedDependency] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name, version = str(row.get("name") or ""), normalize_version(row.get("version"))
        if name and version:
            found.append(LockedDependency("PyPI", name, version, PYPI_LOCKFILE))
    return found


def _npm_dependencies(root: Path, relative: str) -> list[LockedDependency]:
    path = root / relative
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    if not isinstance(data, dict):
        return []
    packages = data.get("packages")
    if not isinstance(packages, dict):
        return []
    found: list[LockedDependency] = []
    for location, row in packages.items():
        if not location or not isinstance(row, dict):
            continue
        name = str(row.get("name") or location.rsplit("node_modules/", 1)[-1])
        version = normalize_version(row.get("version"))
        if name and version:
            found.append(LockedDependency("npm", name, version, relative))
    return found


def discover_dependencies(root: Path) -> tuple[LockedDependency, ...]:
    """Every exactly pinned dependency under ``root``, first occurrence winning.

    Deduplication is by ``ecosystem|lowercase-name|version`` so the same package
    declared by two lock files is audited once, attributed to the file that
    declared it first (PyPI lock, then frontend lock, then root lock).
    """
    root = Path(root)
    found: dict[str, LockedDependency] = {}
    for dependency in (*_pypi_dependencies(root), *(
        row for relative in NPM_LOCKFILES for row in _npm_dependencies(root, relative)
    )):
        found.setdefault(dependency.key, dependency)
    return tuple(found.values())
