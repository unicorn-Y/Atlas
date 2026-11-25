"""Explicit trust for a plugin's *executable* side effects.

DSH's Cordis loader never lets a plugin reach process execution or a network
transport before the loader entry is enabled **and** the deployment has
reviewed it; Atlas had two gaps in ``PluginRuntime``:

* a plugin that was merely enabled registered ``HookBus`` handlers that ran
  arbitrary commands with no review at all, and
* every ``.mcp.json``/manifest-declared server was connected (stdio means a
  child process) during ``load_all`` with no decision recorded.

This module is the decision layer for both. It is deliberately pure: callers
pass the persisted plugin state dict and the current *side-effect fingerprint*
of the plugin, and get a :class:`TrustDecision` back. Persistence stays in
``PluginRuntime`` so one lock and one state file own every write.

Trust sources, in precedence order:

``legacy``
    ``state["hook_trust"]`` / ``state["mcp_trust"]`` boolean overrides. Kept
    for the existing per-hook review surface and for state files written by
    older Atlas builds. An explicit ``False`` here denies even a bundled
    plugin; an explicit ``True`` authorizes without a fingerprint.
``explicit``
    ``state["plugin_trust"][name]``: a fingerprint-pinned, per-kind grant
    written by :meth:`PluginRuntime.grant_plugin_trust` (only reachable from
    the user-facing HTTP route). A changed hook/MCP surface makes the record
    ``stale`` and denies again, so an upgraded plugin never inherits consent.
``bundled``
    The plugin lives inside the runtime's *bundled* plugin directory — the
    application's own shipped ``plugins/`` tree. That tree is part of the
    distribution the operator installed, the same trust domain as Atlas' own
    code, so its hooks/MCP servers may start. Installed copies, marketplace
    and git checkouts, and expert-mode extra roots are **not** bundled.

Nothing else is trusted: fail-closed is the default for every installed
plugin.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

#: The two kinds of plugin contribution that can execute code or open a
#: transport. Text contributions (skills/commands/agents) never consult trust.
TRUST_KINDS = ("hooks", "mcp")

#: Persisted top-level state keys.
TRUST_RECORD_KEY = "plugin_trust"
LEGACY_HOOK_KEY = "hook_trust"
LEGACY_MCP_KEY = "mcp_trust"

_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


def side_effect_fingerprint(
    *, version: str, hooks: Any, mcp: Any, permissions: Any = None,
) -> str:
    """Hash the executable surface of one plugin.

    Only what can run is included: the version, the normalized hook specs
    (point/argv/matcher), the MCP server configurations, and the declared
    permissions. Editing a ``SKILL.md`` therefore keeps an approval alive,
    while changing a hook command, adding a server, or bumping the version
    invalidates it.
    """
    payload = {
        "version": str(version or ""),
        "hooks": sorted(
            json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
            for item in (hooks or [])
        ),
        "mcp": {
            str(name): json.loads(
                json.dumps(spec, sort_keys=True, ensure_ascii=False, default=str),
            )
            for name, spec in sorted((mcp or {}).items())
        },
        "permissions": json.loads(
            json.dumps(permissions or {}, sort_keys=True, ensure_ascii=False, default=str),
        ),
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class TrustDecision:
    """Per-kind authorization for a plugin's executable contributions."""

    hooks: bool
    mcp: bool
    hooks_source: str
    mcp_source: str
    fingerprint: str
    record: dict[str, Any] | None = None
    stale: bool = False

    def allows(self, kind: str) -> bool:
        if kind == "hooks":
            return self.hooks
        if kind == "mcp":
            return self.mcp
        raise ValueError(f"unknown trust kind: {kind}")

    def source_of(self, kind: str) -> str:
        return self.hooks_source if kind == "hooks" else self.mcp_source

    @property
    def state(self) -> str:
        if self.stale:
            return "stale"
        if self.hooks and self.mcp:
            return "trusted"
        if self.hooks or self.mcp:
            return "partial"
        return "untrusted"

    def to_dict(self) -> dict[str, Any]:
        return {
            "hooks": self.hooks,
            "mcp": self.mcp,
            "hooksSource": self.hooks_source,
            "mcpSource": self.mcp_source,
            "fingerprint": self.fingerprint,
            "state": self.state,
            "record": dict(self.record) if isinstance(self.record, dict) else None,
        }


def _legacy(state: dict[str, Any], key: str, name: str) -> bool | None:
    overrides = state.get(key)
    if isinstance(overrides, dict) and name in overrides:
        return overrides[name] is True
    return None


def _record(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    records = state.get(TRUST_RECORD_KEY)
    if not isinstance(records, dict):
        return None
    record = records.get(name)
    return record if isinstance(record, dict) else None


def evaluate(
    state: dict[str, Any], name: str, *, bundled: bool, fingerprint: str,
) -> TrustDecision:
    """Decide each kind independently; never let one kind authorize the other."""
    record = _record(state, name)
    record_fresh = bool(
        record
        and record.get("fingerprint") == fingerprint
        and _FINGERPRINT_RE.fullmatch(fingerprint or "")
    )
    stale = bool(record and not record_fresh)

    hooks_source: str
    mcp_source: str
    hooks = False
    mcp = False
    legacy_hooks = _legacy(state, LEGACY_HOOK_KEY, name)
    legacy_mcp = _legacy(state, LEGACY_MCP_KEY, name)
    if legacy_hooks is not None:
        hooks, hooks_source = legacy_hooks, "legacy"
    elif record_fresh and record is not None and record.get("hooks") is True:
        hooks, hooks_source = True, "explicit"
    elif bundled:
        hooks, hooks_source = True, "bundled"
    else:
        hooks_source = "stale" if stale else "untrusted"

    if legacy_mcp is not None:
        mcp, mcp_source = legacy_mcp, "legacy"
    elif record_fresh and record is not None and record.get("mcp") is True:
        mcp, mcp_source = True, "explicit"
    elif bundled:
        mcp, mcp_source = True, "bundled"
    else:
        mcp_source = "stale" if stale else "untrusted"

    return TrustDecision(
        hooks=hooks,
        mcp=mcp,
        hooks_source=hooks_source,
        mcp_source=mcp_source,
        fingerprint=fingerprint,
        record=record,
        stale=stale,
    )


def grant_record(
    *, fingerprint: str, hooks: bool, mcp: bool, granted_at: str,
    version: str = "",
) -> dict[str, Any]:
    """Build the persisted record for one explicit user grant (validated input)."""
    if not _FINGERPRINT_RE.fullmatch(str(fingerprint or "")):
        raise ValueError("fingerprint must be 64 lowercase hex characters")
    if not isinstance(hooks, bool) or not isinstance(mcp, bool):
        raise ValueError("hooks and mcp must be booleans")
    if not (hooks or mcp):
        raise ValueError("a trust grant must authorize hooks or mcp")
    return {
        "fingerprint": str(fingerprint),
        "hooks": hooks,
        "mcp": mcp,
        "version": str(version or ""),
        "grantedAt": str(granted_at),
        "source": "explicit",
    }


def revoke_record(
    record: dict[str, Any] | None, *, hooks: bool, mcp: bool,
) -> dict[str, Any] | None:
    """Drop the requested kinds from an existing record; ``None`` means gone."""
    if not isinstance(record, dict):
        return None
    remaining_hooks = bool(record.get("hooks")) and not hooks
    remaining_mcp = bool(record.get("mcp")) and not mcp
    if not (remaining_hooks or remaining_mcp):
        return None
    return {**record, "hooks": remaining_hooks, "mcp": remaining_mcp}