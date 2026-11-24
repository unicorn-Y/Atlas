"""The single filesystem discovery engine for Agent Skills.

This is Atlas' counterpart to DSH's ``@deepseek-ai/dsh-skill-filesystem``
provider.  It is the **only** place that walks a skill root, parses a
``SKILL.md`` and decides which same-name skill wins; ``SkillManager`` delegates
to it instead of keeping a second scan implementation (PACK-41 removed that
duplicate track).

It owns:

* one deterministic root ladder with explicit tiers —
  ``builtin -> global -> project`` — where a project skill wins a same-name
  collision, then global, then builtin;
* per-file isolation: a corrupt/invalid ``SKILL.md`` becomes a structured entry
  in ``invalid_skills`` while every other skill keeps loading;
* snapshot-based hot reload detection: added, removed and edited files are
  identified from a ``(path, mtime_ns, size)`` fingerprint on every refresh;
* digest-diff retirement: every winning skill records a SHA-256 digest of its
  instruction file, and :func:`digest_diff` reports ``added``/``updated``/
  ``retired``/``unchanged`` names so a durable catalog retires removed skills
  instead of resurrecting them;
* a :meth:`FileSystemSkillProvider.attach` bridge that registers the provider's
  roots as ordinary :class:`~atlas.skills.SkillSource` objects, so the single
  ``SkillManager`` index and all existing API surfaces stay authoritative.

Nothing is read outside a root: discovery canonicalizes each candidate and
skips a skill whose instruction file physically resolves elsewhere (junction or
symlink escape), recording the denial instead of following it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from atlas.safety.fs_sandbox import (
    FsSandboxError,
    SandboxedFileSystem,
    is_path_under,
)

log = structlog.get_logger()

__all__ = [
    "FileSystemSkillProvider",
    "LAYOUT_AUTO_PARTS",
    "LAYOUT_PARTS",
    "SkillDiscoveryObservation",
    "SkillProviderRefresh",
    "SkillProviderSnapshot",
    "SkillRoot",
    "TIER_PRIORITIES",
    "digest_diff",
    "scan_skill_roots",
    "skill_roots_from_sources",
    "stat_skill_roots",
]

TIER_PRIORITIES: dict[str, int] = {
    "builtin": 10,
    "global": 20,
    "custom": 25,
    "project": 30,
}

_LAYOUTS = frozenset({"auto", "category", "flat", "single"})
LAYOUT_PARTS: dict[str, int] = {"single": 1, "flat": 2, "category": 3}
LAYOUT_AUTO_PARTS = frozenset({2, 3})
_CANONICAL_FS = SandboxedFileSystem()
PathParser = Callable[[Path], "tuple[dict[str, Any], str] | None"]


def _skills_api() -> Any:
    """Late-bound ``atlas.skills`` so this module can be imported by it."""
    from atlas import skills as skill_api

    return skill_api


def _default_parse(path: Path) -> tuple[dict[str, Any], str] | None:
    """Resolve ``atlas.skills._parse_skill_md`` per call.

    Resolving through the module on every call keeps the historical
    monkeypatch seam (``atlas.skills._parse_skill_md``) effective even though
    the scan itself now lives here.
    """
    return _skills_api()._parse_skill_md(path)


@dataclass(frozen=True)
class SkillRoot:
    """One directory contributing skills to the provider catalog.

    ``tier`` selects the default precedence (project outranks global outranks
    builtin); an explicit ``priority`` overrides it.  ``auto`` accepts both the
    Atlas category layout (``<root>/<category>/<skill>/SKILL.md``) and the flat
    ``<root>/<skill>/SKILL.md`` layout DSH project/user roots use.
    """

    name: str
    path: Path
    tier: str = "global"
    priority: int | None = None
    layout: str = "auto"

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("skill root requires a non-empty name")
        if self.tier not in TIER_PRIORITIES:
            raise ValueError(f"skill root tier must be one of {sorted(TIER_PRIORITIES)}")
        if self.layout not in _LAYOUTS:
            raise ValueError(f"skill root layout must be one of {sorted(_LAYOUTS)}")
        if self.priority is not None and not isinstance(self.priority, int):
            raise ValueError("skill root priority must be an integer")
        object.__setattr__(self, "path", Path(self.path).expanduser())

    @property
    def effective_priority(self) -> int:
        return self.priority if self.priority is not None else TIER_PRIORITIES[self.tier]

    def to_source(self) -> Any:
        from atlas.skills import SkillSource

        return SkillSource(
            self.name, self.path, self.effective_priority, layout=self.layout,
        )

    @classmethod
    def from_source(cls, source: Any) -> SkillRoot:
        """Build a root from one :class:`~atlas.skills.SkillSource`."""
        return cls(
            str(source.name), Path(source.root),
            "custom", priority=int(source.priority), layout=str(source.layout),
        )


def skill_roots_from_sources(sources: Iterable[Any]) -> tuple[SkillRoot, ...]:
    """The provider's roots for a set of ``SkillSource`` records."""
    return tuple(SkillRoot.from_source(source) for source in sources)


