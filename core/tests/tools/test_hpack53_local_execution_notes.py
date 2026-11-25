"""HPACK-53: exit-code meaning / recovery-hint annotations on real subprocesses.

The annotations are additive: ``command_exit_is_error`` and ``is_error`` keep their
exact old semantics (asserted below for the command-specific contracts).
"""

import os
import sys

import pytest

from atlas.tools.local_execution import (
    LocalExecutionRuntime,
    annotate_masked_success,
    command_exit_is_error,
    interpret_exit_code,
    interpret_signal_exit,
)


@pytest.mark.unit
def test_command_exit_is_error_semantics_are_unchanged() -> None:
    assert command_exit_is_error("grep pattern file", 1) is False
    assert command_exit_is_error("rg needle", 1) is False
    assert command_exit_is_error("diff a b", 1) is False
    assert command_exit_is_error("test -f x", 1) is False
    assert command_exit_is_error("robocopy src dst", 7) is False
    assert command_exit_is_error("robocopy src dst", 8) is True
    assert command_exit_is_error("python app.py", 1) is True
    assert command_exit_is_error("grep x", 2) is True
    assert command_exit_is_error("anything", 0) is False
    assert command_exit_is_error("anything", None) is False


@pytest.mark.unit
def test_exit_code_tables_cover_signals_oom_and_timeouts() -> None:
    assert "SIGQUIT" in interpret_signal_exit(-3)
    assert "SIGKILL" in interpret_signal_exit(-9)
    assert "SIGTERM" in interpret_signal_exit(-15)
    assert "137" in interpret_signal_exit(137) and "signal 9" in interpret_signal_exit(137)
    assert "SIGHUP" in interpret_signal_exit(129)  # 128 + 1
    assert "SIGTERM" in interpret_signal_exit(143)  # 128 + 15
    assert interpret_signal_exit(130) is None  # 130/SIGINT: the interrupt-marker path owns it
    assert interpret_signal_exit(0) is None
    assert interpret_exit_code("grep x f", 1) == "No matches found (not an error)"
    assert interpret_exit_code("diff a b", 1) == "Files differ (expected, not an error)"
    assert interpret_exit_code("ls | grep x", 1) == "No matches found (not an error)"
    assert interpret_exit_code("python -c pass", 124) is None  # hint table, not meaning


@pytest.mark.unit
def test_masked_success_requires_both_shape_and_failure_evidence() -> None:
    failure = "error: could not compile `app`\n"
    hint = annotate_masked_success("cargo build 2>&1 | tail -20", failure)
    assert hint is not None and "FAILED until proven otherwise" in hint
    fallback = annotate_masked_success("make build || echo FAILED", failure)
    assert fallback is not None and "fallback" in fallback
    # Read-only heads legitimately print error text.
    assert annotate_masked_success("grep -r error . | head -5", failure) is None
    # No failure indicator -> no warning.
    assert annotate_masked_success("cargo build 2>&1 | tail -20", "Compiling...\nFinished") is None
    assert annotate_masked_success("echo ok", "error: could not compile") is None


async def _run(runtime: LocalExecutionRuntime, command: str, cwd) -> dict:
    return await runtime.call_tool(
        "local_shell", {"shell": "bash", "command": command, "cwd": str(cwd)})


@pytest.mark.unit
@pytest.mark.asyncio
async def test_real_timeout_exit_124_reports_the_timeout_hint(tmp_path) -> None:
    runtime = LocalExecutionRuntime()
    try:
        result = await _run(runtime, "exit 124", tmp_path)
    finally:
        await runtime.shutdown()
    assert result["data"]["exit_code"] == 124
    assert "Exit 124" in result["data"]["hint"]
    assert result["is_error"] is True  # unchanged failure semantics


@pytest.mark.unit
@pytest.mark.asyncio
async def test_real_runtime_timeout_path_reports_124_and_the_hint(tmp_path) -> None:
    """The executor's own timeout path (not a literal ``exit 124``)."""
    runtime = LocalExecutionRuntime()
    try:
        result = await runtime.call_tool(
            "local_shell",
            {"shell": "bash", "command": "echo started; sleep 5", "cwd": str(tmp_path),
             "timeout": 0.5},
        )
    finally:
        await runtime.shutdown()
    data = result["data"]
    assert data["timed_out"] is True and data["exit_code"] == 124
    assert data["waitReason"] == "timeout"
    assert "Exit 124" in data["hint"]
    assert result["is_error"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_real_pipeline_tail_masked_success_is_flagged_but_not_an_error(tmp_path) -> None:
    runtime = LocalExecutionRuntime()
    command = "bash -c 'echo \"error: could not compile\" >&2' 2>&1 | tail -3"
    try:
        result = await _run(runtime, command, tmp_path)
    finally:
        await runtime.shutdown()
    assert result["data"]["exit_code"] == 0
    assert "FAILED until proven otherwise" in result["data"]["hint"]
    assert result["is_error"] is False  # rc is 0: semantics must not change
    assert result["data"]["outcome"] == "completed"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX signal semantics: Windows has no SIGKILL")
async def test_real_sigkill_exit_is_explained(tmp_path) -> None:
    runtime = LocalExecutionRuntime()
    try:
        result = await _run(runtime, "kill -9 $$", tmp_path)
    finally:
        await runtime.shutdown()
    assert result["data"]["exit_code"] == -9
    assert "SIGKILL" in result["data"]["exit_code_meaning"]
    assert "OOM" in result["data"]["exit_code_meaning"]
    assert "hint" not in result["data"]
    assert result["is_error"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_real_grep_no_match_is_annotated_but_not_an_error(tmp_path) -> None:
    runtime = LocalExecutionRuntime()
    try:
        result = await _run(runtime, "printf 'x\\n' | grep y", tmp_path)
    finally:
        await runtime.shutdown()
    assert result["data"]["exit_code"] == 1
    assert result["data"]["exit_code_meaning"] == "No matches found (not an error)"
    assert result["is_error"] is False


@pytest.mark.unit
@pytest.mark.asyncio
async def test_success_and_direct_exec_nonzero_get_no_spurious_notes(tmp_path) -> None:
    runtime = LocalExecutionRuntime()
    try:
        ok = await _run(runtime, "echo ok", tmp_path)
        direct = await runtime.call_tool(
            "local_exec",
            {"executable": sys.executable, "args": ["-c", "raise SystemExit(7)"]},
        )
    finally:
        await runtime.shutdown()
    assert ok["data"]["exit_code"] == 0
    assert "exit_code_meaning" not in ok["data"] and "hint" not in ok["data"]
    assert direct["data"]["exit_code"] == 7
    assert "exit_code_meaning" not in direct["data"]
    assert direct["is_error"] is False  # direct exec rc is data, not failure
