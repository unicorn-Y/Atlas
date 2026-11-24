"""W9-4: ``run_tool_program`` through the kernel tool surface."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from atlas.engine.kernel.w9_tools import dispatch_w9_tool
from atlas.engine.tools.ptc_executor import (
    PtcLimitExceeded,
    PtcLimits,
    PtcValidationError,
    execute_program,
    validate_program,
)


def _runtime(**overrides: Any) -> SimpleNamespace:
    values = {
        "conversation_id": "conv-1",
        "run_id": "run-1",
        "workspace": "",
        "tool_allow": ["run_tool_program", "read_file", "search"],
        "tool_deny": [],
        "read_only": False,
        "mode": "act",
        "tool_mode": "native",
        "cancel_event": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.unit
async def test_program_batches_calls_and_aggregates() -> None:
    calls: list[tuple[str, dict]] = []

    async def dispatch_child(name: str, args: dict) -> dict:
        calls.append((name, args))
        return {"data": {"value": args.get("n", 0) * 2}, "content": "{}"}

    queue: asyncio.Queue = asyncio.Queue()
    code = (
        "rows = []\n"
        "for i in [1, 2, 3]:\n"
        "    out = await call_tool('read_file', {'n': i})\n"
        "    rows.append(out['value'])\n"
        "result = {'doubled': rows, 'total': sum(rows)}\n"
    )
    outcome = await dispatch_w9_tool(
        "run_tool_program", {"code": code},
        runtime=_runtime(), event_queue=queue,
        dispatch_child=dispatch_child, call_id="call-1",
    )
    assert outcome is not None and not outcome.get("is_error")
    assert outcome["data"]["result"] == {"doubled": [2, 4, 6], "total": 12}
    assert outcome["data"]["tool_calls"] == 3
    assert calls == [("read_file", {"n": 1}), ("read_file", {"n": 2}), ("read_file", {"n": 3})]
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    assert [event["type"] for event in events].count("tool_call") == 3
    assert [event["type"] for event in events].count("tool_result") == 3


@pytest.mark.unit
async def test_program_denies_tool_outside_run_allowlist() -> None:
    called: list[str] = []

    async def dispatch_child(name: str, _args: dict) -> dict:
        called.append(name)
        return {"data": {}}

    outcome = await dispatch_w9_tool(
        "run_tool_program",
        {"code": "result = await call_tool('local_shell', {'command': 'whoami'})"},
        runtime=_runtime(), event_queue=asyncio.Queue(),
        dispatch_child=dispatch_child,
    )
    assert outcome is not None and outcome.get("is_error") is True
    assert "not allowed" in str(outcome.get("data")) or "not allowed" in str(outcome.get("content"))
    assert called == []


@pytest.mark.unit
async def test_program_cannot_recurse_or_escape() -> None:
    called: list[str] = []

    async def dispatch_child(name: str, _args: dict) -> dict:
        called.append(name)
        return {"data": {}}

    outcome = await dispatch_w9_tool(
        "run_tool_program",
        {"code": "first = await call_tool('run_tool_program', {'code': 'result = 1'})"},
        runtime=_runtime(), event_queue=asyncio.Queue(),
        dispatch_child=dispatch_child,
    )
    assert outcome is not None and outcome.get("is_error") is True
    assert "recursive" in str(outcome.get("data")).casefold()
    assert called == []


@pytest.mark.unit
async def test_program_rejects_dunder_escape_before_dispatch() -> None:
    async def dispatch_child(_name: str, _args: dict) -> dict:
        raise AssertionError("no tool should run")

    for code in (
        "result = __builtins__",
        "result = (1).__class__.__subclasses__()",
        "result = open('/etc/passwd').read()",
        "import os\nresult = os.name",
    ):
        outcome = await dispatch_w9_tool(
            "run_tool_program", {"code": code},
            runtime=_runtime(), event_queue=asyncio.Queue(),
            dispatch_child=dispatch_child,
        )
        assert outcome is not None and outcome.get("is_error") is True, code


@pytest.mark.unit
async def test_program_denied_in_read_only_and_plan_mode() -> None:
    for runtime in (_runtime(read_only=True), _runtime(mode="plan")):
        outcome = await dispatch_w9_tool(
            "run_tool_program", {"code": "result = 1"},
            runtime=runtime, event_queue=asyncio.Queue(),
            dispatch_child=None,
        )
        assert outcome is not None and outcome.get("is_error") is True
        assert outcome.get("outcome") == "denied"


@pytest.mark.unit
async def test_program_without_dispatcher_is_denied() -> None:
    outcome = await dispatch_w9_tool(
        "run_tool_program", {"code": "result = 1"},
        runtime=_runtime(), event_queue=asyncio.Queue(),
    )
    assert outcome is not None and outcome.get("outcome") == "denied"

@pytest.mark.unit
@pytest.mark.parametrize("code", [
    "result = (x for x in [1]).gi_frame",
    "result = (1).__traceback__.tb_frame",
    "result = (1).__class__",
    "result = 'a'.format(1)",
    "result = str.format('{0}', 1)",
])
def test_frame_and_format_escape_vectors_are_rejected(code: str) -> None:
    with pytest.raises(PtcValidationError):
        validate_program(code)


@pytest.mark.unit
async def test_cpu_bound_program_is_killed_in_child_process() -> None:
    """9**9**9 blocks the child's eval loop; only an OS-level kill can stop it."""
    limits = PtcLimits(timeout_seconds=0.5, max_loop_iterations=2000)
    with pytest.raises(PtcLimitExceeded) as excinfo:
        await execute_program(
            "value = 9**9**9\nresult = value",
            call_tool=lambda _name, _args: {"data": {}},
            limits=limits,
        )
    assert excinfo.value.code == "timeout"
    child_pid = getattr(excinfo.value, "child_pid", None)
    assert isinstance(child_pid, int) and child_pid > 0
    assert not psutil.pid_exists(child_pid)


@pytest.mark.unit
async def test_child_process_exits_cleanly_after_success() -> None:
    outcome = await execute_program(
        "result = {'ok': True}",
        call_tool=lambda _name, _args: {"data": {}},
        limits=PtcLimits(timeout_seconds=10),
    )
    assert outcome["result"] == {"ok": True}
    assert not psutil.pid_exists(outcome["child_pid"])


@pytest.mark.unit
async def test_child_rpc_preserves_authorization_callback() -> None:
    calls: list[tuple[str, dict]] = []

    def call_tool(name: str, args: dict) -> dict:
        calls.append((name, args))
        return {"data": {"echo": args.get("value")}}

    outcome = await execute_program(
        "one = await call_tool('read_file', {'value': 1})\n"
        "two = await call_tool('read_file', {'value': 2})\n"
        "result = one['echo'] + two['echo']\n",
        call_tool=call_tool,
        limits=PtcLimits(timeout_seconds=10),
    )
    assert outcome["result"] == 3
    assert calls == [("read_file", {"value": 1}), ("read_file", {"value": 2})]
