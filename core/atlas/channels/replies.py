"""Reply granularity + streaming replies (ZCode ``bots.replyGranularity`` parity).

ZCode bots choose how much of a run is visible on the chat:

``assistantChanges``
    assistant text and a file-change summary; tool calls stay hidden.
``assistantToolcallsChanges``
    assistant text, tool progress lines and file changes (the fullest reply).
``summaryChanges``
    only the final result plus the file-change summary (low-noise).
``streamingCard``
    Feishu/Lark only: one Card JSON 2.0 streaming card that is patched while
    the run produces output; tool calls are folded into a collapsed summary.

:class:`StreamingReply` owns the delivery mechanics for one chat turn.  It
works with any adapter that implements ``edit_message`` / ``send_stream_update``
(Telegram progressive edits) or ``send_streaming_card`` /
``update_streaming_card`` (Feishu/Lark cards).  Adapters without either path
keep the reply until ``finish`` and deliver one complete, chunked message.

Everything is injected (adapter + clock), so the granularity policy and the
delivery ladder are tested without a real provider account.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

GRANULARITIES = (
    "assistantChanges", "assistantToolcallsChanges", "summaryChanges", "streamingCard",
)
STREAMING_CARD_GRANULARITY = "streamingCard"


@dataclass(slots=True)
class ReplyUpdate:
    """One run observation: a text snapshot, a tool event, or the terminal result."""

    text: str = ""
    tool_name: str = ""
    tool_status: str = ""
    tool_call_count: int = 0
    files_changed: list[str] = field(default_factory=list)
    done: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


def visible_text(
    update: ReplyUpdate, granularity: str = "assistantChanges",
    *, tool_count: int = 0, files: list[str] | None = None,
) -> str:
    """Render what one granularity shows for an accumulated reply state."""
    value = str(granularity or "assistantChanges")
    if value not in GRANULARITIES:
        value = "assistantChanges"
    pieces: list[str] = []
    if value == "summaryChanges":
        if update.done and update.text.strip():
            pieces.append(update.text.strip())
    else:
        if update.text.strip():
            pieces.append(update.text.strip())
        if value == "assistantToolcallsChanges" and update.tool_name:
            suffix = f"（{update.tool_status}）" if update.tool_status else ""
            pieces.append(f"🔧 {update.tool_name}{suffix}")
        if value == "streamingCard" and update.done and tool_count:
            pieces.append(f"工具调用：{tool_count} 次（已折叠）")
    changed = list(files if files is not None else update.files_changed)
    if update.done and changed:
        unique = list(dict.fromkeys(item for item in changed if str(item).strip()))
        if unique:
            pieces.append("变更文件：" + ", ".join(unique))
    return "\n".join(piece for piece in pieces if piece).strip()


class StreamingReply:
    """One bot reply: throttled progressive updates, then exactly one final send."""

    def __init__(
        self,
        adapter: Any,
        chat_id: str,
        *,
        granularity: str = "assistantChanges",
        reply_mode: str = "final",
        reply_to: str = "",
        min_interval: float = 0.9,
        clock: Any = None,
        title: str = "Atlas",
    ) -> None:
        self.adapter = adapter
        self.chat_id = str(chat_id)
        self.granularity = granularity if granularity in GRANULARITIES else "assistantChanges"
        self.reply_mode = "stream" if str(reply_mode).lower() == "stream" else "final"
        self.reply_to = str(reply_to or "")
        self.min_interval = max(0.0, float(min_interval or 0.0))
        self._clock = clock or time.monotonic
        self.title = title
        self.message_id = ""
        self.body = ""
        self.tool_count = 0
        self.files: list[str] = []
        self.last_visible = ""
        self.last_sent_at = 0.0
        self.sent_updates = 0
        self.skipped_updates = 0
        self.typing_sent = False

    # -- state ---------------------------------------------------------------

    def _can_stream(self) -> bool:
        if self.granularity == STREAMING_CARD_GRANULARITY:
            return callable(getattr(self.adapter, "send_streaming_card", None))
        return any(
            callable(getattr(self.adapter, name, None))
            for name in ("send_stream_update", "edit_message")
        )

    def _record(self, update: ReplyUpdate) -> None:
        if update.text.strip():
            self.body = update.text
        if update.tool_name:
            self.tool_count = max(self.tool_count + 1, update.tool_call_count)
        elif update.tool_call_count:
            self.tool_count = max(self.tool_count, update.tool_call_count)
        for path in update.files_changed:
            if path not in self.files:
                self.files.append(path)

    def _visible(self, done: bool = False) -> str:
        return visible_text(
            ReplyUpdate(text=self.body, done=done),
            self.granularity, tool_count=self.tool_count, files=self.files,
        )

    # -- progressive updates --------------------------------------------------

    async def push(self, update: ReplyUpdate) -> dict[str, Any]:
        """Apply one observation; speak only when the granularity + throttle allow."""
        self._record(update)
        if update.done:
            return await self.finish(update.text, files_changed=update.files_changed)
        if self.reply_mode != "stream" or not self._can_stream():
            self.skipped_updates += 1
            return {"sent": False, "updated": False, "reason": "deferred-to-final"}
        visible = self._visible()
        if not visible or visible == self.last_visible:
            self.skipped_updates += 1
            return {"sent": False, "updated": False, "reason": "unchanged"}
        now = self._clock()
        if self.message_id and now - self.last_sent_at < self.min_interval:
            self.skipped_updates += 1
            return {"sent": False, "updated": False, "reason": "throttled"}
        if not self.typing_sent:
            typing = getattr(self.adapter, "send_typing", None)
            if callable(typing):
                try:
                    await typing(self.chat_id)
                except Exception:  # noqa: BLE001 — typing is advisory only
                    logger.debug("typing indicator failed", exc_info=True)
            self.typing_sent = True
        result = await self._deliver(visible, done=False)
        if result.get("ok") and result.get("message_id"):
            self.message_id = str(result["message_id"])
        self.last_visible = visible
        self.last_sent_at = now
        self.sent_updates += 1
        return {"sent": True, "updated": bool(self.message_id), **result}

    async def _deliver(self, text: str, *, done: bool) -> dict[str, Any]:
        if self.granularity == STREAMING_CARD_GRANULARITY:
            sender = getattr(self.adapter, "send_streaming_card", None)
            updater = getattr(self.adapter, "update_streaming_card", None)
            if self.message_id and callable(updater):
                result = await updater(
                    self.chat_id, self.message_id, text, title=self.title, done=done)
            elif callable(sender):
                result = await sender(
                    self.chat_id, text, reply_to=self.reply_to, title=self.title, done=done)
            else:
                result = None
            return _result_dict(result)
        updater = getattr(self.adapter, "send_stream_update", None) or getattr(
            self.adapter, "edit_message", None)
        if self.message_id and callable(updater):
            result = await updater(self.chat_id, self.message_id, text)
        else:
            result = await self.adapter.send(self.chat_id, text, reply_to=self.reply_to)
        return _result_dict(result)

    # -- terminal send -------------------------------------------------------

    async def finish(
        self, text: str = "", *, files_changed: list[str] | None = None,
    ) -> dict[str, Any]:
        """Deliver the complete reply exactly once (editing the streamed target)."""
        if text.strip():
            self.body = text
        for path in files_changed or []:
            if path not in self.files:
                self.files.append(path)
        final_text = self._visible(done=True)
        if not final_text.strip():
            self.skipped_updates += 1
            return {"ok": False, "sent": False, "reason": "empty"}

        # A streaming card must end with a final (non-streaming) card state.
        if self.granularity == STREAMING_CARD_GRANULARITY and self.message_id:
            result = await self._deliver(final_text, done=True)
            if result.get("ok"):
                return {"sent": True, "updated": True, **result}
        elif self.message_id:
            limit = int(getattr(self.adapter, "max_message_length", 0) or 0)
            updater = getattr(self.adapter, "send_stream_update", None) or getattr(
                self.adapter, "edit_message", None)
            if callable(updater) and (not limit or len(final_text) <= limit):
                result = _result_dict(await updater(self.chat_id, self.message_id, final_text))
                if result.get("ok"):
                    return {"sent": True, "updated": True, **result}
            # Too long for one edit: replace it with the complete chunk list.
            result = _result_dict(await self.adapter.send(
                self.chat_id, final_text, reply_to=self.reply_to))
            return {"sent": True, "updated": False, "replaced": True, **result}

        result = _result_dict(await self.adapter.send(
            self.chat_id, final_text, reply_to=self.reply_to))
        if result.get("message_id"):
            self.message_id = str(result["message_id"])
        return {"sent": True, "updated": False, **result}


def _result_dict(result: Any) -> dict[str, Any]:
    """Normalize SendResult / dict sender results for the controller."""
    if result is None:
        return {"ok": False, "message_id": "", "error": "no sender"}
    if isinstance(result, dict):
        return {
            "ok": bool(result.get("ok", result.get("message_id"))),
            "message_id": str(result.get("message_id") or ""),
            "error": str(result.get("error") or ""),
        }
    return {
        "ok": bool(getattr(result, "ok", False)),
        "message_id": str(getattr(result, "message_id", "") or ""),
        "error": str(getattr(result, "error", "") or ""),
    }


__all__ = [
    "GRANULARITIES",
    "ReplyUpdate",
    "STREAMING_CARD_GRANULARITY",
    "StreamingReply",
    "visible_text",
]
