"""Monotonic child authority: a child may only narrow what its parent holds.

Atlas already ranks its permission presets in ``atlas.agent.enrichment`` when it
applies an agent definition's ``permission_mode``; this module makes that rank
the seam's contract instead of a local table on one call path.

Two rules are enforced, both fail-closed:

* **Presets** — an equal or stricter mode is accepted, a wider one raises
  :class:`~atlas.subagents.errors.PermissionEscalationError`.
* **Tools** — a child allow-list must be a subset of the parent's (``None`` on
  the parent means "unrestricted"), and denials accumulate; a name that is both
  allowed and denied stays denied.

A child scope also records the parent's ``scope_id``, so an audit can walk the
chain and reconstruct exactly what authority each level was granted. Worktree
bindings are per-child: aliasing the parent's binding is an escalation-shaped
mistake (one teardown would delete another child's directory), so it is refused.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from atlas.subagents.errors import PermissionEscalationError, WorktreeBindingError
from atlas.subagents.worktree import WorktreeBinding

__all__ = [
    "PERMISSION_MODES",
    "PERMISSION_RANK",
    "PermissionScope",
    "WIDEST_PERMISSION",
    "is_subset",
    "permission_rank",
]

#: Widest first, narrowest last; the numbers are the contract, not an ordering
#: of the strings. Mirrors ``atlas.agent.enrichment``'s apply-time rank table.
PERMISSION_RANK: dict[str, int] = {
    "full_access": 0,
    "auto_file": 1,
    "ask_writes": 2,
    "ask_each": 3,
    "plan": 4,
    "read_only": 5,
}
PERMISSION_MODES: frozenset[str] = frozenset(PERMISSION_RANK)
WIDEST_PERMISSION = "full_access"


def permission_rank(mode: str) -> int:
    """Rank one preset; unknown presets are refused (never silently widest)."""
    try:
        return PERMISSION_RANK[str(mode)]
    except KeyError as exc:
        raise PermissionEscalationError(
            f"unknown permission mode: {mode!r}", field="permission_mode", requested=mode,
        ) from exc


def _tool_set(values: Iterable[str] | None) -> frozenset[str] | None:
    if values is None:
        return None
    items = [values] if isinstance(values, str) else list(values)
    cleaned: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item.strip():
            raise PermissionEscalationError(
                f"tool names must be non-empty strings: {item!r}", field="tool_allow",
            )
        cleaned.add(item.strip())
    return frozenset(cleaned)


@dataclass(frozen=True)
class PermissionScope:
    """One level of the delegation chain and the authority it actually holds."""

    scope_id: str
    permission_mode: str = WIDEST_PERMISSION
    #: ``None`` means every tool; a frozenset is the exact allow-list.
    tool_allow: frozenset[str] | None = None
    tool_deny: frozenset[str] = frozenset()
    worktree: WorktreeBinding | None = None
    parent_scope_id: str | None = None
    depth: int = 0
    agent_type: str = "general"
    role: str = "leaf"
    memory_namespace: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.scope_id, str) or not self.scope_id.strip():
            raise PermissionEscalationError(
                "permission scope requires a scope_id", field="scope_id",
            )
        permission_rank(self.permission_mode)
        if type(self.depth) is not int or self.depth < 0:
            raise PermissionEscalationError("permission scope depth must be >= 0", field="depth")
        if self.tool_allow is not None and not isinstance(self.tool_allow, frozenset):
            object.__setattr__(self, "tool_allow", frozenset(self.tool_allow))
        if not isinstance(self.tool_deny, frozenset):
            object.__setattr__(self, "tool_deny", frozenset(self.tool_deny))

    # -- queries --

    def allows(self, tool: str) -> bool:
        """Whether this scope permits ``tool``; denial always wins."""
        name = str(tool or "")
        if not name or name in self.tool_deny:
            return False
        return self.tool_allow is None or name in self.tool_allow

    def allows_mode(self, mode: str) -> bool:
        """Whether ``mode`` is at least as strict as this scope's preset."""
        return permission_rank(mode) >= permission_rank(self.permission_mode)

    def is_subset_of(self, parent: PermissionScope) -> bool:
        """Formal monotonic-tightening predicate used by the tests and audits."""
        if permission_rank(self.permission_mode) < permission_rank(parent.permission_mode):
            return False
        if parent.tool_allow is not None:
            if self.tool_allow is None:
                return False
            if not self.tool_allow <= parent.tool_allow:
                return False
        if not parent.tool_deny <= self.tool_deny:
            return False
        if self.worktree is not None and parent.worktree is not None:
            if self.worktree.path == parent.worktree.path:
                return False
        return True

    def as_dict(self) -> dict[str, Any]:
        """JSON-shaped snapshot for events, boards and audit logs."""
        return {
            "scope_id": self.scope_id,
            "parent_scope_id": self.parent_scope_id,
            "permission_mode": self.permission_mode,
            "tool_allow": None if self.tool_allow is None else sorted(self.tool_allow),
            "tool_deny": sorted(self.tool_deny),
            "worktree": None if self.worktree is None else self.worktree.as_dict(),
            "depth": self.depth,
            "agent_type": self.agent_type,
            "role": self.role,
            "memory_namespace": self.memory_namespace,
        }

    # -- narrowing --

    def tighten(
        self,
        *,
        scope_id: str,
        permission_mode: str | None = None,
        tool_allow: Iterable[str] | None = None,
        tool_deny: Iterable[str] = (),
        worktree: WorktreeBinding | None = None,
        agent_type: str | None = None,
        role: str | None = None,
        memory_namespace: str | None = None,
    ) -> PermissionScope:
        """Derive a child scope that is provably no wider than this one.

        ``tool_allow=None`` inherits the parent's list; passing a list narrows
        it. Missing arguments inherit. Every refusal names the offending field
        so the caller can report a precise denial to the model.
        """
        mode = self.permission_mode if permission_mode is None else str(permission_mode)
        if permission_rank(mode) < permission_rank(self.permission_mode):
            raise PermissionEscalationError(
                f"child permission {mode} is wider than parent "
                f"{self.permission_mode}; children may only narrow authority",
                field="permission_mode",
                requested=mode,
                parent=self.permission_mode,
            )

        requested_allow = _tool_set(tool_allow)
        if requested_allow is not None and self.tool_allow is not None:
            extra = sorted(requested_allow - self.tool_allow)
            if extra:
                raise PermissionEscalationError(
                    "child tool allow-list adds tools the parent does not hold: "
                    + ", ".join(extra),
                    field="tool_allow",
                    requested=extra,
                    parent=sorted(self.tool_allow),
                )
        child_allow = self.tool_allow if requested_allow is None else requested_allow
        child_deny = frozenset(self.tool_deny | (_tool_set(tool_deny) or frozenset()))

        if worktree is not None:
            if not isinstance(worktree, WorktreeBinding):
                raise WorktreeBindingError("worktree must be a WorktreeBinding instance")
            if self.worktree is not None and worktree.path == self.worktree.path:
                raise WorktreeBindingError(
                    "child worktree must be independent of the parent's binding",
                    code="worktree_aliases_parent",
                )
            if not worktree.bound:
                raise WorktreeBindingError(
                    "child worktree binding is already released", code="worktree_unbound",
                )
        return PermissionScope(
            scope_id=str(scope_id),
            permission_mode=mode,
            tool_allow=child_allow,
            tool_deny=child_deny,
            worktree=worktree,
            parent_scope_id=self.scope_id,
            depth=self.depth + 1,
            agent_type=str(agent_type or self.agent_type),
            role=str(role or "leaf"),
            memory_namespace=(self.memory_namespace if memory_namespace is None else str(memory_namespace)),
        )


def is_subset(child: PermissionScope, parent: PermissionScope) -> bool:
    """Module-level form of :meth:`PermissionScope.is_subset_of`."""
    return child.is_subset_of(parent)
