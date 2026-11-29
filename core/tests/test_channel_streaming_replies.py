"""Reply granularity + streaming reply delivery (ZCode replyGranularity parity)."""

from __future__ import annotations

import asyncio
from typing import Any

from atlas.channels.contract import SendResult
from atlas.channels.replies import ReplyUpdate, StreamingReply, visible_text


class FakeAdapter:
    """Telegram-shaped adapter: send + typing + progressive edit."""

    name = "fake"
    max_message_length = 40

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.edits: list[tuple[str, str, str]] = []
        self.typing: list[str] = []
        self._next_id = 0

    async def send(self, chat_id: str, content: str, *, reply_to: str = "", attachments=None,
                   metadata=None) -> SendResult:
        self.sent.append((chat_id, content))
        self._next_id += 1
        return SendResult(ok=True, message_id=f"m{self._next_id}")

    async def edit_message(self, chat_id: str, message_id: str, content: str) -> SendResult:
        self.edits.append((chat_id, message_id, content))
        return SendResult(ok=True, message_id=message_id)

    async def send_stream_update(self, chat_id: str, message_id: str, content: str) -> SendResult:
        return await self.edit_message(chat_id, message_id, content)

    async def send_typing(self, chat_id: str) -> bool:
        self.typing.append(chat_id)
        return True


class FakeCardAdapter(FakeAdapter):
    """Feishu-shaped adapter: Card JSON 2.0 streaming create/patch."""

    def __init__(self) -> None:
        super().__init__()
        self.cards: list[dict[str, Any]] = []
        self.card_updates: list[dict[str, Any]] = []

    async def send_streaming_card(self, chat_id: str, text: str, *, reply_to: str = "",
                                  title: str = "Atlas", done: bool = False) -> SendResult:
        self.cards.append({"chat_id": chat_id, "text": text, "title": title, "done": done})
        self._next_id += 1
        return SendResult(ok=True, message_id=f"card{self._next_id}")

    async def update_streaming_card(self, chat_id: str, message_id: str, text: str, *,
                                    reply_to: str = "", title: str = "Atlas",
                                    done: bool = False) -> SendResult:
        self.card_updates.append({
            "chat_id": chat_id, "message_id": message_id, "text": text, "done": done,
        })
        return SendResult(ok=True, message_id=message_id)


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_visible_text_policies() -> None:
    text = ReplyUpdate(text="正在读取文件")
    assert visible_text(text, "assistantChanges") == "正在读取文件"
    tool = ReplyUpdate(text="正在读取文件", tool_name="read_file", tool_status="running")
    assert visible_text(tool, "assistantChanges") == "正在读取文件"
    assert "read_file" in visible_text(tool, "assistantToolcallsChanges")
    assert visible_text(tool, "summaryChanges") == ""
    done = ReplyUpdate(text="完成", done=True, files_changed=["a.py", "a.py", "b.py"])
    summary = visible_text(done, "summaryChanges")
    assert "完成" in summary and "变更文件：a.py, b.py" in summary
    card = visible_text(done, "streamingCard", tool_count=3)
    assert "工具调用：3 次（已折叠）" in card


def test_final_mode_defers_every_update_to_one_send() -> None:
    adapter = FakeAdapter()
    reply = StreamingReply(adapter, "dm-1", granularity="assistantChanges", reply_mode="final")
    asyncio.run(reply.push(ReplyUpdate(text="第一段")))
    asyncio.run(reply.push(ReplyUpdate(text="第一段第二段", tool_name="read_file")))
    assert adapter.sent == [] and adapter.edits == []
    result = asyncio.run(reply.finish("最终结果", files_changed=["main.py"]))
    assert result["sent"] is True
    assert len(adapter.sent) == 1
    body = adapter.sent[0][1]
    assert "最终结果" in body and "main.py" in body
    assert "read_file" not in body  # assistantChanges hides tool calls


