# Logic adapted from NousResearch/hermes-agent@663362680b6ffa4fbffeb58f6682564239a1953b:
# agent/usage_pricing.py (MIT, (c) Nous Research); account and credit features excluded.
"""Persistent run usage records and grouped cost summaries."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import aiosqlite

from atlas.usage_pricing import estimate_cost

# UsageLedger.init() also runs inside lifespan(), before uvicorn binds the port, so its
# database waits must be bounded too.
_DB_CONNECT_TIMEOUT_S = 5.0
_DB_INIT_TIMEOUT_S = 20.0
_DB_BUSY_TIMEOUT_MS = 2000

logger = logging.getLogger(__name__)

#: Turn/tool/approval facts are high-volume operational data: keep one rolling month.
USAGE_FACT_RETENTION_DAYS = 30
#: Canonical per-request ``model_usage`` rows are the app-usage analytics source;
#: like ZCode v4.0.0 they are retained indefinitely (the query window only filters).
MODEL_USAGE_RETENTION_DAYS = 0
_FACT_DB_TIMEOUT_S = 2.0
_FACT_BUSY_TIMEOUT_MS = 1500

#: Environment overrides for the two retention classes. Facts default to one
#: rolling month (high volume); canonical per-request rows default to permanent
#: (the App Usage analytics source). ``0`` explicitly means "keep forever".
_USAGE_FACT_RETENTION_ENV = "ATLAS_USAGE_FACT_RETENTION_DAYS"
_MODEL_USAGE_RETENTION_ENV = "ATLAS_MODEL_USAGE_RETENTION_DAYS"


def _retention_days_from_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(0, min(3650, value))


def usage_retention_policy() -> dict[str, Any]:
    """Current retention policy for usage facts and canonical request rows."""
    fact_days = _retention_days_from_env(
        _USAGE_FACT_RETENTION_ENV, USAGE_FACT_RETENTION_DAYS)
    model_days = _retention_days_from_env(
        _MODEL_USAGE_RETENTION_ENV, MODEL_USAGE_RETENTION_DAYS)
    return {
        "factDays": fact_days,
        "modelDays": model_days,
        "factsPermanent": fact_days == 0,
        "modelPermanent": model_days == 0,
        "source": "env",
        "env": {
            "facts": _USAGE_FACT_RETENTION_ENV,
            "model": _MODEL_USAGE_RETENTION_ENV,
        },
    }


_RUN_USAGE_SUM_FIELDS = (
    "input_tokens", "uncached_input_tokens", "output_tokens",
    "cached_input_tokens", "cache_write_tokens", "request_count",
)


# ---------------------------------------------------------------------------
# ZCode kernel facts: one row per turn, per tool call and per approval ask.
#
# These tables extend the model-request ledger above so /api/usage/stats can
# report turns, tools and approvals instead of inferring them from requests.
# Every writer is best-effort: a locked/absent database must never fail a turn,
# a tool call, or an approval answer.
# ---------------------------------------------------------------------------

_FACT_TABLES = ("model_usage", "turn_usage", "tool_usage", "approval_usage")
#: Only the legacy high-volume facts are age-pruned; model_usage is permanent.
_PRUNED_FACT_TABLES = ("turn_usage", "tool_usage", "approval_usage")

_FACTS_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS model_usage (
        id TEXT PRIMARY KEY,
        logical_request_id TEXT NOT NULL DEFAULT '',
        attempt_index INTEGER NOT NULL DEFAULT 0,
        session_id TEXT NOT NULL DEFAULT '',
        turn_id TEXT NOT NULL DEFAULT '',
        trace_id TEXT NOT NULL DEFAULT '',
        span_id TEXT NOT NULL DEFAULT '',
        assistant_message_id TEXT NOT NULL DEFAULT '',
        parent_user_message_id TEXT NOT NULL DEFAULT '',
        query_source TEXT NOT NULL DEFAULT 'conversation',
        provider_id TEXT NOT NULL DEFAULT '',
        model_id TEXT NOT NULL DEFAULT '',
        variant TEXT NOT NULL DEFAULT '',
        agent TEXT NOT NULL DEFAULT '',
        mode TEXT NOT NULL DEFAULT '',
        task_type TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'completed',
        started_at TEXT NOT NULL,
        first_token_at TEXT NOT NULL DEFAULT '',
        completed_at TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER NOT NULL DEFAULT 0,
        time_to_first_token_ms INTEGER,
        finish_reason TEXT NOT NULL DEFAULT '',
        tool_call_count INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        reasoning_tokens INTEGER NOT NULL DEFAULT 0,
        cache_creation_input_tokens INTEGER NOT NULL DEFAULT 0,
        cache_read_input_tokens INTEGER NOT NULL DEFAULT 0,
        provider_total_tokens INTEGER,
        computed_total_tokens INTEGER NOT NULL DEFAULT 0,
        retry_count INTEGER NOT NULL DEFAULT 0,
        retryable INTEGER NOT NULL DEFAULT 0,
        cancelled_by_user INTEGER NOT NULL DEFAULT 0,
        context_exceeded INTEGER NOT NULL DEFAULT 0,
        error_type TEXT NOT NULL DEFAULT '',
        error_code TEXT NOT NULL DEFAULT '',
        error_message TEXT NOT NULL DEFAULT '',
        raw_usage_json TEXT NOT NULL DEFAULT '{}',
        provider_metadata_json TEXT NOT NULL DEFAULT '{}',
        ttft_stage_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_model_usage_started ON model_usage(started_at)",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_started_model "
    "ON model_usage(started_at, provider_id, model_id)",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_session_turn "
    "ON model_usage(session_id, turn_id)",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_query_source ON model_usage(query_source)",
    "CREATE INDEX IF NOT EXISTS idx_model_usage_trace ON model_usage(trace_id)",
    """
    CREATE TABLE IF NOT EXISTS turn_usage (
        turn_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        input_tokens INTEGER NOT NULL DEFAULT 0,
        output_tokens INTEGER NOT NULL DEFAULT 0,
        latency_ms INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turn_usage_created ON turn_usage(created_at)",
    """
    CREATE TABLE IF NOT EXISTS tool_usage (
        call_id TEXT PRIMARY KEY,
        turn_id TEXT NOT NULL DEFAULT '',
        tool_name TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT '',
        error_kind TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_tool_usage_created ON tool_usage(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_usage_turn ON tool_usage(turn_id)",
    """
    CREATE TABLE IF NOT EXISTS approval_usage (
        approval_id TEXT PRIMARY KEY,
        turn_id TEXT NOT NULL DEFAULT '',
        tool_name TEXT NOT NULL DEFAULT '',
        decision TEXT NOT NULL DEFAULT '',
        wait_ms INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_approval_usage_created ON approval_usage(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_approval_usage_turn ON approval_usage(turn_id)",
)

_MODEL_USAGE_STATUSES = frozenset({"running", "completed", "error", "cancelled"})

_MODEL_USAGE_UPSERT = """
INSERT INTO model_usage (
    id, logical_request_id, attempt_index, session_id, turn_id, trace_id, span_id,
    assistant_message_id, parent_user_message_id,
    query_source, provider_id, model_id, variant, agent, mode, task_type, status,
    started_at, first_token_at, completed_at, duration_ms, time_to_first_token_ms,
    finish_reason, tool_call_count, input_tokens, output_tokens, reasoning_tokens,
    cache_creation_input_tokens, cache_read_input_tokens, provider_total_tokens,
    computed_total_tokens, retry_count, retryable, cancelled_by_user, context_exceeded,
    error_type, error_code, error_message, raw_usage_json, provider_metadata_json,
    ttft_stage_json, created_at
) VALUES (
    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
)
ON CONFLICT(id) DO UPDATE SET
    logical_request_id = excluded.logical_request_id,
    attempt_index = excluded.attempt_index,
    session_id = excluded.session_id,
    turn_id = excluded.turn_id,
    trace_id = excluded.trace_id,
    span_id = excluded.span_id,
    assistant_message_id = excluded.assistant_message_id,
    parent_user_message_id = excluded.parent_user_message_id,
    query_source = excluded.query_source,
    provider_id = excluded.provider_id,
    model_id = excluded.model_id,
    variant = excluded.variant,
    agent = excluded.agent,
    mode = excluded.mode,
    task_type = excluded.task_type,
    status = excluded.status,
    started_at = excluded.started_at,
    first_token_at = excluded.first_token_at,
    completed_at = excluded.completed_at,
    duration_ms = excluded.duration_ms,
    time_to_first_token_ms = excluded.time_to_first_token_ms,
    finish_reason = excluded.finish_reason,
    tool_call_count = excluded.tool_call_count,
    input_tokens = excluded.input_tokens,
    output_tokens = excluded.output_tokens,
    reasoning_tokens = excluded.reasoning_tokens,
    cache_creation_input_tokens = excluded.cache_creation_input_tokens,
    cache_read_input_tokens = excluded.cache_read_input_tokens,
    provider_total_tokens = excluded.provider_total_tokens,
    computed_total_tokens = excluded.computed_total_tokens,
    retry_count = excluded.retry_count,
    retryable = excluded.retryable,
    cancelled_by_user = excluded.cancelled_by_user,
    context_exceeded = excluded.context_exceeded,
    error_type = excluded.error_type,
    error_code = excluded.error_code,
    error_message = excluded.error_message,
    raw_usage_json = excluded.raw_usage_json,
    provider_metadata_json = excluded.provider_metadata_json,
    ttft_stage_json = excluded.ttft_stage_json
"""

_TURN_UPSERT = """
INSERT INTO turn_usage
(turn_id, conversation_id, model, input_tokens, output_tokens, latency_ms, status, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(turn_id) DO UPDATE SET
    conversation_id = excluded.conversation_id,
    model = excluded.model,
    input_tokens = excluded.input_tokens,
    output_tokens = excluded.output_tokens,
    latency_ms = excluded.latency_ms,
    status = excluded.status,
    created_at = excluded.created_at
"""

_TOOL_UPSERT = """
INSERT INTO tool_usage
(call_id, turn_id, tool_name, duration_ms, status, error_kind, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(call_id) DO UPDATE SET
    turn_id = excluded.turn_id,
    tool_name = excluded.tool_name,
    duration_ms = excluded.duration_ms,
    status = excluded.status,
    error_kind = excluded.error_kind,
    created_at = excluded.created_at
"""

_APPROVAL_UPSERT = """
INSERT INTO approval_usage
(approval_id, turn_id, tool_name, decision, wait_ms, created_at)
VALUES (?, ?, ?, ?, ?, ?)
ON CONFLICT(approval_id) DO UPDATE SET
    turn_id = excluded.turn_id,
    tool_name = excluded.tool_name,
    decision = excluded.decision,
    wait_ms = excluded.wait_ms,
    created_at = excluded.created_at
"""


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _clean_ms(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _clean_bool(value: Any) -> int:
    return 1 if bool(value) else 0


def _json_text(value: Any, *, limit: int = 32_768) -> str:
    """Bounded JSON text for raw provider facts; never raises."""
    if value is None:
        return "{}"
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.startswith(("{", "[")):
            try:
                value = json.loads(candidate)
            except ValueError:
                pass
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "{}"
    return text[:limit]


def _iso_or_empty(value: Any) -> str:
    return _clean_text(value)


def _computed_total_tokens(
    input_tokens: int, output_tokens: int, provider_total_tokens: int | None = None,
) -> int:
    """Computed total = input side + output.

    ``input_tokens`` is the total prompt count in the usage meter (cache read /
    write are a breakdown, not extra buckets), so they are never added again.
    """
    input_side = max(0, int(input_tokens or 0))
    output = max(0, int(output_tokens or 0))
    if input_side or output:
        return input_side + output
    return max(0, int(provider_total_tokens or 0))


def _fact_timestamp(value: Any = None) -> str:
    text = _clean_text(value)
    return text or datetime.now(UTC).isoformat(timespec="seconds")


def _retention_day_cutoff(days: int | None = None) -> str:
    """Oldest allowed ``created_at``; rows before it are pruned."""
    if days is None:
        days = _retention_days_from_env(
            _USAGE_FACT_RETENTION_ENV, USAGE_FACT_RETENTION_DAYS)
    return (
        datetime.now(UTC) - timedelta(days=max(1, int(days)))
    ).isoformat(timespec="seconds")


def _model_retention_cutoff() -> str | None:
    """Cutoff for ``model_usage``; ``None`` means the rows are kept forever."""
    days = _retention_days_from_env(
        _MODEL_USAGE_RETENTION_ENV, MODEL_USAGE_RETENTION_DAYS)
    return None if days <= 0 else _retention_day_cutoff(days)


def _usage_date_window(days: int, now: datetime | None = None) -> tuple[str, str, list[str]]:
    """Inclusive UTC date window and every date in it, oldest first."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    today = moment.astimezone(UTC).date()
    count = max(1, int(days))
    start = today - timedelta(days=count - 1)
    dates = [(start + timedelta(days=index)).isoformat() for index in range(count)]
    return dates[0], dates[-1], dates


def _resolve_time_zone(name: str | None):
    """Return a usable tzinfo plus the canonical name; unknown names fall back to UTC."""
    candidate = _clean_text(name or "UTC")
    try:
        return ZoneInfo(candidate), candidate
    except Exception:  # noqa: BLE001 - missing tzdata/unknown zone is never fatal
        return UTC, "UTC"


def _local_date_key(value: Any, tz) -> str:
    """Bucket one ISO timestamp by the caller's timezone into ``YYYY-MM-DD``."""
    text = _clean_text(value)
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return text[:10] if len(text) >= 10 else ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    try:
        return moment.astimezone(tz).date().isoformat()
    except (OverflowError, ValueError):
        return text[:10]


def _date_range(
    days: int, *, now: datetime | None = None, tz=UTC, start_date: str | None = None,
) -> tuple[str, str, list[str]]:
    """Inclusive local-date window; ``days<=0`` means "all" from ``start_date``."""
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    end = moment.astimezone(tz).date()
    if days <= 0:
        try:
            first = datetime.fromisoformat(str(start_date)).date() if start_date else end
        except (TypeError, ValueError):
            first = end
        first = min(first, end)
        # Bound the "all" window to ten years so a corrupt timestamp cannot
        # allocate an unbounded date list; real retention is permanent.
        if (end - first).days > 3659:
            first = end - timedelta(days=3659)
    else:
        first = end - timedelta(days=max(1, int(days)) - 1)
    count = max(1, (end - first).days + 1)
    dates = [(first + timedelta(days=index)).isoformat() for index in range(count)]
    return dates[0], dates[-1], dates


def _percentile(values: list[int], fraction: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = int(round((len(ordered) - 1) * max(0.0, min(1.0, fraction))))
    return int(ordered[index])


def _stage_summary(values: list[int]) -> dict[str, Any]:
    return {
        "samples": len(values),
        "avg_ms": round(sum(values) / len(values)) if values else None,
        "p50_ms": _percentile(values, 0.50),
        "p95_ms": _percentile(values, 0.95),
    }


def aggregate_ttft(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize TTFT and its queued/network/first-content/decode stages."""
    values = [
        int(row["time_to_first_token_ms"])
        for row in rows
        if row.get("time_to_first_token_ms") is not None
    ]
    stages: dict[str, list[int]] = {
        "queued": [], "network": [], "first_content": [], "decode": [],
    }
    stage_aliases = {
        "queued": ("queued_ms", "queue_ms"),
        "network": ("network_ms", "request_ms", "send_ms"),
        "first_content": ("first_content_ms", "ttft_ms"),
        "decode": ("decode_ms",),
    }
    for row in rows:
        stage_data = row.get("ttft_stage")
        if not isinstance(stage_data, dict):
            continue
        for stage, aliases in stage_aliases.items():
            for alias in aliases:
                value = stage_data.get(alias)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    stages[stage].append(max(0, int(value)))
                    break
    return {
        **_stage_summary(values),
        "stages": {stage: _stage_summary(item) for stage, item in stages.items()},
    }


def _empty_summary() -> dict[str, Any]:
    return {
        "totalTokens": 0, "inputTokens": 0, "outputTokens": 0,
        "reasoningTokens": 0, "cacheCreationTokens": 0, "cacheReadTokens": 0,
        "cacheHitRate": 0.0, "totalSessions": 0, "totalTurns": 0,
        "modelRequestCount": 0, "toolCallCount": 0, "toolErrorRate": 0.0, "modelErrorRate": 0.0,
        "avgTimeToFirstTokenMs": None, "avgTurnDurationMs": None,
        "activeDays": 0, "currentStreakDays": 0, "longestSessionMs": 0,
        "longestStreakDays": 0, "peakDayTokens": 0, "favoriteModel": None,
    }


def _build_heatmap(
    dates: list[str], daily: dict[str, dict[str, int]], max_tokens: int,
) -> dict[str, Any]:
    """ZCode AppUsageHeatmap: consecutive seven-day weeks, padded with nulls."""
    weeks: list[dict[str, Any]] = []
    week: list[dict[str, Any] | None] = []
    for date in dates:
        bucket = daily.get(date, {})
        tokens = max(0, int(bucket.get("totalTokens") or 0))
        ratio = tokens / max_tokens if max_tokens > 0 else 0
        level = 0 if tokens <= 0 or max_tokens <= 0 else (
            4 if ratio > 0.75 else 3 if ratio > 0.5 else 2 if ratio > 0.25 else 1
        )
        week.append({
            "date": date,
            "level": level,
            "totalTokens": tokens,
            "turnCount": max(0, int(bucket.get("turnCount") or 0)),
            "toolCallCount": max(0, int(bucket.get("toolCallCount") or 0)),
        })
        if len(week) == 7:
            weeks.append({"weekIndex": len(weeks), "days": week})
            week = []
    if week:
        while len(week) < 7:
            week.append(None)
        weeks.append({"weekIndex": len(weeks), "days": week})
    return {
        "startDate": dates[0] if dates else None,
        "endDate": dates[-1] if dates else None,
        "maxTokens": max_tokens,
        "weeks": weeks,
    }


def usage_fact_db_path() -> Path:
    """The agent database that owns the fact tables (same file as the ledger)."""
    from atlas.config import get_config

    return Path(get_config().db_path).expanduser()


def _resolve_fact_db_path(db_path: str | Path | None) -> Path:
    return Path(db_path).expanduser() if db_path is not None else usage_fact_db_path()


def _open_fact_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=_FACT_DB_TIMEOUT_S)
    connection.execute(f"PRAGMA busy_timeout = {_FACT_BUSY_TIMEOUT_MS}")
    try:
        connection.execute("PRAGMA journal_mode = WAL")
    except sqlite3.Error:
        # A read-only or exclusively locked file still accepts a best-effort
        # fact write through the default journal; never fail the caller.
        pass
    for statement in _FACTS_SCHEMA:
        connection.execute(statement)
    return connection


def _prune_facts_sqlite(connection: sqlite3.Connection) -> None:
    cutoff = _retention_day_cutoff()
    for table in _PRUNED_FACT_TABLES:
        connection.execute(f"DELETE FROM {table} WHERE created_at < ?", (cutoff,))
    model_cutoff = _model_retention_cutoff()
    if model_cutoff is not None:
        connection.execute("DELETE FROM model_usage WHERE started_at < ?", (model_cutoff,))


def _write_fact(
    statement: str, params: tuple[Any, ...], db_path: str | Path | None = None,
) -> bool:
    """Synchronously upsert one fact on a short-lived connection, never raising."""
    try:
        path = _resolve_fact_db_path(db_path)
        connection = _open_fact_db(path)
        try:
            connection.execute(statement, params)
            _prune_facts_sqlite(connection)
            connection.commit()
        finally:
            connection.close()
        return True
    except Exception:  # noqa: BLE001 - usage facts must never break the caller
        logger.warning("usage.fact_write_failed", exc_info=True)
        return False


def record_turn_usage(
    *, turn_id: str = "", run_id: str = "", conversation_id: str = "",
    model: str = "", input_tokens: int = 0, output_tokens: int = 0,
    latency_ms: int = 0, status: str = "", created_at: str | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Upsert one terminal turn fact; ``turn_id`` falls back to ``run_id`` then ``''``."""
    resolved_turn = _clean_text(turn_id) or _clean_text(run_id)
    return _write_fact(_TURN_UPSERT, (
        resolved_turn, _clean_text(conversation_id), _clean_text(model),
        _clean_ms(input_tokens), _clean_ms(output_tokens), _clean_ms(latency_ms),
        _clean_text(status), _fact_timestamp(created_at),
    ), db_path)


def record_tool_usage(
    *, call_id: str = "", turn_id: str = "", tool_name: str = "",
    duration_ms: int = 0, status: str = "", error_kind: str = "",
    created_at: str | None = None, db_path: str | Path | None = None,
) -> bool:
    """Upsert one tool call fact; a missing call id gets a generated identity."""
    resolved_call = _clean_text(call_id) or f"tool:{uuid4().hex}"
    return _write_fact(_TOOL_UPSERT, (
        resolved_call, _clean_text(turn_id), _clean_text(tool_name),
        _clean_ms(duration_ms), _clean_text(status), _clean_text(error_kind),
        _fact_timestamp(created_at),
    ), db_path)


def record_approval_usage(
    *, approval_id: str = "", turn_id: str = "", tool_name: str = "",
    decision: str = "", wait_ms: int = 0, created_at: str | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Upsert one approval answer fact; a missing id gets a generated identity."""
    resolved_approval = _clean_text(approval_id) or f"approval:{uuid4().hex}"
    return _write_fact(_APPROVAL_UPSERT, (
        resolved_approval, _clean_text(turn_id), _clean_text(tool_name),
        _clean_text(decision), _clean_ms(wait_ms), _fact_timestamp(created_at),
    ), db_path)


def _resolve_model_usage_id(
    usage_id: str, query_source: str, logical_request_id: str, attempt_index: int,
) -> str:
    explicit = _clean_text(usage_id)
    if explicit:
        return explicit
    logical = _clean_text(logical_request_id) or uuid4().hex
    return f"usage_model_{_clean_text(query_source) or 'conversation'}_{logical}_{max(0, attempt_index)}"


def _elapsed_ms_between(started_at: str, finished_at: str) -> int | None:
    """Milliseconds between two ISO timestamps; ``None`` when either cannot parse."""
    if not started_at or not finished_at:
        return None
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(finished_at).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        return max(0, int((end - start).total_seconds() * 1000))
    except (TypeError, ValueError, OverflowError):
        return None


def _first_token_timestamp(started_at: str, time_to_first_token_ms: int | None) -> str:
    """Derive ``first_token_at`` from the start mark when only TTFT is known."""
    if time_to_first_token_ms is None:
        return ""
    try:
        start = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        return (start + timedelta(milliseconds=max(0, int(time_to_first_token_ms)))).isoformat(
            timespec="milliseconds")
    except (TypeError, ValueError, OverflowError):
        return ""


def record_model_usage(
    *, usage_id: str = "", model_usage_id: str = "", logical_request_id: str = "",
    attempt_index: int = 0, session_id: str = "", turn_id: str = "",
    trace_id: str = "", span_id: str = "", assistant_message_id: str = "",
    parent_user_message_id: str = "", query_source: str = "conversation",
    provider_id: str = "", model_id: str = "", variant: str = "", agent: str = "",
    mode: str = "", task_type: str = "", status: str = "completed",
    started_at: str | None = None, first_token_at: str | None = None,
    completed_at: str | None = None, duration_ms: int = 0,
    time_to_first_token_ms: int | None = None, finish_reason: str = "",
    tool_call_count: int = 0, input_tokens: int = 0, output_tokens: int = 0,
    reasoning_tokens: int = 0, cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0, provider_total_tokens: int | None = None,
    computed_total_tokens: int | None = None, retry_count: int = 0,
    retryable: bool = False, cancelled_by_user: bool = False,
    context_exceeded: bool = False, error_type: str = "", error_code: str = "",
    error_message: str = "", raw_usage: Any = None, provider_metadata: Any = None,
    stage_timings: Any = None, created_at: str | None = None,
    db_path: str | Path | None = None,
) -> bool:
    """Upsert one canonical per-request ``model_usage`` fact, never raising.

    One row is one logical request attempt (attempt index included) and is the
    source for App Usage aggregation: provider/model, status, TTFT stages,
    retries and token buckets all live here instead of being inferred from the
    run-level ``usage_records`` or the turn-dominant summary.
    """
    normalized_status = _clean_text(status).lower()
    if normalized_status not in _MODEL_USAGE_STATUSES:
        normalized_status = "completed"
    started = _fact_timestamp(started_at)
    first_token = _iso_or_empty(first_token_at)
    completed = _iso_or_empty(completed_at)
    if not completed and normalized_status != "running":
        completed = _fact_timestamp()
    ttft_ms = time_to_first_token_ms
    if ttft_ms is None:
        ttft_ms = _elapsed_ms_between(started, first_token)
    if not first_token and ttft_ms is not None:
        first_token = _first_token_timestamp(started, ttft_ms)
    provider_total = (
        None if provider_total_tokens is None else _clean_ms(provider_total_tokens)
    )
    computed_total = (
        _clean_ms(computed_total_tokens)
        if computed_total_tokens is not None
        else _computed_total_tokens(input_tokens, output_tokens, provider_total)
    )
    resolved_id = _resolve_model_usage_id(
        usage_id or model_usage_id, query_source, logical_request_id, attempt_index,
    )
    return _write_fact(_MODEL_USAGE_UPSERT, (
        resolved_id, _clean_text(logical_request_id) or resolved_id,
        max(0, int(attempt_index or 0)), _clean_text(session_id), _clean_text(turn_id),
        _clean_text(trace_id), _clean_text(span_id),
        _clean_text(assistant_message_id), _clean_text(parent_user_message_id),
        _clean_text(query_source) or "conversation", _clean_text(provider_id),
        _clean_text(model_id), _clean_text(variant), _clean_text(agent),
        _clean_text(mode), _clean_text(task_type), normalized_status,
        started, first_token, completed, _clean_ms(duration_ms),
        None if ttft_ms is None else _clean_ms(ttft_ms), _clean_text(finish_reason),
        _clean_ms(tool_call_count), _clean_ms(input_tokens), _clean_ms(output_tokens),
        _clean_ms(reasoning_tokens), _clean_ms(cache_creation_input_tokens),
        _clean_ms(cache_read_input_tokens), provider_total, computed_total,
        _clean_ms(retry_count), _clean_bool(retryable), _clean_bool(cancelled_by_user),
        _clean_bool(context_exceeded), _clean_text(error_type), _clean_text(error_code),
        _clean_text(error_message)[:1200], _json_text(raw_usage),
        _json_text(provider_metadata), _json_text(stage_timings),
        _fact_timestamp(created_at or started),
    ), db_path)


def _estimate_fact_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """USD estimate for one grouped fact row; ``None`` when the model is unpriced."""
    estimate = estimate_cost(
        model, input_tokens=max(0, int(input_tokens)),
        output_tokens=max(0, int(output_tokens)),
    )
    return float(estimate) if estimate is not None else None


def empty_usage_stats(
    days: int = 7, now: datetime | None = None, *,
    range_key: str = "", time_zone: str = "UTC",
) -> dict[str, Any]:
    """The zero snapshot, used before the ledger exists or an old DB is empty."""
    tz, tz_name = _resolve_time_zone(time_zone)
    requested_range = _clean_text(range_key).lower()
    effective_days = (
        7 if requested_range == "7d" else 30 if requested_range == "30d"
        else max(1, int(days or 7))
    )
    start, end, dates = _date_range(effective_days, now=now, tz=tz)
    return {
        "source": "agent-db",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "range": {"days": len(dates), "start": start, "end": end},
        "rangeKey": range_key or f"{len(dates)}d",
        "timeZone": tz_name,
        "totals": {
            "input_tokens": 0, "output_tokens": 0, "tokens": 0, "cost": 0.0,
            "known_cost": 0.0, "turns": 0, "tools": 0, "tool_errors": 0,
            "tool_duration_ms": 0, "approvals": 0, "approval_wait_ms": 0,
            "approvals_allowed": 0, "approvals_rejected": 0,
            "avg_turn_latency_ms": 0, "requests": 0, "model_errors": 0,
            "avg_ttft_ms": None, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "reasoning_tokens": 0, "active_days": 0, "current_streak_days": 0,
            "longest_streak_days": 0, "peak_day_tokens": 0,
        },
        "daily": [{
            "date": date, "models": {},
            "totals": {
                "input_tokens": 0, "output_tokens": 0, "tokens": 0,
                "turns": 0, "cost": 0.0,
            },
        } for date in dates],
        "dailyModelUsage": [{"date": date, "models": []} for date in dates],
        "dailySourceUsage": [{"date": date, "sources": []} for date in dates],
        "models": [],
        "sources": [],
        "providers": [],
        "retention": usage_retention_policy(),
        "tools": [],
        "summary": _empty_summary(),
        "heatmap": _build_heatmap(dates, {}, 0),
        "ttft": {
            "samples": 0, "avg_ms": None, "p50_ms": None, "p95_ms": None,
            "stages": {
                stage: {"samples": 0, "avg_ms": None, "p50_ms": None, "p95_ms": None}
                for stage in ("queued", "network", "first_content", "decode")
            },
        },
        "approvals": {
            "by_decision": [], "allowed": 0, "rejected": 0,
            "cancelled": 0, "unavailable": 0, "wait_ms": 0,
        },
    }


def deduplicate_run_usage(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the latest diagnostic row for each request ID, preserving order."""
    unique: list[dict[str, Any]] = []
    positions: dict[str, int] = {}
    for row in rows:
        request_id = str(row.get("request_id") or "")
        if request_id and request_id in positions:
            unique[positions[request_id]] = row
        else:
            if request_id:
                positions[request_id] = len(unique)
            unique.append(row)
    return unique


def aggregate_run_usage(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum unique request usage while keeping context size as the latest window."""
    unique = deduplicate_run_usage(rows)
    if not unique:
        return {
            **{key: None for key in _RUN_USAGE_SUM_FIELDS if key != "request_count"},
            "request_count": 0, "context_tokens": None, "context_limit": None,
            "model": None, "wire_model": None, "purpose_totals": {},
            "usage_available": True, "cache_hit_rate": None,
        }

    def sum_field(items: list[dict[str, Any]], key: str) -> int | None:
        if key != "request_count" and any(item.get("usage_available") is False for item in items):
            return None
        if key in {"cached_input_tokens", "cache_write_tokens"} and any(
            item.get("cache_usage_available") is False for item in items
        ):
            return None
        values = [
            item.get(key, 1) if key == "request_count" else item.get(key)
            for item in items
        ]
        if not values or any(
            not isinstance(value, int) or isinstance(value, bool) for value in values
        ):
            return None
        return sum(values)

    def purpose_totals(items: list[dict[str, Any]]) -> dict[str, Any]:
        purposes = dict.fromkeys(str(item.get("purpose") or "conversation") for item in items)
        return {
            purpose: {
                key: sum_field([
                    item for item in items
                    if str(item.get("purpose") or "conversation") == purpose
                ], key)
                for key in _RUN_USAGE_SUM_FIELDS
            }
            for purpose in purposes
        }

    conversation_rows = [
        item for item in unique if item.get("purpose", "conversation") == "conversation"
    ]
    window_rows = conversation_rows or unique
    latest_window = next(
        (item for item in reversed(window_rows) if isinstance(item.get("context_tokens"), int)),
        None,
    )
    latest_conversation = conversation_rows[-1] if conversation_rows else unique[-1]
    totals = {key: sum_field(unique, key) for key in _RUN_USAGE_SUM_FIELDS}
    totals.update(
        context_tokens=latest_window.get("context_tokens") if latest_window else None,
        context_limit=next(
            (item.get("context_limit") for item in reversed(window_rows)
             if item.get("context_limit") is not None), None,
        ),
        model=latest_conversation.get("model"),
        wire_model=latest_conversation.get("wire_model"),
        purpose_totals=purpose_totals(unique),
        usage_available=all(item.get("usage_available", True) is not False for item in unique),
    )
    if isinstance(totals["input_tokens"], int) and isinstance(totals["cached_input_tokens"], int):
        totals["cache_hit_rate"] = (
            round(totals["cached_input_tokens"] / totals["input_tokens"], 4)
            if totals["input_tokens"] > 0 else None
        )
    else:
        totals["cache_hit_rate"] = None
    return totals


class RunUsageBudget:
    """Per-run input-token and optional estimated USD budget."""

    def __init__(
        self, limit: int | None, audit_path: str | None = None, budget_id: str = "",
        *, cost_limit_usd: Decimal | str | float | None = None,
    ) -> None:
        self.limit = limit
        self.audit_path = audit_path
        self.budget_id = budget_id
        try:
            parsed_cost_limit = Decimal(str(cost_limit_usd)) if cost_limit_usd is not None else None
        except (InvalidOperation, TypeError, ValueError):
            parsed_cost_limit = None
        self.cost_limit_usd = (
            parsed_cost_limit if parsed_cost_limit is not None and parsed_cost_limit > 0 else None
        )
        self.used = 0
        self.reserved = 0
        self.used_cost_usd = Decimal(0)
        self.reserved_cost_usd = Decimal(0)
        self.usage_unknown = False
        self._pending: dict[str, dict[str, Any]] = {}
        self._request_ids: set[str] = set()
        self._lock = threading.Lock()

    def reserve(
        self, request_id: str, estimated_input_tokens: int, *,
        purpose: str = "conversation", model: str = "", wire_model: str = "",
    ) -> bool:
        estimate = max(0, int(estimated_input_tokens or 0))
        with self._lock:
            if self.usage_unknown:
                return False
            if request_id in self._pending:
                previous = self._pending.pop(request_id)
                self.reserved -= previous["estimate"]
                self.reserved_cost_usd -= previous["estimated_cost_usd"]
            estimated_cost = self._estimate_cost(
                model, input_tokens=estimate, output_tokens=0,
            ) if self.cost_limit_usd is not None else Decimal(0)
            if self.cost_limit_usd is not None and estimated_cost is None:
                return False
            if self.limit is not None and self.used + self.reserved + estimate > self.limit:
                return False
            if (
                self.cost_limit_usd is not None
                and self.used_cost_usd + self.reserved_cost_usd + estimated_cost > self.cost_limit_usd
            ):
                return False
            self.reserved += estimate
            self.reserved_cost_usd += estimated_cost or Decimal(0)
            self._pending[request_id] = {
                "estimate": estimate, "purpose": purpose, "model": model,
                "wire_model": wire_model, "estimated_cost_usd": estimated_cost or Decimal(0),
            }
            return True

    def release(self, request_id: str) -> None:
        with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None:
                return
            estimate = pending["estimate"]
            self.reserved -= estimate
            self.used += estimate
            estimated_cost = pending["estimated_cost_usd"]
            self.reserved_cost_usd -= estimated_cost
            self.used_cost_usd += estimated_cost
            self.usage_unknown = True
            if request_id:
                self._request_ids.add(request_id)
            if self.audit_path:
                audit_row = {
                    "request_id": request_id,
                    "purpose": pending["purpose"],
                    "model": pending["model"],
                    "wire_model": pending["wire_model"],
                    "request_count": 1,
                    "usage_available": False,
                    "input_tokens": None,
                    "estimated_input_tokens": estimate,
                    "budget_input_tokens": estimate,
                    "budget_usage_unknown": True,
                    "budget_estimated_cost_usd": str(estimated_cost),
                    "budget_cost_usage_unknown": self.cost_limit_usd is not None,
                    "budget_id": self.budget_id or os.environ.get("ATLAS_RUN_BUDGET_ID", ""),
                }
                path = Path(self.audit_path).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(audit_row, ensure_ascii=False, separators=(",", ":")) + "\n")

    def refund(self, request_id: str) -> None:
        """Return a never-sent request's reservation: no charge, no audit row.

        A failure report marked ``request_sent: False`` means the request
        provably never reached a provider (e.g. auxiliary routing refused
        before any HTTP call). Charging its estimate would both inflate the
        audit beyond the requests actually sent and latch ``usage_unknown``
        for the whole run, so the reservation is returned and the identity is
        settled instead.
        """
        with self._lock:
            pending = self._pending.pop(request_id, None)
            if pending is None:
                return
            self.reserved -= pending["estimate"]
            self.reserved_cost_usd -= pending["estimated_cost_usd"]
            if request_id:
                self._request_ids.add(request_id)

    def record(self, usage: dict[str, Any]) -> bool:
        request_id = str(usage.get("request_id") or "")
        with self._lock:
            if request_id and request_id in self._request_ids:
                token_budget_ok = self.limit is None or self.used + self.reserved <= self.limit
                cost_budget_ok = (
                    self.cost_limit_usd is None
                    or self.used_cost_usd + self.reserved_cost_usd <= self.cost_limit_usd
                )
                return not self.usage_unknown and token_budget_ok and cost_budget_ok
            if request_id:
                self._request_ids.add(request_id)
            pending = self._pending.pop(request_id, None)
            estimate = pending["estimate"] if pending else None
            if estimate is not None:
                self.reserved -= estimate
                self.reserved_cost_usd -= pending["estimated_cost_usd"]
            if usage.get("usage_available") is False:
                self.used += estimate or 0
                self.usage_unknown = True
            else:
                self.used += max(0, int(usage.get("input_tokens") or 0))
            if self.cost_limit_usd is not None:
                if usage.get("usage_available") is False:
                    self.used_cost_usd += (
                        pending["estimated_cost_usd"] if pending is not None else Decimal(0)
                    )
                else:
                    cost = self._estimate_cost(
                        str(usage.get("model") or (pending or {}).get("model") or ""),
                        input_tokens=max(0, int(usage.get("input_tokens") or 0)),
                        output_tokens=max(0, int(usage.get("output_tokens") or 0)),
                        cached_input_tokens=max(0, int(usage.get("cached_input_tokens") or 0)),
                        cache_write_tokens=max(0, int(usage.get("cache_write_tokens") or 0)),
                    )
                    if cost is None:
                        self.usage_unknown = True
                    else:
                        self.used_cost_usd += cost
            if self.audit_path:
                audit_row = {
                    key: usage.get(key) for key in (
                        "request_id", "purpose", "model", "wire_model", "request_count",
                        "usage_available", "input_tokens", "uncached_input_tokens",
                        "output_tokens", "cached_input_tokens", "cache_write_tokens",
                        "context_tokens", "cache_usage_available", "cache_usage_fields",
                    ) if key in usage
                }
                audit_row["estimated_input_tokens"] = estimate
                audit_row["budget_input_tokens"] = (
                    estimate if usage.get("usage_available") is False
                    else max(0, int(usage.get("input_tokens") or 0))
                )
                audit_row["budget_usage_unknown"] = self.usage_unknown
                audit_row["budget_estimated_cost_usd"] = str(self.used_cost_usd)
                audit_row["budget_cost_usage_unknown"] = (
                    self.cost_limit_usd is not None and self.usage_unknown
                )
                audit_row["budget_id"] = self.budget_id or os.environ.get("ATLAS_RUN_BUDGET_ID", "")
                path = Path(self.audit_path).expanduser()
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(audit_row, ensure_ascii=False, separators=(",", ":")) + "\n")
            token_budget_ok = self.limit is None or self.used + self.reserved <= self.limit
            cost_budget_ok = (
                self.cost_limit_usd is None
                or self.used_cost_usd + self.reserved_cost_usd <= self.cost_limit_usd
            )
            return not self.usage_unknown and token_budget_ok and cost_budget_ok

    @staticmethod
    def _estimate_cost(
        model: str, *, input_tokens: int, output_tokens: int,
        cached_input_tokens: int = 0, cache_write_tokens: int = 0,
    ) -> Decimal | None:
        model_key = (model or "").strip().lower()
        if model_key.startswith(("ollama/", "llama.cpp/", "llama_cpp/")):
            return Decimal(0)
        return estimate_cost(
            model, input_tokens=input_tokens, output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens, cache_write_tokens=cache_write_tokens,
        )


_ENV_BUDGETS: dict[str, RunUsageBudget] = {}
_ENV_BUDGETS_LOCK = threading.Lock()
_ACTIVE_RUN_BUDGET: ContextVar[RunUsageBudget | None] = ContextVar(
    "atlas_active_run_usage_budget", default=None,
)


def current_run_usage_budget() -> RunUsageBudget | None:
    return _ACTIVE_RUN_BUDGET.get()


@contextmanager
def use_run_usage_budget(budget: RunUsageBudget | None):
    token = _ACTIVE_RUN_BUDGET.set(budget)
    try:
        yield
    finally:
        _ACTIVE_RUN_BUDGET.reset(token)


def env_run_usage_budget() -> RunUsageBudget | None:
    """Return a shared budget only when the test harness explicitly opts in."""
    active = current_run_usage_budget()
    if active is not None:
        return active
    try:
        raw_limit = os.environ.get("ATLAS_RUN_INPUT_TOKEN_LIMIT", "").strip()
        limit = int(raw_limit) if raw_limit else None
    except ValueError:
        return None
    if limit is not None and limit <= 0:
        return None
    audit_path = os.environ.get("ATLAS_RUN_USAGE_AUDIT_FILE") or None
    if limit is None and not audit_path:
        return None
    key = f"{os.environ.get('ATLAS_RUN_BUDGET_ID', str(os.getpid()))}:{limit}"
    if audit_path:
        key += f":{audit_path}"
    with _ENV_BUDGETS_LOCK:
        return _ENV_BUDGETS.setdefault(
            key, RunUsageBudget(limit, audit_path, os.environ.get("ATLAS_RUN_BUDGET_ID", key)),
        )


def configured_run_usage_budget() -> RunUsageBudget | None:
    """Create a fresh user cost budget for one run, unless a harness budget is active."""
    existing = env_run_usage_budget()
    if existing is not None:
        return existing
    try:
        from atlas.config import load_user_settings

        limits = load_user_settings().get("run_limits")
        raw_limit = limits.get("max_cost_usd") if isinstance(limits, dict) else None
        cost_limit = Decimal(str(raw_limit)) if raw_limit is not None else None
    except (InvalidOperation, OSError, TypeError, ValueError):
        return None
    if cost_limit is None or not cost_limit.is_finite() or cost_limit <= 0:
        return None
    return RunUsageBudget(None, budget_id=f"user-cost:{os.getpid()}", cost_limit_usd=cost_limit)


class UsageLedger:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = await asyncio.wait_for(
            aiosqlite.connect(str(self.db_path), timeout=_DB_CONNECT_TIMEOUT_S),
            timeout=_DB_INIT_TIMEOUT_S,
        )
        await self._db.execute(f"PRAGMA busy_timeout = {_DB_BUSY_TIMEOUT_MS}")
        try:
            await self._db.execute("PRAGMA journal_mode = WAL")
        except Exception:  # noqa: BLE001 - a read-only test file may reject WAL
            logger.debug("usage.journal_mode_wal_unavailable", exc_info=True)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS usage_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                conversation_id TEXT NOT NULL,
                subtask_id TEXT,
                model TEXT NOT NULL,
                started_at TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cached_input_tokens INTEGER NOT NULL DEFAULT 0,
                cache_write_tokens INTEGER NOT NULL DEFAULT 0,
                est_cost REAL,
                cache_miss_reason TEXT
            )
        """)
        columns = {row[1] async for row in await self._db.execute(
            "PRAGMA table_info(usage_records)")}
        if "cache_miss_reason" not in columns:
            await self._db.execute(
                "ALTER TABLE usage_records ADD COLUMN cache_miss_reason TEXT")
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_usage_started ON usage_records(started_at)")
        for statement in _FACTS_SCHEMA:
            await self._db.execute(statement)
        await self._db.commit()
        # Old installations only have usage_records; prune on every start so a
        # long-dormant database does not resurrect expired facts on first query.
        await self._prune_facts()

    async def _ensure_facts_schema(self) -> None:
        if self._db is None:
            return
        for statement in _FACTS_SCHEMA:
            await self._db.execute(statement)
        await self._db.commit()

    async def _prune_facts(self, *, retention_days: int | None = None) -> None:
        """Idempotent cleanup for legacy facts; model_usage follows its policy."""
        if self._db is None:
            return
        cutoff = _retention_day_cutoff(retention_days)
        try:
            for table in _PRUNED_FACT_TABLES:
                await self._db.execute(
                    f"DELETE FROM {table} WHERE created_at < ?", (cutoff,))
            model_cutoff = _model_retention_cutoff()
            if model_cutoff is not None:
                await self._db.execute(
                    "DELETE FROM model_usage WHERE started_at < ?", (model_cutoff,))
            await self._db.commit()
        except Exception:  # noqa: BLE001 - retention is opportunistic
            logger.warning("usage.fact_prune_failed", exc_info=True)

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    async def record(
        self, *, run_id: str, conversation_id: str, subtask_id: str | None,
        model: str, started_at: str, usage: dict[str, Any],
        price: dict[str, Any] | None = None,
        native_model: str | None = None,
    ) -> None:
        if self._db is None:
            return
        values = {
            "input_tokens": max(0, int(usage.get("input_tokens") or 0)),
            "output_tokens": max(0, int(usage.get("output_tokens") or 0)),
            "cached_input_tokens": max(0, int(usage.get("cached_input_tokens") or 0)),
            "cache_write_tokens": max(0, int(usage.get("cache_write_tokens") or 0)),
        }
        cost = estimate_cost(model, **values, price=price, native_model=native_model)
        await self._db.execute(
            """INSERT INTO usage_records
            (run_id, conversation_id, subtask_id, model, started_at, input_tokens,
             output_tokens, cached_input_tokens, cache_write_tokens, est_cost,
             cache_miss_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, conversation_id, subtask_id, model, started_at,
             values["input_tokens"], values["output_tokens"],
             values["cached_input_tokens"], values["cache_write_tokens"],
             float(cost) if cost is not None else None,
             usage.get("cache_miss_reason") or None),
        )
        await self._db.commit()

    async def record_turn(
        self, *, turn_id: str = "", run_id: str = "", conversation_id: str = "",
        model: str = "", input_tokens: int = 0, output_tokens: int = 0,
        latency_ms: int = 0, status: str = "", created_at: str | None = None,
    ) -> None:
        """Upsert one terminal turn fact; never raises into the kernel."""
        if self._db is None:
            return
        resolved_turn = _clean_text(turn_id) or _clean_text(run_id)
        try:
            await self._db.execute(_TURN_UPSERT, (
                resolved_turn, _clean_text(conversation_id), _clean_text(model),
                _clean_ms(input_tokens), _clean_ms(output_tokens), _clean_ms(latency_ms),
                _clean_text(status), _fact_timestamp(created_at),
            ))
            await self._db.commit()
            await self._prune_facts()
        except Exception:  # noqa: BLE001 - a fact write never fails the caller
            logger.warning("usage.turn_fact_write_failed", exc_info=True)

    async def record_tool(
        self, *, call_id: str = "", turn_id: str = "", tool_name: str = "",
        duration_ms: int = 0, status: str = "", error_kind: str = "",
        created_at: str | None = None,
    ) -> None:
        """Upsert one tool call fact, idempotent per ``call_id``."""
        if self._db is None:
            return
        resolved_call = _clean_text(call_id) or f"tool:{uuid4().hex}"
        try:
            await self._db.execute(_TOOL_UPSERT, (
                resolved_call, _clean_text(turn_id), _clean_text(tool_name),
                _clean_ms(duration_ms), _clean_text(status), _clean_text(error_kind),
                _fact_timestamp(created_at),
            ))
            await self._db.commit()
            await self._prune_facts()
        except Exception:  # noqa: BLE001
            logger.warning("usage.tool_fact_write_failed", exc_info=True)

    async def record_approval(
        self, *, approval_id: str = "", turn_id: str = "", tool_name: str = "",
        decision: str = "", wait_ms: int = 0, created_at: str | None = None,
    ) -> None:
        """Upsert one approval answer fact, idempotent per ``approval_id``."""
        if self._db is None:
            return
        resolved_approval = _clean_text(approval_id) or f"approval:{uuid4().hex}"
        try:
            await self._db.execute(_APPROVAL_UPSERT, (
                resolved_approval, _clean_text(turn_id), _clean_text(tool_name),
                _clean_text(decision), _clean_ms(wait_ms), _fact_timestamp(created_at),
            ))
            await self._db.commit()
            await self._prune_facts()
        except Exception:  # noqa: BLE001
            logger.warning("usage.approval_fact_write_failed", exc_info=True)

    async def record_model_usage(
        self, *, usage_id: str = "", model_usage_id: str = "",
        logical_request_id: str = "", attempt_index: int = 0, session_id: str = "",
        turn_id: str = "", trace_id: str = "", span_id: str = "",
        assistant_message_id: str = "", parent_user_message_id: str = "",
        query_source: str = "conversation", provider_id: str = "", model_id: str = "",
        variant: str = "", agent: str = "", mode: str = "", task_type: str = "",
        status: str = "completed", started_at: str | None = None,
        first_token_at: str | None = None, completed_at: str | None = None,
        duration_ms: int = 0, time_to_first_token_ms: int | None = None,
        finish_reason: str = "", tool_call_count: int = 0, input_tokens: int = 0,
        output_tokens: int = 0, reasoning_tokens: int = 0,
        cache_creation_input_tokens: int = 0, cache_read_input_tokens: int = 0,
        provider_total_tokens: int | None = None, computed_total_tokens: int | None = None,
        retry_count: int = 0, retryable: bool = False, cancelled_by_user: bool = False,
        context_exceeded: bool = False, error_type: str = "", error_code: str = "",
        error_message: str = "", raw_usage: Any = None, provider_metadata: Any = None,
        stage_timings: Any = None, created_at: str | None = None,
    ) -> None:
        """Upsert one canonical per-request fact; never raises into the kernel."""
        if self._db is None:
            return
        normalized_status = _clean_text(status).lower()
        if normalized_status not in _MODEL_USAGE_STATUSES:
            normalized_status = "completed"
        started = _fact_timestamp(started_at)
        first_token = _iso_or_empty(first_token_at)
        completed = _iso_or_empty(completed_at)
        if not completed and normalized_status != "running":
            completed = _fact_timestamp()
        ttft_ms = time_to_first_token_ms
        if ttft_ms is None:
            ttft_ms = _elapsed_ms_between(started, first_token)
        if not first_token and ttft_ms is not None:
            first_token = _first_token_timestamp(started, ttft_ms)
        provider_total = (
            None if provider_total_tokens is None else _clean_ms(provider_total_tokens)
        )
        computed_total = (
            _clean_ms(computed_total_tokens)
            if computed_total_tokens is not None
            else _computed_total_tokens(input_tokens, output_tokens, provider_total)
        )
        resolved_id = _resolve_model_usage_id(
            usage_id or model_usage_id, query_source, logical_request_id, attempt_index,
        )
        try:
            await self._db.execute(_MODEL_USAGE_UPSERT, (
                resolved_id, _clean_text(logical_request_id) or resolved_id,
                max(0, int(attempt_index or 0)), _clean_text(session_id), _clean_text(turn_id),
                _clean_text(trace_id), _clean_text(span_id),
                _clean_text(assistant_message_id), _clean_text(parent_user_message_id),
                _clean_text(query_source) or "conversation", _clean_text(provider_id),
                _clean_text(model_id), _clean_text(variant), _clean_text(agent),
                _clean_text(mode), _clean_text(task_type), normalized_status,
                started, first_token, completed, _clean_ms(duration_ms),
                None if ttft_ms is None else _clean_ms(ttft_ms), _clean_text(finish_reason),
                _clean_ms(tool_call_count), _clean_ms(input_tokens), _clean_ms(output_tokens),
                _clean_ms(reasoning_tokens), _clean_ms(cache_creation_input_tokens),
                _clean_ms(cache_read_input_tokens), provider_total, computed_total,
                _clean_ms(retry_count), _clean_bool(retryable), _clean_bool(cancelled_by_user),
                _clean_bool(context_exceeded), _clean_text(error_type), _clean_text(error_code),
                _clean_text(error_message)[:1200], _json_text(raw_usage),
                _json_text(provider_metadata), _json_text(stage_timings),
                _fact_timestamp(created_at or started),
            ))
            await self._db.commit()
        except Exception:  # noqa: BLE001 - a fact write never fails the caller
            logger.warning("usage.model_usage_write_failed", exc_info=True)

    async def model_usage_rows(
        self, *, days: int | None = 30, model: str | None = None,
        status: str | None = None, limit: int = 200, newest_first: bool = True,
    ) -> list[dict[str, Any]]:
        """Read canonical per-request facts for diagnostics/export (bounded)."""
        if self._db is None:
            return []
        await self._ensure_facts_schema()
        where: list[str] = []
        params: list[Any] = []
        if days is not None and int(days) > 0:
            where.append("substr(started_at, 1, 10) >= ?")
            params.append((datetime.now(UTC) - timedelta(days=max(1, int(days)))).date().isoformat())
        if _clean_text(model):
            where.append("model_id = ?")
            params.append(_clean_text(model))
        if _clean_text(status):
            where.append("status = ?")
            params.append(_clean_text(status).lower())
        sql = "SELECT * FROM model_usage"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY started_at " + ("DESC" if newest_first else "ASC")
        sql += " LIMIT ?"
        params.append(max(1, min(1000, int(limit))))
        async with self._db.execute(sql, params) as cursor:
            rows = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]
        for row in rows:
            for key in ("raw_usage_json", "provider_metadata_json", "ttft_stage_json"):
                try:
                    row[key.removesuffix("_json")] = json.loads(row.get(key) or "{}")
                except (TypeError, ValueError):
                    row[key.removesuffix("_json")] = {}
        return rows

    async def stats(
        self, *, days: int = 7, model: str | None = None,
        now: datetime | None = None, range_key: str = "", time_zone: str = "UTC",
    ) -> dict[str, Any]:
        """App Usage snapshot from canonical model_usage plus turn/tool facts.

        ``range_key='all'`` selects every retained model_usage row. The legacy
        ``days`` argument still defines a relative window and both shapes stay
        present for older clients.
        """
        tz, tz_name = _resolve_time_zone(time_zone)
        requested_range = _clean_text(range_key).lower()
        effective_days = (
            0 if requested_range == "all"
            else 7 if requested_range == "7d"
            else 30 if requested_range == "30d"
            else max(1, int(days or 7))
        )
        if self._db is None:
            return empty_usage_stats(
                effective_days or 7, now=now,
                range_key=requested_range or f"{effective_days or 7}d",
                time_zone=tz_name,
            )
        await self._ensure_facts_schema()
        await self._prune_facts()
        model_filter = _clean_text(model)

        earliest = ""
        if effective_days <= 0:
            for table, column in (("model_usage", "started_at"), ("turn_usage", "created_at")):
                clauses = [f"{column} != ''"]
                params: list[Any] = []
                if table == "model_usage" and model_filter:
                    clauses.append("model_id = ?")
                    params.append(model_filter)
                if table == "turn_usage" and model_filter:
                    clauses.append("model = ?")
                    params.append(model_filter)
                async with self._db.execute(
                    f"SELECT MIN({column}) FROM {table} WHERE "
                    + " AND ".join(clauses), params,
                ) as cursor:
                    row = await cursor.fetchone()
                value = _local_date_key(row[0], tz) if row else ""
                if value and (not earliest or value < earliest):
                    earliest = value
        start, end, dates = _date_range(
            effective_days, now=now, tz=tz, start_date=earliest or None,
        )
        query_end = (datetime.fromisoformat(end).date() + timedelta(days=1)).isoformat()
        query_start = (datetime.fromisoformat(start).date() - timedelta(days=1)).isoformat()

        turn_where = ["substr(created_at, 1, 10) <= ?"]
        turn_params: list[Any] = [query_end]
        if query_start:
            turn_where.append("substr(created_at, 1, 10) >= ?")
            turn_params.append(query_start)
        if model_filter:
            turn_where.append("model = ?")
            turn_params.append(model_filter)
        async with self._db.execute(
            "SELECT turn_id, conversation_id, model, input_tokens, output_tokens, "
            "latency_ms, status, created_at FROM turn_usage WHERE "
            + " AND ".join(turn_where), turn_params,
        ) as cursor:
            turn_rows_all = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]
        turn_rows = [
            row for row in turn_rows_all
            if start <= _local_date_key(row.get("created_at"), tz) <= end
        ]

        model_where = ["substr(started_at, 1, 10) <= ?"]
        model_params: list[Any] = [query_end]
        if query_start:
            model_where.append("substr(started_at, 1, 10) >= ?")
            model_params.append(query_start)
        if model_filter:
            model_where.append("model_id = ?")
            model_params.append(model_filter)
        async with self._db.execute(
            "SELECT * FROM model_usage WHERE " + " AND ".join(model_where)
            + " ORDER BY started_at ASC", model_params,
        ) as cursor:
            model_rows_all = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]
        model_rows_raw = [
            row for row in model_rows_all
            if start <= _local_date_key(row.get("started_at"), tz) <= end
        ]
        for row in model_rows_raw:
            for key in ("raw_usage_json", "provider_metadata_json", "ttft_stage_json"):
                try:
                    row[key.removesuffix("_json")] = json.loads(row.get(key) or "{}")
                except (TypeError, ValueError):
                    row[key.removesuffix("_json")] = {}

        scoped_turn_ids = {str(row.get("turn_id") or "") for row in turn_rows}
        tool_where = ["substr(created_at, 1, 10) <= ?"]
        tool_params: list[Any] = [query_end]
        if query_start:
            tool_where.append("substr(created_at, 1, 10) >= ?")
            tool_params.append(query_start)
        async with self._db.execute(
            "SELECT call_id, turn_id, tool_name, duration_ms, status, error_kind, "
            "created_at FROM tool_usage WHERE " + " AND ".join(tool_where),
            tool_params,
        ) as cursor:
            tool_rows_all = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]
        tool_rows_raw = [
            row for row in tool_rows_all
            if start <= _local_date_key(row.get("created_at"), tz) <= end
            and (not model_filter or str(row.get("turn_id") or "") in scoped_turn_ids)
        ]

        approval_where = ["substr(created_at, 1, 10) <= ?"]
        approval_params: list[Any] = [query_end]
        if query_start:
            approval_where.append("substr(created_at, 1, 10) >= ?")
            approval_params.append(query_start)
        async with self._db.execute(
            "SELECT approval_id, turn_id, tool_name, decision, wait_ms, created_at "
            "FROM approval_usage WHERE " + " AND ".join(approval_where),
            approval_params,
        ) as cursor:
            approval_rows_all = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]
        approval_rows_raw = [
            row for row in approval_rows_all
            if start <= _local_date_key(row.get("created_at"), tz) <= end
            and (not model_filter or str(row.get("turn_id") or "") in scoped_turn_ids)
        ]

        daily_models: dict[str, dict[str, dict[str, Any]]] = {}
        daily_model_requests: dict[str, dict[str, dict[str, Any]]] = {}
        model_totals: dict[str, dict[str, Any]] = {}
        daily_turns: dict[str, int] = {}
        daily_tool_counts: dict[str, int] = {}
        turn_input = turn_output = latency_total = completed_latency = 0
        turn_daily: dict[str, dict[str, int]] = {}
        for row in turn_rows:
            row_input = _clean_ms(row.get("input_tokens"))
            row_output = _clean_ms(row.get("output_tokens"))
            row_model = _clean_text(row.get("model")) or "(unknown)"
            row_date = _local_date_key(row.get("created_at"), tz)
            row_latency = _clean_ms(row.get("latency_ms"))
            turn_input += row_input
            turn_output += row_output
            latency_total += row_latency
            if str(row.get("status") or "") == "completed":
                completed_latency += row_latency
            daily_turns[row_date] = daily_turns.get(row_date, 0) + 1
            bucket = daily_models.setdefault(row_date, {}).setdefault(
                row_model, {"input_tokens": 0, "output_tokens": 0, "turns": 0})
            bucket["input_tokens"] += row_input
            bucket["output_tokens"] += row_output
            bucket["turns"] += 1
            total = model_totals.setdefault(
                row_model, {
                    "input_tokens": 0, "output_tokens": 0, "turns": 0,
                    "requests": 0, "reasoning_tokens": 0,
                    "cache_read_tokens": 0, "cache_write_tokens": 0,
                    "total_tokens": 0, "turn_ids": set(),
                })
            total["input_tokens"] += row_input
            total["output_tokens"] += row_output
            total["turns"] += 1
            if str(row.get("turn_id") or ""):
                total["turn_ids"].add(str(row.get("turn_id")))
            turn_daily.setdefault(row_date, {})
            turn_daily[row_date][row_model] = (
                turn_daily[row_date].get(row_model, 0) + 1)

        has_model_usage = bool(model_rows_raw)
        fallback_model_totals = model_totals
        if has_model_usage:
            # The per-request rows are authoritative; the turn loop only fed
            # the fallback path and per-day turn counts above.
            model_totals = {}
        model_input = model_output = model_reasoning = 0
        model_cache_read = model_cache_write = model_total = 0
        # App Usage "source" = the query_source that asked for the request
        # (conversation/subagent/automation/...). Provider is the endpoint
        # identity. Both are per-request facts, so this breakdown is exact.
        source_totals: dict[str, dict[str, Any]] = {}
        provider_totals: dict[str, dict[str, Any]] = {}
        daily_source_requests: dict[str, dict[str, dict[str, int]]] = {}
        for row in model_rows_raw:
            row_model = _clean_text(row.get("model_id")) or "(unknown)"
            row_date = _local_date_key(row.get("started_at"), tz)
            row_input = _clean_ms(row.get("input_tokens"))
            row_output = _clean_ms(row.get("output_tokens"))
            row_total = _clean_ms(row.get("computed_total_tokens"))
            if not row_total:
                row_total = row_input + row_output
            model_input += row_input
            model_output += row_output
            model_reasoning += _clean_ms(row.get("reasoning_tokens"))
            model_cache_read += _clean_ms(row.get("cache_read_input_tokens"))
            model_cache_write += _clean_ms(row.get("cache_creation_input_tokens"))
            model_total += row_total
            total = model_totals.setdefault(
                row_model, {
                    "input_tokens": 0, "output_tokens": 0, "turns": 0,
                    "requests": 0, "reasoning_tokens": 0,
                    "cache_read_tokens": 0, "cache_write_tokens": 0,
                    "total_tokens": 0, "turn_ids": set(), "errors": 0,
                })
            total["input_tokens"] += row_input
            total["output_tokens"] += row_output
            total["tokens"] = total.get("tokens", 0) + row_total
            total["total_tokens"] += row_total
            total["requests"] += 1
            total["reasoning_tokens"] += _clean_ms(row.get("reasoning_tokens"))
            total["cache_read_tokens"] += _clean_ms(row.get("cache_read_input_tokens"))
            total["cache_write_tokens"] += _clean_ms(row.get("cache_creation_input_tokens"))
            if str(row.get("turn_id") or ""):
                total["turn_ids"].add(str(row.get("turn_id")))
            if str(row.get("status") or "") == "error":
                total["errors"] += 1
            requests = daily_model_requests.setdefault(row_date, {}).setdefault(
                row_model, {"totalTokens": 0, "requests": 0, "input_tokens": 0,
                            "output_tokens": 0})
            requests["totalTokens"] += row_total
            requests["requests"] += 1
            requests["input_tokens"] += row_input
            requests["output_tokens"] += row_output
            row_source = _clean_text(row.get("query_source")) or "conversation"
            row_provider = _clean_text(row.get("provider_id")) or "(unknown)"
            for bucket, name in ((source_totals, row_source), (provider_totals, row_provider)):
                item = bucket.setdefault(name, {
                    "tokens": 0, "input_tokens": 0, "output_tokens": 0,
                    "requests": 0, "errors": 0,
                })
                item["tokens"] += row_total
                item["input_tokens"] += row_input
                item["output_tokens"] += row_output
                item["requests"] += 1
                if str(row.get("status") or "") == "error":
                    item["errors"] += 1
            day_source = daily_source_requests.setdefault(row_date, {}).setdefault(
                row_source, {"totalTokens": 0, "requests": 0})
            day_source["totalTokens"] += row_total
            day_source["requests"] += 1

        if has_model_usage:
            for name, values in fallback_model_totals.items():
                if name not in model_totals:
                    model_totals[name] = values

        for row in tool_rows_raw:
            row_date = _local_date_key(row.get("created_at"), tz)
            daily_tool_counts[row_date] = daily_tool_counts.get(row_date, 0) + 1

        daily: list[dict[str, Any]] = []
        heatmap_daily: dict[str, dict[str, int]] = {}
        for date in dates:
            entries = daily_models.get(date, {})
            rendered_models: dict[str, dict[str, Any]] = {}
            day_input = day_output = day_turns = 0
            day_known_cost = 0.0
            day_unpriced = False
            model_day = daily_model_requests.get(date, {})
            for entry_model in sorted(set(entries) | set(model_day)):
                if has_model_usage and entry_model in model_day:
                    values = model_day[entry_model]
                    input_tokens = values["input_tokens"]
                    output_tokens = values["output_tokens"]
                    tokens = values["totalTokens"]
                    requests = values["requests"]
                    turns = turn_daily.get(date, {}).get(entry_model, 0)
                else:
                    values = entries.get(entry_model, {"input_tokens": 0, "output_tokens": 0, "turns": 0})
                    input_tokens = values["input_tokens"]
                    output_tokens = values["output_tokens"]
                    tokens = input_tokens + output_tokens
                    requests = 0
                    turns = values["turns"]
                cost = _estimate_fact_cost(entry_model, input_tokens, output_tokens)
                rendered_models[entry_model] = {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "tokens": tokens,
                    "turns": turns,
                    "requests": requests,
                    "cost": cost,
                }
                if cost is None:
                    day_unpriced = True
                else:
                    day_known_cost += cost
                day_input += input_tokens
                day_output += output_tokens
                day_turns += turns
            day_tokens = sum(item["tokens"] for item in rendered_models.values())
            daily.append({
                "date": date,
                "models": rendered_models,
                "totals": {
                    "input_tokens": day_input,
                    "output_tokens": day_output,
                    "tokens": day_tokens,
                    "turns": day_turns,
                    "cost": None if day_unpriced else round(day_known_cost, 6),
                },
            })
            heatmap_daily[date] = {
                "totalTokens": day_tokens,
                "turnCount": daily_turns.get(date, 0),
                "toolCallCount": daily_tool_counts.get(date, 0),
            }

        model_rows: list[dict[str, Any]] = []
        total_known_cost = 0.0
        total_unpriced = False
        for entry_model in sorted(
            model_totals, key=lambda name: -int(model_totals[name].get("total_tokens", 0)),
        ):
            values = model_totals[entry_model]
            input_tokens = values["input_tokens"]
            output_tokens = values["output_tokens"]
            tokens = values.get("total_tokens") or input_tokens + output_tokens
            cost = _estimate_fact_cost(
                entry_model, input_tokens, output_tokens)
            if cost is None:
                total_unpriced = True
            else:
                total_known_cost += cost
            model_rows.append({
                "model": entry_model,
                "modelId": entry_model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "tokens": tokens,
                "totalTokens": tokens,
                "turns": values["turns"] or len(values.get("turn_ids") or ()),
                "requests": values["requests"],
                "requestCount": values["requests"],
                "errors": values.get("errors", 0),
                "errorRate": (
                    values.get("errors", 0) / values["requests"]
                    if values["requests"] else 0.0),
                "errorCount": values.get("errors", 0),
                "reasoning_tokens": values["reasoning_tokens"],
                "cache_read_tokens": values["cache_read_tokens"],
                "cache_write_tokens": values["cache_write_tokens"],
                "cost": cost,
            })
        model_total_tokens = sum(int(row["totalTokens"]) for row in model_rows)
        for row in model_rows:
            row["share"] = (
                row["totalTokens"] / model_total_tokens if model_total_tokens else 0.0
            )

        source_rows: list[dict[str, Any]] = []
        for name, values in sorted(
            source_totals.items(), key=lambda pair: (-pair[1]["tokens"], pair[0]),
        ):
            source_rows.append({
                "source": name,
                "tokens": values["tokens"],
                "input_tokens": values["input_tokens"],
                "output_tokens": values["output_tokens"],
                "requests": values["requests"],
                "errors": values["errors"],
                "share": (values["tokens"] / model_total_tokens
                          if model_total_tokens else 0.0),
            })
        provider_rows: list[dict[str, Any]] = []
        for name, values in sorted(
            provider_totals.items(), key=lambda pair: (-pair[1]["tokens"], pair[0]),
        ):
            provider_rows.append({
                "provider": name,
                "tokens": values["tokens"],
                "input_tokens": values["input_tokens"],
                "output_tokens": values["output_tokens"],
                "requests": values["requests"],
                "errors": values["errors"],
                "share": (values["tokens"] / model_total_tokens
                          if model_total_tokens else 0.0),
            })
        daily_source_usage = [
            {
                "date": date,
                "sources": [
                    {"source": source, **values}
                    for source, values in sorted(
                        daily_source_requests.get(date, {}).items(),
                        key=lambda pair: (-pair[1]["totalTokens"], pair[0]),
                    )
                ],
            }
            for date in dates
        ]

        tool_totals: dict[str, dict[str, Any]] = {}
        for row in tool_rows_raw:
            name = str(row.get("tool_name") or "(unknown)")
            item = tool_totals.setdefault(name, {"count": 0, "duration_ms": 0, "errors": 0})
            item["count"] += 1
            item["duration_ms"] += _clean_ms(row.get("duration_ms"))
            if str(row.get("status") or "") != "completed":
                item["errors"] += 1
        tool_rows = []
        for name, item in sorted(
            tool_totals.items(), key=lambda entry: (-entry[1]["count"], entry[0]),
        ):
            count = item["count"]
            duration = item["duration_ms"]
            tool_rows.append({
                "tool_name": name,
                "toolName": name,
                "count": count,
                "callCount": count,
                "duration_ms": duration,
                "avg_duration_ms": round(duration / count) if count else 0,
                "avgDurationMs": round(duration / count) if count else None,
                "errors": item["errors"],
                "errorCount": item["errors"],
                "errorRate": item["errors"] / count if count else 0.0,
            })

        approval_rows: list[dict[str, Any]] = []
        for row in approval_rows_raw:
            decision = str(row.get("decision") or "(unknown)")
            existing = next(
                (item for item in approval_rows if item["decision"] == decision), None)
            if existing is None:
                existing = {"decision": decision, "count": 0, "wait_ms": 0}
                approval_rows.append(existing)
            existing["count"] += 1
            existing["wait_ms"] += _clean_ms(row.get("wait_ms"))
        approval_rows.sort(key=lambda item: (-item["count"], item["decision"]))
        approval_by_decision = {row["decision"]: row["count"] for row in approval_rows}

        summary_tokens = model_total if has_model_usage else turn_input + turn_output
        summary_input = model_input if has_model_usage else turn_input
        summary_output = model_output if has_model_usage else turn_output
        cache_denominator = summary_input if summary_input > 0 else (
            model_cache_read + model_cache_write)
        active_days = sum(
            1 for bucket in heatmap_daily.values() if bucket["totalTokens"] > 0)
        current_streak = longest_streak = 0
        running = 0
        broken = False
        for date in reversed(dates):
            if heatmap_daily.get(date, {}).get("totalTokens", 0) > 0:
                running += 1
                longest_streak = max(longest_streak, running)
                if not broken:
                    current_streak += 1
            else:
                if not broken:
                    broken = True
                running = 0
        session_latency: dict[str, int] = {}
        for row in turn_rows:
            if str(row.get("status") or "") != "completed":
                continue
            conversation = str(row.get("conversation_id") or "")
            session_latency[conversation] = (
                session_latency.get(conversation, 0) + _clean_ms(row.get("latency_ms")))
        ttft = aggregate_ttft(model_rows_raw)
        favorite = model_rows[0] if model_rows else None
        summary = {
            "totalTokens": summary_tokens,
            "inputTokens": summary_input,
            "outputTokens": summary_output,
            "reasoningTokens": model_reasoning,
            "cacheCreationTokens": model_cache_write,
            "cacheReadTokens": model_cache_read,
            "cacheHitRate": (
                model_cache_read / cache_denominator if cache_denominator > 0 else 0.0
            ),
            "totalSessions": len({
                str(row.get("conversation_id") or "") for row in turn_rows
            } - {""}) if turn_rows else len({
                str(row.get("session_id") or "") for row in model_rows_raw
            } - {""}),
            "totalTurns": len(turn_rows) if turn_rows else len({
                (str(row.get("session_id") or ""), str(row.get("turn_id") or ""))
                for row in model_rows_raw
            }),
            "toolCallCount": sum(row["count"] for row in tool_rows),
            "toolErrorRate": (
                sum(row["errors"] for row in tool_rows) / sum(row["count"] for row in tool_rows)
                if sum(row["count"] for row in tool_rows) else 0.0
            ),
            "modelErrorRate": (
                sum(1 for row in model_rows_raw if str(row.get("status")) == "error")
                / len(model_rows_raw) if model_rows_raw else 0.0
            ),
            "modelRequestCount": len(model_rows_raw),
            "avgTimeToFirstTokenMs": ttft["avg_ms"],
            "avgTurnDurationMs": (
                round(completed_latency / max(1, sum(
                    1 for row in turn_rows if str(row.get("status")) == "completed")))
                if any(str(row.get("status")) == "completed" for row in turn_rows) else None
            ),
            "activeDays": active_days,
            "currentStreakDays": current_streak,
            "longestSessionMs": max(session_latency.values(), default=0),
            "longestStreakDays": longest_streak,
            "peakDayTokens": max(
                (bucket["totalTokens"] for bucket in heatmap_daily.values()), default=0),
            "favoriteModel": (
                {
                    "modelId": favorite["modelId"],
                    "totalTokens": favorite["totalTokens"],
                    "share": favorite["share"],
                } if favorite else None
            ),
        }

        daily_model_usage = []
        for index, date in enumerate(dates):
            if has_model_usage:
                model_day = daily_model_requests.get(date, {})
                entries = [
                    {"modelId": model, "totalTokens": values["totalTokens"]}
                    for model, values in model_day.items()
                ]
            else:
                entries = [
                    {"modelId": model, "totalTokens": item["tokens"]}
                    for model, item in (daily[index].get("models") or {}).items()
                ]
            entries.sort(key=lambda item: -int(item["totalTokens"]))
            daily_model_usage.append({"date": date, "models": entries})

        return {
            "source": "agent-db",
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "range": {"days": len(dates), "start": start, "end": end},
            "rangeKey": requested_range or f"{len(dates)}d",
            "timeZone": tz_name,
            "totals": {
                "input_tokens": summary_input,
                "output_tokens": summary_output,
                "tokens": summary_tokens,
                "cost": None if total_unpriced else round(total_known_cost, 6),
                "known_cost": round(total_known_cost, 6),
                "turns": len(turn_rows),
                "tools": sum(row["count"] for row in tool_rows),
                "tool_errors": sum(row["errors"] for row in tool_rows),
                "tool_duration_ms": sum(row["duration_ms"] for row in tool_rows),
                "approvals": sum(row["count"] for row in approval_rows),
                "approval_wait_ms": sum(row["wait_ms"] for row in approval_rows),
                "approvals_allowed": approval_by_decision.get("allowed-once", 0),
                "approvals_rejected": approval_by_decision.get("rejected", 0),
                "avg_turn_latency_ms": (
                    round(latency_total / len(turn_rows)) if turn_rows else 0),
                "requests": len(model_rows_raw),
                "model_errors": sum(
                    1 for row in model_rows_raw if str(row.get("status")) == "error"),
                "avg_ttft_ms": ttft["avg_ms"],
                "cache_read_tokens": model_cache_read,
                "cache_write_tokens": model_cache_write,
                "reasoning_tokens": model_reasoning,
                "active_days": active_days,
                "current_streak_days": current_streak,
                "longest_streak_days": longest_streak,
                "peak_day_tokens": summary["peakDayTokens"],
            },
            "daily": daily,
            "dailyModelUsage": daily_model_usage,
            "dailySourceUsage": daily_source_usage,
            "models": model_rows,
            "sources": source_rows,
            "providers": provider_rows,
            "retention": usage_retention_policy(),
            "tools": tool_rows,
            "summary": summary,
            "heatmap": _build_heatmap(
                dates, heatmap_daily,
                max((bucket["totalTokens"] for bucket in heatmap_daily.values()), default=0),
            ),
            "ttft": ttft,
            "approvals": {
                "by_decision": approval_rows,
                "allowed": approval_by_decision.get("allowed-once", 0),
                "rejected": approval_by_decision.get("rejected", 0),
                "cancelled": approval_by_decision.get("cancelled", 0),
                "unavailable": approval_by_decision.get("unavailable", 0),
                "wait_ms": sum(row["wait_ms"] for row in approval_rows),
            },
        }

    async def models_for_conversation(self, conversation_id: str) -> list[str]:
        """Models that actually served this conversation, most used first."""
        if self._db is None:
            return []
        cursor = await self._db.execute(
            "SELECT model, COUNT(*) AS n FROM usage_records WHERE conversation_id = ? "
            "GROUP BY model ORDER BY n DESC", (conversation_id,))
        rows = await cursor.fetchall()
        return [str(row[0]) for row in rows if row[0]]

    async def query(
        self, *, start: str | None, end: str | None, group_by: str, model: str | None = None,
    ) -> dict[str, Any]:
        if self._db is None:
            return {"rows": [], "totals": _aggregate([])}
        expression = {
            "day": "substr(started_at, 1, 10)",
            "conversation": "conversation_id",
            "model": "model",
        }[group_by]
        where, params = [], []
        if start:
            where.append("started_at >= ?")
            params.append(start)
        if end:
            where.append("started_at < ?")
            params.append(end)
        if model:
            where.append("model = ?")
            params.append(model)
        sql = ("SELECT " + expression
               + " AS grp, run_id, subtask_id, model, input_tokens, output_tokens, "
               + "cached_input_tokens, est_cost, cache_miss_reason FROM usage_records")
        if where:
            sql += " WHERE " + " AND ".join(where)
        async with self._db.execute(sql, params) as cursor:
            records = [dict(zip((col[0] for col in cursor.description), row))
                       async for row in cursor]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for record in records:
            grouped.setdefault(str(record["grp"]), []).append(record)
        rows = []
        for key, items in sorted(grouped.items()):
            row = _aggregate(items)
            # 分组行附带未命中原因：取组内最近一条非空记录（通常同组同轮）。
            reasons = [item.get("cache_miss_reason") for item in items
                       if item.get("cache_miss_reason")]
            row["cache_miss_reason"] = reasons[-1] if reasons else None
            rows.append({"key": key, "label": key, **row})
        return {"rows": rows, "totals": _aggregate(records)}


def _aggregate(items: list[dict[str, Any]]) -> dict[str, Any]:
    input_tokens = sum(int(item.get("input_tokens") or 0) for item in items)
    cached = sum(int(item.get("cached_input_tokens") or 0) for item in items)
    costs = [item.get("est_cost") for item in items]
    known_costs = [float(cost) for cost in costs if cost is not None]
    return {
        "runs": len({(item.get("run_id"), item.get("subtask_id")) for item in items}),
        "input_tokens": input_tokens,
        "output_tokens": sum(int(item.get("output_tokens") or 0) for item in items),
        "cached_input_tokens": cached,
        "cache_hit_rate": round(cached / input_tokens, 4) if input_tokens else None,
        "est_cost": sum(known_costs) if len(known_costs) == len(costs) else None,
        "known_cost": sum(known_costs),
        "unpriced_records": len(costs) - len(known_costs),
    }
