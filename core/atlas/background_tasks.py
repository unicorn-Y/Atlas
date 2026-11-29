"""Idle queue and IMAP trigger primitives used by Atlas background scheduling."""
from __future__ import annotations

from datetime import datetime, time as dt_time
from email import message_from_bytes
from email.header import decode_header, make_header
from email.utils import parseaddr
import imaplib
import json
from pathlib import Path
import re
import sqlite3
from typing import Any

from atlas.workspace_identity import workspace_fields

try:
    from keyring.errors import KeyringError
except (ImportError, OSError, RuntimeError, ValueError, TypeError):  # optional dependency
    KeyringError = OSError


def in_idle_window(now: datetime, start: str = "01:00", end: str = "07:00") -> bool:
    begin = dt_time.fromisoformat(start); finish = dt_time.fromisoformat(end)
    current = now.timetz().replace(tzinfo=None)
    return begin <= current < finish if begin <= finish else current >= begin or current < finish


def idle_ready(*, now: datetime, start: str, end: str, idle_minutes: int,
               seconds_since_input: float | None) -> bool:
    return in_idle_window(now, start, end) or (
        seconds_since_input is not None and seconds_since_input >= idle_minutes * 60
    )


def _decode(value: str | None) -> str:
    if not value:
        return ""
    try: return str(make_header(decode_header(value)))
    except (LookupError, UnicodeError, ValueError): return value


def email_summary(raw: bytes) -> dict[str, str]:
    message = message_from_bytes(raw)
    body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
                payload = part.get_payload(decode=True)
                if payload:
                    body = payload.decode(part.get_content_charset() or "utf-8", errors="replace"); break
    else:
        payload = message.get_payload(decode=True)
        if payload:
            body = payload.decode(message.get_content_charset() or "utf-8", errors="replace")
    sender = _decode(message.get("From"))
    return {"message_id": str(message.get("Message-ID", "")).strip(), "sender": sender,
            "sender_address": parseaddr(sender)[1], "subject": _decode(message.get("Subject")),
            "body_summary": " ".join(body.split())[:2000]}


def match_email_rule(message: dict[str, str], rule: dict[str, Any]) -> bool:
    sender = str(rule.get("sender", "")).casefold()
    subject = str(rule.get("subject", "")).casefold()
    keyword = str(rule.get("keyword", "")).casefold()
    return (not sender or sender in message["sender_address"].casefold()) and (
        not subject or subject in message["subject"].casefold()) and (
        not keyword or keyword in (message["subject"] + " " + message["body_summary"]).casefold())


#: The idle-task lifecycle. ``paused`` is a live resting state: the row keeps
#: its ``run_id``, workspace and model overlay so resuming continues the same
#: run instead of starting a new one.
IDLE_TASK_STATUSES = frozenset({"queued", "running", "paused", "completed", "failed", "cancelled"})
IDLE_TASK_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled"})
IDLE_TASK_RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})

#: Local input arriving within this window means the user has taken over;
#: idle work must yield (pause) instead of running in the foreground.
IDLE_INPUT_TAKEOVER_SECONDS = 2.0

#: How long a finished run may stay resident while background replies or
#: deferred notifications drain. Bounded so a permanently ``background`` run
#: cannot keep the queue slot forever.
IDLE_RESIDENT_MAX_SECONDS = 300.0

#: Small built-in template catalog so the UI does not need a hard-coded list
#: and the model can offer one-click idle tasks (ZCode idle templates).
IDLE_TASK_TEMPLATES: tuple[dict[str, str], ...] = (
    {"id": "repo-cleanup", "title": "仓库整理", "prompt": "检查当前工作区：汇总未提交改动、找出可删除的临时文件，并给出整理建议（不要直接删除）。"},
    {"id": "test-triage", "title": "测试失败分析", "prompt": "运行项目测试，归纳失败用例的共同原因，按修复优先级列出建议并附上相关文件路径。"},
    {"id": "dependency-audit", "title": "依赖审计", "prompt": "审查依赖清单中的过期或高风险依赖，列出升级顺序和可能的破坏性变更。"},
    {"id": "doc-sync", "title": "文档同步", "prompt": "对照最近的代码改动检查文档是否过期，只修改确实不一致的段落，并列出修改清单。"},
    {"id": "issue-triage", "title": "问题分诊", "prompt": "阅读仓库中的 issue/待办记录，按影响面和紧急度整理一份分诊清单。"},
)


