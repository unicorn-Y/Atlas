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
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

TransferConflict = Literal["error", "overwrite", "skip"]


@dataclass(frozen=True)
class WorkspaceAuthority:
    """Canonical root paired with the identity that authorized it."""

    transport: Literal["local", "ssh"]
    authority_id: str
    root: str

    @classmethod
    def local(cls, root: str | os.PathLike[str]) -> WorkspaceAuthority:
        canonical = Path(root).expanduser().resolve(strict=True)
        if not canonical.is_dir():
            raise NotADirectoryError(f"Workspace root is not a directory: {canonical}")
        authority_id = "local:" + hashlib.sha256(os.fsencode(canonical)).hexdigest()
        return cls("local", authority_id, str(canonical))

    @classmethod
    def ssh(cls, root: str, *, authority_id: str) -> WorkspaceAuthority:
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


@dataclass(frozen=True)
class TransferPlan:
    """A source/destination pair plus the resolved conflict decision."""

    source: ResolvedWorkspaceTarget
    destination: ResolvedWorkspaceTarget
    overwrite: bool
    skip: bool


def _normalize_ssh_candidate(root: str, raw: str) -> str:
    """Bring model spellings into the remote POSIX namespace, then fence them.

    Windows hosts spell remote paths as ``D:\\Atlas\\x`` or ``D:/Atlas`` while
    Atlas keeps them POSIX-style as ``/D:/Atlas``.  The same spelling on a POSIX
    root becomes ``/D:/Atlas`` and is rejected by the containment check.
    """
    value = raw.replace("\\", "/")
    if value.startswith("~"):
        # The remote home directory is not resolvable without remote I/O; a
        # literal "~" directory under the workspace would be a silent mismatch.
        raise ValueError("SSH transfer paths cannot use '~'; spell the remote path explicitly")
    drive = re.match(r"^([A-Za-z]):(/|$)", value)
    if drive:
        value = "/" + drive.group(1).upper() + ":/" + value[drive.end():]
    unresolved = value if value.startswith("/") else posixpath.join(root, value)
    normalized = posixpath.normpath(unresolved)
    if normalized != root and not normalized.startswith(root.rstrip("/") + "/"):
        raise PermissionError("Transfer target is outside the authorized SSH workspace")
    return normalized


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
        # ``resolve`` follows every existing symlink; an in-workspace link to
        # an outside file or directory therefore fails the containment check.
        target = proposed.resolve(strict=False)
        if not target.is_relative_to(root):
            raise PermissionError("Transfer target is outside the authorized workspace")
        return ResolvedWorkspaceTarget("local", authority.authority_id, str(root), str(target))

    return ResolvedWorkspaceTarget(
        "ssh", authority.authority_id, authority.root,
        _normalize_ssh_candidate(authority.root, raw),
    )


def assert_same_authority(
    source: ResolvedWorkspaceTarget,
    destination: ResolvedWorkspaceTarget,
) -> None:
    """Reject a transfer whose endpoints are resolved by different authorities."""
    if (source.transport, source.authority_id) != (destination.transport, destination.authority_id):
        raise PermissionError("Workspace transfer endpoints belong to different authorities")


def plan_transfer(
    source: ResolvedWorkspaceTarget,
    destination: ResolvedWorkspaceTarget,
    *,
    conflict: TransferConflict = "error",
    destination_exists: bool = False,
) -> TransferPlan:
    """Apply the upload/download conflict policy to one resolved pair.

    The caller supplies ``destination_exists`` because this module performs no
    I/O.  The default fails closed instead of silently overwriting; a caller
    which already verified the existing destination may opt into
    ``overwrite``/``skip`` explicitly.
    """
    if conflict not in {"error", "overwrite", "skip"}:
        raise ValueError("conflict must be 'error', 'overwrite' or 'skip'")
    assert_same_authority(source, destination)
    if source.path == destination.path:
        raise PermissionError("Transfer source and destination are the same path")
    if destination_exists and conflict == "error":
        raise FileExistsError(f"Transfer destination already exists: {destination.path}")
    return TransferPlan(
        source=source,
        destination=destination,
        overwrite=bool(destination_exists and conflict == "overwrite"),
        skip=bool(destination_exists and conflict == "skip"),
    )
