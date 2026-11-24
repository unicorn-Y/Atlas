"""Discover and merge project instruction files for the active workspace.

The directory walk and AGENTS fallback behavior follow Codex's project-doc
loader (``core/src/agents_md.rs``). Atlas-specific instruction filenames are
included alongside ``AGENTS.md`` so existing workspace conventions continue
to work.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Iterable


DEFAULT_MAX_BYTES = 32_768
DEFAULT_MAX_SOURCE_BYTES = 1_048_576
_GLOBAL_INSTRUCTION_ROOTS = (Path(".atlas"), Path(".agents"))
_GLOBAL_INSTRUCTION_CANDIDATES = (Path("AGENTS.md"), Path("CLAUDE.md"))
_SOURCE_GLOBAL = "global"
_SOURCE_PROJECT = "project"
_SOURCE_SUBDIRECTORY = "subdirectory"
_ATLAS_RULE_FILES = (
    Path("CLAUDE.md"),
    Path(".claude") / "CLAUDE.md",
    Path("CLAUDE.local.md"),
    Path(".claude") / "AGENTS.md",
    Path(".atlas") / "NOTES.md",
    Path(".atlas") / "rules.md",
)


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _nearest_project_root(cwd: Path) -> Path:
    """Return the closest git worktree/repository root, or cwd if none exists."""
    for directory in (cwd, *cwd.parents):
        try:
            if (directory / ".git").exists():
                return directory
        except OSError:
            continue
    return cwd


def project_instruction_root(workspace: str | Path) -> Path:
    """Resolve the same repository boundary used by initial instruction loading."""
    cwd = Path(workspace).resolve()
    return _nearest_project_root(cwd)


def _source_key(path: str | Path) -> str:
    try:
        return str(Path(path).expanduser().resolve(strict=False)).casefold()
    except (OSError, RuntimeError, ValueError):
        return str(path).replace("\\", "/").casefold()


def snapshot_project_instructions(rules: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    snapshot: dict[str, dict[str, Any]] = {}
    for rule in rules:
        path = str(rule.get("path") or "").strip()
        if not path:
            continue
        content = str(rule.get("content") or "")
        snapshot[_source_key(path)] = {
            **rule,
            "path": path,
            "content": content,
            "revision": hashlib.sha256(content.encode("utf-8")).hexdigest()[:16],
        }
    return snapshot


def refresh_project_instructions(
    workspace: str | Path,
    touched_paths: Iterable[str | Path],
    *,
    project_root: str | Path,
    previous: dict[str, dict[str, Any]],
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Reconcile trusted instruction sources after a successful local file tool.

    Existing sources are compared only when they govern a touched directory.
    Missing files are reported as removed only for ``FileNotFoundError``;
    permission/read errors leave the last known source intact.
    """
    if str(workspace).strip().casefold().startswith("ssh://"):
        return [], previous
    root = Path(project_root).resolve()
    next_snapshot = dict(previous)
    updates: dict[tuple[str, str], dict[str, Any]] = {}
    seen_scopes: set[Path] = set()

    for raw in touched_paths:
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = Path(workspace) / candidate
            resolved = candidate.resolve(strict=False)
            if not _inside(resolved, root):
                continue
            scope = resolved if resolved.is_dir() else resolved.parent
        except (OSError, RuntimeError, ValueError):
            continue
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)

        current_rules = load_layered_instructions(
            scope, trusted=True, project_root=root, max_bytes=max_bytes,
            include_global=False,
        )
        current = snapshot_project_instructions(current_rules)
        previous_scope = {
            key: item for key, item in next_snapshot.items()
            if _inside(scope, Path(str(item.get("path") or "")).parent.resolve(strict=False))
        }

        for key, item in current.items():
            old = next_snapshot.get(key)
            if old is None or old.get("revision") != item.get("revision"):
                state = "added" if old is None else "changed"
                change_id = hashlib.sha256(
                    f"{key}\0{state}\0{item.get('revision', '')}".encode("utf-8"),
                ).hexdigest()[:16]
                update = {**item, "state": state, "change_id": change_id}
                updates[(key, state)] = update
            next_snapshot[key] = item

        for key, old in previous_scope.items():
            if key in current:
                continue
            old_path = Path(str(old.get("path") or ""))
            try:
                old_path.stat()
            except FileNotFoundError:
                state = "removed"
            except OSError:
                # An inaccessible source is not proof of deletion.
                continue
            else:
                try:
                    resolved_old = old_path.resolve(strict=True)
                except (OSError, RuntimeError, ValueError):
                    continue
                if not _inside(resolved_old, root):
                    state = "deactivated"
                elif old_path.name == "AGENTS.md" and (old_path.parent / "AGENTS.override.md").is_file():
                    state = "overridden"
                else:
                    # The file still exists but was not loaded (for example a
                    # read/size-budget failure); preserve its last known state.
                    continue
            updates[(key, state)] = {
                "path": str(old.get("path") or old_path),
                "state": state,
                "revision": old.get("revision", ""),
                "change_id": hashlib.sha256(
                    f"{key}\0{state}\0{old.get('revision', '')}".encode("utf-8"),
                ).hexdigest()[:16],
            }
            next_snapshot.pop(key, None)

    return list(updates.values()), next_snapshot


