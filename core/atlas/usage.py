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
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from uuid import uuid4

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
_FACT_DB_TIMEOUT_S = 2.0
_FACT_BUSY_TIMEOUT_MS = 1500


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

_FACT_TABLES = ("turn_usage", "tool_usage", "approval_usage")

_FACTS_SCHEMA: tuple[str, ...] = (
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


def _fact_timestamp(value: Any = None) -> str:
    text = _clean_text(value)
    return text or datetime.now(UTC).isoformat(timespec="seconds")


def _retention_day_cutoff(days: int = USAGE_FACT_RETENTION_DAYS) -> str:
    """Oldest allowed ``created_at``; rows before it are pruned."""
    return (
        datetime.now(UTC) - timedelta(days=max(1, int(days)))
    ).isoformat(timespec="seconds")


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
    for statement in _FACTS_SCHEMA:
        connection.execute(statement)
    return connection


def _prune_facts_sqlite(connection: sqlite3.Connection) -> None:
    cutoff = _retention_day_cutoff()
    for table in _FACT_TABLES:
        connection.execute(f"DELETE FROM {table} WHERE created_at < ?", (cutoff,))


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


def _estimate_fact_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    """USD estimate for one grouped fact row; ``None`` when the model is unpriced."""
    estimate = estimate_cost(
        model, input_tokens=max(0, int(input_tokens)),
        output_tokens=max(0, int(output_tokens)),
    )
    return float(estimate) if estimate is not None else None


def empty_usage_stats(days: int = 7, now: datetime | None = None) -> dict[str, Any]:
    """The zero snapshot, used before the ledger exists or an old DB is empty."""
    start, end, dates = _usage_date_window(days, now=now)
    return {
        "source": "agent-db",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "range": {"days": len(dates), "start": start, "end": end},
        "totals": {
            "input_tokens": 0, "output_tokens": 0, "tokens": 0, "cost": 0.0,
            "known_cost": 0.0, "turns": 0, "tools": 0, "tool_errors": 0,
            "tool_duration_ms": 0, "approvals": 0, "approval_wait_ms": 0,
            "approvals_allowed": 0, "approvals_rejected": 0,
            "avg_turn_latency_ms": 0,
        },
        "daily": [{
            "date": date, "models": {},
            "totals": {
                "input_tokens": 0, "output_tokens": 0, "tokens": 0,
                "turns": 0, "cost": 0.0,
            },
        } for date in dates],
        "models": [],
        "tools": [],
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

    async def _prune_facts(self, *, retention_days: int = USAGE_FACT_RETENTION_DAYS) -> None:
        """Idempotent 30-day cleanup; failures are logged, never raised."""
        if self._db is None:
            return
        cutoff = _retention_day_cutoff(retention_days)
        try:
            for table in _FACT_TABLES:
                await self._db.execute(
                    f"DELETE FROM {table} WHERE created_at < ?", (cutoff,))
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

    async def stats(
        self, *, days: int = 7, model: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Snapshot turns, tools and approvals for one short window."""
        if self._db is None:
            return empty_usage_stats(days, now=now)
        await self._ensure_facts_schema()
        await self._prune_facts()
        start, end, dates = _usage_date_window(days, now=now)
        model_filter = _clean_text(model)

        turn_where = ["substr(created_at, 1, 10) >= ?", "substr(created_at, 1, 10) <= ?"]
        turn_params: list[Any] = [start, end]
        if model_filter:
            turn_where.append("model = ?")
            turn_params.append(model_filter)
        turn_sql = (
            "SELECT turn_id, conversation_id, model, input_tokens, output_tokens, "
            "latency_ms, status, created_at FROM turn_usage WHERE "
            + " AND ".join(turn_where)
        )
        async with self._db.execute(turn_sql, turn_params) as cursor:
            turn_rows = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]

        # Tools/approvals inherit a model filter through their parent turn; rows
        # written without a turn id stay visible when no filter is applied.
        scoped_turn_clause = "turn_id IN (SELECT turn_id FROM turn_usage WHERE model = ?)"
        tool_where = ["substr(created_at, 1, 10) >= ?", "substr(created_at, 1, 10) <= ?"]
        tool_params: list[Any] = [start, end]
        if model_filter:
            tool_where.append(scoped_turn_clause)
            tool_params.append(model_filter)
        async with self._db.execute(
            "SELECT tool_name, COUNT(*) AS count, SUM(duration_ms) AS duration_ms, "
            "SUM(CASE WHEN status != 'completed' THEN 1 ELSE 0 END) AS errors "
            "FROM tool_usage WHERE " + " AND ".join(tool_where)
            + " GROUP BY tool_name ORDER BY count DESC, tool_name ASC",
            tool_params,
        ) as cursor:
            raw_tools = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]

        approval_where = ["substr(created_at, 1, 10) >= ?", "substr(created_at, 1, 10) <= ?"]
        approval_params: list[Any] = [start, end]
        if model_filter:
            approval_where.append(scoped_turn_clause)
            approval_params.append(model_filter)
        async with self._db.execute(
            "SELECT decision, COUNT(*) AS count, SUM(wait_ms) AS wait_ms "
            "FROM approval_usage WHERE " + " AND ".join(approval_where)
            + " GROUP BY decision ORDER BY count DESC, decision ASC",
            approval_params,
        ) as cursor:
            raw_approvals = [
                dict(zip((column[0] for column in cursor.description), row))
                async for row in cursor
            ]

        daily_models: dict[str, dict[str, dict[str, Any]]] = {}
        model_totals: dict[str, dict[str, Any]] = {}
        turn_input = turn_output = latency_total = 0
        for row in turn_rows:
            row_input = _clean_ms(row.get("input_tokens"))
            row_output = _clean_ms(row.get("output_tokens"))
            row_model = _clean_text(row.get("model")) or "(unknown)"
            row_date = str(row.get("created_at") or "")[:10]
            turn_input += row_input
            turn_output += row_output
            latency_total += _clean_ms(row.get("latency_ms"))
            bucket = daily_models.setdefault(row_date, {}).setdefault(
                row_model, {"input_tokens": 0, "output_tokens": 0, "turns": 0})
            bucket["input_tokens"] += row_input
            bucket["output_tokens"] += row_output
            bucket["turns"] += 1
            total = model_totals.setdefault(
                row_model, {"input_tokens": 0, "output_tokens": 0, "turns": 0})
            total["input_tokens"] += row_input
            total["output_tokens"] += row_output
            total["turns"] += 1

        daily: list[dict[str, Any]] = []
        for date in dates:
            entries = daily_models.get(date, {})
            day_input = day_output = 0
            day_turns = 0
            day_known_cost = 0.0
            day_unpriced = False
            rendered_models: dict[str, dict[str, Any]] = {}
            for entry_model in sorted(entries):
                values = entries[entry_model]
                cost = _estimate_fact_cost(
                    entry_model, values["input_tokens"], values["output_tokens"])
                rendered = {
                    "input_tokens": values["input_tokens"],
                    "output_tokens": values["output_tokens"],
                    "tokens": values["input_tokens"] + values["output_tokens"],
                    "turns": values["turns"],
                    "cost": cost,
                }
                if cost is None:
                    day_unpriced = True
                else:
                    day_known_cost += cost
                rendered_models[entry_model] = rendered
                day_input += values["input_tokens"]
                day_output += values["output_tokens"]
                day_turns += values["turns"]
            daily.append({
                "date": date,
                "models": rendered_models,
                "totals": {
                    "input_tokens": day_input,
                    "output_tokens": day_output,
                    "tokens": day_input + day_output,
                    "turns": day_turns,
                    "cost": None if day_unpriced else round(day_known_cost, 6),
                },
            })

        model_rows: list[dict[str, Any]] = []
        total_known_cost = 0.0
        total_unpriced = False
        for entry_model in sorted(
            model_totals, key=lambda name: -(model_totals[name]["input_tokens"]
                                           + model_totals[name]["output_tokens"]),
        ):
            values = model_totals[entry_model]
            cost = _estimate_fact_cost(
                entry_model, values["input_tokens"], values["output_tokens"])
            if cost is None:
                total_unpriced = True
            else:
                total_known_cost += cost
            model_rows.append({
                "model": entry_model,
                "input_tokens": values["input_tokens"],
                "output_tokens": values["output_tokens"],
                "tokens": values["input_tokens"] + values["output_tokens"],
                "turns": values["turns"],
                "cost": cost,
            })

        tool_rows = []
        for row in raw_tools:
            count = int(row.get("count") or 0)
            duration = _clean_ms(row.get("duration_ms"))
            tool_rows.append({
                "tool_name": str(row.get("tool_name") or "(unknown)"),
                "count": count,
                "duration_ms": duration,
                "avg_duration_ms": round(duration / count) if count else 0,
                "errors": int(row.get("errors") or 0),
            })

        approval_rows = [{
            "decision": str(row.get("decision") or "(unknown)"),
            "count": int(row.get("count") or 0),
            "wait_ms": _clean_ms(row.get("wait_ms")),
        } for row in raw_approvals]
        approval_by_decision = {row["decision"]: row["count"] for row in approval_rows}

        return {
            "source": "agent-db",
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "range": {"days": len(dates), "start": start, "end": end},
            "totals": {
                "input_tokens": turn_input,
                "output_tokens": turn_output,
                "tokens": turn_input + turn_output,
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
            },
            "daily": daily,
            "models": model_rows,
            "tools": tool_rows,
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
