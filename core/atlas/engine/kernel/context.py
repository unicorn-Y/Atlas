# Behavior aligned with zai-org/ZCode@aac4755666d09fdcd70272fcf063c077a639015f: apps/zcode-cli/packages/core/src/compact/{policy,microcompact,prompt,manual}.ts (Apache-2.0)
# Behavior aligned with openai/codex@6c0c6759d0617d7670826b61aca0a931bbb6db1f: codex-rs/core/src/{compact.rs,compact_remote_v2.rs,compact_remote_history.rs,compact_token_budget.rs,context_manager/} (Apache-2.0)
# SPDX-License-Identifier: Apache-2.0
# Behavior from Claude Code v2.1.296 docs: https://code.claude.com/docs/en/how-claude-code-works
"""Copy-on-success context reduction; session persistence belongs to the caller."""

from __future__ import annotations

import asyncio
import copy
import errno
import hashlib
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

from atlas.compaction.archive import archive_watermark as compute_archive_watermark
from atlas.compaction.pruner import (
    PRUNE_MARKER as _PRUNE_MARKER,
    prune_history,
    resolve_prune_config,
)
from atlas.compaction.spill_policy import (
    ClipResult as ToolOutputClip,
    mask_tool_output,
    preview_from_handle,
    render_clip_preview,
    render_mask_preview,
)
from atlas.spill_store import load_handle, save_payload, save_text

# Backward-compatible re-export: consumers and tests import the deterministic
# marker from the kernel module, while the implementation lives in
# ``atlas.compaction.pruner``.
PRUNE_MARKER = _PRUNE_MARKER

DEFAULT_CONTEXT_WINDOW = 200_000
OUTPUT_RESERVE_TOKENS = 21_000
BUFFER_TOKENS = 13_000


def turn_time_context(config: Any, *, local_workspace: bool) -> str:
    """Build the volatile time block using the shared prompt assembly policy."""
    from atlas.context_assembly import build_time_context, detect_terminal_context
    from atlas.time_context import now_local, timezone_name

    terminal = detect_terminal_context() if local_workspace else None
    return build_time_context(
        now_local(config), timezone=timezone_name(config), terminal=terminal,
    ).render() + "\nUse this timezone when interpreting relative dates and times."


def assemble_workspace_rules(blocks: Sequence[str]) -> str:
    """Budget workspace rules already admitted by the history and trust layers.

    Repeated paragraphs are removed before the token budget is applied: the
    same rule often arrives from the session snapshot, a discovered AGENTS.md
    and a preset, and paying for it three times is what made the stable prefix
    drift between turns.
    """
    from atlas.context_assembly import assemble_context

    return assemble_context(instructions="\n\n".join(blocks), dedupe=True).text