def _directories(root: Path, cwd: Path) -> Iterable[Path]:
    """Yield each ancestor exactly once, from root through cwd."""
    chain: list[Path] = []
    current = cwd
    while True:
        chain.append(current)
        if current == root:
            break
        parent = current.parent
        if parent == current or not _inside(parent, root):
            return
        current = parent
    yield from reversed(chain)


def _global_instruction_files(
    global_roots: Iterable[str | Path] | None = None,
) -> list[tuple[Path, str]]:
    """Ordered user-global instruction candidates (Atlas home, then agents root)."""
    roots = [Path(item).expanduser() for item in global_roots] if global_roots is not None else [
        Path.home() / relative for relative in _GLOBAL_INSTRUCTION_ROOTS
    ]
    candidates: list[tuple[Path, str]] = []
    for root in roots:
        for relative in _GLOBAL_INSTRUCTION_CANDIDATES:
            candidates.append((root / relative, str(root / relative)))
    return candidates


def _instruction_group(source: str, scope: Path | str, name: str) -> str:
    """Candidate group used for content dedup, mirroring DSH's grouping."""
    if source == _SOURCE_GLOBAL:
        return f"global:{name.casefold()}"
    return f"{Path(scope)}:{name.casefold()}"


def load_layered_instructions(
    workspace: str | Path,
    *,
    trusted: bool = True,
    project_root: str | Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    include_global: bool = True,
    global_roots: Iterable[str | Path] | None = None,
) -> list[dict[str, Any]]:
    """Load instructions as a deterministic global → root → subdirectory chain.

    Precedence is exactly the returned order: every section carries ``source``
    (``global`` / ``project`` / ``subdirectory``), ``scope`` (its directory),
    ``depth`` (0 for user-global, 1 for the project root, growing by one per
    descendant directory), and a monotonically increasing ``precedence``.
    Later sections have the final word, so a subdirectory's instruction file
    overrides the project root's, which overrides the user-global file.

    Duplicate real paths are read once; trimmed-content duplicates collapse
    within the same candidate group (the same directory and candidate name, or
    the same candidate name across the two global roots), keeping the earliest
    section. Each file is capped by ``max_source_bytes`` and the whole chain by
    ``max_bytes``; both truncations are reported on the section.
    """
    if not trusted or max_bytes <= 0:
        return []
    try:
        cwd = Path(workspace).resolve()
        root = Path(project_root).resolve() if project_root is not None else _nearest_project_root(cwd)
    except (OSError, RuntimeError, ValueError):
        return []
    if not _inside(cwd, root):
        return []

    sections: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()
    seen_content: dict[str, set[str]] = {}
    remaining = max_bytes
    precedence = 0

    def add_file(
        path: Path, *, source: str, scope: Path, depth: int, display: str,
    ) -> None:
        nonlocal remaining, precedence
        if remaining <= 0:
            return
        try:
            if not path.is_file():
                return
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return
        if resolved in seen_paths:
            return
        if source != _SOURCE_GLOBAL and not _inside(resolved, root):
            return
        read_cap = min(max_source_bytes, remaining) if max_source_bytes > 0 else remaining
        if read_cap <= 0:
            return
        try:
            with path.open("rb") as stream:
                raw = stream.read(read_cap + 1)
        except (OSError, RuntimeError, ValueError):
            return
        truncated = len(raw) > read_cap
        if truncated:
            raw = raw[:read_cap]
        content = raw.decode("utf-8-sig", errors="replace").strip()
        if not content:
            return
        group = _instruction_group(source, scope, path.name)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        group_digests = seen_content.setdefault(group, set())
        if digest in group_digests:
            return
        group_digests.add(digest)
        seen_paths.add(resolved)
        sections.append({
            "path": display,
            "content": content,
            "bytes": len(raw),
            "truncated": truncated,
            "source": source,
            "scope": str(scope),
            "depth": depth,
            "precedence": precedence,
        })
        remaining -= len(raw)
        precedence += 1

    if include_global:
        for path, display in _global_instruction_files(global_roots):
            add_file(path, source=_SOURCE_GLOBAL, scope=path.parent, depth=0, display=display)

    for directory in _directories(root, cwd):
        depth = 1 + len(directory.relative_to(root).parts)
        source = _SOURCE_PROJECT if directory == root else _SOURCE_SUBDIRECTORY
        agent_override = directory / "AGENTS.override.md"
        try:
            agent_file = agent_override if agent_override.is_file() else directory / "AGENTS.md"
        except OSError:
            agent_file = directory / "AGENTS.md"
        candidates = [directory / relative for relative in _ATLAS_RULE_FILES]
        candidates.append(agent_file)
        for candidate in candidates:
            add_file(candidate, source=source, scope=directory, depth=depth, display=str(candidate))
    return sections


