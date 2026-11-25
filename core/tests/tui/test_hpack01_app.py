"""End-to-end TUI loop tests with real asyncio, real streams and a real SQLite store."""

from __future__ import annotations

import asyncio
import io
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.tui.app import AsyncReaderKeySource, run_atlas_tui
from atlas.tui.history import HistoryStore
from atlas.tui.plain import run_atlas_plain
from atlas.tui.terminal import RecordingConsoleBackend, TerminalModeGuard

pytestmark = pytest.mark.unit


class RecordingMemory:
    """Hand-written memory collaborator that records lifecycle calls."""

    def __init__(self) -> None:
        self.title_hints: list[tuple[str, str]] = []
        self.workspace_updates: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def save_conversation_metadata(self, conversation_id: str, title_hint: str = "") -> None:
        self.title_hints.append((conversation_id, title_hint))

    async def update_conversation(self, conversation_id: str, **kwargs: Any) -> None:
        self.workspace_updates.append((conversation_id, kwargs))

    async def close(self) -> None:
        self.closed = True


class ScriptedOrchestrator:
    """In-process orchestrator with the same async-iterator contract as Atlas."""

    def __init__(self, db_path: Path, steps: list[dict[str, Any]]) -> None:
        self.db_path = db_path
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self.cancelled = asyncio.Event()
        self.approval_decisions: list[str] = []
        self._call_events: dict[int, asyncio.Event] = {}

    def wait_for_call(self, index: int, timeout: float = 3.0) -> asyncio.Event:
        event = self._call_events.setdefault(index, asyncio.Event())
        return event

    async def _wait_call(self, index: int, timeout: float = 3.0) -> None:
        await asyncio.wait_for(self.wait_for_call(index).wait(), timeout)

    async def run(
        self, message: str, conversation_id: str, **kwargs: Any
    ) -> AsyncIterator[dict[str, Any]]:
        index = len(self.calls)
        self.calls.append(
            {
                "message": message,
                "conversation_id": conversation_id,
                "workspace": kwargs.get("workspace"),
                "model": kwargs.get("model"),
            }
        )
        self.wait_for_call(index).set()
        cancel_event = kwargs.get("cancel_event")
        step = self.steps.pop(0)
        with SessionDB(db_path=self.db_path) as db:
            db.append_message(conversation_id, "user", message, ensure_session=True)

        kind = step["kind"]
        if kind == "reply":
            text = str(step.get("text") or "回答")
            yield {"type": "chunk", "content": text[:2]}
            yield {"type": "chunk", "content": text[2:]}
            yield {
                "type": "run_usage",
                "usage": {"input_tokens": 3, "output_tokens": 2, "model": "scripted-model"},
            }
            with SessionDB(db_path=self.db_path) as db:
                db.append_message(conversation_id, "assistant", text)
            yield {"type": "done", "message_id": f"m-{index}", "model": "scripted-model"}
            return

        if kind == "wait_cancel":
            yield {"type": "chunk", "content": "部分输出"}
            assert cancel_event is not None
            try:
                await asyncio.wait_for(cancel_event.wait(), timeout=5)
            except TimeoutError:
                yield {"type": "error", "detail": "cancel timeout"}
                return
            self.cancelled.set()
            yield {"type": "cancelled"}
            return

        if kind == "ignore_cancel":
            yield {"type": "chunk", "content": "慢任务"}
            never = asyncio.Event()
            try:
                await asyncio.wait_for(never.wait(), timeout=5)
            except TimeoutError:
                yield {"type": "done", "message_id": "late", "model": "scripted-model"}
            return

        if kind == "approval":
            callback = kwargs.get("approval_callback")
            decision = "deny"
            if callback is not None:
                decision = await callback("approval:app", "write_file", {"path": "x.txt"})
            self.approval_decisions.append(decision)
            yield {
                "type": "approval_required",
                "event_id": "approval:app",
                "name": "write_file",
                "arguments": {"path": "x.txt"},
                "risk": "high",
                "operation": "write",
            }
            yield {
                "type": "tool_call",
                "id": "t-1",
                "name": "write_file",
                "arguments": {"path": "x.txt"},
            }
            yield {"type": "tool_result", "id": "t-1", "name": "write_file", "content": "ok"}
            with SessionDB(db_path=self.db_path) as db:
                db.append_message(conversation_id, "assistant", "已写入")
            yield {"type": "done", "message_id": "m-approval", "model": "scripted-model"}
            return

        raise AssertionError(f"unknown scripted step: {kind}")


