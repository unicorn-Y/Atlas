"""Workspace hook discovery around the single runtime loader.

DSH's ``hooks-claude-code`` / ``hooks-codex`` adapters read the same two files
Atlas' runtime already reads.  This module therefore does **not** parse hook
configurations: it locates the files, validates that each one is a readable
JSON object (malformed-file isolation, reported per file), calls
``atlas.runtime.hooks.claude_hook_settings`` / ``codex_hook_settings`` once, and
adapts their records into :class:`atlas.hooks.protocol.DiscoveredHook`.

It adds the two things the runtime does not own:

* a stable ``config_digest`` over the exact config bytes a trust grant is bound
  to (canonical workspace path + every contributing file + each file's digest);
* a script-confinement review: a command hook whose script argument resolves
  outside the workspace is rejected for that workspace instead of being offered
  for execution.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from atlas.hooks.protocol import (
    DiscoveredHook,
    HookDialect,
    discovered_from_record,
    split_command,
)
from atlas.runtime.hooks import claude_hook_settings, codex_hook_settings
from atlas.safety.fs_sandbox import FsSandboxError, SandboxedFileSystem, is_path_under

log = structlog.get_logger()

__all__ = [
    "HookConfigFile",
    "HookDiscovery",
    "MAX_CONFIG_BYTES",
    "canonical_workspace",
    "config_digest",
    "discover_workspace_hooks",
    "hook_escape_reason",
    "workspace_key",
]

MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_HOOKS = 500
_CANONICAL_FS = SandboxedFileSystem()
_SCRIPT_SUFFIXES = frozenset({
    ".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".sh", ".bash", ".zsh",
    ".ps1", ".bat", ".cmd", ".rb", ".pl",
})
#: Flags whose next token is program text, not a path.
_CODE_FLAGS = frozenset({"-c", "-e", "-m", "--eval", "--exec", "--command"})
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&"})
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")


@dataclass(frozen=True)
class HookConfigFile:
    """One candidate hook config file and its per-file validation state."""

    path: str
    scope: str
    dialect: HookDialect
    exists: bool
    digest: str | None = None
    error_code: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.exists and self.error_code is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "scope": self.scope, "dialect": self.dialect,
            "exists": self.exists, "digest": self.digest,
            "error_code": self.error_code, "error": self.error,
        }


@dataclass(frozen=True)
class HookDiscovery:
    """The hooks one workspace may offer, plus why anything was dropped."""

    workspace: Path
    config_digest: str
    hooks: tuple[DiscoveredHook, ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()
    errors: tuple[dict[str, Any], ...] = ()
    files: tuple[HookConfigFile, ...] = ()

    @property
    def workspace_key(self) -> str:
        return workspace_key(self.workspace)

    @property
    def hook_ids(self) -> tuple[str, ...]:
        return tuple(hook.hook_id for hook in self.hooks)

    @property
    def events(self) -> tuple[str, ...]:
        return tuple(sorted({hook.event for hook in self.hooks}))

    def by_event(self, event: str) -> tuple[DiscoveredHook, ...]:
        return tuple(hook for hook in self.hooks if hook.event == event)

    def get(self, hook_id: str) -> DiscoveredHook | None:
        return next((hook for hook in self.hooks if hook.hook_id == hook_id), None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": str(self.workspace),
            "workspace_key": self.workspace_key,
            "config_digest": self.config_digest,
            "hooks": [
                {
                    "id": hook.hook_id, "event": hook.event,
                    "source": hook.source, "dialect": hook.dialect,
                    "matcher": hook.group.matcher,
                    "commands": [command.command for command in hook.commands],
                }
                for hook in self.hooks
            ],
            "rejected": [dict(item) for item in self.rejected],
            "errors": [dict(item) for item in self.errors],
            "files": [item.to_dict() for item in self.files],
        }


def canonical_workspace(workspace: str | Path) -> Path:
    """Resolve a workspace path to its canonical, existing directory."""
    path = Path(workspace).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"workspace does not exist: {workspace}") from exc
    if not resolved.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")
    return resolved


def workspace_key(workspace: str | Path) -> str:
    """Stable identity for a canonical workspace path (case-folded on Windows)."""
    resolved = canonical_workspace(workspace)
    identity = str(resolved)
    if resolved.drive or "\\" in identity:
        identity = identity.casefold()
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _config_paths(workspace: Path, user_home: Path) -> tuple[tuple[str, HookDialect, Path], ...]:
    return (
        ("user", "claude-code", user_home / ".claude" / "settings.json"),
        ("project", "claude-code", workspace / ".claude" / "settings.json"),
        ("local", "claude-code", workspace / ".claude" / "settings.local.json"),
        ("user", "codex", user_home / ".codex" / "hooks.json"),
        ("project", "codex", workspace / ".codex" / "hooks.json"),
    )


def _inspect_config(path: Path, scope: str, dialect: HookDialect) -> HookConfigFile:
    """Read one config file for validity + digest only; never parse hooks here."""
    if not path.exists():
        return HookConfigFile(path=str(path), scope=scope, dialect=dialect, exists=False)
    try:
        if path.stat().st_size > MAX_CONFIG_BYTES:
            return HookConfigFile(
                path=str(path), scope=scope, dialect=dialect, exists=True,
                error_code="config_too_large",
                error=f"hook config exceeds {MAX_CONFIG_BYTES} bytes",
            )
        raw = path.read_bytes()
    except OSError as exc:
        return HookConfigFile(
            path=str(path), scope=scope, dialect=dialect, exists=True,
            error_code="unreadable_config", error=str(exc),
        )
    digest = hashlib.sha256(raw).hexdigest()
    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return HookConfigFile(
            path=str(path), scope=scope, dialect=dialect, exists=True, digest=digest,
            error_code="invalid_json", error=str(exc),
        )
    if not isinstance(decoded, dict):
        return HookConfigFile(
            path=str(path), scope=scope, dialect=dialect, exists=True, digest=digest,
            error_code="invalid_config", error="hook config must be a JSON object",
        )
    return HookConfigFile(
        path=str(path), scope=scope, dialect=dialect, exists=True, digest=digest,
    )


def config_digest(
    workspace: str | Path, *, user_home: str | Path | None = None,
) -> str:
    """Digest of the hook configuration a grant for this workspace covers."""
    root = canonical_workspace(workspace)
    home = Path(user_home).expanduser() if user_home is not None else Path.home()
    parts = [f"workspace={root}"]
    for scope, dialect, path in _config_paths(root, home):
        try:
            raw = path.read_bytes() if path.is_file() else b""
        except OSError:
            raw = b""
        parts.append(
            f"{scope}:{dialect}:{path}:"
            + (hashlib.sha256(raw).hexdigest() if raw else "-")
        )
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _substitute_project(token: str, root: Path) -> str:
    if "${CLAUDE_PROJECT_DIR}" not in token:
        return token
    return token.replace("${CLAUDE_PROJECT_DIR}", str(root))


def _looks_like_path(token: str) -> bool:
    text = token.strip().strip("'\"")
    if not text or _URL.match(text):
        return False
    if "/" in text or "\\" in text:
        return True
    return Path(text).suffix.lower() in _SCRIPT_SUFFIXES


def hook_escape_reason(
    command: str, workspace: str | Path,
) -> str | None:
    """Why a command's script argument escapes the workspace, or ``None``.

    Reuses the runtime's Windows-safe splitter.  The command position (first
    token, or the token after a shell operator) is the interpreter and may be
    any host executable; only its *script/path arguments* are confined.  Tokens
    carrying program text (``python -c "…"``) are skipped, and URL arguments are
    left to the runtime's own policy.
    """
    tokens = split_command(command)
    if not tokens:
        return None
    root = canonical_workspace(workspace)
    command_position = True
    skip_next = False
    for token in tokens:
        if command_position or token in _SHELL_OPERATORS:
            command_position = token in _SHELL_OPERATORS
            skip_next = False
            continue
        if skip_next:
            skip_next = False
            continue
        if token in _CODE_FLAGS:
            skip_next = True
            continue
        candidate = _substitute_project(token, root)
        if not _looks_like_path(candidate):
            continue
        try:
            resolved = _CANONICAL_FS.canonical_target(
                candidate, base=str(root),
            ).target_key
        except (FsSandboxError, OSError, ValueError) as exc:
            return f"hook path cannot be canonicalized: {candidate} ({exc})"
        if not is_path_under(resolved, str(root), case_sensitive=None, physical=True):
            return f"hook script path escapes the workspace: {candidate}"
    return None


def _review_hooks(
    hooks: list[DiscoveredHook], root: Path,
) -> tuple[list[DiscoveredHook], list[dict[str, Any]], list[dict[str, Any]]]:
    accepted: list[DiscoveredHook] = []
    rejected: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hook in hooks:
        if not hook.hook_id or not hook.event:
            rejected.append({
                "hook_id": hook.hook_id, "event": hook.event, "source": hook.source,
                "code": "invalid_hook_record",
                "error": "hook record has no id or event",
            })
            continue
        if hook.hook_id in seen:
            errors.append({
                "path": "", "source": hook.source, "hook_id": hook.hook_id,
                "code": "duplicate_hook_group",
                "error": "identical hook group declared twice; keeping the first",
            })
            continue
        reason = None
        for command in hook.commands:
            if command.command.strip():
                reason = hook_escape_reason(command.command, root)
                if reason is not None:
                    break
        if reason is not None:
            rejected.append({
                "hook_id": hook.hook_id, "event": hook.event, "source": hook.source,
                "code": "escaped_hook_script", "error": reason,
            })
            log.warning(
                "hooks.discovery_escape_denied", hook_id=hook.hook_id,
                source=hook.source, reason=reason,
            )
            continue
        seen.add(hook.hook_id)
        accepted.append(hook)
    return accepted, rejected, errors


def discover_workspace_hooks(
    workspace: str | Path,
    *,
    user_home: str | Path | None = None,
) -> HookDiscovery:
    """Discover the hooks a workspace may execute under explicit trust.

    A malformed or unreadable config file is isolated: its error is reported in
    ``errors`` and every other file keeps contributing hooks.  No hook is
    executed or trusted here; this is pure observation.
    """
    root = canonical_workspace(workspace)
    home = Path(user_home).expanduser() if user_home is not None else Path.home()
    files: list[HookConfigFile] = []
    for scope, dialect, path in _config_paths(root, home):
        inspected = _inspect_config(path, scope, dialect)
        files.append(inspected)
        if inspected.error_code is not None:
            log.warning(
                "hooks.config_file_isolated", path=inspected.path,
                code=inspected.error_code, error=inspected.error,
            )
    errors: list[dict[str, Any]] = [
        {
            "path": item.path, "source": f"{item.dialect}:{item.scope}",
            "hook_id": None, "code": item.error_code or "invalid_config",
            "error": item.error or "",
        }
        for item in files if item.error_code is not None
    ]

    raw: list[DiscoveredHook] = []
    claude_records = claude_hook_settings(
        str(root), user_settings_path=str(home / ".claude" / "settings.json"),
    )
    raw.extend(discovered_from_record(record) for record in claude_records)
    codex_records = codex_hook_settings(
        str(root), user_hooks_path=str(home / ".codex" / "hooks.json"),
    )
    raw.extend(discovered_from_record(record) for record in codex_records)

    if len(raw) > MAX_HOOKS:
        errors.append({
            "path": "", "source": "", "hook_id": None, "code": "too_many_hooks",
            "error": f"{len(raw)} hooks declared; only the first {MAX_HOOKS} are offered",
        })
        raw = raw[:MAX_HOOKS]

    accepted, rejected, review_errors = _review_hooks(raw, root)
    errors.extend(review_errors)
    hooks = tuple(sorted(accepted, key=lambda item: (item.event, item.hook_id)))
    return HookDiscovery(
        workspace=root,
        config_digest=config_digest(root, user_home=home),
        hooks=hooks,
        rejected=tuple(rejected),
        errors=tuple(errors),
        files=tuple(files),
    )
