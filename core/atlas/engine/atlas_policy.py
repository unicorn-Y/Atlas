"""Atlas in-process policy checks for tool execution.

The chat loop can call :func:`pre_tool_call`, :func:`post_tool_call`, and
:func:`wait_before_model_request` directly. This module does not register with
or import a third-party plugin manager.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_checkpoint_lock = threading.Lock()
_ATLAS_WRITE_TOOLS = {
    "project_note", "create_checkpoint", "restore_checkpoint",
    "kanban_create_board", "kanban_create_task", "kanban_update_task",
    "kanban_create", "kanban_update",
    "create_document", "create_spreadsheet", "create_presentation", "run_checks",
    "review_document",
    "delegate_task", "delegate_parallel", "subtask_message",
    # Node REPL executes arbitrary JS in a persistent child process; treat every
    # call as a write so ask_writes/checkpoints and plan-mode gates cover it.
    "node_repl",
    # X2 computer surface (legacy alias names); observe is read-only and
    # browser_*/clipboard-style names are classified via is_x2_write_tool.
    "computer_window", "computer_mouse", "computer_keyboard", "computer_clipboard",
}


def install_atlas_policy_plugin() -> None:
    """Compatibility no-op; Atlas calls policy hooks directly from its engine loop."""
    return None


def pre_tool_call(tool_name: str = "", args: dict[str, Any] | None = None, **kwargs: Any):
    return _pre_tool_call(tool_name, args, **kwargs)


def post_tool_call(tool_name: str = "", result: str = "", **kwargs: Any):
    return _post_tool_call(tool_name, result, **kwargs)


def pre_verify(**kwargs: Any):
    return _pre_verify(**kwargs)


def _active(session_id: str = "") -> tuple[Any, Any, Any] | None:
    from atlas.engine.tool_registry import _active_contexts, _context

    if session_id and session_id in _active_contexts:
        return _active_contexts[session_id]

    agent = getattr(_context, "agent", None)
    runtime = getattr(_context, "runtime", None)
    loop = getattr(_context, "loop", None)
    return (agent, runtime, loop) if agent is not None and runtime is not None and loop else None


def _write_tool(name: str, args: dict[str, Any]) -> bool:
    if name in _ATLAS_WRITE_TOOLS or name in {
        "write_file", "patch", "terminal", "execute_code", "delegate_task", "delegate_parallel",
    }:
        return True
    try:
        from atlas.tools.x2.permissions import is_x2_write_tool

        if is_x2_write_tool(name):
            return True
    except ImportError:  # pragma: no cover - X2 module always ships with Atlas
        pass
    if name == "process_manage":
        return args.get("action", "list") in {
            "start", "write_stdin", "terminate", "kill", "submit", "close", "handoff",
        }
    if name == "local_process":
        return args.get("action", "list") in {
            "start", "run", "write_stdin", "submit", "submit_stdin",
            "close_stdin", "handoff", "terminate", "kill", "close",
        }
    if name == "local_file":
        return args.get("action") in {"write", "append", "mkdir", "copy", "move", "delete"}
    if name in {"local_edit", "local_shell", "local_exec", "execute_command", "run_script",
                "node_repl", "run_code"}:
        return True
    return name.startswith(("custom_", "mcp-", "mcp_", "mcp__"))


_PLAN_READ_COMMAND = re.compile(
    r"^\s*(?:git\s+(?:-C\s+\S+\s+)?(?:status|log|diff|show)\b"
    r"|rg\b|ls\b|dir\b|cat\b|type\b|get-content\b)(?:\s|$)", re.I,
)

#: Shell forms whose effect is destructive regardless of the platform wording.
#: The command analyzer remains the detailed classifier; this coarse list makes
#: guarded/auto fail toward a prompt even when the analyzer sees no match.
_DANGEROUS_COMMAND_RE = re.compile(
    r"(?is)(?:^|[\s;&|])(?:"
    r"rm\s+(?:-[a-z]*[rf][a-z]*\s+)+"
    r"|del\s+/[fq]"
    r"|rmdir\s+/s"
    r"|remove-item\b[^\n]*-recurse"
    r"|format\s+[a-z]:"
    r"|diskpart\b"
    r"|mkfs(?:\.\w+)?\b"
    r"|dd\s+if="
    r"|shutdown\s+/"
    r")",
)


def _plan_command_is_read_only(command: str) -> bool:
    """Allow the small read-only shell surface used by plan mode."""
    if any(token in command for token in (";", "|", "&", "`", "$(", ">", "<", "\n", "\r")):
        return False
    return bool(_PLAN_READ_COMMAND.match(command))


def _call_async(loop: asyncio.AbstractEventLoop, callback: Any, *args: Any) -> Any:
    result = callback(*args)
    if inspect.isawaitable(result):
        async def await_result() -> Any:
            return await result

        return asyncio.run_coroutine_threadsafe(await_result(), loop).result(timeout=310)
    return result


async def _wait_if_paused(runtime: Any) -> bool:
    """Wait while paused; return True when cancellation wins the race."""
    pause_event = getattr(runtime, "pause_event", None)
    cancel_event = getattr(runtime, "cancel_event", None)
    if pause_event is None or pause_event.is_set():
        return bool(cancel_event is not None and cancel_event.is_set())
    if cancel_event is not None and cancel_event.is_set():
        return True
    pause_task = asyncio.create_task(pause_event.wait())
    cancel_task = asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
    tasks = {pause_task, *([cancel_task] if cancel_task else [])}
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return cancel_task in done and cancel_task.result()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def wait_before_model_request(runtime: Any, loop: asyncio.AbstractEventLoop) -> bool:
    """Block the Atlas engine worker thread before a provider call while Atlas is paused."""
    return bool(_call_async(loop, _wait_if_paused, runtime))


#: ZCode's permission modes, plus the Atlas names they subsume.
#:
#: ``build`` behaves like Atlas' ``ask_writes`` (asks before any mutation),
#: ``yolo`` is ``full_access``, ``edit`` auto-allows file edits but asks for
#: shell/other writes, ``guarded`` auto-allows safe work and asks only when the
#: risk grader or command analyzer flags danger, and ``auto`` reserves the
#: broad automation tier (asks only for critical operations).
#:
#: The vocabulary and alias map are owned by :mod:`atlas.permission_modes`; the
#: names below stay re-exported because existing callers import them here.
from atlas.permission_modes import (
    APPROVAL_MODES as MODE_POLICY_MODES,
)
from atlas.permission_modes import normalize_permission_mode as _normalize_permission_mode
_MODE_EXEMPT_TOOLS = frozenset({
    "update_plan", "EnterPlanMode", "ExitPlanMode", "get_context_remaining",
    "read_tool_history", "tool_search", "request_user_input",
    "request_user_input_async", "AskUserQuestion", "concludeTurn",
    "todo", "todo_list", "todo_write",
})
_FILE_EDIT_TOOLS = frozenset({
    "write_file", "write", "edit", "edit_file", "apply_patch", "patch",
    "notebook_edit", "local_edit", "local_edit_batch",
})


def normalize_permission_mode(mode: Any) -> str:
    """Map a user-facing ZCode mode onto the internal policy name."""
    return _normalize_permission_mode(mode)


def is_file_edit_call(tool_name: str, arguments: Mapping[str, Any] | None = None) -> bool:
    """True when the call only changes files through the editor/write surface."""
    name = str(tool_name or "")
    if name in _FILE_EDIT_TOOLS:
        return True
    if name == "local_file":
        action = str((arguments or {}).get("action") or "").lower()
        return action in {"write", "append", "mkdir", "copy", "move", "delete"}
    return False


def _command_for_policy(
    tool_name: str, arguments: Mapping[str, Any] | None = None,
) -> str:
    """The command-like text a guarded/auto decision should inspect."""
    args = arguments if isinstance(arguments, Mapping) else {}
    name = str(tool_name or "")
    if name == "local_exec":
        executable = str(args.get("executable") or args.get("command") or "")
        argv = args.get("args") or args.get("argv")
        parts = [str(part) for part in argv] if isinstance(argv, list) else (
            [str(argv)] if argv else []
        )
        return " ".join(part for part in [executable, *parts] if part)
    if name in {"terminal", "local_shell", "exec_command", "execute_command",
                "run_script", "powershell"}:
        return str(args.get("command") or args.get("cmd") or "")
    if name in {"execute_code", "run_code", "node_repl"}:
        return str(args.get("code") or args.get("source") or "")
    if name == "local_process" and str(args.get("action") or "") in {"start", "run"}:
        executable = str(args.get("executable") or "")
        argv = args.get("argv") or args.get("args")
        joined = " ".join(str(part) for part in argv) if isinstance(argv, list) else str(argv or "")
        return " ".join(part for part in [executable, joined] if part) or str(
            args.get("command") or args.get("cmd") or ""
        )
    return ""


def mode_requires_approval(
    mode: Any,
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    is_write: bool | None = None,
    workspace: str | None = None,
) -> bool:
    """Whether the active permission mode must prompt before this call.

    This is a pure policy decision; the kernel/tool gate owns the prompt. The
    function deliberately returns ``False`` for ``read_only``/``plan``: those
    modes reject mutations outright, they never convert them into a question.
    """
    name = str(tool_name or "")
    args = arguments if isinstance(arguments, Mapping) else {}
    resolved = normalize_permission_mode(mode)
    if resolved in {"", "full_access", "read_only", "plan"}:
        return False
    if name in _MODE_EXEMPT_TOOLS:
        return False
    write = _write_tool(name, dict(args)) if is_write is None else bool(is_write)
    if resolved == "ask_each":
        return True
    if resolved == "ask_writes":
        return write
    if resolved == "auto_file":
        return write and not is_file_edit_call(name, args)
    if resolved == "edit":
        return write and not is_file_edit_call(name, args)
    if resolved in {"guarded", "auto"}:
        command = _command_for_policy(name, args)
        if command and _DANGEROUS_COMMAND_RE.search(command):
            return True
        from atlas.safety.approval_service import classify_risk

        try:
            risk, operation = classify_risk(name, args, workspace=workspace)
        except (ValueError, TypeError, KeyError, AttributeError):
            risk, operation = None, ""
        if resolved == "auto":
            return (
                risk in {"high", "critical"}
                or operation in {
                    "credential_change", "install_script", "out_of_bounds_write",
                    "destructive_write", "sandbox_escalation",
                }
            )
        if risk in {"high", "critical"}:
            return True
        if operation in {
            "credential_change", "install_script", "out_of_bounds_write",
            "destructive_write", "sandbox_escalation",
        }:
            return True
        command = _command_for_policy(name, args)
        if command:
            try:
                from atlas.safety.command_approval import analyze_command

                assessment = analyze_command(command, cwd=workspace or None)
            except (ImportError, OSError, RuntimeError, ValueError, TypeError):
                assessment = None
            if assessment is not None and assessment.verdict in {"review", "deny"}:
                return True
        return False
    # Unknown modes stay conservative: a mutation still asks.
    return write


def mode_auto_allows(
    mode: Any,
    tool_name: str,
    arguments: Mapping[str, Any] | None = None,
    *,
    is_write: bool | None = None,
    workspace: str | None = None,
) -> bool:
    """True for a mode-policy mode that may run this call without a prompt."""
    resolved = normalize_permission_mode(mode)
    if resolved not in MODE_POLICY_MODES:
        return False
    return not mode_requires_approval(
        resolved, tool_name, arguments, is_write=is_write, workspace=workspace,
    )


def _blocked(
    runtime: Any,
    loop: asyncio.AbstractEventLoop,
    name: str,
    kwargs: dict[str, Any],
    message: str,
) -> dict[str, str]:
    """Bridge Hermes pre-hook blocks to Atlas' native failure event exactly once."""
    call_id = str(kwargs.get("tool_call_id") or "")
    event_queue = getattr(runtime, "event_queue", None)
    if call_id and event_queue is not None:
        _call_async(loop, event_queue.put, {
            "type": "tool_result", "id": call_id, "name": name,
            "content": [{"type": "text", "text": message}], "is_error": True,
        })
    return {"action": "block", "message": message}


