"""Monotonic permission merging for agent presets (root fix for P0-6).

The P0-6 defect: resolving a preset/profile used to *replace* the run's
permission decision, so an explicit ``permission_mode="read_only"`` could be
silently upgraded to a writable run by attaching an ordinary preset. The rule
enforced here is the inverse — merging may only ever tighten:

* ``read_only`` is absorbing in both directions. A session that asked for
  read-only stays read-only even when the preset is writable, and a preset whose
  ``permission_ceiling`` is ``read_only`` keeps a writable session read-only.
* Every other dimension (permission mode, tool allow/deny) resolves to the
  stricter of the two sides. The result can never be wider than either input.

This module is pure — no runtime, no file I/O — so the same function can be
called from the HTTP surface, the registry, and (via the three-line patch in the
delivery report) ``run_drive.py``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from atlas.presets.models import AgentPreset

#: Widest → narrowest. ``read_only`` is the absorbing maximum. The ZCode
#: aliases (``yolo``/``build``) rank beside the Atlas mode they mean; the
#: autonomy tiers sit between full access and the explicit ask modes.
PERMISSION_MODE_RANK: dict[str, int] = {
    "full_access": 0,
    "yolo": 0,
    "auto": 1,
    "auto_file": 2,
    "guarded": 2,
    "edit": 3,
    "ask_writes": 4,
    "build": 4,
    "ask_each": 5,
    "plan": 6,
    "read_only": 7,
}


def _names(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError(f"{label} must be a list of non-empty strings")
    return list(dict.fromkeys(item.strip() for item in value))


def stricter_mode(left: str | None, right: str | None) -> str:
    """The narrower of two permission modes (``full_access`` when both are unset)."""
    modes = [mode for mode in (left, right) if mode is not None]
    for mode in modes:
        if mode not in PERMISSION_MODE_RANK:
            raise ValueError(f"unknown permission mode: {mode}")
    if not modes:
        return "full_access"
    return max(modes, key=lambda mode: PERMISSION_MODE_RANK[mode])


def _intersect_tool_allow(
    session_allow: list[str] | None, preset_allow: list[str] | None,
) -> list[str] | None:
    if session_allow is None:
        return preset_allow
    if preset_allow is None:
        return session_allow
    from atlas.engine.tool_permissions import intersect_tool_allow

    return intersect_tool_allow(session_allow, preset_allow)


@dataclass(frozen=True)
class EffectivePermissions:
    """The effective permission surface of one session under one preset."""

    preset_id: str
    permission_ceiling: str
    permission_mode: str
    read_only: bool
    tool_allow: list[str] | None
    tool_deny: list[str]
    #: Human-readable list of the tightening rules that fired, for the API and logs.
    constraints: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "preset_id": self.preset_id,
            "permission_ceiling": self.permission_ceiling,
            "permission_mode": self.permission_mode,
            "read_only": self.read_only,
            "tool_allow": self.tool_allow,
            "tool_deny": self.tool_deny,
            "constraints": list(self.constraints),
        }


def resolve_effective_permissions(
    preset: AgentPreset | None,
    *,
    session_read_only: bool = False,
    session_permission_mode: str | None = None,
    session_tool_allow: list[str] | None = None,
    session_tool_deny: Iterable[str] | None = None,
) -> EffectivePermissions:
    """Merge a session's explicit permissions with a preset, tightening only.

    ``preset=None`` means no capability set is attached: the session's own
    permission decision passes through unchanged. ``session_permission_mode``
    may be any mode in :data:`atlas.presets.models.PERMISSION_MODES`; anything
    else is a caller bug and raises ``ValueError``. ``session_read_only`` is the
    explicit session-level flag (``run.read_only``): truthy always wins and is
    never cleared by an ordinary preset.
    """
    if session_permission_mode is not None and session_permission_mode not in PERMISSION_MODE_RANK:
        raise ValueError(f"unknown permission mode: {session_permission_mode}")
    session_deny = _names(list(session_tool_deny or []), "session_tool_deny")
    session_allow = (
        None if session_tool_allow is None else _names(session_tool_allow, "session_tool_allow")
    )

    explicit_read_only = bool(session_read_only)
    ceiling = preset.permission_ceiling if preset is not None else None
    preset_read_only = bool(preset is not None and preset.read_only)

    constraints: list[str] = []
    if explicit_read_only:
        constraints.append("session:read_only")
    if preset_read_only:
        constraints.append(f"preset:{preset.id}:read_only")
    read_only = explicit_read_only or preset_read_only

    if read_only:
        permission_mode = "read_only"
        constraints.append("read_only:absorbing")
    else:
        base = session_permission_mode or "full_access"
        permission_mode = stricter_mode(base, ceiling)
        if permission_mode != base:
            constraints.append(f"preset:{preset.id}:ceiling:{ceiling}")
        # A bare ``session_permission_mode="read_only"`` (without the explicit
        # flag) is still read-only; the boolean and the mode must never disagree.
        if permission_mode == "read_only":
            read_only = True

    if preset is None:
        tool_allow = session_allow
        tool_deny = sorted(set(session_deny))
    else:
        tools = preset.tools
        allow_all = bool(tools.get("allow_all", True))
        preset_allow = None if allow_all else _names(tools.get("allow") or [], "preset tools.allow")
        if allow_all and session_allow is None:
            tool_allow = None
        else:
            tool_allow = _intersect_tool_allow(session_allow, preset_allow)
            if tool_allow != session_allow:
                constraints.append(f"preset:{preset.id}:tools.allow")
        preset_deny = _names(tools.get("deny") or [], "preset tools.deny")
        merged_deny = sorted(set(session_deny) | set(preset_deny))
        if preset_deny:
            constraints.append(f"preset:{preset.id}:tools.deny")
        tool_deny = merged_deny

    return EffectivePermissions(
        preset_id=preset.id if preset is not None else "",
        permission_ceiling=ceiling or "full_access",
        permission_mode=permission_mode,
        read_only=read_only,
        tool_allow=tool_allow,
        tool_deny=tool_deny,
        constraints=tuple(dict.fromkeys(constraints)),
    )


def assert_monotonic(
    before: EffectivePermissions, after: EffectivePermissions,
) -> bool:
    """True when *after* is no wider than *before* on every dimension.

    The registry exposes this as a post-condition guard: any resolver change
    that widens a permission is a bug, so callers can fail loud instead of
    shipping a silent escalation.
    """
    if before.read_only and not after.read_only:
        return False
    if PERMISSION_MODE_RANK[after.permission_mode] < PERMISSION_MODE_RANK[before.permission_mode]:
        return False
    if before.tool_allow is None:
        pass
    elif after.tool_allow is None:
        return False
    elif not set(after.tool_allow) <= set(before.tool_allow):
        return False
    return set(before.tool_deny) <= set(after.tool_deny)


def named_permission_presets() -> list[dict[str, Any]]:
    """The approval-policy preset table in the one shape every surface returns.

    Shared by ``/api/permissions`` and ``/api/permissions/presets`` so the two
    responses cannot drift; it also keeps the duplicated row construction out of
    ``permissions_router.py``.
    """
    from atlas.approval_policy import PERMISSION_PRESETS

    return [{"name": name, **body} for name, body in PERMISSION_PRESETS.items()]


__all__ = [
    "EffectivePermissions",
    "PERMISSION_MODE_RANK",
    "assert_monotonic",
    "named_permission_presets",
    "resolve_effective_permissions",
    "stricter_mode",
]
