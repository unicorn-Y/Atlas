"""Remote workspace scope: workspace identity plus ``remoteSessionId``/generation.

ZCode's task address carries three values together: the readable workspace
identity, the remote session that owns the host attachment, and a monotonically
increasing generation that changes when that host reconnects. Atlas already
normalizes ``ssh://`` / ``wsl://`` / ``docker://`` workspaces in
:mod:`atlas.workspace_identity`; this module composes that canonical identity
with the remote-session pair without changing the existing record schema.
"""
from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from atlas import workspace_identity as _identity

REMOTE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
MAX_GENERATION = 2**31 - 1
_HOST_SCHEMES = frozenset({"ssh", "wsl", "docker", "server"})


class WorkspaceScopeError(ValueError):
    """The workspace or remote-session pair is not addressable."""


class WorkspaceScopeConflict(WorkspaceScopeError):
    """A stored address and a requested address name different hosts/generations."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _clean_session_id(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if not REMOTE_SESSION_ID_RE.fullmatch(text):
        raise WorkspaceScopeError("remoteSessionId 格式无效")
    return text


def _clean_generation(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        raise WorkspaceScopeError("generation 必须是非负整数")
    try:
        generation = int(value)
    except (TypeError, ValueError) as exc:
        raise WorkspaceScopeError("generation 必须是非负整数") from exc
    if generation < 0 or generation > MAX_GENERATION:
        raise WorkspaceScopeError("generation 超出允许范围")
    return generation


def _host_parts(workspace: str) -> tuple[str, str | None]:
    """Return ``(host_type, host_id)`` without any network access."""

    # ``urlsplit('C:/work')`` reports ``c`` as a one-letter scheme; a drive
    # letter (and a UNC path) is a local workspace, never a remote protocol.
    if re.match(r"^[A-Za-z]:[\\/]", workspace) or workspace.startswith("\\\\"):
        return "local", None
    parsed = urlsplit(workspace)
    scheme = parsed.scheme.casefold()
    if not scheme:
        return "local", None
    if scheme not in _HOST_SCHEMES:
        raise WorkspaceScopeError(f"不支持的工作区协议：{scheme}")
    if scheme == "ssh":
        from atlas.ssh import ssh_workspaces

        host, _path = ssh_workspaces.parse_workspace(workspace)
        return "ssh", host
    authority = parsed.netloc
    if not authority or "@" in authority or ":" in authority:
        raise WorkspaceScopeError("远端主机标识格式无效")
    return scheme, authority.casefold()


@dataclass(frozen=True, slots=True)
class RemoteWorkspaceScope:
    """One routable workspace target: identity + owner session + generation."""

    workspace: str
    workspace_identity: str
    workspace_key: str
    host_type: str
    host_id: str | None
    remote_session_id: str | None
    generation: int

    @property
    def scope_key(self) -> str:
        """Stable key for per-window caches and attachment leases."""

        material = json.dumps(
            {
                "workspaceKey": self.workspace_key,
                "remoteSessionId": self.remote_session_id,
                "generation": self.generation,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        return {
            "workspace": self.workspace,
            "workspaceIdentity": self.workspace_identity,
            "workspaceKey": {
                "host_type": self.host_type,
                "host_id": self.host_id,
            },
            "remoteSessionId": self.remote_session_id,
            "generation": self.generation,
            "scopeKey": self.scope_key,
        }


def _normalize_server_workspace(raw: str) -> str:
    parsed = urlsplit(raw)
    path = parsed.path or ""
    if path:
        path = posixpath.normpath(path)
        if path == ".":
            path = ""
    return urlunsplit(("server", parsed.netloc.casefold(), path, parsed.query, ""))


def workspace_scope(
    workspace: str | None,
    *,
    remote_session_id: str | None = None,
    generation: Any = 0,
) -> RemoteWorkspaceScope:
    """Build one address; raises :class:`WorkspaceScopeError` when invalid."""

    raw = str(workspace or "").strip()
    if not raw:
        raise WorkspaceScopeError("工作区不能为空")
    host_type, host_id = _host_parts(raw)
    if host_type == "server":
        # ``atlas.workspace_identity`` predates the server scheme; normalize it
        # here so a server workspace still gets a stable key without changing
        # the shared record schema.
        normalized = _normalize_server_workspace(raw)
        identity_value = normalized[: _identity.IDENTITY_LIMIT]
        key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    else:
        normalized = _identity.normalize_workspace(raw)
        identity_value = _identity.workspace_identity(raw)
        key = _identity.workspace_key(raw)
    if not normalized:
        raise WorkspaceScopeError("工作区不能为空")
    session_id = _clean_session_id(remote_session_id)
    generation_value = _clean_generation(generation)
    if session_id is None and generation_value:
        raise WorkspaceScopeError("generation 必须与 remoteSessionId 同时提供")
    if session_id is not None and host_type == "local":
        raise WorkspaceScopeError("本地工作区不能绑定 remoteSessionId")
    return RemoteWorkspaceScope(
        workspace=raw,
        workspace_identity=identity_value,
        workspace_key=key,
        host_type=host_type,
        host_id=host_id,
        remote_session_id=session_id,
        generation=generation_value,
    )


def scope_from_mapping(value: Any) -> RemoteWorkspaceScope:
    """Read a scope back from a JSON payload."""

    if not isinstance(value, dict):
        raise WorkspaceScopeError("workspace scope must be an object")
    return workspace_scope(
        str(value.get("workspace") or value.get("workspacePath") or ""),
        remote_session_id=value.get("remoteSessionId") or value.get("remote_session_id"),
        generation=value.get("generation", 0),
    )


def scope_fields(scope: RemoteWorkspaceScope) -> dict[str, Any]:
    """Snake-case record projection for SQLite/TOML rows.

    The camel-case keys stay on API payloads (:meth:`RemoteWorkspaceScope.as_dict`);
    these names match the columns every Atlas record already uses, so one
    workspace scope survives a task-index row, an automation record and a run
    without adapters translating each field.
    """

    return {
        "workspace": scope.workspace,
        "workspace_key": scope.workspace_key,
        "workspace_identity": scope.workspace_identity,
        "host_type": scope.host_type,
        "host_id": scope.host_id,
        "remote_session_id": scope.remote_session_id,
        "generation": scope.generation,
        "scope_key": scope.scope_key,
    }


def detect_scope_conflict(
    candidate: RemoteWorkspaceScope,
    *,
    stored_workspace_key: str | None = None,
    stored_remote_session_id: str | None = None,
    stored_generation: Any = 0,
    stored_scope_key: str | None = None,
) -> dict[str, Any]:
    """Compare a requested address with the address a record already holds.

    Returns ``{state, reason, rebind}``:

    * ``state="fresh"`` — the record had no remote address;
    * ``state="same"`` — identical address (the common reconnect/no-op);
    * ``state="rebind"`` — a newer generation on a different remote session;
      the host reconnected and the record should adopt the new address;
    * ``state="conflict"`` — the same generation names another host, or the
      generation moved backwards. Callers must refuse instead of silently
      routing work to a stale/other host.

    A local workspace (no session, no generation) never conflicts.
    """

    stored_key = str(stored_workspace_key or "").strip()
    stored_session = str(stored_remote_session_id or "").strip() or None
    try:
        stored_gen = max(0, int(stored_generation or 0))
    except (TypeError, ValueError):
        stored_gen = 0
    if not stored_session and not stored_gen:
        return {"state": "fresh", "reason": None, "rebind": False}
    if candidate.host_type == "local":
        return {"state": "conflict", "reason": "workspace-mismatch", "rebind": False}
    if stored_key and candidate.workspace_key and stored_key != candidate.workspace_key:
        return {"state": "conflict", "reason": "workspace-mismatch", "rebind": False}
    if candidate.remote_session_id is None:
        # The caller should inherit the stored pair before asking; a missing
        # pair on a remote workspace cannot be compared safely.
        return {"state": "conflict", "reason": "session-missing", "rebind": False}
    if stored_gen and candidate.generation < stored_gen:
        return {"state": "conflict", "reason": "generation-regression", "rebind": False}
    if stored_scope_key and stored_session == candidate.remote_session_id:
        if candidate.generation == stored_gen and str(stored_scope_key) != candidate.scope_key:
            return {"state": "conflict", "reason": "scope-mismatch", "rebind": False}
    if stored_session == candidate.remote_session_id:
        return {
            "state": "same" if candidate.generation == stored_gen else "rebind",
            "reason": None,
            "rebind": candidate.generation != stored_gen,
        }
    if candidate.generation > stored_gen:
        return {"state": "rebind", "reason": None, "rebind": True}
    return {"state": "conflict", "reason": "session-conflict", "rebind": False}


def require_compatible_scope(
    candidate: RemoteWorkspaceScope,
    *,
    stored_workspace_key: str | None = None,
    stored_remote_session_id: str | None = None,
    stored_generation: Any = 0,
    stored_scope_key: str | None = None,
) -> dict[str, Any]:
    """Like :func:`detect_scope_conflict` but raises on a conflict."""

    result = detect_scope_conflict(
        candidate,
        stored_workspace_key=stored_workspace_key,
        stored_remote_session_id=stored_remote_session_id,
        stored_generation=stored_generation,
        stored_scope_key=stored_scope_key,
    )
    if result["state"] == "conflict":
        raise WorkspaceScopeConflict(
            f"远端工作区地址冲突（{result['reason']}）",
            reason=str(result["reason"]),
        )
    return result


__all__ = [
    "MAX_GENERATION",
    "REMOTE_SESSION_ID_RE",
    "RemoteWorkspaceScope",
    "WorkspaceScopeConflict",
    "WorkspaceScopeError",
    "detect_scope_conflict",
    "require_compatible_scope",
    "scope_fields",
    "scope_from_mapping",
    "workspace_scope",
]