def _checkpoint_first_write(agent: Any, runtime: Any, loop: asyncio.AbstractEventLoop) -> str | None:
    """Snapshot the current local or SSH workspace once before its first write."""
    if getattr(runtime, "atlas_write_checkpoint_created", False):
        return None
    workspace = str(getattr(runtime, "workspace", "") or "")
    try:
        with _checkpoint_lock:
            if getattr(runtime, "atlas_write_checkpoint_created", False):
                return None
            if workspace.startswith("ssh://"):
                callback = getattr(runtime, "ssh_checkpoint_callback", None)
                if callback is None:
                    return "SSH 写操作缺少检查点通道，操作已取消。"
                _call_async(loop, callback, "create", {"paths": ["."]})
            else:
                if not workspace:
                    return "当前对话没有工作目录，无法创建写前检查点。"
                store = getattr(agent, "checkpoints", None)
                if store is None:
                    return "当前对话没有检查点存储，写操作已取消。"
                store.create_checkpoint(
                    workspace, ["."], run_id=getattr(runtime, "run_id", None),
                    conversation_id=getattr(runtime, "conversation_id", None),
                )
            runtime.atlas_write_checkpoint_created = True
    except Exception as exc:
        logger.warning(
            "atlas_policy.first_write_checkpoint_failed", error=str(exc), exc_info=True,
        )
        return f"写前检查点创建失败，操作已取消：{exc}"
    return None


