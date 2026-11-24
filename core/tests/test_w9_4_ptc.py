"""Unit tests for the restricted Programmatic Tool Calling executor (W9-4 part 1)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from atlas.engine.tools.ptc_executor import (
    PtcLimitExceeded,
    PtcLimits,
    PtcValidationError,
    execute_program,
    run_tool_program,
    validate_program,
)


async def _noop_tool(name: str, args: dict[str, Any]) -> Any:
    return {"data": {"name": name, "args": args}}


@pytest.mark.unit
async def test_happy_path_three_call_tool_batch_filters_and_aggregates() -> None:
    invoked: list[tuple[str, dict[str, Any]]] = []

    async def fake_tool(name: str, args: dict[str, Any]) -> Any:
        invoked.append((name, dict(args)))
        return {"data": {"name": args["name"], "score": args["score"]}}

    source = """
records = []
for name, score in [("alpha", 0.25), ("beta", 0.9), ("gamma", 0.75)]:
    row = await call_tool("lookup", {"name": name, "score": score})
    if row["score"] >= 0.7:
        records.append(row["name"])
result = {"selected": records, "count": len(records)}
"""

    out = await execute_program(
        source, call_tool=fake_tool, allowed_tools={"lookup"}
    )

    assert out["ok"] is True
    assert out["result"] == {"selected": ["beta", "gamma"], "count": 2}
    assert out["tool_calls"] == 3
    assert out["loop_iterations"] == 3
    assert out["output_bytes"] == len(
        json.dumps(out["result"], ensure_ascii=False).encode("utf-8")
    )
    assert out["spilled"] is False
    assert out["spill_ref"] is None
    assert [name for name, _ in invoked] == ["lookup", "lookup", "lookup"]
    assert all(args["name"] in {"alpha", "beta", "gamma"} for _, args in invoked)
    # Token-efficient: the compact aggregate is far smaller than the raw rows.
    raw_bytes = sum(
        len(json.dumps({"name": n, "score": s}, ensure_ascii=False).encode("utf-8"))
        for n, s in [("alpha", 0.25), ("beta", 0.9), ("gamma", 0.75)]
    )
    assert out["output_bytes"] < raw_bytes
    assert run_tool_program is execute_program


@pytest.mark.unit
def test_dunder_builtins_name_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program("x = __builtins__\n")
    assert exc_info.value.code == "forbidden_name"


@pytest.mark.unit
def test_subclasses_attribute_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program("x = (1).__class__.__subclasses__()\n")
    assert exc_info.value.code == "dunder_attribute"


@pytest.mark.unit
def test_open_name_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program("f = open('x')\n")
    assert exc_info.value.code == "forbidden_name"


@pytest.mark.unit
def test_runtime_built_format_string_cannot_reach_dunders() -> None:
    # A dunder field name assembled from non-dunder constants must still fail:
    # str.format resolves the attribute after the AST check.
    source = (
        'result = "{0." + "_".join(["_"] * 2) + "class" + '
        '"_".join(["_"] * 2) + "}".format(1)\n'
    )
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program(source)
    assert exc_info.value.code == "forbidden_attribute"


@pytest.mark.unit
def test_import_statement_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program("import os\n")
    assert exc_info.value.code == "forbidden_syntax"


@pytest.mark.unit
@pytest.mark.parametrize(
    "source",
    [
        "while True:\n    pass\nresult = 1\n",
        "for _ in range(10**9):\n    pass\nresult = 1\n",
    ],
)
async def test_runaway_loops_hit_loop_limit_fast(source: str) -> None:
    limits = PtcLimits(max_loop_iterations=50, timeout_seconds=5.0)
    started = time.perf_counter()
    with pytest.raises(PtcLimitExceeded) as exc_info:
        await execute_program(source, call_tool=_noop_tool, limits=limits)
    elapsed = time.perf_counter() - started
    assert exc_info.value.code == "loop_limit"
    assert elapsed < 1.0


@pytest.mark.unit
async def test_recursive_tool_name_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        await execute_program(
            'await call_tool("run_tool_program", {})\nresult = 1\n',
            call_tool=_noop_tool,
        )
    assert exc_info.value.code == "recursive_tool_call"


@pytest.mark.unit
async def test_tool_outside_allowlist_is_rejected() -> None:
    invoked: list[str] = []

    async def fake_tool(name: str, args: dict[str, Any]) -> Any:
        invoked.append(name)
        return {"data": name}

    with pytest.raises(PtcValidationError) as exc_info:
        await execute_program(
            'result = await call_tool("danger")\n',
            call_tool=fake_tool,
            allowed_tools={"safe_tool"},
        )
    assert exc_info.value.code == "tool_not_allowed"
    assert invoked == []


@pytest.mark.unit
async def test_max_tool_calls_is_enforced() -> None:
    invoked: list[int] = []

    async def fake_tool(name: str, args: dict[str, Any]) -> Any:
        invoked.append(args["n"])
        return {"data": args["n"]}

    source = """