@dataclass(frozen=True)
class SkillDiscoveryObservation:
    """One complete scan of a root ladder (the shared engine's output)."""

    skills: tuple[Any, ...]
    invalid_skills: tuple[dict[str, Any], ...]
    fingerprint: tuple[tuple[str, int, int], ...]
    digests: tuple[tuple[str, str], ...]
    complete: bool

    def get(self, name: str) -> Any | None:
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    @property
    def digest_map(self) -> dict[str, str]:
        return dict(self.digests)


@dataclass(frozen=True)
class SkillProviderSnapshot:
    """One complete observation of the provider catalog."""

    skills: tuple[Any, ...]
    invalid_skills: tuple[dict[str, Any], ...]
    fingerprint: tuple[tuple[str, int, int], ...]
    complete: bool
    revision: int
    digests: tuple[tuple[str, str], ...] = ()

    def get(self, name: str) -> Any | None:
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    @property
    def digest_map(self) -> dict[str, str]:
        return dict(self.digests)


@dataclass(frozen=True)
class SkillProviderRefresh:
    """The delta a refresh observed plus the resulting snapshot."""

    changed: bool
    added: tuple[str, ...]
    removed: tuple[str, ...]
    modified: tuple[str, ...]
    snapshot: SkillProviderSnapshot
    digest_diff: dict[str, list[str]] = field(
        default_factory=lambda: {
            "added": [], "updated": [], "retired": [], "unchanged": [],
        },
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "added": list(self.added),
            "removed": list(self.removed),
            "modified": list(self.modified),
            "revision": self.snapshot.revision,
            "complete": self.snapshot.complete,
            "invalid_skills": [dict(item) for item in self.snapshot.invalid_skills],
            "digest_diff": {key: list(value) for key, value in self.digest_diff.items()},
        }


def _canonical(path: Path) -> str:
    return _CANONICAL_FS.canonical_target(path).target_key


def _allowed_parts(layout: str) -> frozenset[int] | None:
    if layout == "auto":
        return LAYOUT_AUTO_PARTS
    return frozenset({LAYOUT_PARTS[layout]})


def digest_diff(
    previous: Mapping[str, str], current: Mapping[str, str],
) -> dict[str, list[str]]:
    """Diff two name→digest maps, retiring what disappeared.

    ``retired`` is the essential half: a skill that is gone from the current
    scan must be retired by any durable catalog, never left active because its
    old row still exists.  ``unchanged`` covers exact digest matches only, so a
    same-version content edit is ``updated`` (DSH's digest-diff contract).
    """
    result: dict[str, list[str]] = {
        "added": [], "updated": [], "retired": [], "unchanged": [],
    }
    for name, digest in current.items():
        prior = previous.get(name)
        if prior is None:
            result["added"].append(name)
        elif prior == digest:
            result["unchanged"].append(name)
        else:
            result["updated"].append(name)
    for name in previous:
        if name not in current:
            result["retired"].append(name)
    for names in result.values():
        names.sort()
    return result


def _resolve_parse(parse: PathParser | None) -> PathParser:
    return parse or _default_parse


