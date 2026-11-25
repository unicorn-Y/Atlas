"""Workspace-scoped hook trust, discovery facade and reversible teardown.

Atlas' hook *execution* track is single-source in :mod:`atlas.runtime.hooks`.
This package adds the workspace authorization layer the DSH
``hook-protocol`` / ``hooks-claude-code`` / ``hooks-codex`` contracts require,
plus the DSH-shaped neutral vocabulary and adapters over the existing records:

``atlas.hooks.protocol``
    Dialect-neutral command/group/outcome types and the DSH hook event names,
    delegating parsing to ``atlas.runtime.hooks.parse_claude_hooks``.
``atlas.hooks.discovery``
    Locates ``.claude/settings.json`` (+``settings.local.json``) and
    ``.codex/hooks.json``, isolates malformed files per file, rejects a hook
    whose script path escapes the workspace, and produces the config digest a
    grant is bound to.
``atlas.hooks.trust``
    Default-deny workspace gate keyed by canonical workspace path + config
    digest, delegating the per-hook fingerprint verdict to ``HookStore``.
``atlas.hooks.runner``
    Thin async wrapper that places the gate in front of
    ``HookStore.execute`` / ``execute_claude_hooks``.
``atlas.hooks.disposer``
    Idempotent, reversible disable + trust revocation.
"""

from atlas.hooks.discovery import (
    HookConfigFile,
    HookDiscovery,
    canonical_workspace,
    config_digest,
    discover_workspace_hooks,
    hook_escape_reason,
    workspace_key,
)
from atlas.hooks.disposer import HookDisposalReport, HookDisposer
from atlas.hooks.protocol import (
    CLAUDE_EVENTS,
    CODEX_EVENTS,
    CommandHook,
    DiscoveredHook,
    HookDialect,
    HookOutcome,
    MatcherGroup,
    outcome_from_result,
    parse_dialect_config,
    parse_settings,
    split_command,
)
from atlas.hooks.runner import KNOWN_EVENTS, run_hook_group, run_workspace_hooks
from atlas.hooks.trust import (
    HookTrustError,
    TrustDecision,
    WorkspaceHookTrust,
    WorkspaceNotTrustedError,
    default_trust_path,
)

__all__ = [
    "CLAUDE_EVENTS",
    "CODEX_EVENTS",
    "CommandHook",
    "DiscoveredHook",
    "HookConfigFile",
    "HookDisposalReport",
    "HookDiscovery",
    "HookDisposer",
    "HookDialect",
    "HookOutcome",
    "HookTrustError",
    "KNOWN_EVENTS",
    "MatcherGroup",
    "TrustDecision",
    "WorkspaceHookTrust",
    "WorkspaceNotTrustedError",
    "canonical_workspace",
    "config_digest",
    "default_trust_path",
    "discover_workspace_hooks",
    "hook_escape_reason",
    "outcome_from_result",
    "parse_dialect_config",
    "parse_settings",
    "run_hook_group",
    "run_workspace_hooks",
    "split_command",
    "workspace_key",
]
