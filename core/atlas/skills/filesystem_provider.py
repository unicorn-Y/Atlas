"""Multi-directory filesystem discovery for Agent Skills.

This is Atlas' counterpart to DSH's ``@deepseek-ai/dsh-skill-filesystem``
provider, adapted to the existing :class:`~atlas.skills.SkillManager` rather
than introducing a second catalog.  It adds the pieces the manager did not own:

* one deterministic root ladder with explicit tiers —
  ``builtin -> global -> project`` — where a project skill wins a same-name
  collision, then global, then builtin;
* per-file isolation: a corrupt/invalid ``SKILL.md`` becomes a structured
  entry in ``invalid_skills`` while every other skill keeps loading;
* snapshot-based hot reload detection: added, removed and edited files are
  identified from an ``(path, mtime_ns, size)`` fingerprint on every refresh;
* a :meth:`FileSystemSkillProvider.attach` bridge that registers the provider's
  roots as ordinary :class:`~atlas.skills.SkillSource` objects, so the single
  SkillManager index and all existing API surfaces stay authoritative.

Nothing is read outside a root: discovery canonicalizes each candidate and
skips a skill whose instruction file physically resolves elsewhere (junction or
symlink escape), recording the denial instead of following it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from atlas.safety.fs_sandbox import (
    FsSandboxError,
    SandboxedFileSystem,
    is_path_under,
)
from atlas.skills import (
    SkillInfo,
    SkillSource,
    _frontmatter_to_skill_info,
    parse_skill_document,
)

log = structlog.get_logger()

__all__ = [
    "FileSystemSkillProvider",
    "SkillProviderRefresh",
    "SkillProviderSnapshot",
    "SkillRoot",
    "TIER_PRIORITIES",
]

TIER_PRIORITIES: dict[str, int] = {
    "builtin": 10,
    "global": 20,
    "custom": 25,
    "project": 30,
}

_LAYOUTS = frozenset({"auto", "category", "flat", "single"})
_LAYOUT_EXACT = {"category": 3, "flat": 2, "single": 1}
_LAYOUT_AUTO = frozenset({2, 3})
_CANONICAL_FS = SandboxedFileSystem()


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

    def to_source(self) -> SkillSource:
        return SkillSource(
            self.name, self.path, self.effective_priority, layout=self.layout,
        )


@dataclass(frozen=True)
class SkillProviderSnapshot:
    """One complete observation of the provider catalog."""

    skills: tuple[SkillInfo, ...]
    invalid_skills: tuple[dict[str, Any], ...]
    fingerprint: tuple[tuple[str, int, int], ...]
    complete: bool
    revision: int

    def get(self, name: str) -> SkillInfo | None:
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)


@dataclass(frozen=True)
class SkillProviderRefresh:
    """The delta a refresh observed plus the resulting snapshot."""

    changed: bool
    added: tuple[str, ...]
    removed: tuple[str, ...]
    modified: tuple[str, ...]
    snapshot: SkillProviderSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "added": list(self.added),
            "removed": list(self.removed),
            "modified": list(self.modified),
            "revision": self.snapshot.revision,
            "complete": self.snapshot.complete,
            "invalid_skills": [dict(item) for item in self.snapshot.invalid_skills],
        }


def _canonical(path: Path) -> str:
    return _CANONICAL_FS.canonical_target(path).target_key


def _allowed_parts(layout: str) -> frozenset[int] | None:
    if layout == "auto":
        return _LAYOUT_AUTO
    return frozenset({_LAYOUT_EXACT[layout]})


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

    def sources(self) -> list[SkillSource]:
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
        states: dict[str, tuple[int, int]] = {}
        errors: list[dict[str, Any]] = []
        for root in sorted(
            self._roots,
            key=lambda item: (item.effective_priority, item.name, str(item.path)),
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

    def _scan(
        self,
        states: Mapping[str, tuple[int, int]],
        root_errors: Iterable[dict[str, Any]] = (),
    ) -> SkillProviderSnapshot:
        index: dict[str, SkillInfo] = {}
        invalid: list[dict[str, Any]] = [dict(item) for item in root_errors]
        complete = not invalid
        roots = sorted(
            self._roots,
            key=lambda item: (item.effective_priority, item.name, str(item.path)),
        )
        for root in roots:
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
                if not self._follow_symlinked_skills and not is_path_under(
                    file_key, root_key, case_sensitive=None, physical=True,
                ):
                    complete = False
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
                document = parse_skill_document(skill_md)
                if not document.valid or document.frontmatter is None:
                    complete = False
                    raw_name = (
                        document.frontmatter.get("name")
                        if isinstance(document.frontmatter, dict) else None
                    )
                    invalid.append(document.to_warning(
                        source=root.name,
                        name=raw_name if isinstance(raw_name, str) else None,
                    ))
                    continue
                category_root = (
                    root.path
                    if root.layout == "category"
                    or (root.layout == "auto" and part_count == 3)
                    else None
                )
                errors: list[str] = []
                try:
                    info = _frontmatter_to_skill_info(
                        document.frontmatter, skill_md,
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
                            document.frontmatter.get("name")
                            if isinstance(document.frontmatter.get("name"), str)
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
        invalid.sort(key=lambda item: (str(item.get("path", "")), str(item.get("code", ""))))
        skills = tuple(sorted(index.values(), key=lambda item: (item.category, item.name)))
        fingerprint = tuple(sorted(
            (path, mtime_ns, size) for path, (mtime_ns, size) in states.items()
        ))
        previous = self._snapshot
        signature = tuple((skill.name, str(skill.path), skill.description) for skill in skills)
        previous_signature = (
            tuple((skill.name, str(skill.path), skill.description) for skill in previous.skills)
            if previous is not None else None
        )
        if previous_signature != signature:
            self._revision += 1
        self._snapshot = SkillProviderSnapshot(
            skills=skills,
            invalid_skills=tuple(invalid),
            fingerprint=fingerprint,
            complete=complete,
            revision=self._revision,
        )
        self._file_states = dict(states)
        log.info(
            "skills.provider_scanned", roots=len(roots), skills=len(skills),
            invalid=len(invalid), complete=complete,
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
                )
        else:
            added = tuple(sorted(states))
            removed = ()
            modified = ()
        snapshot = self._scan(states, errors)
        return SkillProviderRefresh(
            changed=bool(added or removed or modified or errors or force),
            added=added, removed=removed, modified=modified, snapshot=snapshot,
        )

    def invalidate(self) -> None:
        """Force the next observation to rescan even if the stat fingerprint matches."""
        self._file_states = {}
        self._snapshot = None

    def snapshot(self) -> SkillProviderSnapshot:
        return self.refresh().snapshot

    def list_skills(self, category: str | None = None) -> list[SkillInfo]:
        skills = list(self.refresh().snapshot.skills)
        if category:
            skills = [skill for skill in skills if skill.category == category]
        return skills

    def get_skill(self, name: str) -> SkillInfo | None:
        return self.refresh().snapshot.get(name)

    @property
    def invalid_skills(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.refresh().snapshot.invalid_skills]

    # Provider-protocol aliases: mirrors SkillManager.list/get.
    def list(self) -> list[SkillInfo]:
        return self.list_skills()

    def get(self, name: str) -> SkillInfo | None:
        return self.get_skill(name)

    def handle_change(self, event_type: str) -> bool:
        """Provider-protocol invalidation for a ``skills/change`` event."""
        if event_type != "skills/change":
            return False
        self.invalidate()
        return True