def make_state_db(tmp_path: Path) -> Path:
    path = tmp_path / "engine" / "state.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=path) as db:
        db.create_session("conv-start", "cli", model="deepseek-v3", cwd=str(tmp_path))
    return path


def seed_session(
    db_path: Path,
    session_id: str,
    *,
    title: str,
    model: str,
    cwd: Path,
    messages: list[tuple[str, str]],
    timestamp: float,
) -> None:
    cwd.mkdir(parents=True, exist_ok=True)
    with SessionDB(db_path=db_path) as db:
        db.create_session(session_id, "cli", model=model, cwd=str(cwd))
        db.set_session_title(session_id, title)
        for offset, (role, content) in enumerate(messages):
            db.append_message(session_id, role, content, timestamp=timestamp + offset)


def memory_messages(db_path: Path, session_id: str) -> list[tuple[str, str]]:
    with SessionDB(db_path=db_path, read_only=True) as db:
        return [(row["role"], row["content"]) for row in db.get_messages(session_id)]


async def test_normal_turn_uses_same_conversation_and_closes_memory(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "reply", "text": "你好回答"}])
    memory = RecordingMemory()
    stdout = io.StringIO()
    history_path = tmp_path / "history.jsonl"
    backend = RecordingConsoleBackend()
    guard = TerminalModeGuard(backend=backend, stdout=io.StringIO())

    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            memory=memory,
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("你好\r/quit\r"),
            stdout=stdout,
            history_path=history_path,
            terminal_guard=guard,
            close_memory=True,
        ),
        timeout=10,
    )

    output = stdout.getvalue()
    assert code == 0
    assert "You: 你好" in output
    assert "Atlas > " in output
    assert "你好回答" in output
    assert "完成 · scripted-model" in output
    assert "Bye!" in output
    assert len(orchestrator.calls) == 1
    assert orchestrator.calls[0]["conversation_id"] == "conv-start"
    assert orchestrator.calls[0]["workspace"] == str(tmp_path)
    assert memory_messages(db_path, "conv-start") == [
        ("user", "你好"),
        ("assistant", "你好回答"),
    ]
    assert memory.title_hints == [("conv-start", "你好")]
    assert memory.closed is True
    assert HistoryStore(history_path).entries == ("你好", "/quit")
    assert backend.enabled == 1
    assert backend.restored == backend.tokens


async def test_stop_then_resume_keeps_conversation_and_reloads_transcript(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(
        db_path, [{"kind": "wait_cancel"}, {"kind": "reply", "text": "完成回答"}]
    )
    reader = asyncio.StreamReader()
    source = AsyncReaderKeySource(reader)
    stdout = io.StringIO()
    turn_ends = [asyncio.Event(), asyncio.Event()]
    turn_count = 0

    def on_turn_end(state: Any) -> None:
        nonlocal turn_count
        if turn_count < len(turn_ends):
            turn_ends[turn_count].set()
        turn_count += 1

    task = asyncio.create_task(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            input_source=source,
            stdout=stdout,
            history_path=tmp_path / "history.jsonl",
            cancel_grace_seconds=0.5,
            on_turn_end=on_turn_end,
        )
    )
    try:
        reader.feed_data("第一轮\r".encode())
        await orchestrator._wait_call(0)
        reader.feed_data(b"\x03")
        await asyncio.wait_for(orchestrator.cancelled.wait(), timeout=5)
        await asyncio.wait_for(turn_ends[0].wait(), timeout=5)

        reader.feed_data("第二轮\r".encode())
        await orchestrator._wait_call(1)
        await asyncio.wait_for(turn_ends[1].wait(), timeout=5)
        reader.feed_data(b"\x04")
        code = await asyncio.wait_for(task, timeout=10)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    output = stdout.getvalue()
    assert code == 0
    assert [call["conversation_id"] for call in orchestrator.calls] == [
        "conv-start",
        "conv-start",
    ]
    assert "已保留会话 conv-start" in output
    assert "从数据库重新载入" in output
    assert "已停止" in output
    assert "完成回答" in output
    assert memory_messages(db_path, "conv-start") == [
        ("user", "第一轮"),
        ("user", "第二轮"),
        ("assistant", "完成回答"),
    ]


