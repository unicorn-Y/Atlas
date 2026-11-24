"""Reversible hook registration teardown.

Hooks live in user/project config files that Atlas does not own, so "uninstall"
cannot mean deleting the file.  It means: stop offering the registration, stop
trusting it, and leave a durable, reversible record.  The runtime already has
both levers — ``HookStore.set_hook_enabled`` (an override) and
``HookStore.set_hook_trust`` — and this disposer uses them through the
workspace gate, so a dispose is idempotent and provable:

* every bound hook id is disabled in the store's override table;
* the workspace trust grant is removed and the per-hook trust marked false;
* an optional ``unregister`` callback lets a caller drop a live in-memory
  listener as well;
* calling ``dispose()`` twice changes nothing and reports ``already_disposed``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import structlog

from atlas.hooks.discovery import HookDiscovery, discover_workspace_hooks
from atlas.hooks.trust import WorkspaceHookTrust

log = structlog.get_logger()

__all__ = ["HookDisposalReport", "HookDisposer"]


@dataclass(frozen=True)
class HookDisposalReport:
    """What one dispose changed (or why it changed nothing)."""

    workspace: str
    disposed: bool
    already_disposed: bool = False
    disabled_hook_ids: tuple[str, ...] = ()
    revoked_hook_ids: tuple[str, ...] = ()
    unregistered_hook_ids: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "disposed": self.disposed,
            "already_disposed": self.already_disposed,
            "disabled_hook_ids": list(self.disabled_hook_ids),
            "revoked_hook_ids": list(self.revoked_hook_ids),
            "unregistered_hook_ids": list(self.unregistered_hook_ids),
            "errors": list(self.errors),
        }


class HookDisposer:
    """One-shot, idempotent teardown for a workspace's hook registration."""

    def __init__(
        self,
        trust: WorkspaceHookTrust,
        *,
        workspace: Any | None = None,
        discovery: HookDiscovery | None = None,
        store: Any | None = None,
        unregister: Callable[[str], Any] | None = None,
        disable: bool = True,
    ) -> None:
        if discovery is None and workspace is None:
            raise ValueError("HookDisposer requires a workspace or a discovery")
        self._trust = trust
        self._store = store if store is not None else trust.store
        self._workspace = workspace
        self._discovery = discovery
        self._unregister = unregister
        self._disable = disable
        self._disposed = False

    @property
    def disposed(self) -> bool:
        return self._disposed

    def dispose(self) -> HookDisposalReport:
        """Disable, revoke and unregister; safe to call more than once."""
        discovery = self._discovery or discover_workspace_hooks(
            self._workspace, user_home=self._trust.user_home,
        )
        workspace = str(discovery.workspace)
        if self._disposed:
            return HookDisposalReport(
                workspace=workspace, disposed=True, already_disposed=True,
            )
        binding = self._trust.binding(discovery.workspace)
        ids = set(discovery.hook_ids)
        if binding is not None:
            ids.update(str(item) for item in binding.get("hook_ids") or [])
        # A rejected (escaping) group still sits in the config; disabling it
        # removes the fail-closed denial its presence would keep causing,
        # without ever granting it trust.
        ids.update(
            str(item.get("hook_id")) for item in discovery.rejected
            if item.get("hook_id")
        )
        errors: list[str] = []
        disabled: list[str] = []
        unregistered: list[str] = []
        if self._disable:
            for hook_id in sorted(ids):
                try:
                    self._store.set_hook_enabled(hook_id, False, cwd=workspace)
                    disabled.append(hook_id)
                except (KeyError, ValueError, OSError) as exc:
                    errors.append(f"disable {hook_id}: {type(exc).__name__}: {exc}")
        if self._unregister is not None:
            for hook_id in sorted(ids):
                try:
                    self._unregister(hook_id)
                    unregistered.append(hook_id)
                except (KeyError, ValueError, OSError, TypeError, AttributeError) as exc:
                    errors.append(f"unregister {hook_id}: {type(exc).__name__}: {exc}")
        revoked = self._trust.revoke(discovery.workspace)
        self._disposed = True
        log.info(
            "hooks.workspace_disposed", workspace=workspace,
            disabled=len(disabled), revoked=len(revoked["revoked_hook_ids"]),
            errors=len(errors),
        )
        return HookDisposalReport(
            workspace=workspace, disposed=True,
            disabled_hook_ids=tuple(disabled),
            revoked_hook_ids=tuple(revoked["revoked_hook_ids"]),
            unregistered_hook_ids=tuple(unregistered),
            errors=tuple(errors),
        )