def stat_skill_roots(
    roots: Sequence[SkillRoot],
) -> tuple[dict[str, tuple[int, int]], list[dict[str, Any]]]:
    """Cheap stat snapshot of every ``SKILL.md`` under every root.

    Per-root failures become structured ``source_error`` warnings instead of
    aborting the observation; they also mark the observation incomplete so the
    caller keeps its last-good catalog and retries on the next lookup.
    """
    states: dict[str, tuple[int, int]] = {}
    errors: list[dict[str, Any]] = []
    for root in sorted(
        roots, key=lambda item: (item.effective_priority, item.name, str(item.path)),
    ):
        if not root.path.is_dir():
            continue
        try:
            for path in root.path.rglob("SKILL.md"):
                stat = path.stat()
                states[str(path)] = (stat.st_mtime_ns, stat.st_size)
        except OSError as exc:
            errors.append({
                "path": str(root.path), "source": root.name, "name": None,
                "code": "source_error", "error": str(exc),
            })
    return states, errors


def scan_skill_roots(
    roots: Sequence[SkillRoot],
    *,
    states: Mapping[str, tuple[int, int]] | None = None,
    root_errors: Iterable[dict[str, Any]] = (),
    follow_symlinked_skills: bool = False,
    parse: PathParser | None = None,
) -> SkillDiscoveryObservation:
    """The one scan implementation: walk roots, parse files, pick winners.

    ``states`` may be a previously captured stat snapshot; otherwise the roots
    are stat-ed here.  ``complete`` is false for a failed root walk, an
    unreadable path, a damaged document or an unexpected conversion error — the
    historical retry contract.  A path-escape denial is a stable governance
    decision: it is recorded in ``invalid_skills`` but does not make the
    observation incomplete (otherwise an intentionally symlinked skill would
    force a full rescan on every catalog read).
    """
    api = _skills_api()
    parse_file = _resolve_parse(parse)
    if states is None:
        states, observed_errors = stat_skill_roots(roots)
        root_errors = (*root_errors, *observed_errors)

    index: dict[str, Any] = {}
    invalid: list[dict[str, Any]] = [dict(item) for item in root_errors]
    digests: dict[str, str] = {}
    complete = not invalid
    ordered = sorted(
        roots, key=lambda item: (item.effective_priority, item.name, str(item.path)),
    )
    for root in ordered:
        if not root.path.is_dir():
            continue
        allowed = _allowed_parts(root.layout)
        try:
            root_key = _canonical(root.path)
        except (FsSandboxError, OSError, ValueError) as exc:
            complete = False
            invalid.append({
                "path": str(root.path), "source": root.name, "name": None,
                "code": "source_error", "error": str(exc),
            })
            continue
        try:
            skill_files = sorted(
                (
                    path for path in root.path.rglob("SKILL.md")
                    if allowed is None
                    or len(path.relative_to(root.path).parts) in allowed
                ),
                key=lambda path: path.relative_to(root.path).as_posix().casefold(),
            )
        except OSError as exc:
            complete = False
            invalid.append({
                "path": str(root.path), "source": root.name, "name": None,
                "code": "source_error", "error": str(exc),
            })
            continue
        for skill_md in skill_files:
            part_count = len(skill_md.relative_to(root.path).parts)
            try:
                file_key = _canonical(skill_md)
            except (FsSandboxError, OSError, ValueError) as exc:
                complete = False
                invalid.append({
                    "path": str(skill_md), "source": root.name, "name": None,
                    "code": "unreadable_path", "error": str(exc),
                })
                continue
            if not follow_symlinked_skills and not is_path_under(
                file_key, root_key, case_sensitive=None, physical=True,
            ):
                invalid.append({
                    "path": str(skill_md), "source": root.name, "name": None,
                    "code": "escaped_skill_path",
                    "error": "SKILL.md resolves outside its skill root",
                })
                log.warning(
                    "skills.provider_escape_denied", source=root.name,
                    path=str(skill_md), blocked_path=file_key,
                )
                continue
            parsed = parse_file(skill_md)
            if parsed is None:
                complete = False
                document = api.parse_skill_document(skill_md)
                raw_name = (
                    document.frontmatter.get("name")
                    if isinstance(document.frontmatter, dict) else None
                )
                invalid.append(document.to_warning(
                    source=root.name,
                    name=raw_name if isinstance(raw_name, str) else None,
                ))
                continue
            frontmatter, _body = parsed
            category_root = (
                root.path
                if root.layout == "category"
                or (root.layout == "auto" and part_count == 3)
                else None
            )
            errors: list[str] = []
            try:
                info = api._frontmatter_to_skill_info(
                    frontmatter, skill_md,
                    skills_dir=category_root, errors=errors,
                )
            except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError,
                    RuntimeError, AssertionError) as exc:
                # isolate one damaged file
                complete = False
                invalid.append({
                    "path": str(skill_md), "source": root.name, "name": None,
                    "code": "unexpected_error",
                    "error": f"{type(exc).__name__}: {exc}",
                })
                log.warning(
                    "skills.provider_unexpected_skill_error",
                    path=str(skill_md), error=str(exc),
                )
                continue
            if info is None:
                invalid.append({
                    "path": str(skill_md), "source": root.name,
                    "name": (
                        frontmatter.get("name")
                        if isinstance(frontmatter.get("name"), str)
                        else None
                    ),
                    "code": "invalid_metadata",
                    "error": errors[0] if errors else "skill metadata is invalid",
                })
                continue
            info.source = root.name
            info.source_priority = root.effective_priority
            existing = index.get(info.name)
            if existing is not None:
                if existing.source_priority >= info.source_priority:
                    continue
                log.warning(
                    "skills.provider_override", name=info.name,
                    winner=str(skill_md), overridden=existing.path,
                )
            index[info.name] = info
            digests[info.name] = _digest_of(skill_md)

    invalid.sort(key=lambda item: (str(item.get("path", "")), str(item.get("code", ""))))
    skills = tuple(sorted(index.values(), key=lambda item: (item.category, item.name)))
    fingerprint = tuple(sorted(
        (path, mtime_ns, size) for path, (mtime_ns, size) in states.items()
    ))
    return SkillDiscoveryObservation(
        skills=skills,
        invalid_skills=tuple(invalid),
        fingerprint=fingerprint,
        digests=tuple(sorted(digests.items())),
        complete=complete,
    )


