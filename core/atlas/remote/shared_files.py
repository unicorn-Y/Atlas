"""File browsing/selection on a shared host attachment lease.

A shared attachment mounts one workspace (local or ``ssh://``) for a remote
consumer. This module is the read-only catalogue in front of the existing
chunked :mod:`atlas.remote.prompt_attachments` transfer store:

* ``list_lease_files`` renders one directory under the lease workspace;
* ``describe_lease_file`` validates one relative file and reports size/MIME;
* ``read_lease_file`` returns the bytes for a ``pull`` transfer created by the
  route (local file or SFTP read), so the same binary loop serves both hosts.

Every path is relative and resolved under the lease root; absolute paths,
``..`` segments and symlink escapes are rejected here, not in the router.
"""
from __future__ import annotations

import mimetypes
import os
import posixpath
import stat
from pathlib import Path, PurePosixPath
from typing import Any

from atlas.remote.prompt_attachments import (
    PromptAttachmentError,
    _local_workspace_root,
    _resolve_workspace_path,
)

MAX_LIST_ENTRIES = 500
MAX_PULL_BYTES = 32 * 1024 * 1024


class SharedFileError(ValueError):
    """The requested file is not addressable inside the lease workspace."""


def _parts(value: Any) -> tuple[str, ...]:
    text = str(value or "").strip().replace("\\", "/")
    if not text or text == ".":
        return ()
    if "\x00" in text or "\n" in text or "\r" in text:
        raise SharedFileError("路径包含无效字符")
    if text.startswith("/") or (len(text) > 1 and text[1] == ":"):
        raise SharedFileError("路径必须是工作区内的相对路径")
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part in ("", "."):
            continue
        if part == "..":
            raise SharedFileError("路径不能离开工作区")
        parts.append(part)
    return tuple(parts)


def _scope_of(lease: Any) -> Any:
    scope = getattr(lease, "scope", None)
    if scope is None:
        raise SharedFileError("附件租约缺少工作区范围")
    return scope


def _remote_target(lease: Any, parts: tuple[str, ...]) -> tuple[str, str]:
    from atlas.ssh import ssh_workspaces

    host, base = ssh_workspaces.parse_workspace(str(_scope_of(lease).workspace))
    joined = posixpath.normpath(posixpath.join(base, *parts)) if parts else base
    if base != "/" and joined != base and not joined.startswith(base.rstrip("/") + "/"):
        raise SharedFileError("路径不能离开工作区")
    return host, joined


def list_lease_files(
    lease: Any,
    relative: Any = "",
    *,
    limit: int = MAX_LIST_ENTRIES,
) -> list[dict[str, Any]]:
    """Local-directory listing (sync); use the async helper for ssh leases."""

    scope = _scope_of(lease)
    if str(scope.host_type or "") != "local":
        raise SharedFileError("SSH 附件租约请使用异步文件列表")
    parts = _parts(relative)
    root = _local_workspace_root(lease)
    target = (root.joinpath(*parts)).resolve() if parts else root
    if target != root and root not in target.parents:
        raise SharedFileError("路径不能离开工作区")
    if not target.is_dir():
        raise SharedFileError("目录不存在")
    size = max(1, min(int(limit or MAX_LIST_ENTRIES), MAX_LIST_ENTRIES))
    rows: list[dict[str, Any]] = []
    with os.scandir(target) as entries:
        for entry in entries:
            if len(rows) >= size:
                break
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if not is_dir and not stat.S_ISREG(info.st_mode):
                continue
            rows.append({
                "name": entry.name,
                "type": "dir" if is_dir else "file",
                "size": None if is_dir else int(info.st_size),
                "relativePath": "/".join((*parts, entry.name)),
                "mime": None if is_dir else (mimetypes.guess_type(entry.name)[0] or "application/octet-stream"),
                "selectable": not is_dir,
            })
    rows.sort(key=lambda item: (item["type"] != "dir", item["name"].casefold()))
    return rows


async def list_lease_files_async(
    lease: Any,
    relative: Any = "",
    *,
    limit: int = MAX_LIST_ENTRIES,
) -> list[dict[str, Any]]:
    import asyncio

    scope = _scope_of(lease)
    if str(scope.host_type or "") == "local":
        return await asyncio.to_thread(list_lease_files, lease, relative, limit=limit)
    parts = _parts(relative)
    host, joined = _remote_target(lease, parts)
    from atlas.ssh import ssh_workspaces

    rows = await ssh_workspaces.list_dir(host, joined)
    size = max(1, min(int(limit or MAX_LIST_ENTRIES), MAX_LIST_ENTRIES))
    result = []
    for item in rows[:size]:
        name = str(item.get("name") or "")
        kind = str(item.get("type") or "file")
        result.append({
            "name": name,
            "type": "dir" if kind == "dir" else "file",
            "size": item.get("size"),
            "relativePath": "/".join((*parts, name)),
            "mime": None if kind == "dir" else (mimetypes.guess_type(name)[0] or "application/octet-stream"),
            "selectable": kind != "dir",
        })
    return result


def describe_lease_file(lease: Any, relative: Any) -> dict[str, Any]:
    """Resolve one selectable file without reading it (local leases)."""

    parts = _parts(relative)
    if not parts:
        raise SharedFileError("请选择具体文件")
    scope = _scope_of(lease)
    if str(scope.host_type or "") != "local":
        raise SharedFileError("SSH 附件租约请使用异步文件描述")
    try:
        path = _resolve_workspace_path(
            lease, "/".join(parts), must_exist=True, label="path",
        )
    except PromptAttachmentError as exc:
        raise SharedFileError(str(exc)) from exc
    info = path.stat()
    return {
        "name": path.name,
        "relativePath": "/".join(parts),
        "size": int(info.st_size),
        "mime": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
    }


def read_lease_file(lease: Any, relative: Any, *, maximum: int = MAX_PULL_BYTES) -> bytes:
    """Read a local lease file for a ``pull`` transfer."""

    parts = _parts(relative)
    if not parts:
        raise SharedFileError("请选择具体文件")
    try:
        path = _resolve_workspace_path(lease, "/".join(parts), must_exist=True, label="path")
    except PromptAttachmentError as exc:
        raise SharedFileError(str(exc)) from exc
    size = path.stat().st_size
    if size > maximum:
        raise SharedFileError(f"文件超过 {maximum // (1024 * 1024)} MiB 传输限制")
    return path.read_bytes()


async def describe_lease_file_async(lease: Any, relative: Any) -> dict[str, Any]:
    parts = _parts(relative)
    if not parts:
        raise SharedFileError("请选择具体文件")
    scope = _scope_of(lease)
    if str(scope.host_type or "") == "local":
        import asyncio

        return await asyncio.to_thread(describe_lease_file, lease, relative)
    host, joined = _remote_target(lease, parts)
    from atlas.ssh import ssh_workspaces

    data = await ssh_workspaces.read_bytes(host, joined, max_bytes=MAX_PULL_BYTES)
    return {
        "name": parts[-1],
        "relativePath": "/".join(parts),
        "size": len(data),
        "mime": mimetypes.guess_type(parts[-1])[0] or "application/octet-stream",
        "content": data,
    }


__all__ = [
    "MAX_LIST_ENTRIES",
    "MAX_PULL_BYTES",
    "SharedFileError",
    "describe_lease_file",
    "describe_lease_file_async",
    "list_lease_files",
    "list_lease_files_async",
    "read_lease_file",
]