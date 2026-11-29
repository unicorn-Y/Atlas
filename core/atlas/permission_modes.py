"""One canonical permission-mode vocabulary for every Atlas surface.

Before this module the same eleven names were repeated in four validators and
two alias maps. ``build`` and ``yolo`` were accepted at the API boundary but the
kernel compared the raw value against ``ask_writes`` / ``full_access``, so a
ZCode alias silently skipped a gate. Every producer and consumer now imports
the set, the alias map and the normalizer from here:

* :data:`PERMISSION_MODES` - every accepted user-facing and internal name;
* :func:`normalize_permission_mode` - map an alias onto its Atlas behaviour;
* :func:`is_valid_permission_mode` - the only validator rule;
* :func:`runtime_permission_mode` - what the kernel/tool node should compare.
"""

from __future__ import annotations

from typing import Any, Final

#: Every accepted name. Aliases are part of the wire contract because existing
#: conversations, presets and agent definitions persist them.
PERMISSION_MODES: Final[frozenset[str]] = frozenset({
    "full_access", "ask_each", "ask_writes", "auto_file", "plan", "read_only",
    "build", "edit", "guarded", "auto", "yolo",
})

#: ZCode aliases. ``build`` is Atlas' ask-before-any-mutation mode and ``yolo``
#: is the documented full-access bypass.
PERMISSION_MODE_ALIASES: Final[dict[str, str]] = {
    "build": "ask_writes",
    "yolo": "full_access",
    "default": "ask_writes",
}

#: Modes the policy engine owns as explicit approval gates (read-only/plan are
#: rejections, not questions, and the two full-access names are bypasses).
APPROVAL_MODES: Final[frozenset[str]] = frozenset({
    "ask_each", "ask_writes", "auto_file", "edit", "guarded", "auto",
})

#: Modes where the kernel must not enable the atlas_policy approval seam.
NON_APPROVAL_MODES: Final[frozenset[str]] = frozenset({
    "", "full_access", "yolo", "read_only", "plan",
})


def normalize_permission_mode(mode: Any) -> str:
    """Map a user-facing ZCode mode onto the internal policy name."""
    value = str(mode or "").strip().lower()
    return PERMISSION_MODE_ALIASES.get(value, value)


def is_valid_permission_mode(mode: Any) -> bool:
    """True when ``mode`` is an accepted alias or canonical mode."""
    return str(mode or "").strip().lower() in PERMISSION_MODES


def runtime_permission_mode(mode: Any) -> str:
    """The value the kernel and tool node must compare.

    Aliases are resolved here so a persisted ``build`` cannot bypass the
    ``ask_writes`` branch and a persisted ``yolo`` cannot bypass the streaming
    prefetch/full-access branch.
    """
    return normalize_permission_mode(mode)


def requires_approval_seam(mode: Any) -> bool:
    """Whether this mode should let atlas_policy ask for per-call approval."""
    return str(mode or "").strip().lower() not in NON_APPROVAL_MODES


__all__ = [
    "APPROVAL_MODES",
    "NON_APPROVAL_MODES",
    "PERMISSION_MODE_ALIASES",
    "PERMISSION_MODES",
    "is_valid_permission_mode",
    "normalize_permission_mode",
    "requires_approval_seam",
    "runtime_permission_mode",
]