def idle_task_templates() -> list[dict[str, str]]:
    """Return JSON-safe copies of the built-in idle templates."""
    return [dict(row) for row in IDLE_TASK_TEMPLATES]


class IdleTaskNotFoundError(LookupError):
    """No idle task row with the requested id."""


class IdleTaskTransitionError(ValueError):
    """The requested lifecycle transition is not legal for the row's state."""

    def __init__(self, task_id: str, current: str, target: str) -> None:
        self.task_id = task_id
        self.current = current
        self.target = target
        super().__init__(f"idle task {task_id!r} is {current}, cannot become {target}")


def _stamp() -> str:
    """Local-aware ISO timestamp used for every lifecycle column."""
    return datetime.now().astimezone().isoformat()


def idle_task_age_seconds(value: str | None) -> float | None:
    """Seconds elapsed since an ISO timestamp, or ``None`` when unparseable."""
    if not value:
        return None
    try:
        started = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    if started.tzinfo is None:
        started = started.astimezone()
    return max(0.0, (datetime.now().astimezone() - started).total_seconds())


def _public_row(row: sqlite3.Row) -> dict[str, Any]:
    value = dict(row)
    for key in ("run_now", "resident", "resume_pending"):
        if key in value:
            value[key] = bool(value[key])
    return value


