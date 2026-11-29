"""Workspace files, git, ssh worktrees, rules, checkpoints and run changes surface (``/api/workspace, /api/git, /api/ssh, /api/checkpoints, /api/runs, /api/lsp``), moved mechanically from atlas.server (H5).

Handlers resolve their services from ``app.state`` through FastAPI dependency
injection — never a module-level singleton — so two app instances stay isolated.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import mimetypes
import os
import re
import shlex
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Annotated, Any
from xml.sax.saxutils import escape as xml_escape

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from atlas import ssh_git
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.config import DATA_ROOT, get_config
from atlas.office import MAX_PREVIEW_BYTES, render_isolated_preview
from atlas.remote import ide as remote_ide
from atlas.remote import workspace as remote_workspace
from atlas.ssh import RemoteWorkspaceFileError, ssh_workspaces
from atlas.ssh_git import partition_git_status

router = APIRouter()
_sandbox_previews: dict[str, tuple[Path, float]] = {}
# Windows Sandbox preview jobs keep a temp tree and a WSB file on disk until the
# client polls the result. A client that never polls left both forever, so a
# background sweeper expires records independently of the GET route.
_SANDBOX_PREVIEW_TTL_S = 180.0
_SANDBOX_PREVIEW_SWEEP_S = 60.0
_sandbox_preview_sweeper: asyncio.Task[None] | None = None


async def _sweep_sandbox_previews() -> None:
    loop = asyncio.get_running_loop()
    now = loop.time()
    stale = [job_id for job_id, (_root, started) in list(_sandbox_previews.items())
             if now - started > _SANDBOX_PREVIEW_TTL_S]
    for job_id in stale:
        root, _started = _sandbox_previews.pop(job_id, (None, 0.0))
        if root is not None:
            await asyncio.to_thread(shutil.rmtree, root, True)


async def _sandbox_preview_sweeper_loop() -> None:
    try:
        while True:
            await asyncio.sleep(_SANDBOX_PREVIEW_SWEEP_S)
            await _sweep_sandbox_previews()
    except asyncio.CancelledError:
        raise


def _ensure_sandbox_preview_sweeper() -> None:
    global _sandbox_preview_sweeper
    if _sandbox_preview_sweeper is not None and not _sandbox_preview_sweeper.done():
        return
    _sandbox_preview_sweeper = asyncio.get_running_loop().create_task(
        _sandbox_preview_sweeper_loop()
    )
# One creator per process: the conversation's worktree fields are the ownership
# record, so two overlapping creates must not both pass the pre-check.
_worktree_create_lock = asyncio.Lock()


@router.get("/api/ide/status")
async def ide_status() -> dict[str, Any]:
    """Report the live VS Code bridge and extension metadata."""
    from atlas.tools.ide_bridge import request
    try:
        context = await request("status")
        return {"connected": True, "name": "VS Code", **(context if isinstance(context, dict) else {})}
    except (ConnectionError, OSError, RuntimeError, TimeoutError) as exc:
        from atlas.tools.ide_bridge import discover
        target = discover()
        return {"connected": False, "name": "VS Code" if target else "", "error": str(exc), "lock_present": bool(target)}


@router.post("/api/ide/reconnect")
async def ide_reconnect() -> dict[str, Any]:
    from atlas.tools.ide_bridge import request
    try:
        return await request("reconnect")
    except (ConnectionError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=f"无法重连 VS Code 扩展：{exc}") from exc


@router.post("/api/ide/configure")
async def ide_configure() -> dict[str, Any]:
    from atlas.tools.ide_bridge import request
    try:
        return await request("configure")
    except (ConnectionError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=f"无法打开 IDE 插件设置：{exc}") from exc


@router.post("/api/ide/diagnostics")
async def ide_diagnostics() -> dict[str, Any]:
    from atlas.tools.ide_bridge import request
    try:
        result = await request("diagnostics")
        return {"items": result if isinstance(result, list) else [], "checked_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat()}
    except (ConnectionError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=f"无法读取 IDE 诊断：{exc}") from exc


@router.post("/api/ide/context")
async def ide_context() -> dict[str, Any]:
    from atlas.tools.ide_bridge import request

    try:
        return await request("context")
    except (ConnectionError, OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail=f"没有连接到 VS Code（请安装并启用 Atlas IDE Bridge 扩展）：{exc}") from exc

log = structlog.get_logger()


def _server() -> Any:
    """Late-bound atlas.server: its module globals stay the seam tests patch
    (workspace path/trust, worktrees, run-change helpers, runtime manager)."""
    import atlas.server

    return atlas.server


def _service(name: str, services: AppServices) -> Any:
    """Resolve an optional service: per-app container first, then the server module."""
    value = getattr(services, name, None)
    if value is None:
        value = getattr(_server(), name, None)
    return value


def _validate_branch_name(value: Any, *, field: str = "branch name") -> str:
    """Keep a request-supplied branch from becoming a git option (`--orphan`, `-D`, ...)."""
    name = str(value or "").strip()
    if not name or name.startswith("-"):
        raise HTTPException(status_code=422, detail=f"{field} must be a non-empty name not starting with '-'")
    if any(char in name for char in ("\x00", "\r", "\n", "\t", " ")):
        raise HTTPException(status_code=422, detail=f"{field} contains invalid characters")
    return name


_DASHBOARD_MAX_BYTES = 256 * 1024
_DASHBOARD_MAX_BOARDS = 20
_DASHBOARD_MAX_WIDGETS = 100
_DASHBOARD_MAX_ID_CHARS = 128
_DASHBOARD_MAX_BOARD_TITLE_CHARS = 160
_DASHBOARD_MAX_WIDGET_TITLE_CHARS = 160
_DASHBOARD_MAX_CONTENT_CHARS = 16_000
_DASHBOARD_MAX_SOURCE_EVENT_ID_CHARS = 256
_DASHBOARD_WIDGET_KINDS = {"text", "link", "code", "metric"}


@router.post("/api/chat/prompt-enhance")
async def enhance_chat_prompt(
    services: Annotated[AppServices, Depends(get_app_services)],
    request: Request,
) -> dict[str, str]:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 128 * 1024:
            raise HTTPException(status_code=413, detail="Prompt is too large to enhance")
        raw.extend(chunk)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object")
    text = payload.get("text")
    model_id = payload.get("model")
    mode = payload.get("mode", "prompt")
    context = payload.get("context", "")
    if not isinstance(text, str) or not text.strip() or len(text) > 24_000:
        raise HTTPException(status_code=400, detail="text must contain 1 to 24000 characters")
    if mode not in {"prompt", "answer"}:
        raise HTTPException(status_code=400, detail="mode must be prompt or answer")
    if not isinstance(context, str) or len(context) > 24_000:
        raise HTTPException(status_code=400, detail="context must be at most 24000 characters")
    if model_id is not None and (not isinstance(model_id, str) or len(model_id) > 256):
        raise HTTPException(status_code=400, detail="model must be a valid model id")
    model_mgr = services.model_mgr
    if model_mgr is None:
        from atlas import server as _atlas_server

        model_mgr = _atlas_server.model_mgr
    if model_mgr is None or model_mgr.model_router is None:
        raise HTTPException(status_code=503, detail="No configured model is available for prompt enhancement")
    selected = model_id or model_mgr.current_model
    try:
        route = await model_mgr.model_router.resolve(selected, "prompt_enhance")
        result = await model_mgr.model_router.complete(
            route,
            messages=[
                {"role": "system", "content": (
                    "Refine the user's previous assistant answer for clarity, structure, and readability. Preserve its "
                    "meaning, language, named entities, evidence, uncertainty, and scope. Do not add facts, claims, "
                    "requirements, or assumptions. The preceding user request is context only; do not answer it again. "
                    "Return only the refined answer."
                    if mode == "answer" else
                    "Rewrite the user's draft into a clearer, more actionable prompt. Preserve the user's intent, "
                    "language, named entities, constraints, and scope. Do not add facts, requirements, or assumptions. "
                    "Do not answer or execute the prompt. Return only the rewritten prompt; if no improvement is needed, "
                    "return the original text."
                )},
                {"role": "user", "content": (
                    (f"Previous user request (context):\n{context.strip()}\n\nLast Atlas answer to refine:\n{text.strip()}")
                    if mode == "answer" and context.strip() else text.strip()
                )},
            ],
            max_tokens=min(16_384, max(1_024, len(text) * 2)),
            temperature=0.2,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 — provider SDK errors are surfaced to the composer.
        log.warning("chat.prompt_enhance_failed", model=selected, error=str(exc))
        raise HTTPException(status_code=502, detail=f"Prompt enhancement failed: {exc}") from exc
    raw_result = getattr(result, "raw", None)
    choice = raw_result.get("choices", [None])[0] if isinstance(raw_result, dict) and raw_result.get("choices") else None
    reason = (choice.get("finish_reason") if isinstance(choice, dict) else None) or (
        raw_result.get("stop_reason") if isinstance(raw_result, dict) else None
    )
    if isinstance(reason, str) and reason in {"length", "max_tokens"}:
        raise HTTPException(status_code=502, detail="Prompt enhancement was truncated; your original draft was kept")
    enhanced = str(getattr(result, "text", "") or "").strip()
    if not enhanced:
        raise HTTPException(status_code=502, detail="The selected model returned no rewritten prompt")
    return {"text": enhanced, "model": selected, "mode": mode}


def _dashboard_store_path(conversation_id: str) -> Path:
    """Resolve a per-conversation dashboard file under Atlas's isolated data root."""
    data_root = Path(DATA_ROOT).expanduser().resolve()
    data_directory = data_root / "data"
    directory = data_directory / "conversation-dashboards"
    if data_directory.is_symlink() or directory.is_symlink():
        raise HTTPException(status_code=409, detail="Dashboard storage directory cannot be a symlink")
    try:
        directory = directory.resolve()
        directory.relative_to(data_root)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Dashboard storage path escapes ATLAS_DATA_DIR") from exc
    name = hashlib.sha256(conversation_id.encode("utf-8")).hexdigest() + ".json"
    path = directory / name
    return path


def _dashboard_default(conversation_id: str) -> dict[str, Any]:
    return {"conversation_id": conversation_id, "boards": []}