def load_project_instructions(
    workspace: str | Path,
    *,
    trusted: bool = True,
    project_root: str | Path | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_source_bytes: int = DEFAULT_MAX_SOURCE_BYTES,
    include_global: bool = True,
) -> list[dict[str, Any]]:
    """Existing call-site entry point; now returns the full layered chain.

    The nearest ``.git`` ancestor defines the default project boundary. User
    global instructions (``~/.atlas`` then ``~/.agents``) are prepended, then
    every ancestor from the repository root down to ``workspace`` is appended,
    so more local directories have the final word.
    """
    return load_layered_instructions(
        workspace, trusted=trusted, project_root=project_root, max_bytes=max_bytes,
        max_source_bytes=max_source_bytes, include_global=include_global,
    )


def render_instruction_sections(
    sections: Iterable[dict[str, Any]], *, max_chars: int = 0,
) -> str:
    """Render loaded sections in precedence order with explicit source labels."""
    labels = {
        _SOURCE_GLOBAL: "Global instructions",
        _SOURCE_PROJECT: "Project instructions",
        _SOURCE_SUBDIRECTORY: "Directory instructions",
    }
    chunks: list[str] = []
    budget = max_chars if max_chars > 0 else 0
    for section in sections:
        text = str(section.get("content") or "").strip()
        if not text:
            continue
        label = labels.get(str(section.get("source") or ""), "Instructions")
        block = f"[{label} — {section.get('path') or ''}]\n{text}"
        if budget:
            if budget <= 0:
                break
            block = block[:budget]
            budget -= len(block)
        chunks.append(block)
    return "\n\n".join(chunks)

