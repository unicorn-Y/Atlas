"""Published-version facts, read from npm packument/version JSON without I/O.

DSH's ``packages/boot/plugin-manager/src/versions.ts`` derives, from ``pnpm
view`` answers, the published versions newer than an installed one and the
fields that decide whether a version can replace an installed bundle:
``peerDependencies``, ``deprecated`` and ``dsh`` (whose ``bundle`` object marks
a DSH plugin bundle).

This module holds the same answers for Atlas. It is pure: callers pass already
parsed registry JSON, and nothing here performs network access, reads
credentials, or mutates its input.

Version strings follow SemVer 2.0.0 precedence. ``packaging.version`` is not
used because npm versions are not PEP 440 (``1.0.0-beta.1`` is valid SemVer but
not a PEP 440 version); the small parser below is the npm-dialect subset npm
actually publishes.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: Fields DSH reads from a version listing (kept for parity/documentation).
VERSION_LIST_FIELDS = ("versions", "time", "dist-tags")

#: Fields this module returns for one published version.
VERSION_FACTS_FIELDS = ("peerDependencies", "deprecated", "dsh")

# SemVer 2.0.0, with the leading ``v``/``=`` that node-semver also accepts.
# Numeric prerelease identifiers may not carry leading zeroes; build metadata
# may, and never takes part in precedence.
_SEMVER_RE = re.compile(
    r"^[v=]?"
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


@dataclass(frozen=True)
class _Version:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] | None

    @property
    def key(self) -> tuple[Any, ...]:
        """Comparable SemVer precedence key (build metadata is dropped)."""
        if self.prerelease is None:
            # A release outranks every prerelease of the same x.y.z.
            return (self.major, self.minor, self.patch, 1)
        identifiers = tuple(
            (0, int(part)) if part.isdigit() else (1, part)
            for part in self.prerelease
        )
        return (self.major, self.minor, self.patch, 0, identifiers)


def _parse_version(value: Any) -> _Version | None:
    if not isinstance(value, str):
        return None
    match = _SEMVER_RE.match(value.strip())
    if match is None:
        return None
    prerelease = match.group(4)
    return _Version(
        major=int(match.group(1)),
        minor=int(match.group(2)),
        patch=int(match.group(3)),
        prerelease=tuple(prerelease.split(".")) if prerelease else None,
    )


def is_valid_version(value: Any) -> bool:
    """Whether ``value`` is a SemVer string (leading ``v``/``=`` accepted)."""
    return _parse_version(value) is not None


def is_prerelease(value: str) -> bool:
    """Whether a valid SemVer string carries a prerelease suffix.

    Raises ``ValueError`` for a version that is not SemVer, so a malformed
    input cannot be mistaken for a stable release.
    """
    parsed = _parse_version(value)
    if parsed is None:
        raise ValueError(f"not a valid semver version: {value!r}")
    return parsed.prerelease is not None


def newer_versions(
    current: str,
    available: Iterable[str] | str | Mapping[str, Any],
    *,
    include_prerelease: bool = True,
) -> list[str]:
    """The published versions strictly newer than ``current``, ascending.

    SemVer precedence decides "newer"; build metadata is ignored, so
    ``1.0.0+build`` is not newer than ``1.0.0``. Entries in ``available`` that
    are not SemVer strings are skipped, matching DSH's ``semver.valid`` filter;
    a non-SemVer ``current`` raises ``ValueError`` rather than silently
    returning a misleading list.

    ``available`` may be a plain iterable, a single string (pnpm prints a
    one-version package that way), or a DSH-style answer object whose
    ``"versions"`` field holds either shape. ``include_prerelease=False``
    drops prerelease entries, parity with DSH's ``prerelease`` flag being
    available to a caller that wants it.
    """
    current_parsed = _parse_version(current)
    if current_parsed is None:
        raise ValueError(f"current is not a valid semver version: {current!r}")
    source: Any = available
    if isinstance(source, Mapping) and "versions" in source:
        source = source["versions"]
    items: list[Any]
    if isinstance(source, str):
        items = [source]
    else:
        try:
            items = list(source)
        except TypeError as exc:
            raise ValueError("available must be an iterable of version strings") from exc

    found: list[tuple[tuple[Any, ...], str]] = []
    for item in items:
        parsed = _parse_version(item)
        if parsed is None or parsed.key <= current_parsed.key:
            continue
        if not include_prerelease and parsed.prerelease is not None:
            continue
        found.append((parsed.key, item))
    # ``sorted`` is stable, so versions with equal precedence (equal except
    # for build metadata) keep their packument order.
    found.sort(key=lambda entry: entry[0])
    return [version for _, version in found]


def _record_of(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    return None


def _highest_version(versions: Mapping[str, Any]) -> str | None:
    """The highest stable version key, falling back to prereleases."""
    stable: list[tuple[tuple[Any, ...], str]] = []
    any_valid: list[tuple[tuple[Any, ...], str]] = []
    for name in versions:
        if not isinstance(name, str):
            continue
        parsed = _parse_version(name)
        if parsed is None:
            continue
        any_valid.append((parsed.key, name))
        if parsed.prerelease is None:
            stable.append((parsed.key, name))
    candidates = stable or any_valid
    if not candidates:
        return None
    return max(candidates, key=lambda entry: entry[0])[1]


def _select_manifest(
    metadata: Any, version: str | None,
) -> tuple[str | None, Mapping[str, Any]]:
    """Resolve a packument (or accept a bare version object) to one manifest."""
    record = _record_of(metadata)
    if record is None:
        raise ValueError("metadata must be a JSON object (packument or version manifest)")

    versions = record.get("versions")
    if isinstance(versions, Mapping):
        if version is not None:
            if not isinstance(version, str):
                raise ValueError("version must be a string")
            manifest = versions.get(version)
            if not isinstance(manifest, Mapping):
                raise ValueError(f"packument has no version {version!r}")
            return version, manifest
        tags = record.get("dist-tags")
        latest = tags.get("latest") if isinstance(tags, Mapping) else None
        if isinstance(latest, str) and isinstance(versions.get(latest), Mapping):
            return latest, versions[latest]
        selected = _highest_version(versions)
        if selected is None or not isinstance(versions.get(selected), Mapping):
            raise ValueError("packument contains no usable published version")
        return selected, versions[selected]

    if versions is not None and not isinstance(versions, Mapping):
        raise ValueError("packument versions must be an object keyed by version")
    # A bare version object (the shape of ``npm view <name>@<version> --json``).
    declared = record.get("version")
    selected = declared if isinstance(declared, str) and declared else version
    return selected, record


def select_version(metadata: Any, *, version: str | None = None) -> str:
    """The version ``version_facts`` would read from ``metadata``."""
    selected, _ = _select_manifest(metadata, version)
    if selected is None:
        raise ValueError("metadata names no version")
    return selected


def _facts_of_manifest(manifest: Mapping[str, Any]) -> dict[str, Any]:
    peer = manifest.get("peerDependencies")
    peer_facts = (
        {key: value for key, value in peer.items()
         if isinstance(key, str) and isinstance(value, str)}
        if isinstance(peer, Mapping) else {}
    )

    deprecated: str | bool
    raw_deprecated = manifest.get("deprecated")
    if isinstance(raw_deprecated, str):
        deprecated = raw_deprecated if raw_deprecated.strip() else False
    elif raw_deprecated is True:
        deprecated = True
    else:
        # ``false``, ``null``, a number, or any other shape is "not deprecated".
        deprecated = False

    dsh = manifest.get("dsh")
    return {
        "peerDependencies": peer_facts,
        "deprecated": deprecated,
        "dsh": dict(dsh) if isinstance(dsh, Mapping) else {},
    }


def version_facts(metadata: Any, *, version: str | None = None) -> dict[str, Any]:
    """Extract the fields that decide whether a version can replace a bundle.

    ``metadata`` is either a packument (``{"versions": {...}, "dist-tags":
    {...}}``) or one version manifest. For a packument, ``version`` selects the
    entry; without it ``dist-tags.latest`` wins, then the highest published
    version. Missing or malformed fields are normalized:

    - ``peerDependencies``: object of string ranges, otherwise ``{}``;
      non-string entries are dropped.
    - ``deprecated``: the non-empty message string, ``True`` for a bare
      boolean, otherwise ``False``.
    - ``dsh``: the metadata object (DSH treats an object ``dsh.bundle`` as the
      bundle marker), otherwise ``{}``.

    A non-object ``metadata`` or a malformed packument raises ``ValueError``;
    no network is touched and nothing from the process environment is read.
    """
    _, manifest = _select_manifest(metadata, version)
    return _facts_of_manifest(manifest)
