"""Remote Source Server directory: registered roots, directory and asset probes.

ZCode's Source Server product surface is wider than Atlas' direct SSH model:
a directory of registered source servers, a probe/health result per server,
directory listing and an asset catalogue that a remote consumer can browse.
Atlas does not download or deploy a server runtime here; this module implements
the bounded, access-controlled part the product needs today:

* an owner-registered root (local absolute directory or ``ssh://alias/path``);
* probe state (exists/readable, entry count, error) without inventing a daemon;
* directory listing whose relative path is guarded against traversal and
  symlink escape;
* a bounded asset catalogue (kind/size) for the registered root.

Nothing here opens a network connection during registration or listing of a
local root; an ``ssh://`` listing uses the existing ``SSHWorkspaceManager``.
"""
from __future__ import annotations

import os
import posixpath
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from atlas.workspace_identity import workspace_identity, workspace_key

MAX_SERVERS = 32
MAX_ENTRIES = 500
MAX_ASSETS = 500
MAX_DEPTH = 4
KINDS = frozenset({"local", "ssh"})
ASSET_KINDS = frozenset({"image", "video", "audio", "document", "archive", "code", "other"})

_ASSET_SUFFIXES: dict[str, frozenset[str]] = {
    "image": frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif"}),
    "video": frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}),
    "audio": frozenset({".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".opus"}),
    "document": frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".md", ".txt", ".csv", ".json"}),
    "archive": frozenset({".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".bz2", ".xz"}),
    "code": frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".c", ".cc", ".h", ".hpp", ".css", ".html", ".sh", ".ps1"}),
}
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".cache", ".pytest_cache", ".ruff_cache",
})
_SERVER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SourceServerError(ValueError):
    """The source server registration or path is invalid."""


@dataclass(slots=True)
class SourceServer:
    server_id: str
    label: str
    root: str
    kind: str
    workspace_key: str
    workspace_identity: str
    created_at: float
    last_probe: float | None = None
    status: str = "configured"
    probe_error: str | None = None
    entry_count: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        return {
            "serverId": self.server_id,
            "label": self.label,
            "root": self.root,
            "kind": self.kind,
            "workspaceKey": self.workspace_key,
            "workspaceIdentity": self.workspace_identity,
            "status": self.status,
            "lastProbe": self.last_probe,
            "probeError": self.probe_error,
            "entryCount": self.entry_count,
            "createdAt": self.created_at,
            "metadata": dict(self.metadata),
        }


def _clean_root(value: Any) -> tuple[str, str]:
    raw = str(value or "").strip()
    if not raw or len(raw) > 4096:
        raise SourceServerError("根目录不能为空")
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise SourceServerError("根目录包含无效字符")
    if raw.casefold().startswith("ssh://"):
        try:
            from atlas.ssh import ssh_workspaces

            host, path = ssh_workspaces.parse_workspace(raw)
        except (ValueError, TypeError) as exc:
            raise SourceServerError(str(exc)) from exc
        return f"ssh://{host}{path}", "ssh"
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise SourceServerError("本机根目录必须是绝对路径")
    return str(path), "local"


def _relative_parts(value: Any) -> tuple[str, ...]:
    """Normalize a client-supplied relative path; reject every escape form."""

    text = str(value or "").strip().replace("\\", "/")
    if not text or text == ".":
        return ()
    if "\x00" in text or "\n" in text or "\r" in text:
        raise SourceServerError("路径包含无效字符")
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        raise SourceServerError("路径必须是相对路径")
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise SourceServerError("路径不能离开根目录")
        parts.append(part)
    if len(parts) > 64:
        raise SourceServerError("路径层级过多")
    return tuple(parts)


def _asset_kind(name: str) -> str:
    suffix = PurePosixPath(name).suffix.casefold()
    for kind, suffixes in _ASSET_SUFFIXES.items():
        if suffix in suffixes:
            return kind
    return "other"


