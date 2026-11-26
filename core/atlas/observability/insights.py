"""Deterministic cost-efficiency insights derived from one metrics snapshot.

No model calls and no randomness: every insight is a pure function of the
numeric snapshot produced by :func:`atlas.observability.metrics.snapshot_metrics`.
Each insight carries a stable ``id``, a ``severity`` (``info``/``warn``/
``critical``), a Chinese title and detail, and an ``evidence`` mapping that holds
numbers only — the session or tool a fact refers to is named in the text.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_SEVERITY_ORDER = {"critical": 0, "warn": 1, "info": 2}
_LOW_CACHE_HIT_RATE = 0.10
_CACHE_REVIEW_HIT_RATE = 0.30
_HOT_TOOL_MIN_CALLS = 5
_HOT_TOOL_ERROR_RATE = 0.25
_CRITICAL_TOOL_MIN_CALLS = 10
_CRITICAL_TOOL_ERROR_RATE = 0.50
_OVERALL_ERROR_RATE = 0.20
_LATENCY_WARN_MS = 1_500.0
_LATENCY_WARN_RATIO = 3.0
_LATENCY_WARN_MAX_MS = 60_000.0
_IDLE_DAYS = 7


def generate_insights(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Turn one metrics snapshot into ordered, evidence-backed insights."""
    if not snapshot.get("available", False):
        return {
            "available": False,
            "generated_at": snapshot.get("generated_at"),
            "window": snapshot.get("window"),
            "insights": [],
            "counts": {"critical": 0, "warn": 0, "info": 0},
        }
    totals = snapshot.get("totals") or {}
    insights: list[dict[str, Any]] = []
    insights.extend(_cost_insights(totals, snapshot.get("top_sessions") or []))
    insights.extend(_waste_insights(snapshot.get("waste_candidates") or []))
    insights.extend(_tool_insights(snapshot.get("tools") or {}))
    insights.extend(_latency_insights(snapshot.get("latency") or {}))
    insights.extend(_cache_insights(totals))
    insights.extend(_unknown_model_insights(snapshot))
    insights.extend(_activity_insights(totals, snapshot.get("generated_at")))
    insights.sort(key=lambda item: (_SEVERITY_ORDER.get(item["severity"], 9), item["id"]))
    counts = {level: sum(item["severity"] == level for item in insights)
              for level in ("critical", "warn", "info")}
    return {
        "available": True,
        "generated_at": snapshot.get("generated_at"),
        "window": snapshot.get("window"),
        "insights": insights,
        "counts": counts,
    }


def _insight(
    insight_id: str, severity: str, title: str, detail: str, evidence: dict[str, Any],
) -> dict[str, Any]:
    return {
        "id": insight_id,
        "severity": severity,
        "title": title,
        "detail": detail,
        "evidence": evidence,
    }


