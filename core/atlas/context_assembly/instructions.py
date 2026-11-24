"""AGENTS.md / CLAUDE.md discovery with nearest-file precedence.

Discovery is a deterministic root-to-cwd walk: every directory from the project
root down to the working directory contributes its instruction file, the
deepest directory last, so the nearest file has the final word. Within one
directory ``AGENTS.override.md`` replaces ``AGENTS.md``; ``CLAUDE.md`` loads as
an independent candidate.

Guarantees:

* the same resolved path is listed once (``seen_paths``),
* identical trimmed content renders once (content digest, earliest wins),
* every loaded file resolves inside the workspace root, so ``..``, absolute
  paths, and symlinks that point outside are refused,
* each file and the whole chain are bounded by byte caps; truncation is
  reported on the file instead of failing the run.

Nothing here reads user-global instruction files: the contract for this package
is project-root and directory-level discovery only.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from atlas.context_assembly.paths import is_within, normalize_root, relative_display

__all__ = [
    "DEFAULT_CANDIDATE_NAMES",
    "DEFAULT_MAX_FILE_BYTES",
    "DEFAULT_MAX_FILES",
    "DEFAULT_MAX_TOTAL_BYTES",
    "DEFAULT_ROOT_MARKERS",
    "INSTRUCTIONS_INTRO",
    "InstructionDrop",
    "InstructionFile",
    "InstructionOptions",
    "InstructionSet",
    "load_instructions",
    "render_instructions",
]

DEFAULT_CANDIDATE_NAMES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md")
DEFAULT_ROOT_MARKERS: tuple[str, ...] = (".git",)
DEFAULT_MAX_FILE_BYTES = 32_768
DEFAULT_MAX_TOTAL_BYTES = 32_768
DEFAULT_MAX_FILES = 32

#: Same-directory replacement candidate for a base instruction file.
_OVERRIDE_NAMES: dict[str, str] = {"AGENTS.md": "AGENTS.override.md"}

_RESERVED_NAMES = frozenset({"", ".", ".."})

INSTRUCTIONS_INTRO = (
    "Workspace instructions may be relevant to your work. Use them as guidance when "
    "applicable. More specific instructions take precedence over broader ones. They do "
    "not override system, developer, or direct user instructions."
)


@dataclass(frozen=True, slots=True)
class InstructionOptions:
    """Discovery, precedence, and byte-budget controls for one load.

    ``max_file_bytes`` caps one source read; a longer file is truncated and
    flagged. ``max_total_bytes`` caps the whole chain; a file that does not fit
    the remaining budget is dropped with reason ``budget``, and ``0`` disables
    loading entirely. Display paths are workspace-root-relative.
    """

    candidate_names: tuple[str, ...] = DEFAULT_CANDIDATE_NAMES
    root_markers: tuple[str, ...] = DEFAULT_ROOT_MARKERS
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES
    max_files: int = DEFAULT_MAX_FILES

    def __post_init__(self) -> None:
        for name in self.candidate_names:
            if not isinstance(name, str) or name in _RESERVED_NAMES:
                raise ValueError(f"invalid instruction candidate name: {name!r}")
            if "/" in name or "\\" in name:
                raise ValueError(f"instruction candidate must be a file name: {name!r}")
        for marker in self.root_markers:
            if not isinstance(marker, str) or not marker or "/" in marker or "\\" in marker:
                raise ValueError(f"invalid project root marker: {marker!r}")
        for label, value in (
            ("max_file_bytes", self.max_file_bytes),
            ("max_total_bytes", self.max_total_bytes),
            ("max_files", self.max_files),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{label} must be a non-negative int")
        if self.max_file_bytes < 1:
            raise ValueError("max_file_bytes must be at least 1")


@dataclass(frozen=True, slots=True)
class InstructionFile:
    """One loaded instruction file, in root-to-cwd precedence order."""

    absolute_path: str
    display_path: str
    scope: str
    depth: int
    precedence: int
    content: str
    bytes_read: int
    truncated: bool = False
    truncated_at_bytes: int = 0
    override: bool = False


@dataclass(frozen=True, slots=True)
class InstructionDrop:
    """A candidate that was found but not loaded, with a stable reason code."""

    path: str
    reason: str
    detail: str = ""


@dataclass(frozen=True, slots=True)
class InstructionSet:
    """Loaded files plus everything discovery refused, all in walk order."""

    workspace_root: str
    project_root: str
    files: tuple[InstructionFile, ...] = ()
    drops: tuple[InstructionDrop, ...] = ()

    @property
    def truncated_files(self) -> tuple[str, ...]:
        """Display paths of files whose content was cut at the per-file cap."""
        return tuple(item.display_path for item in self.files if item.truncated)


def _validate_cwd(root: Path, cwd: str | os.PathLike[str] | None) -> Path:
    if cwd is None:
        return root
    try:
        resolved = Path(cwd).expanduser().resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"invalid working directory: {cwd!r}") from exc
    return resolved


def find_project_root(
    root: Path,
    cwd: Path,
    markers: tuple[str, ...],
) -> Path:
    """Walk cwd upward to the nearest root marker, never leaving ``root``."""
    current = cwd
    while True:
        for marker in markers:
            try:
                if (current / marker).exists():
                    return current
            except OSError:
                continue
        if current == root:
            return root
        parent = current.parent
        if parent == current or not is_within(parent, root):
            return root
        current = parent


def _ancestor_chain(root: Path, cwd: Path) -> tuple[Path, ...]:
    """Directories from ``root`` down to ``cwd`` inclusive, broadest first."""
    chain: list[Path] = []
    current = cwd
    while True:
        chain.append(current)
        if current == root:
            break
        parent = current.parent
        if parent == current or not is_within(parent, root):
            return ()
        current = parent
    return tuple(reversed(chain))


def _content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def load_instructions(
    workspace_root: str | os.PathLike[str],
    *,
    cwd: str | os.PathLike[str] | None = None,
    project_root: str | os.PathLike[str] | None = None,
    options: InstructionOptions | None = None,
) -> InstructionSet:
    """Load the project's instruction chain.

    ``project_root`` is optional; when omitted the nearest root marker found
    between the workspace root and ``cwd`` wins, falling back to the workspace
    root. An explicit ``project_root`` must be inside the workspace and an
    ancestor of ``cwd`` (programming error otherwise, raised as ``ValueError``).
    """
    resolved_options = options if options is not None else InstructionOptions()
    root = normalize_root(workspace_root)
    working_dir = _validate_cwd(root, cwd)

    if not is_within(working_dir, root):
        return InstructionSet(
            workspace_root=str(root),
            project_root=str(root),
            drops=(InstructionDrop(path=working_dir.as_posix(), reason="outside-root"),),
        )

    if project_root is None:
        selected_root = find_project_root(root, working_dir, resolved_options.root_markers)
    else:
        selected_root = normalize_root(project_root)
        if not is_within(selected_root, root):
            raise ValueError("project_root must be inside the workspace root")
        if not is_within(working_dir, selected_root):
            raise ValueError("project_root must be an ancestor of cwd")

    chain = _ancestor_chain(selected_root, working_dir)
    if not chain:
        return InstructionSet(
            workspace_root=str(root),
            project_root=str(selected_root),
            drops=(InstructionDrop(path=working_dir.as_posix(), reason="outside-root"),),
        )

    files: list[InstructionFile] = []
    drops: list[InstructionDrop] = []
    seen_paths: set[str] = set()
    seen_digests: dict[str, str] = {}
    total_bytes = 0

    for directory in chain:
        for name in resolved_options.candidate_names:
            override_name = _OVERRIDE_NAMES.get(name)
            candidates = [name]
            if override_name is not None:
                try:
                    override_present = (directory / override_name).is_file()
                except OSError:
                    override_present = False
                if override_present:
                    candidates = [override_name]
            for candidate_name in candidates:
                path = directory / candidate_name
                try:
                    resolved = path.resolve(strict=True)
                except FileNotFoundError:
                    continue
                except (OSError, RuntimeError, ValueError):
                    drops.append(InstructionDrop(
                        path=relative_display(root, path), reason="unreadable",
                    ))
                    continue
                if not is_within(resolved, root):
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="outside-root",
                    ))
                    continue
                path_key = str(resolved)
                if path_key in seen_paths:
                    continue
                seen_paths.add(path_key)
                try:
                    if not resolved.is_file():
                        continue
                except OSError:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="unreadable",
                    ))
                    continue
                if len(files) >= resolved_options.max_files:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="max-files",
                    ))
                    continue
                if total_bytes >= resolved_options.max_total_bytes:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="budget",
                    ))
                    continue
                raw, truncated = _read_bounded(resolved, resolved_options.max_file_bytes)
                if raw is None:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="unreadable",
                    ))
                    continue
                if not raw:
                    continue
                content = raw.decode("utf-8-sig", errors="replace").strip()
                if not content:
                    continue
                if total_bytes + len(raw) > resolved_options.max_total_bytes:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved), reason="budget",
                    ))
                    continue
                digest = _content_digest(content)
                first = seen_digests.get(digest)
                if first is not None:
                    drops.append(InstructionDrop(
                        path=relative_display(root, resolved),
                        reason="duplicate-content",
                        detail=first,
                    ))
                    continue
                display = relative_display(root, resolved)
                scope = relative_display(root, resolved.parent)
                seen_digests[digest] = display
                files.append(InstructionFile(
                    absolute_path=str(resolved),
                    display_path=display,
                    scope=scope,
                    depth=0 if scope == "." else len(Path(scope).parts),
                    precedence=len(files),
                    content=content,
                    bytes_read=len(raw),
                    truncated=truncated,
                    truncated_at_bytes=resolved_options.max_file_bytes if truncated else 0,
                    override=candidate_name == override_name,
                ))
                total_bytes += len(raw)

    return InstructionSet(
        workspace_root=str(root),
        project_root=str(selected_root),
        files=tuple(files),
        drops=tuple(drops),
    )


def _read_bounded(path: Path, max_bytes: int) -> tuple[bytes | None, bool]:
    """Read at most ``max_bytes``; report whether the source was longer."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(max_bytes + 1)
    except (OSError, RuntimeError):
        return None, False
    if len(raw) > max_bytes:
        return raw[:max_bytes], True
    return raw, False


def render_instructions(instruction_set: InstructionSet, *, intro: str = INSTRUCTIONS_INTRO) -> str:
    """Render loaded files in precedence order (nearest file last)."""
    if not instruction_set.files:
        return ""
    blocks: list[str] = [intro]
    for item in instruction_set.files:
        header = (
            f"Workspace instructions from {item.display_path} "
            f"({item.bytes_read} bytes):"
        )
        body = item.content
        if item.truncated:
            body = f"{body}\n[truncated at {item.truncated_at_bytes} bytes]"
        blocks.append(f"{header}\n{body}")
    return "\n\n".join(blocks)
