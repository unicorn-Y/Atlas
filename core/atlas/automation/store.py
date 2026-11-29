"""Automation 产品状态存储 — ``data/automations.toml``（W4，字段冻结于 integration-map §4）.

单文件 TOML，``[automations.<id>]`` 一节一条记录；沿用 ``atlas.task_artifacts``
的 TomlRecordStore 模式（人可读、手编友好、全量重写、mtime 无关）。

记录结构（§4 冻结字段；``state`` 是运行投影，不进产品编辑面）::

    id, name, enabled, owner_agent_id, created_at, updated_at,
    workspace_key, workspace_identity,
    target_task_id, location_kind, schedule_edited_by_user, max_runs, end_at
    trigger  = { kind = cron|interval|date|event|webhook,
                 cron_expr, tz, every_seconds, at, event_path, event_glob, event_debounce }
    payload  = { kind = agent_turn|heartbeat|script,
                 message, agent_id, model, skills, script, timeout_seconds, wake_mode }
    delivery = { mode = none|channel, channel, target,
                 bot_id, provider, thread_id, root_message_id }
    policy   = { missed_run = catchup|skip, max_catchup, delete_after_run,
                 consecutive_error_disable }
    state    = { next_run_at, last_run_at, last_status, last_error,
                 consecutive_errors, paused_reason, run_count }

Optional top-level fields keep ZCode's automation record contract: a session-bound
automation carries ``target_task_id`` (the task/conversation id runs execute in),
``max_runs``/``end_at`` bound the schedule, and ``schedule_edited_by_user`` marks
records the UI edited so a future generator never overwrites them.

校验失败抛 :class:`AutomationValidationError`（router 映射 400）。
"""

from __future__ import annotations

import json
import hashlib
import os
import re
import threading
import tomllib
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.task_artifacts import _toml_value
from atlas.workspace_identity import workspace_fields

_STORE_LOCKS_GUARD = threading.Lock()
_STORE_LOCKS: dict[str, threading.RLock] = {}


@contextmanager
def _exclusive_store_file(path: Path):
    """Serialize read-check-write across processes while the TOML file is replaced."""
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.ReleaseMutex.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        lock_name = "Local\\AtlasAutomationStore-" + hashlib.sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()
        handle = kernel32.CreateMutexW(None, False, lock_name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        status = kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        if status not in (0, 0x80):
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel32.ReleaseMutex(handle)
            kernel32.CloseHandle(handle)
        return

    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

TRIGGER_KINDS = ("cron", "interval", "date", "event", "webhook")
PAYLOAD_KINDS = ("agent_turn", "heartbeat", "script")
DELIVERY_MODES = ("none", "channel", "bot")
MISSED_RUN_POLICIES = ("catchup", "skip")
WAKE_MODES = ("", "now", "next-heartbeat")
REASONING_EFFORTS = ("", "off", "minimal", "low", "medium", "high")
LAST_STATUSES = ("ok", "error", "skipped")
ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,100}")

DEFAULT_EVENT_DEBOUNCE = 2.0
DEFAULT_SCRIPT_TIMEOUT = 60.0
DEFAULT_CONSECUTIVE_ERROR_DISABLE = 10
DEFAULT_MAX_CATCHUP = 5


class AutomationValidationError(ValueError):
    """Raised when an automation record violates the §4 contract."""


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def new_automation_id() -> str:
    return uuid.uuid4().hex[:12]


def _text(value: Any, default: str = "") -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _number(value: Any, default: float) -> float:
    try:
        if value is None or isinstance(value, bool):
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    return bool(value)


def _script_value(value: Any) -> Any:
    """Keep a shell string as-is; preserve an argv list for the exec path."""
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return _text(value)


