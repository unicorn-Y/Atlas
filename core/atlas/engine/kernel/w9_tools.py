"""Kernel-owned W9 tools: deliverables, PTC, persistent shells, teams, Notion.

These schemas are appended by :func:`atlas.engine.kernel.tools.kernel_tool_schemas`
and dispatched before the historic branches in ``AtlasKernel._dispatch``. Keeping
one module for the W9 surface means the loop gains one call, not thirteen.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import structlog

log = structlog.get_logger()

__all__ = [
    "W9_TOOL_NAMES",
    "aclose_persistent_shell_manager",
    "dispatch_w9_tool",
    "w9_tool_schemas",
]

_TEAM_DISPATCH_ERRORS = (
    sqlite3.Error,
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RuntimeError,
)

W9_TOOL_NAMES = frozenset({
    "present_deliverable",
    "run_tool_program",
    "persistent_shell_exec",
    "persistent_shell_reset",
    "persistent_shell_list",
    "team_create",
    "team_task_upsert",
    "team_task_claim",
    "team_send_message",
    "team_status",
    "notion_search",
    "notion_read_page",
    "notion_create_page",
    "notion_append_blocks",
})

_RECURSIVE_TOOLS = frozenset({"run_tool_program", "ptc_execute", "run_code", "execute_code"})

_shell_manager: Any = None


def get_persistent_shell_manager() -> Any:
    """Process-wide persistent-shell manager (created lazily, no I/O at import)."""
    global _shell_manager
    if _shell_manager is None:
        from atlas.tools.persistent_shell import PersistentShellManager

        _shell_manager = PersistentShellManager()
    return _shell_manager


def set_persistent_shell_manager(manager: Any) -> None:
    global _shell_manager
    _shell_manager = manager


async def aclose_persistent_shell_manager() -> int:
    """Close every live shell session at app shutdown; 0 when none were opened."""
    manager = _shell_manager
    if manager is None:
        return 0
    closer = getattr(manager, "aclose_all", None)
    if not callable(closer):
        return 0
    return int(await closer() or 0)


def _fn(
    name: str,
    description: str,
    properties: dict[str, Any],
    required: Iterable[str] = (),
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required),
                "additionalProperties": False,
            },
        },
    }


def w9_tool_schemas() -> list[dict[str, Any]]:
    """Function schemas for every W9 tool, in presentation order."""
    return [
        _fn(
            "present_deliverable",
            (
                "Register a file you produced as an explicit deliverable of this conversation "
                "and show it to the user. The path must be a file inside the active workspace. "
                "Use this when the user asked for a document, report, image, dataset or "
                "archive: it adds a durable, openable card instead of only a tool result."
            ),
            {
                "path": {
                    "type": "string",
                    "description": "Workspace-relative or absolute file path.",
                },
                "title": {"type": "string", "description": "Short user-facing title."},
                "summary": {
                    "type": "string",
                    "description": "One or two sentences about the file.",
                },
                "kind": {
                    "type": "string",
                    "enum": ["document", "code", "image", "data", "archive", "other"],
                    "description": "Optional override; inferred from the extension by default.",
                },
            },
            ["path"],
        ),
        _fn(
            "run_tool_program",
            (
                "Run a short, restricted Python orchestration program in one step. Inside the "
                "program call `await call_tool(name, args)` or `await call_tools([...])` to batch "
                "authorized Atlas tools, filter/aggregate their results, and assign the final "
                "value to `result`. Imports are forbidden; json/re/math/collections are already "
                "available. Use it to save round trips and context tokens on multi-call work."
            ),
            {
                "code": {
                    "type": "string",
                    "description": (
                        "Program body. Example: "
                        "rows = await call_tool('grep', {'pattern': 'TODO'}); "
                        "result = {'count': len(rows.get('data', {}).get('matches', []))}"
                    ),
                },
                "max_calls": {"type": "integer", "minimum": 1, "maximum": 20},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 60},
            },
            ["code"],
        ),
        _fn(
            "persistent_shell_exec",
            (
                "Run a command in a stateful shell that stays alive between calls. `cd`, exported "
                "variables and shell functions persist for the same session key. Dangerous "
                "commands and paths outside the workspace are refused."
            ),
            {
                "command": {"type": "string"},
                "session": {
                    "type": "string",
                    "description": "Session key; defaults to this conversation.",
                },
                "shell": {"type": "string", "enum": ["pwsh", "bash"]},
                "cwd": {"type": "string", "description": "Optional workspace-relative directory."},
                "timeout_seconds": {"type": "number", "minimum": 0.1, "maximum": 60},
            },
            ["command"],
        ),
        _fn(
            "persistent_shell_reset",
            (
                "Close a persistent shell session so the next command starts from a clean "
                "environment. Use it after activating a virtualenv or changing state you no "
                "longer want."
            ),
            {
                "session": {"type": "string"},
                "shell": {"type": "string", "enum": ["pwsh", "bash"]},
            },
            ["session"],
        ),
        _fn(
            "persistent_shell_list",
            "List live persistent shell sessions (key, kind, pid, cwd, idle seconds).",
            {},
        ),
        _fn(
            "team_create",
            (
                "Create a multi-agent team with a shared task board. Members are names (strings) "
                "or objects like {name, role, backend}. The team is bound to this conversation "
                "unless conversation_id is given."
            ),
            {
                "name": {"type": "string"},
                "goal": {"type": "string"},
                "workspace": {"type": "string"},
                "members": {
                    "type": "array",
                    "items": {"type": ["string", "object"]},
                },
                "conversation_id": {"type": "string"},
            },
            ["name", "members"],
        ),
        _fn(
            "team_task_upsert",
            (
                "Create or update a task on a team board. `depends_on` is a list of task ids; "
                "cycles are refused. Claim a task before working on it."
            ),
            {
                "team_id": {"type": "string"},
                "title": {"type": "string"},
                "description": {"type": "string"},
                "owner": {"type": "string"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "task_id": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["pending", "in_progress", "blocked", "completed", "failed"],
                },
            },
            ["team_id", "title"],
        ),
        _fn(
            "team_task_claim",
            "Atomically claim one pending team task for a member. A second claim fails.",
            {
                "team_id": {"type": "string"},
                "task_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            ["team_id", "task_id", "owner"],
        ),
        _fn(
            "team_send_message",
            "Send a structured message to a teammate or to all members.",
            {
                "team_id": {"type": "string"},
                "from_member": {"type": "string"},
                "to_member": {"type": "string", "description": "Member name, or 'all'."},
                "kind": {
                    "type": "string",
                    "enum": ["brief", "update", "question", "handoff", "verdict"],
                },
                "body": {"type": "string"},
            },
            ["team_id", "from_member", "body"],
        ),
        _fn(
            "team_status",
            "Read a team's board: tasks by status, blocked tasks, recent messages, member list.",
            {"team_id": {"type": "string"}},
            ["team_id"],
        ),
        _fn(
            "notion_search",
            "Search the configured Notion workspace for pages and data sources.",
            {
                "query": {"type": "string"},
                "page_size": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            ["query"],
        ),
        _fn(
            "notion_read_page",
            "Read a Notion page's metadata and direct child blocks as markdown.",
            {"page_id": {"type": "string"}},
            ["page_id"],
        ),
        _fn(
            "notion_append_blocks",
            "Append markdown-converted blocks to a Notion page or block.",
            {
                "block_id": {"type": "string"},
                "markdown": {"type": "string"},
            },
            ["block_id", "markdown"],
        ),
        _fn(
            "notion_create_page",
            "Create a Notion page under a page or data source, optionally with markdown body.",
            {
                "parent_id": {"type": "string"},
                "parent_kind": {
                    "type": "string",
                    "enum": ["page_id", "data_source_id", "database_id"],
                },
                "title": {"type": "string"},
                "markdown": {"type": "string"},
            },
            ["parent_id", "title"],
        ),
    ]


# ---------------------------------------------------------------------------
# Dispatch helpers
# ---------------------------------------------------------------------------


def _ok(data: Any, text: str | None = None) -> dict[str, Any]:
    body = text if text is not None else json.dumps(data, ensure_ascii=False, default=str)
    return {"content": body, "data": data, "outcome": "completed"}


def _err(message: str, *, outcome: str = "failed", code: str = "") -> dict[str, Any]:
    payload: dict[str, Any] = {"error": message}
    if code:
        payload["code"] = code
    return {
        "content": json.dumps(payload, ensure_ascii=False),
        "data": payload,
        "is_error": True,
        "outcome": outcome,
    }


def _workspace(runtime: Any) -> str:
    return str(getattr(runtime, "workspace", "") or "")


def _conversation(runtime: Any) -> str:
    return str(getattr(runtime, "conversation_id", "") or "")


def _run_id(runtime: Any) -> str:
    return str(getattr(runtime, "run_id", "") or "")


def _within(path: str, root: str) -> bool:
    from pathlib import Path

    try:
        base = Path(root).expanduser().resolve(strict=False)
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = base / candidate
        target = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return False
    return target == base or target.is_relative_to(base)


async def _dispatch_deliverable(
    arguments: dict[str, Any], runtime: Any, event_queue: asyncio.Queue[Any],
) -> dict[str, Any]:
    from atlas.deliverables.registry import DeliverableError, get_registry

    conversation = _conversation(runtime)
    if not conversation:
        return _err("present_deliverable requires an active conversation.", outcome="denied")
    path = str(arguments.get("path") or "").strip()
    if not path:
        return _err("path is required.")
    workspace = _workspace(runtime)
    if workspace and not str(workspace).startswith("ssh://") and not _within(path, workspace):
        return _err(
            "path is outside the active workspace; present only files you produced there.",
            outcome="denied", code="outside_workspace",
        )
    registry = get_registry()
    try:
        record = await asyncio.to_thread(
            registry.present,
            conversation,
            path,
            run_id=_run_id(runtime),
            title=str(arguments.get("title") or ""),
            summary=str(arguments.get("summary") or ""),
            kind=str(arguments.get("kind") or "") or None,
            source_tool="present_deliverable",
            workspace=workspace or None,
        )
    except DeliverableError as exc:
        return _err(str(exc), code=exc.code)
    if not record.get("exists_on_disk"):
        return _err(f"file does not exist: {record.get('path')}", code="not_found")
    payload = {
        "deliverable_id": record.get("deliverable_id"),
        "conversation_id": conversation,
        "run_id": record.get("run_id"),
        "path": record.get("path"),
        "title": record.get("title"),
        "summary": record.get("summary"),
        "kind": record.get("kind"),
        "mime": record.get("mime"),
        "size": record.get("size"),
        "sha256": record.get("sha256"),
        "exists_on_disk": True,
    }
    await event_queue.put({"type": "deliverable.presented", "data": payload})
    return _ok(payload)


def _default_spill(text: str, prefix: str) -> str | None:
    from atlas.config import DATA_ROOT
    from atlas.spill_store import save_text

    result = save_text(text, directory=DATA_ROOT / "data" / "ptc-spill")
    return str(result.get("locator") or result.get("hint") or "") or None if result else None


async def _dispatch_ptc(
    arguments: dict[str, Any],
    runtime: Any,
    event_queue: asyncio.Queue[Any],
    dispatch_child: Callable[[str, dict[str, Any]], Awaitable[Any]] | None,
    spill: Callable[[str, str], str | None] | None,
    call_id: str,
) -> dict[str, Any]:
    from atlas.engine.tool_permissions import tool_allowed
    from atlas.engine.tools.ptc_executor import (
        PtcError,
        PtcLimits,
        execute_program,
    )

    if dispatch_child is None:
        return _err("run_tool_program is unavailable in this run.", outcome="denied")
    tool_allow = getattr(runtime, "tool_allow", None)
    tool_deny = getattr(runtime, "tool_deny", ())
    if not tool_allowed("run_tool_program", tool_allow, tool_deny):
        return _err("run_tool_program is not allowed in this run.", outcome="denied")

    async def call_child(child_name: str, child_args: dict[str, Any]) -> dict[str, Any]:
        name = str(child_name or "").strip()
        if not name:
            return _err("tool name is required.")
        if name in _RECURSIVE_TOOLS:
            return _err(
                "recursive programmatic tool calls are forbidden.", outcome="denied",
                code="recursive_tool_call",
            )
        if not tool_allowed(name, tool_allow, tool_deny):
            return _err(
                f"{name} is not allowed in this run.", outcome="denied", code="tool_not_allowed",
            )
        import uuid as _uuid

        child_id = f"{call_id or 'ptc'}:ptc:{_uuid.uuid4().hex}"
        await event_queue.put({
            "type": "tool_call", "id": child_id, "name": name,
            "arguments": dict(child_args or {}), "nested": True,
        })
        result = await dispatch_child(name, dict(child_args or {}))
        await event_queue.put({
            "type": "tool_result", "id": child_id, "name": name,
            "output": result,
            "is_error": bool(isinstance(result, dict) and result.get("is_error")),
            "nested": True,
        })
        return result

    limits = PtcLimits()
    raw_calls = arguments.get("max_calls")
    raw_timeout = arguments.get("timeout_seconds")
    try:
        limits = PtcLimits(
            max_tool_calls=max(1, min(20, int(raw_calls))) if raw_calls is not None else 20,
            timeout_seconds=max(1.0, min(60.0, float(raw_timeout)))
            if raw_timeout is not None else 30.0,
        )
    except (TypeError, ValueError):
        return _err("max_calls/timeout_seconds must be numbers.")
    allowed = set(tool_allow) if isinstance(tool_allow, list) else None
    try:
        outcome = await execute_program(
            str(arguments.get("code") or ""),
            call_tool=call_child,
            allowed_tools=allowed,
            limits=limits,
            spill=spill or _default_spill,
            cancel_event=getattr(runtime, "cancel_event", None),
        )
    except PtcError as exc:
        return _err(str(exc), code=getattr(exc, "code", "ptc_error"), outcome="failed")
    return _ok(outcome)


async def _dispatch_shell(
    name: str, arguments: dict[str, Any], runtime: Any,
) -> dict[str, Any]:
    from atlas.tools.persistent_shell import (
        PersistentShellError,
        ShellCommandDenied,
        ShellTimeoutError,
    )

    manager = get_persistent_shell_manager()
    if name == "persistent_shell_list":
        return _ok({"sessions": manager.list_sessions()})
    if name == "persistent_shell_reset":
        session = str(arguments.get("session") or _conversation(runtime) or "default")
        shell = str(arguments.get("shell") or "") or None
        try:
            closed = await asyncio.to_thread(manager.reset, session, shell_kind=shell)
        except PersistentShellError as exc:
            return _err(str(exc))
        return _ok({"session": session, "closed": bool(closed)})

    session = str(arguments.get("session") or _conversation(runtime) or "default")
    shell = str(arguments.get("shell") or "pwsh")
    cwd = str(arguments.get("cwd") or "").strip() or None
    workspace = _workspace(runtime)
    if cwd is None and workspace and not str(workspace).startswith("ssh://"):
        # The manager's own process starts in the backend's CWD; pin the first
        # command to the run workspace so a session never begins outside it.
        cwd = workspace
    raw_timeout = arguments.get("timeout_seconds")
    try:
        timeout = max(0.1, min(60.0, float(raw_timeout))) if raw_timeout is not None else None
    except (TypeError, ValueError):
        return _err("timeout_seconds must be a number.")
    if (
        cwd and workspace and not str(workspace).startswith("ssh://")
        and not _within(cwd, workspace)
    ):
        return _err("cwd is outside the active workspace.", outcome="denied")
    try:
        result = await asyncio.to_thread(
            manager.exec_command, session, str(arguments.get("command") or ""),
            shell_kind=shell, cwd=cwd, timeout=timeout,
        )
    except ShellCommandDenied as exc:
        return _err(str(exc), outcome="denied", code="command_denied")
    except ShellTimeoutError as exc:
        return _err(str(exc), code="shell_timeout")
    except PersistentShellError as exc:
        return _err(str(exc), code="shell_unavailable")
    payload = {
        "session": result.session_key,
        "shell": result.shell_kind,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "exit_code": result.exit_code,
        "cwd": result.cwd,
        "duration_ms": result.duration_ms,
        "timed_out": result.timed_out,
    }
    if workspace and not str(workspace).startswith("ssh://") and result.cwd:
        if not _within(result.cwd, workspace):
            await asyncio.to_thread(manager.close, session, shell_kind=shell)
            return _err(
                "the shell left the workspace; the session was closed.",
                outcome="denied", code="outside_workspace",
            )
    if result.timed_out:
        return _err("command timed out; the shell session was restarted.", code="shell_timeout")
    return _ok(payload)


async def _dispatch_team(name: str, arguments: dict[str, Any], runtime: Any) -> dict[str, Any]:
    from atlas.team.coordinator import TeamError, get_coordinator

    coordinator = get_coordinator()
    try:
        if name == "team_create":
            members = arguments.get("members")
            team = coordinator.create_team(
                str(arguments.get("name") or ""),
                goal=str(arguments.get("goal") or ""),
                workspace=str(arguments.get("workspace") or _workspace(runtime)),
                members=members if isinstance(members, list) else [],
                conversation_id=str(arguments.get("conversation_id") or _conversation(runtime)),
            )
            return _ok(team)
        if name == "team_status":
            team_id = str(arguments.get("team_id") or "").strip()
            if not team_id:
                conversation = _conversation(runtime)
                teams = [
                    team for team in coordinator.list_teams()
                    if not conversation or str(team.get("conversation_id") or "") == conversation
                ]
                return _ok({"count": len(teams), "teams": teams})
            return _ok(coordinator.status(team_id))
        if name == "team_task_upsert":
            task = coordinator.upsert_task(
                str(arguments.get("team_id") or ""),
                str(arguments.get("title") or ""),
                description=str(arguments.get("description") or ""),
                owner=str(arguments.get("owner") or "") or None,
                depends_on=(
                    arguments.get("depends_on")
                    if isinstance(arguments.get("depends_on"), list) else ()
                ),
                task_id=str(arguments.get("task_id") or "") or None,
                status=str(arguments.get("status") or "pending"),
            )
            return _ok(task)
        if name == "team_task_claim":
            task = coordinator.claim_task(
                str(arguments.get("team_id") or ""),
                str(arguments.get("task_id") or ""),
                str(arguments.get("owner") or ""),
            )
            return _ok(task)
        if name == "team_send_message":
            message = coordinator.send_message(
                str(arguments.get("team_id") or ""),
                str(arguments.get("from_member") or ""),
                to_member=str(arguments.get("to_member") or "all"),
                kind=str(arguments.get("kind") or "update"),
                body=str(arguments.get("body") or ""),
            )
            return _ok(message)
    except TeamError as exc:
        return _err(str(exc), code=getattr(exc, "code", "team_error"))
    except _TEAM_DISPATCH_ERRORS as exc:
        return _err(f"team operation failed: {type(exc).__name__}: {exc}", code="team_error")
    return None


async def _dispatch_notion(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from atlas.connectors.notion import NotionAPIError, client_from_store

    try:
        client = client_from_store()
        if name == "notion_search":
            payload = await client.search(
                str(arguments.get("query") or ""),
                page_size=int(arguments.get("page_size", 20) or 20),
            )
        elif name == "notion_read_page":
            payload = await client.read_page(str(arguments.get("page_id") or ""))
        elif name == "notion_append_blocks":
            payload = await client.append_markdown(
                str(arguments.get("block_id") or ""),
                str(arguments.get("markdown") or ""),
            )
        else:
            payload = await client.create_page(
                str(arguments.get("parent_id") or ""),
                str(arguments.get("title") or ""),
                str(arguments.get("markdown") or ""),
                parent_kind=str(arguments.get("parent_kind") or "page_id"),
            )
    except NotionAPIError as exc:
        return _err(exc.detail, code="notion_error")
    except (ValueError, TypeError) as exc:
        return _err(str(exc), code="invalid_arguments")
    return _ok(payload)


async def dispatch_w9_tool(
    name: str,
    arguments: dict[str, Any],
    *,
    runtime: Any,
    event_queue: asyncio.Queue[Any],
    dispatch_child: Callable[[str, dict[str, Any]], Awaitable[Any]] | None = None,
    spill: Callable[[str, str], str | None] | None = None,
    call_id: str = "",
) -> dict[str, Any] | None:
    """Dispatch one W9 tool, or return ``None`` for names owned elsewhere."""
    if name not in W9_TOOL_NAMES:
        return None
    if str(getattr(runtime, "tool_mode", "native") or "native") == "ptc":
        return _err(
            "Direct tool calls are disabled in PTC mode. Use run_code and atlas.call_tool().",
            outcome="denied",
        )
    if name in {"persistent_shell_exec", "persistent_shell_reset", "run_tool_program"}:
        if bool(getattr(runtime, "read_only", False)):
            return _err(f"{name} is not available in a read-only run.", outcome="denied")
        if str(getattr(runtime, "mode", "") or "") == "plan":
            return _err(f"{name} is not available in plan mode.", outcome="denied")
    if name == "present_deliverable":
        return await _dispatch_deliverable(arguments, runtime, event_queue)
    if name == "run_tool_program":
        return await _dispatch_ptc(arguments, runtime, event_queue, dispatch_child, spill, call_id)
    if name.startswith("persistent_shell_"):
        return await _dispatch_shell(name, arguments, runtime)
    if name.startswith("team_"):
        result = await _dispatch_team(name, arguments, runtime)
        return result if result is not None else _err(f"unknown team tool: {name}")
    if name.startswith("notion_"):
        return await _dispatch_notion(name, arguments)
    return None
