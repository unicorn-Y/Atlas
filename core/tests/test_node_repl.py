"""Node REPL: persistent Node sessions and the ``node_repl`` kernel tool.

Everything here runs a real ``node`` child through the manager's JSON-line
protocol. The module is skipped wholesale when the host has no runnable Node.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from atlas.engine.tools.node_repl_tool import dispatch_node_repl, set_node_repl_manager
from atlas.tools.node_repl import (
    MAX_OUTPUT_BYTES,
    NodeReplManager,
    NodeReplSessionLimitError,
)


def _probe_node() -> tuple[bool, str]:
    from atlas.tools.node_runtime import resolve_node_runtime

    runtime = resolve_node_runtime()
    executable = runtime.executable
    if executable is None:
        return False, "Node.js is not available (no bundled runtime or system node)"
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
            creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"Node.js could not run: {exc}"
    if completed.returncode != 0 or not completed.stdout.strip():
        return False, f"Node.js probe exited with code {completed.returncode}"
    return True, ""


_NODE_OK, _NODE_REASON = _probe_node()
pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not _NODE_OK, reason=_NODE_REASON or "Node.js is not available"),
]


@pytest.fixture
def manager(tmp_path: Path) -> NodeReplManager:
    instance = NodeReplManager(workspace_root=tmp_path, default_timeout=5.0)
    try:
        yield instance
    finally:
        instance.close_all()


@pytest.fixture
def tool_manager(manager: NodeReplManager) -> NodeReplManager:
    set_node_repl_manager(manager)
    try:
        yield manager
    finally:
        set_node_repl_manager(None)


def _runtime(workspace: str, **overrides):
    values = {
        "conversation_id": "conv-node",
        "run_id": "run-node",
        "workspace": workspace,
        "read_only": False,
        "mode": "act",
        "dynamic_plan_mode": False,
        "tool_mode": "native",
        "tool_allow": None,
        "tool_deny": [],
        "cancel_event": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _same_path(left: str, right: Path) -> bool:
    return os.path.normcase(str(Path(left).resolve())) == os.path.normcase(
        str(right.resolve())
    )


def test_eval_arithmetic_and_workspace_cwd(
    manager: NodeReplManager, tmp_path: Path
) -> None:
    result = manager.evaluate("s1", "1 + 1")
    assert result.ok is True
    assert result.value == 2
    assert result.error is None
    assert result.timed_out is False

    cwd = manager.evaluate("s1", "process.cwd()")
    assert cwd.ok is True
    assert _same_path(str(cwd.value), tmp_path)


def test_persistent_variables_and_console_capture(manager: NodeReplManager) -> None:
    defined = manager.evaluate(
        "persist",
        "var count = 1; const label = 'atlas'; function bump() { count += 1; return count; }",
    )
    assert defined.ok is True
    second = manager.evaluate("persist", "bump() + ':' + label")
    assert second.ok is True
    assert second.value == "2:atlas"
    third = manager.evaluate("persist", "count")
    assert third.value == 2

    logged = manager.evaluate("persist", "console.log('hello', {a: 1}); 5")
    assert logged.ok is True
    assert logged.value == 5
    assert "hello" in logged.stdout
    assert "a: 1" in logged.stdout


def test_top_level_await_returns_value(manager: NodeReplManager) -> None:
    result = manager.evaluate("await", "await Promise.resolve(7)")
    assert result.ok is True
    assert result.value == 7


def test_js_error_is_reported_and_session_survives(manager: NodeReplManager) -> None:
    failed = manager.evaluate("err", "throw new Error('boom')")
    assert failed.ok is False
    assert failed.error is not None
    assert failed.error["name"] == "Error"
    assert "boom" in failed.error["message"]
    alive = manager.evaluate("err", "1 + 1")
    assert alive.ok is True and alive.value == 2


def test_timeout_resets_only_that_session(manager: NodeReplManager) -> None:
    manager.evaluate("timeout", "var survivor = 1")
    timed = manager.evaluate("timeout", "while (true) {}", timeout=0.2)
    assert timed.ok is False
    assert timed.timed_out is True
    assert timed.error is not None and timed.error["name"] == "TimeoutError"
    assert manager.list_sessions() == []
    fresh = manager.evaluate("timeout", "typeof survivor")
    assert fresh.ok is True
    assert fresh.value == "undefined"


def test_output_is_limited_to_64_kib(manager: NodeReplManager) -> None:
    result = manager.evaluate("output", "console.log('x'.repeat(200000)); 'done'")
    assert result.ok is True
    assert result.value == "done"
    assert len(result.stdout.encode("utf-8")) <= MAX_OUTPUT_BYTES
    assert result.stdout_truncated is True
    assert result.stdout.endswith("...[truncated]")


def test_emit_image_protocol_collects_base64_images(manager: NodeReplManager) -> None:
    data_url = "data:image/png;base64," + "A" * 32
    result = manager.evaluate(
        "image",
        f"nodeRepl.emitImage({{dataUrl: {data_url!r}, name: 'chart.png'}}); 'ok'",
    )
    assert result.ok is True and result.value == "ok"
    assert len(result.images) == 1
    assert result.images[0]["name"] == "chart.png"
    assert result.images[0]["data_url"] == data_url

    rejected = manager.evaluate("image", "nodeRepl.emitImage('not-an-image')")
    assert rejected.ok is False
    assert rejected.images == ()

    too_many = manager.evaluate(
        "image",
        "for (let i = 0; i < 5; i += 1) nodeRepl.emitImage('data:image/png;base64,AAAA'); 'done'",
    )
    assert too_many.ok is False
    assert "at most 4" in (too_many.error or {}).get("message", "")


def test_close_terminates_the_node_process(manager: NodeReplManager) -> None:
    manager.evaluate("close-me", "1")
    sessions = manager.list_sessions()
    assert len(sessions) == 1
    pid = int(sessions[0]["pid"])
    assert manager.close("close-me") is True
    assert manager.close("close-me") is False
    assert manager.list_sessions() == []
    deadline = time.monotonic() + 5.0
    while psutil.pid_exists(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(pid)


def test_session_limit_is_four(manager: NodeReplManager) -> None:
    for index in range(4):
        assert manager.evaluate(f"limit-{index}", "1").ok is True
    with pytest.raises(NodeReplSessionLimitError):
        manager.evaluate("limit-4", "1")


def test_secret_environment_is_not_inherited(
    manager: NodeReplManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATLAS_TEST_API_KEY", "super-secret")
    monkeypatch.setenv("ATLAS_TEST_TOKEN", "token-value")
    result = manager.evaluate(
        "env",
        "[process.env.ATLAS_TEST_API_KEY ?? null, process.env.ATLAS_TEST_TOKEN ?? null]",
    )
    assert result.ok is True
    assert result.value == [None, None]


async def test_tool_eval_persists_lists_and_closes(
    tool_manager: NodeReplManager, tmp_path: Path
) -> None:
    runtime = _runtime(str(tmp_path))
    first = await dispatch_node_repl(
        {"action": "eval", "code": "var answer = 40"}, runtime
    )
    assert first["is_error"] is False
    assert first["data"]["ok"] is True
    assert first["data"]["session_id"] == "conv-node"

    second = await dispatch_node_repl(
        {"action": "eval", "code": "answer + 2"}, runtime
    )
    assert second["data"]["value"] == 42

    listed = await dispatch_node_repl({"action": "list"}, runtime)
    assert listed["data"]["sessions"][0]["session_id"] == "conv-node"

    closed = await dispatch_node_repl(
        {"action": "close", "session_id": "conv-node"}, runtime
    )
    assert closed["data"]["closed"] is True


async def test_tool_eval_timeout_is_reported(
    tool_manager: NodeReplManager, tmp_path: Path
) -> None:
    runtime = _runtime(str(tmp_path))
    result = await dispatch_node_repl(
        {"action": "eval", "code": "while (true) {}", "timeoutMs": 200}, runtime
    )
    assert result["is_error"] is True
    assert result["data"]["timed_out"] is True
    assert result.get("code") == "node_repl_timeout"


@pytest.mark.parametrize(
    "overrides", [{"read_only": True}, {"mode": "plan"}]
)
async def test_tool_denies_eval_in_read_only_and_plan(
    tool_manager: NodeReplManager, tmp_path: Path, overrides: dict
) -> None:
    runtime = _runtime(str(tmp_path), **overrides)
    result = await dispatch_node_repl(
        {"action": "eval", "code": "1 + 1"}, runtime
    )
    assert result["is_error"] is True
    assert result["outcome"] == "denied"


async def test_tool_requires_code_and_valid_action(
    tool_manager: NodeReplManager, tmp_path: Path
) -> None:
    runtime = _runtime(str(tmp_path))
    missing = await dispatch_node_repl({"action": "eval", "code": "  "}, runtime)
    assert missing["is_error"] is True
    unknown = await dispatch_node_repl({"action": "run"}, runtime)
    assert unknown["is_error"] is True


def test_kernel_schema_registration() -> None:
    from atlas.engine.kernel.tools import READ_ONLY_TOOLS, kernel_tool_schemas

    schemas = kernel_tool_schemas(include_workflow=True)
    names = [str(item.get("function", {}).get("name", "")) for item in schemas]
    assert "node_repl" in names
    assert "node_repl" not in READ_ONLY_TOOLS


async def test_kernel_dispatch_routes_node_repl(
    tool_manager: NodeReplManager, tmp_path: Path
) -> None:
    from atlas.engine.kernel.loop import AtlasKernel

    runtime = _runtime(str(tmp_path))
    kernel = AtlasKernel(data_dir=tmp_path / "kernel")
    result = await kernel._dispatch(
        None,
        runtime,
        "call-node-repl",
        "node_repl",
        {"action": "eval", "code": "21 * 2"},
        asyncio.Queue(),
    )
    assert result["is_error"] is False
    assert result["data"]["value"] == 42
    assert result["data"]["session_id"] == "conv-node"
