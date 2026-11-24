"""Resolve transfer endpoints only inside an already-authorized workspace.

The caller constructs SSH authorities from the SSH manager's resolved
``SSHAuthority.id``. This module does not accept SSH aliases as authority
proof and does not perform file I/O; transport adapters remain responsible for
the actual read/write operation.
"""
from __future__ import annotations

import hashlib
import os
import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class WorkspaceAuthority:
    """Canonical root paired with the identity that authorized it."""

    transport: Literal["local", "ssh"]
    authority_id: str
    root: str

    @classmethod
    def local(cls, root: str | os.PathLike[str]) -> "WorkspaceAuthority":
        canonical = Path(root).expanduser().resolve(strict=True)
        if not canonical.is_dir():
            raise NotADirectoryError(f"Workspace root is not a directory: {canonical}")
        authority_id = "local:" + hashlib.sha256(os.fsencode(canonical)).hexdigest()
        return cls("local", authority_id, str(canonical))

    @classmethod
    def ssh(cls, root: str, *, authority_id: str) -> "WorkspaceAuthority":
        """Bind a remote root to an ID obtained from resolved SSH config."""
        if not authority_id or not isinstance(authority_id, str):
            raise ValueError("An authenticated SSH authority id is required")
        if not root.startswith("/") or "\x00" in root:
            raise ValueError("SSH workspace root must be an absolute remote path")
        canonical = posixpath.normpath(root)
        if canonical == "/":
            raise PermissionError("SSH workspace root cannot be the remote filesystem root")
        return cls("ssh", authority_id, canonical)


@dataclass(frozen=True)
class ResolvedWorkspaceTarget:
    transport: Literal["local", "ssh"]
    authority_id: str
    root: str
    path: str


def resolve_target(
    authority: WorkspaceAuthority,
    candidate: str | os.PathLike[str],
    *,
    expected_authority_id: str,
) -> ResolvedWorkspaceTarget:
    """Resolve one relative/absolute path under an authorized root.

    ``expected_authority_id`` must come from the request's trusted workspace
    context. Rechecking it here prevents a stale path from silently following
    a reconfigured SSH alias or a changed local workspace binding.
    """
    if not expected_authority_id or expected_authority_id != authority.authority_id:
        raise PermissionError("Workspace authority changed before transfer")
    raw = os.fspath(candidate)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ValueError("Workspace transfer path must be a non-empty text path")
    if raw.startswith("ssh://"):
        raise PermissionError("A target URI cannot replace the authorized workspace authority")

    if authority.transport == "local":
        root = Path(authority.root).resolve(strict=True)
        proposed = Path(raw).expanduser()
        if not proposed.is_absolute():
            proposed = root / proposed
        target = proposed.resolve(strict=False)
        if not target.is_relative_to(root):
            raise PermissionError("Transfer target is outside the authorized workspace")
        return ResolvedWorkspaceTarget("local", authority.authority_id, str(root), str(target))

    root = posixpath.normpath(authority.root)
    proposed = raw.replace("\\", "/")
    unresolved = proposed if proposed.startswith("/") else posixpath.join(root, proposed)
    target = posixpath.normpath(unresolved)
    if target != root and not target.startswith(root.rstrip("/") + "/"):
        raise PermissionError("Transfer target is outside the authorized SSH workspace")
    return ResolvedWorkspaceTarget("ssh", authority.authority_id, root, target)


def assert_same_authority(
    source: ResolvedWorkspaceTarget,
    destination: ResolvedWorkspaceTarget,
) -> None:
    """Reject a transfer whose endpoints are resolved by different authorities."""
    if (source.transport, source.authority_id) != (destination.transport, destination.authority_id):
        raise PermissionError("Workspace transfer endpoints belong to different authorities")