def _pre_tool_call(
    tool_name: str = "", args: dict[str, Any] | None = None, **kwargs: Any,
) -> dict[str, str] | None:
    active = _active(str(kwargs.get("session_id") or ""))
    if active is None:
        return None
    agent, runtime, loop = active
    arguments = dict(args or {})
    name = str(tool_name)
    emit_failure_event = bool(kwargs.get("emit_failure_event", True))

    def block(message: str) -> dict[str, str]:
        """Return a policy block, optionally without a second native event.

        The kernel's pre-execute stage turns a block into the scheduler's own
        tool-result error, so it passes ``emit_failure_event=False`` to keep
        one result per call. Older direct callers keep the original behavior.
        """
        if emit_failure_event:
            return _blocked(runtime, loop, name, kwargs, message)
        return {"action": "block", "message": message}

    if getattr(runtime, "pause_event", None) is not None and _call_async(loop, _wait_if_paused, runtime):
        return block("运行已取消，工具未执行。")
    from atlas.engine.tool_permissions import tool_allowed
    if name != "tool_call" and not tool_allowed(
        name, getattr(runtime, "tool_allow", None), getattr(runtime, "tool_deny", []),
    ):
        return block("当前子任务不允许使用这项工具。")
    mode = normalize_permission_mode(getattr(runtime, "permission_mode", "full_access"))
    is_write = _write_tool(name, arguments)
    if getattr(runtime, "mode", "act") == "plan" and name == "terminal":
        is_write = not _plan_command_is_read_only(str(arguments.get("command") or arguments.get("cmd") or ""))
    if (mode == "read_only" or getattr(runtime, "mode", "act") == "plan"
            or bool(getattr(runtime, "read_only", False))) and is_write:
        # 审查链例外：delegate/review/submit 工具**精确出现**在运行 tool_allow 里时放行
        # （目前只有 /review 拦截会这样配置只读运行）；普通只读会话 tool_allow 不含它们，照旧拦截。
        allow = getattr(runtime, "tool_allow", None)
        review_allowed = (
            name in {"delegate_task", "review_command", "submit_findings"}
            and isinstance(allow, (list, tuple)) and name in allow
        )
        if not review_allowed:
            return block("当前对话是只读模式，不能执行写操作。")

    workspace = str(getattr(runtime, "workspace", "") or "")
    if (workspace.startswith("ssh://") and name == "patch"
            and (arguments.get("patch") or arguments.get("replace_all")
                 or arguments.get("mode") == "patch")):
        return block(
            "SSH 文件编辑仅支持唯一 old_string/new_string 精确替换；不支持 V4A patch 或 replace_all。",
        )

    callback = getattr(runtime, "user_hook_callback", None)
    from atlas.engine.tool_registry import _ALIASES, NATIVE_FILE_TOOLS

    if name in NATIVE_FILE_TOOLS:
        candidates = [str(arguments.get("path") or ".")]
        if arguments.get("destination"):
            candidates.append(str(arguments["destination"]))
        if name == "patch" and arguments.get("patch"):
            patch_text = str(arguments["patch"])
            candidates = re.findall(
                r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", patch_text, re.M,
            )
            for source, destination in re.findall(
                r"^\*\*\* Move File: (.+?)\s*->\s*(.+)$", patch_text, re.M,
            ):
                candidates.extend((source, destination))
            move_destinations = re.findall(r"^\*\*\* Move to: (.+)$", patch_text, re.M)
            candidates.extend(move_destinations)
        workspace = str(getattr(runtime, "workspace", "") or "")
        if not workspace.startswith("ssh://") and getattr(runtime, "allowed_paths", None):
            roots = [
                Path(item).expanduser().resolve()
                for item in [*runtime.allowed_paths, workspace] if item
            ]
            for candidate in candidates:
                path = Path(candidate).expanduser()
                resolved = (path if path.is_absolute() else Path(workspace) / path).resolve()
                if not any(resolved == root or root in resolved.parents for root in roots):
                    return block("这条路径超出了当前允许访问的目录范围。")

    atlas_tool_names = {
        str(item.get("function", {}).get("name", ""))
        for item in agent._model_facing_tools()
    }
    if callback and (
        name in NATIVE_FILE_TOOLS or (name not in _ALIASES and name not in atlas_tool_names)
    ):
        outcome = _call_async(loop, callback, "tool.before", {
            "tool_name": name, "parameters": arguments,
        })
        if isinstance(outcome, dict) and outcome.get("blocked"):
            return block(str(outcome.get("reason", "Blocked by hook")))

    approvals_enabled = bool(kwargs.get("enable_approvals", True))
    needs_approval = approvals_enabled and mode_requires_approval(
        mode, name, arguments, is_write=is_write, workspace=workspace,
    )
    approved_arguments: dict[str, Any] | None = None
    if needs_approval:
        approval = getattr(runtime, "approval_callback", None)
        if approval is None:
            return block("当前对话没有可用的审批通道，写操作已取消。")
        call_id = str(kwargs.get("tool_call_id") or "atlas-tool")
        choice = _call_async(loop, approval, f"approval:{call_id}", name, arguments)
        from atlas.safety.permission_broker import decision_from_answer

        decision = decision_from_answer(choice, request_id=f"approval:{call_id}")
        if not decision.allowed:
            return block("操作未获允许，因此已取消。")
        # ZCode's permission port carries argument replacement on the allow
        # answer. The kernel applies it after this hook returns; the tool gate
        # must fingerprint the effective arguments so the second gate never
        # re-prompts for the original payload.
        if decision.modified_input is not None or decision.input_adjustments:
            approved_arguments = decision.adjusted_arguments(arguments)
        effective_arguments = approved_arguments if approved_arguments is not None else arguments
        if not name.startswith("mcp__"):
            from atlas.engine.tool_registry import _approval_fingerprint, _translate

            approved = getattr(runtime, "atlas_preapproved_writes", None)
            if approved is not None:
                atlas_name, atlas_args = _translate(name, effective_arguments, runtime)
                approved.add(_approval_fingerprint(atlas_name, atlas_args))
        # The tool gate that may run after this hook consumes these ids and
        # skips its own prompt: one approval per call, never two.
        approved_ids = getattr(runtime, "_mode_preapproved_call_ids", None)
        if not isinstance(approved_ids, set):
            approved_ids = set()
            try:
                setattr(runtime, "_mode_preapproved_call_ids", approved_ids)
            except (AttributeError, TypeError):
                approved_ids = None
        if approved_ids is not None:
            approved_ids.add(str(kwargs.get("tool_call_id") or "atlas-tool"))

    if (
        is_write and name in NATIVE_FILE_TOOLS
        and hasattr(agent, "_checkpoint_path")
        and not str(runtime.workspace or "").startswith("ssh://")
        and bool(kwargs.get("enable_checkpoints", True))
    ):
        try:
            for candidate in candidates:
                checkpoint = agent._checkpoint_path(candidate, runtime.workspace, runtime.run_id, runtime.conversation_id)
                _call_async(loop, runtime.event_queue.put, {
                    "type": "checkpoint_created", "checkpoint": checkpoint, "tool": name,
                })
        except Exception as exc:
            logger.warning(
                "atlas_policy.write_checkpoint_failed", tool=name,
                error=str(exc), exc_info=True,
            )
            return block(f"写前检查点创建失败，操作已取消：{exc}")
    if is_write and name.startswith("mcp__"):
        failure = _checkpoint_first_write(agent, runtime, loop)
        if failure:
            return block(failure)
    if approved_arguments is not None and dict(approved_arguments) != dict(arguments):
        # The kernel consumes this replacement after the pre-execute stage; the
        # original call payload on disk stays untouched (audit shows the ask).
        return {"action": "replace", "arguments": dict(approved_arguments)}
    return None


