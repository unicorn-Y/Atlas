"""Event stream renderer tests using real async generators and streams."""

from __future__ import annotations

import io
from collections.abc import AsyncIterator
from typing import Any

import pytest

from atlas.tui.event_stream import ApprovalBroker, ApprovalRequest, EventStreamRenderer
from atlas.tui.render import StreamWriter

pytestmark = pytest.mark.unit


async def _scripted() -> AsyncIterator[dict[str, Any]]:
    yield {"type": "run_status", "status": "reasoning"}
    yield {"type": "chunk", "content": "你好"}
    yield {"type": "chunk", "content": "，世界"}
    yield {
        "type": "tool_call",
        "id": "call-1",
        "name": "read_file",
        "arguments": {"path": "notes.txt", "api_key": "should-not-leak"},
    }
    yield {"type": "tool_result", "id": "call-1", "name": "read_file", "content": "ok"}
    yield {
        "type": "tool_call",
        "id": "call-2",
        "name": "write_file",
        "arguments": {"path": "out.txt"},
    }
    yield {
        "type": "tool_result",
        "id": "call-2",
        "name": "write_file",
        "content": "permission denied",
        "is_error": True,
    }
    yield {
        "type": "run_usage",
        "usage": {"input_tokens": 10, "output_tokens": 4, "model": "atlas-test"},
    }
    yield {
        "type": "approval_required",
        "event_id": "approval-1",
        "name": "write_file",
        "arguments": {"path": "out.txt"},
        "risk": "high",
        "operation": "write",
    }
    yield {
        "type": "context.compacted.in_place",
        "data": {"tokens_before": 900, "tokens_after": 300},
    }
    yield {"type": "run.recovery.notice", "data": {"message": "已降级为常驻记忆"}}
    yield {"type": "session.title", "title": "测试会话"}
    yield {"type": "run_usage", "usage": {"input_tokens": 5, "output_tokens": 1}}
    yield {"type": "done", "message_id": "m-1", "model": "atlas-test"}


async def _consume(renderer: EventStreamRenderer, events: AsyncIterator[dict[str, Any]]) -> None:
    async for event in events:
        await renderer.handle(event)


async def test_streaming_tools_approval_usage_and_done() -> None:
    stream = io.StringIO()
    writer = StreamWriter(stream, color=False)
    calls: list[ApprovalRequest] = []

    async def approve(request: ApprovalRequest) -> str:
        calls.append(request)
        return "allow"

    broker = ApprovalBroker(approve)
    renderer = EventStreamRenderer(writer, approval_broker=broker)
    renderer.begin_turn("atlas-test")
    await _consume(renderer, _scripted())
    renderer.finish_turn()

    output = stream.getvalue()
    assert "你好，世界" in output
    assert "[tool] read_file" in output
    assert "[ok] read_file" in output
    assert "[fail] write_file" in output
    assert "permission denied" in output
    assert "api_key=***" in output
    assert "should-not-leak" not in output
    assert "[approval] 需要确认：write_file" in output
    assert "已允许" in output
    assert "上下文已压缩：900 -> 300 tokens" in output
    assert "已降级为常驻记忆" in output
    assert "会话标题：测试会话" in output
    assert "↑15 ↓5 tokens" in output
    assert "完成" in output
    assert len(calls) == 1

    state = renderer.state
    assert state.status == "done"
    assert state.assistant_text == "你好，世界"
    assert state.model == "atlas-test"
    assert state.title == "测试会话"
    assert state.usage.input_tokens == 15
    assert state.usage.output_tokens == 5
    assert state.usage.request_count == 2
    assert [tool.name for tool in state.tool_calls] == ["read_file", "write_file"]
    assert state.tool_calls[1].is_error is True
    assert state.approvals[0][1] == "allow"


async def test_approval_is_deduplicated_across_callback_and_event() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    calls: list[str] = []

    async def approve(request: ApprovalRequest) -> str:
        calls.append(request.event_id)
        return "allow_session"

    broker = ApprovalBroker(approve)
    renderer.approval_broker = broker

    callback_decision = await broker.orchestrator_callback(
        "approval-9", "write_file", {"path": "x.txt"}
    )
    assert callback_decision == "allow"
    await renderer.handle(
        {
            "type": "approval_required",
            "event_id": "approval-9",
            "name": "write_file",
            "arguments": {"path": "x.txt"},
        }
    )
    assert calls == ["approval-9"]
    assert "已允许（本会话）" in stream.getvalue()
    assert renderer.state.approvals[-1][1] == "allow_session"


