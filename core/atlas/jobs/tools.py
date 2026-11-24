"""Model-facing tool definitions over :class:`atlas.jobs.engine.JobEngine`.

Nothing registers itself at import time.  The composition root calls
:func:`job_engine_tool_registrations` and hands each dict to
``atlas.engine.tools.registry.registry.register`` once the engine exists.
Handlers are async and return the ToolRegistry multimodal envelope.
"""

from __future__ import annotations

import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from atlas.jobs.engine import JobEngine, JobEngineError, JobNotFoundError, JobState
from atlas.safety.sandbox_policy import SANDBOX_MODES, resolve_execution_policy

JOB_ENGINE_TOOLSET = "jobs-engine"

JOB_ENGINE_TOOLS = [
    {
        "name": "job_engine_start",
        "description": (
            "Start a background command and return its job id immediately. "
            "Output is captured (bounded) and the job survives the current turn. "
            "Use job_engine_status / job_engine_output to observe it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "array", "items": {"type": "string"}, "minItems": 1,
                    "description": "argv to execute directly, no shell.",
                },
                "label": {"type": "string", "description": "Short human-readable label."},
                "kind": {
                    "type": "string",
                    "description": (
                        "Job kind used as the id prefix "
                        "(lowercase letters/digits/hyphens)."
                    ),
                },
                "cwd": {"type": "string", "description": "Working directory."},
                "timeout_seconds": {
                    "type": "number", "exclusiveMinimum": 0,
                    "description": (
                        "Maximum runtime; the process tree is terminated when it elapses."
                    ),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_engine_status",
        "description": "Return one job's lifecycle state, exit code, pid and error.",
        "parameters": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_engine_output",
        "description": (
            "Return the retained stdout and stderr tails of a job, plus byte counts "
            "and how many bytes were dropped by the bound."
        ),
        "parameters": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_engine_cancel",
        "description": "Cancel a queued or running job; subprocess trees are terminated.",
        "parameters": {
            "type": "object",
            "properties": {"job_id": {"type": "string"}},
            "required": ["job_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "job_engine_list",
        "description": "List every job this engine knows, newest submission last.",
        "parameters": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
]


def _envelope(data: Any, *, is_error: bool = False) -> dict[str, Any]:
    text = data.get("error") if is_error and isinstance(data, dict) else json.dumps(
        data, ensure_ascii=False, default=str,
    )
    return {
        "_multimodal": True,
        "content": [{"type": "text", "text": str(text)}],
        "data": data,
        "is_error": is_error,
    }


def _resolved_path(value: Any) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return Path(os.path.expandvars(os.path.expanduser(value))).resolve()
    except (OSError, ValueError):
        return None


def _path_within(path: Path, root: Path) -> bool:
    same = os.path.normcase(str(path)) == os.path.normcase(str(root))
    if same:
        return True
    try:
        return path.is_relative_to(root)
    except (OSError, ValueError):
        return False


def _workspace_from_context(args: dict[str, Any], kwargs: dict[str, Any]) -> Path | None:
    """The workspace fence for a job call.

    The kernel tool node injects ``_atlas_workspace`` for local-execution tools;
    the job-engine toolset gets the same field once R1-5 wires it.  Until then
    accept an explicit dispatch ``workspace`` kwarg or the active runtime bound
    to the dispatch ``session_id`` so the gate still has a real root instead of
    silently using the model-supplied ``cwd`` as its own authority.
    """
    workspace = _resolved_path(args.get("_atlas_workspace"))
    if workspace is not None:
        return workspace
    workspace = _resolved_path(kwargs.get("workspace"))
    if workspace is not None:
        return workspace
    session_id = str(kwargs.get("session_id") or "").strip()
    if session_id:
        try:
            from atlas.engine.tool_registry import _active_contexts

            active = _active_contexts.get(session_id)
            runtime = active[1] if active else None
            workspace = _resolved_path(getattr(runtime, "workspace", None))
            if workspace is not None:
                return workspace
        except (
            ImportError,
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            RuntimeError,
            ValueError,
        ):
            pass
    return None


def _precheck_job_command(command: list[str], cwd: str) -> None:
    """Static high-risk gate for the argv, before the job is registered."""
    from atlas.safety.shell_sandbox import precheck_command

    shell = "pwsh" if os.name == "nt" else "bash"
    joined = " ".join(command)
    result = precheck_command(joined, shell=shell, workdir=cwd)
    if result.requires_approval and str(result.severity or "high") in {"high", "critical"}:
        labels = ", ".join(result.labels)
        raise JobEngineError(
            f"job_engine_start command blocked by static precheck ({labels}); "
            "this tool has no approval channel. Run it through local_shell with "
            "an explicit approval instead."
        )


def build_job_engine_tool_handlers(
    engine: JobEngine,
) -> dict[str, Callable[..., Awaitable[dict[str, Any]]]]:
    """``{tool_name: handler(args, **kwargs)}`` bound to one engine."""

    async def start(args: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        try:
            command = args.get("command")
            if not isinstance(command, (list, tuple)) or not command:
                raise JobEngineError("command must be a non-empty array of strings")
            argv = [str(item) for item in command]
            declared_mode = str(args.get("_atlas_sandbox_mode") or "").strip()
            if declared_mode and declared_mode not in SANDBOX_MODES:
                raise JobEngineError(
                    f"unknown sandbox mode: {declared_mode!r}; expected one of "
                    f"{', '.join(SANDBOX_MODES)}"
                )
            workspace = _workspace_from_context(args, kwargs)
            mode = declared_mode or (
                "workspace-write" if workspace is not None else "danger-full-access"
            )
            if mode == "read-only":
                # A background argv can spawn any writer; there is no OS-level
                # read-only boundary on this path, so read-only must refuse it.
                raise JobEngineError(
                    "job_engine_start is not permitted under read-only: a background "
                    "command cannot be confined to a read-only filesystem."
                )
            if mode in {"workspace-write", "read-only"} and workspace is None:
                raise JobEngineError(
                    "job_engine_start requires a workspace context for sandbox mode "
                    f"{mode!r}; the caller must pass _atlas_workspace."
                )
            cwd_path = _resolved_path(args.get("cwd")) or workspace
            if workspace is not None and cwd_path is not None:
                if not _path_within(cwd_path, workspace):
                    raise JobEngineError(
                        f"job cwd {cwd_path} is outside the active workspace {workspace}"
                    )
            cwd = str(cwd_path) if cwd_path is not None else None
            if cwd is not None and not Path(cwd).is_dir():
                raise JobEngineError(f"job cwd does not exist: {cwd}")
            _precheck_job_command(argv, cwd or os.getcwd())
            policy = resolve_execution_policy(mode, str(workspace)) if workspace is not None else None
            view = await engine.submit(
                str(args.get("kind") or "command"),
                label=str(args.get("label") or ""),
                command=argv,
                cwd=cwd,
                max_runtime=args.get("timeout_seconds"),
                sandbox_policy=policy,
            )
        except (JobEngineError, ValueError, TypeError) as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(view.to_dict())

    async def status(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            view = engine.require(str(args.get("job_id") or ""))
        except JobNotFoundError as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(view.to_dict())

    async def output(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            payload = engine.output(str(args.get("job_id") or "")).to_dict()
        except JobNotFoundError as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope(payload)

    async def cancel(args: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        try:
            changed = await engine.cancel(str(args.get("job_id") or ""))
            view = engine.require(str(args.get("job_id") or ""))
        except JobNotFoundError as exc:
            return _envelope({"error": str(exc)}, is_error=True)
        return _envelope({"cancelled": changed, "job": view.to_dict()})

    async def list_jobs(_args: dict[str, Any] | None = None, **_kwargs: Any) -> dict[str, Any]:
        return _envelope({"jobs": [view.to_dict() for view in engine.list()]})

    return {
        "job_engine_start": start,
        "job_engine_status": status,
        "job_engine_output": output,
        "job_engine_cancel": cancel,
        "job_engine_list": list_jobs,
    }


def job_engine_tool_definitions() -> list[dict[str, Any]]:
    """Schemas only; useful for manifests and tests without an engine."""
    return [dict(tool) for tool in JOB_ENGINE_TOOLS]


def job_engine_tool_registrations(engine: JobEngine) -> list[dict[str, Any]]:
    """Keyword dicts ready for ``registry.register`` (async handlers)."""
    handlers = build_job_engine_tool_handlers(engine)
    start = handlers["job_engine_start"]

    async def registered_start(
        args: dict[str, Any], *, session_id: str = "",
    ) -> dict[str, Any]:
        from atlas.agent.tool_node import _execution_sandbox_mode
        from atlas.engine.tool_registry import _active_contexts

        active = _active_contexts.get(session_id)
        runtime = active[1] if active else None
        if runtime is None or getattr(runtime, "sandbox_enabled", False):
            return _envelope({"error": "A native job requires an active local execution context."}, is_error=True)
        workspace = getattr(runtime, "workspace", None)
        if not workspace or str(workspace).startswith("ssh://"):
            return _envelope({"error": "A native job requires a selected local workspace."}, is_error=True)
        mode = _execution_sandbox_mode(runtime, str(getattr(runtime, "permission_mode", "")))
        return await start({**args, "_atlas_workspace": workspace, "_atlas_sandbox_mode": mode})

    handlers["job_engine_start"] = registered_start
    return [
        {
            "name": tool["name"],
            "toolset": JOB_ENGINE_TOOLSET,
            "schema": tool,
            "handler": handlers[tool["name"]],
            "is_async": True,
            "description": tool.get("description", ""),
        }
        for tool in JOB_ENGINE_TOOLS
    ]


__all__ = [
    "JOB_ENGINE_TOOLSET",
    "JOB_ENGINE_TOOLS",
    "JobState",
    "build_job_engine_tool_handlers",
    "job_engine_tool_definitions",
    "job_engine_tool_registrations",
]
