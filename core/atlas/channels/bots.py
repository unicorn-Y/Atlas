"""Bot entities for the channel gateway (ZCode bot-management parity).

Atlas historically modelled routing as ``channel+agent`` bindings.  ZCode also
has a first-class **Bot** object: a named provider identity with a reply mode,
command policy, allowed workspace scope, a private bind code, and per-actor
task mapping.  This module provides that persistent layer without duplicating
the channel transport stack:

* :class:`BotStore` — SQLite tables ``bots``, ``bot_states`` and
  ``bot_bind_codes`` in ``data/bots.sqlite``;
* 30-second ``/bind <code>`` private-chat binding flow;
* ``allowedWorkspaces`` enforcement (``all`` or an explicit path list);
* active task mapping (``activeTaskId`` / ``taskIds``) for ``/new``,
  ``/workspace``, ``/model``, ``/mode`` and ``/reply`` commands.

The channel router exposes the service over HTTP; tests inject a store rooted at
``tmp_path``.  Nothing here imports agent/runtime code.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

BOT_PROVIDERS = ("telegram", "webhook", "feishu", "lark", "weixin", "wechat_personal", "qqbot", "slack", "discord")
REPLY_MODES = ("final", "stream")
#: ZCode ``bots.replyGranularity`` options.  ``streamingCard`` is Feishu/Lark only.
REPLY_GRANULARITIES = (
    "assistantChanges", "assistantToolcallsChanges", "summaryChanges", "streamingCard",
)
STREAMING_CARD_PROVIDERS = frozenset({"feishu", "lark"})
DEFAULT_ALLOWED_COMMANDS = ("/new", "/workspace", "/model", "/mode", "/reply", "/status")
BIND_CODE_TTL_SECONDS = 30
MAX_BIND_CODE_TTL_SECONDS = 600
PENDING_KINDS = ("permission", "elicitation")
PENDING_STATUSES = ("pending", "approved", "denied", "expired")
_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _now() -> float:
    return time.time()


def default_bots_path() -> Path:
    from atlas.config import get_config

    return get_config().db_path.parent / "bots.sqlite"


class BotError(ValueError):
    """Configuration or bind-code validation error."""


class BotNotFoundError(LookupError):
    """No bot/state/bind code with the requested id."""


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _json_list(value: Any) -> list[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if str(item).strip()]


def _workspace_scope(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = {"mode": value}
    if not isinstance(value, dict):
        return {"mode": "all", "paths": []}
    mode = _text(value.get("mode"), "all").lower()
    if mode not in {"all", "selected"}:
        raise BotError("allowed_workspaces.mode 必须是 all|selected")
    paths = []
    for item in value.get("paths") or value.get("workspaces") or []:
        path = _text(item).strip()
        if not path:
            continue
        if len(path) > 500 or any(ord(char) < 32 for char in path):
            raise BotError("workspace 路径无效")
        paths.append(path)
    return {"mode": mode, "paths": list(dict.fromkeys(paths))}


def _bot_row(row: sqlite3.Row) -> dict[str, Any]:
    value = dict(row)
    value["enabled"] = bool(value.get("enabled"))
    value["allowed_commands"] = _json_list(value.get("allowed_commands"))
    if value.get("reply_granularity") not in REPLY_GRANULARITIES:
        value["reply_granularity"] = "assistantChanges"
    try:
        value["allowed_workspaces"] = _workspace_scope(value.get("allowed_workspaces"))
    except BotError:
        value["allowed_workspaces"] = {"mode": "all", "paths": []}
    return value


def _reply_shape(reply_mode: Any, granularity: Any, provider: str) -> tuple[str, str]:
    """Validate ZCode reply mode + granularity against the bot provider.

    ``streamingCard`` only exists for Feishu/Lark (Card JSON 2.0 streaming) and
    implies progressive delivery, so it pins ``reply_mode=stream``.
    """
    mode = _text(reply_mode, "final").lower()
    if mode not in REPLY_MODES:
        raise BotError("reply_mode 必须是 final|stream")
    value = _text(granularity, "assistantChanges").strip() or "assistantChanges"
    if value not in REPLY_GRANULARITIES:
        raise BotError(
            "reply_granularity 必须是 " + "|".join(REPLY_GRANULARITIES)
        )
    if value == "streamingCard":
        if provider not in STREAMING_CARD_PROVIDERS:
            raise BotError("streamingCard 仅支持 feishu/lark（Card JSON 2.0 流式卡片）")
        mode = "stream"
    return mode, value


def _state_row(row: sqlite3.Row | None, bot_id: str) -> dict[str, Any]:
    if row is None:
        return {
            "bot_id": bot_id, "provider_user_id": "", "chat_id": "", "active_task_id": "",
            "task_ids": [], "group_task_workspaces": {}, "model": "", "permission_mode": "",
            "bound_at": "", "updated_at": "",
        }
    value = dict(row)
    value["task_ids"] = _json_list(value.get("task_ids"))
    try:
        value["group_task_workspaces"] = dict(json.loads(value.get("group_task_workspaces") or "{}"))
    except (TypeError, ValueError):
        value["group_task_workspaces"] = {}
    return value


class BotStore:
    """SQLite-backed bot config/state/bind-code store."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_bots_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS bots ("
                "id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL, "
                "account TEXT NOT NULL DEFAULT '', enabled INTEGER NOT NULL DEFAULT 1, "
                "reply_mode TEXT NOT NULL DEFAULT 'final', "
                "reply_granularity TEXT NOT NULL DEFAULT 'assistantChanges', "
                "allowed_commands TEXT NOT NULL DEFAULT '[]', "
                "allowed_workspaces TEXT NOT NULL DEFAULT '{}', "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_states ("
                "bot_id TEXT PRIMARY KEY, provider_user_id TEXT NOT NULL DEFAULT '', "
                "chat_id TEXT NOT NULL DEFAULT '', active_task_id TEXT NOT NULL DEFAULT '', "
                "task_ids TEXT NOT NULL DEFAULT '[]', "
                "group_task_workspaces TEXT NOT NULL DEFAULT '{}', "
                "model TEXT NOT NULL DEFAULT '', permission_mode TEXT NOT NULL DEFAULT '', "
                "bound_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '')"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_bind_codes ("
                "code TEXT PRIMARY KEY, bot_id TEXT NOT NULL, created_at REAL NOT NULL, "
                "expires_at REAL NOT NULL, used_at REAL NOT NULL DEFAULT 0, "
                "used_by TEXT NOT NULL DEFAULT '')"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_group_sessions ("
                "bot_id TEXT NOT NULL, chat_id TEXT NOT NULL, thread_id TEXT NOT NULL DEFAULT '', "
                "task_id TEXT NOT NULL DEFAULT '', workspace TEXT NOT NULL DEFAULT '', "
                "authorization_id TEXT NOT NULL DEFAULT '', active INTEGER NOT NULL DEFAULT 1, "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "PRIMARY KEY(bot_id, chat_id, thread_id))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS bot_pending_requests ("
                "bot_id TEXT NOT NULL, request_id TEXT NOT NULL, kind TEXT NOT NULL, "
                "payload TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'pending', "
                "decision TEXT NOT NULL DEFAULT '', response TEXT NOT NULL DEFAULT '{}', "
                "created_at REAL NOT NULL, expires_at REAL NOT NULL, "
                "resolved_at REAL NOT NULL DEFAULT 0, resolved_by TEXT NOT NULL DEFAULT '', "
                "PRIMARY KEY(bot_id, request_id))"
            )
            # Bot config v3 migration: existing bots get the default granularity
            # without losing their current reply_mode.
            columns = {
                str(row[1]) for row in db.execute("PRAGMA table_info(bots)").fetchall()
            }
            if "reply_granularity" not in columns:
                db.execute(
                    "ALTER TABLE bots ADD COLUMN reply_granularity TEXT NOT NULL "
                    "DEFAULT 'assistantChanges'"
                )

    # -- config -------------------------------------------------------------

    def list_bots(self) -> list[dict[str, Any]]:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM bots ORDER BY created_at").fetchall()
        return [_bot_row(row) for row in rows]

    def get_bot(self, bot_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM bots WHERE id=?", (bot_id,)).fetchone()
        return _bot_row(row) if row is not None else None

    def create_bot(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = _text(payload.get("name")).strip()
        provider = _text(payload.get("provider")).strip().lower()
        if not name:
            raise BotError("name 不能为空")
        if not provider:
            raise BotError("provider 不能为空")
        if len(name) > 120 or any(ord(char) < 32 for char in name):
            raise BotError("name 无效")
        if provider not in BOT_PROVIDERS and not re.fullmatch(r"[a-z0-9_-]{1,40}", provider):
            raise BotError(f"未知 provider: {provider}")
        bot_id = _text(payload.get("id")).strip() or f"bot-{uuid.uuid4().hex[:10]}"
        if not _ID_PATTERN.fullmatch(bot_id):
            raise BotError("id 只能包含字母、数字、'_'、'.' 或 '-'")
        if self.get_bot(bot_id) is not None:
            raise BotError(f"bot 已存在: {bot_id}")
        reply_mode, reply_granularity = _reply_shape(
            payload.get("reply_mode"), payload.get("reply_granularity"), provider,
        )
        commands = _json_list(payload.get("allowed_commands") or DEFAULT_ALLOWED_COMMANDS)
        workspaces = _workspace_scope(payload.get("allowed_workspaces") or {"mode": "all", "paths": []})
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO bots(id,name,provider,account,enabled,reply_mode,reply_granularity,"
                "allowed_commands,allowed_workspaces,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    bot_id, name, provider, _text(payload.get("account")), 1 if payload.get("enabled", True) else 0,
                    reply_mode, reply_granularity, json.dumps(commands, ensure_ascii=False),
                    json.dumps(workspaces, ensure_ascii=False), now, now,
                ),
            )
        return self.get_bot(bot_id)  # type: ignore[return-value]

    def update_bot(self, bot_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get_bot(bot_id)
        if current is None:
            raise BotNotFoundError(bot_id)
        merge = dict(current)
        for key in ("name", "account"):
            if key in patch:
                merge[key] = _text(patch.get(key))
        if "provider" in patch:
            provider = _text(patch.get("provider")).strip().lower()
            if provider not in BOT_PROVIDERS and not re.fullmatch(r"[a-z0-9_-]{1,40}", provider):
                raise BotError(f"未知 provider: {provider}")
            merge["provider"] = provider
        if "enabled" in patch:
            merge["enabled"] = bool(patch.get("enabled"))
        if "reply_mode" in patch or "reply_granularity" in patch or "provider" in patch:
            merge["reply_mode"], merge["reply_granularity"] = _reply_shape(
                patch.get("reply_mode", merge.get("reply_mode")),
                patch.get("reply_granularity", merge.get("reply_granularity")),
                str(merge.get("provider") or ""),
            )
        if "allowed_commands" in patch:
            merge["allowed_commands"] = _json_list(patch.get("allowed_commands"))
        if "allowed_workspaces" in patch:
            merge["allowed_workspaces"] = _workspace_scope(patch.get("allowed_workspaces"))
        if not _text(merge.get("name")).strip():
            raise BotError("name 不能为空")
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "UPDATE bots SET name=?,provider=?,account=?,enabled=?,reply_mode=?,"
                "reply_granularity=?,allowed_commands=?,allowed_workspaces=?,updated_at=? "
                "WHERE id=?",
                (
                    merge["name"], merge["provider"], merge["account"],
                    1 if merge["enabled"] else 0, merge["reply_mode"],
                    merge["reply_granularity"],
                    json.dumps(merge["allowed_commands"], ensure_ascii=False),
                    json.dumps(merge["allowed_workspaces"], ensure_ascii=False),
                    _stamp(), bot_id,
                ),
            )
        return self.get_bot(bot_id)  # type: ignore[return-value]

    def delete_bot(self, bot_id: str) -> bool:
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute("DELETE FROM bots WHERE id=?", (bot_id,))
            db.execute("DELETE FROM bot_states WHERE bot_id=?", (bot_id,))
            db.execute("DELETE FROM bot_bind_codes WHERE bot_id=?", (bot_id,))
            return cursor.rowcount > 0

    # -- bind codes ---------------------------------------------------------

    def issue_bind_code(self, bot_id: str, ttl_seconds: int = BIND_CODE_TTL_SECONDS) -> dict[str, Any]:
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        if not bot.get("enabled"):
            raise BotError("bot 已停用，不能生成绑定码")
        ttl = max(5, min(MAX_BIND_CODE_TTL_SECONDS, int(ttl_seconds or BIND_CODE_TTL_SECONDS)))
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM bot_bind_codes WHERE bot_id=? AND used_at=0", (bot_id,))
            while True:
                code = f"{secrets.randbelow(1_000_000):06d}"
                exists = db.execute("SELECT 1 FROM bot_bind_codes WHERE code=?", (code,)).fetchone()
                if not exists:
                    break
            now = _now()
            db.execute(
                "INSERT INTO bot_bind_codes(code,bot_id,created_at,expires_at) VALUES(?,?,?,?)",
                (code, bot_id, now, now + ttl),
            )
        return {
            "bot_id": bot_id,
            "code": code,
            "command": f"/bind {code}",
            "expires_at": now + ttl,
            "ttl_seconds": ttl,
        }

    def bind(self, bot_id: str, code: str, *, provider_user_id: str, chat_id: str = "") -> dict[str, Any]:
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        if not bot.get("enabled"):
            raise BotError("bot 已停用，不能绑定")
        user = _text(provider_user_id).strip()
        if not user:
            raise BotError("provider_user_id 不能为空")
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_bind_codes WHERE bot_id=? AND code=?", (bot_id, _text(code).strip()),
            ).fetchone()
            if row is None:
                raise BotError("绑定码不存在")
            if float(row["used_at"] or 0):
                raise BotError("绑定码已被使用")
            if float(row["expires_at"]) <= _now():
                raise BotError("绑定码已过期，请在 30 秒内重新生成")
            db.execute(
                "UPDATE bot_bind_codes SET used_at=?,used_by=? WHERE code=?",
                (_now(), user, row["code"]),
            )
            state = _state_row(self._state_with_db(db, bot_id), bot_id)
            if state.get("provider_user_id") and state["provider_user_id"] != user:
                raise BotError("该 bot 已绑定其他用户；请先在原私聊解除绑定")
            task_ids = list(state.get("task_ids") or [])
            db.execute(
                "INSERT INTO bot_states(bot_id,provider_user_id,chat_id,task_ids,bound_at,updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(bot_id) DO UPDATE SET "
                "provider_user_id=excluded.provider_user_id, chat_id=excluded.chat_id, "
                "bound_at=excluded.bound_at, updated_at=excluded.updated_at",
                (bot_id, user, _text(chat_id), json.dumps(task_ids), _stamp(), _stamp()),
            )
        return self.state(bot_id)

    def state(self, bot_id: str) -> dict[str, Any]:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            return _state_row(self._state_with_db(db, bot_id), bot_id)

    @staticmethod
    def _state_with_db(db: sqlite3.Connection, bot_id: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM bot_states WHERE bot_id=?", (bot_id,)).fetchone()

    # -- task mapping -------------------------------------------------------

    def set_active_task(
        self, bot_id: str, task_id: str, *, provider_user_id: str = "", workspace: str = "",
    ) -> dict[str, Any]:
        if self.get_bot(bot_id) is None:
            raise BotNotFoundError(bot_id)
        task = _text(task_id).strip()
        if not task or len(task) > 200 or any(ord(char) < 32 for char in task):
            raise BotError("task_id 无效")
        if workspace:
            self.check_workspace(bot_id, workspace)
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = self._state_with_db(db, bot_id)
            state = _state_row(row, bot_id)
            if provider_user_id and state.get("provider_user_id") and provider_user_id != state["provider_user_id"]:
                raise BotError("该 bot 已绑定其他用户")
            task_ids = list(dict.fromkeys([*state.get("task_ids", []), task]))
            group_tasks = dict(state.get("group_task_workspaces") or {})
            if workspace:
                group_tasks[task] = workspace
            db.execute(
                "INSERT INTO bot_states(bot_id,provider_user_id,chat_id,active_task_id,task_ids,"
                "group_task_workspaces,model,permission_mode,bound_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(bot_id) DO UPDATE SET "
                "active_task_id=excluded.active_task_id, task_ids=excluded.task_ids, "
                "group_task_workspaces=excluded.group_task_workspaces, updated_at=excluded.updated_at",
                (
                    bot_id, state.get("provider_user_id") or _text(provider_user_id),
                    state.get("chat_id", ""), task, json.dumps(task_ids, ensure_ascii=False),
                    json.dumps(group_tasks, ensure_ascii=False), state.get("model", ""),
                    state.get("permission_mode", ""), state.get("bound_at") or _stamp(), _stamp(),
                ),
            )
        return self.state(bot_id)

    def clear_active_task(self, bot_id: str) -> dict[str, Any]:
        if self.get_bot(bot_id) is None:
            raise BotNotFoundError(bot_id)
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute("UPDATE bot_states SET active_task_id='', updated_at=? WHERE bot_id=?", (_stamp(), bot_id))
        return self.state(bot_id)

    # -- group sessions (bot group result / task mapping) -------------------

    def bind_group(
        self, bot_id: str, chat_id: str, *, thread_id: str = "", task_id: str = "",
        workspace: str = "", authorization_id: str = "",
    ) -> dict[str, Any]:
        """Bind one group/topic chat to a task and workspace for this bot."""
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        if not bot.get("enabled"):
            raise BotError("bot 已停用，不能绑定群")
        chat = _text(chat_id).strip()
        if not chat or len(chat) > 200 or any(ord(char) < 32 for char in chat):
            raise BotError("chat_id 无效")
        workspace_value = _text(workspace).strip()
        if workspace_value:
            self.check_workspace(bot_id, workspace_value)
        now = _stamp()
        with self._lock, sqlite3.connect(self.path) as db:
            db.execute(
                "INSERT INTO bot_group_sessions(bot_id,chat_id,thread_id,task_id,workspace,"
                "authorization_id,active,created_at,updated_at) VALUES(?,?,?,?,?,?,1,?,?) "
                "ON CONFLICT(bot_id,chat_id,thread_id) DO UPDATE SET "
                "task_id=excluded.task_id, workspace=excluded.workspace, "
                "authorization_id=excluded.authorization_id, active=1, updated_at=excluded.updated_at",
                (
                    bot_id, chat, _text(thread_id).strip(), _text(task_id).strip(),
                    workspace_value, _text(authorization_id).strip(), now, now,
                ),
            )
        return self.group_session(bot_id, chat, thread_id=thread_id)  # type: ignore[return-value]

    def group_session(self, bot_id: str, chat_id: str, *, thread_id: str = "") -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_group_sessions WHERE bot_id=? AND chat_id=? AND thread_id=?",
                (bot_id, _text(chat_id).strip(), _text(thread_id).strip()),
            ).fetchone()
        if row is None:
            return None
        value = dict(row)
        value["active"] = bool(value.get("active"))
        return value

    def group_sessions(self, bot_id: str, *, active_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM bot_group_sessions WHERE bot_id=?"
        if active_only:
            query += " AND active=1"
        query += " ORDER BY created_at"
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, (bot_id,)).fetchall()
        result = []
        for row in rows:
            value = dict(row)
            value["active"] = bool(value.get("active"))
            result.append(value)
        return result

    def unbind_group(self, bot_id: str, chat_id: str, *, thread_id: str = "") -> bool:
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "DELETE FROM bot_group_sessions WHERE bot_id=? AND chat_id=? AND thread_id=?",
                (bot_id, _text(chat_id).strip(), _text(thread_id).strip()),
            )
            return cursor.rowcount > 0

    def resolve_group_task(self, bot_id: str, chat_id: str, *, thread_id: str = "") -> dict[str, Any] | None:
        session = self.group_session(bot_id, chat_id, thread_id=thread_id)
        if session is None and thread_id:
            # A root-level binding also serves its topic replies.
            session = self.group_session(bot_id, chat_id, thread_id="")
        return session

    # -- pending permission / elicitation state machine ---------------------

    def create_pending(
        self, bot_id: str, *, kind: str = "permission", payload: dict[str, Any] | None = None,
        request_id: str = "", ttl_seconds: float = 300.0, provider_user_id: str = "",
    ) -> dict[str, Any]:
        """Record one pending permission/elicitation card for a bot."""
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        if kind not in PENDING_KINDS:
            raise BotError("kind 必须是 permission|elicitation")
        request = _text(request_id).strip() or f"req-{uuid.uuid4().hex[:12]}"
        if not _ID_PATTERN.fullmatch(request):
            raise BotError("request_id 无效")
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            existing = db.execute(
                "SELECT * FROM bot_pending_requests WHERE bot_id=? AND request_id=?",
                (bot_id, request),
            ).fetchone()
            if existing is not None:
                return self.pending_request(bot_id, request)  # type: ignore[return-value]
            db.execute(
                "INSERT INTO bot_pending_requests(bot_id,request_id,kind,payload,status,"
                "created_at,expires_at) VALUES(?,?,?,?,?,?,?)",
                (
                    bot_id, request, kind, json.dumps(payload or {}, ensure_ascii=False),
                    "pending", now, now + max(5.0, float(ttl_seconds or 300.0)),
                ),
            )
        _ = provider_user_id
        return self.pending_request(bot_id, request)  # type: ignore[return-value]

    def pending_request(self, bot_id: str, request_id: str) -> dict[str, Any] | None:
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM bot_pending_requests WHERE bot_id=? AND request_id=?",
                (bot_id, request_id),
            ).fetchone()
        return self._pending_row(row)

    @staticmethod
    def _pending_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        value = dict(row)
        for key, fallback in (("payload", {}), ("response", {})):
            try:
                value[key] = dict(json.loads(value.get(key) or "{}"))
            except (TypeError, ValueError):
                value[key] = fallback
        value["expired"] = value["status"] == "expired" or (
            value["status"] == "pending" and float(value.get("expires_at") or 0) <= _now()
        )
        return value

    def list_pending(self, bot_id: str, *, include_resolved: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM bot_pending_requests WHERE bot_id=?"
        if not include_resolved:
            query += " AND status='pending'"
        query += " ORDER BY created_at"
        with self._lock, sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(query, (bot_id,)).fetchall()
        result = []
        for row in rows:
            value = self._pending_row(row)
            if value is not None:
                result.append(value)
        return result

    def resolve_pending(
        self, bot_id: str, request_id: str, *, decision: str = "approved",
        resolved_by: str = "", response: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve one pending card; a duplicate decision is idempotent."""
        if decision not in {"approved", "denied"}:
            raise BotError("decision 必须是 approved|denied")
        current = self.pending_request(bot_id, request_id)
        if current is None:
            raise BotNotFoundError(request_id)
        if current["status"] in {"approved", "denied"}:
            if current["status"] == decision:
                return current
            raise BotError(f"请求已处理为 {current['status']}")
        if current["expired"]:
            with self._lock, sqlite3.connect(self.path) as db:
                db.execute(
                    "UPDATE bot_pending_requests SET status='expired',resolved_at=? "
                    "WHERE bot_id=? AND request_id=? AND status='pending'",
                    (_now(), bot_id, request_id),
                )
            raise BotError("请求已过期")
        with self._lock, sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE bot_pending_requests SET status=?,decision=?,response=?,resolved_at=?,"
                "resolved_by=? WHERE bot_id=? AND request_id=? AND status='pending'",
                (
                    decision, decision, json.dumps(response or {}, ensure_ascii=False),
                    _now(), _text(resolved_by), bot_id, request_id,
                ),
            )
            if cursor.rowcount != 1:
                # Lost a race with another resolver: return their decision.
                fresh = self.pending_request(bot_id, request_id)
                if fresh is None:
                    raise BotNotFoundError(request_id)
                return fresh
        return self.pending_request(bot_id, request_id)  # type: ignore[return-value]

    def expire_pending(self, bot_id: str = "") -> int:
        """Mark elapsed pending cards expired; returns the number changed."""
        now = _now()
        with self._lock, sqlite3.connect(self.path) as db:
            if bot_id:
                cursor = db.execute(
                    "UPDATE bot_pending_requests SET status='expired',resolved_at=? "
                    "WHERE bot_id=? AND status='pending' AND expires_at<=?",
                    (now, bot_id, now),
                )
            else:
                cursor = db.execute(
                    "UPDATE bot_pending_requests SET status='expired',resolved_at=? "
                    "WHERE status='pending' AND expires_at<=?",
                    (now, now),
                )
            return int(cursor.rowcount)

    # -- inbound routing -----------------------------------------------------

    def resolve_inbound(
        self, provider: str, *, account: str = "", chat_id: str = "",
    ) -> dict[str, Any]:
        """Resolve inbound provider/account traffic to exactly one enabled bot.

        Two enabled bots on the same provider need distinct accounts; an
        ambiguous match returns ``bot: None`` instead of guessing which bot
        receives the message.
        """
        wanted = _text(provider).strip().lower()
        candidates = [
            bot for bot in self.list_bots()
            if str(bot.get("provider")) == wanted and bool(bot.get("enabled"))
        ]
        account_value = _text(account).strip()
        if account_value:
            candidates = [
                bot for bot in candidates
                if not str(bot.get("account") or "").strip()
                or str(bot.get("account")).strip() == account_value
            ]
        if not candidates:
            return {"bot": None, "reason": "not_found", "provider": wanted, "chat_id": chat_id}
        if len(candidates) > 1:
            exact = [
                bot for bot in candidates
                if str(bot.get("account") or "").strip() == account_value and account_value
            ]
            if len(exact) == 1:
                candidates = exact
            else:
                return {
                    "bot": None, "reason": "ambiguous", "provider": wanted,
                    "candidates": [str(bot["id"]) for bot in candidates], "chat_id": chat_id,
                }
        bot = candidates[0]
        return {"bot": bot, "state": self.state(str(bot["id"])), "reason": "", "chat_id": chat_id}

    def route_inbound(
        self, bot_id: str, text: str, *, provider_user_id: str = "", chat_id: str = "",
        thread_id: str = "", is_group: bool = False,
    ) -> dict[str, Any]:
        """Bot-scoped inbound routing: command handling + task/workspace mapping.

        Returns ``dispatch: True`` with the mapped task/workspace for a normal
        agent message.  Commands return ``handled: True`` and their reply; an
        unbound private chat or unbound group fails closed with ``denied``.
        """
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        if not bot.get("enabled"):
            return {"dispatch": False, "handled": False, "denied": True,
                    "reason": "bot-disabled", "bot_id": bot_id}
        raw = _text(text).strip()
        if raw.startswith("/"):
            command = self.handle_command(
                bot_id, raw, provider_user_id=provider_user_id, chat_id=chat_id,
            )
            return {**command, "bot_id": bot_id, "dispatch": False}
        state = self.state(bot_id)
        if is_group:
            session = self.resolve_group_task(bot_id, chat_id, thread_id=thread_id)
            if session is None or not session.get("active"):
                return {"dispatch": False, "handled": False, "denied": True,
                        "reason": "group-not-bound", "bot_id": bot_id}
            return {
                "dispatch": True, "handled": False, "denied": False, "bot_id": bot_id,
                "chat_id": chat_id, "thread_id": thread_id, "is_group": True,
                "task_id": session.get("task_id") or state.get("active_task_id") or "",
                "workspace": session.get("workspace") or "",
                "authorization_id": session.get("authorization_id") or "",
                "state": state,
            }
        bound_user = str(state.get("provider_user_id") or "")
        if not bound_user:
            return {"dispatch": False, "handled": False, "denied": True,
                    "reason": "not-bound", "bot_id": bot_id}
        if provider_user_id and provider_user_id != bound_user:
            return {"dispatch": False, "handled": False, "denied": True,
                    "reason": "other-user", "bot_id": bot_id}
        task_id = str(state.get("active_task_id") or "")
        workspace = str((state.get("group_task_workspaces") or {}).get(task_id) or "")
        return {
            "dispatch": True, "handled": False, "denied": False, "bot_id": bot_id,
            "chat_id": chat_id or str(state.get("chat_id") or ""),
            "thread_id": thread_id, "is_group": False, "task_id": task_id,
            "workspace": workspace, "state": state,
        }

    # -- workspace scope ----------------------------------------------------

    @staticmethod
    def _path_allowed(workspace: str, paths: list[str]) -> bool:
        candidate = os.path.normcase(os.path.abspath(workspace))
        for root in paths:
            normalized = os.path.normcase(os.path.abspath(root))
            if candidate == normalized or candidate.startswith(normalized + os.sep):
                return True
        return False

    def check_workspace(self, bot_id: str, workspace: str) -> bool:
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        scope = bot.get("allowed_workspaces") or {"mode": "all", "paths": []}
        if scope.get("mode") == "all":
            return True
        path = _text(workspace).strip()
        if not path or not self._path_allowed(path, list(scope.get("paths") or [])):
            raise BotError("该工作区不在 bot 的 allowedWorkspaces 范围内")
        return True

    # -- command surface ----------------------------------------------------

    def handle_command(
        self, bot_id: str, text: str, *, provider_user_id: str = "", chat_id: str = "",
    ) -> dict[str, Any]:
        """Handle one bot command.  Non-commands return ``handled: False``."""
        bot = self.get_bot(bot_id)
        if bot is None:
            raise BotNotFoundError(bot_id)
        raw = _text(text).strip()
        if not raw.startswith("/"):
            return {"ok": True, "handled": False, "reply": ""}
        parts = raw.split()
        command = parts[0].lower()
        allowed = {item.lower() for item in bot.get("allowed_commands") or []}
        if command not in allowed and command != "/bind":
            return {"ok": False, "handled": True, "code": "command_disabled",
                    "reply": f"命令 {command} 未启用（当前允许：{', '.join(sorted(allowed)) or '无'}）"}
        if command == "/bind":
            if len(parts) != 2:
                return {"ok": False, "handled": True, "code": "invalid_arguments",
                        "reply": "用法：/bind <6 位绑定码>"}
            try:
                state = self.bind(bot_id, parts[1], provider_user_id=provider_user_id, chat_id=chat_id)
            except BotError as exc:
                return {"ok": False, "handled": True, "code": "bind_failed", "reply": str(exc)}
            return {"ok": True, "handled": True, "reply": "绑定成功。发送 /status 查看当前任务。", "state": state}
        state = self.state(bot_id)
        if command == "/status":
            return {
                "ok": True, "handled": True,
                "reply": (
                    f"Bot {bot['name']}（{bot['provider']}）· "
                    f"{'启用' if bot['enabled'] else '停用'} · reply={bot['reply_mode']} · "
                    f"granularity={bot.get('reply_granularity') or 'assistantChanges'} · "
                    f"task={state.get('active_task_id') or '未绑定'}"
                ),
                "bot": bot, "state": state,
            }
        if command == "/new":
            state = self.clear_active_task(bot_id)
            return {"ok": True, "handled": True, "reply": "已开始新任务；下一条消息会创建新的会话。", "state": state}
        if command == "/workspace":
            if len(parts) == 1:
                current = (state.get("group_task_workspaces") or {}).get(state.get("active_task_id") or "", "")
                return {"ok": True, "handled": True, "reply": f"当前工作区：{current or '默认'}"}
            workspace = " ".join(parts[1:]).strip()
            try:
                self.check_workspace(bot_id, workspace)
            except BotError as exc:
                return {"ok": False, "handled": True, "code": "workspace_not_allowed", "reply": str(exc)}
            task_id = state.get("active_task_id") or f"bot-task-{uuid.uuid4().hex[:10]}"
            state = self.set_active_task(bot_id, task_id, workspace=workspace)
            return {"ok": True, "handled": True, "reply": f"工作区已切换：{workspace}", "state": state}
        if command in {"/model", "/mode", "/reply"}:
            if len(parts) != 2:
                return {"ok": False, "handled": True, "code": "invalid_arguments",
                        "reply": f"用法：{command} <值>"}
            value = parts[1].strip()
            if command == "/reply":
                if value in REPLY_MODES:
                    self.update_bot(bot_id, {"reply_mode": value})
                    reply = f"/reply 已更新为 {value}"
                elif value in REPLY_GRANULARITIES:
                    try:
                        self.update_bot(bot_id, {"reply_granularity": value})
                    except BotError as exc:
                        return {"ok": False, "handled": True, "code": "invalid_value",
                                "reply": str(exc)}
                    reply = f"/reply 颗粒度已更新为 {value}"
                else:
                    return {"ok": False, "handled": True, "code": "invalid_value",
                            "reply": "用法：/reply final|stream|" + "|".join(REPLY_GRANULARITIES)}
            else:
                column = "model" if command == "/model" else "permission_mode"
                with self._lock, sqlite3.connect(self.path) as db:
                    db.execute(
                        f"INSERT INTO bot_states(bot_id,{column},updated_at) VALUES(?,?,?) "
                        f"ON CONFLICT(bot_id) DO UPDATE SET {column}=excluded.{column}, updated_at=excluded.updated_at",
                        (bot_id, value, _stamp()),
                    )
                reply = f"{command} 已更新为 {value}"
            return {"ok": True, "handled": True, "reply": reply, "state": self.state(bot_id)}
        return {"ok": True, "handled": False, "reply": ""}


__all__ = [
    "BIND_CODE_TTL_SECONDS",
    "BOT_PROVIDERS",
    "BotError",
    "BotNotFoundError",
    "BotStore",
    "DEFAULT_ALLOWED_COMMANDS",
    "PENDING_KINDS",
    "PENDING_STATUSES",
    "REPLY_GRANULARITIES",
    "REPLY_MODES",
    "STREAMING_CARD_PROVIDERS",
    "default_bots_path",
]