def _read_conversation_dashboard(conversation_id: str) -> dict[str, Any]:
    path = _dashboard_store_path(conversation_id)
    if path.is_symlink():
        raise HTTPException(status_code=409, detail="Dashboard storage path is not a regular file")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return _dashboard_default(conversation_id)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not read conversation dashboard") from exc
    if len(raw) > _DASHBOARD_MAX_BYTES:
        raise HTTPException(status_code=500, detail="Stored conversation dashboard exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=500, detail="Stored conversation dashboard is invalid") from exc
    if not isinstance(payload, dict) or payload.get("conversation_id") != conversation_id:
        raise HTTPException(status_code=500, detail="Stored conversation dashboard identity mismatch")
    return payload


def _validate_dashboard_payload(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or not isinstance(payload.get("boards"), list):
        raise HTTPException(status_code=400, detail="Request body must contain a boards array")
    boards = payload["boards"]
    if len(boards) > _DASHBOARD_MAX_BOARDS:
        raise HTTPException(status_code=413, detail=f"At most {_DASHBOARD_MAX_BOARDS} boards are allowed")

    result: list[dict[str, Any]] = []
    board_ids: set[str] = set()
    widget_count = 0
    for board in boards:
        if not isinstance(board, dict):
            raise HTTPException(status_code=400, detail="Each board must be an object")
        board_id = board.get("id")
        title = board.get("title")
        widgets = board.get("widgets")
        if not isinstance(board_id, str) or not board_id or len(board_id) > _DASHBOARD_MAX_ID_CHARS:
            raise HTTPException(status_code=400, detail="Board id must be a non-empty string of at most 128 characters")
        if board_id in board_ids:
            raise HTTPException(status_code=400, detail="Board ids must be unique")
        board_ids.add(board_id)
        if not isinstance(title, str) or len(title) > _DASHBOARD_MAX_BOARD_TITLE_CHARS:
            raise HTTPException(status_code=400, detail="Board title must be a string of at most 160 characters")
        if not isinstance(widgets, list):
            raise HTTPException(status_code=400, detail="Board widgets must be an array")

        normalized_widgets: list[dict[str, Any]] = []
        widget_ids: set[str] = set()
        for widget in widgets:
            widget_count += 1
            if widget_count > _DASHBOARD_MAX_WIDGETS:
                raise HTTPException(status_code=413, detail=f"At most {_DASHBOARD_MAX_WIDGETS} widgets are allowed")
            if not isinstance(widget, dict):
                raise HTTPException(status_code=400, detail="Each widget must be an object")
            widget_id = widget.get("id")
            widget_title = widget.get("title")
            kind = widget.get("kind")
            content = widget.get("content")
            position = widget.get("position")
            if not isinstance(widget_id, str) or not widget_id or len(widget_id) > _DASHBOARD_MAX_ID_CHARS:
                raise HTTPException(status_code=400, detail="Widget id must be a non-empty string of at most 128 characters")
            if widget_id in widget_ids:
                raise HTTPException(status_code=400, detail="Widget ids must be unique within a board")
            widget_ids.add(widget_id)
            if not isinstance(widget_title, str) or len(widget_title) > _DASHBOARD_MAX_WIDGET_TITLE_CHARS:
                raise HTTPException(status_code=400, detail="Widget title must be a string of at most 160 characters")
            if not isinstance(kind, str) or kind not in _DASHBOARD_WIDGET_KINDS:
                raise HTTPException(status_code=400, detail="Widget kind must be text, link, code, or metric")
            if not isinstance(content, str) or len(content) > _DASHBOARD_MAX_CONTENT_CHARS:
                raise HTTPException(status_code=400, detail="Widget content must be a string of at most 16000 characters")
            if (isinstance(position, bool) or not isinstance(position, (int, float))
                    or not 0 <= position <= _DASHBOARD_MAX_WIDGETS or int(position) != position):
                raise HTTPException(status_code=400, detail="Widget position must be an integer from 0 to 100")

            normalized = {
                "id": widget_id,
                "title": widget_title,
                "kind": kind,
                "content": content,
                "position": position,
            }
            source_event_id = widget.get("source_event_id")
            if source_event_id is not None:
                if not isinstance(source_event_id, str) or len(source_event_id) > _DASHBOARD_MAX_SOURCE_EVENT_ID_CHARS:
                    raise HTTPException(status_code=400, detail="source_event_id must be a string of at most 256 characters")
                normalized["source_event_id"] = source_event_id
            normalized_widgets.append(normalized)
        result.append({"id": board_id, "title": title, "widgets": normalized_widgets})
    return result


def _write_conversation_dashboard(conversation_id: str, boards: list[dict[str, Any]]) -> dict[str, Any]:
    payload = {"conversation_id": conversation_id, "boards": boards}
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _DASHBOARD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Dashboard exceeds 256 KiB")
    path = _dashboard_store_path(conversation_id)
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="wb", prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent, delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        try:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Could not save conversation dashboard") from exc
    return payload


async def _dashboard_memory(services: AppServices) -> Any:
    memory = _service("memory", services)
    if memory is None:
        raise HTTPException(status_code=503, detail="Conversation store is unavailable")
    return memory


@router.get("/api/conversations/{conversation_id}/dashboard")
async def get_conversation_dashboard(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
) -> dict[str, Any]:
    if not conversation_id or len(conversation_id) > 512:
        raise HTTPException(status_code=400, detail="Invalid conversation id")
    memory = await _dashboard_memory(services)
    if await memory.get_conversation(conversation_id) is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return _read_conversation_dashboard(conversation_id)


@router.put("/api/conversations/{conversation_id}/dashboard")
async def put_conversation_dashboard(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
    request: Request,
) -> dict[str, Any]:
    if not conversation_id or len(conversation_id) > 512:
        raise HTTPException(status_code=400, detail="Invalid conversation id")
    memory = await _dashboard_memory(services)
    if await memory.get_conversation(conversation_id) is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > _DASHBOARD_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Dashboard request exceeds 256 KiB")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _DASHBOARD_MAX_BYTES:
            raise HTTPException(status_code=413, detail="Dashboard request exceeds 256 KiB")
        raw.extend(chunk)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    boards = _validate_dashboard_payload(payload)
    return _write_conversation_dashboard(conversation_id, boards)


@router.get("/api/workspace/trust")
async def get_workspace_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    trusted = await asyncio.to_thread(_workspace_trusted, root)
    return {"root": root, "trusted": trusted}


@router.delete("/api/workspace/trust")
async def revoke_workspace_trust(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    await asyncio.to_thread(_server()._set_workspace_trusted, root, False)
    return {"root": root, "trusted": False}


def _local_workspace_tree(
    base: Path, directory: Path, ignores: set[str], *,
    include_hidden: bool = True, ignore_patterns: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Blocking half of ``GET /api/workspace/tree`` (worker thread only).

    The git status probe, the directory scan and every per-entry stat run here
    so a slow repository or network share cannot stall the event loop.
    ``include_hidden=False`` drops dot-entries (the ZCode readdir default);
    ``ignore_patterns`` applies the workspace's editable ignore file.
    """
    if not base.is_dir() or not directory.is_dir():
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    git_status: dict[str, str] = {}
    try:
        result = subprocess.run(
            ["git", "-C", str(base), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5,
        )
        status_records = result.stdout.split("\0")
        index = 0
        while index < len(status_records):
            record = status_records[index]
            index += 1
            if len(record) < 4 or record[2] != " ":
                continue
            code = record[:2]
            relative = record[3:].replace("\\", "/")
            git_status[relative] = (
                "?" if code == "??" else "A" if "A" in code else
                "D" if "D" in code else "M"
            )
            if "R" in code or "C" in code:
                index += 1  # -z emits the old path as the next NUL-delimited field.
    except (OSError, subprocess.SubprocessError):
        pass
    directory_git_status: dict[str, str] = {}
    status_rank = {"?": 1, "D": 2, "A": 3, "M": 4}
    for changed_path, status in git_status.items():
        parts = PurePosixPath(changed_path).parts[:-1]
        for index in range(1, len(parts) + 1):
            parent = PurePosixPath(*parts[:index]).as_posix()
            if status_rank.get(status, 0) > status_rank.get(directory_git_status.get(parent, ""), 0):
                directory_git_status[parent] = status
    entries = []
    for item in sorted(directory.iterdir(), key=lambda entry: (not entry.is_dir(), entry.name.casefold())):
        if item.name in ignores:
            continue
        if not include_hidden and item.name.startswith("."):
            continue
        rel = item.relative_to(base).as_posix()
        if ignore_patterns and _watch_path_ignored(rel, item.name, ignore_patterns):
            continue
        entries.append({"name": item.name, "path": rel,
                        "type": "dir" if item.is_dir() else "file",
                        "size": None if item.is_dir() else item.stat().st_size,
                        "git": git_status.get(rel) or directory_git_status.get(rel)})
    return entries


@router.get("/api/workspace/tree")
async def workspace_tree(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str = "",
    include_hidden: bool = Query(
        default=True,
        description="Include dot-files/dot-directories; pass false for ZCode's default readdir view.",
    ),
) -> dict[str, Any]:
    if root.startswith("ssh://"):
        host, base = ssh_workspaces.parse_workspace(root)
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        remote = str(PurePosixPath(base).joinpath(*relative.parts))
        try:
            entries = await ssh_workspaces.list_dir(host, remote)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if not include_hidden:
            entries = [entry for entry in entries if not str(entry.get("name", "")).startswith(".")]
        return {"root": root, "path": path, "entries": entries}
    base, directory = _server()._workspace_path(root, path)
    entries = await asyncio.to_thread(
        _local_workspace_tree, base, directory, set(_server()._WORKSPACE_IGNORES),
        include_hidden=include_hidden,
        ignore_patterns=_watch_ignore_patterns(base),
    )
    return {"root": str(base), "path": Path(path).as_posix() if path else "",
            "entries": entries}


class WorkspacePathsCheck(BaseModel):
    """Batch existence probe used by the editor's @-file completion."""

    root: str
    paths: list[str]


def _normalized_workspace_relative(raw: Any) -> PurePosixPath:
    """Validate one workspace-relative path before any filesystem probe."""
    if not isinstance(raw, str):
        raise HTTPException(status_code=422, detail="paths must be strings")
    text = raw.strip().replace("\\", "/")
    if not text or "\x00" in text or "\r" in text or "\n" in text:
        raise HTTPException(status_code=422, detail="path is empty or contains invalid characters")
    relative = PurePosixPath(text)
    if relative.is_absolute() or re.match(r"^[A-Za-z]:/", text) or text.startswith("~"):
        raise HTTPException(status_code=422, detail=f"path must be relative: {raw}")
    if ".." in relative.parts:
        raise HTTPException(status_code=400, detail="path escapes workspace root")
    return relative


def _check_local_workspace_paths(base: Path, paths: list[str]) -> list[dict[str, Any]]:
    """Stat a bounded batch of workspace-relative paths on a worker thread."""
    results: list[dict[str, Any]] = []
    for raw in paths:
        relative = _normalized_workspace_relative(raw)
        target = (base / Path(*relative.parts)).resolve()
        if target != base and base not in target.parents:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        try:
            stat = target.stat()
        except (FileNotFoundError, NotADirectoryError):
            results.append({"path": relative.as_posix(), "exists": False,
                            "type": None, "size": None})
            continue
        except OSError:
            results.append({"path": relative.as_posix(), "exists": False,
                            "type": None, "size": None})
            continue
        results.append({
            "path": relative.as_posix(),
            "exists": True,
            "type": "dir" if target.is_dir() else "file",
            "size": int(stat.st_size),
        })
    return results


async def _check_remote_workspace_paths(root: str, paths: list[str]) -> list[dict[str, Any]]:
    """Batch-probe remote paths by listing each distinct parent directory once."""
    host, base = ssh_workspaces.parse_workspace(root)
    grouped: dict[str, list[tuple[str, str]]] = {}
    for raw in paths:
        relative = _normalized_workspace_relative(raw)
        parent = relative.parent.as_posix()
        grouped.setdefault(parent, []).append((relative.as_posix(), relative.name))
    by_path: dict[str, dict[str, Any]] = {}
    for parent, wanted in grouped.items():
        directory = str(PurePosixPath(base).joinpath(*PurePosixPath(parent).parts)) if parent != "." else base
        try:
            entries = await ssh_workspaces.list_dir(host, directory)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 文件探测失败：{exc}") from exc
        names = {str(entry.get("name", "")): entry for entry in entries}
        for path, name in wanted:
            entry = names.get(name)
            by_path[path] = {
                "path": path,
                "exists": entry is not None,
                "type": None if entry is None else entry.get("type"),
                "size": None if entry is None or entry.get("type") == "dir" else entry.get("size"),
            }
    return [by_path[path] for path, _name in (
        (_normalized_workspace_relative(raw).as_posix(), _normalized_workspace_relative(raw).name)
        for raw in paths
    )]


@router.post("/api/workspace/files/check")
async def check_workspace_files(payload: WorkspacePathsCheck) -> dict[str, Any]:
    """Return existence/type/size for many workspace-relative paths in one call.

    This is Atlas's ``checkFilesExist`` equivalent: one bounded batch instead of
    N round-trips, with the same workspace containment rules as the tree/file
    routes. Results preserve request order and include missing paths.
    """
    root = payload.root.strip()
    if not root:
        raise HTTPException(status_code=422, detail="root is required")
    if len(payload.paths) > 500:
        raise HTTPException(status_code=413, detail="一次最多检查 500 个路径")
    if not payload.paths:
        return {"root": root, "files": []}
    if root.startswith("ssh://"):
        files = await _check_remote_workspace_paths(root, payload.paths)
        return {"root": root, "files": files}
    base, _ = await asyncio.to_thread(_server()._workspace_path, root)
    if not await asyncio.to_thread(base.is_dir):
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    files = await asyncio.to_thread(_check_local_workspace_paths, base, payload.paths)
    return {"root": str(base), "files": files}


@router.get("/api/workspace/identity")
async def workspace_identity_scope(
    root: str,
    remote_session_id: str = "",
    generation: int = Query(0, ge=0, le=remote_workspace.MAX_GENERATION),
) -> dict[str, Any]:
    """Resolve the routable scope for one workspace.

    ``remoteSessionId`` and ``generation`` are optional for local work; remote
    workspaces carry both so caches and host attachments can tell two host
    generations apart even when the path is unchanged.
    """

    try:
        scope = remote_workspace.workspace_scope(
            root,
            remote_session_id=remote_session_id or None,
            generation=generation,
        )
    except remote_workspace.WorkspaceScopeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return scope.as_dict()


class RemoteEditorTargetRequest(BaseModel):
    workspace: str
    path: str = ""
    editor: str = "vscode"


@router.post("/api/workspace/remote-editor")
async def workspace_remote_editor_target(req: RemoteEditorTargetRequest) -> dict[str, Any]:
    """Resolve an SSH workspace file to a VS Code Remote URI.

    The renderer calls this instead of spawning a local editor with a local
    path; ``uri`` can be handed to the OS protocol handler on the desktop.
    """

    try:
        return remote_ide.resolve_editor_target(req.workspace, req.path, req.editor)
    except remote_ide.EditorTargetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/workspace/remote-editor")
async def workspace_remote_editor_target_query(
    workspace: str,
    path: str = "",
    editor: str = "vscode",
) -> dict[str, Any]:
    """Query-string variant for lightweight clients; same contract as POST."""

    return await workspace_remote_editor_target(
        RemoteEditorTargetRequest(workspace=workspace, path=path, editor=editor)
    )


def _launch_editor_command(command: list[str]) -> None:
    """Spawn the editor CLI without a shell; caller already validated the URI."""

    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(command, **kwargs)


@router.post("/api/workspace/remote-editor/open")
async def open_workspace_remote_editor(req: RemoteEditorTargetRequest) -> dict[str, Any]:
    """Resolve and launch one remote-editor target on the desktop host."""

    target = await workspace_remote_editor_target(req)
    command = target.get("command")
    if target.get("kind") != "ssh-remote" or not isinstance(command, list) or not command:
        raise HTTPException(status_code=400, detail="该工作区没有可启动的远程编辑器命令")
    try:
        await asyncio.to_thread(_launch_editor_command, [str(item) for item in command])
    except FileNotFoundError as exc:
        raise HTTPException(status_code=503, detail="未找到编辑器命令行工具") from exc
    return {**target, "launched": True}


def _scan_workspace_treemap(base: Path, ignores: set[str], max_files: int) -> dict[str, Any]:
    """Collect regular local files for the size treemap without following symlinks."""
    files: list[dict[str, Any]] = []
    stack = [base]
    total_bytes = 0
    truncated = False
    while stack:
        directory = stack.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name in ignores or entry.is_symlink():
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            if len(files) >= max_files:
                                truncated = True
                                break
                            size = entry.stat(follow_symlinks=False).st_size
                            relative = Path(entry.path).relative_to(base).as_posix()
                            files.append({"path": relative, "size": size})
                            total_bytes += size
                    except OSError:
                        continue
            if truncated:
                break
        except OSError:
            continue
    files.sort(key=lambda item: (-item["size"], item["path"].casefold()))
    return {"files": files, "file_count": len(files), "total_bytes": total_bytes,
            "truncated": truncated, "max_files": max_files}


@router.get("/api/workspace/treemap")
async def workspace_treemap(
    root: str, max_files: int = Query(default=12000, ge=100, le=50000),
) -> dict[str, Any]:
    """Summarize local workspace file sizes for a bounded interactive treemap."""
    if root.startswith("ssh://"):
        raise HTTPException(status_code=400, detail="文件树图目前只支持本地工作区")
    base, _ = await asyncio.to_thread(_server()._workspace_path, root, "")
    if not await asyncio.to_thread(base.is_dir):
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    result = await asyncio.to_thread(_scan_workspace_treemap, base, set(_server()._WORKSPACE_IGNORES), max_files)
    return {"root": str(base), **result}


def _local_workspace_file_target(
    root: str, path: str, *, max_bytes: int | None = None, max_detail: str = "",
) -> tuple[Path, Path, int]:
    """Resolve a local workspace file and probe its size on a worker thread."""
    base, target = _server()._workspace_path(root, path)
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Workspace file not found")
    try:
        size = target.stat().st_size
    except OSError as exc:
        # The entry disappeared between the probe and the size read.
        raise HTTPException(status_code=404, detail="Workspace file not found") from exc
    if max_bytes is not None and size > max_bytes:
        raise HTTPException(status_code=413, detail=max_detail)
    return base, target, size


@router.get("/api/workspace/file")
async def workspace_file(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str,
) -> dict[str, Any]:
    if root.startswith("ssh://"):
        host, base = ssh_workspaces.parse_workspace(root)
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        try:
            raw = await ssh_workspaces.read_bytes(host, str(PurePosixPath(base).joinpath(*relative.parts)))
        except Exception as exc:
            raise HTTPException(status_code=404, detail="Workspace file not found") from exc
        sample = raw[:512 * 1024]
        try:
            text = sample.decode("utf-8")
            binary = b"\x00" in sample
        except UnicodeDecodeError:
            text, binary = "", True
        return {"path": path, "content": "" if binary else text,
                "truncated": len(raw) > 512 * 1024, "binary": binary}
    base, target, _size = await asyncio.to_thread(_local_workspace_file_target, root, path)
    raw = await asyncio.to_thread(target.read_bytes)
    sample = raw[: min(len(raw), 512 * 1024)]
    try:
        text = sample.decode("utf-8")
        binary = b"\x00" in sample
    except UnicodeDecodeError:
        text, binary = "", True
    return {"path": target.relative_to(base).as_posix(),
            "content": "" if binary else text,
            "truncated": len(raw) > 512 * 1024, "binary": binary,
            "sha256": hashlib.sha256(raw).hexdigest()}


class WorkspaceFileSave(BaseModel):
    content: str
    expected_sha256: str


@router.put("/api/workspace/file")
async def save_workspace_file(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str, payload: WorkspaceFileSave,
) -> dict[str, Any]:
    """Save a text file only when its bytes still match the version the editor loaded."""
    if root.startswith("ssh://"):
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        encoded = payload.content.encode("utf-8")
        if len(encoded) > 512 * 1024:
            raise HTTPException(status_code=413, detail="Edited files are limited to 512 KiB")
        if b"\x00" in encoded:
            raise HTTPException(status_code=415, detail="Binary files cannot be edited here")
        try:
            return await ssh_workspaces.write_workspace_file(
                root, path, encoded, expected_sha256=payload.expected_sha256,
            )
        except RemoteWorkspaceFileError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except (ValueError, PermissionError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 文件写入失败：{exc}") from exc
    if len(payload.content.encode("utf-8")) > 512 * 1024:
        raise HTTPException(status_code=413, detail="Edited files are limited to 512 KiB")
    base, target, _size = await asyncio.to_thread(_local_workspace_file_target, root, path)
    try:
        current = await asyncio.to_thread(target.read_bytes)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not read workspace file") from exc
    if len(current) > 512 * 1024:
        raise HTTPException(status_code=413, detail="Files over 512 KiB cannot be edited here")
    current_hash = hashlib.sha256(current).hexdigest()
    if current_hash != payload.expected_sha256:
        raise HTTPException(status_code=409, detail="File changed on disk; reload it before saving")
    text = payload.content
    if b"\r\n" in current and "\r\n" not in text:
        text = text.replace("\n", "\r\n")
    encoded = text.encode("utf-8")
    if b"\x00" in current or b"\x00" in encoded:
        raise HTTPException(status_code=415, detail="Binary files cannot be edited here")
    # Recheck immediately before writing so an external edit made during validation becomes a conflict.
    latest = await asyncio.to_thread(target.read_bytes)
    if hashlib.sha256(latest).hexdigest() != payload.expected_sha256:
        raise HTTPException(status_code=409, detail="File changed on disk; reload it before saving")
    try:
        await asyncio.to_thread(target.write_bytes, encoded)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not save workspace file") from exc
    return {"path": target.relative_to(base).as_posix(), "sha256": hashlib.sha256(encoded).hexdigest()}


_RAW_STREAM_CHUNK_BYTES = 256 * 1024


async def _raw_file_chunks(handle: Any) -> Any:
    """Yield file bytes and guarantee the descriptor is closed on disconnect/error."""
    try:
        while True:
            chunk = await asyncio.to_thread(handle.read, _RAW_STREAM_CHUNK_BYTES)
            if not chunk:
                break
            yield chunk
    finally:
        with suppress(OSError):
            await asyncio.to_thread(handle.close)


@router.get("/api/workspace/raw")
async def workspace_raw(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str,
) -> StreamingResponse:
    if root.startswith("ssh://"):
        host, base = ssh_workspaces.parse_workspace(root)
        relative = Path(path)
        if relative.is_absolute() or ".." in relative.parts:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        try:
            raw = await ssh_workspaces.read_bytes(host, str(PurePosixPath(base).joinpath(*relative.parts)))
        except Exception as exc:
            raise HTTPException(status_code=404, detail="Workspace file not found") from exc
        if len(raw) > 50 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="file exceeds 50 MB limit")
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        headers = {"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"}
        if content_type in _SCRIPTABLE_TYPES:
            headers["Content-Security-Policy"] = "sandbox allow-scripts allow-forms allow-popups allow-modals"
        return StreamingResponse(iter([raw]), media_type=content_type, headers=headers)
    base, target, _size = await asyncio.to_thread(
        _local_workspace_file_target, root, path,
        max_bytes=50 * 1024 * 1024, max_detail="file exceeds 50 MB limit",
    )
    content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    headers = {"Content-Disposition": "inline", "X-Content-Type-Options": "nosniff"}
    if content_type in _SCRIPTABLE_TYPES:
        # Workspace files are untrusted. Sandboxing gives the document an opaque origin, so its
        # scripts still run for the preview but cannot read Atlas's API as same-origin.
        headers["Content-Security-Policy"] = (
            "sandbox allow-scripts allow-forms allow-popups allow-modals"
        )
    try:
        handle = await asyncio.to_thread(target.open, "rb")
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Workspace file could not be opened") from exc
    return StreamingResponse(_raw_file_chunks(handle), media_type=content_type, headers=headers)


_OFFICE_SANDBOX_HEADERS = {
    "Content-Security-Policy": (
        "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "inline",
}


_LEGACY_OFFICE_SUFFIXES = {".doc": "docx", ".ppt": "pptx"}


def _convert_legacy_office_preview(raw: bytes, suffix: str) -> tuple[bytes, str]:
    """Convert a legacy ``.doc``/``.ppt`` to OOXML for the isolated previewer.

    Atlas' Office kit already owns LibreOffice conversion. Keeping the
    conversion here means the preview route accepts the formats the UI
    advertises, and an absent soffice produces one honest message instead of
    an empty iframe.
    """
    target = _LEGACY_OFFICE_SUFFIXES[suffix]
    import tempfile

    from atlas.office import convert

    with tempfile.TemporaryDirectory(prefix="atlas-preview-convert-") as temporary:
        source = Path(temporary) / f"input{suffix}"
        source.write_bytes(raw)
        result = convert(source, target=target, out_dir=temporary)
        if not isinstance(result, dict) or result.get("status") != "ok":
            message = result.get("error") if isinstance(result, dict) else ""
            raise ValueError(str(message or "旧版 Office 文件需要 LibreOffice 才能预览。"))
        output = Path(str(result.get("output_path") or ""))
        if not output.is_file():
            raise ValueError("转换后的预览文件不存在。")
        return output.read_bytes(), f".{target}"


@router.get("/api/workspace/preview")
async def workspace_preview(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str,
) -> Response:
    suffix = Path(path).suffix.casefold()
    if suffix not in {".docx", ".xlsx", ".xls", ".pptx", ".pdf", ".doc", ".ppt"}:
        raise HTTPException(status_code=415, detail="Only Office documents and PDF files can use this preview")
    try:
        if root.startswith("ssh://"):
            host, remote_root = ssh_workspaces.parse_workspace(root)
            relative = Path(path)
            if relative.is_absolute() or ".." in relative.parts:
                raise HTTPException(status_code=400, detail="path escapes workspace root")
            remote_path = ssh_workspaces._remote_path(remote_root, path)
            raw = await ssh_workspaces.read_bytes(host, remote_path)
        else:
            _base, target, _size = await asyncio.to_thread(
                _local_workspace_file_target, root, path,
                max_bytes=MAX_PREVIEW_BYTES,
                max_detail="Document preview is limited to 10 MB",
            )
            raw = await asyncio.to_thread(target.read_bytes)
        if suffix in _LEGACY_OFFICE_SUFFIXES:
            raw, suffix = await asyncio.to_thread(_convert_legacy_office_preview, raw, suffix)
        rendered, render_mode = await asyncio.to_thread(render_isolated_preview, raw, suffix)
    except HTTPException:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=404, detail="Office file could not be read") from exc
    headers = {**_OFFICE_SANDBOX_HEADERS, "X-Atlas-Preview-Mode": render_mode, "X-Atlas-Preview-Isolated": "true"}
    return Response(rendered, media_type="text/html", headers=headers)


@router.get("/api/workspace/sandbox/status")
async def workspace_sandbox_status() -> dict[str, Any]:
    """Report whether the optional Windows Sandbox feature is enabled; never enable it."""
    if os.name != "nt":
        return {"supported": False, "enabled": False, "message": "Windows Sandbox 仅适用于 Windows。"}
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "(Get-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM).State"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15, check=False,
        )
        state = result.stdout.strip().casefold()
        enabled = result.returncode == 0 and state == "enabled"
        return {"supported": True, "enabled": enabled, "state": state or "unknown",
                "message": "Windows Sandbox 已启用。" if enabled else
                "如需虚拟机级隔离，请以管理员运行：Enable-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM"}
    except (OSError, subprocess.SubprocessError):
        return {"supported": True, "enabled": False, "state": "unknown",
                "message": "无法读取 Windows Sandbox 状态；如需虚拟机级隔离，请以管理员运行：Enable-WindowsOptionalFeature -Online -FeatureName Containers-DisposableClientVM"}


def _prepare_sandbox_preview_job(
    root: str, relative: str, suffix: str, job_id: str,
) -> tuple[Path, Path, str]:
    """Stage the Windows Sandbox preview tree on a worker thread.

    Every filesystem call (workspace resolution, source stat/read, temp tree
    creation, runtime-path resolution and the WSB manifest write) happens here;
    the async route only awaits this helper and then spawns the sandbox.
    """
    _base, source = _server()._workspace_path(root, relative)
    if not source.is_file():
        raise HTTPException(status_code=404, detail="Workspace file not found")
    if source.stat().st_size > MAX_PREVIEW_BYTES:
        raise HTTPException(status_code=413, detail="Document preview is limited to 10 MB")
    sandbox_exe = shutil.which("WindowsSandbox.exe")
    if not sandbox_exe:
        raise HTTPException(status_code=503, detail="Windows Sandbox executable was not found")
    job_root = Path(tempfile.mkdtemp(prefix=f"atlas-vm-preview-{job_id[:8]}-"))
    try:
        input_root = job_root / "input"
        output_root = job_root / "output"
        input_root.mkdir(); output_root.mkdir()
        (input_root / ("input" + suffix)).write_bytes(source.read_bytes())
        python_root = Path(sys.base_prefix).resolve()
        python_exe = python_root / "python.exe"
        if not python_exe.is_file():
            python_exe = Path(sys.executable).resolve()
            python_root = python_exe.parent
        package_root = Path(sysconfig.get_paths()["purelib"]).resolve()
        core_root = Path(__file__).resolve().parents[2]
        command = ("$env:PATH='C:\\AtlasRuntime;' + $env:PATH; & 'C:\\AtlasRuntime\\" + python_exe.name +
                   "' -I 'C:\\AtlasCore\\scripts\\isolated_preview_worker.py' 'C:\\AtlasInput\\input" + suffix +
                   "' '" + suffix + "' '' 'C:\\AtlasOutput\\result.json' 'C:\\AtlasPackages'; exit $LASTEXITCODE")
        # XML escaping prevents a local workspace path from changing the sandbox command.
        wsb = job_root / "preview.wsb"
        wsb.write_text(
            "<Configuration><Networking>Disable</Networking><MappedFolders>" +
            "<MappedFolder><HostFolder>" + xml_escape(str(input_root)) + "</HostFolder><SandboxFolder>C:\\AtlasInput</SandboxFolder><ReadOnly>true</ReadOnly></MappedFolder>" +
            "<MappedFolder><HostFolder>" + xml_escape(str(output_root)) + "</HostFolder><SandboxFolder>C:\\AtlasOutput</SandboxFolder></MappedFolder>" +
            "<MappedFolder><HostFolder>" + xml_escape(str(python_root)) + "</HostFolder><SandboxFolder>C:\\AtlasRuntime</SandboxFolder><ReadOnly>true</ReadOnly></MappedFolder>" +
            "<MappedFolder><HostFolder>" + xml_escape(str(package_root)) + "</HostFolder><SandboxFolder>C:\\AtlasPackages</SandboxFolder><ReadOnly>true</ReadOnly></MappedFolder>" +
            "<MappedFolder><HostFolder>" + xml_escape(str(core_root)) + "</HostFolder><SandboxFolder>C:\\AtlasCore</SandboxFolder><ReadOnly>true</ReadOnly></MappedFolder>" +
            "</MappedFolders><LogonCommand><Command>powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -Command &quot;" +
            xml_escape(command) + "&quot;</Command></LogonCommand></Configuration>", encoding="utf-8",
        )
    except BaseException:
        shutil.rmtree(job_root, ignore_errors=True)
        raise
    return job_root, wsb, sandbox_exe


def _read_sandbox_result(output: Path) -> dict[str, Any] | None:
    """Read the sandbox's result manifest, or ``None`` while the job runs."""
    if not output.is_file():
        return None
    return json.loads(output.read_text(encoding="utf-8"))


@router.post("/api/workspace/sandbox/preview")
async def start_workspace_sandbox_preview(
    services: Annotated[AppServices, Depends(get_app_services)], request: Request,
) -> dict[str, Any]:
    """Launch an offline Windows Sandbox rendering job with read-only source/runtime mounts."""
    status = await workspace_sandbox_status()
    if not status.get("enabled"):
        raise HTTPException(status_code=409, detail=status.get("message", "Windows Sandbox is not enabled"))
    payload = await request.json()
    root = str(payload.get("root") or "")
    relative = str(payload.get("path") or "")
    suffix = Path(relative).suffix.casefold()
    if suffix not in {".docx", ".xlsx", ".xls", ".pptx", ".pdf"}:
        raise HTTPException(status_code=415, detail="Only Office documents and PDF files can use this preview")
    if root.startswith("ssh://"):
        raise HTTPException(status_code=400, detail="Windows Sandbox requires a local workspace file")
    job_id = uuid.uuid4().hex
    job_root, wsb, sandbox_exe = await asyncio.to_thread(
        _prepare_sandbox_preview_job, root, relative, suffix, job_id,
    )
    try:
        await asyncio.to_thread(
            subprocess.Popen, [sandbox_exe, str(wsb)], cwd=str(job_root),
            env={k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if os.environ.get(k)},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        await asyncio.to_thread(shutil.rmtree, job_root, True)
        raise HTTPException(status_code=503, detail=f"无法启动 Windows Sandbox：{exc}") from exc
    _sandbox_previews[job_id] = (job_root, asyncio.get_running_loop().time())
    _ensure_sandbox_preview_sweeper()
    return {"id": job_id, "status": "running", "message": "Windows Sandbox 已启动；渲染输出会在虚拟机内完成后回传。"}


@router.get("/api/workspace/sandbox/preview/{job_id}")
async def get_workspace_sandbox_preview(job_id: str) -> dict[str, Any]:
    record = _sandbox_previews.get(job_id)
    if not record:
        raise HTTPException(status_code=404, detail="Windows Sandbox preview job not found")
    job_root, started = record
    if asyncio.get_running_loop().time() - started > _SANDBOX_PREVIEW_TTL_S:
        _sandbox_previews.pop(job_id, None)
        await asyncio.to_thread(shutil.rmtree, job_root, True)
        raise HTTPException(status_code=504, detail="Windows Sandbox preview timed out; isolated child-process preview remains available")
    output = job_root / "output" / "result.json"
    result = await asyncio.to_thread(_read_sandbox_result, output)
    if result is None:
        return {"id": job_id, "status": "running"}
    try:
        if result.get("error"):
            raise HTTPException(status_code=422, detail=str(result["error"]))
        return {"id": job_id, "status": "complete", "html": result["html"], "mode": result.get("mode", "sandbox")}
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Windows Sandbox returned an unreadable result: {exc}") from exc
    finally:
        _sandbox_previews.pop(job_id, None)
        await asyncio.to_thread(shutil.rmtree, job_root, True)


def _history_checkpoint_manifest(store: Any, checkpoint_id: str) -> tuple[dict[str, Any], Path]:
    # The id comes from the query string and becomes a directory name; checkpoint ids are uuid4 hex.
    if not re.fullmatch(r"[0-9a-fA-F-]{32,36}", checkpoint_id):
        raise HTTPException(status_code=400, detail="invalid workspace version")
    manifest_path = store.storage_dir / checkpoint_id / "manifest.json"
    if not manifest_path.is_file():
        raise HTTPException(status_code=404, detail="Workspace version not found")
    try:
        return json.loads(manifest_path.read_text(encoding="utf-8")), manifest_path.parent
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Workspace version not found") from exc


async def _git_history(
    root: Path, relative: str,
) -> list[dict[str, Any]]:
    try:
        log_result = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(root), "log", "-20", "--format=%H%x09%cI", "--", relative],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if log_result.returncode:
        return []
    versions: list[dict[str, Any]] = []
    for line in log_result.stdout.splitlines():
        commit, _, created_at = line.partition("\t")
        if not commit or not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
            continue
        size = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(root), "cat-file", "-s", f"{commit}:{relative}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10, check=False,
        )
        versions.append({
            "id": f"git:{commit}", "run_id": None, "conversation_id": None,
            "created_at": created_at,
            "bytes": int(size.stdout) if size.returncode == 0 and size.stdout.strip().isdigit() else 0,
            "source": "git",
        })
    return versions


@router.get("/api/workspace/history")
async def workspace_history(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str,
) -> dict[str, Any]:
    orchestrator = _service("orchestrator", services)
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(status_code=400, detail="path escapes workspace root")
    normalized = relative.as_posix()
    versions: list[dict[str, Any]] = []
    if root.startswith("ssh://"):
        checkpoints = await ssh_workspaces.list_checkpoints(root)
        _host, remote_root = ssh_workspaces.parse_workspace(root)
        for item in checkpoints:
            entry = next((file for file in item.get("files", [])
                          if file.get("path") == normalized), None)
            if entry is None:
                continue
            size = 0
            if entry.get("exists"):
                with suppress(Exception):
                    raw = await ssh_workspaces.read_bytes(
                        _host, str(PurePosixPath(remote_root) / ".atlas-checkpoints"
                                   / item["id"] / "files" / normalized),
                    )
                    size = len(raw)
            versions.append({
                "id": f"checkpoint:{item['id']}", "run_id": item.get("run_id"),
                "conversation_id": None, "created_at": item.get("created_at", ""),
                "bytes": size, "source": "checkpoint",
            })
    else:
        base, _ = _server()._workspace_path(root, normalized)
        if orchestrator is not None:
            def _checkpoint_versions() -> list[dict[str, Any]]:
                rows: list[dict[str, Any]] = []
                store = orchestrator.checkpoints
                for item in store.list_checkpoints(str(base)):
                    manifest, snapshot = _history_checkpoint_manifest(store, item["id"])
                    entry = next((file for file in manifest.get("files", [])
                                  if file.get("path") == normalized and not file.get("directory")), None)
                    if entry is None:
                        continue
                    saved = snapshot / "files" / normalized
                    rows.append({
                        "id": f"checkpoint:{item['id']}",
                        "run_id": manifest.get("run_id"),
                        "conversation_id": manifest.get("conversation_id"),
                        "created_at": manifest.get("created_at", ""),
                        "bytes": saved.stat().st_size if entry.get("exists") and saved.is_file() else 0,
                        "source": "checkpoint",
                    })
                return rows

            versions.extend(await asyncio.to_thread(_checkpoint_versions))
        versions.extend(await _git_history(base, normalized))
    versions.sort(key=lambda item: item["created_at"], reverse=True)
    return {"versions": versions}


async def _history_bytes(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str, version: str,
) -> tuple[bytes, bool]:
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(status_code=400, detail="path escapes workspace root")
    path = relative.as_posix()
    orchestrator = _service("orchestrator", services)
    if version.startswith("checkpoint:"):
        checkpoint_id = version.removeprefix("checkpoint:")
        if root.startswith("ssh://"):
            host, remote_root = ssh_workspaces.parse_workspace(root)
            checkpoints = await ssh_workspaces.list_checkpoints(root)
            checkpoint = next((item for item in checkpoints if item["id"] == checkpoint_id), None)
            if checkpoint is None:
                raise HTTPException(status_code=404, detail="Workspace version not found")
            entry = next((file for file in checkpoint.get("files", [])
                          if file.get("path") == path), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="File is absent from this version")
            if not entry.get("exists"):
                return b"", False
            raw_path = str(PurePosixPath(remote_root) / ".atlas-checkpoints"
                           / checkpoint_id / "files" / path)
            return await ssh_workspaces.read_bytes(host, raw_path), True
        base, _ = _server()._workspace_path(root, path)
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Checkpoint service is unavailable")

        def _read_snapshot() -> tuple[bytes, bool]:
            manifest, snapshot = _history_checkpoint_manifest(
                orchestrator.checkpoints, checkpoint_id,
            )
            entry = next((file for file in manifest.get("files", [])
                          if file.get("path") == path and not file.get("directory")), None)
            if entry is None:
                raise HTTPException(status_code=404, detail="File is absent from this version")
            saved = snapshot / "files" / path
            return (saved.read_bytes() if entry.get("exists") and saved.is_file() else b""), bool(entry.get("exists"))

        return await asyncio.to_thread(_read_snapshot)
    if version.startswith("git:"):
        if root.startswith("ssh://"):
            raise HTTPException(status_code=404, detail="Git history is unavailable for SSH workspaces")
        commit = version.removeprefix("git:")
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
            raise HTTPException(status_code=400, detail="invalid git version")
        base, _ = _server()._workspace_path(root, path)
        result = await asyncio.to_thread(
            subprocess.run,
            ["git", "-C", str(base), "show", f"{commit}:{path}"],
            capture_output=True, timeout=10, check=False,
        )
        if result.returncode:
            return b"", False
        return result.stdout, True
    raise HTTPException(status_code=400, detail="invalid workspace version")


def _content_description(raw: bytes, path: str, exists: bool = True) -> dict[str, Any]:
    try:
        text = raw[:512 * 1024].decode("utf-8")
        binary = b"\x00" in raw[:512 * 1024]
    except UnicodeDecodeError:
        text, binary = "", True
    return {
        "path": path, "content": "" if binary or not exists else text,
        "truncated": len(raw) > 512 * 1024,
        "binary": binary or not exists,
    }


@router.get("/api/workspace/history/content")
async def workspace_history_content(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str, version: str,
) -> dict[str, Any]:
    raw, exists = await _history_bytes(services, root, path, version)
    return _content_description(raw, path, exists)


@router.get("/api/workspace/history/raw")
async def workspace_history_raw(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, path: str, version: str,
) -> Response:
    raw, _exists = await _history_bytes(services, root, path, version)
    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return Response(raw, media_type=media_type, headers=_OFFICE_SANDBOX_HEADERS)


@router.post("/api/workspace/history/restore")
async def restore_workspace_history(
    services: Annotated[AppServices, Depends(get_app_services)],
    request: Request,
) -> dict[str, Any]:
    orchestrator = _service("orchestrator", services)
    payload = await request.json()
    root, path, version = (
        str(payload.get("root", "")), str(payload.get("path", "")),
        str(payload.get("version", "")),
    )
    relative = Path(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise HTTPException(status_code=400, detail="path escapes workspace root")
    normalized = relative.as_posix()
    raw, exists = await _history_bytes(services, root, normalized, version)
    checkpoint_id = str(uuid.uuid4())
    if root.startswith("ssh://"):
        await ssh_workspaces.create_checkpoint(root, [normalized], checkpoint_id)
        host, remote_root = ssh_workspaces.parse_workspace(root)
        target = ssh_workspaces._remote_path(remote_root, normalized)
        if exists:
            await ssh_workspaces.write_bytes(host, target, raw)
        else:
            await ssh_workspaces.call_tool("local_file", {
                "action": "delete", "path": normalized,
            }, root, run_id=None)
    else:
        base, target = _server()._workspace_path(root, normalized)
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="Checkpoint service is unavailable")

        def _restore_local() -> str:
            checkpoint = orchestrator.checkpoints.create_checkpoint(
                base, [normalized], run_id=checkpoint_id,
            )
            restored_id = checkpoint["id"]
            if exists:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw)
            elif target.is_file():
                target.unlink()
            elif target.is_dir():
                raise HTTPException(status_code=409, detail="Cannot restore a file over a directory")
            return restored_id

        checkpoint_id = await asyncio.to_thread(_restore_local)
    return {"restored": True, "checkpoint_id": checkpoint_id}


_SCRIPTABLE_TYPES = {"text/html", "application/xhtml+xml", "image/svg+xml", "text/xml", "application/xml"}


def _is_subsequence(needle: str, haystack: str) -> bool:
    pos = 0
    for char in haystack.casefold():
        if pos < len(needle) and char == needle[pos]:
            pos += 1
    return pos == len(needle)


def _search_paths_without_git(
    base: Path, ignore_patterns: tuple[str, ...] = (),
) -> list[str]:
    """rglob + .gitignore fallback used when git is unavailable (worker-thread only)."""
    paths = [p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()]
    patterns = []
    for ignore_file in base.rglob(".gitignore"):
        if any(part in _server()._WORKSPACE_IGNORES for part in ignore_file.relative_to(base).parts[:-1]):
            continue
        try:
            patterns.extend((ignore_file.parent, line.strip()) for line in ignore_file.read_text("utf-8").splitlines()
                            if line.strip() and not line.lstrip().startswith("#"))
        except OSError:
            continue
    filtered = []
    for rel in paths:
        ignored = False
        rel_path = Path(rel)
        for ignore_dir, pattern in patterns:
            negated = pattern.startswith("!")
            value = pattern[1:] if negated else pattern
            target = (ignore_dir / value).relative_to(base).as_posix().lstrip("./")
            candidate = rel_path.as_posix()
            if (candidate == target or candidate.startswith(target.rstrip("/") + "/")
                    or ("/" not in value and fnmatch.fnmatch(rel_path.name, value))):
                ignored = not negated
        if not ignored:
            filtered.append(rel)
    if ignore_patterns:
        filtered = [
            rel for rel in filtered
            if not _watch_path_ignored(rel, Path(rel).name, ignore_patterns)
        ]
    return filtered


def _rank_search_hits(
    paths: list[str], needle: str, limit: int,
    ignore_patterns: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    ignores = _server()._WORKSPACE_IGNORES
    hits = []
    for rel in paths:
        parts = Path(rel).parts
        if any(part in ignores for part in parts):
            continue
        if ignore_patterns and _watch_path_ignored(rel, Path(rel).name, ignore_patterns):
            continue
        name = Path(rel).name
        candidate = name.casefold()
        if needle not in candidate and not _is_subsequence(needle, candidate):
            continue
        score = (0 if candidate.startswith(needle) else 1 if needle in candidate else 2,
                 len(candidate) - len(needle), rel.casefold())
        hits.append((score, {"path": Path(rel).as_posix(), "name": name, "type": "file"}))
    hits.sort(key=lambda row: row[0])
    return [item for _, item in hits[:limit]]


@router.get("/api/workspace/search")
async def workspace_search(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, q: str, limit: int = 50,
) -> dict[str, Any]:
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="limit must be between 1 and 200")
    needle = q.strip().casefold()
    if not needle:
        return {"files": []}
    # SSH roots have no local directory; checking them BEFORE _workspace_path
    # keeps the remote branch reachable (the old order resolved a local path
    # first and made the ssh branch dead code).
    if root.startswith("ssh://"):
        host, base = ssh_workspaces.parse_workspace(root)
        try:
            command = f"cd {shlex.quote(base)} && rg --files -g {shlex.quote('*' + needle + '*')} | head -n {limit}"
            output = await ssh_workspaces.run(host, command)
            files = [{"path": item, "name": PurePosixPath(item).name, "type": "file"}
                     for item in output.splitlines()]
            return {"files": files}
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    base, _ = await asyncio.to_thread(_server()._workspace_path, root)
    if not await asyncio.to_thread(base.is_dir):
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    try:
        listing = await asyncio.to_thread(
            subprocess.run,
            # Windows 默认按系统代码页解码，中文文件名会让读线程抛错、stdout 变成 None；
            # 固定 UTF-8 并关掉 quotepath，让 git 原样输出非 ASCII 路径。
            ["git", "-c", "core.quotepath=off", "-C", str(base), "ls-files", "--cached", "--others", "--exclude-standard"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        git_listing_ok = listing.returncode == 0 and listing.stdout is not None
        paths = listing.stdout.splitlines() if git_listing_ok else []
    except (OSError, subprocess.SubprocessError):
        git_listing_ok = False
        paths = []
    patterns = await asyncio.to_thread(_watch_ignore_patterns, base)
    if not git_listing_ok:
        paths = await asyncio.to_thread(_search_paths_without_git, base, patterns)
    return {"files": await asyncio.to_thread(
        _rank_search_hits, paths, needle, limit, patterns,
    )}


def _local_git_branch_root(root: str) -> Path:
    """Resolve a git workspace and confirm its ``.git`` entry on a worker thread."""
    base, _ = _server()._workspace_path(root)
    if not (base / ".git").exists():
        raise HTTPException(status_code=400, detail="workspace is not a git repository")
    return base


@router.get("/api/git/branches")
async def git_branches(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    if root.startswith("ssh://"):
        return await _remote_git_branches(root)
    base = await asyncio.to_thread(_local_git_branch_root, root)

    def _branches() -> tuple[str, list[str]]:
        worktrees = _server()._worktrees()
        current = worktrees._git(base, "branch", "--show-current")
        branches = worktrees._git(base, "branch", "--list", "--format=%(refname:short)").splitlines()
        return current, branches

    try:
        current, branches = await asyncio.to_thread(_branches)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"current": current, "branches": branches}


def _gh_json(root: Path, *args: str) -> dict[str, Any]:
    try:
        auth = subprocess.run(["gh", "auth", "status"], cwd=root, capture_output=True,
                             text=True, encoding="utf-8", errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=503, detail="GitHub CLI (gh) is unavailable") from exc
    if auth.returncode:
        raise HTTPException(status_code=503, detail="GitHub CLI is not authenticated")
    result = subprocess.run(["gh", *args], cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if result.returncode:
        raise HTTPException(status_code=502, detail=result.stderr.strip() or "gh command failed")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=502, detail="gh returned invalid JSON") from exc


def _pr_shape(data: dict[str, Any]) -> dict[str, Any]:
    checks = []
    for item in data.get("statusCheckRollup", []):
        checks.append({"name": item.get("name", ""),
                       "status": item.get("status", ""),
                       "conclusion": item.get("conclusion"),
                       "url": item.get("detailsUrl", "")})
    return {"number": data.get("number"), "title": data.get("title"),
            "url": data.get("url"), "state": data.get("state"),
            "draft": data.get("isDraft", False), "base": data.get("baseRefName"),
            "head": data.get("headRefName"), "checks": checks,
            "auto_merge": bool(data.get("autoMergeRequest")),
            "auto_merge_method": (data.get("autoMergeRequest") or {}).get("mergeMethod") if isinstance(data.get("autoMergeRequest"), dict) else None}


@router.get("/api/git/pr")
async def get_git_pr(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    base, _ = _server()._workspace_path(root)
    try:
        data = await asyncio.to_thread(
            _gh_json, base, "pr", "view", "--json",
            "number,title,url,state,isDraft,baseRefName,headRefName,statusCheckRollup,autoMergeRequest",
        )
    except HTTPException as exc:
        if exc.status_code == 502 and "no pull requests found" in str(exc.detail).lower():
            return {"pr": None}
        raise
    return {"pr": _pr_shape(data)}


@router.post("/api/git/pr")
async def create_git_pr(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    base, _ = _server()._workspace_path(str(req.get("root", "")))
    title, body = req.get("title"), req.get("body")
    if not isinstance(title, str) or not title.strip() or not isinstance(body, str):
        raise HTTPException(status_code=422, detail="title and body are required")
    base_branch = _validate_branch_name(req["base"], field="base branch") if req.get("base") else ""

    def _create() -> dict[str, Any]:
        try:
            auth = subprocess.run(["gh", "auth", "status"], cwd=base, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=15)
        except OSError as exc:
            raise HTTPException(status_code=503, detail="GitHub CLI (gh) is unavailable") from exc
        if auth.returncode:
            raise HTTPException(status_code=503, detail="GitHub CLI is not authenticated")
        pushed = subprocess.run(["git", "push", "-u", "origin", "HEAD"], cwd=base,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        if pushed.returncode:
            raise HTTPException(status_code=502, detail=pushed.stderr.strip())
        command = ["gh", "pr", "create", "--title", title, "--body", body]
        if base_branch:
            command.extend(["--base", base_branch])
        if req.get("draft") is True:
            command.append("--draft")
        created = subprocess.run(command, cwd=base, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=60)
        if created.returncode:
            raise HTTPException(status_code=502, detail=created.stderr.strip())
        result = _gh_json(base, "pr", "view", "--json",
                          "number,title,url,state,isDraft,baseRefName,headRefName,statusCheckRollup,autoMergeRequest")
        return {"pr": _pr_shape(result)}

    return await asyncio.to_thread(_create)


@router.post("/api/git/pr/auto-merge")
async def set_git_pr_auto_merge(
    services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any],
) -> dict[str, Any]:
    """Enable/disable GitHub's native auto-merge for the current PR."""
    base = await asyncio.to_thread(_git_workspace, str(req.get("root", "")))
    enabled = req.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=422, detail="enabled must be a boolean")
    method = str(req.get("method", "squash"))
    if method not in {"squash", "merge", "rebase"}:
        raise HTTPException(status_code=422, detail="method must be squash, merge or rebase")

    def _set() -> dict[str, Any]:
        command = ["gh", "pr", "merge", "--auto", f"--{method}"] if enabled else ["gh", "pr", "merge", "--disable-auto"]
        try:
            result = subprocess.run(command, cwd=base, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=503, detail="Unable to run gh pr merge") from exc
        if result.returncode:
            raise HTTPException(status_code=502, detail=result.stderr.strip() or "gh pr merge failed")
        data = _gh_json(base, "pr", "view", "--json", "autoMergeRequest")
        return {"enabled": bool(data.get("autoMergeRequest")),
                "auto_merge": data.get("autoMergeRequest"), "method": method}

    return await asyncio.to_thread(_set)


def _run_git_pr_wizard_sync(base: Path, req: dict[str, Any], base_branch: str) -> dict[str, Any]:
    """The wizard's blocking commit → push → create sequence (worker thread only)."""
    paths, message = req.get("paths"), req.get("message")
    title, body = req.get("title"), req.get("body")
    branch = req.get("branch")

    def run(args: list[str], phase: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
        try:
            result = subprocess.run(args, cwd=base, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=502, detail=f"{phase}失败：{exc}") from exc
        if result.returncode:
            raise HTTPException(status_code=502, detail=f"{phase}失败：{result.stderr.strip() or result.stdout.strip()}")
        return result

    status = run(["git", "status", "--porcelain", "--", *paths], "读取所选改动").stdout
    available = {line[3:].strip().strip('"') for line in status.splitlines() if len(line) >= 4}
    chosen = list(dict.fromkeys(paths))
    already_committed = False
    if any(p not in available for p in chosen):
        last_paths = set(run(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"], "检查上一提交").stdout.splitlines())
        last_message = run(["git", "log", "-1", "--format=%s"], "检查上一提交说明").stdout.strip()
        already_committed = all(p in last_paths for p in chosen) and last_message == message.strip()
        if not already_committed:
            raise HTTPException(status_code=409, detail="所选文件已不再是未提交改动，请刷新改动列表后重试。")
    current = run(["git", "branch", "--show-current"], "读取当前分支").stdout.strip()
    default = ""
    try:
        default = run(["git", "symbolic-ref", "refs/remotes/origin/HEAD"], "读取默认分支").stdout.strip().split("/", 2)[-1]
    except HTTPException:
        pass
    target = str(branch or current).strip()
    if not target:
        raise HTTPException(status_code=409, detail="当前处于 detached HEAD，请在向导中指定分支后重试。")
    if current == default or current in {"main", "master"} and not branch:
        target = str(branch or f"atlas/{__import__('datetime').datetime.now().strftime('%Y%m%d-%H%M%S')}").strip()
    _validate_branch_name(target, field="branch")
    if base_branch:
        _validate_branch_name(base_branch, field="base branch")
    if target != current:
        exists = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{target}"], cwd=base)
        run(["git", "switch", target] if exists.returncode == 0 else ["git", "switch", "-c", target], "切换/创建分支")
    if already_committed:
        commit = run(["git", "rev-parse", "--short", "HEAD"], "读取已完成提交")
    else:
        run(["git", "add", "--", *chosen], "暂存所选文件")
        commit = run(["git", "commit", "-m", message.strip()], "创建提交")
    run(["git", "push", "-u", "origin", "HEAD"], "推送分支")
    args = ["gh", "pr", "create", "--title", title.strip(), "--body", body]
    if base_branch:
        args.extend(["--base", base_branch])
    if req.get("draft") is True:
        args.append("--draft")
    try:
        existing = _gh_json(base, "pr", "view", "--json", "number,title,url,state,isDraft,baseRefName,headRefName,statusCheckRollup,autoMergeRequest")
    except HTTPException as exc:
        if exc.status_code != 502 or "no pull requests found" not in str(exc.detail).lower():
            raise
        run(args, "创建 PR", 60)
        existing = _gh_json(base, "pr", "view", "--json", "number,title,url,state,isDraft,baseRefName,headRefName,statusCheckRollup,autoMergeRequest")
    return {"commit": commit.stdout.strip().splitlines()[-1] if commit.stdout.strip() else "已提交", "branch": target, "pr": _pr_shape(existing)}


@router.post("/api/git/pr/wizard")
async def run_git_pr_wizard(
    services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any],
) -> dict[str, Any]:
    """Run the editable PR wizard's commit → push → create steps with phase-specific errors."""
    paths, message = req.get("paths"), req.get("message")
    title, body = req.get("title"), req.get("body")
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
        raise HTTPException(status_code=422, detail="至少选择一个要提交的文件。")
    if not isinstance(message, str) or not message.strip() or not isinstance(title, str) or not title.strip() or not isinstance(body, str):
        raise HTTPException(status_code=422, detail="提交说明、PR 标题和说明都必须先填写。")
    if req.get("branch"):
        _validate_branch_name(req["branch"], field="branch")
    base_branch = _validate_branch_name(req["base"], field="base branch") if req.get("base") else ""
    base = await asyncio.to_thread(_git_workspace, str(req.get("root", "")))
    return await asyncio.to_thread(_run_git_pr_wizard_sync, base, req, base_branch)


@router.post("/api/git/pr/draft")
async def draft_git_pr(
    services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any],
) -> dict[str, str]:
    base = await asyncio.to_thread(_git_workspace, str(req.get("root", "")))
    paths = req.get("paths")
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) for p in paths):
        raise HTTPException(status_code=422, detail="至少选择一个要提交的文件。")

    def _diff_text() -> str:
        diff = subprocess.run(["git", "diff", "--", *paths], cwd=base, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=30)
        staged = subprocess.run(["git", "diff", "--cached", "--", *paths], cwd=base, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=30)
        return (diff.stdout + "\n" + staged.stdout)[:18000]

    summary = await asyncio.to_thread(_diff_text)
    if not summary.strip():
        summary = "所选文件为新增文件；文件名：" + ", ".join(paths)
    model_mgr = services.model_mgr
    if model_mgr is None:
        from atlas import server as _atlas_server
        model_mgr = _atlas_server.model_mgr
    if model_mgr is None or model_mgr.model_router is None:
        raise HTTPException(status_code=503, detail="没有可用模型，无法生成提交说明；可手动填写后重试。")
    try:
        route = await model_mgr.model_router.resolve(model_mgr.current_model, "prompt_enhance")
        result = await model_mgr.model_router.complete(route, messages=[
            {"role": "system", "content": "根据 git diff 生成简洁的提交说明、PR 标题和 PR 描述。返回 JSON 对象，字段为 message、title、body。仅总结 diff 可证实的内容，不要添加事实。"},
            {"role": "user", "content": summary},
        ], max_tokens=1200, temperature=0.2, timeout=40)
        text = str(getattr(result, "text", "") or "").strip()
        data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        return {key: str(data.get(key, "")) for key in ("message", "title", "body")}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"模型生成失败：{exc}；可手动填写后重试。") from exc


@router.post("/api/git/commit-message")
async def generate_git_commit_message(
    services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any],
) -> dict[str, str]:
    """Generate a standalone commit subject from selected changes."""
    draft = await draft_git_pr(services, req)
    message = draft.get("message", "").strip()
    if not message:
        raise HTTPException(status_code=502, detail="模型没有返回提交说明；可手动填写后重试。")
    return {"message": message}


@router.get("/api/git/pr/checks/{check_name}/log")
async def git_pr_check_log(
    services: Annotated[AppServices, Depends(get_app_services)],
    check_name: str, root: str,
) -> dict[str, Any]:
    base, _ = _server()._workspace_path(root)

    def _failed_log() -> dict[str, Any]:
        checks = _gh_json(base, "pr", "checks", "--json", "name,state,link")
        match = next((item for item in checks if item.get("name") == check_name), None) \
            if isinstance(checks, list) else None
        if not match or str(match.get("state", "")).upper() not in {"FAILURE", "CANCELLED", "ERROR"}:
            raise HTTPException(status_code=404, detail="failed check not found")
        result = subprocess.run(["gh", "run", "view", str(match["link"]), "--log-failed"],
                                cwd=base, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if result.returncode:
            raise HTTPException(status_code=502, detail=result.stderr.strip())
        raw = result.stdout.encode("utf-8")[-65536:].decode("utf-8", errors="replace")
        return {"name": check_name, "log": raw}

    return await asyncio.to_thread(_failed_log)


def _git_workspace(root: str) -> Path:
    base, _ = _server()._workspace_path(root)
    result = subprocess.run(["git", "-C", str(base), "rev-parse", "--show-toplevel"],
                            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
    if result.returncode:
        raise HTTPException(status_code=400, detail="workspace is not a git repository")
    return base


def _git_run(base: Path, *args: str, timeout: int = 30) -> str:
    try:
        result = subprocess.run(["git", "-C", str(base), *args], capture_output=True, text=True,
                                encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=503, detail=f"Unable to run git: {exc}") from exc
    if result.returncode:
        raise HTTPException(status_code=409, detail=result.stderr.strip() or result.stdout.strip() or "git command failed")
    return result.stdout.strip()


def _git_status(base: Path) -> list[dict[str, str]]:
    raw = _git_run(base, "status", "--porcelain=v1", "--untracked-files=all")
    items = []
    for line in raw.splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        items.append({"path": path, "code": code})
    return items


@router.get("/api/git/workspace")
async def get_git_workspace(services: Annotated[AppServices, Depends(get_app_services)], root: str) -> dict[str, Any]:
    if root.startswith("ssh://"):
        return await _remote_git_workspace_snapshot(root)

    def _snapshot() -> dict[str, Any]:
        base = _git_workspace(root)
        return {"current": _git_run(base, "branch", "--show-current"),
                "branches": _git_run(base, "branch", "--list", "--format=%(refname:short)").splitlines(),
                "status": _git_status(base)}

    return await asyncio.to_thread(_snapshot)


@router.post("/api/git/branch")
async def update_git_branch(services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any]) -> dict[str, Any]:
    root = str(req.get("root", ""))
    name = req.get("name")
    create = req.get("create") is True
    if not isinstance(name, str) or not name.strip():
        raise HTTPException(status_code=422, detail="branch name is required")
    # Reject `-x` before it reaches `git switch` (which would parse it as an option).
    name = _validate_branch_name(name)
    if root.startswith("ssh://"):
        return await _remote_git_switch_branch(
            root, name=name, create=create,
            stage_changes=req.get("stage_changes") is True,
        )

    def _switch() -> dict[str, Any]:
        base = _git_workspace(root)
        _git_run(base, "check-ref-format", "--branch", name)
        if req.get("stage_changes") is True:
            dirty = [item["path"] for item in _git_status(base)]
            if dirty:
                _git_run(base, "add", "--", *dirty, timeout=60)
        _git_run(base, "switch", *( ["-c", name] if create else [name] ), timeout=60)
        return {"current": _git_run(base, "branch", "--show-current"),
                "branches": _git_run(base, "branch", "--list", "--format=%(refname:short)").splitlines(),
                "status": _git_status(base)}

    snapshot = await asyncio.to_thread(_switch)
    conversation_id = req.get("conversation_id")
    if isinstance(conversation_id, str) and conversation_id:
        memory = _service("memory", services)
        if memory is not None:
            conversation = await memory.get_conversation(conversation_id)
            if conversation and conversation.get("worktree_path"):
                workspace, _ = await asyncio.to_thread(_server()._workspace_path, root)
                conversation_root, _ = await asyncio.to_thread(
                    _server()._workspace_path, str(conversation["worktree_path"]),
                )
                if await asyncio.to_thread(_same_local_workspace, workspace, conversation_root):
                    await memory.update_conversation(conversation_id, worktree_branch=name)
    return snapshot


@router.post("/api/git/commit")
async def commit_git_changes(services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any]) -> dict[str, Any]:
    root = str(req.get("root", ""))
    message = req.get("message")
    paths = req.get("paths")
    if not isinstance(message, str) or not message.strip():
        raise HTTPException(status_code=422, detail="commit message is required")
    if not isinstance(paths, list) or not paths or any(not isinstance(path, str) for path in paths):
        raise HTTPException(status_code=422, detail="select at least one changed file")
    selected = list(dict.fromkeys(paths))
    if root.startswith("ssh://"):
        return await _remote_git_commit(root, message.strip(), selected)

    def _commit() -> dict[str, Any]:
        base = _git_workspace(root)
        available = {item["path"] for item in _git_status(base)}
        if not set(selected).issubset(available):
            raise HTTPException(status_code=409, detail="selected files changed; refresh Git status and try again")
        _git_run(base, "add", "--", *selected, timeout=60)
        _git_run(base, "commit", "-m", message.strip(), timeout=120)
        return {"commit": _git_run(base, "rev-parse", "--short", "HEAD"), "status": _git_status(base)}

    return await asyncio.to_thread(_commit)


@router.post("/api/git/push")
async def push_git_branch(services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any]) -> dict[str, Any]:
    remote_root = str(req.get("root", ""))
    if remote_root.startswith("ssh://"):
        return await _remote_git_push(remote_root)
    def _push() -> dict[str, Any]:
        base = _git_workspace(str(req.get("root", "")))
        branch = _git_run(base, "branch", "--show-current")
        if not branch:
            raise HTTPException(status_code=409, detail="cannot push a detached HEAD")
        _git_run(base, "push", "-u", "origin", "HEAD", timeout=120)
        return {"pushed": branch, "status": _git_status(base)}

    return await asyncio.to_thread(_push)