def _cost_insights(
    totals: Mapping[str, Any], top_sessions: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    completed = int(totals.get("completed_sessions") or 0)
    cost = float(totals.get("cost_usd") or 0.0)
    found: list[dict[str, Any]] = []
    if completed > 0:
        per_session = cost / completed
        found.append(_insight(
            "cost.per_completed_session", "info",
            "每完成会话成本",
            f"窗口内已完成 {completed} 个会话，合计估算成本 "
            f"${cost:.4f}，平均每个完成会话 ${per_session:.4f}。",
            {
                "completed_sessions": completed,
                "cost_usd": round(cost, 6),
                "cost_per_session_usd": round(per_session, 6),
                "messages": int(totals.get("messages") or 0),
            },
        ))
    expensive = [row for row in top_sessions if float(row.get("cost_usd") or 0.0) > 0]
    if expensive:
        top = max(expensive, key=lambda row: float(row.get("cost_usd") or 0.0))
        session_cost = float(top.get("cost_usd") or 0.0)
        share = session_cost / cost if cost > 0 else 0.0
        severity = "warn" if session_cost >= 1.0 or share >= 0.5 else "info"
        found.append(_insight(
            "cost.top_expensive_session", severity,
            "最贵会话",
            f"会话 {top.get('id')} 花费 ${session_cost:.4f}，占窗口总成本的 "
            f"{share:.1%}；输入 {int(top.get('input_tokens') or 0)} tokens、"
            f"输出 {int(top.get('output_tokens') or 0)} tokens。",
            {
                "session_cost_usd": round(session_cost, 6),
                "cost_share": round(share, 4),
                "input_tokens": int(top.get("input_tokens") or 0),
                "output_tokens": int(top.get("output_tokens") or 0),
                "api_call_count": int(top.get("api_call_count") or 0),
            },
        ))
    return found


def _waste_insights(candidates: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    if not candidates:
        return []
    top = max(candidates, key=lambda row: int(row.get("input_tokens") or 0))
    return [_insight(
        "tokens.context_waste", "warn",
        "大上下文低工具产出",
        f"有 {len(candidates)} 个会话上下文很大但工具调用很少；最突出的是会话 "
        f"{top.get('id')}：输入 {int(top.get('input_tokens') or 0)} tokens，"
        f"仅 {int(top.get('tool_call_count') or 0)} 次工具调用、"
        f"{int(top.get('message_count') or 0)} 条消息。",
        {
            "candidates": len(candidates),
            "largest_input_tokens": int(top.get("input_tokens") or 0),
            "largest_tool_call_count": int(top.get("tool_call_count") or 0),
            "largest_message_count": int(top.get("message_count") or 0),
        },
    )]


def _tool_insights(tools: Mapping[str, Any]) -> list[dict[str, Any]]:
    total_calls = int(tools.get("total_calls") or 0)
    total_errors = tools.get("total_errors")
    if not total_calls or total_errors is None:
        return []
    by_tool = [row for row in tools.get("by_tool") or [] if int(row.get("calls") or 0) > 0]
    hot = [row for row in by_tool if int(row.get("errors") or 0) > 0]
    if hot:
        worst = max(
            hot,
            key=lambda row: (float(row.get("error_rate") or 0.0), int(row.get("errors") or 0)),
        )
        error_rate = float(worst.get("error_rate") or 0.0)
        calls = int(worst.get("calls") or 0)
        errors = int(worst.get("errors") or 0)
        if error_rate >= _CRITICAL_TOOL_ERROR_RATE and calls >= _CRITICAL_TOOL_MIN_CALLS:
            severity = "critical"
        elif error_rate >= _HOT_TOOL_ERROR_RATE and calls >= _HOT_TOOL_MIN_CALLS:
            severity = "warn"
        else:
            severity = "info"
        return [_insight(
            "tools.error_hotspot", severity,
            "工具错误热点",
            f"工具 {worst.get('tool')} 在 {calls} 次调用中失败 {errors} 次，"
            f"错误率 {error_rate:.1%}；窗口整体工具错误率 "
            f"{float(tools.get('error_rate') or 0):.1%}。",
            {
                "tool_calls": calls,
                "tool_errors": errors,
                "tool_error_rate": round(error_rate, 4),
                "total_tool_calls": total_calls,
                "total_tool_errors": int(total_errors),
            },
        )]
    overall = float(tools.get("error_rate") or 0.0)
    if overall >= _OVERALL_ERROR_RATE:
        return [_insight(
            "tools.error_hotspot", "warn",
            "工具错误热点",
            f"窗口内工具整体错误率 {overall:.1%}，共 {total_calls} 次调用、"
            f"{int(total_errors)} 次失败。",
            {
                "total_tool_calls": total_calls,
                "total_tool_errors": int(total_errors),
                "tool_error_rate": round(overall, 4),
            },
        )]
    return []


def _latency_insights(latency: Mapping[str, Any]) -> list[dict[str, Any]]:
    samples = int(latency.get("samples") or 0)
    p50 = latency.get("p50_ms")
    p99 = latency.get("p99_ms")
    if samples < 5 or p50 is None or p99 is None:
        return []
    p50_value, p99_value = float(p50), float(p99)
    ratio = p99_value / p50_value if p50_value > 0 else 0.0
    highest = float(latency.get("max_ms") or p99_value)
    if (p99_value >= _LATENCY_WARN_MS and ratio >= _LATENCY_WARN_RATIO) or (
        highest >= _LATENCY_WARN_MAX_MS
    ):
        severity = "warn"
    elif ratio >= 2.0:
        severity = "info"
    else:
        return []
    return [_insight(
        "latency.outlier", severity,
        "响应延迟长尾",
        f"{samples} 个回合中，P50 为 {p50_value:.0f} ms、P99 为 {p99_value:.0f} ms，"
        f"长尾是典型值的 {ratio:.1f} 倍。",
        {
            "samples": samples,
            "p50_ms": round(p50_value, 2),
            "p99_ms": round(p99_value, 2),
            "max_ms": round(highest, 2),
            "p99_to_p50_ratio": round(ratio, 2),
        },
    )]


def _cache_insights(totals: Mapping[str, Any]) -> list[dict[str, Any]]:
    input_tokens = int(totals.get("input_tokens") or 0)
    cache_read = int(totals.get("cache_read_tokens") or 0)
    hit_rate = totals.get("cache_hit_rate")
    if input_tokens < 50_000 or hit_rate is None:
        return []
    rate = float(hit_rate)
    if rate >= _CACHE_REVIEW_HIT_RATE:
        return []
    return [_insight(
        "cache.low_hit_rate", "warn" if rate < _LOW_CACHE_HIT_RATE else "info",
        "缓存命中率偏低",
        f"窗口输入 {input_tokens} tokens，其中缓存命中 {cache_read} tokens，"
        f"命中率 {rate:.1%}；重复上下文可能在按全价计费。",
        {
            "input_tokens": input_tokens,
            "cache_read_tokens": cache_read,
            "cache_hit_rate": round(rate, 4),
        },
    )]


def _unknown_model_insights(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    unknown = [str(name) for name in snapshot.get("unknown_models") or []]
    if not unknown:
        return []
    rows = [row for row in snapshot.get("cost_by_model") or [] if str(row.get("model")) in unknown]
    tokens = sum(int(row.get("input_tokens") or 0) + int(row.get("output_tokens") or 0)
                 for row in rows)
    return [_insight(
        "cost.unknown_models", "info",
        "无法计价的模型",
        f"{len(unknown)} 个模型没有价格快照（{', '.join(sorted(unknown)[:3])}），"
        f"涉及 {tokens} tokens；这些调用按 $0 计入，成本被低估。",
        {"model_count": len(unknown), "tokens": tokens},
    )]


def _activity_insights(totals: Mapping[str, Any], generated_at: Any) -> list[dict[str, Any]]:
    last_activity = totals.get("last_activity_at")
    if last_activity is None or generated_at is None:
        return []
    days = max(0.0, (float(generated_at) - float(last_activity)) / 86_400.0)
    if days < _IDLE_DAYS:
        return []
    return [_insight(
        "activity.idle", "info",
        "近期活动稀疏",
        f"最近一次会话活动距现在 {days:.1f} 天，窗口内共 "
        f"{int(totals.get('sessions') or 0)} 个会话。",
        {
            "days_since_activity": round(days, 2),
            "sessions": int(totals.get("sessions") or 0),
            "messages": int(totals.get("messages") or 0),
        },
    )]


__all__ = ["generate_insights"]