def normalize_trigger(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    trigger = {
        "kind": _text(raw.get("kind"), "interval"),
        "cron_expr": _text(raw.get("cron_expr")),
        "tz": _text(raw.get("tz")),
        "every_seconds": _number(raw.get("every_seconds"), 3600.0),
        "at": _text(raw.get("at")),
        "event_path": _text(raw.get("event_path")),
        # Pragmatic extension of §4: keeps the legacy file.changed glob filter
        # through migration; "" means "any file under event_path".
        "event_glob": _text(raw.get("event_glob")),
        "event_debounce": _number(raw.get("event_debounce"), DEFAULT_EVENT_DEBOUNCE),
    }
    # PACK-47: optional provider/event filters for inbound webhook triggers.
    # Only persisted when set, so the frozen migrated-record shape (asserted by
    # the W4 migration tests) stays byte-for-byte identical for unfiltered rows.
    provider = _text(raw.get("webhook_provider"))
    if provider:
        trigger["webhook_provider"] = provider
    event = _text(raw.get("webhook_event"))
    if event:
        trigger["webhook_event"] = event
    return trigger


def normalize_payload(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    skills = raw.get("skills")
    if not isinstance(skills, list):
        skills = []
    return {
        "kind": _text(raw.get("kind"), "agent_turn"),
        "message": _text(raw.get("message")),
        "agent_id": _text(raw.get("agent_id")),
        "agent_preset_id": _text(raw.get("agent_preset_id"), "default"),
        "permission_preset": _text(raw.get("permission_preset"), "ask"),
        "model": _text(raw.get("model")),
        "reasoning_effort": _text(raw.get("reasoning_effort")),
        "skills": [str(item) for item in skills],
        "script": _script_value(raw.get("script")),
        "script_argv": _script_value(raw.get("script_argv"))
        if isinstance(raw.get("script_argv"), (list, tuple)) else [],
        "timeout_seconds": _number(raw.get("timeout_seconds"), DEFAULT_SCRIPT_TIMEOUT),
        "wake_mode": _text(raw.get("wake_mode")),
        "conversation_id": _text(raw.get("conversation_id")),
        "execution_mode": _text(raw.get("execution_mode"), "local"),
        "base_directory": _text(raw.get("base_directory")),
        "cleanup_policy": _text(raw.get("cleanup_policy"), "keep"),
        "worktree_path": _text(raw.get("worktree_path")),
        "worktree_branch": _text(raw.get("worktree_branch")),
        "base_branch": _text(raw.get("base_branch")),
        # Remote host address travels with the automation payload; the
        # top-level projection is derived from these two fields.
        "remote_session_id": _text(
            raw.get("remote_session_id") or raw.get("remoteSessionId")
        ),
        "generation": int(_number(raw.get("generation"), 0)),
    }


def normalize_delivery(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    delivery = {
        "mode": _text(raw.get("mode"), "none"),
        "channel": _text(raw.get("channel")),
        "target": _text(raw.get("target")),
    }
    # ZCode bot-origin delivery target: only persisted when a bot is involved,
    # so plain channel deliveries keep their frozen record shape.
    for field in ("bot_id", "provider", "thread_id", "root_message_id"):
        value = _text(raw.get(field))
        if value:
            delivery[field] = value
    return delivery


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "missed_run": _text(raw.get("missed_run"), "skip"),
        "max_catchup": int(_number(raw.get("max_catchup"), DEFAULT_MAX_CATCHUP)),
        "delete_after_run": _bool(raw.get("delete_after_run"), False),
        "consecutive_error_disable": int(
            _number(raw.get("consecutive_error_disable"), DEFAULT_CONSECUTIVE_ERROR_DISABLE)
        ),
    }


def normalize_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "next_run_at": _text(raw.get("next_run_at")),
        "last_run_at": _text(raw.get("last_run_at")),
        "last_status": _text(raw.get("last_status")),
        "last_error": _text(raw.get("last_error")),
        "consecutive_errors": int(_number(raw.get("consecutive_errors"), 0)),
        "paused_reason": _text(raw.get("paused_reason")),
        "run_count": int(_number(raw.get("run_count"), 0)),
    }


def normalize_source_binding(raw: dict[str, Any] | None) -> dict[str, str]:
    """Normalize the bounded provenance fields used by unified reminders."""
    raw = raw if isinstance(raw, dict) else {}
    result: dict[str, str] = {}
    for field in ("request_run_id", "source_message_ref", "intent_id"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            result[field] = value.strip()
    return result


def _workspace_source(payload: dict[str, Any]) -> str:
    """The workspace an automation runs in: local base directory, else worktree.

    ``base_directory`` stays authoritative even after a per-run worktree is
    created, so the automation keeps one stable scope instead of a new key for
    every transient worktree.
    """
    base = _text(payload.get("base_directory")).strip()
    if base:
        return base
    return _text(payload.get("worktree_path")).strip()


def _record_workspace_fields(payload: dict[str, Any]) -> dict[str, str]:
    """Derive the top-level workspace fields from the payload.

    These fields are a projection, never a second source of truth: the payload
    (``base_directory`` / ``worktree_path``) stays authoritative, so clearing
    the workspace clears the scope and a pre-field record is filled on read.
    """
    return workspace_fields(_workspace_source(payload))


def _record_scope_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Derive ``remoteSessionId``/``generation``/``scopeKey`` from the payload.

    An automation is bound to one host generation the same way a task is. A
    payload may carry the pair in either spelling; when the pair is incomplete
    or the workspace is local, the scope stays empty rather than guessing.
    ``normalize_record`` is also used on read, so a malformed hand-edited
    record degrades to an unscoped automation instead of failing the list.
    """

    source = _workspace_source(payload)
    session = payload.get("remoteSessionId") or payload.get("remote_session_id")
    if not source or not session:
        return {"remote_session_id": "", "generation": 0, "scope_key": ""}
    generation = payload.get("generation", 0)
    try:
        from atlas.remote.workspace import WorkspaceScopeError, workspace_scope

        scope = workspace_scope(
            source, remote_session_id=str(session), generation=generation,
        )
        return {
            "remote_session_id": scope.remote_session_id or "",
            "generation": scope.generation,
            "scope_key": scope.scope_key,
            "host_type": scope.host_type,
            "host_id": scope.host_id,
        }
    except (WorkspaceScopeError, ValueError, TypeError):
        return {"remote_session_id": "", "generation": 0, "scope_key": ""}


def normalize_record(raw: dict[str, Any]) -> dict[str, Any]:
    """Fill defaults for every §4 field; returns a normalized copy."""
    raw = raw if isinstance(raw, dict) else {}
    automation_id = _text(raw.get("id")) or new_automation_id()
    payload = normalize_payload(raw.get("payload"))
    record = {
        "id": automation_id,
        "name": _text(raw.get("name"), automation_id),
        "enabled": _bool(raw.get("enabled"), True),
        "owner_agent_id": _text(raw.get("owner_agent_id")),
        "created_at": _text(raw.get("created_at")),
        "updated_at": _text(raw.get("updated_at")),
        # ZCode automation-record parity: session binding + bounded schedule.
        "target_task_id": _text(raw.get("target_task_id")),
        "location_kind": _text(raw.get("location_kind")) or str(payload.get("execution_mode") or "local"),
        "schedule_edited_by_user": _bool(raw.get("schedule_edited_by_user"), False),
        "max_runs": max(0, int(_number(raw.get("max_runs"), 0))),
        "end_at": _text(raw.get("end_at")),
        ** _record_workspace_fields(payload),
        **_record_scope_fields(payload),
        "trigger": normalize_trigger(raw.get("trigger")),
        "payload": payload,
        "delivery": normalize_delivery(raw.get("delivery")),
        "policy": normalize_policy(raw.get("policy")),
        "state": normalize_state(raw.get("state")),
    }
    if isinstance(raw.get("source_binding"), dict):
        record["source_binding"] = normalize_source_binding(raw["source_binding"])
    return record


def validate_record(record: dict[str, Any]) -> None:
    """Validate a normalized record; raises :class:`AutomationValidationError`."""
    automation_id = _text(record.get("id"))
    if not ID_PATTERN.fullmatch(automation_id):
        raise AutomationValidationError(
            "id 只能包含字母、数字、'_' 或 '-'，长度 1-100"
        )
    if not _text(record.get("name")):
        raise AutomationValidationError("name 不能为空")

    trigger = record.get("trigger") or {}
    kind = trigger.get("kind")
    if kind not in TRIGGER_KINDS:
        raise AutomationValidationError(
            f"trigger.kind 必须是 {'|'.join(TRIGGER_KINDS)} 之一，得到 {kind!r}"
        )
    if kind == "cron":
        expr = _text(trigger.get("cron_expr"))
        if not expr:
            raise AutomationValidationError("trigger.cron_expr 不能为空")
        from croniter import croniter

        # DBOS 用同样的口径校验（支持 6 字段秒级表达式）
        if not croniter.is_valid(expr, second_at_beginning=True):
            raise AutomationValidationError(f"trigger.cron_expr 非法: {expr!r}")
    elif kind == "interval":
        if _number(trigger.get("every_seconds"), 0.0) <= 0:
            raise AutomationValidationError("trigger.every_seconds 必须 > 0")
    elif kind == "date":
        at = _text(trigger.get("at"))
        if not at:
            raise AutomationValidationError("trigger.at 不能为空（ISO 8601 时间）")
        try:
            datetime.fromisoformat(at)
        except ValueError as exc:
            raise AutomationValidationError(f"trigger.at 非法 ISO 时间: {at!r}") from exc
    elif kind == "event":
        if not _text(trigger.get("event_path")):
            raise AutomationValidationError("trigger.event_path 不能为空")

    payload = record.get("payload") or {}
    payload_kind = payload.get("kind")
    if payload_kind not in PAYLOAD_KINDS:
        raise AutomationValidationError(
            f"payload.kind 必须是 {'|'.join(PAYLOAD_KINDS)} 之一，得到 {payload_kind!r}"
        )
    model = _text(payload.get("model"))
    if len(model) > 500 or any(ord(char) < 32 for char in model):
        raise AutomationValidationError("payload.model 必须是有效的模型 ID（最多 500 字符）")
    preset_id = _text(payload.get("agent_preset_id"), "default")
    if not ID_PATTERN.fullmatch(preset_id):
        raise AutomationValidationError("payload.agent_preset_id 必须是有效的 preset ID")
    from atlas.approval_policy import PERMISSION_PRESETS

    permission_preset = _text(payload.get("permission_preset"), "ask")
    if permission_preset not in PERMISSION_PRESETS:
        raise AutomationValidationError("payload.permission_preset 必须是已知权限预设")
    if _text(payload.get("reasoning_effort")) not in REASONING_EFFORTS:
        raise AutomationValidationError(
            f"payload.reasoning_effort 必须是 {'|'.join(REASONING_EFFORTS).strip('|')} 之一"
        )
    if payload_kind == "heartbeat" and not _text(
        payload.get("agent_id")
    ) and not _text(record.get("owner_agent_id")):
        raise AutomationValidationError("heartbeat payload 需要指定 payload.agent_id")
    if payload_kind == "script":
        script = payload.get("script")
        script_argv = payload.get("script_argv")
        has_script = bool(script.strip()) if isinstance(script, str) else bool(script)
        has_argv = isinstance(script_argv, list) and bool(
            [item for item in script_argv if str(item).strip()]
        )
        if not (has_script or has_argv):
            raise AutomationValidationError(
                "script payload 需要提供 payload.script 或 payload.script_argv"
            )
        if _number(payload.get("timeout_seconds"), DEFAULT_SCRIPT_TIMEOUT) <= 0:
            raise AutomationValidationError("payload.timeout_seconds 必须 > 0")
    if _text(payload.get("wake_mode")) not in WAKE_MODES:
        raise AutomationValidationError(
            f"payload.wake_mode 必须是 {'|'.join(WAKE_MODES).strip('|')} 之一"
        )
    if _text(payload.get("execution_mode"), "local") not in {"local", "worktree"}:
        raise AutomationValidationError("payload.execution_mode 必须是 local|worktree")
    if _text(payload.get("cleanup_policy"), "keep") not in {"keep", "remove_after_run"}:
        raise AutomationValidationError("payload.cleanup_policy 必须是 keep|remove_after_run")
    if payload.get("execution_mode") == "worktree":
        base_directory = _text(payload.get("base_directory"))
        if not base_directory:
            raise AutomationValidationError("worktree 模式需要 payload.base_directory")
        if payload_kind != "agent_turn":
            raise AutomationValidationError("worktree 模式只支持 agent_turn 自动化")

    delivery = record.get("delivery") or {}
    if delivery.get("mode") not in DELIVERY_MODES:
        raise AutomationValidationError(
            f"delivery.mode 必须是 {'|'.join(DELIVERY_MODES)} 之一，得到 {delivery.get('mode')!r}"
        )

    policy = record.get("policy") or {}
    if policy.get("missed_run") not in MISSED_RUN_POLICIES:
        raise AutomationValidationError(
            f"policy.missed_run 必须是 {'|'.join(MISSED_RUN_POLICIES)} 之一"
        )
    if int(_number(policy.get("consecutive_error_disable"), DEFAULT_CONSECUTIVE_ERROR_DISABLE)) < 1:
        raise AutomationValidationError("policy.consecutive_error_disable 必须 >= 1")

    target_task_id = _text(record.get("target_task_id"))
    if len(target_task_id) > 200 or any(ord(char) < 32 for char in target_task_id):
        raise AutomationValidationError("target_task_id 必须是有效的任务/会话 id（最多 200 字符）")
    max_runs = int(_number(record.get("max_runs"), 0))
    if max_runs < 0:
        raise AutomationValidationError("max_runs 必须 >= 0（0 表示不限次数）")
    end_at = _text(record.get("end_at"))
    if end_at:
        try:
            datetime.fromisoformat(end_at)
        except ValueError as exc:
            raise AutomationValidationError(f"end_at 非法 ISO 时间: {end_at!r}") from exc
    if _text(record.get("location_kind"), "local") not in {"local", "worktree"}:
        raise AutomationValidationError("location_kind 必须是 local|worktree")


def _escape_read(raw: dict[str, Any]) -> dict[str, Any]:
    """Tolerate ``<section>_json`` string blobs (merged under the section table)."""
    for field in ("trigger", "payload", "delivery", "policy", "state"):
        blob = raw.pop(f"{field}_json", None)
        if not blob:
            continue
        try:
            parsed = json.loads(blob)
        except (TypeError, ValueError):
            continue
        if not isinstance(parsed, dict):
            continue
        table = raw.get(field) if isinstance(raw.get(field), dict) else {}
        raw[field] = {**parsed, **table}
    return raw


def default_automations_path() -> Path:
    from atlas.config import get_config

    return get_config().db_path.parent / "automations.toml"


class AutomationLimitError(Exception):
    """Raised atomically when a create would exceed the configured global cap."""

    def __init__(self, maximum: int, current: int) -> None:
        self.maximum = maximum
        self.current = current
        super().__init__(f"自动化数量已达上限 {maximum}（当前 {current}）；请先删除不再需要的自动化。")


class AutomationStore:
    """Single-file TOML store; the only writer of ``data/automations.toml``."""

    DEFAULT_MAX_AUTOMATIONS = 20

    @staticmethod
    def max_automations() -> int:
        """Global product cap; operators may raise/lower it with an environment setting."""
        try:
            return max(1, int(os.environ.get("ATLAS_AUTOMATION_MAX_COUNT", "20")))
        except ValueError:
            return AutomationStore.DEFAULT_MAX_AUTOMATIONS

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_automations_path()
        with _STORE_LOCKS_GUARD:
            self._lock = _STORE_LOCKS.setdefault(str(self.path.resolve()), threading.RLock())

    # -- raw format ---------------------------------------------------------

    def _render(self, records: dict[str, dict[str, Any]]) -> str:
        lines: list[str] = [
            "# Atlas Automations（产品状态）",
            "# 运行历史在 DBOS（data/dbos.sqlite）；本文件可手编，保持字段结构。",
            "",
        ]
        for automation_id in sorted(records):
            record = records[automation_id]
            scalars = {
                key: value
                for key, value in record.items()
                if not isinstance(value, dict)
            }
            sections = {
                key: value for key, value in record.items() if isinstance(value, dict)
            }
            lines.append(f"[automations.{automation_id}]")
            for key, value in scalars.items():
                if value is None:
                    continue
                lines.append(f"{key} = {_toml_value(value)}")
            for key, section in sections.items():
                lines.append("")
                lines.append(f"[automations.{automation_id}.{key}]")
                for sub_key, sub_value in section.items():
                    if sub_value is None:
                        continue
                    lines.append(f"{sub_key} = {_toml_value(sub_value)}")
            lines.append("")
        return "\n".join(lines)

    def _read(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = tomllib.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return {}
        records: dict[str, dict[str, Any]] = {}
        for automation_id, raw in (data.get("automations") or {}).items():
            if not isinstance(raw, dict):
                continue
            raw = dict(raw)
            raw.setdefault("id", automation_id)
            records[automation_id] = _escape_read(raw)
        return records

    def _write(self, records: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".toml.tmp")
        tmp.write_text(self._render(records), encoding="utf-8")
        tmp.replace(self.path)

    # -- public API ---------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        with self._lock, _exclusive_store_file(self.path):
            records = self._read()
        return [normalize_record(item) for item in records.values()]

    def get(self, automation_id: str) -> dict[str, Any] | None:
        with self._lock:
            raw = self._read().get(automation_id)
        return normalize_record(raw) if raw is not None else None

    def put(self, record: dict[str, Any]) -> dict[str, Any]:
        """Create or update one automation (normalize + validate + persist)."""
        normalized = normalize_record(record)
        with self._lock, _exclusive_store_file(self.path):
            records = self._read()
            existing = records.get(normalized["id"])
            if existing is not None:
                previous = normalize_record(existing)
                if (
                    not normalized["remote_session_id"]
                    and normalized["workspace_key"]
                    and normalized["workspace_key"] == previous["workspace_key"]
                ):
                    # A partial edit that did not repeat the remote address keeps
                    # the one already bound to this workspace.
                    normalized["remote_session_id"] = previous["remote_session_id"]
                    normalized["generation"] = previous["generation"]
                    normalized["scope_key"] = previous["scope_key"]
                    normalized["host_type"] = previous.get("host_type")
                    normalized["host_id"] = previous.get("host_id")
                if normalized["remote_session_id"] and previous["remote_session_id"]:
                    from atlas.remote.workspace import (
                        WorkspaceScopeError,
                        require_compatible_scope,
                        workspace_scope,
                    )

                    try:
                        candidate = workspace_scope(
                            _workspace_source(normalized["payload"]),
                            remote_session_id=normalized["remote_session_id"],
                            generation=normalized["generation"],
                        )
                        require_compatible_scope(
                            candidate,
                            stored_workspace_key=previous["workspace_key"],
                            stored_remote_session_id=previous["remote_session_id"],
                            stored_generation=previous["generation"],
                            stored_scope_key=previous["scope_key"],
                        )
                    except (WorkspaceScopeError, ValueError) as exc:
                        raise AutomationValidationError(
                            f"自动化远端工作区地址冲突：{exc}"
                        ) from exc
            validate_record(normalized)
            maximum = self.max_automations()
            if existing is None and len(records) >= maximum:
                raise AutomationLimitError(maximum, len(records))
            if existing is not None:
                normalized["created_at"] = existing.get("created_at") or normalized["created_at"]
            normalized["created_at"] = normalized["created_at"] or _stamp()
            normalized["updated_at"] = _stamp()
            records[normalized["id"]] = normalized
            self._write(records)
        return normalized


    def update_state(self, automation_id: str, **fields: Any) -> dict[str, Any] | None:
        """Merge a partial ``state`` projection (last_run_at / errors / paused_reason...)."""
        with self._lock, _exclusive_store_file(self.path):
            records = self._read()
            raw = records.get(automation_id)
            if raw is None:
                return None
            record = normalize_record(raw)
            state = {**record["state"], **fields}
            record["state"] = normalize_state(state)
            record["updated_at"] = _stamp()
            records[automation_id] = record
            self._write(records)
            return record

    def delete(self, automation_id: str) -> bool:
        with self._lock, _exclusive_store_file(self.path):
            records = self._read()
            if automation_id not in records:
                return False
            del records[automation_id]
            self._write(records)
            return True
