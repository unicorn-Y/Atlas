"""Unified Atlas filesystem policy package (PACK-29).

One implementation for the four model-facing filesystem concerns that used to be
spread across ``atlas.tools.local_execution`` inline code and
``atlas.safety.fs_sandbox.SandboxedFileSystem`` mutation helpers:

* :mod:`atlas.fs.observation_policy` — session-scoped read/modify versions
  (mtime in ns + content hash) and stale-read refusal;
* :mod:`atlas.fs.patch_engine` — Codex ``*** Begin Patch`` parsing/application,
  unified-diff application through the existing ``fs_sandbox`` hunk engine, and
  temp-file + ``os.replace`` atomic publication with multi-file rollback;
* :mod:`atlas.fs.str_replace` — literal replacement with unique-match
  validation, line-ending preservation and batch rollback;
* :mod:`atlas.fs.search` — bounded, ignore-aware text search with a timeout;
* :mod:`atlas.fs.workspace_path` — strict physical containment inside a
  workspace root (symlink/junction escape refusal).

``local_execution`` delegates here; the legacy ``SandboxedFileSystem`` mutation
methods remain import-compatible for tests and third-party callers but are no
longer the toolchain's execution path.
"""

from __future__ import annotations

from atlas.fs.observation_policy import (
    FS_NOT_OBSERVED,
    FS_STALE_VERSION,
    FileVersion,
    MemoryObservationStore,
    NotObservedError,
    ObservationError,
    ObservationPolicy,
    SessionObservationStore,
    StaleObservationError,
    file_version,
)
from atlas.fs.patch_engine import (
    MAX_PATCH_FILE_BYTES,
    ApplyHunksResult,
    Hunk,
    HunkApplyFailure,
    PatchCommitError,
    PatchConflictError,
    PatchMismatchError,
    PatchOperation,
    PatchParseError,
    PatchReport,
    append_bytes,
    apply_codex_patch,
    apply_hunks,
    apply_patch_input,
    apply_unified_patch_file,
    atomic_write_file,
    create_file_exclusive,
    detect_line_endings,
    detect_patch_format,
    normalize_line_endings,
    parse_patch,
    restore_line_endings,
)
from atlas.fs.search import (
    DEFAULT_IGNORED_DIRECTORIES,
    SearchCancelledError,
    search_files,
)
from atlas.fs.str_replace import (
    BatchEditOutcome,
    PendingEdit,
    ReplaceOutcome,
    count_occurrences,
    edit_file,
    edit_files_batch,
    read_for_edit,
    replace_literal,
)
from atlas.fs.workspace_path import (
    WorkspaceEscapeError,
    WorkspacePath,
    assert_within_workspace,
    is_within_workspace,
    resolve_workspace_path,
    workspace_root,
)

__all__ = [
    "ApplyHunksResult",
    "BatchEditOutcome",
    "DEFAULT_IGNORED_DIRECTORIES",
    "FS_NOT_OBSERVED",
    "FS_STALE_VERSION",
    "FileVersion",
    "Hunk",
    "HunkApplyFailure",
    "MAX_PATCH_FILE_BYTES",
    "MemoryObservationStore",
    "NotObservedError",
    "ObservationError",
    "ObservationPolicy",
    "PatchCommitError",
    "PatchConflictError",
    "PatchMismatchError",
    "PatchOperation",
    "PatchParseError",
    "PatchReport",
    "PendingEdit",
    "ReplaceOutcome",
    "SearchCancelledError",
    "SessionObservationStore",
    "StaleObservationError",
    "WorkspaceEscapeError",
    "WorkspacePath",
    "append_bytes",
    "apply_codex_patch",
    "apply_hunks",
    "apply_patch_input",
    "apply_unified_patch_file",
    "assert_within_workspace",
    "atomic_write_file",
    "count_occurrences",
    "create_file_exclusive",
    "detect_line_endings",
    "detect_patch_format",
    "edit_file",
    "edit_files_batch",
    "file_version",
    "is_within_workspace",
    "normalize_line_endings",
    "parse_patch",
    "read_for_edit",
    "replace_literal",
    "resolve_workspace_path",
    "restore_line_endings",
    "search_files",
    "workspace_root",
]
