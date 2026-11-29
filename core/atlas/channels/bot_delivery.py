"""Bot-origin automation result delivery (ZCode ``cronBotDelivery`` parity).

An automation created from a bot conversation must push its terminal result
back into the *same* provider/chat/thread.  ZCode registers a terminal-run
watcher **before** the prompt is dispatched; Atlas keeps the same contract as
three durable pieces so a crash or retry cannot double-send:

* :meth:`BotDeliveryLedger.register_watch` — the trusted target
  (provider + bot + chat + thread + root message), registered at creation or
  before dispatch;
* :meth:`BotDeliveryLedger.claim` — one row per ``(automation_id, run_id)``;
  a replayed terminal event claims nothing and sends nothing;
* :meth:`BotDeliveryLedger.mark_sent` / :meth:`mark_failed` — the settled
  outcome, including the idempotency key used by the channel delivery queue.

:class:`BotDeliveryService` turns a terminal run into exactly one send.  The
sender is injected (``async (channel, chat_id, text, ...) -> SendResult |
str | bool``) so tests exercise normal, duplicate, failure, cancel and
no-channel paths without a real Telegram/WeChat account.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

WATCH_STATES = frozenset({"watching", "disabled"})
RUN_STATUSES = frozenset({"pending", "queued", "sent", "failed", "empty", "duplicate", "skipped"})

#: Delivery modes that carry a bot identity.  ``channel`` remains accepted so a
#: bot-origin automation keeps working with the legacy delivery shape.
BOT_DELIVERY_MODES = frozenset({"bot", "channel"})

BotSender = Callable[..., Awaitable[Any]]


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def default_bot_delivery_path() -> Path:
    from atlas.config import get_config

    return get_config().db_path.parent / "bot-delivery.sqlite"


def delivery_idempotency_key(automation_id: str, run_id: str, target: dict[str, Any]) -> str:
    """Stable key: one terminal push per automation run and target."""
    material = "\x1f".join([
        "bot-delivery", automation_id, run_id,
        _text(target.get("provider")), _text(target.get("bot_id")),
        _text(target.get("chat_id")), _text(target.get("thread_id")),
    ])
    return "botdeliv-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:48]


def normalize_target(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Validate and normalize one bot delivery target.

    ``provider`` + ``bot_id`` + ``chat_id`` are required; a thread and root
    message are optional topic coordinates.  ``provider_user_id`` is the bound
    private-chat owner and is never used as the destination by itself.
    """
    raw = raw if isinstance(raw, dict) else {}
    provider = _text(raw.get("provider")).lower()
    bot_id = _text(raw.get("bot_id"))
    chat_id = _text(raw.get("chat_id") or raw.get("target"))
    if not provider:
        raise ValueError("bot delivery target 需要 provider")
    if not bot_id:
        raise ValueError("bot delivery target 需要 bot_id")
    if not chat_id:
        raise ValueError("bot delivery target 需要 chat_id")
    for value, label, limit in (
        (provider, "provider", 40), (bot_id, "bot_id", 100), (chat_id, "chat_id", 200),
    ):
        if len(value) > limit or any(ord(char) < 32 for char in value):
            raise ValueError(f"bot delivery target {label} 无效")
    return {
        "provider": provider,
        "bot_id": bot_id,
        "chat_id": chat_id,
        "thread_id": _text(raw.get("thread_id"))[:200],
        "root_message_id": _text(raw.get("root_message_id"))[:200],
        "provider_user_id": _text(raw.get("provider_user_id"))[:200],
        "source_message_ref": _text(raw.get("source_message_ref"))[:500],
    }


