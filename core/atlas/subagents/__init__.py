"""Unified subagent provider seam: registry, lifecycle, permissions, CLIs.

Public surface (stable ids and names are contract):

* :func:`~atlas.subagents.registry.build_default_registry` — the six canonical
  providers with capability metadata and deterministic ordering.
* :class:`~atlas.subagents.protocol.SubagentCreateRequest` /
  :class:`~atlas.subagents.protocol.SubagentHandle` /
  :class:`~atlas.subagents.protocol.SubagentResult` — one lifecycle for every
  transport: ``create`` / ``message`` / ``wait`` / ``cancel`` / ``dispose``.
* :class:`~atlas.subagents.permissions.PermissionScope` — monotonic narrowing of
  child authority with a typed escalation error.
* :class:`~atlas.subagents.worktree.WorktreeBinding` — per-child isolated
  directory that can never delete the user's repository.
* :func:`~atlas.subagents.events.normalize_wire_event` — one normalized event
  model over Claude Code, Codex, ACP and SDK frame dialects.

``atlas.engine.kernel.subagents`` re-exports the in-process adapters; the
kernel's :class:`~atlas.engine.kernel.subagents.SubagentManager` remains the
only in-process child executor.
"""

from __future__ import annotations

from atlas.subagents.errors import (
    PermissionEscalationError,
    ProviderConflictError,
    ProviderNotFoundError,
    ProviderRegistrationError,
    ProviderUnavailableError,
    SubagentError,
    SubagentLifecycleError,
    WorktreeBindingError,
)
from atlas.subagents.events import (
    EVENT_ASSISTANT_TEXT,
    EVENT_ERROR,
    EVENT_KINDS,
    EVENT_PROGRESS,
    EVENT_RESULT,
    EVENT_TOOL_CALL,
    WIRE_PROFILES,
    SubagentEvent,
    normalize_wire_event,
    parse_ndjson_line,
)
from atlas.subagents.permissions import (
    PERMISSION_MODES,
    PERMISSION_RANK,
    WIDEST_PERMISSION,
    PermissionScope,
    is_subset,
    permission_rank,
)
from atlas.subagents.process import ExternalCliProcess, spawn_cli
from atlas.subagents.protocol import (
    RESULT_STATUSES,
    ProviderCapabilities,
    SubagentCreateRequest,
    SubagentHandle,
    SubagentProvider,
    SubagentResult,
)
from atlas.subagents.providers import (
    AcpProvider,
    ClaudeCodeProvider,
    CodexProvider,
    ExternalCliProvider,
    InProcessForkProvider,
    InProcessHandle,
    InProcessProvider,
    InProcessSpawnProvider,
    SdkProvider,
)
from atlas.subagents.registry import (
    PROVIDER_IDS,
    ProviderSpec,
    SubagentRegistry,
    build_default_registry,
    get_default_registry,
    reset_default_registry,
)
from atlas.subagents.worktree import WorktreeBinding, default_worktree_base

__all__ = [
    "AcpProvider",
    "ClaudeCodeProvider",
    "CodexProvider",
    "EVENT_ASSISTANT_TEXT",
    "EVENT_ERROR",
    "EVENT_KINDS",
    "EVENT_PROGRESS",
    "EVENT_RESULT",
    "EVENT_TOOL_CALL",
    "ExternalCliProcess",
    "ExternalCliProvider",
    "InProcessForkProvider",
    "InProcessHandle",
    "InProcessProvider",
    "InProcessSpawnProvider",
    "PERMISSION_MODES",
    "PERMISSION_RANK",
    "PROVIDER_IDS",
    "PermissionEscalationError",
    "PermissionScope",
    "ProviderCapabilities",
    "ProviderConflictError",
    "ProviderNotFoundError",
    "ProviderRegistrationError",
    "ProviderSpec",
    "ProviderUnavailableError",
    "RESULT_STATUSES",
    "SdkProvider",
    "SubagentCreateRequest",
    "SubagentError",
    "SubagentEvent",
    "SubagentHandle",
    "SubagentLifecycleError",
    "SubagentProvider",
    "SubagentRegistry",
    "SubagentResult",
    "WIDEST_PERMISSION",
    "WIRE_PROFILES",
    "WorktreeBinding",
    "WorktreeBindingError",
    "build_default_registry",
    "default_worktree_base",
    "get_default_registry",
    "is_subset",
    "normalize_wire_event",
    "parse_ndjson_line",
    "permission_rank",
    "reset_default_registry",
    "spawn_cli",
]