@router.get("/api/git/history")
async def get_git_history(
    services: Annotated[AppServices, Depends(get_app_services)], root: str,
    limit: int = Query(default=80, ge=1, le=200), skip: int = Query(default=0, ge=0, le=1000000),
    source: str = Query(default="all", pattern="^(all|current)$"),
) -> dict[str, Any]:
    if root.startswith("ssh://"):
        return await _remote_git_history(root, limit=limit, skip=skip, source=source)
    def _history() -> dict[str, Any]:
        base = _git_workspace(root)
        requested = limit + 1
        refs = ["--all"] if source == "all" else []
        graph = _git_run(base, "log", "--graph", "--decorate", *refs, "--date-order", "--oneline", f"-n{requested}", f"--skip={skip}")
        formatted = _git_run(base, "log", *refs, "--date-order", "--format=%H%x1f%P%x1f%s%x1f%an%x1f%ad", "--date=short", f"-n{requested}", f"--skip={skip}")
        commits = []
        for line in formatted.splitlines():
            fields = line.split("\x1f", 4)
            if len(fields) == 5:
                commits.append({"hash": fields[0], "parents": fields[1].split(), "subject": fields[2], "author": fields[3], "date": fields[4]})
        has_more = len(commits) > limit
        commits = commits[:limit]
        nodes = _parse_git_graph(graph.splitlines(), commits)
        return {"graph": graph.splitlines(), "commits": commits, "nodes": nodes, "skip": skip, "limit": limit, "has_more": has_more, "source": source}

    return await asyncio.to_thread(_history)


