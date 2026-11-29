"""Kernel-facing ``node_repl`` tool: a persistent JavaScript REPL.

The shell lives in :mod:`atlas.tools.node_repl`; this module owns the model
schema, the process-wide manager singleton and the tool-result envelope. It is
registered by :func:`atlas.engine.kernel.tools.kernel_tool_schemas` and
dispatched by the Atlas kernel loop, next to the other workspace tools.

``node_repl`` is a write-capable tool (it runs arbitrary JavaScript in the
workspace), so evaluation is refused in read-only and plan runs, and it is not
listed in ``READ_ONLY_TOOLS`` so the scheduler and plan-mode classifier treat it
as a mutation.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import threading
from typing import Any

from atlas.tools.node_repl import (
    NodeReplError,
    NodeReplManager,
    NodeReplSessionLimitError,
    NodeReplUnavailableError,
)

TOOL_NAME = "node_repl"
_ACTIONS = ("eval", "close", "list")
_MAX_TIMEOUT_MS = 120_000
_DEFAULT_SESSION = "default"

_manager: NodeReplManager | None = None
_manager_lock = threading.Lock()
_atexit_registered = False


def get_node_repl_manager() -> NodeReplManager:
    """Process-wide manager, created lazily; no I/O happens at import."""
    global _manager, _atexit_registered
    with _manager_lock:
        if _manager is None:
            _manager = NodeReplManager()
            if not _atexit_registered:
                atexit.register(_close_at_exit)
                _atexit_registered = True
        return _manager


def set_node_repl_manager(manager: NodeReplManager | None) -> None:
    global _manager
    with _manager_lock:
        _manager = manager


async def aclose_node_repl_manager() -> int:
    """Close every live REPL session; 0 when the manager was never created."""
    manager = _manager
    if manager is None:
        return 0
    closer = getattr(manager, "aclose_all", None)
    if not callable(closer):
        return 0
    return int(await closer() or 0)


def _close_at_exit() -> None:
    manager = _manager
    if manager is None:
        return

    def close() -> None:
        try:
            manager.close_all()
        except (OSError, RuntimeError, ValueError):
            pass

    try:
        close()
    except (OSError, RuntimeError, ValueError):
        pass


def node_repl_tool_schemas() -> list[dict[str, Any]]:
    """Function schema for ``node_repl``."""
    return [
        {
            "type": "function",
            "function": {
                "name": TOOL_NAME,
                "description": (
                    "Run JavaScript in a persistent Node.js session. The session keeps "
                    "its variables, functions and classes between calls, so later evals "
                    "can reuse earlier state. Each eval runs in a node:vm context in a "
                    "child process whose working directory is the active workspace and "
                    "whose environment has credential variables removed. Calls default "
                    "to a 10000 ms timeout. Inside code, nodeRepl.write(value) writes "
                    "to stdout and nodeRepl.emitImage(dataUrlOrObject) returns a "
                    "base64 image data URL as a tool-result image (max 4 per call). "
                    "Inside code, agent.browsers.listTabs/openTab/closeTab/goto/evaluate/"
                    "screenshot drive the attached browser bridge and reject when none is "
                    "configured. Pass freshKernel=true to run this eval in a fresh vm kernel "
                    "(bindings do not leak between calls). action=eval evaluates code; "
                    "action=close terminates a session; action=list reports live sessions. "
                    "This is a write-capable tool and is refused in read-only and plan runs."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": list(_ACTIONS),
                            "description": "eval, close, or list.",
                        },
                        "code": {
                            "type": "string",
                            "description": (
                                "JavaScript to evaluate. Required for action=eval. The "
                                "last expression is returned as value; console.log is "
                                "captured as stdout and console.error as stderr."
                            ),
                        },
                        "session_id": {
                            "type": "string",
                            "description": (
                                "Session key; defaults to this conversation. Sessions "
                                "are independent processes and persist until closed."
                            ),
                        },
                        "timeoutMs": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": _MAX_TIMEOUT_MS,
                            "description": (
                                "Per-eval execution timeout in milliseconds; defaults to "
                                "10000. Exceeding it resets the session."
                            ),
                        },
                        "freshKernel": {
                            "type": "boolean",
                            "description": (
                                "Evaluate in a fresh vm kernel so declarations from earlier "
                                "evals are not visible. Defaults to the manager setting."
                            ),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }
    ]


def _ok(data: Any, text: str | None = None) -> dict[str, Any]:
    body = text if text is not None else json.dumps(data, ensure_ascii=False, default=str)
    return {"content": body, "data": data, "outcome": "completed"}


def _err(
    message: str, *, outcome: str = "failed", code: str = ""
) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": message}
    if code:
        payload["code"] = code
    return {
        "content": json.dumps(payload, ensure_ascii=False),
        "data": payload,
        "is_error": True,
        "outcome": outcome,
    }


def _conversation(runtime: Any) -> str:
    return str(getattr(runtime, "conversation_id", "") or "")


def _workspace(runtime: Any) -> str:
    return str(getattr(runtime, "workspace", "") or "").strip()


def _session_id(arguments: dict[str, Any], runtime: Any) -> str:
    explicit = str(arguments.get("session_id") or "").strip()
    if explicit:
        return explicit
    return _conversation(runtime) or _DEFAULT_SESSION


def _read_only_run(runtime: Any) -> bool:
    return (
        bool(getattr(runtime, "read_only", False))
        or str(getattr(runtime, "mode", "") or "") == "plan"
        or bool(getattr(runtime, "dynamic_plan_mode", False))
    )


def _timeout_seconds(raw: Any) -> float | None:
    if raw is None:
        return None
    value = float(raw)
    if value <= 0:
        raise ValueError("not positive")
    return min(float(_MAX_TIMEOUT_MS), value) / 1000.0


async def dispatch_node_repl(
    arguments: dict[str, Any], runtime: Any
) -> dict[str, Any]:
    """Dispatch one ``node_repl`` call and return the tool-result envelope."""
    action = str(arguments.get("action") or "").strip().lower()
    if action not in _ACTIONS:
        return _err(
            "action must be one of: eval, close, list.",
            code="invalid_arguments",
        )
    if str(getattr(runtime, "tool_mode", "native") or "native") == "ptc":
        return _err(
            "Direct tool calls are disabled in PTC mode. Use run_code and "
            "atlas.call_tool().",
            outcome="denied",
        )

    manager = get_node_repl_manager()
    session_id = _session_id(arguments, runtime)

    if action == "list":
        status = getattr(manager, "status", None)
        payload: dict[str, Any] = {"sessions": manager.list_sessions()}
        if callable(status):
            payload["status"] = status()
        return _ok(payload)

    if action == "close":
        try:
            closed = await asyncio.to_thread(manager.close, session_id)
        except NodeReplError as exc:
            return _err(str(exc), code="node_repl_error")
        return _ok({"session_id": session_id, "closed": bool(closed)})

    # action == "eval"
    if _read_only_run(runtime):
        return _err(
            "node_repl evaluates arbitrary JavaScript and is classified as a write "
            "operation; it is not available in a read-only or plan run.",
            outcome="denied",
            code="write_tool_denied",
        )
    code = arguments.get("code")
    if not isinstance(code, str) or not code.strip():
        return _err("code must be a non-empty string for action=eval.", code="invalid_arguments")
    workspace = _workspace(runtime)
    if workspace.startswith("ssh://"):
        return _err(
            "node_repl runs a local Node process and is unavailable for SSH workspaces.",
            outcome="denied",
            code="remote_workspace_unsupported",
        )
    try:
        timeout = _timeout_seconds(arguments.get("timeoutMs"))
    except (TypeError, ValueError):
        return _err(
            "timeoutMs must be a positive number of milliseconds.",
            code="invalid_arguments",
        )
    try:
        result = await asyncio.to_thread(
            manager.evaluate,
            session_id,
            code,
            timeout=timeout,
            workspace=workspace or None,
            fresh_kernel=(
                bool(arguments["freshKernel"])
                if isinstance(arguments.get("freshKernel"), bool)
                else None
            ),
        )
    except NodeReplSessionLimitError as exc:
        return _err(str(exc), code="session_limit")
    except NodeReplUnavailableError as exc:
        return _err(str(exc), code="node_unavailable")
    except NodeReplError as exc:
        return _err(str(exc), code="node_repl_error")
    except (OSError, ValueError, RuntimeError) as exc:
        return _err(f"node_repl failed: {type(exc).__name__}: {exc}", code="node_repl_error")
    payload = result.as_dict()
    images = payload.pop("images", [])
    media = [
        {
            "type": "image_url",
            "image_url": {"url": str(image.get("data_url") or "")},
            "name": str(image.get("name") or "image"),
            "image_ref": str(image.get("name") or "image"),
        }
        for image in images
        if isinstance(image, dict) and str(image.get("data_url") or "").startswith("data:image/")
    ]
    if media:
        payload["media"] = media
    note = f"\n[{len(media)} image(s) emitted by nodeRepl.emitImage]" if media else ""
    response: dict[str, Any] = {
        "content": json.dumps(payload, ensure_ascii=False, default=str) + note,
        "data": payload,
        "is_error": not result.ok,
        "outcome": "completed" if result.ok else "failed",
    }
    if result.timed_out:
        response["code"] = "node_repl_timeout"
    return response


__all__ = [
    "TOOL_NAME",
    "aclose_node_repl_manager",
    "dispatch_node_repl",
    "get_node_repl_manager",
    "node_repl_tool_schemas",
    "set_node_repl_manager",
]