def compaction_surface(messages: Sequence[Mapping[str, Any]]) -> str:
    """Return a stable digest of the exact provider history after compaction."""
    encoded = json.dumps(list(messages), ensure_ascii=False, sort_keys=True,
                         default=str, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
WARNING_BUFFER_TOKENS = 20_000
BLOCKING_BUFFER_TOKENS = 3_000
AUTO_COMPACT_BUFFER_TOKENS = 13_000
AUTO_COMPACT_WINDOW_TOKENS = 200_000
MAX_TOOL_RESULT_TOKENS = 100_000
BYTES_PER_TOKEN = 4
MAX_CONSECUTIVE_FAILURES = 3
COMPACT_USER_MESSAGE_MAX_TOKENS = 20_000
COMPACTABLE_TOOLS = frozenset({
    "Read", "Bash", "Grep", "Glob", "WebFetch", "WebSearch", "Edit", "Write", "ApplyPatch",
    "read_file", "search_files", "terminal", "local_shell", "local_file", "local_edit",
    "write_file", "patch", "apply_patch", "edit", "exec_command", "web_fetch", "web_search",
    "local_exec", "local_process", "local_git", "local_edit_batch", "powershell", "execute_code",
    "session_search", "filesystem__read_text_file",
})
MICROCOMPACT_TOOL_RESULT_THRESHOLD_CHARS = 8192
MICROCOMPACT_TOOL_RESULT_HEAD_CHARS = 4096
MICROCOMPACT_TOOL_RESULT_TAIL_CHARS = 1024
SUMMARY_PROMPT = (
    "Create a precise continuation summary for the same agent to resume this task without asking "
    "the user to repeat instructions. Summarize only the supplied history and never invent progress. "
    "Cover these sections: (1) the user's latest explicit goal, constraints, and corrections; "
    "(2) decisions, important technical concepts, and why they were chosen; (3) files read or changed, "
    "key symbols and evidence; (4) completed work and how it was verified, including exact failures "
    "and fixes; (5) current work and the precise stopping point; (6) pending tasks in priority order, "
    "with the next concrete action; (7) unresolved risks and relevant tool calls still pending, with "
    "their IDs and state. Preserve exact paths, identifiers, values, and user constraints. Recent "
    "messages after the compaction boundary remain verbatim, so do not repeat their full contents. "
    "Recent file-read results may also be restored verbatim after the summary; identify those paths "
    "and explain how they relate to the current task. Do not perform tools or continue the task. "
    "Return only the continuation summary."
)

IN_PLACE_COMPACT_PROMPT = (
    "Summarize this conversation so the same task can continue in the same context window. "
    "Return a concise work-state summary with exactly these labeled sections: Goal, Constraints, "
    "Decisions, Completed, Open items, Key files, Unverified assumptions. Use only evidence in "
    "the history; preserve exact paths and do not claim unverified work as done."
)

_READ_TOOLS = frozenset({"read", "read_file", "local_file", "filesystem__read_text_file"})


# --- @file context references ----------------------------------------------

FILE_REFERENCE_PROMPT = (
    "Tokens prefixed with @ are paths the user explicitly referenced. Relative paths resolve "
    "from the workspace root; absolute paths must stay inside it. A trailing slash marks a "
    "directory: its entries are listed. Anything else is a file: its bounded text is included. "
    "Read a referenced file before claiming to have inspected it. @\"...\" quotes a path "
    "containing spaces."
)

FILE_REFERENCE_MAX_FILES = 32
FILE_REFERENCE_MAX_FILE_BYTES = 64 * 1024
FILE_REFERENCE_MAX_TOTAL_BYTES = 256 * 1024
FILE_REFERENCE_MAX_DIRECTORY_ENTRIES = 200
FILE_REFERENCE_MAX_ERRORS = 32

_REFERENCE_MARKER = "[File references]"
_REFERENCE_ERROR_MARKER = "[File reference errors]"
_FILE_REFERENCE_RE = re.compile(r'(?:^|(?<=\s))@(?:"([^"\r\n]+)"|([^\s@]+))')
_REFERENCE_TRAILING = ",;:.!?)]}，。；：！？）】」』\"'"
_SENSITIVE_HOME_DIRECTORIES = (
    ".ssh", ".aws", ".azure", ".kube", ".gnupg", ".password-store",
    ".docker", ".config/gcloud", ".config/gh", ".config/op", ".config/sops",
    ".atlas",
)
_SENSITIVE_ENV_DIRECTORIES = (
    ("APPDATA", ("Microsoft", "Credentials")),
    ("APPDATA", ("Microsoft", "Protect")),
    ("LOCALAPPDATA", ("Microsoft", "Credentials")),
)
_SENSITIVE_SYSTEM_ENV = (
    "WINDIR", "SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData",
)
_SENSITIVE_FILENAMES = frozenset({
    ".env", ".netrc", "netrc", "credentials", "credentials.json", "credentials.toml",
    "secrets.toml", "atlas.toml", "id_rsa", "id_rsa.pub", "id_ed25519", "id_ed25519.pub",
    "id_ecdsa", "id_dsa", ".git-credentials", ".pgpass", "kubeconfig",
})
_SENSITIVE_FILENAME_PREFIXES = (".env.", "service-account", "service_account")
_SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx")


@dataclass(slots=True, frozen=True)
class FileReference:
    """One ``@path`` mention parsed from user text."""

    raw: str
    path: str
    quoted: bool
    directory: bool


@dataclass(slots=True, frozen=True)
class ResolvedFileReference:
    """One referenced path that passed the workspace boundary and sensitivity policy."""

    raw: str
    path: str
    canonical_path: str
    kind: str
    bytes: int
    chars: int
    content: str
    entries: tuple[str, ...] = ()
    truncated: bool = False


@dataclass(slots=True, frozen=True)
class FileReferenceError:
    """Structured refusal or read failure for one referenced path."""

    raw: str
    path: str
    code: str
    detail: str


@dataclass(slots=True)
class FileReferenceResolution:
    """Resolution of every ``@path`` in one user message."""

    references: list[ResolvedFileReference] = field(default_factory=list)
    errors: list[FileReferenceError] = field(default_factory=list)
    duplicates: int = 0
    chars_before: int = 0
    chars_after: int = 0
    rendered: str = ""

    @property
    def ok(self) -> bool:
        return not self.errors

    def event_data(self) -> dict[str, Any]:
        """Structured char metrics and per-reference facts for diagnostics/stats."""
        return {
            "chars_before": self.chars_before,
            "chars_after": self.chars_after,
            "duplicates": self.duplicates,
            "references": [
                {
                    "path": item.path,
                    "canonical_path": item.canonical_path,
                    "kind": item.kind,
                    "bytes": item.bytes,
                    "chars": item.chars,
                    "truncated": item.truncated,
                    "entries": len(item.entries),
                }
                for item in self.references
            ],
            "errors": [
                {"path": item.path, "code": item.code, "detail": item.detail}
                for item in self.errors
            ],
        }


def extract_file_references(text: str) -> list[FileReference]:
    """Parse ``@path`` / ``@"path with spaces"`` mentions in message order.

    The grammar mirrors DSH's file-reference token: an ``@`` only opens a
    reference at the start of the line or after whitespace, so e-mail
    addresses stay ordinary text. Unquoted references end at whitespace; a
    trailing slash marks a directory.
    """
    if not isinstance(text, str) or "@" not in text:
        return []
    references: list[FileReference] = []
    for match in _FILE_REFERENCE_RE.finditer(text):
        quoted = match.group(1) is not None
        path = (match.group(1) if quoted else match.group(2) or "").strip()
        if not quoted:
            path = path.rstrip(_REFERENCE_TRAILING)
        if not path:
            continue
        references.append(FileReference(
            raw=match.group(0).strip(), path=path, quoted=quoted,
            directory=path.endswith(("/", "\\")),
        ))
    return references


def _reference_denied_roots(workspace_root: str = "") -> tuple[str, ...]:
    """Absolute roots whose contents never enter a ``@file`` context block.

    The policy covers Windows system directories, per-user credential stores,
    Atlas' own secret-bearing configuration, and the Atlas data root (memory
    and state databases). Entries are deduplicated but not required to exist:
    containment is decided lexically before any stat.
    """
    roots: list[str] = []
    for name in _SENSITIVE_SYSTEM_ENV:
        value = os.environ.get(name)
        if value:
            roots.append(value)
    home = Path.home()
    for relative in _SENSITIVE_HOME_DIRECTORIES:
        roots.append(str(home / relative))
    for name, parts in _SENSITIVE_ENV_DIRECTORIES:
        base = os.environ.get(name)
        if base:
            roots.append(str(Path(base).joinpath(*parts)))
    if workspace_root:
        roots.append(str(Path(workspace_root) / "config" / "atlas.toml"))
    data_root = os.environ.get("ATLAS_DATA_DIR", "").strip()
    if data_root:
        roots.append(data_root)
    return tuple(dict.fromkeys(str(item) for item in roots if str(item).strip()))


def _sensitive_reference_reason(path: str, workspace_root: str = "") -> str:
    """Why *path* is forbidden as a reference, or ``""`` when it is allowed."""
    from atlas.safety.fs_sandbox import is_lexically_under

    normalized = str(path).replace("\\", "/")
    parts = [part for part in re.split(r"[/\\]+", normalized) if part]
    if ".git" in {part.casefold() for part in parts}:
        return "version-control internals are not readable as context"
    for root in _reference_denied_roots(workspace_root):
        try:
            if is_lexically_under(str(path), root):
                return f"path is under a sensitive location ({root})"
        except (TypeError, ValueError):
            continue
    name = parts[-1].casefold() if parts else ""
    if name in _SENSITIVE_FILENAMES:
        return f"file name {parts[-1]!r} is a credential/secret source"
    if any(name.startswith(prefix) for prefix in _SENSITIVE_FILENAME_PREFIXES):
        return f"file name {parts[-1]!r} is a credential/secret source"
    if any(name.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES):
        return f"file suffix of {parts[-1]!r} is a private key/secret container"
    return ""


def _finish_resolution(
    references: list[ResolvedFileReference], errors: list[FileReferenceError],
    *, duplicates: int, chars_before: int,
) -> FileReferenceResolution:
    rendered = _render_reference_block(references, errors)
    return FileReferenceResolution(
        references=references, errors=errors, duplicates=duplicates,
        chars_before=chars_before, chars_after=len(rendered), rendered=rendered,
    )


def _render_reference_block(
    references: Sequence[ResolvedFileReference], errors: Sequence[FileReferenceError],
) -> str:
    """Render resolved references plus structured refusals into one context block."""
    if not references and not errors:
        return ""
    lines: list[str] = [_REFERENCE_MARKER]
    for item in references:
        details = [item.kind]
        if item.kind == "file":
            details.append(f"{item.bytes} bytes")
        if item.truncated:
            details.append("truncated")
        lines.append(f"## {item.path} ({', '.join(details)})")
        if item.kind == "directory":
            lines.append("~~~")
            lines.extend(item.entries or ("(empty directory)",))
            lines.append("~~~")
        else:
            lines.extend(("~~~text", item.content, "~~~"))
    if errors:
        lines.append(_REFERENCE_ERROR_MARKER)
        lines.extend(f"- {item.path} ({item.code}): {item.detail}" for item in errors)
    return "\n".join(lines)


def resolve_file_references(
    text: str,
    workspace: str | Path,
    *,
    max_files: int = FILE_REFERENCE_MAX_FILES,
    max_file_bytes: int = FILE_REFERENCE_MAX_FILE_BYTES,
    max_total_bytes: int = FILE_REFERENCE_MAX_TOTAL_BYTES,
    max_directory_entries: int = FILE_REFERENCE_MAX_DIRECTORY_ENTRIES,
    extra_denied: Sequence[str] = (),
) -> FileReferenceResolution:
    """Resolve every ``@path`` in *text* under *workspace*, safely and bounded.

    Reads are fenced with ``atlas.safety.fs_sandbox``: the lexical spelling is
    checked first, the canonical (symlink/junction-resolved) path is checked
    again before any read, and sensitive system/credential/secret locations are
    refused even when they lie inside the workspace. Every refusal is returned
    as a :class:`FileReferenceError`; nothing is silently dropped.
    """
    text = text if isinstance(text, str) else str(text or "")
    references = extract_file_references(text)
    chars_before = len(text)
    if not references:
        return _finish_resolution([], [], duplicates=0, chars_before=chars_before)

    resolved: list[ResolvedFileReference] = []
    errors: list[FileReferenceError] = []
    duplicates = 0
    workspace_text = str(workspace or "").strip()
    if workspace_text.startswith("ssh://"):
        errors.extend(FileReferenceError(
            item.raw, item.path, "remote_workspace",
            "Referenced files are not readable from an ssh:// workspace on this host.",
        ) for item in references[:max_files])
        return _finish_resolution(resolved, errors, duplicates=duplicates, chars_before=chars_before)

    from atlas.safety.fs_sandbox import (
        FsSandboxError,
        canonicalize_path,
        is_lexically_under,
        is_path_under,
    )

    try:
        root = canonicalize_path(workspace_text) if workspace_text else ""
    except (FsSandboxError, OSError, ValueError) as exc:
        errors.append(FileReferenceError(
            "", workspace_text, "invalid_workspace", f"workspace cannot be resolved: {exc}",
        ))
        return _finish_resolution(resolved, errors, duplicates=duplicates, chars_before=chars_before)
    if not root:
        errors.append(FileReferenceError("", "", "invalid_workspace", "a workspace is required for @file references"))
        return _finish_resolution(resolved, errors, duplicates=duplicates, chars_before=chars_before)

    denied_extra = tuple(str(item) for item in extra_denied if str(item).strip())
    seen: set[str] = set()
    used_bytes = 0
    max_files = max(0, int(max_files))
    max_file_bytes = max(0, int(max_file_bytes))
    max_total_bytes = max(0, int(max_total_bytes))
    max_directory_entries = max(0, int(max_directory_entries))

    for position, item in enumerate(references):
        if position >= max_files:
            if len(errors) < FILE_REFERENCE_MAX_ERRORS:
                errors.append(FileReferenceError(
                    item.raw, item.path, "too_many_references",
                    f"at most {max_files} file references are resolved per message",
                ))
            continue
        if "\x00" in item.path:
            errors.append(FileReferenceError(item.raw, item.path, "invalid_path", "path contains a NUL byte"))
            continue
        try:
            lexical = canonicalize_path(item.path, base=root, physical=False)
        except (FsSandboxError, OSError, ValueError) as exc:
            errors.append(FileReferenceError(item.raw, item.path, "invalid_path", str(exc)))
            continue
        if not is_lexically_under(lexical, root):
            errors.append(FileReferenceError(
                item.raw, item.path, "outside_workspace",
                "the path points outside the workspace root",
            ))
            continue
        sensitive = _sensitive_reference_reason(lexical, root)
        for denied in denied_extra:
            if is_lexically_under(lexical, denied):
                sensitive = f"path is under a denied location ({denied})"
                break
        if sensitive:
            errors.append(FileReferenceError(item.raw, item.path, "sensitive_path", sensitive))
            continue
        try:
            canonical = canonicalize_path(item.path, base=root)
        except OSError as exc:
            code = "cycle" if getattr(exc, "errno", None) == errno.ELOOP else "unreadable"
            errors.append(FileReferenceError(item.raw, item.path, code, str(exc)))
            continue
        except (FsSandboxError, ValueError) as exc:
            errors.append(FileReferenceError(item.raw, item.path, "invalid_path", str(exc)))
            continue
        if not is_path_under(canonical, root, physical=True):
            errors.append(FileReferenceError(
                item.raw, item.path, "outside_workspace",
                "the path canonicalizes outside the workspace root (symlink/junction escape)",
            ))
            continue
        sensitive = _sensitive_reference_reason(canonical, root)
        for denied in denied_extra:
            if is_lexically_under(canonical, denied):
                sensitive = f"path is under a denied location ({denied})"
                break
        if sensitive:
            errors.append(FileReferenceError(item.raw, item.path, "sensitive_path", sensitive))
            continue
        if canonical in seen:
            duplicates += 1
            continue
        seen.add(canonical)

        try:
            info = os.stat(canonical)
        except FileNotFoundError:
            errors.append(FileReferenceError(item.raw, item.path, "not_found", "the referenced path does not exist"))
            continue
        except OSError as exc:
            errors.append(FileReferenceError(item.raw, item.path, "unreadable", str(exc)))
            continue

        if os.path.isdir(canonical):
            if not item.directory:
                errors.append(FileReferenceError(
                    item.raw, item.path, "not_a_file",
                    "a directory reference must end with a trailing slash",
                ))
                continue
            try:
                names = sorted(os.listdir(canonical))
            except OSError as exc:
                errors.append(FileReferenceError(item.raw, item.path, "unreadable", str(exc)))
                continue
            entries: list[str] = []
            truncated = len(names) > max_directory_entries
            for name in names[:max_directory_entries]:
                suffix = "/" if os.path.isdir(os.path.join(canonical, name)) else ""
                entries.append(name + suffix)
            listing = "\n".join(entries)
            used_bytes += len(listing.encode("utf-8"))
            resolved.append(ResolvedFileReference(
                raw=item.raw, path=item.path, canonical_path=canonical,
                kind="directory", bytes=len(listing.encode("utf-8")),
                chars=len(listing), content="", entries=tuple(entries), truncated=truncated,
            ))
            continue

        if not os.path.isfile(canonical):
            errors.append(FileReferenceError(item.raw, item.path, "not_a_file", "the referenced path is not a regular file"))
            continue
        size = int(info.st_size)
        if size > max_file_bytes:
            errors.append(FileReferenceError(
                item.raw, item.path, "file_too_large",
                f"{size} bytes exceeds the per-file limit of {max_file_bytes} bytes",
            ))
            continue
        remaining = max_total_bytes - used_bytes
        if remaining <= 0:
            errors.append(FileReferenceError(
                item.raw, item.path, "total_budget_exceeded",
                f"the {max_total_bytes}-byte total reference budget is exhausted",
            ))
            continue
        allowed = min(size, remaining)
        try:
            with open(canonical, "rb") as stream:
                raw = stream.read(allowed)
        except OSError as exc:
            errors.append(FileReferenceError(item.raw, item.path, "unreadable", str(exc)))
            continue
        if b"\x00" in raw[:8192]:
            errors.append(FileReferenceError(item.raw, item.path, "binary_file", "binary content is not included"))
            continue
        content = raw.decode("utf-8", errors="replace")
        used_bytes += len(raw)
        resolved.append(ResolvedFileReference(
            raw=item.raw, path=item.path, canonical_path=canonical, kind="file",
            bytes=size, chars=len(content), content=content, truncated=size > allowed,
        ))

    return _finish_resolution(resolved, errors, duplicates=duplicates, chars_before=chars_before)


# --- compaction anchors -----------------------------------------------------

ANCHOR_DECISIONS = "confirmed_decisions"
ANCHOR_FILES = "modified_files"
ANCHOR_BLOCKERS = "pending_approvals"
ANCHOR_FAILURES = "recent_failures"
ANCHOR_ORDER = (ANCHOR_DECISIONS, ANCHOR_FILES, ANCHOR_BLOCKERS, ANCHOR_FAILURES)
ANCHOR_HEADINGS = {
    ANCHOR_DECISIONS: "Confirmed Decisions",
    ANCHOR_FILES: "Modified Files",
    ANCHOR_BLOCKERS: "Pending Approvals / Blockers",
    ANCHOR_FAILURES: "Recent Failures",
}
ANCHOR_MAX_ITEMS = 8
ANCHOR_MAX_CHARS = 240
ANCHOR_PROMPT = (
    "\nPreserve these four structured anchors with the exact headings, even when a section "
    "has no entries (write 'none recorded'):\n"
    "## Confirmed Decisions\n## Modified Files\n## Pending Approvals / Blockers\n"
    "## Recent Failures\n"
)
_WRITE_TOOL_NAMES = frozenset({
    "write", "write_file", "edit", "edit_file", "apply_patch", "applypatch", "patch",
    "local_edit", "local_edit_batch", "local_file", "filesystem__write_file",
    "filesystem__edit_file", "multi_edit", "create_file", "delete_file", "move_file",
})
_DECISION_MARKERS = (
    "decided", "decision", "confirmed", "agreed", "chosen", "we will use", "we'll use",
    "settled on", "决定", "确定", "确认", "采用", "敲定", "约定",
)
_BLOCKER_MARKERS = (
    "pending approval", "awaiting approval", "waiting for approval", "needs approval",
    "approval required", "blocked by", "blocked on", "blocker", "blocking",
    "待审批", "等待审批", "需要审批", "待批准", "阻塞", "受阻", "待确认",
)


def _serialized_chars(messages: Sequence[Mapping[str, Any]]) -> int:
    """UTF-16-ish character count of the JSON form, matching UI char displays."""
    return sum(len(json.dumps(message, ensure_ascii=False, default=str)) for message in messages)


def _message_text(message: Mapping[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "") if isinstance(part, Mapping) else str(part)
            for part in content
        )
    return "" if content is None else str(content)


def _bounded_line(text: str, limit: int = ANCHOR_MAX_CHARS) -> str:
    line = " ".join(str(text or "").split())
    return line[:limit] + ("..." if len(line) > limit else "")


def _anchor_append(bucket: list[str], value: str, *, seen: set[str]) -> None:
    if not value or value in seen or len(bucket) >= ANCHOR_MAX_ITEMS:
        return
    seen.add(value)
    bucket.append(value)


def _call_paths(call: Mapping[str, Any]) -> list[str]:
    function = call.get("function") if isinstance(call, Mapping) else None
    name = str(call.get("name") or (function or {}).get("name") or "").casefold()
    if name not in _WRITE_TOOL_NAMES:
        return []
    arguments = call.get("arguments") or (function or {}).get("arguments") or {}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except (TypeError, ValueError):
            arguments = {}
    if not isinstance(arguments, Mapping):
        return []
    paths: list[str] = []
    for key in ("file_path", "path", "filename", "target_path"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            paths.append(value.strip())
    edits = arguments.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, Mapping) and isinstance(edit.get("file_path"), str):
                paths.append(edit["file_path"].strip())
    return list(dict.fromkeys(item for item in paths if item))


def extract_compaction_anchors(
    messages: Sequence[Mapping[str, Any]],
    *, max_items: int = ANCHOR_MAX_ITEMS, max_chars: int = ANCHOR_MAX_CHARS,
) -> dict[str, list[str]]:
    """Derive the four fidelity anchors structurally from the compacted history.

    These values are deterministic: a model summary that omits or invents a
    section cannot lose a confirmed decision, a modified path, a blocker, or a
    recent failure that the history itself records.
    """
    buckets: dict[str, list[str]] = {key: [] for key in ANCHOR_ORDER}
    seen: dict[str, set[str]] = {key: set() for key in ANCHOR_ORDER}
    tool_names: dict[str, str] = {}
    for message in messages:
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "")
        text = _message_text(message)
        if role == "assistant":
            for call in _calls(message):
                call_id = str(call.get("id") or "")
                function = call.get("function") or {}
                name = str(call.get("name") or function.get("name") or "")
                if call_id and name:
                    tool_names[call_id] = name
                for path in _call_paths(call):
                    label = f"{name or 'write'}: {path}"
                    if len(buckets[ANCHOR_FILES]) < max_items:
                        _anchor_append(buckets[ANCHOR_FILES], _bounded_line(label, max_chars), seen=seen[ANCHOR_FILES])
        lowered = text.casefold()
        if role in {"user", "assistant"} and text and not text.lstrip().startswith(
            ("[Conversation continuation summary]", "[CONTEXT COMPACTION")
        ):
            for line in text.splitlines():
                candidate = line.strip()
                if not candidate:
                    continue
                low = candidate.casefold()
                if any(marker in low for marker in _DECISION_MARKERS):
                    _anchor_append(buckets[ANCHOR_DECISIONS], _bounded_line(candidate, max_chars), seen=seen[ANCHOR_DECISIONS])
                    break
        if text and any(marker in lowered for marker in _BLOCKER_MARKERS):
            if len(buckets[ANCHOR_BLOCKERS]) < max_items:
                _anchor_append(buckets[ANCHOR_BLOCKERS], _bounded_line(text, max_chars), seen=seen[ANCHOR_BLOCKERS])
        if role == "tool":
            is_error = bool(message.get("isError") or message.get("is_error"))
            if is_error:
                call_id = _call_id(message)
                name = str(message.get("name") or message.get("toolName") or tool_names.get(call_id) or "tool")
                _anchor_append(
                    buckets[ANCHOR_FAILURES],
                    _bounded_line(f"{name}: {text}", max_chars), seen=seen[ANCHOR_FAILURES],
                )
    return buckets


