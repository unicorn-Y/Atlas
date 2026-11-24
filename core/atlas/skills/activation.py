"""Conditional activation rules for Agent Skills.

DSH keeps skill visibility split between the model-facing registry and the
user-facing command surface; it has no notion of a skill that only applies to
some workspaces.  Atlas skills often do depend on the workspace shape (a
``pyproject.toml``, a document glob, the availability of a specific tool) or on
the host OS, so this module adds one small, declarative condition language on
top of the existing ``SKILL.md`` frontmatter::

    activation:
      paths: [pyproject.toml, "docs/**/*.docx"]
      tools: [terminal]
      os: [windows, linux]

Only conditions that are *declared* gate activation.  An empty rule set always
evaluates active, which is why every pre-existing Atlas skill keeps its current
behaviour.  A declared condition is evaluated fail-closed: a missing workspace,
an unavailable tool list, or an unsafe path pattern marks the condition as
unsatisfied rather than silently activating the skill.

The parser is intentionally strict about the shape of the condition mapping and
lenient about the spelling of its keys (hyphen, underscore, and camel-case
variants are accepted) and about boolean-ish values.  The caller treats a
:class:`ValueError` from :meth:`ActivationRules.from_frontmatter` as damaged
metadata: the skill is isolated with a structured warning, and the rest of the
scan continues.
"""

from __future__ import annotations

import ntpath
import platform
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "ActivationCheck",
    "ActivationEvaluation",
    "ActivationRules",
    "current_os",
    "evaluate_activation",
    "normalize_os",
]

_ACTIVATION_MAPPING_KEYS = (
    "activation",
    "activation-conditions",
    "activation_conditions",
    "activationConditions",
    "conditions",
)
_PATH_KEYS = ("paths", "files", "globs", "file_patterns", "file-patterns")
_TOOL_KEYS = ("tools", "required_tools", "required-tools", "requiredTools")
_OS_KEYS = (
    "os",
    "operating_systems",
    "operating-systems",
    "platforms",
    "platform",
)
_ALLOWED_KEYS = frozenset(_PATH_KEYS + _TOOL_KEYS + _OS_KEYS)

_WILDCARD_RE = re.compile(r"[*?[]")
_SEPARATOR_RE = re.compile(r"[\\/]+")

_OS_ALIASES: dict[str, str] = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "win64": "windows",
    "nt": "windows",
    "linux": "linux",
    "linux2": "linux",
    "darwin": "darwin",
    "mac": "darwin",
    "macos": "darwin",
    "mac-os": "darwin",
    "osx": "darwin",
}


def normalize_os(value: object) -> str:
    """Canonical host family for one OS spelling (``windows``/``darwin``/``linux``)."""
    text = str(value or "").strip().casefold()
    if not text:
        raise ValueError("operating system condition must be a non-empty string")
    return _OS_ALIASES.get(text, text)


def current_os() -> str:
    """The host family used when a caller does not pass an explicit OS."""
    return normalize_os(sys.platform or platform.system())


def _require_list(value: object, label: str) -> tuple[str, ...]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list of non-empty strings")
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label} must be a list of non-empty strings")
        text = item.strip()
        if text not in items:
            items.append(text)
    return tuple(items)


