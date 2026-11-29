"""Durable bot topic history and resource index (ZCode topicHistory parity).

Feishu topic collaboration used to keep history in a process-local dict: a
restart lost every thread and a history attachment could not be produced for a
new consumer.  This module persists:

* normalized topic messages keyed by ``topic_key + event_id``;
* per-consumer checkpoints advanced only after a successful ACK;
* the single-file ``topic_history`` attachment payload plus its request token;
* an authorization-bound resource index (file/image keys seen in the topic).

:class:`atlas.channels.topic_collaboration.TopicCollaborationEngine` delegates
to this store when one is configured, while standalone callers keep the
in-memory primitives.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

MAX_TOPIC_HISTORY = 200


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _text(value: Any) -> str:
    return "" if value is None else str(value)


class TopicHistoryStore:
    """SQLite-backed durable topic history/checkpoint/resource store."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS topic_messages ("
                "topic_key TEXT NOT NULL, event_id TEXT NOT NULL, ts REAL NOT NULL, "
                "sender_id TEXT NOT NULL DEFAULT '', sender_name TEXT NOT NULL DEFAULT '', "
                "text TEXT NOT NULL DEFAULT '', reply_to TEXT NOT NULL DEFAULT '', "
                "attachments TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL, "
                "PRIMARY KEY(topic_key, event_id))"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_topic_messages_ts "
                "ON topic_messages(topic_key, ts)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS topic_checkpoints ("
                "topic_key TEXT NOT NULL, consumer_id TEXT NOT NULL, cursor REAL NOT NULL DEFAULT 0, "
                "updated_at TEXT NOT NULL, PRIMARY KEY(topic_key, consumer_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS topic_pending_acks ("
                "request_id TEXT PRIMARY KEY, topic_key TEXT NOT NULL, consumer_id TEXT NOT NULL, "
                "high_watermark REAL NOT NULL, created_at REAL NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS topic_resources ("
                "topic_key TEXT NOT NULL, resource_id TEXT NOT NULL, metadata TEXT NOT NULL DEFAULT '{}', "
                "created_at TEXT NOT NULL, PRIMARY KEY(topic_key, resource_id))"
            )

    # -- messages -----------------------------------------------------------

    def record_message(self, topic_key: str, message: dict[str, Any]) -> bool:
        event_id = _text(message.get("event_id")).strip()
        if not topic_key or not event_id:
            return False
        attachments = message.get("attachments")
        if not isinstance(attachments, list):
            attachments = []
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO topic_messages(topic_key,event_id,ts,sender_id,"
                "sender_name,text,reply_to,attachments,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    topic_key, event_id, float(message.get("ts") or time.time()),
                    _text(message.get("sender_id")), _text(message.get("sender_name")),
                    _text(message.get("text")), _text(message.get("reply_to_event_id")
                                                     or message.get("reply_to")),
                    json.dumps(attachments, ensure_ascii=False), _stamp(),
                ),
            )
            return cursor.rowcount == 1

    def messages(self, topic_key: str, *, after: float = 0.0, limit: int = MAX_TOPIC_HISTORY) -> list[dict[str, Any]]:
        cap = max(1, min(MAX_TOPIC_HISTORY, int(limit)))
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM topic_messages WHERE topic_key=? AND ts>? "
                "ORDER BY ts,event_id LIMIT ?",
                (topic_key, float(after), cap),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            try:
                item["attachments"] = json.loads(item.get("attachments") or "[]")
            except (TypeError, ValueError):
                item["attachments"] = []
            result.append(item)
        return result

    def message_count(self, topic_key: str) -> int:
        with self._lock, sqlite3.connect(self.path) as db:
            return int(db.execute(
                "SELECT COUNT(*) FROM topic_messages WHERE topic_key=?", (topic_key,),
            ).fetchone()[0])

    # -- checkpoints / history attachment -----------------------------------

    def checkpoint(self, topic_key: str, consumer_id: str = "default") -> float:
        with self._lock, sqlite3.connect(self.path) as db:
            row = db.execute(
                "SELECT cursor FROM topic_checkpoints WHERE topic_key=? AND consumer_id=?",
                (topic_key, consumer_id),
            ).fetchone()
        return float(row[0]) if row else 0.0

    def prepare_history(
        self, topic_key: str, *, consumer_id: str = "default", limit: int = MAX_TOPIC_HISTORY,
    ) -> dict[str, Any]:
        cursor = self.checkpoint(topic_key, consumer_id)
        messages = self.messages(topic_key, after=cursor, limit=limit)
        high_watermark = max((float(item.get("ts") or 0) for item in messages), default=cursor)
        request_id = uuid.uuid4().hex
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO topic_pending_acks(request_id,topic_key,consumer_id,high_watermark,created_at) "
                "VALUES(?,?,?,?,?)",
                (request_id, topic_key, consumer_id, high_watermark, time.time()),
            )
        lines = [{
            "event_id": item.get("event_id", ""),
            "timestamp": item.get("ts", 0),
            "sender_id": item.get("sender_id", ""),
            "sender_name": item.get("sender_name", ""),
            "text": item.get("text", ""),
            "reply_to": item.get("reply_to", ""),
            "attachments": item.get("attachments", []),
        } for item in messages]
        filename = f"topic-history-{topic_key.replace(':', '_')[:80]}-{request_id[:8]}.json"
        return {
            "request_id": request_id,
            "consumer_id": consumer_id,
            "cursor": cursor,
            "high_watermark": high_watermark,
            "count": len(lines),
            "revision": f"{topic_key}:{int(high_watermark * 1000)}",
            "attachment": {
                "kind": "topic_history",
                "mime_type": "application/json",
                "filename": filename,
                "text": json.dumps(lines, ensure_ascii=False),
            },
        }

    def ack_history(
        self, topic_key: str, request_id: str, *, consumed: bool,
        consumer_id: str = "default",
    ) -> float:
        with self._lock, sqlite3.connect(self.path) as db:
            row = db.execute(
                "SELECT topic_key,consumer_id,high_watermark FROM topic_pending_acks WHERE request_id=?",
                (request_id,),
            ).fetchone()
            if row is None:
                raise KeyError("unknown or already acknowledged history request")
            if row[0] != topic_key or row[1] != consumer_id:
                raise KeyError("history request does not belong to this topic/consumer")
            db.execute("DELETE FROM topic_pending_acks WHERE request_id=?", (request_id,))
            if not consumed:
                return self.checkpoint(topic_key, consumer_id)
            watermark = float(row[2])
            db.execute(
                "INSERT INTO topic_checkpoints(topic_key,consumer_id,cursor,updated_at) "
                "VALUES(?,?,?,?) ON CONFLICT(topic_key,consumer_id) DO UPDATE SET "
                "cursor=MAX(cursor,excluded.cursor), updated_at=excluded.updated_at",
                (topic_key, consumer_id, watermark, _stamp()),
            )
        return self.checkpoint(topic_key, consumer_id)

    # -- resources -----------------------------------------------------------

    def index_resource(self, topic_key: str, resource_id: str, metadata: dict[str, Any]) -> None:
        if not topic_key or not resource_id:
            raise ValueError("topic_key and resource_id are required")
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO topic_resources(topic_key,resource_id,metadata,created_at) "
                "VALUES(?,?,?,?) ON CONFLICT(topic_key,resource_id) DO UPDATE SET "
                "metadata=excluded.metadata",
                (topic_key, str(resource_id), json.dumps(metadata or {}, ensure_ascii=False), _stamp()),
            )

    def resource(self, topic_key: str, resource_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            row = db.execute(
                "SELECT metadata FROM topic_resources WHERE topic_key=? AND resource_id=?",
                (topic_key, str(resource_id)),
            ).fetchone()
        if row is None:
            return None
        try:
            return dict(json.loads(row[0] or "{}"))
        except (TypeError, ValueError):
            return {}

    def list_resources(self, topic_key: str) -> list[dict[str, Any]]:
        with self._lock, sqlite3.connect(self.path) as db:
            rows = db.execute(
                "SELECT resource_id,metadata,created_at FROM topic_resources "
                "WHERE topic_key=? ORDER BY created_at", (topic_key,),
            ).fetchall()
        result = []
        for resource_id, metadata, created_at in rows:
            try:
                parsed = json.loads(metadata or "{}")
            except (TypeError, ValueError):
                parsed = {}
            result.append({"resource_id": resource_id, **dict(parsed), "created_at": created_at})
        return result

    # -- revisions / authorized resource read -------------------------------

    def revision(self, topic_key: str, *, consumer_id: str = "default") -> dict[str, Any]:
        """Group-background history revision: cursor + latest watermark."""
        messages = self.messages(topic_key, after=0.0, limit=MAX_TOPIC_HISTORY)
        high = max((float(item.get("ts") or 0) for item in messages), default=0.0)
        return {
            "topic_key": topic_key,
            "consumer_id": consumer_id,
            "checkpoint": self.checkpoint(topic_key, consumer_id),
            "high_watermark": high,
            "message_count": self.message_count(topic_key),
            "revision": f"{topic_key}:{int(high * 1000)}",
        }

    def read_resource(
        self, topic_key: str, resource_id: str, *, request_id: str, task_id: str,
    ) -> dict[str, Any]:
        """Authorized ``ReadTopicResource`` equivalent.

        Only resources indexed for this topic are visible.  Inline content
        (``text``) is returned directly; binary/transport resources return
        their metadata plus ``requires_transport: True`` so the caller must use
        the channel adapter's authenticated reader instead of a blind local
        path read.
        """
        if not request_id or not task_id:
            raise ValueError("request_id and task_id are required")
        metadata = self.resource(topic_key, str(resource_id))
        if metadata is None:
            raise KeyError("resource is not indexed for this topic")
        result: dict[str, Any] = {
            "topic_key": topic_key,
            "resource_id": str(resource_id),
            "request_id": request_id,
            "task_id": task_id,
            "authorized": True,
            "metadata": dict(metadata),
            "requires_transport": "text" not in metadata,
        }
        if isinstance(metadata.get("text"), str):
            result["text"] = metadata["text"]
        return result


__all__ = ["MAX_TOPIC_HISTORY", "TopicHistoryStore"]