def _has_anchor_heading(summary: str, heading: str) -> bool:
    return re.search(rf"(?im)^#{{1,6}}\s*{re.escape(heading)}\s*:?\s*$", summary) is not None


def ensure_anchor_sections(summary: str, anchors: Mapping[str, Sequence[str]]) -> str:
    """Guarantee the four anchor headings exist, appending deterministic values."""
    text = str(summary or "").rstrip()
    missing: list[str] = []
    for key in ANCHOR_ORDER:
        heading = ANCHOR_HEADINGS[key]
        if _has_anchor_heading(text, heading):
            continue
        values = [str(item) for item in anchors.get(key) or () if str(item).strip()]
        body = "\n".join(f"- {item}" for item in values) if values else "- none recorded"
        missing.append(f"## {heading}\n{body}")
    if not missing:
        return text
    return (text + "\n\n" if text else "") + "\n\n".join(missing)


def _read_call_files(messages: Sequence[Mapping[str, Any]]) -> list[tuple[int, tuple[int, ...], str]]:
    """Find completed read-tool call/result pairs in recency order."""
    calls: dict[str, tuple[int, str, str]] = {}
    results: dict[str, int] = {}
    for index, message in enumerate(messages):
        if message.get("role") == "assistant":
            for call in _calls(message):
                name = str(call.get("name") or (call.get("function") or {}).get("name") or "")
                if name.lower() not in _READ_TOOLS:
                    continue
                function = call.get("function") or {}
                arguments = call.get("arguments") or function.get("arguments") or {}
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except (TypeError, ValueError):
                        arguments = {}
                path = next((str(arguments.get(key)) for key in ("file_path", "path", "filename")
                             if isinstance(arguments, Mapping) and arguments.get(key)), "")
                calls[str(call.get("id", ""))] = (index, path, name)
        elif message.get("role") == "tool":
            results[_call_id(message)] = index
    restored: dict[int, tuple[tuple[int, ...], str]] = {}
    for call_id, (call_index, path, _name) in calls.items():
        sibling_ids = [str(call.get("id", "")) for call in _calls(messages[call_index])]
        if not sibling_ids or not all(sibling_id in results for sibling_id in sibling_ids):
            continue
        indices = (call_index, *(results[sibling_id] for sibling_id in sibling_ids))
        restored[call_index] = (tuple(sorted(set(indices))), path)
    return [(index, indices, path) for index, (indices, path) in restored.items()]


