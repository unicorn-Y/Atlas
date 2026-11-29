"""Atlas Skill Manager — index, match, and activate skills.

Scans the skills/ directory for SKILL.md files, parses frontmatter,
builds an in-memory index, and provides trigger matching + activation.
"""

from __future__ import annotations

import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

import structlog

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore[no-redef]  # noqa: F401

import yaml

from atlas.config import PROJECT_ROOT
from atlas.skills.activation import (
    ActivationEvaluation,
    ActivationRules,
    current_os,
    evaluate_activation,
)
from atlas.skills.availability import SkillAvailabilityStore
from atlas.skills.dependencies import canonical_skill_dependencies, dependency_preflight

log = structlog.get_logger()

SKILLS_DIR = PROJECT_ROOT / "skills"

# X18: bounded LRU for request-scoped ``with_sources`` views. A scope chain
# maps to one view; disk edits stay covered by each view's fingerprint check.
_SCOPED_VIEW_CACHE_MAX = 8


# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------

@dataclass
class SkillInfo:
    """Parsed skill metadata from SKILL.md frontmatter."""

    name: str
    description: str
    version: str
    category: str
    path: str  # absolute path to SKILL.md
    triggers: list[dict[str, str]] = field(default_factory=list)
    dependencies: Any = field(default_factory=dict)
    dependency_contract: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    related_skills: list[str] = field(default_factory=list)
    author: str = ""
    source: str = "atlas"
    source_priority: int = 0
    disable_model_invocation: bool = False
    user_invocable: bool = True
    #: Optional routing guidance ("use this when ..."), distinct from a hard condition.
    when_to_use: str = ""
    #: Declarative conditional-activation rules; empty means always active.
    activation: ActivationRules = field(default_factory=ActivationRules)
    #: Resource directories declared by the skill, relative to its own directory.
    resources: list[str] = field(default_factory=list)
    #: Per-installation user switch. Disabled skills remain discoverable for
    #: settings but never appear in model/user-visible available catalogs.
    enabled: bool = True

    def __post_init__(self) -> None:
        # External constructors may pass the raw normalized mapping; keep the
        # object's invariant (a parsed rule set) without changing the parser.
        if isinstance(self.activation, Mapping):
            self.activation = ActivationRules.from_mapping(self.activation)

    @property
    def model_invocable(self) -> bool:
        """Whether model-facing catalogs and loaders may expose this skill."""
        return not self.disable_model_invocation

    @property
    def invocation(self) -> dict[str, bool]:
        """Invocation policy in the DSH vocabulary."""
        return {
            "modelInvocable": self.model_invocable,
            "userInvocable": self.user_invocable,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize for API responses with canonical dependencies."""
        return {
            "name": self.name,
            "description": self.description,
            "version": self.version,
            "category": self.category,
            "tags": self.tags,
            "triggers": self.triggers,
            "dependencies": self.dependency_contract,
            "related_skills": self.related_skills,
            "author": self.author,
            "source": self.source,
            "source_priority": self.source_priority,
            "disable_model_invocation": self.disable_model_invocation,
            "user_invocable": self.user_invocable,
            "model_invocable": self.model_invocable,
            "invocation": self.invocation,
            "when_to_use": self.when_to_use,
            "activation": (
                self.activation.to_dict()
                if isinstance(self.activation, ActivationRules)
                else dict(self.activation)
            ),
            "resources": list(self.resources),
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class SkillDocument:
    """One parsed ``SKILL.md`` plus the exact reason it could not be used.

    Discovery uses this richer form to isolate damaged files with a structured
    warning instead of silently dropping them.  ``error_code`` is stable and
    suitable for logs/API payloads; ``error`` carries the parser's detail.
    """

    path: Path
    frontmatter: dict[str, Any] | None = None
    body: str = ""
    error_code: str | None = None
    error: str | None = None

    @property
    def valid(self) -> bool:
        return self.error_code is None and self.frontmatter is not None

    def to_warning(self, source: str = "", name: str | None = None) -> dict[str, Any]:
        """Structured, JSON-friendly warning entry used by scan surfaces."""
        return {
            "path": str(self.path),
            "source": source,
            "name": name,
            "code": self.error_code or "invalid_skill",
            "error": self.error or "skill document could not be parsed",
        }


@dataclass(frozen=True)
class SkillSource:
    """A directory contributing Agent Skills to the shared Atlas index.

    ``layout`` pins the on-disk convention a source is trusted for, so one
    rglob rule stays stable across sources:

    - ``"category"``: ``<root>/<category>/<skill>/SKILL.md`` (Atlas repo,
      Hermes bundled skills)
    - ``"flat"``: ``<root>/<skill>/SKILL.md`` (Claude Code skills dirs)
    - ``"single"``: ``<root>/SKILL.md`` (one plugin-contributed skill dir)
- ``"auto"``: either ``<root>/<skill>/SKILL.md`` or
      ``<root>/<category>/<skill>/SKILL.md`` (filesystem-provider roots that do
      not know which convention the user chose)

    A source is always a real directory scanned with ``rglob``; it carries no
    callable provider. The ``runtime`` source below is therefore a filesystem
    root, not the seam for a future virtual provider that would synthesise
    skills without SKILL.md files — that capability would need a source type
    (or a ``SkillManager`` provider) that does not assume ``root``/``path``.
    """

    name: str
    root: Path
    priority: int
    layout: str = "flat"


# PACK-41: the layout vocabulary and the scan itself live in the single
# filesystem discovery engine; this alias keeps the historical import surface
# (``atlas.capabilities.probes`` reads ``_LAYOUT_PARTS``) pointing at it.
from atlas.skills import filesystem_provider as _discovery_engine  # noqa: E402

_LAYOUT_PARTS = _discovery_engine.LAYOUT_PARTS

_LAYOUT_KEYS = frozenset(_LAYOUT_PARTS) | {"auto"}


# ---------------------------------------------------------------------------
# Frontmatter parser
# ---------------------------------------------------------------------------

def _frontmatter_offsets(text: str) -> tuple[int, int | None, int | None] | None:
    """Locate the opening/closing fence lines of one ``SKILL.md``.

    Returns ``(yaml_start, yaml_end, body_start)``; ``yaml_end``/``body_start``
    are ``None`` when the opening fence has no closing counterpart.  ``None``
    means the document has no frontmatter at all.  A closing fence at EOF is
    accepted, matching the on-disk tolerance DSH applies.
    """
    if not text.startswith("---"):
        return None
    first_newline = text.find("\n")
    if first_newline < 0:
        return None
    if text[:first_newline].strip() != "---":
        return None
    yaml_start = first_newline + 1
    offset = yaml_start
    for raw_line in text[yaml_start:].splitlines(keepends=True):
        line_start = offset
        line_end = offset + len(raw_line)
        content_line = raw_line.rstrip("\r\n")
        # A closing fence must start at column zero; an indented ``---`` is a
        # YAML block-scalar line, not a document delimiter.
        if content_line == "---" or (
            content_line.startswith("---") and not content_line[3:].strip()
        ):
            return yaml_start, line_start, line_end
        offset = line_end
    return yaml_start, None, None


def parse_skill_document(path: Path) -> SkillDocument:
    """Parse a ``SKILL.md`` without ever raising for damaged content.

    The returned :class:`SkillDocument` carries a stable ``error_code`` for a
    missing close fence, invalid YAML, non-mapping frontmatter, unreadable
    files and undecodable bytes.  Callers isolate the file and keep scanning.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        log.warning("skill.decode_error", path=str(path), error=str(exc))
        return SkillDocument(path=path, error_code="decode_error", error=str(exc))
    except (OSError, ValueError) as exc:
        # damaged files are isolated, never fatal
        log.warning("skill.read_error", path=str(path), error=str(exc))
        return SkillDocument(path=path, error_code="read_error", error=str(exc))

    offsets = _frontmatter_offsets(text)
    if offsets is None:
        message = "SKILL.md must start with a YAML frontmatter fence (---)"
        log.warning("skill.no_frontmatter", path=str(path))
        return SkillDocument(path=path, error_code="missing_frontmatter", error=message)

    yaml_start, yaml_end, body_start = offsets
    if yaml_end is None or body_start is None:
        message = "frontmatter opening fence has no closing --- line"
        log.warning("skill.missing_close_fence", path=str(path))
        return SkillDocument(path=path, error_code="missing_close_fence", error=message)

    try:
        fm = yaml.safe_load(text[yaml_start:yaml_end])
    except Exception as exc:  # noqa: BLE001 - YAML/library failures isolate this file
        log.warning("skill.yaml_error", path=str(path), error=str(exc))
        return SkillDocument(path=path, error_code="invalid_yaml", error=str(exc))

    if not isinstance(fm, dict):
        log.warning("skill.invalid_frontmatter", path=str(path))
        return SkillDocument(
            path=path, error_code="invalid_frontmatter",
            error="frontmatter must be a YAML mapping",
        )

    return SkillDocument(path=path, frontmatter=fm, body=text[body_start:])


def _parse_skill_md(path: Path) -> tuple[dict[str, Any], str] | None:
    """Parse a SKILL.md file into (frontmatter_dict, body_text).

    Returns None if the file can't be parsed.  Kept as the single scan entry
    point so tests and callers can substitute it; :func:`parse_skill_document`
    provides the structured reason behind a ``None``.
    """
    document = parse_skill_document(path)
    if not document.valid or document.frontmatter is None:
        return None
    return document.frontmatter, document.body


_DISABLE_MODEL_KEYS = (
    "disable-model-invocation", "disable_model_invocation", "disableModelInvocation",
)
_MODEL_INVOCABLE_KEYS = ("model-invocable", "model_invocable", "modelInvocable")
_USER_INVOCABLE_KEYS = ("user-invocable", "user_invocable", "userInvocable")
_TRUE_BOOL_TEXT = frozenset({"true", "yes", "on", "1"})
_FALSE_BOOL_TEXT = frozenset({"false", "no", "off", "0"})


def _coerce_frontmatter_bool(value: Any, label: str) -> bool:
    """Coerce the boolean spellings SKILL.md authors use; reject everything else.

    DSH accepts JSON booleans plus ``0/1`` and the usual yes/no/on/off words in
    its frontmatter parser.  Atlas mirrors that tolerance so a skill written for
    either ecosystem enables the same behaviour; a genuinely malformed value
    still isolates the skill instead of silently defaulting to a permissive
    policy.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        folded = value.strip().casefold()
        if folded in _TRUE_BOOL_TEXT:
            return True
        if folded in _FALSE_BOOL_TEXT:
            return False
    raise ValueError(f"{label} must be a boolean")


def _flag_from(
    mapping: Mapping[str, Any], keys: Sequence[str], label_prefix: str,
) -> bool | None:
    for key in keys:
        if key in mapping:
            return _coerce_frontmatter_bool(mapping[key], f"{label_prefix}{key}")
    return None


def _invocation_flags(
    fm: Mapping[str, Any], hermes_meta: Mapping[str, Any],
) -> tuple[bool, bool]:
    """Resolve model/user invocation from canonical and equivalent spellings."""
    disable = _flag_from(fm, _DISABLE_MODEL_KEYS, "frontmatter field ")
    if disable is None:
        allowed = _flag_from(fm, _MODEL_INVOCABLE_KEYS, "frontmatter field ")
        if allowed is not None:
            disable = not allowed
    if disable is None:
        disable = _flag_from(
            hermes_meta, _DISABLE_MODEL_KEYS, "metadata.hermes field ",
        )
    if disable is None:
        allowed = _flag_from(
            hermes_meta, _MODEL_INVOCABLE_KEYS, "metadata.hermes field ",
        )
        if allowed is not None:
            disable = not allowed
    if disable is None:
        disable = False

    user_invocable = _flag_from(fm, _USER_INVOCABLE_KEYS, "frontmatter field ")
    if user_invocable is None:
        user_invocable = _flag_from(
            hermes_meta, _USER_INVOCABLE_KEYS, "metadata.hermes field ",
        )
    if user_invocable is None:
        user_invocable = True
    return bool(disable), bool(user_invocable)


def _optional_text(fm: Mapping[str, Any], keys: Sequence[str]) -> str:
    for key in keys:
        if key not in fm:
            continue
        value = fm[key]
        if not isinstance(value, str):
            raise ValueError(f"{key} must be a string")
        return value.strip()
    return ""


def _resource_roots(fm: Mapping[str, Any]) -> list[str]:
    value = None
    for key in ("resources", "resource-roots", "resource_roots"):
        if key in fm:
            value = fm[key]
            break
    if value is None:
        return []
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError("resources must be a list of non-empty relative directories")
    roots: list[str] = []
    for item in value:
        text = item.strip().replace("\\", "/").rstrip("/")
        if not text:
            continue
        candidate = Path(text)
        if candidate.is_absolute() or any(
            part == ".." for part in text.split("/")
        ):
            raise ValueError(
                f"resource directory must stay inside the skill directory: {item!r}"
            )
        if text not in roots:
            roots.append(text)
    return roots


def _frontmatter_to_skill_info(
    fm: dict[str, Any],
    path: Path,
    skills_dir: Path | None = None,
    errors: list[str] | None = None,
) -> SkillInfo | None:
    """Convert parsed frontmatter dict to a SkillInfo.

    Returns None if required fields are missing.  ``errors``, when supplied,
    receives the human-readable reason that made the skill invalid so scan
    surfaces can isolate it with a structured warning.
    """
    def invalid(reason: str) -> None:
        if errors is not None:
            errors.append(reason)
        log.warning("skills.invalid_metadata", path=str(path), error=reason)

    name = fm.get("name")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        invalid("name must be a non-empty kebab-case string")
        return None

    description = fm.get("description")
    if not isinstance(description, str) or not description.strip():
        invalid("description must be a non-empty string")
        return None

    version = fm.get("version", "0.0.0")
    if not isinstance(version, str) or not re.fullmatch(
        r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?",
        version,
    ):
        invalid("version must use MAJOR.MINOR.PATCH semantic version format")
        return None

    # Normalize triggers while rejecting malformed YAML shapes early.
    raw_triggers = fm.get("triggers", []) or []
    if not isinstance(raw_triggers, list):
        invalid("triggers must be a list of strings or pattern/command mappings")
        return None
    triggers: list[dict[str, str]] = []
    for trigger in raw_triggers:
        if isinstance(trigger, str) and trigger.strip():
            triggers.append({"pattern": trigger})
        elif isinstance(trigger, dict) and any(
            key in trigger and isinstance(trigger[key], str) and trigger[key].strip()
            for key in ("pattern", "command")
        ):
            if any(
                key in trigger and not isinstance(trigger[key], str)
                for key in ("pattern", "command")
            ):
                invalid("trigger pattern and command values must be strings")
                return None
            triggers.append(trigger)
        else:
            invalid("each trigger must be a non-empty string or contain a pattern/command string")
            return None

    # Dependencies have a fixed set of string-list fields.
    deps = fm.get("dependencies", {}) or {}
    if not isinstance(deps, dict):
        invalid("dependencies must be a mapping")
        return None
    for key in ("mcp_servers", "python_packages", "commands"):
        values = deps.get(key, []) or []
        if not isinstance(values, list) or any(
            not (isinstance(value, str) and value.strip())
            and not (isinstance(value, dict) and isinstance(value.get("name"), str)
                     and value["name"].strip()
                     and all(field in {"name", "version", "constraint"} for field in value))
            for value in values
        ):
            invalid(f"dependencies.{key} must be a list of names or named version constraints")
            return None
    requirements = fm.get("requirements", []) or []
    if not isinstance(requirements, (list, dict)):
        invalid("requirements must be a list or mapping")
        return None
    dependency_contract = canonical_skill_dependencies(deps, requirements)

    # Accept Atlas fields and Hermes-compatible nested metadata.
    tags = fm.get("tags", []) or []
    related = fm.get("related_skills", []) or []
    if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags):
        invalid("tags must be a list of non-empty strings")
        return None
    if not isinstance(related, list) or any(
        not isinstance(item, str) or not item for item in related
    ):
        invalid("related_skills must be a list of non-empty strings")
        return None

    category = fm.get("category", "") or ""
    if not isinstance(category, str):
        invalid("category must be a string")
        return None
    metadata = fm.get("metadata", {}) or {}
    if not isinstance(metadata, dict):
        invalid("metadata must be a mapping")
        return None
    hermes_meta = metadata.get("hermes", {}) or {}
    if not isinstance(hermes_meta, dict):
        invalid("metadata.hermes must be a mapping")
        return None

    for key, current in (("tags", tags), ("related_skills", related)):
        if current:
            continue
        values = hermes_meta.get(key, []) or []
        if not isinstance(values, list) or any(
            not isinstance(value, str) or not value for value in values
        ):
            invalid(f"metadata.hermes.{key} must be a list of non-empty strings")
            return None
        if key == "tags":
            tags = values
        else:
            related = values

    if not category:
        hermes_category = hermes_meta.get("category", "") or ""
        if not isinstance(hermes_category, str):
            invalid("metadata.hermes.category must be a string")
            return None
        category = hermes_category

    author = fm.get("author", "") or ""
    if not isinstance(author, str):
        invalid("author must be a string")
        return None

    try:
        disable_model_invocation, user_invocable = _invocation_flags(fm, hermes_meta)
    except ValueError as exc:
        invalid(str(exc))
        return None

    try:
        when_to_use = _optional_text(
            fm, ("when_to_use", "when-to-use", "whenToUse"),
        )
        activation_rules = ActivationRules.from_frontmatter(fm)
        resources = _resource_roots(fm)
    except ValueError as exc:
        invalid(str(exc))
        return None

    # Infer category from directory structure if not in frontmatter
    if not category:
        # skills/<category>/<skill-name>/SKILL.md
        base = skills_dir or SKILLS_DIR
        try:
            rel = path.relative_to(base)
            parts = rel.parts
            if len(parts) >= 2:
                category = parts[0]
        except ValueError:
            pass

    return SkillInfo(
        name=name,
        description=description,
        version=version,
        category=category,
        path=str(path),
        triggers=triggers,
        dependencies=deps,
        dependency_contract=dependency_contract,
        tags=tags,
        related_skills=related,
        author=author,
        disable_model_invocation=disable_model_invocation,
        user_invocable=user_invocable,
        when_to_use=when_to_use,
        activation=activation_rules,
        resources=resources,
    )


# ---------------------------------------------------------------------------
# SkillManager
# ---------------------------------------------------------------------------

class SkillManager:
    """Manages skill indexing, trigger matching, and activation.

    Usage::

        mgr = SkillManager()
        await mgr.scan_skills()  # or mgr.scan_skills_sync()
        matches = mgr.match_triggers("帮我搜一下论文")
        content = await mgr.activate("arxiv")
    """

    def __init__(
        self,
        skills_dir: Path | None = None,
        *,
        availability: SkillAvailabilityStore | None = None,
    ) -> None:
        self._skills_dir = skills_dir or SKILLS_DIR
        self._index: dict[str, SkillInfo] = {}  # name → SkillInfo
        self._scan_fingerprint: tuple[tuple[str, int, int], ...] | None = None
        self._revision = 0
        # Per-installation user switches. The store is shared with scoped views
        # so a toggle applies to the base catalog and every request view.
        self._availability = availability or SkillAvailabilityStore()
        # Structured warnings for files that could not join the index.  Updated
        # by each stable scan; a failed scan keeps the previous observation.
        self._invalid_skills: list[dict[str, Any]] = []
        self._sources: dict[str, SkillSource] = {
            "atlas": SkillSource("atlas", self._skills_dir, 10, layout="category"),
        }
        # PACK-41: content digests of the served skills and the newest digest
        # diff, produced by the single discovery engine.  ``digest-retired``
        # names are skills that disappeared from disk since the last complete
        # scan; a durable catalog retires them instead of resurrecting them.
        self._digests: dict[str, str] = {}
        self._last_digest_diff: dict[str, list[str]] = {
            "added": [], "updated": [], "retired": [], "unchanged": [],
        }
        # X18: request-scoped views from ``with_sources``, keyed by the scope
        # chain and self-invalidating on disk changes via each view's
        # ``_ensure_fresh``. Bounded so long sessions cannot accumulate views.
        self._scoped_views: OrderedDict[tuple, "SkillManager"] = OrderedDict()

    @property
    def revision(self) -> int:
        """Monotonic catalog revision; bumps on each complete scan that changes the served index."""
        return self._revision

    def register_skill_source(self, source: SkillSource) -> None:
        """Register or replace an external source before scanning the index.

        Higher priorities win duplicate names. Equal-priority ties are resolved
        by source name and then path, so discovery is stable across runs.
        """
        if not source.name or not isinstance(source.priority, int):
            raise ValueError("skill source requires a name and integer priority")
        if source.layout not in _LAYOUT_KEYS:
            raise ValueError(f"skill source layout must be one of {sorted(_LAYOUT_KEYS)}")
        self._sources[source.name] = SkillSource(
            source.name, Path(source.root).expanduser(), source.priority, source.layout,
        )
        # Provider-layer change: any previously complete observation is stale now
        # (skills/change invalidation, S27).
        self.handle_change("skills/change")

    def unregister_skill_source(self, name: str) -> None:
        """Remove a dynamic source, for example after a plugin is disabled."""
        if name == "atlas":
            raise ValueError("the built-in Atlas skills source cannot be removed")
        self._sources.pop(name, None)
        self.handle_change("skills/change")

    def replace_skill_sources(self, prefix: str, sources: list[SkillSource]) -> None:
        """Replace a family of dynamic sources and rebuild the canonical index."""
        for name in tuple(self._sources):
            if name.startswith(prefix) and name != "atlas":
                del self._sources[name]
        for source in sources:
            if not source.name.startswith(prefix):
                raise ValueError(f"skill source name must start with {prefix!r}")
            self.register_skill_source(source)
        self.scan_skills_sync()

    def with_sources(
        self,
        sources: list[SkillSource],
        *,
        drop_sources: Sequence[str] = (),
    ) -> "SkillManager":
        """Build a request-scoped view using this same index/activation layer.

        Views are memoized per scope chain (X18): the cache key covers this
        manager's current source ladder plus the request's extra sources, so
        any base-source registration change resolves to a fresh view, while a
        SKILL.md edit on disk is still caught by the cached view's own
        ``_ensure_fresh`` fingerprint — the same invalidation contract as the
        base manager, no separate watcher.

        ``drop_sources`` names base sources the view must not inherit (for
        example a stale default-workspace ``project-dsh``): the base manager is
        left untouched and only the returned view omits them.
        """
        dropped = tuple(sorted(set(drop_sources)))
        key = (
            tuple(sorted(
                (name, source.priority, source.layout, str(source.root))
                for name, source in self._sources.items()
            )),
            tuple(sorted(
                (source.name, source.priority, source.layout, str(source.root))
                for source in sources
            )),
            dropped,
        )
        cached = self._scoped_views.get(key)
        if cached is not None:
            self._scoped_views.move_to_end(key)
            return cached
        scoped = SkillManager(self._skills_dir, availability=self._availability)
        scoped._sources = {
            name: source for name, source in self._sources.items()
            if name not in dropped
        }
        for source in sources:
            scoped.register_skill_source(source)
        scoped.scan_skills_sync()
        self._scoped_views[key] = scoped
        while len(self._scoped_views) > _SCOPED_VIEW_CACHE_MAX:
            self._scoped_views.popitem(last=False)
        return scoped

    # -- scanning --------------------------------------------------------------

    async def scan_skills(self) -> None:
        """Scan skills directory and build index. Async wrapper."""
        self.scan_skills_sync()

    def scan_skills_sync(self) -> None:
        """Scan skills directory and build index (synchronous)."""
        try:
            fingerprint = self._current_fingerprint()
            self._scan_skills_observation(fingerprint)
        except OSError as exc:
            self._scan_fingerprint = None
            log.warning("skills.incomplete_observation", error=str(exc))

    def _scan_skills_observation(self, fingerprint: tuple[tuple[str, int, int], ...]) -> None:
        """Rebuild the index through the one filesystem discovery engine.

        PACK-41 replaced this manager's private ``rglob``/parse precedence loop
        with :func:`atlas.skills.filesystem_provider.scan_skill_roots`: the
        provider owns root walking, per-file isolation, path-escape denial and
        the digest ledger, so there is exactly one catalog implementation.
        The manager keeps the served index, revision counter and retry
        contract (``_scan_fingerprint`` is cleared for an incomplete
        observation).
        """
        roots = _discovery_engine.skill_roots_from_sources(self._sources.values())
        observation = _discovery_engine.scan_skill_roots(roots)
        observed = observation.fingerprint
        if observed != fingerprint:
            # The tree moved while scanning; keep the last-good index.
            self._scan_fingerprint = None
            return
        previous = {
            name: (str(info.path), info.description)
            for name, info in self._index.items()
        }
        previous_digests = dict(self._digests)
        self._index = {info.name: info for info in observation.skills}
        disabled = self._availability.disabled_names()
        if disabled:
            for info in self._index.values():
                if info.name in disabled:
                    info.enabled = False
        self._invalid_skills = list(observation.invalid_skills)
        self._digests = observation.digest_map
        self._scan_fingerprint = observed if observation.complete else None
        self._last_digest_diff = _discovery_engine.digest_diff(previous_digests, self._digests)
        if self._last_digest_diff["retired"]:
            log.info("skills.digest_retired", names=self._last_digest_diff["retired"])
        log.info(
            "skills.scanned", count=len(self._index), sources=len(self._sources),
            invalid=len(self._invalid_skills),
        )
        if observation.complete:
            served = {
                name: (str(info.path), info.description)
                for name, info in self._index.items()
            }
            if served != previous:
                self._revision += 1
                log.info("skills.changed", revision=self._revision,
                         skills=len(self._index))

    # -- freshness -------------------------------------------------------------

    def _current_fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        """Cheap (path, mtime_ns, size) snapshot of every SKILL.md on disk."""
        roots = _discovery_engine.skill_roots_from_sources(self._sources.values())
        states, errors = _discovery_engine.stat_skill_roots(roots)
        if errors:
            raise OSError(errors[0]["error"])
        return tuple(sorted(
            (path, mtime_ns, size) for path, (mtime_ns, size) in states.items()
        ))

    def _ensure_fresh(self) -> None:
        """Rescan when a SKILL.md changed on disk.

        Without this the index is frozen at construction time: editing a skill's
        frontmatter (description, triggers, keywords) had no effect until the
        whole Atlas process restarted. stat()-ing every SKILL.md costs
        microseconds and only triggers a rescan when something actually changed.
        """
        try:
            current = self._current_fingerprint()
        except OSError:
            return
        if current != self._scan_fingerprint:
            self.scan_skills_sync()

    # -- querying --------------------------------------------------------------

    def list_skills(
        self, category: str | None = None, *, include_disabled: bool = False,
    ) -> list[SkillInfo]:
        """List available skills, optionally filtered by category.

        Disabled skills are excluded by default: every model-facing catalog,
        capability registration and trigger match goes through this method or
        :meth:`list_model_skills`, so the user's switch actually withdraws the
        skill. Settings passes ``include_disabled=True`` to render the switch.
        """
        self._ensure_fresh()
        self._refresh_availability()
        skills = list(self._index.values())
        if not include_disabled:
            skills = [s for s in skills if getattr(s, "enabled", True)]
        if category:
            skills = [s for s in skills if s.category == category]
        return sorted(skills, key=lambda s: (s.category, s.name))

    def _refresh_availability(self) -> None:
        """Reapply the shared store to this view's index (scoped views too)."""
        disabled = self._availability.disabled_names()
        for info in self._index.values():
            info.enabled = info.name not in disabled

    def get_skill(
        self, name: str, *, include_disabled: bool = False,
    ) -> SkillInfo | None:
        """Get a skill by its name, hiding disabled skills by default."""
        self._ensure_fresh()
        self._refresh_availability()
        skill = self._index.get(name)
        if skill is None:
            return None
        if not include_disabled and not getattr(skill, "enabled", True):
            return None
        return skill

    @property
    def disabled_skill_names(self) -> set[str]:
        """Names hidden by the user switch, including names not on disk today."""
        return self._availability.disabled_names()

    def set_enabled(self, name: str, enabled: bool) -> dict[str, Any]:
        """Persist one skill's user switch and update the live index."""
        self._ensure_fresh()
        skill = self._index.get(name)
        if skill is None:
            raise KeyError(name)
        result = self._availability.set_enabled(name, enabled)
        skill.enabled = bool(enabled)
        if result["changed"]:
            self._revision += 1
            log.info("skills.toggled", name=name, enabled=bool(enabled))
        return result

    def list(self) -> list[SkillInfo]:
        """Provider protocol entry point for observing available skills."""
        return self.list_skills()

    def get(self, name: str) -> SkillInfo | None:
        """Provider protocol entry point for resolving one skill."""
        return self.get_skill(name)

    @property
    def invalid_skills(self) -> list[dict[str, Any]]:
        """Structured warnings for SKILL.md files that could not be indexed.

        Each entry carries ``path``, ``source``, ``name`` (when recoverable),
        a stable ``code`` and a human-readable ``error``.  Damaged files are
        isolated here; the rest of the catalog stays available.
        """
        return [dict(item) for item in self._invalid_skills]

    @property
    def skill_digests(self) -> dict[str, str]:
        """SHA-256 of each served skill's ``SKILL.md`` (from the last scan).

        A durable discovery catalog can reconcile against this map without
        re-reading every file; ``"unavailable"`` marks an unreadable file.
        Reading does not touch the disk: call ``list_skills()``/``get_skill()``
        first (or use ``last_digest_diff``) so the values describe the current
        catalog rather than an earlier observation.
        """
        return dict(self._digests)

    @property
    def last_digest_diff(self) -> dict[str, list[str]]:
        """The newest digest diff: ``added``/``updated``/``retired``/``unchanged``."""
        return {key: list(value) for key, value in self._last_digest_diff.items()}

    @property
    def digest_retirements(self) -> tuple[str, ...]:
        """Skill names retired by the newest complete scan's digest diff."""
        return tuple(self._last_digest_diff["retired"])

    def list_model_skills(
        self,
        *,
        working_dir: Path | str | None = None,
        available_tools: Sequence[str] | None = None,
        os_name: str | None = None,
        category: str | None = None,
    ) -> list[SkillInfo]:
        """Skills the model may see, with conditional activation applied.

        A skill with ``disable-model-invocation`` is never exposed.  Skills that
        declare activation conditions are exposed only when every condition is
        satisfied for the supplied workspace/tool/OS context; passing ``None``
        for a dimension makes conditions that depend on it unsatisfied (fail
        closed).
        """
        visible: list[SkillInfo] = []
        for skill in self.list_skills(category=category):
            if skill.disable_model_invocation:
                continue
            if skill.activation.is_empty:
                visible.append(skill)
                continue
            evaluation = evaluate_activation(
                skill.activation,
                working_dir=working_dir,
                available_tools=available_tools,
                os_name=os_name,
            )
            if evaluation.active:
                visible.append(skill)
        return visible

    def activation_evaluation(
        self,
        name: str,
        *,
        working_dir: Path | str | None = None,
        available_tools: Sequence[str] | None = None,
        os_name: str | None = None,
    ) -> ActivationEvaluation | None:
        """Evaluate one skill's declared conditions, or None for an unknown skill."""
        skill = self.get_skill(name)
        if skill is None:
            return None
        return evaluate_activation(
            skill.activation,
            working_dir=working_dir,
            available_tools=available_tools,
            os_name=os_name,
        )

    def is_activated(
        self,
        name: str,
        *,
        working_dir: Path | str | None = None,
        available_tools: Sequence[str] | None = None,
        os_name: str | None = None,
    ) -> bool:
        """Whether the skill exists and its activation conditions hold."""
        evaluation = self.activation_evaluation(
            name, working_dir=working_dir, available_tools=available_tools,
            os_name=os_name,
        )
        return evaluation is not None and evaluation.active

    def handle_change(self, event_type: str) -> bool:
        """Invalidate the provider observation when a skills/change arrives."""
        if event_type != "skills/change":
            return False
        self._scan_fingerprint = None
        log.info("skills.change_invalidated")
        return True

    def search_skills(self, query: str) -> list[SkillInfo]:
        """Search available skills by name, description, or tags."""
        self._ensure_fresh()
        self._refresh_availability()
        query_lower = query.lower()
        results: list[SkillInfo] = []
        for skill in self._index.values():
            if not getattr(skill, "enabled", True):
                continue
            if (query_lower in skill.name.lower()
                    or query_lower in skill.description.lower()
                    or any(query_lower in t.lower() for t in skill.tags)):
                results.append(skill)
        return sorted(results, key=lambda s: s.name)

    @property
    def skill_count(self) -> int:
        """Number of currently available (enabled) skills."""
        return len([s for s in self._index.values() if getattr(s, "enabled", True)])

    @property
    def categories(self) -> list[str]:
        """Return all unique categories of available skills."""
        return sorted(set(
            s.category for s in self._index.values()
            if s.category and getattr(s, "enabled", True)
        ))

    # -- trigger matching ------------------------------------------------------

    def match_triggers(self, user_input: str) -> list[SkillInfo]:
        """Match user input against all skill triggers.

        Returns candidate skills sorted by specificity (command match first,
        then pattern matches).
        """
        # Strip leading/trailing whitespace
        text = user_input.strip()
        self._refresh_availability()

        # Phase 1: exact slash-command match
        if text.startswith("/"):
            cmd = text.split()[0].lower()  # e.g. "/arxiv"
            for skill in self._index.values():
                if not getattr(skill, "enabled", True):
                    continue
                for trigger in skill.triggers:
                    if skill.user_invocable and trigger.get("command", "").lower() == cmd:
                        return [skill]

        # Phase 2: regex pattern matching
        candidates: list[SkillInfo] = []
        for skill in self._index.values():
            if not getattr(skill, "enabled", True):
                continue
            for trigger in skill.triggers:
                pattern = trigger.get("pattern")
                if not pattern:
                    continue
                try:
                    if re.search(pattern, text, re.IGNORECASE):
                        candidates.append(skill)
                        break  # one match per skill is enough
                except re.error:
                    log.warning("skills.bad_trigger_regex",
                                skill=skill.name, pattern=pattern)

        return candidates

    # -- activation ------------------------------------------------------------

    async def activate(
        self,
        name: str,
        *,
        connected_servers: list[str] | None = None,
        configured_servers: list[str] | None = None,
        registry: Any | None = None,
        working_dir: Path | str | None = None,
        available_tools: Sequence[str] | None = None,
        os_name: str | None = None,
    ) -> str | None:
        """Activate a skill: read its full SKILL.md and return the body content.

        Returns None if the skill is not found.  Declared activation conditions
        are enforced fail-closed; an OS-only rule set evaluates against the
        current host when the caller supplies no context, while a path/tool
        condition needs the matching context dimension.
        """
        skill = self._index.get(name)
        if skill is None:
            return None
        if not getattr(skill, "enabled", True):
            raise PermissionError(f"skill is disabled for this installation ({skill.name})")
        from atlas.skills.source_policy import skill_load_allowed
        if not skill_load_allowed(skill):
            raise PermissionError(f"skill loading is disabled by source policy ({skill.name})")

        self._enforce_activation(
            skill, working_dir=working_dir, available_tools=available_tools,
            os_name=os_name,
        )

        blockers = [item for item in self.preflight_dependencies(
            name, connected_servers=connected_servers,
            configured_servers=configured_servers, registry=registry,
        ) if item["state"] != "satisfied"]
        if blockers:
            detail = ", ".join(
                f"{item['kind']}:{item['name']} ({item['state']})" for item in blockers
            )
            raise PermissionError("skill dependencies block activation: " + detail)

        parsed = _parse_skill_md(Path(skill.path))
        if parsed is None:
            return None

        _fm, body = parsed
        log.info("skills.activated", name=name)
        return body

    @staticmethod
    def _enforce_activation(
        skill: SkillInfo,
        *,
        working_dir: Path | str | None,
        available_tools: Sequence[str] | None,
        os_name: str | None,
    ) -> ActivationEvaluation:
        """Raise when declared conditions are not satisfied; else return the evaluation."""
        evaluation = evaluate_activation(
            skill.activation,
            working_dir=working_dir if working_dir is not None else Path.cwd(),
            available_tools=available_tools,
            os_name=os_name if os_name is not None else current_os(),
        )
        if not evaluation.active:
            detail = "; ".join(evaluation.reasons) or "declared activation conditions failed"
            raise PermissionError(
                f"skill activation conditions are not satisfied ({skill.name}): {detail}"
            )
        return evaluation

    async def activate_for_model(
        self,
        name: str,
        *,
        connected_servers: list[str] | None = None,
        configured_servers: list[str] | None = None,
        registry: Any | None = None,
        working_dir: Path | str | None = None,
        available_tools: Sequence[str] | None = None,
        os_name: str | None = None,
    ) -> str | None:
        """Activate a skill for model use, enforcing its frontmatter policy."""
        skill = self.get_skill(name)
        if skill is not None and skill.disable_model_invocation:
            raise PermissionError(f"model invocation is disabled for skill ({name})")
        return await self.activate(
            name, connected_servers=connected_servers,
            configured_servers=configured_servers, registry=registry,
            working_dir=working_dir, available_tools=available_tools, os_name=os_name,
        )

    # -- dependency checking ---------------------------------------------------

    def check_dependencies(
        self,
        name: str,
        *,
        connected_servers: list[str] | None = None,
    ) -> dict[str, bool]:
        """Check if a skill's dependencies are satisfied.

        Args:
            name: Skill name.
            connected_servers: List of currently connected MCP server names.

        Returns:
            Dict mapping dependency names to satisfied (True/False).
        """
        dependencies = self.preflight_dependencies(
            name, connected_servers=connected_servers, configured_servers=connected_servers,
        )
        kind_aliases = {"mcp_servers": "mcp", "python_packages": "python", "commands": "command"}
        return {
            f"{kind_aliases.get(item['kind'], item['kind'])}:{item['name']}":
            item["state"] == "satisfied"
            for item in dependencies
        }

    def preflight_dependencies(
        self,
        name: str,
        *,
        connected_servers: list[str] | None = None,
        configured_servers: list[str] | None = None,
        registry: Any | None = None,
    ) -> list[dict[str, Any]]:
        """Return the structured dependency state without making environment changes."""
        skill = self._index.get(name)
        if skill is None:
            return []
        return dependency_preflight(
            skill.dependency_contract or skill.dependencies,
            connected_servers=set(connected_servers) if connected_servers is not None else None,
            configured_servers=set(configured_servers) if configured_servers is not None else None,
            registry=registry,
        )


# ---------------------------------------------------------------------------
# Source assembly (E2) — one shared index, stable priorities
# ---------------------------------------------------------------------------

# Higher priority wins duplicate skill names. The ladder mirrors the custom
# command sources (atlas/runtime/commands.py): bundled Atlas lowest, then
# opt-in Hermes, user-level Claude/DSH, project-level Claude/DSH, plugins on
# top. DSH's own ladder is lower-wins, so its relative order is inverted here:
# project-dsh > project-agents > runtime > custom > user-dsh > user-agents >
# bundled.
SKILL_SOURCE_PRIORITY = {
    "atlas": 10, "library": 11, "atlas-user": 12, "hermes": 15,
    "user-agents": 18, "user-dsh": 19, "claude-user": 20,
    "custom": 22, "runtime": 25, "claude-project": 30,
    "project-agents": 38, "project-dsh": 40, "plugin": 60, "bundled": 5,
}

# Sources whose roots belong to one workspace. The shared server manager must
# never keep them for a process-wide default workspace; each run composes only
# its own via :func:`project_skill_sources`.
PROJECT_SKILL_SOURCE_NAMES = frozenset({"claude-project", "project-dsh", "project-agents"})


def project_skill_sources(workspace: Path | str | None) -> list[SkillSource]:
    """Sources rooted inside one workspace (DSH/Claude project conventions).

    ``claude-project`` is always declared when a workspace exists (an absent
    directory indexes nothing); the DSH roots join only when present, matching
    :func:`default_skill_sources`. No workspace means no project sources.
    """
    if not workspace:
        return []
    project_root = Path(workspace).expanduser()
    sources = [SkillSource(
        "claude-project", project_root / ".claude" / "skills",
        SKILL_SOURCE_PRIORITY["claude-project"],
    )]
    for name, root in (
        ("project-dsh", project_root / ".dsh" / "skills"),
        ("project-agents", project_root / ".agents" / "skills"),
    ):
        if root.is_dir():
            sources.append(SkillSource(name, root, SKILL_SOURCE_PRIORITY[name]))
    return sources


def plugin_skill_sources(
    plugin_skills: Mapping[str, Sequence[Path | str]],
) -> list[SkillSource]:
    """Build one source per plugin-contributed skill directory.

    Names follow ``plugin:<plugin>:<skill-dir>`` so a whole plugin family can
    be swapped atomically via ``SkillManager.replace_skill_sources("plugin:", …)``
    when plugins are installed, disabled, or uninstalled.
    """
    sources: list[SkillSource] = []
    for plugin_id in sorted(plugin_skills):
        for directory in plugin_skills[plugin_id]:
            sources.append(SkillSource(
                f"plugin:{plugin_id}:{Path(directory).name}",
                Path(directory), SKILL_SOURCE_PRIORITY["plugin"], layout="single",
            ))
    return sources


def skill_source_config_overrides(config: Any | None) -> dict[str, Any]:
    """Translate the ``[extensions]`` skill-root keys into source kwargs.

    Reuses the plain-config convention used by the extension skill roots (no
    separate schema registry): values are read from ``atlas.toml``/the expert
    overlay through ``AtlasConfig.get``. The keys are:

    - ``extensions.custom_skill_dirs``: one path or a list of paths, each
      becoming its own ``custom:<name>`` source (priority 22).
    - ``extensions.runtime_skills_dir``: one directory (priority 25).
    - ``extensions.bundled_skills_dir``: one directory (priority 5).
    - ``extensions.external_skills``: one directory (priority 15). The retired
      ``extensions.hermes_skills`` spelling remains a deprecated alias; the new
      key wins when both are set.

    Missing, blank and wrongly-typed values are ignored, so a stale config can
    never prevent boot. The returned paths are passed through unchanged to
    :func:`default_skill_sources`, which drops any that are not directories.
    """
    if config is None:
        return {}
    overrides: dict[str, Any] = {}
    custom = config.get("extensions.custom_skill_dirs", None)
    if isinstance(custom, str):
        custom = [custom]
    if isinstance(custom, (list, tuple)):
        directories = [
            value.strip() for value in custom
            if isinstance(value, str) and value.strip()
        ]
        if directories:
            overrides["custom_skill_dirs"] = directories
    for key, kwargs_key in (
        ("extensions.runtime_skills_dir", "runtime_skills_dir"),
        ("extensions.bundled_skills_dir", "bundled_skills_dir"),
    ):
        value = config.get(key, None)
        if isinstance(value, str) and value.strip():
            overrides[kwargs_key] = value.strip()
    external = config.get("extensions.external_skills", None)
    legacy_external = config.get("extensions.hermes_skills", None)
    external_set = isinstance(external, str) and bool(external.strip())
    legacy_external_set = isinstance(legacy_external, str) and bool(legacy_external.strip())
    if external_set:
        if legacy_external_set:
            log.warning(
                "config.legacy_key_ignored",
                key="extensions.hermes_skills",
                preferred="extensions.external_skills",
            )
        overrides["external_skills_dir"] = external.strip()
    elif legacy_external_set:
        log.warning(
            "config.deprecated_key",
            key="extensions.hermes_skills",
            replacement="extensions.external_skills",
        )
        overrides["external_skills_dir"] = legacy_external.strip()
    return overrides


def default_skill_sources(
    workspace: Path | str | None = None,
    atlas_home: Path | str | None = None,
    plugin_skills: Mapping[str, Sequence[Path | str]] | None = None,
    hermes_skills_dir: Path | str | None = None,
    user_home: Path | str | None = None,
    custom_skill_dirs: Sequence[Path | str] = (),
    runtime_skills_dir: Path | str | None = None,
    bundled_skills_dir: Path | str | None = None,
    external_skills_dir: Path | str | None = None,
) -> list[SkillSource]:
    """Assemble every skill source feeding the single shared Atlas index.

    - ``atlas``: the built-in repository skills dir (priority 10, category
      layout). Atlas' own directory convention is unchanged: user-acquired
      skills install under ``<skills dir>/community/<name>`` and stay inside
      this source. ``atlas_home/<name>`` overrides the root for tests or
      read-only installs.
    - ``hermes``: third-party Hermes skills, only when the caller passes a
      directory (the server accepts ``extensions.external_skills`` and its
      deprecated ``extensions.hermes_skills`` alias).
    - ``claude-user``: ``~/.claude/skills`` (priority 20).
    - ``claude-project``: ``<workspace>/.claude/skills`` (priority 30).
    - ``user-dsh`` / ``user-agents``: ``~/.dsh/skills`` / ``~/.agents/skills``
      (priorities 19/18), added only when the directory exists.
    - ``project-dsh`` / ``project-agents``: ``<workspace>/.dsh/skills`` /
      ``<workspace>/.agents/skills`` (priorities 40/38), added only when the
      directory exists so the source list stays unchanged otherwise.
    - ``custom:<name>``: caller-provided extra skill directories (priority 22);
      each root is one source because a source owns exactly one directory.
    - ``runtime`` / ``bundled``: optional runtime and packaged roots (priorities
      25/5), added only when the caller passes an existing directory. The
      ``runtime`` source is a filesystem directory scanned like every other
      source; it is deliberately not a virtual provider hook — a provider that
      materialises skills without SKILL.md files would need its own capability,
      not this source list.
    - ``plugin:*``: caller-provided plugin skill dirs (priority 60).
    """
    atlas_root = Path(atlas_home).expanduser() / "skills" if atlas_home else SKILLS_DIR
    sources = [SkillSource("atlas", atlas_root, SKILL_SOURCE_PRIORITY["atlas"], layout="category")]
    if bundled_skills_dir:
        bundled_root = Path(bundled_skills_dir).expanduser()
        if bundled_root.is_dir():
            sources.append(SkillSource(
                "bundled", bundled_root, SKILL_SOURCE_PRIORITY["bundled"], layout="category",
            ))
    # Test/isolation seam: when ATLAS_SKILLS_HOME is set, BUILTIN skills keep
    # loading from the repository root (read-only) while user-acquired skills
    # (market installs, X2 recordings, X5 candidates) land in the temp root —
    # suites never write the repo. Priority sits just below the builtins so a
    # same-name builtin still wins.
    env_home = os.environ.get("ATLAS_SKILLS_HOME", "").strip()
    if env_home and not atlas_home:
        sources.append(SkillSource(
            "atlas-user", Path(env_home), SKILL_SOURCE_PRIORITY["atlas-user"],
            layout="category",
        ))
    # Skills fetched on demand from the library catalog (data/library/skills/<category>/<name>).
    from atlas.library.runtime import library_skills_dir

    sources.append(SkillSource(
        "library", library_skills_dir(), SKILL_SOURCE_PRIORITY["library"], layout="category",
    ))
    # The new generic option wins if both spellings are supplied. Keep the old
    # parameter as a compatibility alias for callers outside this repository.
    selected_external_skills = external_skills_dir or hermes_skills_dir
    if selected_external_skills:
        sources.append(SkillSource(
            "hermes", Path(selected_external_skills).expanduser(),
            SKILL_SOURCE_PRIORITY["hermes"], layout="category",
        ))
    home = Path(user_home).expanduser() if user_home else Path.home()
    sources.append(SkillSource(
        "claude-user", home / ".claude" / "skills", SKILL_SOURCE_PRIORITY["claude-user"],
    ))
    for name, root in (
        ("user-dsh", home / ".dsh" / "skills"),
        ("user-agents", home / ".agents" / "skills"),
    ):
        if root.is_dir():
            sources.append(SkillSource(name, root, SKILL_SOURCE_PRIORITY[name]))
    if workspace:
        sources.extend(project_skill_sources(workspace))
    if runtime_skills_dir:
        runtime_root = Path(runtime_skills_dir).expanduser()
        if runtime_root.is_dir():
            sources.append(SkillSource(
                "runtime", runtime_root, SKILL_SOURCE_PRIORITY["runtime"],
            ))
    seen_custom: set[str] = set()
    for index, directory in enumerate(custom_skill_dirs):
        custom_root = Path(directory).expanduser()
        if not custom_root.is_dir():
            continue
        name = f"custom:{custom_root.name or index}"
        if name in seen_custom:
            name = f"{name}:{index}"
        seen_custom.add(name)
        sources.append(SkillSource(name, custom_root, SKILL_SOURCE_PRIORITY["custom"]))
    sources.extend(plugin_skill_sources(plugin_skills or {}))
    return sources