class SourceServerRegistry:
    """Thread-safe directory of registered source roots."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._servers: dict[str, SourceServer] = {}

    def register(
        self,
        label: str,
        root: str,
        *,
        server_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        probe: bool = True,
    ) -> dict[str, Any]:
        normalized_root, kind = _clean_root(root)
        name = str(label or "").strip()
        if not name:
            name = Path(normalized_root.replace("\\", "/")).name or normalized_root
        if len(name) > 200:
            raise SourceServerError("名称不能超过 200 个字符")
        identifier = str(server_id or "").strip() or f"src_{secrets.token_hex(8)}"
        if not _SERVER_ID_RE.fullmatch(identifier):
            raise SourceServerError("server_id 格式无效")
        now = self.clock()
        server = SourceServer(
            server_id=identifier,
            label=name,
            root=normalized_root,
            kind=kind,
            workspace_key=workspace_key(normalized_root),
            workspace_identity=workspace_identity(normalized_root),
            created_at=now,
            metadata=dict(metadata or {}),
        )
        with self._lock:
            if len(self._servers) >= MAX_SERVERS and identifier not in self._servers:
                raise SourceServerError(f"Source Server 数量已达上限 {MAX_SERVERS}")
            self._servers[identifier] = server
        if probe:
            self.probe(identifier)
        return server.public()

    def get(self, server_id: str) -> SourceServer | None:
        with self._lock:
            return self._servers.get(str(server_id))

    def list(self) -> list[dict[str, Any]]:
        with self._lock:
            servers = sorted(
                self._servers.values(), key=lambda item: (item.created_at, item.server_id),
            )
        return [server.public() for server in servers]

    def remove(self, server_id: str) -> bool:
        with self._lock:
            return self._servers.pop(str(server_id), None) is not None

    def probe(self, server_id: str) -> dict[str, Any]:
        server = self.get(server_id)
        if server is None:
            raise SourceServerError("Source Server 不存在")
        now = self.clock()
        if server.kind == "local":
            root = Path(server.root).expanduser()
            try:
                resolved = root.resolve()
                if not resolved.is_dir():
                    raise SourceServerError("根目录不存在或不是目录")
                if not os.access(resolved, os.R_OK | os.X_OK):
                    raise SourceServerError("根目录不可读")
                entries = list(os.scandir(resolved))
                status, error, count = "ready", None, len(entries)
            except (OSError, SourceServerError) as exc:
                status, error, count = "error", str(exc)[:300], 0
        else:
            try:
                from atlas.ssh import ssh_workspaces

                ssh_workspaces.parse_workspace(server.root)
                status, error, count = "configured", None, 0
            except (ValueError, TypeError) as exc:
                status, error, count = "error", str(exc)[:300], 0
        with self._lock:
            server.status = status
            server.probe_error = error
            server.last_probe = now
            server.entry_count = count
            return server.public()

    # -- listing --------------------------------------------------------
    def list_entries(
        self, server_id: str, relative: str = "", *, limit: int = MAX_ENTRIES,
    ) -> dict[str, Any]:
        server = self.get(server_id)
        if server is None:
            raise SourceServerError("Source Server 不存在")
        parts = _relative_parts(relative)
        size = max(1, min(int(limit or MAX_ENTRIES), MAX_ENTRIES))
        if server.kind == "ssh":
            raise SourceServerError("SSH Source Server 请使用异步目录接口")
        return self._list_local(server, parts, size)

    async def list_entries_async(
        self, server_id: str, relative: str = "", *, limit: int = MAX_ENTRIES,
    ) -> dict[str, Any]:
        server = self.get(server_id)
        if server is None:
            raise SourceServerError("Source Server 不存在")
        parts = _relative_parts(relative)
        size = max(1, min(int(limit or MAX_ENTRIES), MAX_ENTRIES))
        if server.kind == "local":
            import asyncio

            return await asyncio.to_thread(self._list_local, server, parts, size)
        return await self._list_ssh(server, parts, size)

    def _list_local(
        self, server: SourceServer, parts: tuple[str, ...], size: int,
    ) -> dict[str, Any]:
        root = Path(server.root).expanduser().resolve()
        target = (root.joinpath(*parts)).resolve() if parts else root
        if target != root and root not in target.parents:
            raise SourceServerError("路径不能离开根目录")
        if not target.is_dir():
            raise SourceServerError("目录不存在")
        rows: list[dict[str, Any]] = []
        with os.scandir(target) as entries:
            for entry in entries:
                if len(rows) >= size:
                    break
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    stat = entry.stat(follow_symlinks=False) if not is_dir else None
                except OSError:
                    continue
                rows.append({
                    "name": entry.name,
                    "type": "dir" if is_dir else "file",
                    "size": int(stat.st_size) if stat is not None else None,
                    "relativePath": "/".join((*parts, entry.name)),
                })
        rows.sort(key=lambda item: (item["type"] != "dir", item["name"].casefold()))
        return {
            "serverId": server.server_id,
            "root": server.root,
            "path": "/".join(parts),
            "entries": rows,
            "truncated": len(rows) >= size,
        }

    async def _list_ssh(
        self, server: SourceServer, parts: tuple[str, ...], limit: int,
    ) -> dict[str, Any]:
        from atlas.ssh import ssh_workspaces

        host, base = ssh_workspaces.parse_workspace(server.root)
        joined = posixpath.normpath(posixpath.join(base, *parts)) if parts else base
        if base != "/" and joined != base and not joined.startswith(base.rstrip("/") + "/"):
            raise SourceServerError("路径不能离开根目录")
        rows = await ssh_workspaces.list_dir(host, joined)
        return {
            "serverId": server.server_id,
            "root": server.root,
            "path": "/".join(parts),
            "entries": [
                {
                    "name": str(item.get("name") or ""),
                    "type": str(item.get("type") or "file"),
                    "size": item.get("size"),
                    "relativePath": "/".join((*parts, str(item.get("name") or ""))),
                }
                for item in rows[:limit]
            ],
            "truncated": len(rows) > limit,
        }

    # -- assets ---------------------------------------------------------
    def list_assets(
        self,
        server_id: str,
        *,
        kinds: Iterable[str] | None = None,
        limit: int = MAX_ASSETS,
    ) -> dict[str, Any]:
        server = self.get(server_id)
        if server is None:
            raise SourceServerError("Source Server 不存在")
        wanted = {
            str(kind).strip().casefold() for kind in (kinds or ()) if str(kind).strip()
        }
        if wanted and not wanted <= ASSET_KINDS:
            raise SourceServerError("资产类型无效")
        size = max(1, min(int(limit or MAX_ASSETS), MAX_ASSETS))
        if server.kind == "ssh":
            raise SourceServerError("SSH Source Server 资产目录需在连接后按目录浏览")
        root = Path(server.root).expanduser().resolve()
        assets: list[dict[str, Any]] = []
        total_bytes = 0
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            depth = len(current_path.relative_to(root).parts)
            if depth >= MAX_DEPTH:
                dirnames[:] = []
            dirnames[:] = sorted(
                name for name in dirnames
                if name not in _SKIP_DIRS and not name.startswith(".")
            )
            for filename in sorted(filenames):
                if len(assets) >= size:
                    break
                candidate = current_path / filename
                try:
                    if candidate.is_symlink():
                        continue
                    stat = candidate.stat()
                except OSError:
                    continue
                kind = _asset_kind(filename)
                if wanted and kind not in wanted:
                    continue
                total_bytes += int(stat.st_size)
                assets.append({
                    "name": filename,
                    "relativePath": candidate.relative_to(root).as_posix(),
                    "kind": kind,
                    "size": int(stat.st_size),
                })
            if len(assets) >= size:
                break
        return {
            "serverId": server.server_id,
            "root": server.root,
            "assets": assets,
            "totalBytes": total_bytes,
            "truncated": len(assets) >= size,
            "kinds": sorted({item["kind"] for item in assets}),
        }

    # -- access control -------------------------------------------------
    @staticmethod
    def accessible_to(
        server: SourceServer,
        *,
        principal_kind: str,
        attachment_workspace_keys: Iterable[str] = (),
    ) -> bool:
        """Owner sees every server; a limited remote needs a matching lease."""

        if principal_kind == "owner":
            return True
        keys = {str(key) for key in attachment_workspace_keys if str(key)}
        return bool(server.workspace_key and server.workspace_key in keys)

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "servers": len(self._servers),
                "ids": sorted(self._servers),
            }

    def clear(self) -> None:
        with self._lock:
            self._servers.clear()


registry = SourceServerRegistry()


def reset_for_tests(**kwargs: Any) -> SourceServerRegistry:
    global registry
    registry = SourceServerRegistry(**kwargs)
    return registry


def register_source_server(label: str, root: str, **kwargs: Any) -> dict[str, Any]:
    return registry.register(label, root, **kwargs)


__all__ = [
    "ASSET_KINDS",
    "MAX_ASSETS",
    "MAX_ENTRIES",
    "MAX_SERVERS",
    "SourceServer",
    "SourceServerError",
    "SourceServerRegistry",
    "register_source_server",
    "registry",
    "reset_for_tests",
]