a = await call_tool("count", {"n": 1})
b = await call_tool("count", {"n": 2})
c = await call_tool("count", {"n": 3})
result = [a, b, c]
"""
    limits = PtcLimits(max_tool_calls=2)
    with pytest.raises(PtcLimitExceeded) as exc_info:
        await execute_program(
            source, call_tool=fake_tool, allowed_tools={"count"}, limits=limits
        )
    assert exc_info.value.code == "tool_call_limit"
    assert invoked == [1, 2]


@pytest.mark.unit
async def test_timeout_is_enforced_with_wait_for() -> None:
    async def slow_tool(name: str, args: dict[str, Any]) -> Any:
        await asyncio.sleep(0.2)
        return {"data": True}

    limits = PtcLimits(timeout_seconds=0.05)
    started = time.perf_counter()
    with pytest.raises(PtcLimitExceeded) as exc_info:
        await execute_program(
            'result = await call_tool("slow")\n', call_tool=slow_tool, limits=limits
        )
    elapsed = time.perf_counter() - started
    assert exc_info.value.code == "timeout"
    assert elapsed < 1.0


@pytest.mark.unit
async def test_oversized_output_spills_and_returns_truncated_preview() -> None:
    captured: list[tuple[str, str]] = []

    def spill(text: str, kind: str) -> str:
        captured.append((text, kind))
        return "spill://w9-4/output"

    payload = "x" * 512
    source = f'result = {{"payload": {payload!r}}}\n'
    limits = PtcLimits(max_output_bytes=128)

    out = await execute_program(
        source, call_tool=_noop_tool, limits=limits, spill=spill
    )

    assert out["ok"] is True
    assert out["spilled"] is True
    assert out["spill_ref"] == "spill://w9-4/output"
    assert out["output_bytes"] > limits.max_output_bytes
    assert len(captured) == 1
    full_text, kind = captured[0]
    assert kind == "ptc-output"
    assert json.loads(full_text) == {"payload": payload}
    assert len(full_text.encode("utf-8")) == out["output_bytes"]
    assert isinstance(out["result"], str)
    assert out["result"] != full_text
    assert full_text.startswith(out["result"])
    assert len(out["result"].encode("utf-8")) <= limits.max_output_bytes


@pytest.mark.unit
async def test_set_result_serializes_as_list() -> None:
    out = await execute_program(
        'result = {"tags": {"beta", "alpha"}}\n', call_tool=_noop_tool
    )
    assert out["result"] == {"tags": ["alpha", "beta"]}
    assert json.loads(json.dumps(out["result"])) == {"tags": ["alpha", "beta"]}


@pytest.mark.unit
async def test_call_tools_gathers_batch_and_aggregates() -> None:
    invoked: list[int] = []

    async def fake_tool(name: str, args: dict[str, Any]) -> Any:
        invoked.append(args["n"])
        return {"data": args["n"] * 2}

    source = """
items = [
    {"tool": "double", "args": {"n": 1}},
    {"tool": "double", "args": {"n": 2}},
    {"tool": "double", "args": {"n": 3}},
]
values = await call_tools(items)
result = {"values": values, "total": sum(values)}
"""
    out = await execute_program(
        source, call_tool=fake_tool, allowed_tools={"double"}
    )
    assert out["result"] == {"values": [2, 4, 6], "total": 12}
    assert out["tool_calls"] == 3
    assert invoked == [1, 2, 3]


@pytest.mark.unit
def test_ast_node_limit_is_enforced() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program(
            "result = [1, 2, 3, 4, 5, 6, 7, 8]\n",
            PtcLimits(max_ast_nodes=6),
        )
    assert exc_info.value.code == "node_limit"


@pytest.mark.unit
def test_empty_program_is_rejected() -> None:
    with pytest.raises(PtcValidationError) as exc_info:
        validate_program("   \n\t\n")
    assert exc_info.value.code == "empty_program"


@pytest.mark.unit
async def test_preset_cancel_event_aborts_before_start() -> None:
    cancel_event = asyncio.Event()
    cancel_event.set()
    with pytest.raises(PtcLimitExceeded) as exc_info:
        await execute_program(
            "result = 1\n", call_tool=_noop_tool, cancel_event=cancel_event
        )
    assert exc_info.value.code == "cancelled"


@pytest.mark.unit
async def test_missing_result_assignment_returns_none() -> None:
    out = await execute_program("x = 1 + 1\n", call_tool=_noop_tool)
    assert out["ok"] is True
    assert out["result"] is None
    assert out["tool_calls"] == 0
    assert out["loop_iterations"] == 0
    assert out["output_bytes"] == len("null")