class IdleTaskQueue:
    """SQLite-backed idle-task queue with a task-level lifecycle.

    Transitions are compare-and-set on the current status, so the API and the
    server's queue loop cannot both advance the same row (for example the user
    pausing while the loop is deciding the run finished). Every method returns
    the refreshed row so a caller never reports a stale state to the UI.
    """

    _OPTIONAL_COLUMNS = {
        "run_now": "INTEGER NOT NULL DEFAULT 0",
        "execution_model": "TEXT NOT NULL DEFAULT ''",
        "execution_reasoning_effort": "TEXT NOT NULL DEFAULT ''",
        "updated_at": "TEXT NOT NULL DEFAULT ''",
        "run_started_at": "TEXT NOT NULL DEFAULT ''",
        "last_error": "TEXT NOT NULL DEFAULT ''",
        "attempt_count": "INTEGER NOT NULL DEFAULT 0",
        "resident": "INTEGER NOT NULL DEFAULT 0",
        "resume_pending": "INTEGER NOT NULL DEFAULT 0",
        "workspace_key": "TEXT NOT NULL DEFAULT ''",
        "workspace_identity": "TEXT NOT NULL DEFAULT ''",
        # G033: per-task frozen title/model/effort/permission selection.
        "title": "TEXT NOT NULL DEFAULT ''",
        "permission_preset": "TEXT NOT NULL DEFAULT 'ask'",
        # G034: bind the idle task to an existing conversation/task.
        "conversation_id": "TEXT NOT NULL DEFAULT ''",
    }

    def __init__(self, path: Path):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS idle_tasks ("
                "id TEXT PRIMARY KEY, prompt TEXT NOT NULL, "
                "workspace TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL, "
                "workspace_key TEXT NOT NULL DEFAULT '', "
                "workspace_identity TEXT NOT NULL DEFAULT '', "
                "status TEXT NOT NULL DEFAULT 'queued', run_id TEXT NOT NULL DEFAULT '', "
                "run_now INTEGER NOT NULL DEFAULT 0, "
                "execution_model TEXT NOT NULL DEFAULT '', "
                "execution_reasoning_effort TEXT NOT NULL DEFAULT '', "
                "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
                "updated_at TEXT NOT NULL DEFAULT '', "
                "run_started_at TEXT NOT NULL DEFAULT '', "
                "last_error TEXT NOT NULL DEFAULT '', "
                "attempt_count INTEGER NOT NULL DEFAULT 0, "
                "resident INTEGER NOT NULL DEFAULT 0, "
                "resume_pending INTEGER NOT NULL DEFAULT 0)"
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(idle_tasks)")}
            for column, ddl in self._OPTIONAL_COLUMNS.items():
                if column not in columns:
                    # Idempotent migration: an older idle-tasks.db gains the
                    # workspace columns instead of the queue failing to open.
                    db.execute(f"ALTER TABLE idle_tasks ADD COLUMN {column} {ddl}")
            # Migrated rows have no lifecycle timestamp; stamp them so a paused
            # task from an older build can still be inspected and resumed.
            db.execute("UPDATE idle_tasks SET updated_at=? WHERE updated_at=''", (_stamp(),))
            self._backfill_workspace(db)

    @staticmethod
    def _backfill_workspace(db: sqlite3.Connection) -> None:
        """Derive workspace fields for rows written before the columns existed.

        Empty workspaces keep an empty key and get the ``no-workspace``
        identity; a real workspace is hashed exactly like every other record.
        """
        rows = db.execute(
            "SELECT id,workspace FROM idle_tasks "
            "WHERE workspace_key='' OR workspace_identity=''",
        ).fetchall()
        for task_id, workspace in rows:
            fields = workspace_fields(workspace)
            db.execute(
                "UPDATE idle_tasks SET workspace_key=?,workspace_identity=? WHERE id=?",
                (fields["workspace_key"], fields["workspace_identity"], task_id),
            )

    # -- reads -------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            return [_public_row(row) for row in db.execute(
                "SELECT * FROM idle_tasks ORDER BY position,created_at",
            )]

    def get(self, task_id: str) -> dict[str, Any] | None:
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM idle_tasks WHERE id=?", (task_id,)).fetchone()
            return None if row is None else _public_row(row)

    def history(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """Terminal tasks shown in the History tab (newest first)."""
        cap = max(1, min(500, int(limit)))
        placeholders = ",".join("?" for _ in IDLE_TASK_TERMINAL_STATUSES)
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                f"SELECT * FROM idle_tasks WHERE status IN ({placeholders}) "
                "ORDER BY updated_at DESC LIMIT ?",
                (*sorted(IDLE_TASK_TERMINAL_STATUSES), cap),
            ).fetchall()
        return [_public_row(row) for row in rows]

    def active(self) -> list[dict[str, Any]]:
        """Non-terminal tasks in queue order (the main queue card list)."""
        placeholders = ",".join("?" for _ in IDLE_TASK_TERMINAL_STATUSES)
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                f"SELECT * FROM idle_tasks WHERE status NOT IN ({placeholders}) "
                "ORDER BY position,created_at",
                tuple(sorted(IDLE_TASK_TERMINAL_STATUSES)),
            ).fetchall()
        return [_public_row(row) for row in rows]

    def delete_history(self, task_id: str) -> bool:
        """Delete one terminal task; active work is never deleted by history."""
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "DELETE FROM idle_tasks WHERE id=? AND status IN ('completed','failed','cancelled')",
                (task_id,),
            )
            return cursor.rowcount > 0

    def clear_history(self) -> int:
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "DELETE FROM idle_tasks WHERE status IN ('completed','failed','cancelled')",
            )
            return int(cursor.rowcount)

    # -- writes ------------------------------------------------------------

    def add(self, task_id: str, prompt: str, workspace: str = "", *,
            execution_model: str = "", execution_reasoning_effort: str = "",
            title: str = "", permission_preset: str = "ask",
            conversation_id: str = "") -> dict[str, Any]:
        task_id = str(task_id or "").strip()
        prompt = str(prompt or "")
        if not task_id or not prompt.strip():
            raise ValueError("task id and prompt are required")
        if len(task_id) > 128 or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id):
            raise ValueError("task id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
        if len(prompt) > 20000 or "\x00" in prompt:
            raise ValueError("prompt must be at most 20000 characters")
        workspace = str(workspace or "").strip()
        if workspace and not (workspace.startswith("ssh://") or Path(workspace).expanduser().is_absolute()):
            raise ValueError("workspace must be an absolute path")
        effort = str(execution_reasoning_effort or "").strip().lower()
        if effort and effort not in {"minimal", "low", "medium", "high"}:
            raise ValueError("execution_reasoning_effort must be minimal, low, medium, or high")
        model = str(execution_model or "").strip()
        if len(model) > 200:
            raise ValueError("execution_model must be at most 200 characters")
        task_title = str(title or "").strip()
        if len(task_title) > 200 or "\x00" in task_title:
            raise ValueError("title must be at most 200 characters")
        preset = str(permission_preset or "ask").strip()
        if preset not in {"observe", "ask", "trusted", "free"}:
            raise ValueError("permission_preset must be observe, ask, trusted, or free")
        bound_conversation = str(conversation_id or "").strip()
        if len(bound_conversation) > 200 or any(ord(char) < 32 for char in bound_conversation):
            raise ValueError("conversation_id 无效")
        with sqlite3.connect(self.path) as db:
            pos = db.execute("SELECT COALESCE(MAX(position),0)+1 FROM idle_tasks").fetchone()[0]
            fields = workspace_fields(workspace)
            try:
                db.execute(
                    "INSERT INTO idle_tasks(id,prompt,title,workspace,workspace_key,workspace_identity,"
                    "position,updated_at,execution_model,execution_reasoning_effort,permission_preset,"
                    "conversation_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        task_id, prompt, task_title, workspace, fields["workspace_key"],
                        fields["workspace_identity"], pos, _stamp(), model, effort,
                        preset, bound_conversation,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError("an idle task with this id already exists") from exc
        return next(row for row in self.list() if row["id"] == task_id)

    def bind_conversation(self, task_id: str, conversation_id: str) -> dict[str, Any]:
        """Attach the actual conversation id once a task starts (G034)."""
        value = str(conversation_id or "").strip()
        if not value:
            raise ValueError("conversation_id is required")
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE idle_tasks SET conversation_id=?, updated_at=? WHERE id=?",
                (value, _stamp(), task_id),
            )
            if cursor.rowcount != 1:
                raise IdleTaskNotFoundError(task_id)
        return next(row for row in self.list() if row["id"] == task_id)

    def reorder(self, task_ids: list[str]) -> None:
        rows = {row["id"]: row for row in self.list()}
        if len(task_ids) != len(rows) or set(task_ids) != set(rows): raise ValueError("order must include each queued task exactly once")
        with sqlite3.connect(self.path) as db:
            db.executemany("UPDATE idle_tasks SET position=? WHERE id=?", [(i, task_id) for i, task_id in enumerate(task_ids)])

    def remove(self, task_id: str) -> None:
        with sqlite3.connect(self.path) as db: db.execute("DELETE FROM idle_tasks WHERE id=?", (task_id,))

    def _transition(self, task_id: str, *, allowed: frozenset[str] | set[str],
                    status: str, run_id: str | None = None,
                    updates: dict[str, Any] | None = None) -> dict[str, Any]:
        if status not in IDLE_TASK_STATUSES:
            raise ValueError("invalid idle task status")
        now = _stamp()
        fields: dict[str, Any] = {"status": status, "updated_at": now}
        if run_id is not None:
            fields["run_id"] = run_id
        fields.update(updates or {})
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM idle_tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise IdleTaskNotFoundError(task_id)
            current = str(row["status"])
            if current not in allowed:
                raise IdleTaskTransitionError(task_id, current, status)
            # Every lifecycle transition re-derives the workspace scope from the
            # row's own workspace, so a migrated or externally edited row heals
            # on resume/retry instead of staying unscoped forever.
            derived = workspace_fields(row["workspace"])
            fields.setdefault("workspace_key", derived["workspace_key"])
            fields.setdefault("workspace_identity", derived["workspace_identity"])
            assignments = ", ".join(f"{column}=?" for column in fields)
            cursor = db.execute(
                f"UPDATE idle_tasks SET {assignments} WHERE id=? AND status=?",
                (*fields.values(), task_id, current),
            )
            if cursor.rowcount != 1:
                raise IdleTaskTransitionError(task_id, current, status)
            return _public_row(db.execute("SELECT * FROM idle_tasks WHERE id=?", (task_id,)).fetchone())

    def claim_next(self) -> dict[str, Any] | None:
        """Claim the next queued task, atomically moving it to ``running``."""
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM idle_tasks WHERE status='queued' ORDER BY run_now DESC,position,created_at LIMIT 1").fetchone()
            if row is None:
                return None
            now = _stamp()
            cursor = db.execute(
                "UPDATE idle_tasks SET status='running',run_now=0,resident=0,"
                "resume_pending=0,attempt_count=attempt_count+1,run_started_at=?,updated_at=? "
                "WHERE id=? AND status='queued'",
                (now, now, row["id"]),
            )
            if cursor.rowcount != 1:
                return None
            return _public_row(db.execute("SELECT * FROM idle_tasks WHERE id=?", (row["id"],)).fetchone())

    def attach_run(self, task_id: str, run_id: str) -> dict[str, Any]:
        """Bind the run id the server loop just created to a running task."""
        return self._transition(
            task_id, allowed=frozenset({"running"}), status="running",
            run_id=str(run_id), updates={"run_started_at": _stamp()},
        )

    def mark_running(self, task_id: str, run_id: str | None = None, *,
                     resume_pending: bool = False, reset_timer: bool = True) -> dict[str, Any]:
        """Resume a paused task, keeping its original run binding."""
        updates: dict[str, Any] = {
            "resident": 0,
            "resume_pending": 1 if resume_pending else 0,
        }
        if reset_timer:
            updates["run_started_at"] = _stamp()
        return self._transition(
            task_id, allowed=frozenset({"paused", "running"}), status="running",
            run_id=None if run_id is None else str(run_id), updates=updates,
        )

    def mark_paused(self, task_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Pause a running task; the run binding is retained unless replaced."""
        return self._transition(
            task_id, allowed=frozenset({"running"}), status="paused",
            run_id=None if run_id is None else str(run_id),
            updates={"resident": 0, "resume_pending": 0},
        )

    def finish(self, task_id: str, status: str, error: str = "") -> dict[str, Any]:
        """Finish a running task as completed, failed or cancelled."""
        if status not in IDLE_TASK_TERMINAL_STATUSES:
            raise ValueError("finish status must be completed, failed, or cancelled")
        return self._transition(
            task_id, allowed=frozenset({"running"}), status=status,
            updates={
                "resident": 0,
                "resume_pending": 0,
                "last_error": str(error or "")[:2000],
            },
        )

    def mark_failed(self, task_id: str, error: str = "", run_id: str | None = None) -> dict[str, Any]:
        """Record a failure while keeping the task's queue position."""
        return self._transition(
            task_id, allowed=frozenset({"running"}), status="failed",
            run_id=run_id, updates={
                "resident": 0,
                "resume_pending": 0,
                "last_error": str(error or "")[:2000],
            },
        )

    def mark_resident(self, task_id: str, resident: bool) -> dict[str, Any]:
        """Keep a finished run in its queue slot while follow-ups drain."""
        return self._transition(
            task_id, allowed=frozenset({"running"}), status="running",
            updates={"resident": 1 if resident else 0},
        )

    def mark_resume_pending(self, task_id: str, pending: bool) -> dict[str, Any]:
        return self._transition(
            task_id, allowed=frozenset({"running"}), status="running",
            updates={"resume_pending": 1 if pending else 0},
        )

    def retry(self, task_id: str) -> dict[str, Any]:
        """Re-queue a failed/cancelled task at its existing position."""
        return self._transition(
            task_id, allowed=IDLE_TASK_RETRYABLE_STATUSES, status="queued",
            run_id="", updates={
                "resident": 0,
                "resume_pending": 0,
                "run_now": 0,
                "run_started_at": "",
                "last_error": "",
            },
        )

    def request_run_now(self, task_id: str) -> bool:
        with sqlite3.connect(self.path) as db:
            cursor = db.execute("UPDATE idle_tasks SET run_now=1 WHERE id=? AND status='queued'", (task_id,))
            return cursor.rowcount > 0

    def set_status(self, task_id: str, status: str, run_id: str = "") -> None:
        """Force-set a status (compatibility shim for older callers)."""
        if status not in IDLE_TASK_STATUSES: raise ValueError("invalid idle task status")
        updates = {"resident": 0, "resume_pending": 0} if status in IDLE_TASK_TERMINAL_STATUSES else {}
        self._transition(
            task_id, allowed=IDLE_TASK_STATUSES, status=status,
            run_id=str(run_id), updates=updates,
        )


def resident_pending(run: Any, *, deferred_notifications: int = 0) -> bool:
    """Whether a finished run still has work the user should not miss.

    Approximates the ZCode resident-execution condition from what the runtime
    exposes: an explicitly backgrounded run, queued steering/approval input,
    or notifications the notification bus deferred because the user was busy.
    """
    if deferred_notifications > 0:
        return True
    if run is None:
        return False
    if bool(getattr(run, "background", False)):
        return True
    if str(getattr(run, "waiting_for", "") or "") in {"input", "approval", "plan", "trust"}:
        return True
    steer_queue = getattr(run, "steer_queue", None)
    qsize = getattr(steer_queue, "qsize", None)
    if callable(qsize):
        try:
            return qsize() > 0
        except (RuntimeError, ValueError, AttributeError, NotImplementedError):
            return False
    return False


def run_last_error(run: Any) -> str:
    """The failure detail a run's terminal ``run.failed`` event carried."""
    events = getattr(run, "events", None) or []
    for event in reversed(list(events)):
        if not isinstance(event, dict) or event.get("event") != "run.failed":
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        for key in ("detail", "message", "summary", "category"):
            value = data.get(key)
            if value:
                return str(value)[:2000]
    return ""


def idle_task_outcome(task: dict[str, Any], run: Any, *,
                      seconds_since_input: float | None = None,
                      deferred_notifications: int = 0,
                      resident_seconds: float | None = None) -> dict[str, Any]:
    """Classify one ``running`` idle task against its live run.

    Returns ``{"action": ...}`` where the action is one of:

    * ``fail`` — the run is gone; finish the task as failed (position kept).
    * ``pause`` — the run is paused; mirror it on the task.
    * ``finish`` — the run reached a terminal status; ``status``/``error`` say
      what to record.
    * ``resident`` — the run completed but follow-ups/notifications remain, so
      the task keeps its slot and the machine should stay awake.
    * ``takeover`` — real local input arrived; pause the run so the user owns
      the foreground.
    * ``wait`` — the run is still working normally.
    """
    if run is None:
        return {"action": "fail", "status": "failed",
                "error": "运行未注册或已从运行时内存中消失", "resident": False}
    run_status = str(getattr(run, "status", "") or "")
    if run_status == "paused":
        return {"action": "pause", "status": "paused", "resident": False}
    if run_status in IDLE_TASK_TERMINAL_STATUSES:
        if run_status == "completed" and resident_pending(
            run, deferred_notifications=deferred_notifications,
        ):
            taken_over = (
                bool(task.get("resident"))
                and seconds_since_input is not None
                and seconds_since_input < IDLE_INPUT_TAKEOVER_SECONDS
            )
            expired = resident_seconds is not None and resident_seconds >= IDLE_RESIDENT_MAX_SECONDS
            if not taken_over and not expired:
                return {"action": "resident", "status": "running", "resident": True}
        return {
            "action": "finish",
            "status": run_status,
            "error": run_last_error(run) if run_status == "failed" else "",
            "resident": False,
        }
    if (run_status == "running" and seconds_since_input is not None
            and seconds_since_input < IDLE_INPUT_TAKEOVER_SECONDS):
        return {"action": "takeover", "status": "running", "resident": False}
    return {"action": "wait", "status": "running", "resident": False}


def seconds_since_input() -> float | None:
    """Windows keyboard/mouse idle duration; unknown on unsupported platforms."""
    if __import__("os").name != "nt": return None
    import ctypes
    from ctypes import wintypes

    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
    info = LASTINPUTINFO(); info.cbSize = ctypes.sizeof(info)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)): return None
    tick = ctypes.windll.kernel32.GetTickCount64()
    return max(0.0, (int(tick) - int(info.dwTime)) / 1000.0)