def _post_tool_call(
    tool_name: str = "", args: dict[str, Any] | None = None, result: Any = None, **_kwargs: Any,
) -> None:
    active = _active(str(_kwargs.get("session_id") or ""))
    if active is None:
        return None
    agent, runtime, loop = active
    from atlas.agent.verification_stop import requires_verification
    from atlas.engine.tool_registry import NATIVE_FILE_TOOLS

    payload = result
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    if str(tool_name) in {"write_file", "patch"} and isinstance(payload, dict) and not payload.get("error"):
        path = str((args or {}).get("path") or "")
        if path and requires_verification(path):
            runtime.changed_paths.add(path)
            runtime.verification_passed = False
    callback = getattr(runtime, "user_hook_callback", None)
    atlas_tool_names = {
        str(item.get("function", {}).get("name", ""))
        for item in agent._model_facing_tools()
    }
    if callback and (str(tool_name) in NATIVE_FILE_TOOLS or str(tool_name) not in atlas_tool_names):
        _call_async(loop, callback, "tool.after", {
            "tool_name": str(tool_name), "parameters": dict(args or {}),
            "result": result,
        })
    return None


def _pre_verify(session_id: str = "", changed_paths: list[str] | None = None, attempt: int = 0, **_kwargs: Any) -> dict[str, str] | None:
    """Keep the Atlas engine stop gate running until Atlas has fresh check evidence."""
    active = _active(session_id)
    if active is None:
        return None
    _, runtime, loop = active
    from atlas.agent.verification_stop import requires_verification
    from atlas.config import get_config

    paths = sorted(path for path in set(changed_paths or []) | runtime.changed_paths if requires_verification(path))
    if not paths or runtime.verification_passed or attempt >= 2 or not get_config().get("agent.verify_before_stop", True):
        return None
    runtime.verify_nudge_sent = True
    if runtime.event_queue is not None:
        _call_async(loop, runtime.event_queue.put, {"type": "run_verify_nudge", "data": {"changed_paths": paths[:8]}})
    return {"action": "continue", "message": "完成前请验证本次代码改动：运行相关测试或检查，修复失败，再报告验证结果。改动文件：" + ", ".join(paths[:8])}