def estimate_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """Conservative UTF-8 estimate including tool arguments and message overhead."""
    return sum(8 + math.ceil(len(json.dumps(m, ensure_ascii=False, default=str).encode("utf-8")) / 3)
               for m in messages)


def _calls(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    return message.get("tool_calls") or message.get("toolCalls") or []


def _call_id(message: Mapping[str, Any]) -> str:
    return str(message.get("tool_call_id") or message.get("toolCallId") or "")


@dataclass(slots=True)
class CompactionResult:
    messages: list[dict[str, Any]]
    method: str
    before_tokens: int
    after_tokens: int
    budget_tokens: int
    error: str | None = None
    recovery_note: str | None = None
    chars_before: int = 0
    chars_after: int = 0
    tokens_saved: int = 0
    anchors: dict[str, list[str]] = field(default_factory=dict)
    trigger: str = ""
    #: Newest durable row the compressor actually held (PACK-22 exact watermark);
    #: a caller publishing the archive passes this instead of the current max id.
    boundary_watermark: int = 0
    #: Exact-coverage record: covered ids, lease watermark, and whether the
    #: boundary was provable from the held snapshot. Empty when no row ids exist.
    archive_coverage: dict[str, Any] = field(default_factory=dict)

    def stats_event_data(self, *, trigger: str = "", duration_ms: int | None = None) -> dict[str, Any]:
        """Payload for the existing ``run.compaction.progress`` stats contract.

        ``before_tokens``/``after_tokens``/``duration_ms`` keep their current
        snake_case names so the Inspector统计 projection derives
        ``shadowedTokens`` unchanged; ``tokens_saved`` is the same value and
        ``chars_before``/``chars_after`` plus the deterministic anchors ride
        along for consumers that can display them.
        """
        data: dict[str, Any] = {
            "phase": self.method,
            "before_tokens": self.before_tokens,
            "after_tokens": self.after_tokens,
            "tokens_saved": self.tokens_saved,
            "chars_before": self.chars_before,
            "chars_after": self.chars_after,
            "anchors": {key: list(values) for key, values in self.anchors.items()},
        }
        selected_trigger = trigger or self.trigger
        if selected_trigger:
            data["trigger"] = selected_trigger
        if duration_ms is not None:
            data["duration_ms"] = max(0, int(duration_ms))
        if self.error:
            data["error"] = self.error
        if self.boundary_watermark:
            data["boundary_watermark"] = self.boundary_watermark
        if self.archive_coverage:
            data["archive_coverage"] = {
                "covered_ids": list(self.archive_coverage.get("covered_ids") or []),
                "lease_watermark": int(self.archive_coverage.get("lease_watermark") or 0),
                "exact": bool(self.archive_coverage.get("exact")),
                "unresolved_count": int(self.archive_coverage.get("unresolved_count") or 0),
            }
        return data


@dataclass(slots=True, frozen=True)
class ContextThresholds:
    effective_window: int
    auto_compact: int
    warning: int
    blocking: int
    max_messages: int = 0


@dataclass(slots=True)
class ToolResultPruneResult:
    """Model-free middle-prune of oversized tool results (DSH pruner parity)."""

    messages: list[dict[str, Any]]
    pruned: int
    chars_before: int
    chars_after: int
    tokens_saved: int


_COMPACTION_POLICY_ALIASES = {
    "thresholdRatio": "threshold_ratio",
    "retainRatio": "retain_ratio",
    "retainTokens": "retain_tokens",
    "headroomTokens": "headroom_tokens",
    "maxTokens": "max_tokens",
    "maxMessages": "max_messages",
    "compactionRetries": "compaction_retries",
    "maxOverflowRetries": "max_overflow_retries",
    "keepRecentTurns": "keep_recent_turns",
}


def _normalize_compaction_policy(policy: dict[str, Any]) -> dict[str, Any]:
    """Map DSH camelCase policy keys onto Atlas' snake_case contract."""
    normalized: dict[str, Any] = {}
    for key, value in policy.items():
        normalized[_COMPACTION_POLICY_ALIASES.get(str(key), str(key))] = value
    return normalized


def _offload_history_images(
    messages: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Compaction pre-pass; an offload failure must not block summarization."""
    from atlas.engine.agent.compaction_image_offload import offload_compaction_images

    try:
        return offload_compaction_images(messages)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return messages, {"offloaded_images": 0, "estimated_bytes_saved": 0, "scanned_images": 0}


class ContextManager:
    def __init__(self, config: Mapping[str, Any] | None = None, *, output_dir: str | Path | None = None,
                 provider: str = "", model: str = ""):
        settings = dict(config or {})
        self.config = dict(settings.get("engine", settings))
        self.configure_model(provider=provider, model=model)
        self.output_dir = Path(output_dir) if output_dir else None
        self.consecutive_failures = 0
        self.last_assistant_completed_at: float | None = None
        self._evaluated_phase_boundaries: set[str] = set()

    def configure_model(self, *, provider: str, model: str) -> None:
        """Resolve the selected route's compaction overrides at each step boundary.

        DSH compaction-basic spells its policy in camelCase; Atlas historically
        used snake_case. Both are accepted here so an existing Atlas config and a
        DSH-shaped policy resolve to the same normalized keys.
        """
        policy = _normalize_compaction_policy(dict(self.config.get("context_compaction") or {}))
        overrides = dict(policy.pop("overrides", {}) or {})
        for key, value in overrides.items():
            normalized = _normalize_compaction_policy(dict(value or {}))
            overrides[key] = normalized
        policy.update(dict(overrides.get(provider, {}) or {}))
        policy.update(dict(overrides.get(f"{provider}/{model}", {}) or {}))
        self.compaction_policy = policy
        for name, default in (("threshold_ratio", 0.8), ("retain_ratio", 0.16)):
            value = float(policy.get(name, default))
            if not math.isfinite(value) or not 0 < value < 1:
                raise ValueError(f"context_compaction.{name} must be in (0, 1)")
            policy[name] = value
        if "retain_ratio" in policy and policy["retain_ratio"] >= policy["threshold_ratio"]:
            raise ValueError("context_compaction.retain_ratio must be less than threshold_ratio")
        if "retain_tokens" in policy:
            retain_tokens = int(policy["retain_tokens"])
            if retain_tokens < 0:
                raise ValueError("context_compaction.retain_tokens must be non-negative")
            policy["retain_tokens"] = retain_tokens
        for name in ("max_messages", "headroom_tokens"):
            if name in policy:
                value = int(policy[name])
                if value < 0:
                    raise ValueError(f"context_compaction.{name} must be non-negative")
                policy[name] = value

    async def compact_in_place(
        self,
        history: Sequence[Mapping[str, Any]],
        *,
        summarize: Callable[[list[dict[str, Any]], str], Awaitable[str]],
        budget_tokens: int,
        keep_recent_turns: int = 2,
    ) -> list[dict[str, Any]]:
        """Replace older history with a work-state summary without resetting the window.

        The newest ``keep_recent_turns`` user turns remain verbatim. The summarizer
        receives only the older portion and the explicit work-state checklist.
        """
        messages = copy.deepcopy([dict(message) for message in history])
        if budget_tokens <= 0:
            raise ValueError("budget_tokens must be positive")
        user_indices = [i for i, message in enumerate(messages) if message.get("role") == "user"]
        keep_count = max(0, int(keep_recent_turns))
        if len(user_indices) <= keep_count:
            return messages
        cut = user_indices[-keep_count] if keep_count else len(messages)
        # Keep tool call/result pairs together by moving the boundary before any
        # tool result whose assistant call was placed in the summarized section.
        for index, message in enumerate(messages[:cut]):
            call_ids = {str(call.get("id", "")) for call in _calls(message)}
            if call_ids and any(item.get("role") == "tool" and _call_id(item) in call_ids
                                for item in messages[cut:]):
                cut = index
                break
        old = [message for message in messages[:cut] if message.get("role") != "system"]
        if not old:
            return messages
        summary = await summarize(old, IN_PLACE_COMPACT_PROMPT)
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("in-place compaction completed without a summary")
        replacement = {"role": "system", "content": "Current task work state (in-place compact):\n" + summary.strip()}
        compacted = [*messages[:1], replacement, *messages[cut:]] if messages and messages[0].get("role") == "system" else [replacement, *messages[cut:]]
        if estimate_tokens(compacted) > budget_tokens:
            raise ValueError("in-place compaction summary and retained turns exceed budget_tokens")
        return compacted

    def should_compact_at_phase_boundary(
        self, boundary_id: str, *, token_count: int, budget_tokens: int,
    ) -> bool:
        """Evaluate a completed plan/subtask boundary once, and compact only if needed."""
        key = str(boundary_id).strip()
        if not key or key in self._evaluated_phase_boundaries:
            return False
        self._evaluated_phase_boundaries.add(key)
        return max(0, int(token_count)) >= max(1, int(budget_tokens))

    def budget(self, model_window: int = DEFAULT_CONTEXT_WINDOW) -> int:
        window = max(1, int(model_window))
        ratio = float(self.config.get("context_budget_ratio", 1.0))
        if not math.isfinite(ratio) or not 0 < ratio <= 1:
            raise ValueError("context_budget_ratio must be in (0, 1]")
        configured_cap = self.config.get("context_budget_tokens")
        cap = window if configured_cap is None else int(configured_cap)
        if cap <= 0:
            raise ValueError("context_budget_tokens must be positive")
        reserve = min(window, max(0, int(self.config.get("max_output_tokens", OUTPUT_RESERVE_TOKENS))),
                      OUTPUT_RESERVE_TOKENS)
        buffer = max(0, int(self.config.get("context_buffer_tokens", BUFFER_TOKENS)))
        return max(0, min(int(window * ratio), cap, window - reserve - buffer))

    def thresholds(self, model_window: int = DEFAULT_CONTEXT_WINDOW) -> ContextThresholds:
        """Return auto-compact/warning watermarks and the model-relative blocker.

        ``ATLAS_AUTO_COMPACT_PCT`` is a temporary operator override intended for
        smoke runs. Like Claude Code's percentage override, it can only move the
        automatic trigger earlier; the 13k reserve is never exceeded. The auto
        compact window cap affects only auto-compact and warning, never blocking.
        """
        window = max(1, int(model_window))
        reserve = min(window, max(0, int(self.config.get("max_output_tokens", OUTPUT_RESERVE_TOKENS))),
                      OUTPUT_RESERVE_TOKENS)
        configured_cap = self.config.get("auto_compact_window_tokens", AUTO_COMPACT_WINDOW_TOKENS)
        env_cap = os.environ.get("ATLAS_AUTO_COMPACT_WINDOW")
        try:
            cap = int(env_cap) if env_cap is not None else int(configured_cap)
        except (TypeError, ValueError):
            cap = AUTO_COMPACT_WINDOW_TOKENS
        if cap <= 0:
            cap = AUTO_COMPACT_WINDOW_TOKENS
        compact_effective = max(0, min(window, cap) - reserve)
        max_messages = 0
        if "context_compaction" in self.config:
            headroom = max(0, int(self.compaction_policy.get("headroom_tokens", 0) or 0))
            compact_effective = max(0, compact_effective - headroom)
            max_messages = max(0, int(self.compaction_policy.get("max_messages", 0) or 0))
        auto = max(0, compact_effective - int(self.config.get("auto_compact_buffer_tokens", AUTO_COMPACT_BUFFER_TOKENS)))
        if "context_compaction" in self.config:
            auto = min(auto, math.floor(compact_effective * self.compaction_policy["threshold_ratio"]))
        env_percent = os.environ.get("ATLAS_AUTO_COMPACT_PCT")
        if env_percent:
            try:
                percentage = float(env_percent)
            except ValueError:
                percentage = 0
            if math.isfinite(percentage) and 0 < percentage <= 100:
                auto = min(auto, math.floor(compact_effective * percentage / 100))
        warning_gap = min(
            int(self.config.get("context_warning_buffer_tokens", WARNING_BUFFER_TOKENS)),
            max(1, math.floor(auto * 0.1)),
        )
        warning = max(0, auto - warning_gap)
        blocking = max(0, window - reserve - int(self.config.get("context_blocking_buffer_tokens", BLOCKING_BUFFER_TOKENS)))
        return ContextThresholds(compact_effective, auto, warning, blocking, max_messages)

    def warning_state(self, token_count: int, model_window: int = DEFAULT_CONTEXT_WINDOW) -> dict[str, Any]:
        """Expose the three request watermarks to the loop/UI without model constants."""
        thresholds = self.thresholds(model_window)
        count = max(0, int(token_count))
        return {
            "thresholds": thresholds,
            "is_above_warning": count >= thresholds.warning,
            "is_above_auto_compact": count >= thresholds.auto_compact,
            "is_at_blocking_limit": count >= thresholds.blocking,
        }

    def _output_ref(self, message: dict[str, Any], content: str) -> str | None:
        """Evidence seam: full bytes on disk before any preview replaces them.

        ``message`` may carry ``_spill_payload`` (already-encoded bytes) so a
        caller that encoded the text once does not pay for a second encode, and
        ``_spill_meta`` for the handle's session/tool labels. A persisted
        ``output_ref`` is reused as-is: the artifact was written once.
        """
        ref = message.get("output_ref")
        if ref:
            return str(ref)
        if self.output_dir is None:
            return None  # Full evidence must exist before any output can be cut.
        payload = message.pop("_spill_payload", None)
        meta = dict(message.pop("_spill_meta", {}) or {})
        if payload is not None:
            saved = save_payload(payload, directory=self.output_dir, **meta)
        else:
            saved = save_text(content, directory=self.output_dir, **meta)
        if not saved:
            return None
        message["_spill_handle"] = saved
        return str(saved["hint"])

    def clip_tool_result(self, content: str, *, tool_name: str = "") -> ToolOutputClip:
        """Persist and preview oversized tool text before adding it to model history.

        Claude Code caps a result at 50,000 characters and 100,000 estimated
        tokens (400,000 UTF-8 bytes), then gives the model a file reference. We
        retain a larger leading section and a useful tail; the complete result
        remains available in the content-addressed output file and its durable
        handle previews, so later passes reuse it instead of re-encoding.
        """
        raw = str(content)
        try:
            payload = raw.encode("utf-8")
        except UnicodeError:
            return ToolOutputClip(raw, None, len(raw), len(raw))
        cfg = self.config.get("tool_result_limits", {})
        max_chars = max(0, int(cfg.get("max_chars", 50_000)))
        max_bytes = max(0, int(cfg.get("max_tokens", MAX_TOOL_RESULT_TOKENS))) * BYTES_PER_TOKEN
        if len(raw) <= max_chars and len(payload) <= max_bytes:
            return ToolOutputClip(raw, None, len(payload), len(payload))
        message: dict[str, Any] = {
            "_spill_payload": payload,
            "_spill_meta": {"tool_name": tool_name, "label": "result"},
        }
        ref = self._output_ref(message, raw)
        if ref is None:
            # Preserve evidence when no durable destination was provided.
            return ToolOutputClip(raw, None, len(payload), len(payload))
        rendered = render_clip_preview(
            raw, payload, ref, tool_name=tool_name, max_chars=max_chars, max_bytes=max_bytes,
        )
        return ToolOutputClip(rendered.content, rendered.output_ref, rendered.original_bytes,
                              rendered.clipped_bytes, message.get("_spill_handle"))

    def mask_persisted_tool_result(self, content: str, *, tool_name: str = "") -> ToolOutputClip:
        """Create a durable microcompact replacement while retaining the full output by reference."""
        raw = str(content)
        try:
            payload = raw.encode("utf-8")
        except UnicodeError:
            return ToolOutputClip(raw, None, len(raw), len(raw))
        cfg = dict(self.config.get("microcompact", {}))
        if cfg.get("enabled") is False:
            return ToolOutputClip(raw, None, len(payload), len(payload))
        threshold = max(0, int(cfg.get("threshold_chars", MICROCOMPACT_TOOL_RESULT_THRESHOLD_CHARS)))
        if len(raw) <= threshold:
            return ToolOutputClip(raw, None, len(payload), len(payload))
        message: dict[str, Any] = {
            "_spill_payload": payload,
            "_spill_meta": {"tool_name": tool_name, "label": "result"},
        }
        ref = self._output_ref(message, raw)
        if ref is None:
            return ToolOutputClip(raw, None, len(payload), len(payload))
        head = max(0, int(cfg.get("head_chars", MICROCOMPACT_TOOL_RESULT_HEAD_CHARS)))
        tail = max(0, int(cfg.get("tail_chars", MICROCOMPACT_TOOL_RESULT_TAIL_CHARS)))
        rendered = render_mask_preview(
            raw, payload, ref, head_chars=head, tail_chars=tail, tool_name=tool_name,
        )
        return ToolOutputClip(rendered.content, rendered.output_ref, rendered.original_bytes,
                              rendered.clipped_bytes, message.get("_spill_handle"))

    def prune_tool_results(
        self,
        history: Sequence[Mapping[str, Any]],
        *,
        threshold_chars: int | None = None,
        head_chars: int | None = None,
        tail_chars: int | None = None,
    ) -> ToolResultPruneResult:
        """Remove the middle of oversized tool results, as DSH's pruner does.

        The replacement keeps ``head_chars`` from the front, the last
        ``tail_chars`` characters, and one deterministic marker between them.
        Rich content-block order is preserved, and slicing is by Unicode code
        point so a surrogate pair is never split. Unlike ``microcompact`` this
        pass does not require a spill store: the caller deciding to prune owns
        the full evidence in its durable transcript.

        The pruning itself lives in :mod:`atlas.compaction.pruner` and is shared
        by the automatic threshold trigger and the manual ``/compact`` entry.
        """
        cfg = dict(self.config.get("tool_result_prune")
                   or self.config.get("tool_result_pruner") or {})
        cfg = {_COMPACTION_POLICY_ALIASES.get(str(key), str(key)): value
               for key, value in cfg.items()}
        config = resolve_prune_config(
            cfg, threshold_chars=threshold_chars, head_chars=head_chars, tail_chars=tail_chars,
        )
        outcome = prune_history(history, config)
        before_tokens = estimate_tokens(history)
        after_tokens = estimate_tokens(outcome.messages)
        return ToolResultPruneResult(
            messages=outcome.messages, pruned=outcome.pruned,
            chars_before=outcome.chars_before, chars_after=outcome.chars_after,
            tokens_saved=max(0, before_tokens - after_tokens),
        )

    def materialize_file_references(
        self,
        messages: list[dict[str, Any]],
        *,
        workspace: str | Path,
        index: int | None = None,
        max_files: int = FILE_REFERENCE_MAX_FILES,
        max_file_bytes: int = FILE_REFERENCE_MAX_FILE_BYTES,
        max_total_bytes: int = FILE_REFERENCE_MAX_TOTAL_BYTES,
    ) -> FileReferenceResolution:
        """Resolve ``@file`` mentions in the newest user message, in place.

        The rendered block is appended to that message, so a literal
        ``@path``-style user message is never wire-expanded; the file contents
        that actually enter the model history are bounded, fenced, and
        enumerable. Errors are rendered into the same block instead of being
        dropped. A message that already carries a reference block is left
        untouched, which keeps repeated model calls idempotent.
        """
        target = index
        if target is None:
            for position in range(len(messages) - 1, -1, -1):
                candidate = messages[position]
                if candidate.get("role") == "user" and isinstance(candidate.get("content"), str):
                    target = position
                    break
        if target is None or not 0 <= target < len(messages):
            return _finish_resolution([], [], duplicates=0, chars_before=0)
        message = messages[target]
        text = str(message.get("content") or "")
        if _REFERENCE_MARKER in text or not extract_file_references(text):
            return _finish_resolution([], [], duplicates=0, chars_before=len(text))
        resolution = resolve_file_references(
            text, workspace, max_files=max_files, max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        if resolution.references or resolution.errors:
            messages[target] = {
                **message,
                "content": text.rstrip() + "\n\n" + resolution.rendered,
            }
        return resolution

    @staticmethod
    def _result(
        messages: list[dict[str, Any]], method: str, before_tokens: int, after_tokens: int,
        budget_tokens: int, *, source: Sequence[Mapping[str, Any]], anchors: Mapping[str, Sequence[str]] | None = None,
        error: str | None = None, recovery_note: str | None = None, trigger: str = "",
    ) -> CompactionResult:
        return CompactionResult(
            messages, method, before_tokens, after_tokens, budget_tokens,
            error=error, recovery_note=recovery_note,
            chars_before=_serialized_chars(source),
            chars_after=_serialized_chars(messages),
            tokens_saved=max(0, before_tokens - after_tokens),
            anchors={key: list(values) for key, values in (anchors or {}).items()},
            trigger=trigger,
        )

    @staticmethod
    def _micro_threshold(budget_tokens: int) -> int:
        return max(0, min(int(budget_tokens * 0.9), budget_tokens - 2000))

    def microcompact(self, history: Sequence[Mapping[str, Any]], *, budget_tokens: int,
                     prefix_tokens: int = 0, aggressive: bool = False) -> list[dict[str, Any]]:
        messages = copy.deepcopy(list(history))
        cfg = dict(self.config.get("microcompact", {}))
        if aggressive:
            cfg.update(enabled=True, keep_recent_tool_results=0, head_chars=500,
                       tail_chars=500, min_token_savings=1)
        if cfg.get("enabled") is False and not aggressive:
            return messages
        threshold = self._micro_threshold(budget_tokens)
        idle = (self.last_assistant_completed_at is not None and
                time.time() - self.last_assistant_completed_at > float(cfg.get("idle_minutes", 60)) * 60)
        if not idle and estimate_tokens(messages) + prefix_tokens < threshold:
            return messages
        groups: list[list[int]] = []
        group: list[int] | None = None
        tool_names: dict[str, str] = {}
        allowed = cfg.get("compactable_tools", COMPACTABLE_TOOLS)
        for index, message in enumerate(messages):
            if message.get("role") == "assistant" and _calls(message):
                if group:
                    groups.append(group)
                group = []
                for call in _calls(message):
                    tool_names[str(call.get("id", ""))] = str(
                        call.get("name") or (call.get("function") or {}).get("name") or "")
            if message.get("role") != "tool" or not _call_id(message):
                continue
            content = message.get("content")
            if not isinstance(content, str) or message.get("microcompacted"):
                continue  # Structured/media outputs are protected as upstream.
            if (message.get("isError") or message.get("is_error")) and not cfg.get("clear_error_results"):
                continue
            name = message.get("name") or message.get("toolName") or tool_names.get(_call_id(message))
            if name not in allowed:
                continue
            if group is None:
                groups.append([index])
            else:
                group.append(index)
        if group:
            groups.append(group)
        keep = max(0 if aggressive else 1, int(cfg.get("keep_recent_tool_results", 5)))
        threshold_chars = max(0, int(cfg.get(
            "threshold_chars", MICROCOMPACT_TOOL_RESULT_THRESHOLD_CHARS)))
        head = max(0, int(cfg.get("head_chars", MICROCOMPACT_TOOL_RESULT_HEAD_CHARS)))
        tail = max(0, int(cfg.get("tail_chars", MICROCOMPACT_TOOL_RESULT_TAIL_CHARS)))
        eligible_groups = groups[:len(groups) - keep] if keep else groups
        for indices in eligible_groups:
            for index in indices:
                message = messages[index]
                content = message["content"]
                if len(content) <= threshold_chars:
                    continue
                ref = message.get("output_ref")
                if not ref:
                    rendered = mask_tool_output(
                        content, directory=self.output_dir,
                        threshold_chars=threshold_chars, head_chars=head, tail_chars=tail,
                    )
                    if rendered.output_ref is None:
                        continue
                    message["content"] = rendered.content
                    message["output_ref"] = rendered.output_ref
                    message["microcompacted"] = True
                    message["masked_content"] = True
                    continue
                # A previous pass already persisted the full result: build the
                # preview from the durable handle previews instead of re-writing.
                try:
                    handle = load_handle(str(ref))
                except (OSError, ValueError):
                    handle = None
                if handle is not None:
                    head_text, tail_text = preview_from_handle(handle, head_chars=head, tail_chars=tail)
                else:
                    head_text = content[:head]
                    tail_text = content[-tail:] if tail else ""
                message["content"] = (
                    head_text + f"\n[Old tool output masked; full output: {ref}]\n" + tail_text
                )
                message["microcompacted"] = True
                message["masked_content"] = True
        savings = estimate_tokens(history) - estimate_tokens(messages)
        return messages if savings >= int(cfg.get("min_token_savings", 256)) else copy.deepcopy(list(history))

    @staticmethod
    def _attach_archive_watermark(result: CompactionResult, archive: Any) -> CompactionResult:
        """Carry the exact held-row boundary on every compaction result (PACK-22).

        The publishing caller passes ``result.boundary_watermark`` instead of the
        current maximum row id, so rows appended after the compressor's snapshot
        are cloned rather than archived unseen (zero watermark gap).
        """
        result.boundary_watermark = int(archive.boundary_watermark)
        result.archive_coverage = archive.to_dict()
        return result

    def compaction_watermark(self, history: Sequence[Mapping[str, Any]]) -> Any:
        """Public accessor for the exact boundary the held snapshot can prove."""
        return compute_archive_watermark(history)

    async def prepare(self, history: Sequence[Mapping[str, Any]], *, model_window: int = DEFAULT_CONTEXT_WINDOW,
                      summarize: Callable[[list[dict[str, Any]], str], Awaitable[str]] | None = None,
                      preserved: Mapping[str, Any] | None = None, focus: str = "",
                      prefix_tokens: int = 0, manual: bool = False,
                      force: bool = False,
                      before_compact: Callable[[CompactionResult], Awaitable[None]] | None = None,
                      workspace: str | Path | None = None,
                      trigger: str = "") -> CompactionResult:
        budget = self.budget(model_window)
        archive = compute_archive_watermark(history)
        source_history: list[dict[str, Any]] = list(history)
        file_references: FileReferenceResolution | None = None
        if workspace:
            expanded = copy.deepcopy([dict(message) for message in source_history])
            file_references = self.materialize_file_references(expanded, workspace=workspace)
            if file_references.references or file_references.errors:
                source_history = expanded
        # W9-6: an old screenshot can outweigh the text of its whole turn. Offload
        # large inline images outside the recent tail to content-addressed files
        # before measuring, so both the summary trigger and the summarizer see
        # the lighter history.
        source_history, image_offload = await asyncio.to_thread(
            _offload_history_images, source_history,
        )
        before = estimate_tokens(source_history) + prefix_tokens
        messages = await asyncio.to_thread(self.microcompact, source_history, budget_tokens=budget,
                                           prefix_tokens=prefix_tokens)
        after = estimate_tokens(messages) + prefix_tokens
        method = "microcompact" if messages != source_history else "none"
        anchors = extract_compaction_anchors(source_history)
        auto_threshold = self.thresholds(model_window).auto_compact
        max_messages = self.thresholds(model_window).max_messages
        message_trigger = bool(max_messages and len(messages) >= max_messages)
        if manual or force or after >= auto_threshold or message_trigger:
            # DSH's model-free pass runs when pressure qualifies and re-measures
            # before selecting a summary range; pruning all that is needed
            # avoids paying a summarizer call for it.
            prune = await asyncio.to_thread(self.prune_tool_results, messages)
            if prune.pruned:
                messages = prune.messages
                after = estimate_tokens(messages) + prefix_tokens
                method = ("tool_result_prune" if method == "none"
                          else f"{method}+tool_result_prune")
        selected_trigger = trigger
        if not selected_trigger and message_trigger:
            selected_trigger = "message_count"
        result = self._attach_archive_watermark(
            self._result(messages, method, before, after, budget,
                         source=source_history, anchors=anchors,
                         trigger=selected_trigger),
            archive,
        )

        def recover_by_trimming(note: str) -> CompactionResult:
            if not force:
                result.error = note
                return result
            trimmed = self.microcompact(messages, budget_tokens=0, prefix_tokens=prefix_tokens,
                                        aggressive=True)
            trimmed_size = estimate_tokens(trimmed) + prefix_tokens
            if trimmed != messages and trimmed_size < after:
                return self._attach_archive_watermark(self._result(
                    trimmed, "aggressive_microcompact", before, trimmed_size, budget,
                    source=source_history, anchors=anchors, recovery_note=note,
                    trigger=result.trigger,
                ), archive)
            result.error = note
            return result
        announced = False
        if before_compact is not None and (method != "none" or after >= auto_threshold or manual or force):
            await before_compact(result)
            announced = True
        # Hysteresis: if trimming old tool outputs could not bring the context back
        # under the microcompact threshold, summarize now. Otherwise every later
        # request nibbles one more tool result (each nibble busts the prompt cache)
        # until the hard budget is finally hit.
        if after < auto_threshold and not manual and not force and not message_trigger:
            return result
        if summarize is None:
            return recover_by_trimming("context_over_budget: no summarizer available")
        if self.consecutive_failures >= MAX_CONSECUTIVE_FAILURES and not manual:
            return recover_by_trimming("compaction_circuit_breaker")
        # Keep recent turns and every unmatched call outside the summarized range.
        keep_messages = max(1, int(self.config.get("context_keep_messages", 6)))
        cut = max(0, len(messages) - keep_messages)
        if "context_compaction" in self.config:
            policy = self.compaction_policy
            keep_turns = max(0, int(policy.get("keep_recent_turns", 0) or 0))
            if keep_turns:
                user_positions = [index for index, message in enumerate(messages)
                                  if message.get("role") == "user"]
                cut = (user_positions[-keep_turns] if len(user_positions) > keep_turns
                       else max(0, len(messages) - 1))
            retain_tokens = policy.get("retain_tokens")
            if retain_tokens is None:
                retain_budget = math.floor(model_window * policy["retain_ratio"])
            else:
                retain_budget = max(0, int(retain_tokens))
            cut = min(cut, max(0, len(messages) - 1))
            retained_tokens = estimate_tokens(messages[cut:])
            while cut > 0:
                candidate_tokens = estimate_tokens(messages[cut - 1:cut])
                if retained_tokens + candidate_tokens > retain_budget:
                    break
                retained_tokens += candidate_tokens
                cut -= 1
        latest_user = next((i for i in range(len(messages) - 1, -1, -1)
                            if messages[i].get("role") == "user"), None)
        pending: dict[str, int] = {}
        for index, message in enumerate(messages):
            for call in _calls(message):
                pending[str(call.get("id", ""))] = index
            if message.get("role") == "tool":
                pending.pop(_call_id(message), None)
        if pending:
            cut = min(cut, min(pending.values()))
        # Move a boundary before the associated assistant call, never split pairs.
        while cut > 0 and messages[cut].get("role") == "tool":
            cut -= 1
        for index in range(cut):
            ids = {str(call.get("id", "")) for call in _calls(messages[index])}
            if any(m.get("role") == "tool" and _call_id(m) in ids for m in messages[cut:]):
                cut = index
                break
        old = [m for m in messages[:cut] if m.get("role") != "system"]
        if not old:
            return recover_by_trimming("context_over_budget: no safely compactable history")
        # The hysteresis path can summarize while microcompact changed nothing and the
        # context is still under the hard budget; the caller must still get its
        # PreCompact/lease callback before a summary replaces history.
        if before_compact is not None and not announced:
            await before_compact(result)
        invariants = json.dumps(dict(preserved or {}), ensure_ascii=False, default=str)
        anchor_json = json.dumps(
            {ANCHOR_HEADINGS[key]: anchors.get(key) or [] for key in ANCHOR_ORDER},
            ensure_ascii=False, default=str,
        )
        prompt = (SUMMARY_PROMPT + ANCHOR_PROMPT + "\nPreserved task state:\n" + invariants +
                  "\nDeterministic anchors from history:\n" + anchor_json)
        read_restore: list[tuple[str, tuple[int, ...]]] = []
        read_budget = max(0, int(self.config.get("post_compact_read_restore_tokens", 12_000)))
        used_read_tokens = 0
        occupied: set[int] = set()
        for _call_index, indices, path in reversed(_read_call_files(messages[:cut])):
            if not path or any(index >= cut or index in occupied for index in indices):
                continue
            pair_tokens = estimate_tokens([messages[index] for index in indices])
            if used_read_tokens + pair_tokens > read_budget:
                continue
            read_restore.append((path, indices))
            occupied.update(indices)
            used_read_tokens += pair_tokens
        if read_restore:
            prompt += "\nRecent read files selected for verbatim restoration after the summary:\n- " + \
                "\n- ".join(path for path, _indices in read_restore)
        if focus:
            prompt += "\nUser compaction focus: " + focus
        try:
            summary = await summarize(copy.deepcopy(old), prompt)
            if not isinstance(summary, str) or not summary.strip():
                raise ValueError("compaction completed without a summary")
            summary = ensure_anchor_sections(summary, anchors)
            retained_user: list[dict[str, Any]] = []
            if latest_user is not None and latest_user < cut:
                remaining_user_tokens = min(COMPACT_USER_MESSAGE_MAX_TOKENS, budget)
                for index in range(latest_user, -1, -1):
                    if messages[index].get("role") != "user":
                        continue
                    message_tokens = estimate_tokens([messages[index]])
                    if message_tokens > remaining_user_tokens:
                        break
                    retained_user.append(messages[index])
                    remaining_user_tokens -= message_tokens
                retained_user.reverse()
            system_prefix = [m for m in messages[:cut] if m.get("role") == "system"]
            restored_messages = [messages[index] for _path, indices in reversed(read_restore)
                                 for index in indices]
            while True:
                restored_paths = [path for path, _indices in read_restore]
                restored_note = ("\n[Recent read-file results were restored verbatim: " +
                                 ", ".join(restored_paths) + "]") if restored_paths else ""
                replacement = system_prefix + retained_user + [{
                    "role": "user", "content": "[Conversation continuation summary]\n" + summary.strip() +
                    "\n[Preserved task state]\n" + invariants + restored_note,
                }] + restored_messages + messages[cut:]
                size = estimate_tokens(replacement) + prefix_tokens
                if size < after and size <= budget:
                    break
                if not read_restore:
                    raise ValueError("compaction summary did not fit the context budget")
                # Drop the oldest restored file first, preserving the most recent evidence.
                read_restore.pop()
                restored_messages = [messages[index] for _path, indices in reversed(read_restore)
                                     for index in indices]
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError, AssertionError, TimeoutError) as exc:
            self.consecutive_failures += 1
            return recover_by_trimming(f"summary failed: {exc}")
        self.consecutive_failures = 0
        result = self._attach_archive_watermark(
            self._result(replacement, "summary", before, size, budget,
                         source=source_history, anchors=anchors,
                         trigger=result.trigger),
            archive,
        )
        if file_references is not None:
            result.anchors = {**result.anchors, "file_reference_stats": [json.dumps(
                file_references.event_data(), ensure_ascii=False, default=str)]}
        return result