class EmailDeduplicator:
    def __init__(self, path: Path):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS seen_email_ids (message_id TEXT PRIMARY KEY, seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")

    def first_seen(self, message_id: str) -> bool:
        if not message_id: return False
        with sqlite3.connect(self.path) as db:
            cursor = db.execute("INSERT OR IGNORE INTO seen_email_ids(message_id) VALUES(?)", (message_id,))
            return cursor.rowcount == 1


def fetch_matching_imap(server: str, username: str, password: str, rules: list[dict[str, Any]],
                        dedupe: EmailDeduplicator) -> list[dict[str, str]]:
    """Fetch unseen mail; credentials stay in the function call and are never logged."""
    mailbox = imaplib.IMAP4_SSL(server, timeout=20)
    try:
        mailbox.login(username, password)
        mailbox.select("INBOX", readonly=True)
        status, data = mailbox.search(None, "UNSEEN")
        if status != "OK": return []
        results = []
        for number in data[0].split():
            status, fetched = mailbox.fetch(number, "(RFC822)")
            if status != "OK": continue
            raw = next((item[1] for item in fetched if isinstance(item, tuple)), None)
            if not raw: continue
            message = email_summary(raw)
            if not dedupe.first_seen(message["message_id"]): continue
            matching = [rule for rule in rules if match_email_rule(message, rule)]
            for rule in matching: results.append({**message, "task_prompt": str(rule.get("template", "{subject}\n{sender}\n{body_summary}")).format(**message)})
        return results
    finally:
        try: mailbox.logout()
        except (OSError, imaplib.IMAP4.error): pass


def mail_trigger_config() -> dict[str, Any]:
    from atlas.config import DATA_ROOT
    path = DATA_ROOT / "data" / "mail-trigger.json"
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError): return {}