def _find_mapping(frontmatter: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the first declared activation mapping, including Hermes metadata."""
    candidates: list[object] = [frontmatter.get(key) for key in _ACTIVATION_MAPPING_KEYS]
    metadata = frontmatter.get("metadata")
    if isinstance(metadata, Mapping):
        hermes = metadata.get("hermes")
        if isinstance(hermes, Mapping):
            candidates.extend(hermes.get(key) for key in _ACTIVATION_MAPPING_KEYS)
    for candidate in candidates:
        if candidate is None:
            continue
        if not isinstance(candidate, Mapping):
            raise ValueError("activation conditions must be a mapping")
        return candidate
    return None


def _unsafe_pattern(value: str) -> bool:
    """Whether a declared path pattern could escape the workspace/base directory."""
    if not value or "\x00" in value:
        return True
    normalized = value.replace("\\", "/")
    if normalized.startswith("/") or ntpath.isabs(value):
        return True
    drive, _tail = ntpath.splitdrive(value)
    if drive:
        return True
    return any(part == ".." for part in _SEPARATOR_RE.split(normalized))


@dataclass(frozen=True)
class ActivationRules:
    """Declarative conditions that must hold before a skill is active."""

    paths: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    operating_systems: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for pattern in self.paths:
            if _unsafe_pattern(pattern):
                raise ValueError(
                    f"activation path pattern must stay inside the workspace: {pattern!r}"
                )

    @property
    def is_empty(self) -> bool:
        return not self.paths and not self.tools and not self.operating_systems

    @classmethod
    def from_frontmatter(cls, frontmatter: Mapping[str, Any]) -> ActivationRules:
        """Parse every accepted frontmatter spelling into one normalized rule set.

        Raises :class:`ValueError` for malformed shapes.  The caller isolates the
        skill instead of aborting discovery.
        """
        mapping = _find_mapping(frontmatter)
        if mapping is None:
            return cls()
        return cls.from_mapping(mapping)

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> ActivationRules:
        if not isinstance(mapping, Mapping):
            raise ValueError("activation conditions must be a mapping")
        unknown = sorted(str(key) for key in mapping if str(key) not in _ALLOWED_KEYS)
        if unknown:
            raise ValueError(
                "unsupported activation condition key(s): " + ", ".join(unknown)
            )
        paths: list[str] = []
        for key in _PATH_KEYS:
            if key in mapping:
                for item in _require_list(mapping[key], f"activation.{key}"):
                    if item not in paths:
                        paths.append(item)
        tools: list[str] = []
        for key in _TOOL_KEYS:
            if key in mapping:
                for item in _require_list(mapping[key], f"activation.{key}"):
                    if item not in tools:
                        tools.append(item)
        systems: list[str] = []
        for key in _OS_KEYS:
            if key in mapping:
                for item in _require_list(mapping[key], f"activation.{key}"):
                    normalized = normalize_os(item)
                    if normalized not in systems:
                        systems.append(normalized)
        return cls(paths=tuple(paths), tools=tuple(tools), operating_systems=tuple(systems))

    def to_dict(self) -> dict[str, list[str]]:
        return {
            "paths": list(self.paths),
            "tools": list(self.tools),
            "os": list(self.operating_systems),
        }


@dataclass(frozen=True)
class ActivationCheck:
    """One evaluated condition group."""

    kind: str
    satisfied: bool
    required: tuple[str, ...]
    matched: tuple[str, ...] = ()
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "satisfied": self.satisfied,
            "required": list(self.required),
            "matched": list(self.matched),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ActivationEvaluation:
    """Structured result of evaluating a rule set."""

    active: bool
    checks: tuple[ActivationCheck, ...] = ()

    @property
    def unsatisfied(self) -> tuple[ActivationCheck, ...]:
        return tuple(check for check in self.checks if not check.satisfied)

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(check.detail for check in self.unsatisfied if check.detail)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "checks": [check.to_dict() for check in self.checks],
            "reasons": list(self.reasons),
        }


def _is_under(path: Path, root: Path) -> bool:
    try:
        return path == root or path.is_relative_to(root)
    except (OSError, ValueError):
        return False


def _match_path_pattern(base: Path, pattern: str) -> bool:
    """Whether a workspace pattern names an existing entry under *base*.

    Purely local and fail-closed: absolute patterns, ``..`` components, NUL
    bytes and patterns that resolve through a junction/symlink out of *base*
    are all rejected.  Wildcards are evaluated by :meth:`Path.glob`, capped so a
    pathological pattern cannot enumerate an unbounded tree.
    """
    if _unsafe_pattern(pattern):
        return False
    try:
        base_resolved = base.resolve(strict=False)
        if not base_resolved.is_dir():
            return False
        if not _WILDCARD_RE.search(pattern):
            candidate = (base / pattern).resolve(strict=False)
            return _is_under(candidate, base_resolved) and candidate.exists()
        for index, match in enumerate(base.glob(pattern)):
            if index >= 100:
                break
            if _is_under(match.resolve(strict=False), base_resolved):
                return True
    except (OSError, ValueError):
        return False
    return False


def evaluate_activation(
    rules: ActivationRules | None,
    *,
    working_dir: Path | str | None = None,
    available_tools: Iterable[str] | None = None,
    os_name: str | None = None,
) -> ActivationEvaluation:
    """Evaluate *rules* against the caller's workspace, tools, and host.

    ``None`` for a dimension means the caller could not supply it; every
    condition depending on that dimension is then unsatisfied.  An empty rule
    set is active regardless of the missing dimensions.
    """
    if rules is None or rules.is_empty:
        return ActivationEvaluation(active=True, checks=())
    checks: list[ActivationCheck] = []

    if rules.paths:
        matched: list[str] = []
        if working_dir is None:
            detail = "workspace directory is unavailable for path conditions"
            checks.append(ActivationCheck(
                kind="paths", satisfied=False, required=rules.paths, detail=detail,
            ))
        else:
            base = Path(working_dir)
            matched = [pattern for pattern in rules.paths if _match_path_pattern(base, pattern)]
            checks.append(ActivationCheck(
                kind="paths",
                satisfied=bool(matched),
                required=rules.paths,
                matched=tuple(matched),
                detail="" if matched else (
                    "none of the declared workspace paths exist under "
                    f"{str(base)}: " + ", ".join(rules.paths)
                ),
            ))

    if rules.tools:
        tools = {str(item) for item in available_tools} if available_tools is not None else None
        matched = tuple(item for item in rules.tools if tools is not None and item in tools)
        missing = tuple(item for item in rules.tools if item not in matched)
        checks.append(ActivationCheck(
            kind="tools",
            satisfied=tools is not None and not missing,
            required=rules.tools,
            matched=matched,
            detail="" if tools is not None and not missing else (
                "required tool(s) are unavailable: " + ", ".join(missing)
                if tools is not None else "available tools were not supplied for tool conditions"
            ),
        ))

    if rules.operating_systems:
        host = normalize_os(os_name) if os_name is not None else None
        matched = tuple(item for item in rules.operating_systems if item == host)
        checks.append(ActivationCheck(
            kind="os",
            satisfied=bool(matched),
            required=rules.operating_systems,
            matched=matched,
            detail="" if matched else (
                f"host OS {host or 'unknown'} is not one of: "
                + ", ".join(rules.operating_systems)
            ),
        ))

    return ActivationEvaluation(
        active=all(check.satisfied for check in checks), checks=tuple(checks),
    )