def test_stream_mode_sends_then_throttles_then_edits() -> None:
    adapter = FakeAdapter()
    clock = Clock()
    reply = StreamingReply(
        adapter, "dm-1", granularity="assistantChanges", reply_mode="stream",
        min_interval=1.0, clock=clock,
    )
    first = asyncio.run(reply.push(ReplyUpdate(text="第一段")))
    assert first["sent"] is True and first["message_id"] == "m1"
    assert adapter.typing == ["dm-1"]
    clock.advance(0.2)
    throttled = asyncio.run(reply.push(ReplyUpdate(text="第一段+第二段")))
    assert throttled["reason"] == "throttled"
    clock.advance(1.0)
    updated = asyncio.run(reply.push(ReplyUpdate(text="第一段+第二段+第三段")))
    assert updated["sent"] is True and updated["updated"] is True
    assert adapter.edits[-1][1] == "m1"
    clock.advance(1.0)
    final = asyncio.run(reply.finish("最终完整结论"))
    assert final["updated"] is True
    assert adapter.edits[-1][2] == "最终完整结论"
    assert len(adapter.sent) == 1  # no duplicate full send


def test_stream_card_granularity_creates_then_patches_one_card() -> None:
    adapter = FakeCardAdapter()
    clock = Clock()
    reply = StreamingReply(
        adapter, "oc_chat", granularity="streamingCard", reply_mode="stream",
        min_interval=0.5, clock=clock, title="Atlas Bot",
    )
    first = asyncio.run(reply.push(ReplyUpdate(text="正在生成", tool_name="terminal")))
    assert first["sent"] is True
    assert adapter.cards[0]["title"] == "Atlas Bot"
    assert "terminal" not in adapter.cards[0]["text"]  # tools stay collapsed
    clock.advance(1.0)
    asyncio.run(reply.push(ReplyUpdate(text="正在生成第二段", tool_name="read_file")))
    assert adapter.card_updates[-1]["message_id"] == "card1"
    final = asyncio.run(reply.finish("完成", files_changed=["core/a.py"]))
    assert final["updated"] is True
    last = adapter.card_updates[-1]
    assert last["done"] is True
    assert "完成" in last["text"] and "core/a.py" in last["text"]
    assert "工具调用：2 次" in last["text"]
    assert len(adapter.sent) == 0


def test_adapter_without_streaming_path_falls_back_to_final_chunks() -> None:
    class PlainAdapter:
        max_message_length = 10

        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, chat_id: str, content: str, *, reply_to: str = "", attachments=None,
                       metadata=None) -> SendResult:
            self.sent.append(content)
            return SendResult(ok=True, message_id="plain-1")

    adapter = PlainAdapter()
    reply = StreamingReply(adapter, "dm", granularity="assistantToolcallsChanges",
                           reply_mode="stream")
    asyncio.run(reply.push(ReplyUpdate(text="中间状态")))
    assert adapter.sent == []
    asyncio.run(reply.finish("最终"))
    assert adapter.sent == ["最终"]


def test_summary_granularity_only_sends_terminal_result() -> None:
    adapter = FakeAdapter()
    reply = StreamingReply(adapter, "dm", granularity="summaryChanges", reply_mode="stream")
    for chunk in ("一", "二", "三"):
        asyncio.run(reply.push(ReplyUpdate(text=chunk)))
    assert adapter.sent == [] and adapter.edits == []
    asyncio.run(reply.finish("摘要结果"))
    assert adapter.sent[-1][1] == "摘要结果"


def test_long_final_replaces_streamed_message_with_complete_send() -> None:
    adapter = FakeAdapter()  # max_message_length = 40
    clock = Clock()
    reply = StreamingReply(adapter, "dm", reply_mode="stream", min_interval=0.0, clock=clock)
    asyncio.run(reply.push(ReplyUpdate(text="短")))
    final = "很长" * 30
    result = asyncio.run(reply.finish(final))
    assert result["replaced"] is True
    assert adapter.sent[-1][1] == final  # nothing truncated