def _digest_of(path: Path) -> str:
    """SHA-256 of the instruction file; ``unavailable`` when it cannot be read."""
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return "unavailable"


class FileSystemSkillProvider:
    """Discover flattened skill roots with project-over-global precedence."""

    def __init__(
        self,
        roots: Sequence[SkillRoot],
        *,
        follow_symlinked_skills: bool = False,
    ) -> None:
        if not roots:
            raise ValueError("at least one skill root is required")
        names = [root.name for root in roots]
        if len(set(names)) != len(names):
            raise ValueError("skill root names must be unique")
        self._roots = tuple(roots)
        self._follow_symlinked_skills = bool(follow_symlinked_skills)
        self._file_states: dict[str, tuple[int, int]] = {}
        self._snapshot: SkillProviderSnapshot | None = None
        self._revision = 0
        self._attached: dict[int, tuple[Any, tuple[str, ...]]] = {}

    # -- introspection ----------------------------------------------------

    @property
    def roots(self) -> tuple[SkillRoot, ...]:
        return self._roots

    @property
    def revision(self) -> int:
        return self._revision

    @property
    def fingerprint(self) -> tuple[tuple[str, int, int], ...]:
        return tuple(sorted(
            (path, mtime_ns, size)
            for path, (mtime_ns, size) in self._file_states.items()
        ))

    @property
    def complete(self) -> bool:
        snapshot = self._snapshot
        return bool(snapshot and snapshot.complete)

    @property
    def digests(self) -> dict[str, str]:
        snapshot = self._snapshot
        return snapshot.digest_map if snapshot is not None else {}

    def sources(self) -> list[Any]:
        """The provider's roots as ordinary SkillManager sources."""
        return [root.to_source() for root in self._roots]

    def attach(self, manager: Any) -> list[str]:
        """Register every root on *manager* and rebuild its canonical index.

        The manager remains the single query surface; this provider only
        contributes its roots and keeps its own invalid-file diagnostics and
        hot-reload delta.  Returns the registered source names.
        """
        registered: list[str] = []
        for source in self.sources():
            manager.register_skill_source(source)
            registered.append(source.name)
        manager.scan_skills_sync()
        self._attached[id(manager)] = (manager, tuple(registered))
        return registered

    def detach(self, manager: Any) -> bool:
        """Remove roots this provider attached to *manager* and rescan."""
        record = self._attached.pop(id(manager), None)
        if record is None:
            return False
        _manager, names = record
        for name in names:
            try:
                manager.unregister_skill_source(name)
            except ValueError:
                # The built-in ``atlas`` source is manager-owned; leave it alone.
                continue
        manager.scan_skills_sync()
        return True

    # -- discovery --------------------------------------------------------

    def _current_states(self) -> tuple[dict[str, tuple[int, int]], list[dict[str, Any]]]:
        """Cheap stat snapshot; per-root failures become structured warnings."""
        return stat_skill_roots(self._roots)

    def _scan(
        self,
        states: Mapping[str, tuple[int, int]],
        root_errors: Iterable[dict[str, Any]] = (),
    ) -> SkillProviderSnapshot:
        observation = scan_skill_roots(
            self._roots, states=states, root_errors=root_errors,
            follow_symlinked_skills=self._follow_symlinked_skills,
        )
        previous = self._snapshot
        signature = tuple(
            (skill.name, str(skill.path), skill.description) for skill in observation.skills
        )
        previous_signature = (
            tuple(
                (skill.name, str(skill.path), skill.description)
                for skill in previous.skills
            ) if previous is not None else None
        )
        if previous_signature != signature:
            self._revision += 1
        self._snapshot = SkillProviderSnapshot(
            skills=observation.skills,
            invalid_skills=observation.invalid_skills,
            fingerprint=observation.fingerprint,
            complete=observation.complete,
            revision=self._revision,
            digests=observation.digests,
        )
        self._file_states = dict(states)
        log.info(
            "skills.provider_scanned", roots=len(self._roots),
            skills=len(observation.skills), invalid=len(observation.invalid_skills),
            complete=observation.complete,
        )
        return self._snapshot

    # -- public observation ----------------------------------------------

    def refresh(self, *, force: bool = False) -> SkillProviderRefresh:
        """Rescan when any SKILL.md was added, removed, or edited on disk."""
        states, errors = self._current_states()
        previous = self._file_states
        if self._snapshot is not None and not force:
            added = tuple(sorted(path for path in states if path not in previous))
            removed = tuple(sorted(path for path in previous if path not in states))
            modified = tuple(sorted(
                path for path, value in states.items()
                if path in previous and previous[path] != value
            ))
            if not added and not removed and not modified and not errors:
                return SkillProviderRefresh(
                    changed=False, added=(), removed=(), modified=(),
                    snapshot=self._snapshot,
                    digest_diff=digest_diff(
                        self._snapshot.digest_map, self._snapshot.digest_map,
                    ),
                )
        else:
            added = tuple(sorted(states))
            removed = ()
            modified = ()
        previous_digests = self._snapshot.digest_map if self._snapshot is not None else {}
        snapshot = self._scan(states, errors)
        diff = digest_diff(previous_digests, snapshot.digest_map)
        if diff["retired"]:
            log.info("skills.digest_retired", names=diff["retired"])
        return SkillProviderRefresh(
            changed=bool(added or removed or modified or errors or force),
            added=added, removed=removed, modified=modified, snapshot=snapshot,
            digest_diff=diff,
        )

    def invalidate(self) -> None:
        """Force the next observation to rescan even if the stat fingerprint matches."""
        self._file_states = {}
        self._snapshot = None

    def snapshot(self) -> SkillProviderSnapshot:
        return self.refresh().snapshot

    def list_skills(self, category: str | None = None) -> list[Any]:
        skills = list(self.refresh().snapshot.skills)
        if category:
            skills = [skill for skill in skills if skill.category == category]
        return skills

    def get_skill(self, name: str) -> Any | None:
        return self.refresh().snapshot.get(name)

    @property
    def invalid_skills(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.refresh().snapshot.invalid_skills]

    # Provider-protocol aliases: mirrors SkillManager.list/get.
    def list(self) -> list[Any]:
        return self.list_skills()

    def get(self, name: str) -> Any | None:
        return self.get_skill(name)

    def handle_change(self, event_type: str) -> bool:
        """Provider-protocol invalidation for a ``skills/change`` event."""
        if event_type != "skills/change":
            return False
        self.invalidate()
        return True