async def test_task_cancel_enforcement_stops_before_grace_expires(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(
        db_path, [{"kind": "ignore_cancel"}, {"kind": "reply", "text": "继续回答"}]
    )
    reader = asyncio.StreamReader()
    stdout = io.StringIO()
    turn_ends = [asyncio.Event(), asyncio.Event()]
    turn_count = 0

    def on_turn_end(state: Any) -> None:
        nonlocal turn_count
        if turn_count < len(turn_ends):
            turn_ends[turn_count].set()
        turn_count += 1

    task = asyncio.create_task(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            input_source=AsyncReaderKeySource(reader),
            stdout=stdout,
            cancel_grace_seconds=0.05,
            on_turn_end=on_turn_end,
        )
    )
    try:
        reader.feed_data("不会被理会\r".encode())
        await orchestrator._wait_call(0)
        reader.feed_data(b"\x03")
        await asyncio.wait_for(turn_ends[0].wait(), timeout=5)

        reader.feed_data("继续\r".encode())
        await orchestrator._wait_call(1)
        await asyncio.wait_for(turn_ends[1].wait(), timeout=5)
        reader.feed_data(b"\x04")
        code = await asyncio.wait_for(task, timeout=10)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert code == 0
    assert "已停止（会话已保留）" in stdout.getvalue()
    assert "继续回答" in stdout.getvalue()
    assert memory_messages(db_path, "conv-start") == [
        ("user", "不会被理会"),
        ("user", "继续"),
        ("assistant", "继续回答"),
    ]


async def test_exception_restores_terminal_mode(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [])
    backend = RecordingConsoleBackend()
    guard = TerminalModeGuard(backend=backend, stdout=io.StringIO())

    def exploding_pre_turn(text: str) -> str:
        raise RuntimeError(f"boom: {text}")

    with pytest.raises(RuntimeError, match="boom"):
        await asyncio.wait_for(
            run_atlas_tui(
                orchestrator,
                conversation_id="conv-start",
                session_db_path=db_path,
                workspace=tmp_path,
                stdin=io.StringIO("触发\r"),
                stdout=io.StringIO(),
                terminal_guard=guard,
                pre_turn=exploding_pre_turn,
            ),
            timeout=10,
        )

    assert backend.enabled == 1
    assert backend.restored == backend.tokens
    assert guard.entered is False


async def test_approval_callback_is_asked_once_and_rendered(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "approval"}])
    stdout = io.StringIO()
    requests: list[Any] = []

    async def approve(request: Any) -> str:
        requests.append(request)
        return "allow"

    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("写入文件\r/quit\r"),
            stdout=stdout,
            approval_handler=approve,
        ),
        timeout=10,
    )

    output = stdout.getvalue()
    assert code == 0
    assert len(requests) == 1
    assert requests[0].tool_name == "write_file"
    assert requests[0].arguments == {"path": "x.txt"}
    assert orchestrator.approval_decisions == ["allow"]
    assert "[approval] 需要确认：write_file" in output
    assert "已允许" in output
    assert "[tool] write_file" in output
    assert "[ok] write_file" in output


async def test_resume_switches_conversation_and_prints_preview(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    now = time.time()
    seed_session(
        db_path,
        "conv-old",
        title="旧会话",
        model="deepseek-v3",
        cwd=tmp_path / "ws-old",
        messages=[("user", "旧消息内容"), ("assistant", "旧回答内容")],
        timestamp=now - 100,
    )
    seed_session(
        db_path,
        "conv-new",
        title="新会话",
        model="gpt-5",
        cwd=tmp_path / "ws-new",
        messages=[("user", "新消息内容")],
        timestamp=now - 10,
    )
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "reply", "text": "续答"}])
    stdout = io.StringIO()
    changed: list[str] = []

    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("/sessions\r/resume conv-old\r继续问\r/quit\r"),
            stdout=stdout,
            on_conversation_changed=changed.append,
        ),
        timeout=10,
    )

    output = stdout.getvalue()
    assert code == 0
    assert "可恢复的会话：" in output
    assert "旧会话" in output
    assert "已恢复会话：旧会话" in output
    assert "旧消息内容" in output
    assert "旧回答内容" in output
    assert changed == ["conv-old"]
    assert len(orchestrator.calls) == 1
    assert orchestrator.calls[0]["conversation_id"] == "conv-old"
    assert orchestrator.calls[0]["workspace"] == str(tmp_path / "ws-old")
    assert memory_messages(db_path, "conv-old")[-2:] == [
        ("user", "继续问"),
        ("assistant", "续答"),
    ]


async def test_custom_slash_handler_and_unknown_command_are_consumed(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "reply", "text": "不该出现"}])
    stdout = io.StringIO()

    async def hello_handler(context: Any, argument: str) -> bool:
        del argument
        context.write("自定义处理器已运行")
        return True

    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("/hello\r/unknown-cmd\r/quit\r"),
            stdout=stdout,
            slash_handlers={"/hello": hello_handler},
        ),
        timeout=10,
    )

    output = stdout.getvalue()
    assert code == 0
    assert "自定义处理器已运行" in output
    assert "未知命令：/unknown-cmd" in output
    assert orchestrator.calls == []


