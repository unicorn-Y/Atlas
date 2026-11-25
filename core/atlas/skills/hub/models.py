"""Skills Hub data models, exceptions and shared path/content validators.

This package is an engine only: it ships no built-in skill catalog and no
pre-authored skill content.  Source adapters discover skills at runtime and the
installer treats every downloaded byte as untrusted.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

TRUST_LEVELS = ("official", "verified", "community", "unknown")
TRUST_RANK = {"official": 3, "verified": 2, "community": 1, "unknown": 0}

_RESERVED_WINDOWS_NAMES = frozenset({
    "con", "prn", "aux", "nul",
    "com1", "com2", "com3", "com4", "com5", "com6", "com7", "com8", "com9",
    "lpt1", "lpt2", "lpt3", "lpt4", "lpt5", "lpt6", "lpt7", "lpt8", "lpt9",
})
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def validate_skill_id(skill_id: str) -> str:
    """Reject empty, absolute, traversal and scheme-like source skill ids."""
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError("skill id must be a non-empty string")
    if len(skill_id) > 500 or skill_id != skill_id.strip():
        raise ValueError(f"unsafe skill id: {skill_id!r}")
    if "\\" in skill_id or _CONTROL_CHARS.search(skill_id) is not None:
        raise ValueError(f"unsafe skill id: {skill_id!r}")
    lowered = skill_id.casefold()
    if "://" in lowered or lowered.startswith("file:"):
        raise ValueError(f"unsafe skill id: {skill_id!r}")
    candidates = (skill_id, unquote(skill_id))
    for candidate in candidates:
        if candidate.startswith("/") or ":" in candidate:
            raise ValueError(f"unsafe skill id: {skill_id!r}")
        parts = candidate.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError(f"unsafe skill id: {skill_id!r}")
    return skill_id


def validate_rel_path(path: str) -> str:
    """Validate one POSIX bundle path before any disk write."""
    if not isinstance(path, str) or not path:
        raise ValueError("bundle path must be a non-empty string")
    if path != path.strip() or len(path) > 1000:
        raise ValueError(f"unsafe bundle path: {path!r}")
    if "\\" in path or _CONTROL_CHARS.search(path) is not None:
        raise ValueError(f"unsafe bundle path: {path!r}")
    if path.startswith("/") or ":" in path:
        raise ValueError(f"unsafe bundle path: {path!r}")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"unsafe bundle path: {path!r}")
    for part in parts:
        if len(part) > 255 or part.endswith((".", " ")):
            raise ValueError(f"unsafe bundle path segment: {part!r}")
        stem = part.split(".", 1)[0].casefold()
        if stem in _RESERVED_WINDOWS_NAMES:
            raise ValueError(f"reserved Windows path segment: {part!r}")
    return path


def content_bytes(content: str) -> bytes:
    """Decode a bundle value: UTF-8 text, or ``base64:`` for binary payloads."""
    if not isinstance(content, str):
        raise ValueError("bundle file content must be a string")
    if content.startswith("base64:"):
        try:
            return base64.b64decode(content[7:], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("bundle contains invalid base64 content") from exc
    return content.encode("utf-8")


def bundle_digest(files: dict[str, str]) -> str:
    """Deterministic digest compatible with ``atlas.skills.lockfile.tree_digest``."""
    digest = hashlib.sha256()
    for relative in sorted(files):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\x00")
        digest.update(hashlib.sha256(content_bytes(files[relative])).digest())
        digest.update(b"\n")
    return digest.hexdigest()


@dataclass(frozen=True)
class HubSkill:
    """One search hit from a :class:`HubSource`."""

    id: str
    name: str
    description: str
    source: str
    version: str
    trust_level: str
    tags: list[str] = field(default_factory=list)
    download_url: str = ""
    digest: str = ""
    verified: bool = False
    raw: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if isinstance(self.tags, (tuple, list)):
            object.__setattr__(self, "tags", [str(tag) for tag in self.tags])
        else:
            object.__setattr__(self, "tags", [])
        object.__setattr__(self, "raw", dict(self.raw))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "source": self.source,
            "version": self.version,
            "trust_level": self.trust_level,
            "tags": list(self.tags),
            "download_url": self.download_url,
            "digest": self.digest,
            "verified": self.verified,
            "raw": dict(self.raw),
        }


@dataclass(frozen=True)
class HubBundle:
    """A fetched skill: relative POSIX path -> UTF-8 text or ``base64:`` value."""

    skill: HubSkill
    files: dict[str, str]

    @property
    def digest(self) -> str:
        return bundle_digest(self.files)

    def to_dict(self) -> dict[str, Any]:
        return {"skill": self.skill.to_dict(), "files": dict(self.files)}


@dataclass(frozen=True)
class SearchResult:
    """Merged search outcome.  One failed source never discards the others."""

    items: tuple[HubSkill, ...]
    errors: tuple[dict[str, Any], ...] = ()
    sources_queried: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "items": [item.to_dict() for item in self.items],
            "errors": [dict(error) for error in self.errors],
            "sources_queried": list(self.sources_queried),
        }


class HubError(RuntimeError):
    """Base failure with a stable machine-readable code."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "hub_error",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


class HubSourceError(HubError):  # noqa: N818 - public name fixed by the HPACK contract
    """A source could not be queried or returned malformed data."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="hub_source_error", details=details)


class HubNotFound(HubError):  # noqa: N818 - public name fixed by the HPACK contract
    """The requested skill id does not exist in the selected source."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="hub_not_found", details=details)


class HubInstallRefused(HubError):  # noqa: N818 - public name fixed by the HPACK contract
    """Installation was refused by path validation, audit, lint or conflict rules."""

    def __init__(
        self,
        message: str,
        *,
        verdict: str | None = None,
        findings: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        if verdict is not None:
            merged["verdict"] = str(verdict)
        if findings:
            merged["findings"] = [dict(finding) for finding in findings]
        super().__init__(message, code="hub_install_refused", details=merged)
        self.verdict = verdict
        self.findings = tuple(findings)