async def test_approval_without_handler_fails_closed() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    assert renderer.approval_broker.has_handler is False
    await renderer.handle(
        {
            "type": "approval_required",
            "event_id": "approval-denied",
            "name": "execute_command",
            "arguments": {"command": "rm -rf build"},
        }
    )
    output = stream.getvalue()
    assert "已拒绝" in output
    assert "未配置审批处理" in output
    assert renderer.state.approvals[0][1] == "deny"


async def test_desktop_approval_service_event_waits_then_reports() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    await renderer.handle(
        {
            "type": "approval_required",
            "event_id": "approval-service",
            "name": "write_file",
            "arguments": {"path": "x"},
            "approval_source": "approval_service",
        }
    )
    await renderer.handle(
        {
            "type": "approval_responded",
            "event_id": "approval-service",
            "choice": "allow",
            "outcome": "allowed-once",
        }
    )
    output = stream.getvalue()
    assert "等待审批服务处理" in output
    assert "已允许" in output
    assert renderer.state.approvals[0][1] == "pending"
    assert renderer.state.approvals[1][1] == "allow"


async def test_approval_handler_failure_fails_closed() -> None:
    async def exploding(request: ApprovalRequest) -> str:
        raise ValueError("no ui")

    broker = ApprovalBroker(exploding)
    decision = await broker.decide(ApprovalRequest(event_id="e", tool_name="t"))
    assert decision == "deny"


async def test_error_then_done_keeps_error_record_but_finishes() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    renderer.begin_turn()

    async def events() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "chunk", "content": "partial"}
        yield {"type": "error", "category": "model", "detail": "provider 500"}
        yield {"type": "done", "message_id": "m", "model": "m"}

    await _consume(renderer, events())
    renderer.finish_turn()
    output = stream.getvalue()
    assert "错误：model: provider 500" in output
    assert "完成" in output
    assert renderer.state.status == "done"
    assert renderer.state.errors == ["model: provider 500"]


async def test_error_without_done_leaves_error_state() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    renderer.begin_turn()

    async def events() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "error", "detail": "boom"}

    await _consume(renderer, events())
    renderer.finish_turn()
    output = stream.getvalue()
    assert "错误：boom" in output
    assert "出错" in output
    assert renderer.state.status == "error"


async def test_cancelled_event_and_mark_cancelled_are_idempotent() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    renderer.begin_turn()

    async def events() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "chunk", "content": "部分回答"}
        yield {"type": "cancelled"}

    await _consume(renderer, events())
    renderer.finish_turn()
    renderer.mark_cancelled()
    output = stream.getvalue()
    assert "部分回答" in output
    assert output.count("已停止（会话已保留）") == 1
    assert renderer.state.status == "cancelled"
    assert "已停止" in output


async def test_synthetic_error_rendering() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    renderer.begin_turn()
    await renderer.handle_synthetic_error(RuntimeError("orchestrator crashed"))
    renderer.finish_turn()
    assert "错误：runtime: RuntimeError: orchestrator crashed" in stream.getvalue()
    assert renderer.state.status == "error"


async def test_unknown_and_progress_events_do_not_break_the_stream() -> None:
    stream = io.StringIO()
    renderer = EventStreamRenderer(StreamWriter(stream, color=False))
    renderer.begin_turn()

    async def events() -> AsyncIterator[dict[str, Any]]:
        yield {"type": "plan_updated", "plan": {"steps": []}}
        yield {"type": "run_todos", "items": []}
        yield {"type": "deliverable.presented", "path": "report.html"}
        yield {"type": "goal_evaluated", "evaluation": {"verdict": "met"}}
        yield {"type": "future.event.type", "data": {"ignored": True}}
        yield {"type": "done", "model": "m"}

    await _consume(renderer, events())
    renderer.finish_turn()
    output = stream.getvalue()
    assert "计划已更新" in output
    assert "待办已更新" in output
    assert "交付物：report.html" in output
    assert "目标评估：met" in output
    assert "↑0 ↓0 tokens" in output