async def test_empty_input_exits_with_bye(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [])
    stdout = io.StringIO()
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO(""),
            stdout=stdout,
        ),
        timeout=10,
    )
    assert code == 0
    assert "Bye!" in stdout.getvalue()
    assert orchestrator.calls == []


async def test_ctrl_c_at_idle_exits_gracefully(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [])
    stdout = io.StringIO()
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("\x03"),
            stdout=stdout,
        ),
        timeout=10,
    )
    assert code == 0
    assert "Bye!" in stdout.getvalue()
    assert orchestrator.calls == []


async def test_ctrl_c_with_a_draft_clears_it_instead_of_exiting(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [])
    stdout = io.StringIO()
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("draft text\x03/quit\r"),
            stdout=stdout,
        ),
        timeout=10,
    )
    assert code == 0
    assert "已清空输入" in stdout.getvalue()
    assert "Bye!" in stdout.getvalue()
    assert orchestrator.calls == []


async def test_history_navigation_recalls_previous_prompt(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(
        db_path, [{"kind": "reply", "text": "第一次"}, {"kind": "reply", "text": "第二次"}]
    )
    stdout = io.StringIO()
    payload = "第一句\r" + "\x1b[A" + "\r" + "/quit\r"
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO(payload),
            stdout=stdout,
        ),
        timeout=10,
    )
    assert code == 0
    assert [call["message"] for call in orchestrator.calls] == ["第一句", "第一句"]
    assert "第一次" in stdout.getvalue()
    assert "第二次" in stdout.getvalue()


async def test_plain_fallback_loop_keeps_the_same_conversation(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "reply", "text": "纯文本回答"}])
    stdout = io.StringIO()
    code = await asyncio.wait_for(
        run_atlas_plain(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO("纯文本提问\n/quit\n"),
            stdout=stdout,
            history_path=tmp_path / "plain-history.jsonl",
        ),
        timeout=10,
    )
    output = stdout.getvalue()
    assert code == 0
    assert "You: 纯文本提问" in output
    assert "纯文本回答" in output
    assert "Bye!" in output
    assert orchestrator.calls[0]["conversation_id"] == "conv-start"
    assert memory_messages(db_path, "conv-start") == [
        ("user", "纯文本提问"),
        ("assistant", "纯文本回答"),
    ]


async def test_model_and_daybreak_slash_hooks(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    orchestrator = ScriptedOrchestrator(db_path, [])
    stdout = io.StringIO()
    selected: list[str] = []

    def select(value: str) -> None:
        selected.append(value)

    listing = [
        {"id": "deepseek-v3", "name": "DeepSeek V3", "selected": True, "favorite": False},
        {"id": "gpt-5", "name": "GPT-5", "selected": False, "favorite": True},
    ]
    payload = "/models\r/model gpt-5\r/daybreak on\r/daybreak status\r/help\r/pwd\r/quit\r"
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO(payload),
            stdout=stdout,
            model="deepseek-v3",
            model_lister=lambda: listing,
            model_selector=select,
        ),
        timeout=10,
    )

    output = stdout.getvalue()
    assert code == 0
    assert "deepseek-v3 *" in output
    assert "gpt-5 ★" in output
    assert "已切换模型：gpt-5" in output
    assert selected == ["gpt-5"]
    assert output.count("Daybreak 长任务模式已开启") == 2
    assert "/resume" in output
    assert f"工作目录：{tmp_path}" in output
    assert orchestrator.calls == []


async def test_cd_slash_changes_workspace_for_the_next_turn(tmp_path: Path) -> None:
    db_path = make_state_db(tmp_path)
    target = tmp_path / "nested" / "workspace"
    target.mkdir(parents=True)
    orchestrator = ScriptedOrchestrator(db_path, [{"kind": "reply", "text": "已切换"}])
    stdout = io.StringIO()
    code = await asyncio.wait_for(
        run_atlas_tui(
            orchestrator,
            conversation_id="conv-start",
            session_db_path=db_path,
            workspace=tmp_path,
            stdin=io.StringIO(f"/cd {target}\r问题\r/quit\r"),
            stdout=stdout,
        ),
        timeout=10,
    )
    assert code == 0
    assert "工作目录：" in stdout.getvalue()
    assert orchestrator.calls[0]["workspace"] == str(target)