def _parse_git_graph(lines: list[str], commits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map git's ASCII graph lanes to full commit records for clickable nodes."""
    import re

    by_prefix = {str(item["hash"])[:12]: item for item in commits if item.get("hash")}
    nodes: list[dict[str, Any]] = []
    pattern = re.compile(r"^([ |/\\*]+?)\s+([0-9a-f]{7,40})\s+(.*)$")
    for line in lines:
        match = pattern.match(line)
        if not match:
            continue
        short_hash = match.group(2)
        commit = next((item for prefix, item in by_prefix.items() if prefix.startswith(short_hash)), None)
        if commit is None:
            continue
        graph_prefix = match.group(1)
        nodes.append({
            "hash": str(commit["hash"]),
            "parents": list(commit.get("parents") or []),
            "subject": str(commit.get("subject") or match.group(3)),
            "author": str(commit.get("author") or ""),
            "date": str(commit.get("date") or ""),
            "row": len(nodes),
            "column": graph_prefix.rindex("*"),
            "topology": line,
        })
    return nodes


@router.get("/api/git/commit/{commit_hash}")
async def get_git_commit_detail(
    services: Annotated[AppServices, Depends(get_app_services)],
    commit_hash: str,
    root: str = Query(),
) -> dict[str, Any]:
    def _detail() -> dict[str, Any]:
        return _git_commit_detail(_git_workspace(root), commit_hash)

    return await asyncio.to_thread(_detail)


def _git_commit_detail(base: Path, commit_hash: str) -> dict[str, Any]:
    import re

    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit_hash):
        raise HTTPException(status_code=400, detail="invalid commit hash")
    resolved = _git_run(base, "rev-parse", "--verify", f"{commit_hash}^{{commit}}")
    raw = _git_run(
        base, "show", "-s", "--date=iso-strict",
        "--format=%H%x1f%P%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%ad%x1f%cI%x1f%D%x1f%s%x1f%b%x1fU44END",
        resolved,
    )
    fields = raw.split("\x1f", 11)
    if len(fields) != 12 or fields[11] != "U44END":
        raise HTTPException(status_code=502, detail="git returned incomplete commit metadata")
    patch = _git_run(base, "show", "-m", "--format=", "--stat", "--patch", "--no-ext-diff", resolved, timeout=60)
    truncated = len(patch) > 200_000
    if truncated:
        patch = patch[:200_000] + "\n\n[diff truncated at 200,000 characters]"
    return {
        "hash": fields[0], "parents": fields[1].split(),
        "author": fields[2], "author_email": fields[3],
        "committer": fields[4], "committer_email": fields[5],
        "author_date": fields[6], "commit_date": fields[7],
        "decorations": fields[8], "subject": fields[9], "body": fields[10],
        "changes": patch, "changes_truncated": truncated,
    }


