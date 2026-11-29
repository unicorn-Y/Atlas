"""Startup, session and tool performance metrics with slow-operation alerts.

Two local sources feed one report:

* ``perf_events`` (this module's SQLite store) receives explicit samples from
  the desktop/main process: startup phases, UI long tasks, network failures and
  agent/tool timing that the Python facts already cover are still accepted so a
  single ingestion path exists.
* The canonical usage-fact tables (``turn_usage``, ``tool_usage``,
  ``model_usage``) are read read-only for session/tool/model durations and
  status. When those tables are absent the report falls back to the recorded
  events and says so instead of inventing numbers.

Percentiles, error rates and slow-operation alerts are deterministic for a
given window and ``now``. Alerts are a projection, not a second durable store:
:mod:`atlas.diagnostic_alerts` remains the one durable alert log.

The diagnostic panel shape (``panel.cards``/``panel.alerts``) is what the
Diagnostics screen renders; nothing here calls the network.
"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 365
DEFAULT_RETENTION_DAYS = 30
MAX_BATCH_EVENTS = 1000
MAX_EVENT_DETAIL_BYTES = 8 * 1024
MAX_FACT_ROWS = 200_000

EVENT_KINDS = frozenset(
    {
        "startup",
        "session",
        "tool",
        "model",
        "error",
        "resource",
        "network",
        "ui",
    }
)
EVENT_STATUSES = frozenset({"ok", "error", "cancelled", "timeout", "degraded"})

DEFAULT_THRESHOLDS: dict[str, float] = {
    "startupMs": 8_000,
    "sessionMs": 120_000,
    "toolMs": 30_000,
    "modelMs": 60_000,
    "uiMs": 1_000,
    "errorRate": 0.05,
    "toolErrorRate": 0.10,
}

_SEVERITY_ORDER = {"ok": 0, "info": 1, "warning": 2, "critical": 3}
_WRITE_LOCK = threading.RLock()


class PerformanceStoreError(RuntimeError):
    """The performance store cannot be read or written."""


def default_db_path() -> Path:
    from atlas.config import get_config

    return Path(get_config().db_path).expanduser().parent / "performance.sqlite3"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="milliseconds")


def _event_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "").strip()
    if kind not in EVENT_KINDS:
        raise ValueError(f"unsupported performance event kind: {kind!r}")
    name = str(raw.get("name") or "").strip()[:200]
    status = str(raw.get("status") or "ok").strip().lower()
    # Fact tables spell success/failure as completed/failed; one store accepts
    # those aliases so the same producer code can feed both shapes.
    status = {"completed": "ok", "success": "ok", "failed": "error", "failure": "error"}.get(
        status, status
    )
    if status not in EVENT_STATUSES:
        raise ValueError(f"unsupported performance event status: {status!r}")
    duration = raw.get("durationMs", raw.get("duration_ms"))
    if duration is not None:
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            raise ValueError("durationMs must be a number")
        duration = int(duration)
        if duration < 0 or duration > 86_400_000:
            raise ValueError("durationMs out of range")
    occurred = raw.get("occurredAt", raw.get("occurred_at"))
    timestamp = _iso(datetime.now(UTC))
    if occurred not in (None, ""):
        try:
            timestamp = _iso(datetime.fromisoformat(str(occurred).replace("Z", "+00:00")))
        except ValueError as exc:
            raise ValueError(f"invalid occurredAt: {occurred!r}") from exc
    detail = raw.get("detail") if isinstance(raw.get("detail"), Mapping) else {}
    encoded = json.dumps(detail, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > MAX_EVENT_DETAIL_BYTES:
        raise ValueError("performance event detail is too large")
    return {
        "id": str(raw.get("id") or uuid4().hex),
        "occurred_at": timestamp,
        "kind": kind,
        "name": name,
        "duration_ms": duration,
        "status": status,
        "session_id": str(raw.get("sessionId", raw.get("session_id")) or "")[:200],
        "source": str(raw.get("source") or "")[:100],
        "detail_json": encoded,
    }


class PerformanceStore:
    """Durable, bounded performance-event store (one short connection per write)."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path).expanduser() if db_path is not None else default_db_path()

    def _connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        if read_only:
            uri = f"file:{self.db_path.as_posix()}?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=2.0)
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(str(self.db_path), timeout=2.0)
            connection.execute("PRAGMA busy_timeout = 1500")
            try:
                connection.execute("PRAGMA journal_mode = WAL")
            except sqlite3.Error:
                pass
        connection.row_factory = sqlite3.Row
        return connection

    def _ensure_schema(self, connection: sqlite3.Connection) -> None:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS perf_events (
                id TEXT PRIMARY KEY,
                occurred_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                duration_ms INTEGER,
                status TEXT NOT NULL DEFAULT 'ok',
                session_id TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                detail_json TEXT NOT NULL DEFAULT '{}'
            )
        """)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_perf_events_time ON perf_events(occurred_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_perf_events_kind_time ON perf_events(kind, occurred_at)"
        )

    def record(self, events: Iterable[Mapping[str, Any]]) -> int:
        rows = [_event_row(event) for event in events]
        if not rows:
            return 0
        if len(rows) > MAX_BATCH_EVENTS:
            raise ValueError(f"at most {MAX_BATCH_EVENTS} events per batch")
        with _WRITE_LOCK:
            try:
                connection = self._connect()
                try:
                    self._ensure_schema(connection)
                    connection.executemany(
                        "INSERT OR REPLACE INTO perf_events ("
                        "id, occurred_at, kind, name, duration_ms, status, "
                        "session_id, source, detail_json"
                        ") VALUES ("
                        ":id, :occurred_at, :kind, :name, :duration_ms, :status, "
                        ":session_id, :source, :detail_json"
                        ")",
                        rows,
                    )
                    self._prune(connection, DEFAULT_RETENTION_DAYS)
                    connection.commit()
                finally:
                    connection.close()
            except sqlite3.Error as exc:
                raise PerformanceStoreError(f"performance store write failed: {exc}") from exc
        return len(rows)

    def _prune(self, connection: sqlite3.Connection, retention_days: int) -> None:
        cutoff = _iso(datetime.now(UTC) - timedelta(days=max(1, retention_days)))
        connection.execute("DELETE FROM perf_events WHERE occurred_at < ?", (cutoff,))

    def events(
        self,
        *,
        days: int = DEFAULT_WINDOW_DAYS,
        kinds: Sequence[str] | None = None,
        limit: int = MAX_FACT_ROWS,
    ) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        cutoff = _iso(datetime.now(UTC) - timedelta(days=max(1, days)))
        clauses = ["occurred_at >= ?"]
        params: list[Any] = [cutoff]
        if kinds:
            placeholders = ",".join("?" for _ in kinds)
            clauses.append(f"kind IN ({placeholders})")
            params.extend(str(kind) for kind in kinds)
        params.append(max(1, min(limit, MAX_FACT_ROWS)))
        try:
            connection = self._connect(read_only=True)
            try:
                self._ensure_schema(connection)
                cursor = connection.execute(
                    "SELECT id, occurred_at, kind, name, duration_ms, status, "
                    "session_id, source, detail_json FROM perf_events WHERE "
                    + " AND ".join(clauses)
                    + " ORDER BY occurred_at DESC LIMIT ?",
                    params,
                )
                rows = []
                for row in cursor.fetchall():
                    item = dict(row)
                    try:
                        item["detail"] = json.loads(item.pop("detail_json") or "{}")
                    except (TypeError, ValueError):
                        item["detail"] = {}
                    rows.append(item)
                return rows
            finally:
                connection.close()
        except sqlite3.Error:
            return []


# ---------------------------------------------------------------------------
# Percentiles and fact-table reads
# ---------------------------------------------------------------------------


def percentile(values: Sequence[int | float], fraction: float) -> int | None:
    samples = sorted(
        int(value) for value in values if isinstance(value, (int, float)) and value >= 0
    )
    if not samples:
        return None
    index = min(len(samples) - 1, max(0, math.ceil(fraction * len(samples)) - 1))
    return samples[index]


def _summary(values: Sequence[int], *, slow: int | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {
        "count": len(values),
        "avg": round(sum(values) / len(values)) if values else None,
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "max": max(values) if values else None,
    }
    if slow is not None:
        result["slowCount"] = sum(1 for value in values if value > slow)
    return result


def _fact_rows(db_path: Path, sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
    if not db_path.exists():
        return []
    uri = f"file:{db_path.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    except sqlite3.Error:
        return []
    connection.row_factory = sqlite3.Row
    try:
        cursor = connection.execute(sql, params)
        return [dict(row) for row in cursor.fetchmany(MAX_FACT_ROWS)]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def _facts_metrics(db_path: Path, days: int) -> dict[str, Any]:
    start_date = (datetime.now(UTC) - timedelta(days=max(1, days))).date().isoformat()
    sessions = _fact_rows(
        db_path,
        "SELECT latency_ms, status, model, conversation_id FROM turn_usage "
        "WHERE substr(created_at, 1, 10) >= ? AND latency_ms > 0",
        (start_date,),
    )
    tools = _fact_rows(
        db_path,
        "SELECT duration_ms, status, tool_name FROM tool_usage "
        "WHERE substr(created_at, 1, 10) >= ?",
        (start_date,),
    )
    models = _fact_rows(
        db_path,
        "SELECT duration_ms, status, model_id FROM model_usage "
        "WHERE substr(started_at, 1, 10) >= ? AND duration_ms > 0",
        (start_date,),
    )
    session_latencies = [int(row.get("latency_ms") or 0) for row in sessions]
    completed_sessions = [
        int(row.get("latency_ms") or 0)
        for row in sessions
        if str(row.get("status") or "") == "completed"
    ]
    tool_durations = [int(row.get("duration_ms") or 0) for row in tools]
    model_durations = [int(row.get("duration_ms") or 0) for row in models]

    by_tool: dict[str, dict[str, int]] = {}
    for row in tools:
        name = str(row.get("tool_name") or "(unknown)")
        item = by_tool.setdefault(name, {"calls": 0, "errors": 0, "duration": 0})
        item["calls"] += 1
        item["duration"] += int(row.get("duration_ms") or 0)
        if str(row.get("status") or "") != "completed":
            item["errors"] += 1
    tool_rows = sorted(
        (
            {
                "tool": name,
                "calls": item["calls"],
                "errors": item["errors"],
                "errorRate": item["errors"] / item["calls"] if item["calls"] else 0.0,
                "avgMs": round(item["duration"] / item["calls"]) if item["calls"] else None,
            }
            for name, item in by_tool.items()
        ),
        key=lambda row: (-row["calls"], row["tool"]),
    )

    by_model: dict[str, dict[str, int]] = {}
    for row in models:
        name = str(row.get("model_id") or "(unknown)")
        item = by_model.setdefault(name, {"requests": 0, "errors": 0, "duration": 0})
        item["requests"] += 1
        item["duration"] += int(row.get("duration_ms") or 0)
        if str(row.get("status") or "") == "error":
            item["errors"] += 1
    model_rows = sorted(
        (
            {
                "model": name,
                "requests": item["requests"],
                "errors": item["errors"],
                "errorRate": item["errors"] / item["requests"] if item["requests"] else 0.0,
                "avgMs": round(item["duration"] / item["requests"]) if item["requests"] else None,
            }
            for name, item in by_model.items()
        ),
        key=lambda row: (-row["requests"], row["model"]),
    )

    session_errors = sum(
        1 for row in sessions if str(row.get("status") or "") not in {"completed", ""}
    )
    tool_errors = sum(1 for row in tools if str(row.get("status") or "") != "completed")
    model_errors = sum(1 for row in models if str(row.get("status") or "") == "error")
    return {
        "available": bool(sessions or tools or models),
        "sessions": {
            **_summary(session_latencies),
            "completed": _summary(completed_sessions),
            "errors": session_errors,
            "errorRate": session_errors / len(sessions) if sessions else 0.0,
        },
        "tools": {
            **_summary(tool_durations),
            "errors": tool_errors,
            "errorRate": tool_errors / len(tools) if tools else 0.0,
            "byTool": tool_rows[:50],
        },
        "models": {
            **_summary(model_durations),
            "errors": model_errors,
            "errorRate": model_errors / len(models) if models else 0.0,
            "byModel": model_rows[:50],
        },
        "samples": {
            "sessions": len(sessions),
            "tools": len(tools),
            "models": len(models),
        },
    }


# ---------------------------------------------------------------------------
# Report and diagnostic panel
# ---------------------------------------------------------------------------


def _thresholds(overrides: Mapping[str, Any] | None) -> dict[str, float]:
    result = dict(DEFAULT_THRESHOLDS)
    for key, value in (overrides or {}).items():
        if (
            key in result
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            result[key] = float(value)
    return result


def _event_groups(events: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        groups.setdefault(str(event.get("kind")), []).append(dict(event))
    return groups


def _panel_status(alerts: Sequence[Mapping[str, Any]], has_metrics: bool) -> str:
    if not has_metrics:
        return "unknown"
    worst = max((_SEVERITY_ORDER.get(str(alert.get("severity")), 0) for alert in alerts), default=0)
    return (
        "critical"
        if worst >= _SEVERITY_ORDER["critical"]
        else ("degraded" if worst >= _SEVERITY_ORDER["warning"] else "ok")
    )


def _card(
    card_id: str,
    label: str,
    summary: Mapping[str, Any],
    *,
    unit: str,
    threshold: float | None,
    status: str,
) -> dict[str, Any]:
    return {
        "id": card_id,
        "label": label,
        "unit": unit,
        "value": summary.get("p95"),
        "p50": summary.get("p50"),
        "p95": summary.get("p95"),
        "max": summary.get("max"),
        "samples": summary.get("count", 0),
        "threshold": threshold,
        "status": status,
    }


def performance_report(
    *,
    perf_db: str | Path | None = None,
    facts_db: str | Path | None = None,
    days: int = DEFAULT_WINDOW_DAYS,
    now: float | None = None,
    thresholds: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one deterministic performance snapshot and diagnostic panel."""
    limits = _thresholds(thresholds)
    days = max(1, min(MAX_WINDOW_DAYS, int(days)))
    generated_at = float(now if now is not None else time.time())
    store = PerformanceStore(perf_db)
    events = store.events(days=days)
    groups = _event_groups(events)

    if facts_db is None:
        try:
            from atlas.usage import usage_fact_db_path

            facts_db = usage_fact_db_path()
        except Exception:  # noqa: BLE001 - a missing config must not break diagnostics
            facts_db = None
    facts = (
        _facts_metrics(Path(facts_db), days)
        if facts_db is not None
        else {
            "available": False,
            "sessions": _summary([]),
            "tools": _summary([]),
            "models": _summary([]),
        }
    )

    def _event_durations(kind: str) -> list[int]:
        return [
            int(event.get("duration_ms") or 0)
            for event in groups.get(kind, [])
            if event.get("duration_ms") is not None
        ]

    startup_events = _event_durations("startup")
    ui_events = _event_durations("ui")
    startup = _summary(startup_events, slow=int(limits["startupMs"]))
    ui = _summary(ui_events, slow=int(limits["uiMs"]))

    # Session/tool/model durations: canonical facts win; recorded events are a
    # documented fallback when the fact tables are empty on this installation.
    sessions = (
        facts.get("sessions") if facts.get("available") else _summary(_event_durations("session"))
    )
    tools = facts.get("tools") if facts.get("available") else _summary(_event_durations("tool"))
    models = facts.get("models") if facts.get("available") else _summary(_event_durations("model"))
    if not facts.get("available"):
        sessions = {**_summary(_event_durations("session")), "errors": 0, "errorRate": 0.0}
        tools = {**_summary(_event_durations("tool")), "errors": 0, "errorRate": 0.0}
        models = {**_summary(_event_durations("model")), "errors": 0, "errorRate": 0.0}

    error_events = groups.get("error", [])
    network_events = groups.get("network", [])
    resource_events = groups.get("resource", [])

    alerts: list[dict[str, Any]] = []

    def _add(
        alert_id: str,
        severity: str,
        title: str,
        detail: str,
        value: Any,
        threshold: Any,
        **extra: Any,
    ) -> None:
        alerts.append(
            {
                "id": alert_id,
                "severity": severity,
                "title": title,
                "detail": detail,
                "value": value,
                "threshold": threshold,
                **extra,
            }
        )

    if startup["count"] and startup["p95"] is not None and startup["p95"] > limits["startupMs"]:
        _add(
            "startup-slow",
            "warning",
            "启动耗时偏高",
            f"启动 P95 {startup['p95']}ms，超过 {int(limits['startupMs'])}ms",
            startup["p95"],
            int(limits["startupMs"]),
            metric="startupMs",
        )
    if (
        sessions.get("count")
        and sessions.get("p95") is not None
        and sessions["p95"] > limits["sessionMs"]
    ):
        _add(
            "session-slow",
            "warning",
            "会话耗时偏高",
            f"会话 P95 {sessions['p95']}ms，超过 {int(limits['sessionMs'])}ms",
            sessions["p95"],
            int(limits["sessionMs"]),
            metric="sessionMs",
        )
    if tools.get("count") and tools.get("p95") is not None and tools["p95"] > limits["toolMs"]:
        _add(
            "tool-slow",
            "warning",
            "工具耗时偏高",
            f"工具调用 P95 {tools['p95']}ms，超过 {int(limits['toolMs'])}ms",
            tools["p95"],
            int(limits["toolMs"]),
            metric="toolMs",
        )
    if models.get("count") and models.get("p95") is not None and models["p95"] > limits["modelMs"]:
        _add(
            "model-slow",
            "warning",
            "模型请求耗时偏高",
            f"模型请求 P95 {models['p95']}ms，超过 {int(limits['modelMs'])}ms",
            models["p95"],
            int(limits["modelMs"]),
            metric="modelMs",
        )
    if ui["count"] and ui["p95"] is not None and ui["p95"] > limits["uiMs"]:
        _add(
            "ui-slow",
            "warning",
            "界面长任务",
            f"长任务 P95 {ui['p95']}ms，超过 {int(limits['uiMs'])}ms",
            ui["p95"],
            int(limits["uiMs"]),
            metric="uiMs",
        )

    startup_rows = groups.get("startup", [])
    startup_errors = sum(
        1 for event in startup_rows if str(event.get("status")) in {"error", "timeout"}
    )
    total_outcomes = (
        sum(int(part.get("count") or 0) for part in (sessions, tools, models))
        + len(startup_rows)
        + len(error_events)
    )
    total_errors = (
        sum(int(part.get("errors") or 0) for part in (sessions, tools, models))
        + startup_errors
        + len(error_events)
    )
    if startup_errors:
        _add(
            "startup-failed",
            "critical",
            "启动组件失败",
            f"窗口内 {startup_errors} 个启动阶段/组件失败",
            startup_errors,
            1,
            metric="startupErrors",
        )
    error_rate = total_errors / total_outcomes if total_outcomes else 0.0
    if total_outcomes and error_rate > limits["errorRate"]:
        _add(
            "error-rate",
            "critical" if error_rate > limits["errorRate"] * 2 else "warning",
            "错误率偏高",
            f"{total_errors}/{total_outcomes} 次操作失败",
            round(error_rate, 4),
            limits["errorRate"],
            metric="errorRate",
        )
    for row in tools.get("byTool", []) if isinstance(tools.get("byTool"), list) else []:
        if row.get("calls", 0) >= 3 and row.get("errorRate", 0.0) > limits["toolErrorRate"]:
            _add(
                f"tool-error:{row['tool']}",
                "warning",
                f"工具 {row['tool']} 错误率偏高",
                f"{row['errors']}/{row['calls']} 次调用失败",
                round(row["errorRate"], 4),
                limits["toolErrorRate"],
                metric="toolErrorRate",
            )
    if len(error_events) >= 3:
        _add(
            "recorded-errors",
            "warning",
            "记录到多个错误事件",
            f"窗口内有 {len(error_events)} 条错误事件",
            len(error_events),
            3,
        )

    slow_operations: list[dict[str, Any]] = []
    individual_thresholds = {
        "startup": limits["startupMs"],
        "session": limits["sessionMs"],
        "tool": limits["toolMs"],
        "model": limits["modelMs"],
        "ui": limits["uiMs"],
    }
    for event in events:
        duration = event.get("duration_ms")
        threshold = individual_thresholds.get(str(event.get("kind")))
        if threshold is None or duration is None or int(duration) <= threshold:
            continue
        slow_operations.append(
            {
                "kind": event.get("kind"),
                "name": event.get("name") or "(unnamed)",
                "durationMs": int(duration),
                "thresholdMs": int(threshold),
                "status": event.get("status"),
                "sessionId": event.get("session_id") or "",
                "occurredAt": event.get("occurred_at"),
            }
        )
    slow_operations.sort(key=lambda row: -row["durationMs"])
    slow_operations = slow_operations[:20]
    if slow_operations:
        alerts.append(
            {
                "id": "slow-operations",
                "severity": "warning",
                "title": "存在慢操作",
                "detail": f"窗口内 {len(slow_operations)} 个操作超过单项阈值",
                "value": len(slow_operations),
                "threshold": 1,
                "metric": "slowOperations",
            }
        )

    startup_status = (
        "ok"
        if startup["count"] and startup["p95"] <= limits["startupMs"]
        else ("degraded" if startup["count"] else "unknown")
    )
    cards = [
        _card(
            "startup",
            "启动耗时",
            startup,
            unit="ms",
            threshold=limits["startupMs"],
            status=startup_status,
        ),
        _card(
            "session",
            "会话耗时",
            sessions,
            unit="ms",
            threshold=limits["sessionMs"],
            status="ok"
            if sessions.get("count") and sessions.get("p95", 0) <= limits["sessionMs"]
            else ("degraded" if sessions.get("count") else "unknown"),
        ),
        _card(
            "tool",
            "工具耗时",
            tools,
            unit="ms",
            threshold=limits["toolMs"],
            status="ok"
            if tools.get("count") and tools.get("p95", 0) <= limits["toolMs"]
            else ("degraded" if tools.get("count") else "unknown"),
        ),
        _card(
            "model",
            "模型耗时",
            models,
            unit="ms",
            threshold=limits["modelMs"],
            status="ok"
            if models.get("count") and models.get("p95", 0) <= limits["modelMs"]
            else ("degraded" if models.get("count") else "unknown"),
        ),
        {
            "id": "errors",
            "label": "错误率",
            "unit": "ratio",
            "value": round(error_rate, 4),
            "threshold": limits["errorRate"],
            "samples": total_outcomes,
            "status": (
                "ok" if not total_outcomes or error_rate <= limits["errorRate"] else "degraded"
            ),
        },
        {
            "id": "slowOperations",
            "label": "慢操作",
            "unit": "count",
            "value": len(slow_operations),
            "threshold": 0,
            "samples": len(events),
            "status": "ok" if not slow_operations else "degraded",
        },
    ]
    has_metrics = bool(startup["count"] or total_outcomes or len(events))
    return {
        "available": has_metrics or bool(facts.get("available")),
        "generated_at": _iso(datetime.fromtimestamp(generated_at, UTC)),
        "window": {
            "days": days,
            "start": _iso(datetime.fromtimestamp(generated_at, UTC) - timedelta(days=days)),
            "end": _iso(datetime.fromtimestamp(generated_at, UTC)),
        },
        "thresholds": limits,
        "sources": {
            "events": len(events),
            "facts": str(facts_db) if facts_db is not None else None,
            "factsAvailable": bool(facts.get("available")),
        },
        "startup": startup,
        "ui": ui,
        "sessions": sessions,
        "tools": tools,
        "models": models,
        "errors": {
            "recorded": len(error_events),
            "total": total_errors,
            "outcomes": total_outcomes,
            "rate": round(error_rate, 4),
            "networkEvents": len(network_events),
            "resourceEvents": len(resource_events),
        },
        "slowOperations": slow_operations,
        "alerts": alerts,
        "panel": {
            "status": _panel_status(alerts, has_metrics),
            "generatedAt": _iso(datetime.fromtimestamp(generated_at, UTC)),
            "windowDays": days,
            "cards": cards,
            "alerts": alerts,
            "slowOperations": slow_operations,
        },
    }
