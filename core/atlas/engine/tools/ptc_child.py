"""Isolated child host for Programmatic Tool Calling programs.

The parent (:func:`atlas.engine.tools.ptc_executor.execute_program`) validates
the program and launches this module with ``python -I``. The child reads a JSON
config line, executes the program through the same AST/loop guards, and speaks a
line-delimited RPC for every tool call:

    child -> parent  {"type":"call","id":"...","name":"...","args":{...}}
    parent -> child  {"type":"result","id":"...","ok":true,"result":...}
    child -> parent  {"type":"done","result":...,"tool_calls":N,"loop_iterations":N}

Keeping user code in this process means a CPU-bound expression or a memory
spike can only stall the child; the parent kills its whole process tree on the
deadline. The child never imports Atlas server modules and inherits a filtered
environment.
"""

from __future__ import annotations

import asyncio
import json
import sys
from typing import Any

from atlas.engine.tools.ptc_executor import (
    PtcError,
    PtcLimits,
    _execute_in_child,
    _json_default,
)

__all__ = ["main"]

_PENDING: dict[str, asyncio.Future[dict[str, Any]]] = {}
_COUNTER = {"value": 0}
_WRITE_LOCK = asyncio.Lock()


def _send(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, default=_json_default) + "\n")
    sys.stdout.flush()


async def _read_message() -> dict[str, Any] | None:
    line = await asyncio.to_thread(sys.stdin.readline)
    if not line:
        return None
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


async def _reader() -> None:
    while True:
        message = await _read_message()
        if message is None:
            for future in _PENDING.values():
                if not future.done():
                    future.set_exception(RuntimeError("parent closed the PTC channel"))
            _PENDING.clear()
            return
        if message.get("type") != "result":
            continue
        call_id = str(message.get("id") or "")
        future = _PENDING.pop(call_id, None)
        if future is None or future.done():
            continue
        future.set_result(message)


async def _call_tool(name: str, args: dict[str, Any] | None = None) -> Any:
    _COUNTER["value"] += 1
    call_id = f"c{_COUNTER['value']}"
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    _PENDING[call_id] = future
    async with _WRITE_LOCK:
        _send({
            "type": "call", "id": call_id, "name": str(name or ""),
            "args": dict(args or {}),
        })
    response = await future
    if not response.get("ok"):
        raise _ToolCallDenied(
            str(response.get("error") or "tool call denied"),
            str(response.get("code") or "tool_call_failed"),
        )
    return response.get("result")


class _ToolCallDenied(PtcError):
    default_code = "tool_call_failed"


async def _main() -> int:
    config = await _read_message()
    if config is None or config.get("type") != "config":
        _send({"type": "error", "code": "child_protocol", "detail": "missing config"})
        return 2
    source = str(config.get("source") or "")
    raw_limits = config.get("limits")
    limits = PtcLimits(**raw_limits) if isinstance(raw_limits, dict) else PtcLimits()
    allowed = config.get("allowed_tools")
    allowed_tools = list(allowed) if isinstance(allowed, list) else None
    reader_task = asyncio.create_task(_reader())
    try:
        outcome = await _execute_in_child(
            source,
            call_tool=_call_tool,
            allowed_tools=allowed_tools,
            limits=limits,
            cancel_event=None,
        )
    except PtcError as exc:
        _send({"type": "error", "code": exc.code, "detail": str(exc)})
        return 0
    except asyncio.CancelledError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            MemoryError, OverflowError, RecursionError) as exc:
        _send({
            "type": "error", "code": "program_error",
            "detail": f"{type(exc).__name__}: {exc}",
        })
        return 0
    finally:
        reader_task.cancel()
        try:
            await reader_task
        except asyncio.CancelledError:
            pass
    _send({
        "type": "done",
        "result": outcome["result"],
        "tool_calls": outcome["tool_calls"],
        "loop_iterations": outcome["loop_iterations"],
    })
    return 0


def main() -> int:
    try:
        return asyncio.run(_main())
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())