def _pr_timeline(base: Path) -> list[dict[str, str]]:
    data = _gh_json(base, "pr", "view", "--json", "number")
    repository = _gh_json(base, "repo", "view", "--json", "nameWithOwner")
    number = data.get("number")
    name = repository.get("nameWithOwner")
    if not number or not isinstance(name, str) or "/" not in name:
        raise HTTPException(status_code=502, detail="Unable to identify the current pull request repository")
    raw_items = _gh_json(base, "api", "--paginate", "--slurp", f"repos/{name}/issues/{number}/timeline")
    if not isinstance(raw_items, list):
        raise HTTPException(status_code=502, detail="GitHub returned an invalid pull request timeline")
    if raw_items and all(isinstance(page, list) for page in raw_items):
        raw_items = [event for page in raw_items for event in page]
    items: list[dict[str, str]] = []
    for event in raw_items:
        if not isinstance(event, dict):
            continue
        actor = event.get("actor") or event.get("user") or {}
        commit = event.get("commit") or {}
        commit_author = commit.get("author") or {}
        body = event.get("body") or commit.get("message") or ""
        if not body:
            event_name = str(event.get("event", "activity")).replace("_", " ")
            label = event.get("label") or {}
            body = f"{event_name}: {label.get('name')}" if label else event_name
        timestamp = event.get("created_at") or event.get("submitted_at") or commit_author.get("date") or ""
        url = event.get("html_url") or event.get("url") or ""
        item_id = event.get("id") or event.get("node_id") or event.get("commit_id") or url or f"{timestamp}-{len(items)}"
        items.append({"id": str(item_id), "kind": str(event.get("event") or event.get("state") or "activity"),
                      "author": str(actor.get("login") or commit_author.get("name") or "GitHub"),
                      "body": str(body), "created_at": str(timestamp), "url": str(url)})
    return sorted(items, key=lambda item: item["created_at"])


@router.get("/api/git/pr/timeline")
async def get_git_pr_timeline(services: Annotated[AppServices, Depends(get_app_services)], root: str) -> dict[str, Any]:
    def _timeline() -> dict[str, Any]:
        return {"items": _pr_timeline(_git_workspace(root))}

    return await asyncio.to_thread(_timeline)