class BotDeliveryLedger:
    """SQLite watch registry + per-run idempotency ledger."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_bot_delivery_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_delivery_watches ("
                "automation_id TEXT PRIMARY KEY, provider TEXT NOT NULL, bot_id TEXT NOT NULL, "
                "chat_id TEXT NOT NULL, thread_id TEXT NOT NULL DEFAULT '', "
                "root_message_id TEXT NOT NULL DEFAULT '', "
                "provider_user_id TEXT NOT NULL DEFAULT '', "
                "source_message_ref TEXT NOT NULL DEFAULT '', "
                "state TEXT NOT NULL DEFAULT 'watching', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_delivery_runs ("
                "automation_id TEXT NOT NULL, run_id TEXT NOT NULL, "
                "provider TEXT NOT NULL, bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, "
                "thread_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'pending', "
                "attempts INTEGER NOT NULL DEFAULT 0, delivery_key TEXT NOT NULL DEFAULT '', "
                "error TEXT NOT NULL DEFAULT '', text_hash TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY(automation_id, run_id))"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_bot_delivery_runs_status "
                "ON bot_delivery_runs(status, updated_at DESC)"
            )

    # -- watch registry -----------------------------------------------------

    def register_watch(self, automation_id: str, target: dict[str, Any]) -> dict[str, Any]:
        automation = _text(automation_id)
        if not automation:
            raise ValueError("automation_id 不能为空")
        normalized = normalize_target(target)
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO bot_delivery_watches(automation_id,provider,bot_id,chat_id,thread_id,"
                "root_message_id,provider_user_id,source_message_ref,state,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(automation_id) DO UPDATE SET "
                "provider=excluded.provider, bot_id=excluded.bot_id, chat_id=excluded.chat_id, "
                "thread_id=excluded.thread_id, root_message_id=excluded.root_message_id, "
                "provider_user_id=excluded.provider_user_id, "
                "source_message_ref=excluded.source_message_ref, state=excluded.state, "
                "updated_at=excluded.updated_at",
                (
                    automation, normalized["provider"], normalized["bot_id"], normalized["chat_id"],
                    normalized["thread_id"], normalized["root_message_id"],
                    normalized["provider_user_id"], normalized["source_message_ref"],
                    "watching", now, now,
                ),
            )
        return self.watch(automation)  # type: ignore[return-value]

    def watch(self, automation_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_delivery_watches WHERE automation_id=?",
                (_text(automation_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def remove_watch(self, automation_id: str) -> bool:
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "DELETE FROM bot_delivery_watches WHERE automation_id=?",
                (_text(automation_id),),
            )
            return cursor.rowcount > 0

    def set_watch_state(self, automation_id: str, state: str) -> dict[str, Any]:
        if state not in WATCH_STATES:
            raise ValueError("watch state 必须是 watching|disabled")
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE bot_delivery_watches SET state=?, updated_at=? WHERE automation_id=?",
                (state, _stamp(), _text(automation_id)),
            )
            if cursor.rowcount != 1:
                raise KeyError(automation_id)
        return self.watch(automation_id)  # type: ignore[return-value]

    # -- per-run claim ------------------------------------------------------

    def claim(
        self, automation_id: str, run_id: str, target: dict[str, Any], *,
        allow_retry: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        """Claim one terminal delivery.  Returns ``(claimed, row)``.

        A duplicate terminal event for the same run returns ``(False, row)``
        with the first outcome, so a replay can never resend.  Only an explicit
        operator retry (``allow_retry=True``) may re-claim a failed/empty row.
        """
        automation = _text(automation_id)
        run = _text(run_id)
        if not automation or not run:
            raise ValueError("automation_id 和 run_id 不能为空")
        normalized = normalize_target(target)
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            existing = db.execute(
                "SELECT * FROM bot_delivery_runs WHERE automation_id=? AND run_id=?",
                (automation, run),
            ).fetchone()
            if existing is not None:
                row = dict(existing)
                if allow_retry and row["status"] in {"failed", "empty"}:
                    db.execute(
                        "UPDATE bot_delivery_runs SET status='pending',provider=?,"
                        "bot_id=?,chat_id=?,"
                        "thread_id=?,attempts=attempts+1,error='',updated_at=? "
                        "WHERE automation_id=? AND run_id=?",
                        (
                            normalized["provider"], normalized["bot_id"], normalized["chat_id"],
                            normalized["thread_id"], now, automation, run,
                        ),
                    )
                    fresh = db.execute(
                        "SELECT * FROM bot_delivery_runs WHERE automation_id=? AND run_id=?",
                        (automation, run),
                    ).fetchone()
                    return True, dict(fresh)
                return False, row
            db.execute(
                "INSERT INTO bot_delivery_runs(automation_id,run_id,provider,bot_id,chat_id,"
                "thread_id,status,attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    automation, run, normalized["provider"], normalized["bot_id"],
                    normalized["chat_id"], normalized["thread_id"], "pending", 1, now, now,
                ),
            )
            row = db.execute(
                "SELECT * FROM bot_delivery_runs WHERE automation_id=? AND run_id=?",
                (automation, run),
            ).fetchone()
            return True, dict(row)

    def finish(
        self, automation_id: str, run_id: str, *, status: str, delivery_key: str = "",
        error: str = "", text_hash: str = "",
    ) -> dict[str, Any]:
        if status not in RUN_STATUSES - {"pending"}:
            raise ValueError(f"invalid bot delivery status: {status}")
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE bot_delivery_runs SET status=?,delivery_key=?,error=?,text_hash=?,"
                "updated_at=? WHERE automation_id=? AND run_id=?",
                (
                    status, _text(delivery_key)[:200], _text(error)[:2000],
                    _text(text_hash)[:64], _stamp(), _text(automation_id), _text(run_id),
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError((automation_id, run_id))
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_delivery_runs WHERE automation_id=? AND run_id=?",
                (_text(automation_id), _text(run_id)),
            ).fetchone()
        return dict(row)

    def run(self, automation_id: str, run_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_delivery_runs WHERE automation_id=? AND run_id=?",
                (_text(automation_id), _text(run_id)),
            ).fetchone()
        return dict(row) if row is not None else None

    def list_runs(self, automation_id: str = "", *, limit: int = 100) -> list[dict[str, Any]]:
        cap = max(1, min(500, int(limit)))
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            if automation_id:
                rows = db.execute(
                    "SELECT * FROM bot_delivery_runs WHERE automation_id=? "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (_text(automation_id), cap),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM bot_delivery_runs ORDER BY updated_at DESC LIMIT ?",
                    (cap,),
                ).fetchall()
        return [dict(row) for row in rows]

    # -- convenience for tests/operators ------------------------------------

    def pending_count(self) -> int:
        with self._lock, sqlite3.connect(self.path) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM bot_delivery_runs WHERE status='pending'",
            ).fetchone()[0])


def _text_from_outcome(outcome: dict[str, Any]) -> str:
    result = outcome.get("result")
    if isinstance(result, dict):
        return _text(result.get("text") or result.get("summary"))
    return _text(result)


def terminal_text(record: dict[str, Any], outcome: dict[str, Any]) -> str:
    """Render the push text for one terminal run (ok / error / cancelled)."""
    status = _text(outcome.get("status")).lower() or "ok"
    name = _text(record.get("name")) or _text(record.get("id")) or "自动化"
    detail = _text_from_outcome(outcome)
    if status in {"ok", "completed", "success"}:
        return detail
    if status in {"cancelled", "canceled"}:
        return f"自动化「{name}」已取消。" + (f"\n{detail}" if detail else "")
    error = _text(outcome.get("error"))
    body = f"自动化「{name}」失败。" + (f"\n{error}" if error else "")
    return body + (f"\n{detail}" if detail else "")


class BotDeliveryService:
    """Resolve a trusted target, claim the run exactly once, then send."""

    def __init__(
        self,
        ledger: BotDeliveryLedger | None = None,
        *,
        sender: BotSender | None = None,
        bots: Any = None,
    ) -> None:
        self.ledger = ledger or BotDeliveryLedger()
        self._sender = sender
        self._bots = bots

    # -- target resolution --------------------------------------------------

    def target_for(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Trusted target: persisted delivery fields, else the registered watch."""
        delivery = record.get("delivery") if isinstance(record, dict) else None
        delivery = delivery if isinstance(delivery, dict) else {}
        mode = _text(delivery.get("mode")).lower()
        has_bot = bool(_text(delivery.get("bot_id")) or mode == "bot")
        if has_bot:
            provider = _text(delivery.get("provider"))
            bot_id = _text(delivery.get("bot_id"))
            chat_id = _text(delivery.get("target") or delivery.get("chat_id"))
            if not provider or not bot_id or not chat_id:
                return None
            try:
                return normalize_target({
                    "provider": provider, "bot_id": bot_id, "chat_id": chat_id,
                    "thread_id": delivery.get("thread_id"),
                    "root_message_id": delivery.get("root_message_id"),
                })
            except ValueError:
                return None
        watch = self.ledger.watch(_text(record.get("id")))
        if watch is None or watch.get("state") != "watching":
            return None
        return normalize_target(watch)

    def _bot_enabled(self, target: dict[str, Any]) -> tuple[bool, str]:
        if self._bots is None:
            return True, ""
        try:
            bot = self._bots.get_bot(target["bot_id"])
            if bot is None:
                return False, "bot 不存在"
            if not bool(bot.get("enabled")):
                return False, "bot 已停用"
            state = self._bots.state(target["bot_id"])
            if not target.get("chat_id"):
                target["chat_id"] = _text(state.get("chat_id"))
            if not target.get("provider_user_id"):
                target["provider_user_id"] = _text(state.get("provider_user_id"))
            if state.get("chat_id") and _text(state.get("chat_id")) != target["chat_id"]:
                # A bot's BotState.chat_id is its private binding; group/topic
                # delivery is valid only when that chat is a bound group.
                resolve_group = getattr(self._bots, "resolve_group_task", None)
                group = None
                if callable(resolve_group):
                    group = resolve_group(
                        target["bot_id"], target["chat_id"],
                        thread_id=target.get("thread_id", ""),
                    )
                    if group is None:
                        sessions = getattr(self._bots, "group_sessions", None)
                        if callable(sessions):
                            group = next(
                                (row for row in sessions(target["bot_id"])
                                 if row.get("chat_id") == target["chat_id"]),
                                None,
                            )
                if group is None:
                    return False, "目标 chat 不属于该 bot 的绑定会话"
        except (AttributeError, LookupError, ValueError) as exc:
            return False, str(exc)
        return True, ""

    # -- delivery ------------------------------------------------------------

    async def deliver_outcome(
        self, record: dict[str, Any], outcome: dict[str, Any], *,
        sender: BotSender | None = None, retry_failed: bool = False,
    ) -> dict[str, Any]:
        """Deliver one terminal automation outcome to its bot target exactly once."""
        automation_id = _text(record.get("id"))
        run_id = _text(outcome.get("run_id"))
        target = self.target_for(record)
        if target is None:
            return {"handled": False, "status": "no_target", "automation_id": automation_id}
        if not run_id:
            # Without a run identity we cannot guarantee at-most-once; refuse
            # rather than risk a duplicate push on replay.
            return {"handled": True, "status": "failed", "reason": "missing_run_id",
                    "automation_id": automation_id, "target": target}
        ok_bot, bot_error = self._bot_enabled(target)
        if not ok_bot:
            return {"handled": True, "status": "failed", "reason": "bot_unavailable",
                    "error": bot_error, "automation_id": automation_id, "target": target}
        claimed, row = self.ledger.claim(
            automation_id, run_id, target, allow_retry=retry_failed,
        )
        if not claimed:
            return {
                "handled": True, "status": "duplicate", "automation_id": automation_id,
                "run_id": run_id, "target": target, "previous": row.get("status"),
                "delivery_key": row.get("delivery_key", ""),
            }
        text = terminal_text(record, outcome)
        if not text.strip():
            self.ledger.finish(automation_id, run_id, status="empty", error="empty result")
            return {"handled": True, "status": "empty", "automation_id": automation_id,
                    "run_id": run_id, "target": target}
        text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        active_sender = sender or self._sender
        if active_sender is None:
            self.ledger.finish(
                automation_id, run_id, status="failed", error="no-channel",
                text_hash=text_hash,
            )
            return {"handled": True, "status": "failed", "reason": "no-channel",
                    "automation_id": automation_id, "run_id": run_id, "target": target}
        key = delivery_idempotency_key(automation_id, run_id, target)
        attempts = 0
        last_error = ""
        while attempts < 2:
            attempts += 1
            try:
                result = await active_sender(
                    target["provider"], target["chat_id"], text,
                    thread_id=target["thread_id"],
                    bot_id=target["bot_id"],
                    account=target["bot_id"],
                    key=key,
                )
            except Exception as exc:  # noqa: BLE001 — a sender failure becomes a failed ledger row
                last_error = str(exc) or exc.__class__.__name__
                break
            accepted, retryable, error = _sender_result(result)
            if accepted:
                self.ledger.finish(
                    automation_id, run_id, status="queued" if isinstance(result, str) else "sent",
                    delivery_key=key, text_hash=text_hash,
                )
                return {
                    "handled": True, "status": "sent", "automation_id": automation_id,
                    "run_id": run_id, "target": target, "delivery_key": key,
                    "attempts": attempts, "message_id": _message_id(result),
                }
            last_error = error or "send failed"
            if not retryable:
                break
        self.ledger.finish(
            automation_id, run_id, status="failed", delivery_key=key,
            error=last_error, text_hash=text_hash,
        )
        return {
            "handled": True, "status": "failed", "reason": "send_failed",
            "error": last_error, "automation_id": automation_id, "run_id": run_id,
            "target": target, "attempts": attempts,
        }


def _sender_result(result: Any) -> tuple[bool, bool, str]:
    """Interpret a sender result: bool, dict, SendResult or a queued key string."""
    if isinstance(result, bool):
        return result, False, "" if result else "send failed"
    if isinstance(result, str):
        return bool(result), False, "" if result else "send failed"
    if isinstance(result, dict):
        ok = bool(result.get("ok", result.get("message_id")))
        return ok, bool(result.get("retryable")), _text(result.get("error"))
    ok = bool(getattr(result, "ok", False))
    return ok, bool(getattr(result, "retryable", False)), _text(getattr(result, "error", ""))


def _message_id(result: Any) -> str:
    if isinstance(result, dict):
        return _text(result.get("message_id"))
    return _text(getattr(result, "message_id", ""))


__all__ = [
    "BOT_DELIVERY_MODES",
    "BotDeliveryLedger",
    "BotDeliveryService",
    "RUN_STATUSES",
    "WATCH_STATES",
    "default_bot_delivery_path",
    "delivery_idempotency_key",
    "normalize_target",
    "terminal_text",
]