def save_mail_trigger_config(value: dict[str, Any], password: str | None = None) -> dict[str, Any]:
    from atlas.config import DATA_ROOT
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError("OS keyring support is unavailable") from exc
    path = DATA_ROOT / "data" / "mail-trigger.json"
    previous = mail_trigger_config()
    safe = {"enabled": bool(value.get("enabled")), "server": str(value.get("server", "")).strip(),
            "username": str(value.get("username", "")).strip(), "interval_seconds": int(value.get("interval_seconds", 300)),
            "rules": value.get("rules", [])}
    if not 30 <= safe["interval_seconds"] <= 86400 or not isinstance(safe["rules"], list):
        raise ValueError("interval_seconds must be 30..86400 and rules must be a list")
    if password:
        keyring.set_password("Atlas IMAP trigger", safe["username"], password)
    elif previous.get("username") and previous.get("username") != safe["username"]:
        try: keyring.delete_password("Atlas IMAP trigger", str(previous["username"]))
        except (KeyringError, OSError, RuntimeError, ValueError, TypeError, AttributeError): pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(safe, ensure_ascii=False), encoding="utf-8")
    return safe


def get_mail_password(username: str) -> str | None:
    try:
        import keyring
        return keyring.get_password("Atlas IMAP trigger", username)
    except (ImportError, KeyringError, OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return None