@router.post("/api/git/pr/comment")
async def comment_git_pr(services: Annotated[AppServices, Depends(get_app_services)], req: dict[str, Any]) -> dict[str, Any]:
    base = await asyncio.to_thread(_git_workspace, str(req.get("root", "")))
    body = req.get("body")
    if not isinstance(body, str) or not body.strip():
        raise HTTPException(status_code=422, detail="comment body is required")

    def _comment() -> dict[str, Any]:
        try:
            result = subprocess.run(["gh", "pr", "comment", "--body", body.strip()], cwd=base,
                                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        except (OSError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=503, detail=f"Unable to run gh: {exc}") from exc
        if result.returncode:
            raise HTTPException(status_code=502, detail=result.stderr.strip() or "gh pr comment failed")
        return {"ok": True, "items": _pr_timeline(base)}

    return await asyncio.to_thread(_comment)


@router.get("/api/ssh/hosts")
async def ssh_hosts(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    return {"hosts": ssh_workspaces.hosts()}


@router.post("/api/ssh/test")
async def ssh_test(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    host = str(req.get("host", "")).strip()
    if not host or not any(item["alias"] == host for item in ssh_workspaces.hosts()):
        raise HTTPException(status_code=400, detail="unknown SSH host alias")
    return await ssh_workspaces.test(host)


def _same_local_workspace(left: Path, right: Path) -> bool:
    """Compare two local workspace paths by resolved, case-normalized spelling."""
    return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))


def _conversation_workspace(value: str) -> Path:
    """Validate a conversation's workspace directory on a worker thread."""
    workspace = Path(value).expanduser().resolve()
    if not workspace.is_dir():
        raise HTTPException(status_code=409, detail="Conversation workspace is missing")
    if not (workspace / ".git").exists():
        raise HTTPException(status_code=409, detail="Workspace is not a git repository")
    return workspace


def _resolved_path(value: str) -> Path:
    return Path(value).expanduser().resolve()


@router.post("/api/conversations/{conversation_id}/worktree")
async def create_conversation_worktree(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str, req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create this conversation's branch/worktree and move it there, once.

    The conversation is the single owner: a second create is a conflict, never a
    second checkout. If recording the new path fails, the just-created worktree
    is removed so the conversation cannot point at an unowned tree.
    """
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.get("worktree_path"):
        raise HTTPException(status_code=409, detail="Conversation already has a worktree")
    workspace_value = str(conv.get("workspace") or "").strip()
    if not workspace_value:
        raise HTTPException(status_code=409, detail="Conversation has no workspace")
    workspace = await asyncio.to_thread(_conversation_workspace, workspace_value)
    payload = req or {}
    name = str(payload.get("name") or "").strip() or None
    base_branch = str(payload.get("base_branch") or "").strip() or None
    async with _worktree_create_lock:
        conv = await memory.get_conversation(conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        if conv.get("worktree_path"):
            raise HTTPException(status_code=409, detail="Conversation already has a worktree")
        try:
            info = await asyncio.to_thread(
                _server()._worktrees().create, workspace, conversation_id, base_branch, name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        try:
            recorded = await memory.update_conversation(
                conversation_id,
                workspace=info["worktree_path"],
                worktree_path=info["worktree_path"],
                worktree_branch=info["worktree_branch"],
                base_branch=info["base_branch"],
            )
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError):
            recorded = False
        if not recorded:
            try:
                await asyncio.to_thread(
                    _server()._worktrees().remove, workspace,
                    Path(info["worktree_path"]), info["worktree_branch"], True, False,
                )
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, ImportError):
                log.warning("worktree.rollback_failed", conversation_id=conversation_id)
            raise HTTPException(
                status_code=500,
                detail="Conversation worktree was created but could not be recorded; it has been removed.",
            )
    return {**info, "workspace": info["worktree_path"]}


@router.get("/api/conversations/{conversation_id}/worktree")
async def conversation_worktree(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str,
) -> dict[str, Any]:
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv or not conv.get("worktree_path"):
        raise HTTPException(status_code=404, detail="Conversation worktree not found")
    try:
        return await asyncio.to_thread(
            _server()._worktrees().status, Path(conv["workspace"]), Path(conv["worktree_path"]),
            conv["worktree_branch"], conv["base_branch"],
        )
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/conversations/{conversation_id}/worktree/merge")
async def merge_conversation_worktree(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str, req: dict[str, Any],
) -> dict[str, str]:
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv or not conv.get("worktree_path"):
        raise HTTPException(status_code=404, detail="Conversation worktree not found")
    try:
        await asyncio.to_thread(
            _server()._worktrees().merge, Path(conv["workspace"]), Path(conv["worktree_path"]),
            conv["worktree_branch"], conv["base_branch"],
            str(req.get("strategy", "merge")), req.get("message"),
        )
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail={"conflicts": str(exc).splitlines()}) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"status": "merged"}


@router.post("/api/conversations/{conversation_id}/worktree/sync")
async def sync_conversation_worktree(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str, req: dict[str, Any],
) -> dict[str, Any]:
    """Fetch and integrate the recorded base branch into this conversation worktree."""
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv or not conv.get("worktree_path"):
        raise HTTPException(status_code=404, detail="Conversation worktree not found")
    root = await asyncio.to_thread(_resolved_path, str(conv["worktree_path"]))
    strategy = str(req.get("strategy", "merge"))
    if strategy not in {"merge", "rebase"}:
        raise HTTPException(status_code=400, detail="strategy must be merge or rebase")
    branch = str(conv.get("base_branch") or "")
    if not branch:
        raise HTTPException(status_code=409, detail="This worktree has no recorded base branch")
    # A stored/derived base branch must not become a git option in `rebase <target>`.
    branch = _validate_branch_name(branch, field="base branch")

    def _sync() -> dict[str, Any]:
        def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
            result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=120, check=False)
            if check and result.returncode:
                raise RuntimeError((result.stderr or result.stdout or "git command failed").strip())
            return result

        try:
            status = git("status", "--porcelain").stdout
            dirty = bool(status.strip())
            if dirty:
                raise HTTPException(status_code=409, detail={"message": "Worktree has uncommitted changes; commit or stash them before syncing.", "dirty": True})
            git("fetch", "--all", "--prune")
            remote = git("config", "--get", "branch." + branch + ".remote", check=False).stdout.strip()
            if remote:
                target = f"{remote}/{branch}"
            else:
                target = branch
            _validate_branch_name(target, field="base branch")
            if git("rev-parse", "--verify", target, check=False).returncode:
                raise HTTPException(status_code=409, detail=f"Fetched base ref was not found: {target}")
            result = git(strategy, target, check=False)
            if result.returncode:
                conflicts = git("diff", "--name-only", "--diff-filter=U", check=False).stdout.splitlines()
                raise HTTPException(status_code=409, detail={"message": (result.stderr or result.stdout).strip(),
                                                             "conflicts": conflicts, "operation": strategy})
            return {"status": "synced", "strategy": strategy, "base": target,
                    "commit": git("rev-parse", "--short", "HEAD").stdout.strip()}
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail="Git sync timed out") from exc
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    return await asyncio.to_thread(_sync)


@router.post("/api/conversations/{conversation_id}/worktree/sync/{action}")
async def resolve_worktree_sync(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str, action: str,
) -> dict[str, Any]:
    """Continue or abort an in-progress merge/rebase after conflict resolution."""
    if action not in {"continue", "abort"}:
        raise HTTPException(status_code=404, detail="Unknown sync action")
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv or not conv.get("worktree_path"):
        raise HTTPException(status_code=404, detail="Conversation worktree not found")
    worktree = str(conv["worktree_path"])

    def _resolve() -> dict[str, Any]:
        def git_path(name: str) -> Path | None:
            probe = subprocess.run(["git", "rev-parse", "--git-path", name], cwd=worktree,
                                   capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
            if probe.returncode:
                return None
            value = Path(probe.stdout.strip())
            return value if value.is_absolute() else Path(worktree) / value

        rebasing = any(path and path.exists() for path in (git_path("rebase-merge"), git_path("rebase-apply")))
        merging = bool(git_path("MERGE_HEAD") and git_path("MERGE_HEAD").exists())
        if not (rebasing or merging):
            raise HTTPException(status_code=409, detail="No merge or rebase is in progress")
        args = (["git", "rebase", "--continue"] if rebasing else ["git", "merge", "--continue"]) if action == "continue" else (
            ["git", "rebase", "--abort"] if rebasing else ["git", "merge", "--abort"])
        env = {**os.environ, "GIT_EDITOR": "true"} if action == "continue" else None
        result = subprocess.run(args, cwd=worktree, capture_output=True, text=True,
                                encoding="utf-8", errors="replace", env=env, timeout=120, check=False)
        if result.returncode:
            conflicts = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"], cwd=worktree,
                                       capture_output=True, text=True, encoding="utf-8", errors="replace", check=False).stdout.splitlines()
            raise HTTPException(status_code=409, detail={"message": (result.stderr or result.stdout).strip(), "conflicts": conflicts})
        return {"status": "continued" if action == "continue" else "aborted"}

    return await asyncio.to_thread(_resolve)


@router.delete("/api/conversations/{conversation_id}/worktree")
async def delete_conversation_worktree(
    services: Annotated[AppServices, Depends(get_app_services)],
    conversation_id: str, keep_branch: bool = False, force: bool = False,
) -> dict[str, str]:
    memory = _service("memory", services)
    assert memory is not None
    conv = await memory.get_conversation(conversation_id)
    if not conv or not conv.get("worktree_path"):
        raise HTTPException(status_code=404, detail="Conversation worktree not found")
    try:
        await asyncio.to_thread(
            _server()._worktrees().remove, Path(conv["workspace"]), Path(conv["worktree_path"]),
            conv["worktree_branch"], force=force, keep_branch=keep_branch,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # C6:worktree 删除成功后，顺手关掉服务于该目录的 LSP 进程（尽力而为）。
    try:
        from atlas.lsp import release_workspace

        await asyncio.to_thread(release_workspace, str(conv["worktree_path"]))
    except (ImportError, OSError, RuntimeError) as exc:
        log.debug("lsp.workspace_release_failed", path=str(conv["worktree_path"]), error=str(exc))
    await memory.update_conversation(conversation_id, worktree_path="", worktree_branch="", base_branch="")
    return {"status": "removed"}


@router.get("/api/workspace/rules")
async def workspace_rules(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    return await collect_workspace_rules(root)


def _local_workspace_rule_files(
    base: Path, rule_files: tuple[str, ...], notes_bound: Callable[[str], str],
) -> list[dict[str, Any]]:
    """Enumerate and read the local workspace rule files on a worker thread."""
    candidates = [base / name for name in rule_files]
    for directory, pattern in (
        (".atlas/agents", "*.md"), (".claude/agents", "*.md"),
        (".opencode/agent", "*.md"), (".opencode/agents", "*.md"),
        (".codex/agents", "*.toml"), (".github/agents", "*.agent.md"),
    ):
        candidates.extend(sorted((base / directory).glob(pattern))[:20])
    candidates = list(dict.fromkeys(candidates))
    candidates.append(Path.home() / ".atlas" / "AGENTS.md")
    files = []
    for item in candidates:
        if not item.is_file():
            continue
        raw = item.read_bytes()
        content = raw[:65536].decode("utf-8", errors="replace")
        if item.name == "NOTES.md" and item.parent.name == ".atlas":
            content = notes_bound(content)
        files.append({"path": str(item.resolve()), "bytes": len(raw),
                      "content": content,
                      "truncated": len(raw) > 65536})
    return files


async def collect_workspace_rules(root: str) -> dict[str, Any]:
    if root.startswith("ssh://"):
        host, base = ssh_workspaces.parse_workspace(root)
        files = []
        for name in _server()._RULE_FILES:
            path = str(PurePosixPath(base) / name)
            try:
                raw = await ssh_workspaces.read_bytes(host, path)
            except Exception:  # noqa: BLE001 — async SSH/SFTP transports use provider-specific errors
                log.exception("workspace.rules_ssh_read_failed", host=host, path=path)
                continue
            files.append({"path": path, "bytes": len(raw),
                          "content": raw[:65536].decode("utf-8", errors="replace"),
                          "truncated": len(raw) > 65536})
        return {"root": root, "files": files}
    base, _ = await asyncio.to_thread(_server()._workspace_path, root)
    files = await asyncio.to_thread(
        _local_workspace_rule_files, base, tuple(_server()._RULE_FILES),
        _server()._bounded_project_notes,
    )
    return {"root": str(base), "files": files}


def _workspace_notes_state(root: str) -> tuple[str, Path, bool]:
    """Resolve the notes target and trust key on a worker thread."""
    base, _ = _server()._workspace_path(root)
    root_key = str(base.resolve())
    path = base / ".atlas" / "NOTES.md"
    return root_key, path, path.is_file()


def _workspace_trusted(root_key: str) -> bool:
    """Read the trust manifest on a worker thread (its JSON read is blocking)."""
    return bool(_server()._workspace_trust().get(root_key, False))


@router.get("/api/workspace/notes")
async def get_workspace_notes(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str,
) -> dict[str, Any]:
    root_key, path, exists = await asyncio.to_thread(_workspace_notes_state, root)
    if not await asyncio.to_thread(_workspace_trusted, root_key):
        raise HTTPException(status_code=403, detail="Workspace is not trusted")
    if not exists:
        return {"root": root_key, "content": ""}
    return {"root": root_key, "content": (await asyncio.to_thread(path.read_text, encoding="utf-8"))[:65536]}


@router.put("/api/workspace/notes")
async def put_workspace_notes(
    services: Annotated[AppServices, Depends(get_app_services)],
    req: dict[str, Any],
) -> dict[str, Any]:
    root = str(req.get("root", ""))
    content = req.get("content")
    if not isinstance(content, str) or len(content.encode("utf-8")) > 65536:
        raise HTTPException(status_code=422, detail="content must be a string up to 64 KiB")
    root_key, path, _exists = await asyncio.to_thread(_workspace_notes_state, root)
    if not await asyncio.to_thread(_workspace_trusted, root_key):
        raise HTTPException(status_code=403, detail="Workspace is not trusted")
    await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread(path.write_text, content, encoding="utf-8")
    return {"root": root_key, "bytes": len(content.encode("utf-8"))}


@router.get("/api/checkpoints")
async def list_checkpoints(
    services: Annotated[AppServices, Depends(get_app_services)],
    run_id: str | None = None, workspace: str | None = None,
) -> list[dict[str, Any]]:
    orchestrator = _service("orchestrator", services)
    orchestrator = services.orchestrator
    if orchestrator is None:
        from atlas import server as _atlas_server

        orchestrator = _atlas_server.orchestrator
    assert orchestrator is not None
    if workspace and workspace.startswith("ssh://"):
        return await ssh_workspaces.list_checkpoints(workspace, run_id=run_id)
    items = await asyncio.to_thread(orchestrator.checkpoints.list_checkpoints, workspace, run_id=run_id)
    return [{key: item[key] for key in
             ("id", "workspace", "created_at", "run_id", "files")} for item in items]


_CHECKPOINT_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _checkpoint_store(services: AppServices) -> Any:
    """Resolve the injected checkpoint store; 503 when the build has none."""
    orchestrator = getattr(services, "orchestrator", None)
    if orchestrator is None:
        try:
            from atlas import server as _atlas_server

            orchestrator = _atlas_server.orchestrator
        except (ImportError, AttributeError):
            orchestrator = None
    store = getattr(orchestrator, "checkpoints", None)
    if store is None:
        raise HTTPException(status_code=503, detail="Checkpoint store is not wired in this build")
    return store


def _checkpoint_id(value: str) -> str:
    if not _CHECKPOINT_ID_PATTERN.fullmatch(value):
        raise HTTPException(status_code=422, detail="invalid checkpoint id")
    return value


class CheckpointCreateRequest(BaseModel):
    workspace: str
    paths: list[str]
    run_id: str | None = None
    conversation_id: str | None = None


@router.post("/api/checkpoints", status_code=201)
async def create_checkpoint_api(
    services: Annotated[AppServices, Depends(get_app_services)],
    payload: CheckpointCreateRequest,
) -> dict[str, Any]:
    """Create an explicit checkpoint for selected workspace paths (ZCode create)."""
    workspace = payload.workspace.strip()
    if not workspace:
        raise HTTPException(status_code=422, detail="workspace is required")
    if not payload.paths:
        raise HTTPException(status_code=422, detail="at least one path is required")
    if len(payload.paths) > 500:
        raise HTTPException(status_code=413, detail="一次最多快照 500 个路径")
    paths = [relative.as_posix() for relative in (
        _normalized_workspace_relative(raw) for raw in payload.paths
    )]
    run_id = payload.run_id
    if run_id is not None and not _CHECKPOINT_ID_PATTERN.fullmatch(run_id):
        raise HTTPException(status_code=422, detail="invalid run_id")
    if workspace.startswith("ssh://"):
        try:
            item = await ssh_workspaces.create_checkpoint(
                workspace, paths, run_id or uuid.uuid4().hex,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 检查点创建失败：{exc}") from exc
        return {"id": item.get("id"), "workspace": workspace,
                "created_at": item.get("created_at"), "run_id": item.get("run_id"),
                "files": item.get("files", [])}
    store = _checkpoint_store(services)
    base, _ = await asyncio.to_thread(_server()._workspace_path, workspace)
    if not await asyncio.to_thread(base.is_dir):
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    try:
        manifest = await asyncio.to_thread(
            store.create_checkpoint, base, paths,
            run_id=run_id, conversation_id=payload.conversation_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return manifest


@router.get("/api/checkpoints/{checkpoint_id}/diff")
async def diff_checkpoint_api(
    services: Annotated[AppServices, Depends(get_app_services)],
    checkpoint_id: str, workspace: str | None = None,
) -> dict[str, Any]:
    """Compare one checkpoint's bytes with the workspace's current files."""
    _checkpoint_id(checkpoint_id)
    if workspace and workspace.startswith("ssh://"):
        try:
            return await ssh_workspaces.diff_checkpoint(workspace, checkpoint_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 检查点对比失败：{exc}") from exc
    store = _checkpoint_store(services)
    try:
        return await asyncio.to_thread(store.diff_checkpoint, checkpoint_id, workspace)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Checkpoint not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/api/checkpoints/{checkpoint_id}/restore")
async def restore_checkpoint_api(
    services: Annotated[AppServices, Depends(get_app_services)],
    checkpoint_id: str,
    req: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Restore one checkpoint; ``workspace`` scopes a remote restore."""
    _checkpoint_id(checkpoint_id)
    workspace = req.get("workspace") if isinstance(req, dict) else None
    if workspace is not None and not isinstance(workspace, str):
        raise HTTPException(status_code=422, detail="workspace must be a string")
    if workspace and workspace.startswith("ssh://"):
        try:
            return await ssh_workspaces.restore_checkpoint(workspace, checkpoint_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 检查点恢复失败：{exc}") from exc
    store = _checkpoint_store(services)
    try:
        return await asyncio.to_thread(store.restore_checkpoint, checkpoint_id, workspace)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="Checkpoint not found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/api/checkpoints/{checkpoint_id}")
async def delete_checkpoint_api(
    services: Annotated[AppServices, Depends(get_app_services)],
    checkpoint_id: str, workspace: str | None = None,
) -> dict[str, Any]:
    """Delete one checkpoint (ZCode delete); unknown ids answer 404."""
    _checkpoint_id(checkpoint_id)
    if workspace and workspace.startswith("ssh://"):
        try:
            return await ssh_workspaces.delete_checkpoint(workspace, checkpoint_id)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"SSH 检查点删除失败：{exc}") from exc
    store = _checkpoint_store(services)
    try:
        deleted = await asyncio.to_thread(store.delete_checkpoint, checkpoint_id, workspace)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    return {"id": checkpoint_id, "deleted": True}


_RUN_HUNK_REVIEW_MAX_BYTES = 256 * 1024


def _run_hunk_review_path(run_id: str) -> Path:
    data_root = Path(DATA_ROOT).expanduser().resolve()
    data_directory = data_root / "data"
    directory = data_directory / "run-hunk-reviews"
    if data_directory.is_symlink() or directory.is_symlink():
        raise HTTPException(status_code=409, detail="Hunk review storage directory cannot be a symlink")
    try:
        directory = directory.resolve()
        directory.relative_to(data_root)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Hunk review storage escapes ATLAS_DATA_DIR") from exc
    return directory / (hashlib.sha256(run_id.encode("utf-8")).hexdigest() + ".json")


def _read_run_hunk_reviews(run_id: str) -> list[dict[str, str]]:
    path = _run_hunk_review_path(run_id)
    if path.is_symlink():
        raise HTTPException(status_code=409, detail="Hunk review storage file cannot be a symlink")
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not read hunk review state") from exc
    if len(raw) > _RUN_HUNK_REVIEW_MAX_BYTES:
        raise HTTPException(status_code=500, detail="Stored hunk review state exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=500, detail="Stored hunk review state is invalid") from exc
    if not isinstance(payload, dict) or payload.get("run_id") != run_id or not isinstance(payload.get("reviews"), list):
        raise HTTPException(status_code=500, detail="Stored hunk review identity mismatch")
    reviews = payload["reviews"]
    if any(not isinstance(item, dict) for item in reviews):
        raise HTTPException(status_code=500, detail="Stored hunk review entry is invalid")
    return reviews


def _write_run_hunk_review(run_id: str, hunk_id: str, diff_hash: str, action: str) -> None:
    # Reviews are only valid for the exact diff generation. A rejected hunk
    # changes that diff, so older decisions cannot be safely applied afterward.
    reviews = [item for item in _read_run_hunk_reviews(run_id) if item.get("diff_hash") == diff_hash]
    record = {"hunk_id": hunk_id, "diff_hash": diff_hash, "status": "accepted" if action == "accept" else "rejected"}
    reviews = [item for item in reviews if not (
        item.get("hunk_id") == hunk_id and item.get("diff_hash") == diff_hash
    )]
    reviews.append(record)
    raw = json.dumps({"run_id": run_id, "reviews": reviews}, ensure_ascii=False,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(raw) > _RUN_HUNK_REVIEW_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Hunk review history exceeds 256 KiB")
    path = _run_hunk_review_path(run_id)
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="wb", prefix=f".{path.stem}.", suffix=".tmp",
                                         dir=path.parent, delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(raw)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        try:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Could not save hunk review state") from exc


def _change_hunks(run_id: str, item: dict[str, Any], review_lookup: dict[tuple[str, str], str]) -> tuple[str, list[dict[str, Any]]]:
    diff = str(item.get("diff", ""))
    diff_hash = hashlib.sha256(diff.encode("utf-8")).hexdigest()
    root = str(item.get("root") or item.get("workspace") or "")
    relative_path = str(item.get("relative_path") or item.get("path") or "")
    hunks: list[dict[str, Any]] = []
    matches = list(re.finditer(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@.*$", diff, re.MULTILINE))
    for index, match in enumerate(matches):
        old_start, old_count = int(match.group(1)), int(match.group(2) or 1)
        new_start, new_count = int(match.group(3)), int(match.group(4) or 1)
        hunk_id = hashlib.sha256(
            f"{run_id}\0{root}\0{relative_path}\0{diff_hash}\0{index}".encode("utf-8")
        ).hexdigest()[:32]
        hunks.append({
            "id": hunk_id,
            "old_start": old_start,
            "old_count": old_count,
            "new_start": new_start,
            "new_count": new_count,
            "status": review_lookup.get((hunk_id, diff_hash), "pending"),
            "reviewable": not bool(item.get("truncated")) and not root.startswith("ssh://"),
        })
    return diff_hash, hunks


def _parse_hunk_body(diff: str, hunk_index: int) -> tuple[int, int, int, list[str], list[str]]:
    lines = diff.splitlines(keepends=True)
    headers = [i for i, line in enumerate(lines) if line.startswith("@@ ")]
    if hunk_index < 0 or hunk_index >= len(headers):
        raise HTTPException(status_code=409, detail="Diff hunk is no longer available")
    start = headers[hunk_index]
    match = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[start])
    if not match:
        raise HTTPException(status_code=409, detail="Diff hunk header is invalid")
    old_start, old_count = int(match.group(1)), int(match.group(2) or 1)
    new_start, new_count = int(match.group(3)), int(match.group(4) or 1)
    old_lines: list[str] = []
    new_lines: list[str] = []
    for line in lines[start + 1:headers[hunk_index + 1] if hunk_index + 1 < len(headers) else len(lines)]:
        if line.startswith("\\ No newline at end of file"):
            raise HTTPException(status_code=409, detail="Cannot safely reverse a hunk without a final newline")
        if not line or line[0] not in " +-":
            continue
        content = line[1:]
        if line[0] in " -":
            old_lines.append(content)
        if line[0] in " +":
            new_lines.append(content)
    if len(old_lines) != old_count or len(new_lines) != new_count:
        raise HTTPException(status_code=409, detail="Diff hunk is incomplete or truncated")
    return old_start, new_start, new_count, old_lines, new_lines


def _reject_run_hunk(item: dict[str, Any], diff_hash: str, hunk_index: int,
                     orchestrator: Any, run_id: str) -> None:
    if item.get("truncated"):
        raise HTTPException(status_code=409, detail="Cannot reject a truncated diff")
    if item.get("root", "").startswith("ssh://"):
        raise HTTPException(status_code=409, detail="Hunk rejection is unavailable for remote workspaces")
    root = str(item.get("root") or item.get("workspace") or "")
    relative_path = str(item.get("relative_path") or item.get("path") or "")
    base, target = _server()._workspace_path(root, relative_path)
    candidate = base / relative_path
    if candidate.is_symlink() or (target.exists() and not target.is_file()):
        raise HTTPException(status_code=409, detail="Cannot safely reject a hunk in this file")
    diff = str(item.get("diff", ""))
    if hashlib.sha256(diff.encode("utf-8")).hexdigest() != diff_hash:
        raise HTTPException(status_code=409, detail="Diff changed; reload the file before reviewing")
    _old_start, new_start, new_count, old_lines, new_lines = _parse_hunk_body(diff, hunk_index)
    try:
        before_bytes = target.read_bytes() if target.is_file() else b""
        current_text = before_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=409, detail="Only readable UTF-8 text files can be reviewed") from exc
    crlf_count = before_bytes.count(b"\r\n")
    lf_count = before_bytes.count(b"\n") - crlf_count
    cr_count = before_bytes.count(b"\r") - crlf_count
    newline = max(((crlf_count, "\r\n"), (lf_count, "\n"), (cr_count, "\r")), key=lambda item: item[0])[1]
    normalized_text = re.sub(r"\r\n|\r|\n", "\n", current_text)
    current_lines = normalized_text.splitlines(keepends=True)
    offset = max(0, new_start - 1) if new_count else new_start
    if current_lines[offset:offset + len(new_lines)] != new_lines:
        raise HTTPException(status_code=409, detail="Hunk no longer matches the current file; reload before reviewing")
    updated_lines = current_lines[:offset] + old_lines + current_lines[offset + len(new_lines):]
    updated_text = "".join(updated_lines)
    if newline != "\n":
        updated_text = updated_text.replace("\n", newline)
    updated = updated_text.encode("utf-8")
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="Checkpoint service is unavailable")
    try:
        orchestrator.checkpoints.create_checkpoint(base, [relative_path], run_id=run_id)
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Could not checkpoint the file before reversing this hunk") from exc
    try:
        current_bytes = target.read_bytes() if target.is_file() else b""
        if current_bytes != before_bytes:
            raise HTTPException(status_code=409, detail="File changed during review; reload before reviewing")
        if item.get("status") == "added" and not updated:
            target.unlink(missing_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary_path: Path | None = None
            with tempfile.NamedTemporaryFile(mode="wb", prefix=f".{target.name}.", suffix=".tmp",
                                             dir=target.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(updated)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, target)
    except HTTPException:
        raise
    except OSError as exc:
        try:
            if "temporary_path" in locals() and temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise HTTPException(status_code=500, detail="Could not reverse this hunk") from exc


async def _collect_run_changes(run_id: str) -> dict[str, Any]:
    run = _server().runtime_mgr.runs.get(run_id)
    if not run:
        return await asyncio.to_thread(_server()._run_changes, run_id)
    roots = [*([run.workspace] if run.workspace else []), *run.extra_roots]
    combined = []
    for index, root in enumerate(dict.fromkeys(roots)):
        if root.startswith("ssh://"):
            data = await ssh_workspaces.changes(root, run_id)
        else:
            data = await asyncio.to_thread(lambda root=root: _server()._run_changes(run_id, workspace=root))
        for item in data.get("files", []):
            entry = {**item, "root": root, "relative_path": item.get("path", "")}
            if index > 0:
                name = (PurePosixPath(root.split("?", 1)[0]).name
                        if root.startswith("ssh://") else Path(root).name)
                entry["path"] = f"{name or f'目录{index}'}/{item['path']}"
            combined.append(entry)
    return {"run_id": run_id, "files": combined}


@router.get("/api/runs/{run_id}/changes")
async def get_run_changes(
    services: Annotated[AppServices, Depends(get_app_services)],
    run_id: str,
) -> dict[str, Any]:
    result = await _collect_run_changes(run_id)
    stored = await asyncio.to_thread(_read_run_hunk_reviews, run_id)
    review_lookup = {
        (item["hunk_id"], item["diff_hash"]): item["status"]
        for item in stored
        if item.get("status") in {"accepted", "rejected"}
        and isinstance(item.get("hunk_id"), str)
        and isinstance(item.get("diff_hash"), str)
    }
    for item in result.get("files", []):
        diff_hash, hunks = _change_hunks(run_id, item, review_lookup)
        item["relative_path"] = item.get("relative_path") or item.get("path", "")
        item["diff_hash"] = diff_hash
        item["hunks"] = hunks
    return result


def _resolve_local_directory(workspace: str, detail: str) -> Path:
    """Resolve and validate a local workspace directory on a worker thread."""
    root = Path(workspace).expanduser().resolve()
    if not root.is_dir():
        raise HTTPException(status_code=404, detail=detail)
    return root


@router.get("/api/workspace/git-diff")
async def get_workspace_git_diff(workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
    """Read the current git worktree diff, including untracked text files."""
    if workspace.startswith("ssh://"):
        return await _remote_git_worktree_diff(workspace)
    root = await asyncio.to_thread(_resolve_local_directory, workspace, "工作区目录不存在")

    def _read_diff() -> dict[str, Any]:
        def git(*args: str) -> subprocess.CompletedProcess[str]:
            try:
                result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", timeout=20)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise HTTPException(status_code=503, detail=f"无法读取工作区 Git 状态：{exc}") from exc
            if result.returncode:
                raise HTTPException(status_code=400, detail=result.stderr.strip() or "工作区不是可用的 Git 仓库")
            return result

        status = git("status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
        tracked = git("diff", "HEAD", "--no-ext-diff", "--binary").stdout
        rows: list[dict[str, Any]] = []
        names = [item for item in status.split("\0") if item]
        for item in names:
            code, relative = item[:2], item[3:]
            if " -> " in relative: relative = relative.rsplit(" -> ", 1)[1]
            if "?" not in code: continue
            target = (root / relative).resolve()
            if root not in target.parents or not target.is_file(): continue
            try:
                content = target.read_bytes()
            except OSError as exc:
                rows.append({"path": relative, "status": "untracked", "error": str(exc), "diff": ""})
                continue
            if b"\0" in content:
                rows.append({"path": relative, "status": "untracked", "binary": True,
                             "diff": f"Binary file {relative} ({len(content)} bytes)"})
                continue
            text = content.decode("utf-8", errors="replace")
            patch = "".join(__import__("difflib").unified_diff([], text.splitlines(keepends=True),
                        fromfile="/dev/null", tofile=f"b/{relative}"))
            rows.append({"path": relative, "status": "untracked", "diff": patch[:200_000],
                         "truncated": len(patch) > 200_000})
        return {"workspace": str(root), "source": "git-worktree", "tracked_diff": tracked[:1_000_000],
                "tracked_truncated": len(tracked) > 1_000_000, "untracked": rows}

    return await asyncio.to_thread(_read_diff)


def _find_run_archive(run_id: str) -> Path | None:
    """Locate the newest run archive on a worker thread (glob + stat)."""
    from atlas.logs import LOG_DIR

    matches = [
        *(LOG_DIR / "runs").glob(f"*/{run_id}.jsonl"),
        *(LOG_DIR / "runs").glob(f"*/{run_id}.jsonl.zst"),
    ]
    if not matches:
        return None
    return max(matches, key=lambda value: value.stat().st_mtime)


@router.get("/api/runs/{run_id}/rollout")
async def get_run_rollout(run_id: str) -> dict[str, Any]:
    """Expose the redacted JSONL diagnostic event archive for a run."""
    import re
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", run_id):
        raise HTTPException(status_code=400, detail="无效的运行 ID")
    from atlas.run_replay._util import open_run_log

    path = await asyncio.to_thread(_find_run_archive, run_id)
    if path is None:
        return {"run_id": run_id, "exists": False, "path": None, "events": [], "error": "归档文件不存在"}

    def _load_archive() -> tuple[list[dict[str, Any]], int]:
        with open_run_log(path) as stream:
            raw = stream.read()
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
        return events, path.stat().st_size

    try:
        events, size_bytes = await asyncio.to_thread(_load_archive)
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail=f"无法读取运行归档：{exc}") from exc
    return {"run_id": run_id, "exists": True, "path": str(path), "events": events,
            "event_count": len(events), "size_bytes": size_bytes}


@router.post("/api/runs/{run_id}/changes/hunks/review")
async def review_run_hunk(
    services: Annotated[AppServices, Depends(get_app_services)],
    run_id: str,
    request: Request,
) -> dict[str, Any]:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > 16 * 1024:
            raise HTTPException(status_code=413, detail="Hunk review request exceeds 16 KiB")
        raw.extend(chunk)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object")
    workspace = payload.get("workspace")
    relative_path = payload.get("path")
    hunk_id = payload.get("hunk_id")
    action = payload.get("action")
    expected_diff_hash = payload.get("expected_diff_hash")
    if not all(isinstance(value, str) and value for value in
               (workspace, relative_path, hunk_id, expected_diff_hash)):
        raise HTTPException(status_code=400, detail="workspace, path, hunk_id, and expected_diff_hash are required")
    if action not in {"accept", "reject"}:
        raise HTTPException(status_code=400, detail="action must be accept or reject")
    result = await _collect_run_changes(run_id)
    target = next((item for item in result.get("files", [])
                   if str(item.get("root") or item.get("workspace") or "") == workspace
                   and str(item.get("relative_path") or item.get("path") or "") == relative_path), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Changed file was not found in this run")
    diff_hash, hunks = _change_hunks(run_id, target, {})
    if diff_hash != expected_diff_hash:
        raise HTTPException(status_code=409, detail="Diff changed; reload the file before reviewing")
    hunk_index = next((index for index, item in enumerate(hunks) if item["id"] == hunk_id), None)
    if hunk_index is None:
        raise HTTPException(status_code=404, detail="Diff hunk was not found")
    if not hunks[hunk_index]["reviewable"]:
        raise HTTPException(status_code=409, detail="This hunk cannot be reviewed")
    if action == "reject":
        await asyncio.to_thread(
            _reject_run_hunk, target, diff_hash, hunk_index,
            _service("orchestrator", services), run_id,
        )
    await asyncio.to_thread(_write_run_hunk_review, run_id, hunk_id, diff_hash, action)
    return {"run_id": run_id, "workspace": workspace, "path": relative_path,
            "hunk_id": hunk_id, "status": "accepted" if action == "accept" else "rejected"}


@router.get("/api/runs/{run_id}/diagnostics")
async def get_run_diagnostics(
    services: Annotated[AppServices, Depends(get_app_services)],
    run_id: str,
) -> dict[str, Any]:
    """本次 run 改动文件的最新 LSP 诊断（fresh 全量，非 delta）。

    count 为 0 也返回——"没有新问题"是有意义的状态；单文件诊断失败按 0 计；
    SSH 工作目录不探测，直接返回空列表。
    """
    changes = await asyncio.to_thread(_server()._run_changes, run_id)
    run = _server().runtime_mgr.runs.get(run_id)
    if run is not None and run.workspace and str(run.workspace).startswith("ssh://"):
        return {"run_id": run_id, "files": []}
    try:
        from atlas.lsp import diagnostics_for
    except ImportError as exc:
        log.warning("C6 诊断路由的 LSP 模块不可用", error=str(exc))
        return {"run_id": run_id, "files": []}

    def _collect_diagnostics() -> list[dict[str, Any]]:
        files: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for item in changes["files"]:
            workspace = str(item.get("workspace", ""))
            relative = str(item.get("path", ""))
            key = (workspace, relative)
            if not relative or key in seen:
                continue
            seen.add(key)
            count = 0
            diagnostics: list[dict[str, Any]] = []
            for diag in diagnostics_for(str(Path(workspace) / relative)):
                count += 1
                diagnostics.append({
                    "line": diag.line, "column": diag.column,
                    "severity": diag.severity, "code": diag.code,
                    "message": diag.message,
                })
            files.append({"path": relative, "count": count, "diagnostics": diagnostics})
        return files

    return {"run_id": run_id, "files": await asyncio.to_thread(_collect_diagnostics)}


@router.get("/api/lsp/status")
async def lsp_status(
    services: Annotated[AppServices, Depends(get_app_services)],
    workspace: str | None = None,
) -> dict[str, Any]:
    """逐个语言服务探测可用性；不可用的给出中文安装提示。

    只做二进制探测（与正式启用时的判定一致），不会启动任何语言服务进程。
    """
    from atlas.lsp.availability import missing_server_hint
    from atlas.lsp.servers import SERVERS as LSP_SERVERS
    from atlas.lsp.servers import ServerContext, custom_servers

    root = workspace if (workspace and not workspace.startswith("ssh://")
                         and Path(workspace).is_dir()) else Path.cwd()
    servers_cfg = get_config().get("lsp.servers", {})
    servers_cfg = servers_cfg if isinstance(servers_cfg, dict) else {}
    overrides = {name: cfg["command"] for name, cfg in servers_cfg.items()
                 if isinstance(cfg, dict) and isinstance(cfg.get("command"), list) and cfg["command"]}
    disabled = {name for name, cfg in servers_cfg.items()
                if isinstance(cfg, dict) and cfg.get("disabled")}
    ctx = ServerContext(workspace_root=str(root), binary_overrides=overrides)
    servers: list[dict[str, Any]] = []
    for srv in [*custom_servers(servers_cfg), *LSP_SERVERS]:
        if srv.server_id in disabled:
            servers.append({"id": srv.server_id, "languages": list(srv.extensions),
                            "available": False,
                            "hint": "该语言服务已在配置中停用（lsp.servers.<id>.disabled）。"})
            continue
        available = False
        hint = ""
        try:
            available = srv.build_spawn(str(root), ctx) is not None
        except (OSError, RuntimeError, ValueError):
            hint = "探测该语言服务时出错，请检查安装与配置。"
        if not available and not hint:
            hint = missing_server_hint(srv.server_id)
        servers.append({"id": srv.server_id, "languages": list(srv.extensions),
                        "available": available, "hint": hint})
    return {"servers": servers}


def _collect_lsp_diagnostics(root: Path) -> tuple[bool, list[dict[str, Any]]]:
    """Snapshot every opened file's diagnostics on a worker thread.

    LSP clients perform synchronous socket round-trips for a fresh pull, so the
    whole loop is off-loop; the async route only awaits the finished snapshot.
    """
    from atlas.lsp import get_service

    service = get_service()
    if service is None:
        return False, []
    files: list[dict[str, Any]] = []
    for client in list(getattr(service, "_clients", {}).values()):
        for path in list(getattr(client, "_docs", {})):
            try:
                relative = Path(path).resolve().relative_to(root).as_posix()
            except ValueError:
                continue
            diagnostics = client.diagnostics_for(path, fresh_only=True)
            if diagnostics:
                files.append({"path": relative, "count": len(diagnostics), "diagnostics": [
                    {"line": d.get("range", {}).get("start", {}).get("line", 0) + 1,
                     "column": d.get("range", {}).get("start", {}).get("character", 0) + 1,
                     "severity": {1: "error", 2: "warning", 3: "information", 4: "hint"}.get(d.get("severity", 3), "information"), "code": d.get("code"),
                     "message": d.get("message", "")}
                    for d in diagnostics[:100]
                ]})
    files.sort(key=lambda item: item["path"].casefold())
    return True, files


@router.get("/api/lsp/diagnostics")
async def lsp_workspace_diagnostics(workspace: str = Query(..., min_length=1)) -> dict[str, Any]:
    """Fresh diagnostics for files already opened by language servers in this workspace."""
    root = await asyncio.to_thread(
        _resolve_local_directory, workspace, "Workspace directory not found",
    )
    available, files = await asyncio.to_thread(_collect_lsp_diagnostics, root)
    return {"workspace": str(root), "available": available,
            "count": sum(item["count"] for item in files) if available else 0, "files": files}


# -- Workspace file watch (SSE) ---------------------------------------------
#
# The UI needs create/modify/delete/rename notifications without polling the
# tree itself.  A per-workspace poller scans a bounded snapshot of the tree and
# broadcasts debounced batches to every connected SSE client.  Scanning runs on
# a worker thread (``_scan_watch_tree``); the route only awaits and forwards.
# SSH workspaces use the same event/debounce machinery with a bounded SFTP
# snapshot instead of a local walk; the minimum interval is 2 s and every
# poll opens and releases its own SFTP session, so a stream never holds a
# pooled connection between ticks.

_WATCH_DEFAULT_IGNORES = frozenset({".git", "node_modules", ".venv", "__pycache__", ".atlas-checkpoints"})
_WATCH_MAX_FILES = 20_000
_WATCH_MAX_DIRS = 4_000
_WATCH_MAX_DEPTH = 16
_WATCH_MAX_EVENTS_PER_BATCH = 200
_WATCH_QUEUE_MAX = 16
_WATCH_HEARTBEAT_S = 15.0
_WATCH_EVENT_TYPES = ("create", "modify", "delete", "rename")

_REMOTE_WATCH_MIN_INTERVAL_S = 2.0
_REMOTE_WATCH_MAX_FILES = 2_000
_REMOTE_WATCH_MAX_DIRS = 400
_REMOTE_WATCH_MAX_DEPTH = 12
_REMOTE_WATCH_SCAN_TIMEOUT_S = 20.0
_REMOTE_WATCH_FAILURE_REPORT_AFTER = 3


def _watch_ignores() -> set[str]:
    server = _server()
    names = set(getattr(server, "_WORKSPACE_IGNORES", ()) or _WATCH_DEFAULT_IGNORES)
    return names | set(_WATCH_DEFAULT_IGNORES)


def _watch_base(root: str) -> Path:
    """Resolve a local workspace directory for a watch stream."""
    if not isinstance(root, str) or not root.strip():
        raise HTTPException(status_code=422, detail="root is required")
    base, _ = _server()._workspace_path(root, "")
    if not base.is_dir():
        raise HTTPException(status_code=404, detail="Workspace directory not found")
    return base


def _watch_ignore_patterns(base: Path) -> tuple[str, ...]:
    """Read the workspace's editable ignore file (``.zcodeignore`` / ``.atlasignore``).

    One pattern per line; blank lines and ``#`` comments are skipped. ``!``
    re-includes a path matched by an earlier pattern (last match wins, like
    gitignore). The file is untrusted input: symlinks are refused, read errors
    degrade to "no extra patterns", and the list is bounded.
    """
    patterns: list[str] = []
    for name in (".zcodeignore", ".atlasignore"):
        path = base / name
        try:
            if path.is_symlink() or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except (OSError, ValueError):
            continue
        for raw in text.splitlines()[:500]:
            line = raw.strip()
            if not line or line.startswith("#") or len(line) > 500:
                continue
            patterns.append(line)
    return tuple(patterns)


def _watch_path_ignored(
    relative: str, name: str, patterns: tuple[str, ...],
) -> bool:
    """Apply the editable ignore patterns to one relative path."""
    if not patterns:
        return False
    path = relative.replace("\\", "/").lstrip("./")
    ignored = False
    parts = path.split("/")
    for raw in patterns:
        negated = raw.startswith("!")
        pattern = (raw[1:] if negated else raw).strip().lstrip("./")
        if not pattern:
            continue
        if pattern.endswith("/"):
            pattern = pattern.rstrip("/")
            matched = path == pattern or path.startswith(pattern + "/")
        elif "/" in pattern:
            matched = fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(
                path, pattern + "/*",
            )
        else:
            matched = any(fnmatch.fnmatchcase(part, pattern) for part in parts)
        if matched:
            ignored = not negated
    return ignored


def _scan_watch_tree(
    base: Path, ignores: set[str],
    *, max_files: int = _WATCH_MAX_FILES, max_dirs: int = _WATCH_MAX_DIRS,
    max_depth: int = _WATCH_MAX_DEPTH, ignore_patterns: tuple[str, ...] = (),
) -> tuple[dict[str, tuple[int, int, int]], bool]:
    """Snapshot ``relative path -> (mtime_ns, size, inode)`` without following symlinks.

    The walk is capped by file/dir/depth limits so a huge tree cannot stall the
    watcher forever; the boolean return says whether the cap was hit. Fixed
    directory names are skipped first, then the workspace's editable ignore
    patterns are applied per relative path.
    """
    snapshot: dict[str, tuple[int, int, int]] = {}
    stack: list[tuple[Path, int]] = [(base, 0)]
    directories = 0
    truncated = False
    while stack:
        directory, depth = stack.pop()
        directories += 1
        if directories > max_dirs:
            truncated = True
            break
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name in ignores:
                        continue
                    relative = Path(entry.path).relative_to(base).as_posix()
                    if _watch_path_ignored(relative, entry.name, ignore_patterns):
                        continue
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if depth + 1 < max_depth:
                                stack.append((Path(entry.path), depth + 1))
                            else:
                                truncated = True
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if len(snapshot) >= max_files:
                        truncated = True
                        stack.clear()
                        break
                    snapshot[relative] = (
                        int(stat.st_mtime_ns), int(stat.st_size), int(getattr(stat, "st_ino", 0) or 0),
                    )
        except OSError:
            continue
    return snapshot, truncated


def _diff_watch_snapshots(
    before: dict[str, tuple[int, int, int]],
    after: dict[str, tuple[int, int, int]],
    *, max_events: int = _WATCH_MAX_EVENTS_PER_BATCH,
) -> tuple[list[dict[str, Any]], bool]:
    """Turn two snapshots into debounce-ready events, pairing renames by inode.

    A poll only sees end states, so a rename looks like one delete plus one
    create.  Filesystems that expose an inode let us pair them honestly; when
    no inode is available the same ``(size, mtime)`` with a unique match is
    used as a conservative fallback.
    """
    deleted = [path for path in before if path not in after]
    created = [path for path in after if path not in before]
    modified = sorted(
        path for path in before.keys() & after.keys()
        if before[path][:2] != after[path][:2]
    )

    created_by_identity: dict[tuple[int, int, int], list[str]] = {}
    for path in created:
        mtime_ns, size, inode = after[path]
        if inode:
            created_by_identity.setdefault((inode, size, 0), []).append(path)
    fallback: dict[tuple[int, int], list[str]] = {}
    for path in created:
        mtime_ns, size, _inode = after[path]
        fallback.setdefault((mtime_ns, size), []).append(path)

    renames: list[tuple[str, str]] = []
    remaining_deleted: list[str] = []
    used_created: set[str] = set()
    for old_path in sorted(deleted):
        mtime_ns, size, inode = before[old_path]
        match: str | None = None
        if inode:
            candidates = [item for item in created_by_identity.get((inode, size, 0), [])
                          if item not in used_created]
            match = candidates[0] if len(candidates) == 1 else None
        if match is None:
            candidates = [item for item in fallback.get((mtime_ns, size), []) if item not in used_created]
            match = candidates[0] if len(candidates) == 1 else None
        if match is None:
            remaining_deleted.append(old_path)
            continue
        used_created.add(match)
        renames.append((old_path, match))

    events: list[dict[str, Any]] = [
        {"type": "rename", "path": new_path, "old_path": old_path}
        for old_path, new_path in renames
    ]
    events.extend({"type": "create", "path": path} for path in created if path not in used_created)
    events.extend({"type": "modify", "path": path} for path in modified)
    events.extend({"type": "delete", "path": path} for path in remaining_deleted)
    events.sort(key=lambda item: (item["path"], item["type"]))
    truncated = len(events) > max_events
    return events[:max_events], truncated


class _WatchBatchBuffer:
    """Coalesce poll results until the debounce window goes quiet.

    Repeated changes to one path keep the most meaningful event (a create
    followed by writes stays a single create), so a save-heavy editor burst
    becomes one batch instead of dozens.
    """

    def __init__(self, *, debounce_s: float, max_events: int = _WATCH_MAX_EVENTS_PER_BATCH) -> None:
        self.debounce_s = max(0.0, float(debounce_s))
        self.max_events = max(1, int(max_events))
        self._pending: dict[str, dict[str, Any]] = {}
        self._last_change = 0.0

    @property
    def pending(self) -> int:
        return len(self._pending)

    def add(self, events: list[dict[str, Any]], now: float) -> None:
        changed = False
        for event in events:
            kind = event.get("type")
            if kind not in _WATCH_EVENT_TYPES:
                continue
            path = str(event.get("path") or "")
            if not path:
                continue
            key = path
            previous = self._pending.get(key)
            if kind == "rename":
                old_path = str(event.get("old_path") or "")
                if old_path:
                    self._pending.pop(old_path, None)
                merged = {"type": "rename", "path": path, "old_path": old_path}
            elif kind == "delete":
                merged = {"type": "delete", "path": path}
            elif previous is not None and previous.get("type") == "rename":
                merged = previous
            elif previous is not None and previous.get("type") == "create":
                # Create then write, or create then delete, stay one event.
                merged = previous
            elif previous is not None and previous.get("type") == "delete":
                merged = {"type": "modify", "path": path}
            else:
                merged = {"type": kind, "path": path}
            if kind != "rename" and previous is not None and previous.get("type") == "delete" and kind == "delete":
                continue
            self._pending[key] = merged
            changed = True
        if changed:
            self._last_change = float(now)

    def due(self, now: float) -> bool:
        return bool(self._pending) and (float(now) - self._last_change) >= self.debounce_s

    def flush(self) -> list[dict[str, Any]]:
        events = list(self._pending.values())[: self.max_events]
        self._pending.clear()
        self._last_change = 0.0
        return events


class _WorkspaceWatchSession:
    """One poller plus its SSE subscriber queues for a single workspace."""

    def __init__(
        self, base: Path, *, interval_s: float, debounce_s: float, ignores: set[str],
        ignore_patterns: tuple[str, ...] = (),
    ) -> None:
        self.base = base
        self.interval_s = max(0.05, float(interval_s))
        self.debounce_s = max(0.0, float(debounce_s))
        self.ignores = ignores
        self.ignore_patterns = tuple(ignore_patterns)
        self.loop = asyncio.get_running_loop()
        self.subscribers: set[asyncio.Queue[list[dict[str, Any]]]] = set()
        self.task: asyncio.Task[None] | None = None
        self._buffer = _WatchBatchBuffer(debounce_s=self.debounce_s)
        self._truncated_reported = False

    def subscribe(self) -> asyncio.Queue[list[dict[str, Any]]]:
        queue: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue(maxsize=_WATCH_QUEUE_MAX)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[list[dict[str, Any]]]) -> bool:
        self.subscribers.discard(queue)
        return not self.subscribers

    async def start(self) -> None:
        snapshot, truncated = await asyncio.to_thread(
            _scan_watch_tree, self.base, self.ignores,
            ignore_patterns=self.ignore_patterns,
        )
        self._truncated_reported = truncated
        self.task = self.loop.create_task(self._run(snapshot))

    async def stop(self) -> None:
        task = self.task
        self.task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.subscribers.clear()

    def _publish(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        for queue in list(self.subscribers):
            if queue.full():
                # A slow SSE client loses the oldest batch, never the poller.
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(events)

    async def _run(self, snapshot: dict[str, tuple[int, int, int]]) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_s)
                next_snapshot, truncated = await asyncio.to_thread(
                    _scan_watch_tree, self.base, self.ignores,
                    ignore_patterns=self.ignore_patterns,
                )
                events, dropped = _diff_watch_snapshots(snapshot, next_snapshot)
                snapshot = next_snapshot
                now = self.loop.time()
                if events:
                    self._buffer.add(events, now)
                if truncated and not self._truncated_reported:
                    self._truncated_reported = True
                    self._publish([{"type": "overflow", "path": "", "reason": "tree-too-large"}])
                if dropped:
                    self._publish([{"type": "overflow", "path": "", "reason": "too-many-events"}])
                if self._buffer.due(now):
                    self._publish(self._buffer.flush())
        except asyncio.CancelledError:
            raise


class _RemoteWorkspaceWatchSession:
    """One bounded SFTP poller for an ``ssh://`` workspace.

    Every tick takes a fresh snapshot through :meth:`SSHWorkspaceManager.snapshot_tree`,
    which opens an SFTP session and releases its connection lease before
    returning.  No pooled connection is held between polls, and a failed tick
    keeps the previous snapshot so the stream can recover.
    """

    def __init__(
        self, workspace: str, *, interval_s: float, debounce_s: float, ignores: set[str],
    ) -> None:
        self.workspace = workspace
        self.key = workspace
        self.interval_s = max(_REMOTE_WATCH_MIN_INTERVAL_S, float(interval_s))
        self.debounce_s = max(0.0, float(debounce_s))
        self.ignores = ignores
        self.loop = asyncio.get_running_loop()
        self.subscribers: set[asyncio.Queue[list[dict[str, Any]]]] = set()
        self.task: asyncio.Task[None] | None = None
        self._buffer = _WatchBatchBuffer(debounce_s=self.debounce_s)
        self._truncated_reported = False
        self._failures = 0

    def subscribe(self) -> asyncio.Queue[list[dict[str, Any]]]:
        queue: asyncio.Queue[list[dict[str, Any]]] = asyncio.Queue(maxsize=_WATCH_QUEUE_MAX)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[list[dict[str, Any]]]) -> bool:
        self.subscribers.discard(queue)
        return not self.subscribers

    async def _snapshot(self) -> tuple[dict[str, tuple[int, int, int]], bool]:
        return await ssh_workspaces.snapshot_tree(
            self.workspace,
            ignores=self.ignores,
            max_files=_REMOTE_WATCH_MAX_FILES,
            max_dirs=_REMOTE_WATCH_MAX_DIRS,
            max_depth=_REMOTE_WATCH_MAX_DEPTH,
            timeout=_REMOTE_WATCH_SCAN_TIMEOUT_S,
        )

    async def start(self) -> None:
        snapshot, truncated = await self._snapshot()
        self._truncated_reported = truncated
        self.task = self.loop.create_task(self._run(snapshot))

    async def stop(self) -> None:
        task = self.task
        self.task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        self.subscribers.clear()

    def _publish(self, events: list[dict[str, Any]]) -> None:
        if not events:
            return
        for queue in list(self.subscribers):
            if queue.full():
                with suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with suppress(asyncio.QueueFull):
                queue.put_nowait(events)

    async def _run(self, snapshot: dict[str, tuple[int, int, int]]) -> None:
        try:
            while True:
                await asyncio.sleep(self.interval_s)
                try:
                    next_snapshot, truncated = await self._snapshot()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._failures += 1
                    log.warning(
                        "workspace_watch.remote_snapshot_failed",
                        workspace=self.workspace, error=str(exc),
                    )
                    if self._failures == _REMOTE_WATCH_FAILURE_REPORT_AFTER:
                        self._publish([{
                            "type": "overflow", "path": "", "reason": "remote-unavailable",
                        }])
                    continue
                self._failures = 0
                events, dropped = _diff_watch_snapshots(snapshot, next_snapshot)
                snapshot = next_snapshot
                now = self.loop.time()
                if events:
                    self._buffer.add(events, now)
                if truncated and not self._truncated_reported:
                    self._truncated_reported = True
                    self._publish([{"type": "overflow", "path": "", "reason": "tree-too-large"}])
                if dropped:
                    self._publish([{"type": "overflow", "path": "", "reason": "too-many-events"}])
                if self._buffer.due(now):
                    self._publish(self._buffer.flush())
        except asyncio.CancelledError:
            raise


_watch_sessions: dict[str, _WorkspaceWatchSession] = {}
_remote_watch_sessions: dict[str, _RemoteWorkspaceWatchSession] = {}


async def _acquire_watch_session(
    base: Path, *, interval_s: float, debounce_s: float,
) -> tuple[_WorkspaceWatchSession, asyncio.Queue[list[dict[str, Any]]]]:
    key = os.path.normcase(str(base))
    loop = asyncio.get_running_loop()
    session = _watch_sessions.get(key)
    if session is not None and session.loop is not loop:
        # A previous test/app owned the poller on another loop; replace it.
        _watch_sessions.pop(key, None)
        session = None
    if session is None:
        session = _WorkspaceWatchSession(
            base, interval_s=interval_s, debounce_s=debounce_s, ignores=_watch_ignores(),
            ignore_patterns=_watch_ignore_patterns(base),
        )
        await session.start()
        _watch_sessions[key] = session
    queue = session.subscribe()
    return session, queue


async def _release_watch_session(
    session: _WorkspaceWatchSession, queue: asyncio.Queue[list[dict[str, Any]]],
) -> None:
    key = os.path.normcase(str(session.base))
    if _watch_sessions.get(key) is session and session.unsubscribe(queue):
        _watch_sessions.pop(key, None)
        await session.stop()


async def _acquire_remote_watch_session(
    workspace: str, *, interval_s: float, debounce_s: float,
) -> tuple[_RemoteWorkspaceWatchSession, asyncio.Queue[list[dict[str, Any]]]]:
    host, root = ssh_workspaces.parse_workspace(workspace)
    key = f"ssh://{host}{root}"
    loop = asyncio.get_running_loop()
    session = _remote_watch_sessions.get(key)
    if session is not None and session.loop is not loop:
        _remote_watch_sessions.pop(key, None)
        session = None
    if session is None:
        session = _RemoteWorkspaceWatchSession(
            workspace, interval_s=interval_s, debounce_s=debounce_s, ignores=_watch_ignores(),
        )
        session.key = key
        await session.start()
        _remote_watch_sessions[key] = session
    queue = session.subscribe()
    return session, queue


async def _release_remote_watch_session(
    session: _RemoteWorkspaceWatchSession, queue: asyncio.Queue[list[dict[str, Any]]],
) -> None:
    if _remote_watch_sessions.get(session.key) is session and session.unsubscribe(queue):
        _remote_watch_sessions.pop(session.key, None)
        await session.stop()


async def _close_all_remote_watch_sessions() -> None:
    """Test/lifespan helper: stop every remote poller owned by this process."""
    sessions = list(_remote_watch_sessions.values())
    _remote_watch_sessions.clear()
    for session in sessions:
        await session.stop()


async def _close_all_watch_sessions() -> None:
    """Test/lifespan helper: stop every poller owned by this process."""
    sessions = list(_watch_sessions.values())
    _watch_sessions.clear()
    for session in sessions:
        await session.stop()
    await _close_all_remote_watch_sessions()


async def _watch_event_stream(
    request: Request, session: Any, queue: asyncio.Queue[list[dict[str, Any]]],
    ready: dict[str, Any], release: Any,
) -> Any:
    """Shared SSE body: ready event, heartbeats, and guaranteed cleanup."""
    try:
        yield "event: ready\ndata: " + json.dumps(ready, ensure_ascii=False) + "\n\n"
        while True:
            if await request.is_disconnected():
                break
            try:
                batch = await asyncio.wait_for(queue.get(), timeout=_WATCH_HEARTBEAT_S)
            except TimeoutError:
                yield ": ping\n\n"
                continue
            for event in batch:
                payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"event: {event['type']}\ndata: {payload}\n\n"
    finally:
        await release(session, queue)


@router.get("/api/workspace/watch")
async def workspace_watch(
    request: Request,
    root: str,
    interval_ms: int = Query(default=1_000, ge=100, le=30_000),
    debounce_ms: int = Query(default=300, ge=0, le=5_000),
) -> StreamingResponse:
    """SSE stream of workspace changes (create/modify/delete/rename).

    Local workspaces use a thread-based bounded scan.  ``ssh://`` workspaces
    use a bounded SFTP snapshot poll (at least 2 s apart) with the same event,
    debounce and overflow contract.  The poller is cancelled when its last
    subscriber disconnects.
    """
    headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}
    if root.startswith("ssh://"):
        try:
            host, remote_root = ssh_workspaces.parse_workspace(root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            session, queue = await _acquire_remote_watch_session(
                root, interval_s=interval_ms / 1000.0, debounce_s=debounce_ms / 1000.0,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            if (isinstance(exc, FileNotFoundError)
                    or exc.__class__.__name__ in {"SFTPNoSuchFile", "SFTPNoSuchPath"}):
                raise HTTPException(
                    status_code=404, detail="Workspace directory not found",
                ) from exc
            raise HTTPException(
                status_code=502, detail=f"SSH 文件监控失败：{exc}",
            ) from exc
        ready = {
            "root": f"ssh://{host}{remote_root}",
            "interval_ms": int(round(session.interval_s * 1000)),
            "debounce_ms": debounce_ms,
            "transport": "ssh",
        }
        return StreamingResponse(
            _watch_event_stream(
                request, session, queue, ready, _release_remote_watch_session,
            ),
            media_type="text/event-stream", headers=headers,
        )

    base = await asyncio.to_thread(_watch_base, root)
    session, queue = await _acquire_watch_session(
        base, interval_s=interval_ms / 1000.0, debounce_s=debounce_ms / 1000.0,
    )
    ready = {
        "root": str(base), "interval_ms": interval_ms, "debounce_ms": debounce_ms,
    }
    return StreamingResponse(
        _watch_event_stream(request, session, queue, ready, _release_watch_session),
        media_type="text/event-stream", headers=headers,
    )


# -- Git stage / unstage ----------------------------------------------------


class GitPathsRequest(BaseModel):
    root: str
    paths: list[str]


def _git_status_records_blocking(base: Path) -> list[dict[str, Any]]:
    """Read porcelain ``-z`` status into index/worktree-aware records."""
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=off", "-C", str(base), "status",
             "--porcelain=v1", "-z", "--untracked-files=all"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=503, detail=f"Unable to run git: {exc}") from exc
    if result.returncode:
        raise HTTPException(
            status_code=409,
            detail=result.stderr.strip() or result.stdout.strip() or "git status failed",
        )
    fields = result.stdout.split("\0")
    records: list[dict[str, Any]] = []
    index = 0
    while index < len(fields):
        record = fields[index]
        index += 1
        if len(record) < 4:
            continue
        code, path = record[:2], record[3:]
        orig_path = ""
        if "R" in code or "C" in code:
            if index < len(fields) and fields[index]:
                orig_path = fields[index]
            index += 1
        records.append({"path": path, "orig_path": orig_path, "code": code})
    return records


def _git_status_partitions(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Split status records into staged / unstaged (including untracked) rows."""
    return partition_git_status(records)


# -- Remote Git over SSH ----------------------------------------------------
#
# ``ssh://`` roots run the same ``/api/git/*`` contract through
# :mod:`atlas.ssh_git`, which builds a fixed ``git -C <root> ...`` argv and
# quotes every value for the remote shell.  Failures are mapped to the same
# HTTP statuses the local routes use.

_REMOTE_GIT_HTTP_STATUS = {
    "not-a-repository": 400,
    "diff-failed": 400,
    "invalid-workspace": 400,
    "path-escape": 400,
    "invalid-path": 422,
    "too-many-paths": 413,
    "output-too-large": 413,
    "message-too-large": 413,
    "selection-mismatch": 409,
    "stale-selection": 409,
    "commit-failed": 409,
    "push-failed": 409,
    "git-unavailable": 503,
    "transport": 502,
    "git-error": 409,
}


def _remote_git_http_exception(exc: ssh_git.RemoteGitError) -> HTTPException:
    status = _REMOTE_GIT_HTTP_STATUS.get(exc.code, 409)
    detail = str(exc)
    if status == 400 and exc.code == "not-a-repository":
        detail = "workspace is not a git repository"
    if status == 503:
        detail = f"Unable to run git on the remote host: {detail}"
    return HTTPException(status_code=status, detail=detail)


async def _await_remote_git(operation: Any) -> Any:
    """Run one remote git coroutine and translate its failures for FastAPI."""
    try:
        return await operation
    except HTTPException:
        raise
    except ssh_git.RemoteGitError as exc:
        raise _remote_git_http_exception(exc) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SSH Git 操作失败：{exc}") from exc


def _remote_workspace_uri(root: str) -> str:
    host, path = ssh_workspaces.parse_workspace(root)
    return f"ssh://{host}{path}"


async def _remote_git_status(root: str) -> dict[str, Any]:
    async def _snapshot() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, root)
        await ssh_git.ensure_repository(ssh_workspaces, target)
        current, records = await ssh_git.status_snapshot(ssh_workspaces, target)
        return {
            "root": target.uri,
            "current": current,
            **_git_status_partitions(records),
        }

    return await _await_remote_git(_snapshot())


async def _remote_git_workspace_snapshot(root: str) -> dict[str, Any]:
    async def _snapshot() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, root)
        return await ssh_git.workspace_snapshot(ssh_workspaces, target)

    return await _await_remote_git(_snapshot())


async def _remote_git_branches(workspace_uri: str) -> dict[str, Any]:
    async def _snapshot() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, workspace_uri)
        current, branches = await ssh_git.branch_snapshot(ssh_workspaces, target)
        return {"current": current, "branches": branches}

    return await _await_remote_git(_snapshot())


async def _remote_git_stage(
    root: str, paths: list[str], action: str,
) -> dict[str, Any]:
    async def _apply() -> dict[str, Any]:
        current, records, selected = await ssh_git.stage_action(
            ssh_workspaces, root, paths, action,
        )
        return {
            "root": _remote_workspace_uri(root),
            "action": action,
            "paths": selected,
            "current": current,
            **_git_status_partitions(records),
        }

    return await _await_remote_git(_apply())


async def _remote_git_commit(
    root: str, message: str, paths: list[str],
) -> dict[str, Any]:
    return await _await_remote_git(
        ssh_git.commit_paths(ssh_workspaces, root, message, paths)
    )


async def _remote_git_worktree_diff(workspace: str) -> dict[str, Any]:
    return await _await_remote_git(
        ssh_git.worktree_diff(ssh_workspaces, workspace)
    )


async def _remote_git_history(
    root: str, *, limit: int, skip: int, source: str,
) -> dict[str, Any]:
    async def _history() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, root)
        raw = await ssh_git.history_raw(
            ssh_workspaces, target, limit=limit, skip=skip, source=source,
        )
        nodes = _parse_git_graph(raw["graph"], raw["commits"])
        return {
            "graph": raw["graph"],
            "commits": raw["commits"],
            "nodes": nodes,
            "skip": skip,
            "limit": limit,
            "has_more": raw["has_more"],
            "source": source,
        }

    return await _await_remote_git(_history())


async def _remote_git_switch_branch(
    root: str, *, name: str, create: bool, stage_changes: bool,
) -> dict[str, Any]:
    async def _switch() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, root)
        return await ssh_git.switch_branch(
            ssh_workspaces, target, name=name, create=create,
            stage_changes=stage_changes,
        )

    return await _await_remote_git(_switch())


async def _remote_git_push(root: str) -> dict[str, Any]:
    async def _push() -> dict[str, Any]:
        target = await ssh_git.resolve_target(ssh_workspaces, root)
        return await ssh_git.push_branch(ssh_workspaces, target)

    return await _await_remote_git(_push())


@router.get("/api/git/status")
async def get_git_status(
    services: Annotated[AppServices, Depends(get_app_services)], root: str,
) -> dict[str, Any]:
    """Current branch plus staged/unstaged partitions for the staged-file view."""
    if root.startswith("ssh://"):
        return await _remote_git_status(root)

    def _snapshot() -> dict[str, Any]:
        base = _git_workspace(root)
        records = _git_status_records_blocking(base)
        return {
            "root": str(base),
            "current": _git_run(base, "branch", "--show-current"),
            **_git_status_partitions(records),
        }

    return await asyncio.to_thread(_snapshot)


def _git_selection(
    base: Path, paths: list[str], available: dict[str, str], action: str,
) -> list[str]:
    """Validate requested paths against the repository's status whitelist.

    Every path is lexical- and resolve-checked against the workspace root, then
    must currently be in the state the action applies to.  The whole batch is
    rejected before git runs, so a partial action cannot hide a bad path.
    """
    if len(paths) > 500:
        raise HTTPException(status_code=413, detail="一次最多选择 500 个文件")
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in paths:
        if not isinstance(value, str):
            raise HTTPException(status_code=422, detail="paths must be strings")
        text = value.strip().replace("\\", "/")
        if not text or text == ".":
            raise HTTPException(status_code=422, detail="path is required")
        if "\x00" in text or "\r" in text or "\n" in text:
            raise HTTPException(status_code=422, detail="path contains invalid characters")
        relative = PurePosixPath(text)
        if relative.is_absolute() or re.match(r"^[A-Za-z]:/", text) or text.startswith("-") or text.startswith("~"):
            raise HTTPException(status_code=422, detail=f"path must be relative: {value}")
        if ".." in relative.parts:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        target = (base / Path(*relative.parts)).resolve()
        if target != base and base not in target.parents:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        normalized = relative.as_posix()
        if normalized in seen:
            continue
        seen.add(normalized)
        cleaned.append(normalized)
    if not cleaned:
        raise HTTPException(status_code=422, detail="select at least one file")
    lookup = {key.casefold(): key for key in available} if os.name == "nt" else {key: key for key in available}
    missing = [path for path in cleaned
               if lookup.get(path.casefold() if os.name == "nt" else path) is None]
    if missing:
        state = (
            "已暂存" if action == "unstage"
            else "可丢弃" if action == "discard"
            else "可暂存"
        )
        raise HTTPException(
            status_code=409,
            detail=f"这些文件当前不在{state}状态：{', '.join(missing[:10])}",
        )
    return cleaned


def _run_git_selection(base: Path, action: str, paths: list[str]) -> dict[str, Any]:
    """Stage or unstage one validated batch; returns the fresh status."""
    if action == "stage":
        _git_run(base, "add", "-A", "--", *paths, timeout=60)
    else:
        has_head = False
        try:
            probe = subprocess.run(
                ["git", "-C", str(base), "rev-parse", "--verify", "HEAD"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            has_head = probe.returncode == 0
        except (OSError, subprocess.SubprocessError):
            has_head = False
        if has_head:
            _git_run(base, "restore", "--staged", "--", *paths, timeout=60)
        else:
            # No first commit yet: restoring from HEAD is impossible, so the
            # only unstage is dropping the entry from the index.
            _git_run(base, "rm", "--cached", "--quiet", "-r", "--", *paths, timeout=60)
    records = _git_status_records_blocking(base)
    return {
        "root": str(base),
        "action": action,
        "paths": list(paths),
        "current": _git_run(base, "branch", "--show-current"),
        **_git_status_partitions(records),
    }


def _git_stage_operation(root: str, paths: list[str], action: str) -> dict[str, Any]:
    base = _git_workspace(root)

    def _apply() -> dict[str, Any]:
        records = _git_status_records_blocking(base)
        partitions = _git_status_partitions(records)
        availability: dict[str, str] = {}
        for row in (partitions["staged"] if action == "unstage" else partitions["unstaged"]):
            availability[str(row["path"])] = str(row["status"])
        selected = _git_selection(base, paths, availability, action)
        return _run_git_selection(base, action, selected)

    return _apply()


def _stage_request_paths(payload: GitPathsRequest) -> tuple[str, list[str]]:
    root = (payload.root or "").strip()
    if not root:
        raise HTTPException(status_code=422, detail="root is required")
    return root, list(payload.paths)


@router.post("/api/git/stage")
async def stage_git_paths(
    services: Annotated[AppServices, Depends(get_app_services)], payload: GitPathsRequest,
) -> dict[str, Any]:
    """Stage one or many changed paths, restricted to the workspace's own git status."""
    root, paths = _stage_request_paths(payload)
    if root.startswith("ssh://"):
        return await _remote_git_stage(root, paths, "stage")
    return await asyncio.to_thread(_git_stage_operation, root, paths, "stage")


@router.post("/api/git/unstage")
async def unstage_git_paths(
    services: Annotated[AppServices, Depends(get_app_services)], payload: GitPathsRequest,
) -> dict[str, Any]:
    """Unstage one or many paths; only paths currently in the index are accepted."""
    root, paths = _stage_request_paths(payload)
    if root.startswith("ssh://"):
        return await _remote_git_stage(root, paths, "unstage")
    return await asyncio.to_thread(_git_stage_operation, root, paths, "unstage")


class GitDiscardRequest(BaseModel):
    root: str
    paths: list[str]
    staged: bool = False


def _git_code_lookup(codes: dict[str, str]) -> dict[str, str]:
    """Case-insensitive status lookup on Windows, exact elsewhere."""
    if os.name == "nt":
        return {key.casefold(): value for key, value in codes.items()}
    return dict(codes)


def _git_discard_operation(root: str, paths: list[str], staged: bool) -> dict[str, Any]:
    """Revert selected files to HEAD (and optionally unstage them first)."""
    base = _git_workspace(root)
    records = _git_status_records_blocking(base)
    partitions = _git_status_partitions(records)
    rows = list(partitions["unstaged"])
    if staged:
        rows.extend(partitions["staged"])
    availability = {str(row["path"]): str(row["status"]) for row in rows}
    selected = _git_selection(base, paths, availability, "discard")
    codes = _git_code_lookup({
        str(record["path"]): str(record["code"]) for record in records
    })

    def _code(path: str) -> str | None:
        return codes.get(path.casefold() if os.name == "nt" else path)

    if staged:
        unstage_targets = [path for path in selected if _code(path) != "??"]
        if unstage_targets:
            _git_run(base, "restore", "--staged", "--", *unstage_targets, timeout=60)
        records = _git_status_records_blocking(base)
        codes = _git_code_lookup({
            str(record["path"]): str(record["code"]) for record in records
        })
    tracked = [path for path in selected if _code(path) not in {None, "??"}]
    untracked = [path for path in selected if _code(path) == "??"]
    if tracked:
        _git_run(base, "restore", "--worktree", "--", *tracked, timeout=60)
    if untracked:
        _git_run(base, "clean", "-f", "-d", "--", *untracked, timeout=60)
    fresh = _git_status_records_blocking(base)
    return {
        "root": str(base),
        "action": "discard",
        "staged": staged,
        "paths": list(selected),
        "current": _git_run(base, "branch", "--show-current"),
        **_git_status_partitions(fresh),
    }


@router.post("/api/git/discard")
async def discard_git_paths(
    services: Annotated[AppServices, Depends(get_app_services)], payload: GitDiscardRequest,
) -> dict[str, Any]:
    """Discard worktree changes for selected paths; ``staged=true`` unstages first.

    Tracked files are restored, untracked files removed with scoped ``git clean``.
    Only paths present in the current status are accepted, mirroring stage/unstage.
    """
    root = (payload.root or "").strip()
    if not root:
        raise HTTPException(status_code=422, detail="root is required")
    if root.startswith("ssh://"):
        async def _discard() -> dict[str, Any]:
            current, records, selected = await ssh_git.discard_paths(
                ssh_workspaces, root, payload.paths, staged=payload.staged,
            )
            return {
                "root": root, "action": "discard", "staged": payload.staged,
                "paths": selected, "current": current,
                **_git_status_partitions(records),
            }

        return await _await_remote_git(_discard())
    return await asyncio.to_thread(
        _git_discard_operation, root, list(payload.paths), payload.staged,
    )


def _git_ignored_paths(base: Path) -> list[str]:
    """List git-ignored files without walking build/dependency trees ourselves."""
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=off", "-C", str(base), "ls-files",
             "--others", "--ignored", "--exclude-standard", "-z"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=503, detail=f"Unable to run git: {exc}") from exc
    if result.returncode:
        raise HTTPException(
            status_code=409,
            detail=result.stderr.strip() or result.stdout.strip() or "git ls-files failed",
        )
    return sorted({item for item in result.stdout.split("\0") if item})[:5000]


@router.get("/api/git/ignored")
async def get_git_ignored(
    services: Annotated[AppServices, Depends(get_app_services)], root: str,
) -> dict[str, Any]:
    """List files ignored by git, for the changes view's ignored-path section."""
    if root.startswith("ssh://"):
        async def _ignored() -> dict[str, Any]:
            return {
                "root": root,
                "paths": await ssh_git.ignored_paths(ssh_workspaces, root),
                "source": "git-ignore",
            }

        return await _await_remote_git(_ignored())

    def _list() -> dict[str, Any]:
        base = _git_workspace(root)
        return {"root": str(base), "paths": _git_ignored_paths(base), "source": "git-ignore"}

    return await asyncio.to_thread(_list)


def _git_branch_comparison(base: Path, base_ref: str, head_ref: str) -> dict[str, Any]:
    """Compare two revs with ``rev-list --left-right --count``."""
    raw = _git_run(base, "rev-list", "--left-right", "--count", f"{base_ref}...{head_ref}")
    fields = raw.split()
    if len(fields) != 2 or not all(field.isdigit() for field in fields):
        raise HTTPException(status_code=409, detail="git returned an unexpected branch comparison")
    behind, ahead = int(fields[0]), int(fields[1])
    return {
        "root": str(base), "base": base_ref, "head": head_ref,
        "ahead": ahead, "behind": behind,
        "current": _git_run(base, "branch", "--show-current"),
    }


@router.get("/api/git/branch-comparison")
async def get_git_branch_comparison(
    services: Annotated[AppServices, Depends(get_app_services)],
    root: str, base: str, head: str = "HEAD",
) -> dict[str, Any]:
    """Return how many commits ``head`` is ahead of / behind ``base``."""
    base_ref = _validate_branch_name(base, field="base")
    head_ref = _validate_branch_name(head, field="head")
    if root.startswith("ssh://"):
        async def _compare() -> dict[str, Any]:
            result = await ssh_git.branch_comparison(
                ssh_workspaces, root, base_ref, head_ref,
            )
            return {"root": root, **result}

        return await _await_remote_git(_compare())

    def _compare() -> dict[str, Any]:
        base_path = _git_workspace(root)
        return _git_branch_comparison(base_path, base_ref, head_ref)

    return await asyncio.to_thread(_compare)
