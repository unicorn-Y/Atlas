"""Resolve workspace files to editor URIs, including VS Code Remote over SSH.

``ssh://alias/abs/path`` workspaces cannot be opened by spawning a local editor
with a local file path: the file only exists on the remote host. The remote
form is a ``vscode-remote://ssh-remote+<alias>/<remote path>`` URI (the alias is
an ``~/.ssh/config`` Host). This module builds those targets without any
network access; the API route lives in :mod:`atlas.api.workspace_router`.
"""
from __future__ import annotations

import posixpath
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

REMOTE_EDITORS = frozenset({"vscode", "cursor", "vscode-insiders"})
EDITOR_LABELS = {
    "vscode": "VS Code",
    "cursor": "Cursor",
    "vscode-insiders": "VS Code Insiders",
}


class EditorTargetError(ValueError):
    """The file cannot be addressed by the requested editor."""


def _relative_parts(path: str) -> tuple[str, ...]:
    text = str(path or "").strip().replace("\\", "/")
    if "\x00" in text or "\n" in text or "\r" in text:
        raise EditorTargetError("文件路径包含无效字符")
    pure = PurePosixPath(text)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        raise EditorTargetError("文件路径必须位于工作区内")
    return tuple(part for part in pure.parts if part and part != ".")


def _remote_path(workspace: str, path: str) -> tuple[str, str]:
    from atlas.ssh import ssh_workspaces

    host, base = ssh_workspaces.parse_workspace(workspace)
    joined = posixpath.normpath(posixpath.join(base, *(_relative_parts(path) or ("",))))
    if base != "/" and joined != base and not joined.startswith(base.rstrip("/") + "/"):
        raise EditorTargetError("文件路径必须位于工作区内")
    return host, joined


def _remote_uri(editor: str, host: str, remote_path: str) -> str:
    encoded_host = quote(host, safe="")
    encoded_path = quote(remote_path, safe="/")
    if editor == "vscode":
        return f"vscode-remote://ssh-remote+{encoded_host}{encoded_path}"
    if editor == "vscode-insiders":
        return f"vscode-insiders://vscode-remote/ssh-remote+{encoded_host}{encoded_path}"
    if editor == "cursor":
        return f"cursor://vscode-remote/ssh-remote+{encoded_host}{encoded_path}"
    raise EditorTargetError(f"不支持的编辑器：{editor}")


def resolve_editor_target(
    workspace: str,
    path: str,
    editor: str = "vscode",
) -> dict[str, Any]:
    """Return one openable editor target for ``workspace`` + relative ``path``.

    ``kind`` is ``ssh-remote`` for ``ssh://`` workspaces (the only case the
    local editor IPC cannot handle) and ``local`` otherwise.
    """

    target_editor = str(editor or "vscode").strip().lower()
    if target_editor not in REMOTE_EDITORS | {"system"}:
        raise EditorTargetError(f"不支持的编辑器：{editor}")
    raw_workspace = str(workspace or "").strip()
    if not raw_workspace:
        raise EditorTargetError("工作区不能为空")
    relative = "/".join(_relative_parts(path))

    if raw_workspace.startswith("ssh://"):
        if target_editor == "system":
            raise EditorTargetError("远程工作区需要支持远程打开的编辑器")
        try:
            host, remote_path = _remote_path(raw_workspace, path)
        except EditorTargetError:
            raise
        except ValueError as exc:
            raise EditorTargetError(str(exc)) from exc
        uri = _remote_uri(target_editor, host, remote_path)
        command = (
            ["cursor", "--file-uri", uri]
            if target_editor == "cursor"
            else [
                "code-insiders" if target_editor == "vscode-insiders" else "code",
                "--file-uri",
                uri,
            ]
        )
        return {
            "kind": "ssh-remote",
            "editor": target_editor,
            "editor_label": EDITOR_LABELS.get(target_editor, target_editor),
            "workspace": raw_workspace,
            "path": relative,
            "host": host,
            "remote_path": remote_path,
            "uri": uri,
            "command": command,
        }

    base = Path(raw_workspace).expanduser()
    if not base.is_absolute():
        raise EditorTargetError("本地工作区必须是绝对路径")
    candidate = base.joinpath(*_relative_parts(path)) if relative else base
    resolved = candidate.resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError as exc:
        raise EditorTargetError("文件路径必须位于工作区内") from exc
    return {
        "kind": "local",
        "editor": target_editor,
        "editor_label": EDITOR_LABELS.get(target_editor, target_editor),
        "workspace": raw_workspace,
        "path": relative,
        "host": None,
        "remote_path": None,
        "uri": resolved.as_uri(),
        "command": None,
    }


__all__ = [
    "EDITOR_LABELS",
    "EditorTargetError",
    "REMOTE_EDITORS",
    "resolve_editor_target",
]
