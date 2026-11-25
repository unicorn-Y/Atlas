"""Thin execution facade over the single hook runtime.

No subprocess machinery lives here: execution is
``HookStore.execute`` (which already applies the per-hook trust preflight,
timeout, process-tree cancellation and the exit-code/stdout contract) or
``execute_claude_hooks`` for one already-normalized group.  This module's only
job is to put the workspace gate in front of them, so an unapproved workspace
can never reach the runner at all.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from atlas.hooks.discovery import HookDiscovery
from atlas.hooks.protocol import DiscoveredHook, HookOutcome, outcome_from_result
from atlas.hooks.trust import WorkspaceHookTrust, WorkspaceNotTrustedError
from atlas.runtime.hooks import (
    _ATLAS_TO_CLAUDE,
    CLAUDE_HOOK_EVENTS,
    execute_claude_hooks,
)

__all__ = ["KNOWN_EVENTS", "run_hook_group", "run_workspace_hooks"]

KNOWN_EVENTS = frozenset(CLAUDE_HOOK_EVENTS) | frozenset(_ATLAS_TO_CLAUDE)


async def run_workspace_hooks(
    discovery: HookDiscovery,
    event: str,
    payload: Mapping[str, Any],
    *,
    trust: WorkspaceHookTrust,
    emit: Any = None,
) -> HookOutcome:
    """Run this workspace's hooks for *event* after the workspace gate passes.

    Raises :class:`~atlas.hooks.trust.WorkspaceNotTrustedError` **before** any child
    process exists when the workspace grant is missing, stale, or does not
    cover every discovered hook.  An empty hook set is a no-op.
    """
    if event not in KNOWN_EVENTS:
        raise ValueError(f"unknown hook event: {event!r}")
    if not discovery.hooks:
        return HookOutcome()
    trust.require(discovery)
    result = await trust.store.execute(
        event, dict(payload), cwd=str(discovery.workspace), emit=emit,
        workspace_hook_trust=trust,
    )
    return outcome_from_result(result)


async def run_hook_group(
    hook: DiscoveredHook,
    payload: Mapping[str, Any],
    *,
    discovery: HookDiscovery,
    trust: WorkspaceHookTrust,
    emit: Any = None,
) -> HookOutcome:
    """Run exactly one discovered group through the same gate and runtime."""
    decision = trust.check(discovery.workspace, hook.trust_record())
    if not decision.allowed:
        raise WorkspaceNotTrustedError(
            f"hook {hook.hook_id} is not authorized in {discovery.workspace}: "
            f"{decision.state} ({decision.reason})"
        )
    result = await execute_claude_hooks(
        [hook.record], hook.event, dict(payload),
        cwd=str(discovery.workspace), emit=emit,
    )
    return outcome_from_result(result)
