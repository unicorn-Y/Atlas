"""Versioned, serialisable upstream skill/capability archive contract.

This is the provider-agnostic hand-off format a connector exports when its
upstream skills or capabilities are packaged for another Atlas installation
(or for an upstream app).  It is deliberately a *manifest*, not a downloader:
transport, pinning and verification belong to the skill installer.

Manifest shape (``schema_version`` is the contract version)::

    {
      "schema": "atlas.connector.upstream-archive",
      "schema_version": 1,
      "connector_id": "github",
      "connector_version": "1.2.0",
      "exported_at": "2026-11-21T00:00:00+00:00",
      "skills": [
        {"name": "issue-triage", "description": "...", "entry": "SKILL.md",
         "files": ["SKILL.md"], "capabilities": ["issues.read"]}
      ],
      "capabilities": [
        {"name": "issues.read", "description": "...", "risk": "read",
         "input_schema": {...}, "output_schema": {...}, "tags": []}
      ],
      "metadata": {},
      "digest_sha256": "<sha256 of the canonical JSON without this field>"
    }

The digest lets a consumer pin the exact export without trusting the transport.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

MANIFEST_SCHEMA = "atlas.connector.upstream-archive"
MANIFEST_VERSION = 1
_DIGEST_FIELD = "digest_sha256"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_CONNECTOR_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_RISKS = frozenset({"read", "write", "external"})


class ManifestError(ValueError):
    """A manifest is malformed or declares an unsupported contract version."""


def _name(value: object, *, label: str) -> str:
    text = str(value or "").strip().casefold()
    if not _NAME_RE.fullmatch(text):
        raise ManifestError(
            f"{label} must match [a-z0-9][a-z0-9._-]* (max 128 characters)"
        )
    return text


def _text(value: object) -> str:
    return str(value or "").strip()


def _json_safe(value: Any, *, label: str) -> Any:
    try:
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ManifestError(f"{label} must be JSON-serialisable") from exc


def _string_tuple(value: Any, *, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        raise ManifestError(f"{label} must be an array of strings")
    if not isinstance(value, Iterable):
        raise ManifestError(f"{label} must be an array of strings")
    out: list[str] = []
    for item in value:
        text = _text(item)
        if not text:
            raise ManifestError(f"{label} entries must be non-empty strings")
        if text not in out:
            out.append(text)
    return tuple(out)


@dataclass(frozen=True)
class CapabilityExport:
    """One capability a connector exposes (a tool/API verb, not a prompt)."""

    name: str
    description: str = ""
    risk: str = "read"
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, label="capability name"))
        object.__setattr__(self, "description", _text(self.description))
        risk = _text(self.risk).casefold() or "read"
        if risk not in _RISKS:
            raise ManifestError(f"capability risk must be one of {sorted(_RISKS)}")
        object.__setattr__(self, "risk", risk)
        object.__setattr__(
            self, "input_schema",
            _json_safe(dict(self.input_schema or {}), label="capability input_schema"),
        )
        object.__setattr__(
            self, "output_schema",
            _json_safe(dict(self.output_schema or {}), label="capability output_schema"),
        )
        object.__setattr__(
            self, "tags", _string_tuple(self.tags, label="capability tags"),
        )

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> CapabilityExport:
        if not isinstance(value, Mapping):
            raise ManifestError("capability entries must be objects")
        return cls(
            name=value.get("name"), description=value.get("description", ""),
            risk=value.get("risk", "read"),
            input_schema=value.get("input_schema") or {},
            output_schema=value.get("output_schema") or {},
            tags=value.get("tags") or (),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "risk": self.risk,
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class SkillExport:
    """One upstream skill and the capability names it relies on."""

    name: str
    description: str = ""
    entry: str = "SKILL.md"
    files: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _name(self.name, label="skill name"))
        object.__setattr__(self, "description", _text(self.description))
        entry = _text(self.entry) or "SKILL.md"
        if entry.startswith(("/", "\\")) or ".." in entry.replace("\\", "/").split("/") \
                or re.match(r"^[A-Za-z]:", entry):
            raise ManifestError("skill entry must be a relative path without '..'")
        object.__setattr__(self, "entry", entry)
        files = _string_tuple(self.files, label="skill files")
        for path in files:
            normalized = path.replace("\\", "/")
            if normalized.startswith("/") or normalized.startswith("../") \
                    or "/../" in normalized or re.match(r"^[A-Za-z]:", normalized):
                raise ManifestError("skill files must be relative paths without '..'")
        object.__setattr__(self, "files", files)
        capabilities: list[str] = []
        for item in _string_tuple(self.capabilities, label="skill capabilities"):
            capability = _name(item, label="skill capability")
            if capability not in capabilities:
                capabilities.append(capability)
        object.__setattr__(self, "capabilities", tuple(capabilities))

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> SkillExport:
        if not isinstance(value, Mapping):
            raise ManifestError("skill entries must be objects")
        return cls(
            name=value.get("name"), description=value.get("description", ""),
            entry=value.get("entry", "SKILL.md"), files=value.get("files") or (),
            capabilities=value.get("capabilities") or (),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "entry": self.entry,
            "files": list(self.files),
            "capabilities": list(self.capabilities),
        }


@dataclass(frozen=True)
class UpstreamManifest:
    """Validated in-memory form of an archive manifest."""

    connector_id: str
    connector_version: str
    skills: tuple[SkillExport, ...] = ()
    capabilities: tuple[CapabilityExport, ...] = ()
    exported_at: str = ""
    schema_version: int = MANIFEST_VERSION
    metadata: Mapping[str, Any] = field(default_factory=dict)
    account_id: str = ""

    def to_dict(self, *, with_digest: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": MANIFEST_SCHEMA,
            "schema_version": self.schema_version,
            "connector_id": self.connector_id,
            "connector_version": self.connector_version,
            "exported_at": self.exported_at,
            "skills": [skill.to_dict() for skill in self.skills],
            "capabilities": [capability.to_dict() for capability in self.capabilities],
            "metadata": dict(self.metadata),
        }
        if self.account_id:
            payload["account_id"] = self.account_id
        if with_digest:
            payload[_DIGEST_FIELD] = manifest_digest(payload)
        return payload


def _connector_id(value: object) -> str:
    text = _text(value).casefold()
    if not _CONNECTOR_RE.fullmatch(text):
        raise ManifestError("connector_id must match [a-z][a-z0-9-]*")
    return text


def _exported_at(value: object) -> str:
    text = _text(value)
    if not text:
        return datetime.now(UTC).isoformat()
    try:
        datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ManifestError("exported_at must be an ISO-8601 timestamp") from exc
    return text


def _normalize_items(value: Any, cls: type, *, label: str) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise ManifestError(f"{label} must be an array")
    items = []
    for item in value:
        items.append(cls.from_mapping(item) if isinstance(item, Mapping) else item)
        if not isinstance(items[-1], cls):
            raise ManifestError(f"{label} entries must be {cls.__name__} or objects")
    names = [item.name for item in items]
    if len(names) != len(set(names)):
        raise ManifestError(f"{label} names must be unique")
    return tuple(items)


def build_upstream_manifest(
    connector_id: str,
    connector_version: str,
    *,
    skills: Any = (),
    capabilities: Any = (),
    exported_at: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    account_id: str = "",
    schema_version: int = MANIFEST_VERSION,
) -> dict[str, Any]:
    """Build a digest-bearing, JSON-serialisable manifest."""
    version = _text(connector_version)
    if not version:
        raise ManifestError("connector_version is required")
    if int(schema_version) != MANIFEST_VERSION:
        raise ManifestError(
            f"unsupported manifest schema_version {int(schema_version)}; "
            f"this build writes {MANIFEST_VERSION}"
        )
    manifest = UpstreamManifest(
        connector_id=_connector_id(connector_id),
        connector_version=version[:200],
        skills=_normalize_items(skills, SkillExport, label="skills"),
        capabilities=_normalize_items(capabilities, CapabilityExport, label="capabilities"),
        exported_at=_exported_at(exported_at),
        schema_version=int(schema_version),
        metadata=_json_safe(dict(metadata or {}), label="manifest metadata"),
        account_id=_text(account_id)[:256],
    )
    return manifest.to_dict(with_digest=True)


def canonical_manifest_json(manifest: Mapping[str, Any], *, with_digest: bool = False) -> str:
    """Canonical JSON used for digests: sorted keys, no whitespace."""
    body = {key: value for key, value in manifest.items() if key != _DIGEST_FIELD}
    if with_digest and _DIGEST_FIELD not in body:
        body[_DIGEST_FIELD] = manifest_digest(body)
    return json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    """SHA-256 over the canonical body, excluding the digest field itself."""
    if not isinstance(manifest, Mapping):
        raise ManifestError("manifest must be an object")
    return hashlib.sha256(canonical_manifest_json(manifest).encode("utf-8")).hexdigest()


def validate_upstream_manifest(payload: Mapping[str, Any]) -> UpstreamManifest:
    """Parse and verify a manifest, including its self-digest."""
    if not isinstance(payload, Mapping):
        raise ManifestError("manifest must be an object")
    if payload.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"manifest schema must be {MANIFEST_SCHEMA!r}")
    try:
        version = int(payload.get("schema_version"))
    except (TypeError, ValueError) as exc:
        raise ManifestError("manifest schema_version must be an integer") from exc
    if version != MANIFEST_VERSION:
        raise ManifestError(
            f"unsupported manifest schema_version {version}; this build reads {MANIFEST_VERSION}"
        )
    digest = payload.get(_DIGEST_FIELD)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ManifestError("manifest must carry a lowercase SHA-256 digest_sha256")
    if digest != manifest_digest(payload):
        raise ManifestError("manifest digest does not match its contents")
    manifest = UpstreamManifest(
        connector_id=_connector_id(payload.get("connector_id")),
        connector_version=_text(payload.get("connector_version")),
        skills=_normalize_items(payload.get("skills") or (), SkillExport, label="skills"),
        capabilities=_normalize_items(
            payload.get("capabilities") or (), CapabilityExport, label="capabilities",
        ),
        exported_at=_exported_at(payload.get("exported_at")),
        schema_version=version,
        metadata=_json_safe(
            dict(payload.get("metadata") or {}), label="manifest metadata",
        ),
        account_id=_text(payload.get("account_id"))[:256],
    )
    if not manifest.connector_version:
        raise ManifestError("connector_version is required")
    capability_names = {capability.name for capability in manifest.capabilities}
    for skill in manifest.skills:
        missing = [name for name in skill.capabilities if name not in capability_names]
        if missing:
            raise ManifestError(
                f"skill {skill.name!r} references undeclared capabilities: {missing}"
            )
    return manifest


def dumps_manifest(manifest: Mapping[str, Any]) -> str:
    """Stable on-disk form; validates first and includes the digest."""
    payload = dict(manifest)
    if _DIGEST_FIELD not in payload:
        payload[_DIGEST_FIELD] = manifest_digest(payload)
    validate_upstream_manifest(payload)
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True,
    ) + "\n"


def loads_manifest(text: str) -> UpstreamManifest:
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ManifestError("manifest is not valid JSON") from exc
    return validate_upstream_manifest(payload)


__all__ = [
    "CapabilityExport",
    "MANIFEST_SCHEMA",
    "MANIFEST_VERSION",
    "ManifestError",
    "SkillExport",
    "UpstreamManifest",
    "build_upstream_manifest",
    "canonical_manifest_json",
    "dumps_manifest",
    "loads_manifest",
    "manifest_digest",
    "validate_upstream_manifest",
]
