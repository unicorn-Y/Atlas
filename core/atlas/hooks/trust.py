"""Explicit, workspace-scoped authorization for hook execution.

The runtime already answers "is this exact hook revision approved?" through
``HookStore.trust_status`` / ``set_hook_trust`` (a per-hook fingerprint bound to
command, event, matcher and source).  That decision is deliberately *global*:
one approval of a user-level hook follows the hook everywhere.

This module adds the missing workspace gate, and does not duplicate the
fingerprint decision:

* **default deny** — an unapproved workspace never executes a hook, even when
  every individual hook was approved elsewhere;
* a grant is keyed by the **canonical workspace path** *and* the **config
  digest** of every hook config file contributing to that workspace, so adding,
  removing or editing a hook invalidates the whole grant until it is reviewed
  again;
* the per-hook verdict is delegated to ``HookStore.trust_status``; this gate
  can only narrow it, never widen it;
* revocation removes the binding and marks the per-hook trust false in the same
  call, so the next gate consult denies immediately (no cache to expire).

Persistence is a small JSON document (atomic replace, owner-only where the
platform supports it).  The authoritative per-hook state remains
``HookStore``'s own ``hooks.trust.json``.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from atlas.hooks.discovery import (
    HookDiscovery,
    canonical_workspace,
    config_digest,
    workspace_key,
)

log = structlog.get_logger()

__all__ = [
    "HookTrustError",
    "TrustDecision",
    "WorkspaceHookTrust",
    "WorkspaceNotTrustedError",
    "default_trust_path",
]


class HookTrustError(RuntimeError):
    """Base error for hook trust authorization failures."""


class WorkspaceNotTrustedError(HookTrustError):
    """The workspace (or its current hook configuration) has no valid grant."""


@dataclass(frozen=True)
class TrustDecision:
    allowed: bool
    workspace: str
    workspace_key: str
    state: str
    reason: str = ""
    hook_id: str = ""
    config_digest: str = ""
    fingerprint: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed, "workspace": self.workspace,
            "workspace_key": self.workspace_key, "state": self.state,
            "reason": self.reason, "hook_id": self.hook_id,
            "config_digest": self.config_digest, "fingerprint": self.fingerprint,
        }


def default_trust_path() -> Path:
    """Where the workspace bindings live when the caller names no path."""
    from atlas.config import get_config

    return Path(get_config().db_path).parent / "hooks.workspace-trust.json"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomic replace with an owner-only mode where the platform supports it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    try:
        os.chmod(temp, 0o600)
    except OSError:
        # Windows ACLs ignore POSIX modes; the atomic replace still applies.
        pass
    os.replace(temp, path)


class WorkspaceHookTrust:
    """Workspace gate layered over one ``HookStore`` trust registry."""

    def __init__(
        self,
        store: Any,
        binding_path: str | Path | None = None,
        *,
        user_home: str | Path | None = None,
    ) -> None:
        self._store = store
        self._path = (
            Path(binding_path).expanduser() if binding_path is not None
            else default_trust_path()
        )
        self._user_home = Path(user_home).expanduser() if user_home is not None else None
        self._lock = threading.RLock()

    @property
    def store(self) -> Any:
        return self._store

    @property
    def binding_path(self) -> Path:
        return self._path

    @property
    def user_home(self) -> Path | None:
        """The user-home root hook discovery used, when the caller pinned one."""
        return self._user_home

    # -- persistence ------------------------------------------------------

    def _read(self) -> dict[str, Any]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {"version": 1, "workspaces": {}}
        if not isinstance(data, Mapping) or data.get("version") != 1:
            return {"version": 1, "workspaces": {}}
        workspaces = data.get("workspaces")
        return {
            "version": 1,
            "workspaces": dict(workspaces) if isinstance(workspaces, Mapping) else {},
        }

    def _write(self, data: Mapping[str, Any]) -> None:
        _write_private_json(self._path, data)

    def current_digest(self, workspace: str | Path) -> str:
        return config_digest(workspace, user_home=self._user_home)

    def binding(self, workspace: str | Path) -> dict[str, Any] | None:
        key = workspace_key(workspace)
        with self._lock:
            entry = self._read()["workspaces"].get(key)
        return dict(entry) if isinstance(entry, Mapping) else None

    def is_bound(self, workspace: str | Path) -> bool:
        """Whether a grant exists whose config digest still matches the files."""
        entry = self.binding(workspace)
        if entry is None:
            return False
        return entry.get("config_digest") == self.current_digest(workspace)

    # -- grant / revoke ---------------------------------------------------

    def grant(
        self,
        workspace: str | Path,
        *,
        discovery: HookDiscovery | None = None,
        hook_ids: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Approve the workspace's current hooks after an explicit review.

        Every id must exist in the workspace's current configuration and is
        approved through ``HookStore.set_hook_trust`` with the exact current
        fingerprint.  A grant for a different config digest first revokes the
        previous ids, so a stale approval cannot survive a config edit.
        """
        root = canonical_workspace(workspace)
        key = workspace_key(root)
        digest = (
            discovery.config_digest
            if discovery is not None and _same_root(discovery.workspace, root)
            else self.current_digest(root)
        )
        available = {
            str(item.get("id")): item
            for item in self._store.list_all(str(root))
            if isinstance(item, Mapping) and item.get("id")
        }
        if discovery is not None:
            # Only hooks that survived discovery's confinement review may be
            # granted.  A rejected (escaping) group is listed by the store from
            # disk but must never receive trust through this gate.
            reviewed = set(discovery.hook_ids)
            if hook_ids is None:
                requested = sorted(reviewed)
            else:
                requested = list(hook_ids)
                rejected = [item for item in requested if item not in reviewed]
                if rejected:
                    raise HookTrustError(
                        "hook was not accepted by discovery (rejected or absent): "
                        + ", ".join(rejected)
                    )
        elif hook_ids is not None:
            # Explicit ids are allowed without a discovery object, but never an
            # implicit "trust everything the config declares".
            requested = list(hook_ids)
        else:
            raise HookTrustError(
                "grant requires a hook discovery or explicit hook ids"
            )
        missing = [hook_id for hook_id in requested if hook_id not in available]
        if missing:
            raise HookTrustError(
                "hook is not part of the workspace's current configuration: "
                + ", ".join(missing)
            )
        with self._lock:
            data = self._read()
            previous = data["workspaces"].get(key)
            if isinstance(previous, Mapping) and previous.get("config_digest") != digest:
                for stale_id in previous.get("hook_ids") or []:
                    self._set_hook_trust(root, str(stale_id), False)
            granted: list[str] = []
            for hook_id in sorted(requested):
                self._set_hook_trust(root, hook_id, True)
                granted.append(hook_id)
            data["workspaces"][key] = {
                "workspace": str(root),
                "workspace_key": key,
                "config_digest": digest,
                "hook_ids": granted,
                "granted_at": _now(),
            }
            self._write(data)
        log.info(
            "hooks.workspace_granted", workspace=str(root), hooks=len(granted),
        )
        return {
            "workspace": str(root), "workspace_key": key,
            "config_digest": digest, "hook_ids": granted,
        }

    def record_reviewed_hooks(self, discovery: HookDiscovery) -> None:
        """Pin the config digest to hooks already explicitly reviewed in HookStore."""
        root = discovery.workspace
        key = workspace_key(root)
        with self._lock:
            if discovery.config_digest != self.current_digest(root):
                raise HookTrustError("hook configuration changed during workspace review")
            approved = sorted(
                hook.hook_id for hook in discovery.hooks
                if self._store.trust_status(hook.trust_record())["trusted"]
            )
            data = self._read()
            data["workspaces"][key] = {
                "workspace": str(root),
                "workspace_key": key,
                "config_digest": discovery.config_digest,
                "hook_ids": approved,
                "granted_at": _now(),
            }
            self._write(data)

    def revoke(self, workspace: str | Path) -> dict[str, Any]:
        """Remove the workspace grant and mark its hooks untrusted immediately."""
        root = canonical_workspace(workspace)
        key = workspace_key(root)
        with self._lock:
            data = self._read()
            previous = data["workspaces"].pop(key, None)
            revoked: list[str] = []
            if isinstance(previous, Mapping):
                ids = [str(item) for item in previous.get("hook_ids") or []]
            else:
                ids = [
                    str(item.get("id"))
                    for item in self._store.list_all(str(root))
                    if isinstance(item, Mapping) and item.get("id")
                    and str(item.get("source") or "").startswith(("claude:", "codex:"))
                ]
            for hook_id in ids:
                if self._set_hook_trust(root, hook_id, False):
                    revoked.append(hook_id)
            self._write(data)
        log.info("hooks.workspace_revoked", workspace=str(root), hooks=len(revoked))
        return {
            "workspace": str(root), "workspace_key": key,
            "revoked_hook_ids": sorted(revoked), "was_bound": previous is not None,
        }

    def _set_hook_trust(self, workspace: Path, hook_id: str, trusted: bool) -> bool:
        """Delegate one per-hook decision to HookStore; report whether it landed."""
        hook = next(
            (
                item for item in self._store.list_all(str(workspace))
                if isinstance(item, Mapping) and item.get("id") == hook_id
            ),
            None,
        )
        if hook is None:
            # The config no longer declares this id: there is nothing left to
            # trust, which is a safe outcome for revocation.
            return False
        status = self._store.trust_status(hook)
        fingerprint = status.get("trust_fingerprint")
        if not isinstance(fingerprint, str):
            return False
        try:
            self._store.set_hook_trust(
                hook_id, trusted, fingerprint=fingerprint, cwd=str(workspace),
            )
        except (KeyError, ValueError) as exc:
            log.warning(
                "hooks.workspace_trust_write_failed", hook_id=hook_id,
                trusted=trusted, error=str(exc),
            )
            return False
        return True

    # -- gate -------------------------------------------------------------

    def check(
        self,
        workspace: str | Path,
        hook: Mapping[str, Any],
        *,
        digest: str | None = None,
    ) -> TrustDecision:
        """Whether *hook* may run in *workspace* right now.  Fails closed."""
        root = canonical_workspace(workspace)
        key = workspace_key(root)
        current = digest or self.current_digest(root)
        hook_id = str(hook.get("id") or "")
        entry = self.binding(root)
        if entry is None:
            return TrustDecision(
                False, str(root), key, "untrusted",
                "workspace has no hook trust grant (default deny)",
                hook_id=hook_id, config_digest=current,
            )
        if entry.get("config_digest") != current:
            return TrustDecision(
                False, str(root), key, "changed",
                "hook configuration changed since the grant; review again",
                hook_id=hook_id, config_digest=current,
            )
        if hook_id not in (entry.get("hook_ids") or []):
            return TrustDecision(
                False, str(root), key, "hook_unreviewed",
                "hook is not covered by the workspace grant",
                hook_id=hook_id, config_digest=current,
            )
        status = self._store.trust_status(
            {**dict(hook), "source": hook.get("source") or "claude"},
        )
        fingerprint = status.get("trust_fingerprint")
        if status.get("trusted") is not True:
            return TrustDecision(
                False, str(root), key, str(status.get("trust_state") or "untrusted"),
                "per-hook trust review is not approved",
                hook_id=hook_id, config_digest=current,
                fingerprint=fingerprint if isinstance(fingerprint, str) else None,
            )
        return TrustDecision(
            True, str(root), key, "approved", "",
            hook_id=hook_id, config_digest=current,
            fingerprint=fingerprint if isinstance(fingerprint, str) else None,
        )

    def require(self, discovery: HookDiscovery) -> dict[str, Any]:
        """Raise unless the workspace grant covers every discovered hook.

        Called before any hook process starts.  A partial grant is refused
        wholesale: executing the approved subset while silently skipping an
        unapproved hook would make behaviour depend on which hook ran first.
        The config digest is recomputed here: a caller holding a discovery
        object from before a config edit must not be able to run the edited
        hooks, so a stale discovery is refused rather than trusted.
        """
        root = discovery.workspace
        entry = self.binding(root)
        if entry is None:
            raise WorkspaceNotTrustedError(
                f"hooks in {root} are not authorized; approve the workspace first"
            )
        current = self.current_digest(root)
        if entry.get("config_digest") != current:
            raise WorkspaceNotTrustedError(
                f"hook configuration in {root} changed since approval; review again"
            )
        if discovery.config_digest != current:
            raise WorkspaceNotTrustedError(
                f"hook discovery for {root} is stale; rediscover before running"
            )
        untrusted = []
        for hook in discovery.hooks:
            decision = self.check(root, hook.trust_record(), digest=current)
            if not decision.allowed:
                untrusted.append(f"{hook.hook_id}({decision.state})")
        if untrusted:
            raise WorkspaceNotTrustedError(
                "hooks are not approved for this workspace: " + ", ".join(sorted(untrusted))
            )
        return dict(entry)

    def status(
        self,
        workspace: str | Path,
        *,
        discovery: HookDiscovery | None = None,
    ) -> dict[str, Any]:
        """A JSON-friendly report of the workspace binding and per-hook state."""
        root = canonical_workspace(workspace)
        current = self.current_digest(root)
        entry = self.binding(root)
        hooks: list[dict[str, Any]] = []
        if discovery is not None:
            for hook in discovery.hooks:
                hooks.append({
                    "id": hook.hook_id, "event": hook.event, "source": hook.source,
                    **self.check(root, hook.trust_record()).to_dict(),
                })
        return {
            "workspace": str(root),
            "workspace_key": workspace_key(root),
            "config_digest": current,
            "bound": entry is not None,
            "stale": bool(entry is not None and entry.get("config_digest") != current),
            "binding": entry,
            "hooks": hooks,
        }


def _same_root(left: str | Path, right: str | Path) -> bool:
    try:
        return Path(left).resolve() == Path(right).resolve()
    except OSError:
        return False
