"""Local health monitor: store, storage latch, activity recency, tool error rate.

The report is read-only and honest about absence: a component either has a
status with numeric evidence or says why it could not be measured. Overall
status is the worst component — ``unavailable`` (store cannot be read or the
storage latch reports corruption), ``degraded`` (a measurable signal is poor),
or ``ok``.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from atlas.observability.metrics import (
    DEFAULT_WINDOW_DAYS,
    ObservabilityStoreError,
    snapshot_metrics,
    store_probe,
)

_ACTIVITY_OK_DAYS = 7.0
_ACTIVITY_DEGRADED_DAYS = 30.0
_ERROR_RATE_DEGRADED = 0.20
_SECONDS_PER_DAY = 86_400.0
_STATUS_ORDER = {"ok": 0, "degraded": 1, "unavailable": 2}


def health_report(
    source: str | Path | Any,
    *,
    window_days: int | None = DEFAULT_WINDOW_DAYS,
    now: float | None = None,
) -> dict[str, Any]:
    """Combine storage, database, activity and error signals into one report."""
    generated_at = float(now if now is not None else time.time())
    probe = store_probe(source)
    storage = _storage_component(probe)
    database, snapshot = _database_component(source, window_days, generated_at)
    activity = _activity_component(snapshot, generated_at)
    errors = _error_component(snapshot)
    components = {
        "storage": storage,
        "database": database,
        "activity": activity,
        "errors": errors,
    }
    status = max(
        (component["status"] for component in components.values()),
        key=lambda value: _STATUS_ORDER.get(value, 2),
    )
    return {
        "status": status,
        "generated_at": generated_at,
        "window": snapshot.get("window") if snapshot else {"days": window_days},
        "store": probe,
        "components": components,
        "summary": {
            "sessions": int((snapshot or {}).get("totals", {}).get("sessions") or 0),
            "messages": int((snapshot or {}).get("totals", {}).get("messages") or 0),
            "cost_usd": float((snapshot or {}).get("totals", {}).get("cost_usd") or 0.0),
            "tool_error_rate": (snapshot or {}).get("tools", {}).get("error_rate"),
        },
    }


def _component(status: str, detail: str, metrics: dict[str, Any]) -> dict[str, Any]:
    return {"status": status, "detail": detail, "metrics": metrics}


def _storage_component(probe: dict[str, Any]) -> dict[str, Any]:
    if not probe["exists"]:
        return _component("unavailable", "会话数据库文件不存在", {
            "size_bytes": None, "journal_mode": None,
        })
    metrics = {
        "size_bytes": probe["size_bytes"],
        "journal_mode": probe["journal_mode"],
    }
    try:
        from atlas.engine.state.atlas_state_health import storage_corrupt_reason, storage_state

        state = storage_state(str(probe["db_path"]))
        reason = storage_corrupt_reason(str(probe["db_path"]))
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        metrics["latch_state"] = None
        return _component(
            "degraded", f"存储健康状态不可读: {type(exc).__name__}", metrics,
        )
    metrics["latch_state"] = state
    if state == "corrupt":
        return _component("unavailable", reason or "会话数据库已被标记为损坏", metrics)
    if not probe["readable"]:
        return _component("unavailable", probe["error"] or "会话数据库不可读", metrics)
    return _component("ok", "会话数据库可读", metrics)


def _database_component(
    source: str | Path | Any, window_days: int | None, generated_at: float,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    try:
        snapshot = snapshot_metrics(source, window_days=window_days, now=generated_at)
    except ObservabilityStoreError as exc:
        return _component("unavailable", str(exc), {}), None
    totals = snapshot.get("totals") or {}
    return _component("ok", "指标快照可用", {
        "sessions": int(totals.get("sessions") or 0),
        "messages": int(totals.get("messages") or 0),
        "schema_present": bool(snapshot.get("source", {}).get("schema_present")),
    }), snapshot


def _activity_component(snapshot: dict[str, Any] | None, generated_at: float) -> dict[str, Any]:
    totals = (snapshot or {}).get("totals") or {}
    last_activity = totals.get("last_activity_at")
    if last_activity is None:
        return _component("degraded", "窗口内没有会话活动", {"days_since_activity": None})
    days = max(0.0, (generated_at - float(last_activity)) / _SECONDS_PER_DAY)
    metrics = {"days_since_activity": round(days, 2)}
    if days <= _ACTIVITY_OK_DAYS:
        return _component("ok", "最近有会话活动", metrics)
    if days <= _ACTIVITY_DEGRADED_DAYS:
        return _component("ok", "活动较稀疏但仍在观察窗口内", metrics)
    return _component("degraded", "超过 30 天没有会话活动，指标可能已陈旧", metrics)


def _error_component(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    tools = (snapshot or {}).get("tools") or {}
    error_rate = tools.get("error_rate")
    total_errors = tools.get("total_errors")
    if error_rate is None or total_errors is None:
        return _component("ok", "没有可判定的工具错误样本", {
            "tool_error_rate": None, "tool_errors": None, "tool_calls": tools.get("total_calls"),
        })
    metrics = {
        "tool_error_rate": float(error_rate),
        "tool_errors": int(total_errors),
        "tool_calls": int(tools.get("total_calls") or 0),
    }
    if float(error_rate) > _ERROR_RATE_DEGRADED:
        return _component("degraded", "工具错误率超过 20%", metrics)
    return _component("ok", "工具错误率在阈值内", metrics)


__all__ = ["health_report"]
