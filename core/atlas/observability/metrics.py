"""Read-only observability metrics aggregated from the local session store.

Everything here is derived from rows Atlas already persisted (``sessions``,
``messages``, ``session_model_usage``). The module opens the database through a
``mode=ro`` SQLite URI, never writes, and makes no network calls, so the same
input always produces the same snapshot.

Cost figures prefer the recorded ledger (``actual_cost_usd`` then
``estimated_cost_usd``) and fall back to :func:`atlas.usage_pricing.estimate_cost`
for a model missing from the ledger. A model with no known price contributes
zero cost and is listed in ``unknown_models`` instead of being guessed.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from pathlib import Path
from typing import Any

from atlas.usage_pricing import estimate_cost

DEFAULT_WINDOW_DAYS = 7
MAX_WINDOW_DAYS = 365
TREND_DAYS_WITHOUT_WINDOW = 90
TOP_SESSION_LIMIT = 10
WASTE_CANDIDATE_LIMIT = 20
LATENCY_SAMPLE_LIMIT = 100_000
LATENCY_MAX_GAP_SECONDS = 6 * 60 * 60

#: ``finish_reason`` values Atlas already treats as a failed turn.
ERROR_FINISH_REASONS = frozenset({"error", "agent_error", "content_filter", "failed", "failure"})
#: Plain-text error prefixes emitted by tool handlers that do not return JSON.
ERROR_TEXT_PREFIXES = ("error:", "[error", "traceback (most recent call last)")

_WASTE_MIN_INPUT_TOKENS = 50_000
_WASTE_MAX_TOOL_CALLS = 1
_WASTE_MIN_MESSAGES = 4
_SECONDS_PER_DAY = 86_400.0


class ObservabilityStoreError(RuntimeError):
    """The session store is missing, unreadable, or not a SQLite database."""


def snapshot_metrics(
    source: str | Path | Any,
    *,
    window_days: int | None = DEFAULT_WINDOW_DAYS,
    now: float | None = None,
) -> dict[str, Any]:
    """Aggregate one deterministic metrics snapshot for *source*.

    *source* is a database path or a live ``SessionDB`` handle (its ``db_path``
    is used; the handle itself is not queried so the read stays read-only).
    ``window_days=None`` means the whole store; otherwise sessions active in the
    last *window_days* days are included. ``now`` is injectable for tests.
    """
    db_path = _db_path_of(source)
    generated_at = float(now if now is not None else time.time())
    window_start = (
        None if window_days is None
        else generated_at - _days(window_days) * _SECONDS_PER_DAY
    )
    try:
        connection = _connect_read_only(db_path)
    except sqlite3.Error as exc:
        raise ObservabilityStoreError(f"session store is not readable: {db_path}") from exc
    try:
        with connection:
            if not _table_exists(connection, "sessions"):
                return _empty_snapshot(db_path, generated_at, window_days, window_start)
            return _snapshot(connection, db_path, generated_at, window_days, window_start)
    except sqlite3.Error as exc:
        raise ObservabilityStoreError(f"session store query failed: {exc}") from exc
    finally:
        connection.close()


def _snapshot(
    connection: sqlite3.Connection,
    db_path: Path,
    generated_at: float,
    window_days: int | None,
    window_start: float | None,
) -> dict[str, Any]:
    session_where, session_params = _session_filter(window_start)
    totals = _totals(connection, session_where, session_params, window_start)
    cost_by_model = _cost_by_model(connection, session_where, session_params)
    tools = _tools(connection, window_start)
    trend = _trend(connection, session_where, session_params, window_start, generated_at)
    return {
        "available": True,
        "source": {"db_path": str(db_path), "schema_present": True},
        "generated_at": generated_at,
        "window": _window_block(generated_at, window_days, window_start),
        "totals": totals,
        "cost_by_model": cost_by_model,
        "unknown_models": _unknown_models(cost_by_model),
        "latency": _latency(connection, window_start),
        "tools": tools,
        "trend": trend,
        "top_sessions": _top_sessions(connection, session_where, session_params),
        "waste_candidates": _waste_candidates(connection, session_where, session_params),
    }


def _empty_snapshot(
    db_path: Path, generated_at: float, window_days: int | None, window_start: float | None,
) -> dict[str, Any]:
    """A store that has not been initialised yet: explicit zeros, no guesses."""
    return {
        "available": True,
        "source": {"db_path": str(db_path), "schema_present": False},
        "generated_at": generated_at,
        "window": _window_block(generated_at, window_days, window_start),
        "totals": _zero_totals(),
        "cost_by_model": [],
        "unknown_models": [],
        "latency": _zero_latency(),
        "tools": _zero_tools(),
        "trend": [],
        "top_sessions": [],
        "waste_candidates": [],
    }


def _totals(
    connection: sqlite3.Connection,
    session_where: str,
    session_params: tuple[Any, ...],
    window_start: float | None,
) -> dict[str, Any]:
    row = connection.execute(
        f"""SELECT COUNT(*) AS sessions,
                   COALESCE(SUM(CASE WHEN s.ended_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS ended,
                   COALESCE(SUM(COALESCE(s.input_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.output_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.cache_read_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.cache_write_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.reasoning_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.api_call_count, 0)), 0),
                   COALESCE(SUM(COALESCE(s.estimated_cost_usd, 0)), 0),
                   COALESCE(SUM(COALESCE(s.actual_cost_usd, 0)), 0),
                   MAX(COALESCE(s.last_activity_at, s.started_at))
              FROM sessions s
             WHERE {session_where}""",
        session_params,
    ).fetchone()
    sessions = int(row[0] or 0)
    ended = int(row[1] or 0)
    input_tokens = int(row[2] or 0)
    output_tokens = int(row[3] or 0)
    cache_read = int(row[4] or 0)
    cache_write = int(row[5] or 0)
    reasoning = int(row[6] or 0)
    estimated = float(row[8] or 0.0)
    actual = float(row[9] or 0.0)
    message_row = connection.execute(
        f"""SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN m.role = 'user' THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN m.role = 'assistant' THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN m.role = 'tool' THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(COALESCE(m.token_count, 0)), 0)
              FROM messages m
             WHERE {_message_filter('m', window_start)}""",
        () if window_start is None else (window_start,),
    ).fetchone()
    return {
        "sessions": sessions,
        "completed_sessions": ended,
        "open_sessions": max(0, sessions - ended),
        "messages": int(message_row[0] or 0),
        "user_messages": int(message_row[1] or 0),
        "assistant_messages": int(message_row[2] or 0),
        "tool_messages": int(message_row[3] or 0),
        "turns": int(message_row[1] or 0),
        "api_calls": int(row[7] or 0),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "reasoning_tokens": reasoning,
        "message_token_count": int(message_row[4] or 0),
        "estimated_cost_usd": round(estimated, 6),
        "actual_cost_usd": round(actual, 6),
        "cost_usd": round(actual if actual > 0 else estimated, 6),
        "cache_hit_rate": (
            round(cache_read / input_tokens, 4) if input_tokens > 0 else None
        ),
        "last_activity_at": float(row[10]) if row[10] is not None else None,
    }


def _cost_by_model(
    connection: sqlite3.Connection, session_where: str, session_params: tuple[Any, ...],
) -> list[dict[str, Any]]:
    """Per-model ledger totals; falls back to the session summary when no ledger row exists."""
    if _table_exists(connection, "session_model_usage"):
        rows = connection.execute(
            f"""SELECT u.model,
                       MAX(NULLIF(u.billing_provider, '')),
                       COALESCE(SUM(u.api_call_count), 0),
                       COALESCE(SUM(u.input_tokens), 0),
                       COALESCE(SUM(u.output_tokens), 0),
                       COALESCE(SUM(u.cache_read_tokens), 0),
                       COALESCE(SUM(u.cache_write_tokens), 0),
                       COALESCE(SUM(u.reasoning_tokens), 0),
                       COALESCE(SUM(u.estimated_cost_usd), 0),
                       COALESCE(SUM(u.actual_cost_usd), 0)
                  FROM session_model_usage u
                  JOIN sessions s ON s.id = u.session_id
                 WHERE {session_where}
                 GROUP BY u.model
                 ORDER BY COALESCE(SUM(u.estimated_cost_usd), 0) DESC, u.model""",
            session_params,
        ).fetchall()
        source = "ledger"
    else:
        rows, source = [], "session_totals"
    if rows:
        return [_model_row(row, source) for row in rows]
    fallback = connection.execute(
        f"""SELECT COALESCE(NULLIF(s.model, ''), '(unknown)'),
                   MAX(NULLIF(s.billing_provider, '')),
                   COALESCE(SUM(COALESCE(s.api_call_count, 0)), 0),
                   COALESCE(SUM(COALESCE(s.input_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.output_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.cache_read_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.cache_write_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.reasoning_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.estimated_cost_usd, 0)), 0),
                   COALESCE(SUM(COALESCE(s.actual_cost_usd, 0)), 0)
              FROM sessions s
             WHERE {session_where}
             GROUP BY COALESCE(NULLIF(s.model, ''), '(unknown)')
             ORDER BY COALESCE(SUM(COALESCE(s.estimated_cost_usd, 0)), 0) DESC""",
        session_params,
    ).fetchall()
    return [_model_row(row, source) for row in fallback]


def _model_row(row: sqlite3.Row, source: str) -> dict[str, Any]:
    model = str(row[0] or "(unknown)")
    estimated = float(row[8] or 0.0)
    actual = float(row[9] or 0.0)
    return {
        "model": model,
        "billing_provider": row[1] or "",
        "api_calls": int(row[2] or 0),
        "input_tokens": int(row[3] or 0),
        "output_tokens": int(row[4] or 0),
        "cache_read_tokens": int(row[5] or 0),
        "cache_write_tokens": int(row[6] or 0),
        "reasoning_tokens": int(row[7] or 0),
        "estimated_cost_usd": round(estimated, 6),
        "actual_cost_usd": round(actual, 6),
        "cost_usd": round(actual if actual > 0 else estimated, 6),
        "cost_source": source,
        "priced": bool(estimated > 0 or actual > 0 or _is_priced(model)),
    }


def _unknown_models(cost_by_model: list[dict[str, Any]]) -> list[str]:
    return sorted(item["model"] for item in cost_by_model if not item["priced"])


def _latency(connection: sqlite3.Connection, window_start: float | None) -> dict[str, Any]:
    """User-message -> next assistant-message gaps, in milliseconds."""
    samples: list[float] = []
    last_user: dict[str, float] = {}
    rows = connection.execute(
        f"""SELECT m.session_id, m.role, m.timestamp
              FROM messages m
             WHERE {_message_filter('m', window_start)}
             ORDER BY m.session_id, m.timestamp, m.id""",
        () if window_start is None else (window_start,),
    )
    for session_id, role, timestamp in rows:
        if role == "user":
            last_user[str(session_id)] = float(timestamp)
        elif role == "assistant" and str(session_id) in last_user:
            gap = float(timestamp) - last_user.pop(str(session_id))
            if 0.0 <= gap <= LATENCY_MAX_GAP_SECONDS:
                samples.append(gap * 1000.0)
                if len(samples) >= LATENCY_SAMPLE_LIMIT:
                    break
    if not samples:
        return _zero_latency()
    samples.sort()
    return {
        "source": "message_timestamps",
        "samples": len(samples),
        "p50_ms": _percentile(samples, 50),
        "p90_ms": _percentile(samples, 90),
        "p99_ms": _percentile(samples, 99),
        "max_ms": round(samples[-1], 2),
        "mean_ms": round(sum(samples) / len(samples), 2),
    }


def _tools(connection: sqlite3.Connection, window_start: float | None) -> dict[str, Any]:
    """Per-tool call and error counters from tool-result rows (assistant calls as fallback)."""
    params: tuple[Any, ...] = () if window_start is None else (window_start,)
    result_rows = connection.execute(
        f"""SELECT m.tool_name, m.finish_reason, m.content
              FROM messages m
             WHERE m.role = 'tool' AND m.tool_name IS NOT NULL
               AND {_message_filter('m', window_start)}""",
        params,
    ).fetchall()
    if result_rows:
        counters: dict[str, dict[str, int]] = {}
        for name, finish_reason, content in result_rows:
            tool = str(name or "unknown")
            entry = counters.setdefault(tool, {"calls": 0, "errors": 0})
            entry["calls"] += 1
            if _tool_result_is_error(finish_reason, content):
                entry["errors"] += 1
        return _tool_payload(counters, "tool_result_rows")

    call_rows = connection.execute(
        f"""SELECT m.tool_calls
              FROM messages m
             WHERE m.role = 'assistant' AND m.tool_calls IS NOT NULL
               AND {_message_filter('m', window_start)}""",
        params,
    ).fetchall()
    counters = {}
    for (raw,) in call_rows:
        for name in _tool_names(raw):
            entry = counters.setdefault(name, {"calls": 0, "errors": 0})
            entry["calls"] += 1
    if counters:
        return _tool_payload(counters, "assistant_tool_calls")
    return _zero_tools()


def _tool_payload(counters: dict[str, dict[str, int]], source: str) -> dict[str, Any]:
    by_tool = []
    total_calls = 0
    total_errors = 0
    for name, entry in counters.items():
        calls, errors = entry["calls"], entry["errors"]
        total_calls += calls
        total_errors += errors
        by_tool.append({
            "tool": name,
            "calls": calls,
            "errors": errors,
            "error_rate": round(errors / calls, 4) if calls else None,
        })
    by_tool.sort(key=lambda item: (-item["errors"], -item["calls"], item["tool"]))
    # Assistant-only rows prove calls but carry no outcome: errors stay unavailable.
    errors_known = source == "tool_result_rows"
    return {
        "source": source,
        "total_calls": total_calls,
        "total_errors": total_errors if errors_known else None,
        "error_rate": (
            round(total_errors / total_calls, 4) if errors_known and total_calls else None
        ),
        "error_detection": "finish_reason+json_error_body+text_prefix",
        "by_tool": by_tool,
    }


def _tool_result_is_error(finish_reason: str | None, content: str | None) -> bool:
    if str(finish_reason or "").strip().lower() in ERROR_FINISH_REASONS:
        return True
    text = str(content or "").strip()
    if not text:
        return False
    if text[:1] in ("{", "["):
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return text.lower().startswith(ERROR_TEXT_PREFIXES)
        if isinstance(payload, dict) and payload.get("error"):
            return True
        return False
    return text.lower().startswith(ERROR_TEXT_PREFIXES)


def _tool_names(raw: Any) -> list[str]:
    try:
        calls = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(calls, list):
        return []
    names: list[str] = []
    for call in calls:
        if not isinstance(call, dict):
            continue
        function = call.get("function") if isinstance(call.get("function"), dict) else {}
        name = function.get("name") or call.get("name")
        if name:
            names.append(str(name))
    return names


def _trend(
    connection: sqlite3.Connection,
    session_where: str,
    session_params: tuple[Any, ...],
    window_start: float | None,
    generated_at: float,
) -> list[dict[str, Any]]:
    trend_start = window_start if window_start is not None else (
        generated_at - TREND_DAYS_WITHOUT_WINDOW * _SECONDS_PER_DAY
    )
    trend_where, trend_params = session_where, session_params
    if window_start is None:
        trend_where = f"{trend_where} AND s.started_at >= ?"
        trend_params = (*trend_params, trend_start)
    session_rows = connection.execute(
        f"""SELECT strftime(
                       '%Y-%m-%d', COALESCE(s.last_activity_at, s.started_at), 'unixepoch'
                   ) AS day,
                   COUNT(*),
                   COALESCE(SUM(COALESCE(s.input_tokens, 0) + COALESCE(s.output_tokens, 0)), 0),
                   COALESCE(SUM(COALESCE(s.actual_cost_usd, s.estimated_cost_usd, 0)), 0)
              FROM sessions s
             WHERE {trend_where}
             GROUP BY day""",
        trend_params,
    ).fetchall()
    message_rows = connection.execute(
        """SELECT strftime('%Y-%m-%d', m.timestamp, 'unixepoch') AS day,
                  COUNT(*),
                  COALESCE(SUM(CASE WHEN m.role = 'tool' THEN 1 ELSE 0 END), 0)
             FROM messages m
            WHERE m.timestamp >= ?
            GROUP BY day""",
        (trend_start,),
    ).fetchall()
    points: dict[str, dict[str, Any]] = {}
    for day, sessions, tokens, cost in session_rows:
        points[str(day)] = {
            "day": str(day), "sessions": int(sessions or 0), "messages": 0,
            "tool_messages": 0, "tokens": int(tokens or 0),
            "cost_usd": round(float(cost or 0.0), 6),
        }
    for day, messages, tool_messages in message_rows:
        point = points.setdefault(str(day), {
            "day": str(day), "sessions": 0, "messages": 0,
            "tool_messages": 0, "tokens": 0, "cost_usd": 0.0,
        })
        point["messages"] = int(messages or 0)
        point["tool_messages"] = int(tool_messages or 0)
    return [points[day] for day in sorted(points)]


def _top_sessions(
    connection: sqlite3.Connection, session_where: str, session_params: tuple[Any, ...],
) -> list[dict[str, Any]]:
    rows = connection.execute(
        f"""SELECT s.id, s.title, s.model, s.started_at, s.last_activity_at,
                   s.message_count, s.tool_call_count, s.api_call_count,
                   COALESCE(s.input_tokens, 0), COALESCE(s.output_tokens, 0),
                   COALESCE(s.cache_read_tokens, 0),
                   COALESCE(s.actual_cost_usd, s.estimated_cost_usd, 0) AS cost,
                   s.ended_at
              FROM sessions s
             WHERE {session_where}
             ORDER BY cost DESC, s.started_at DESC, s.id
             LIMIT {TOP_SESSION_LIMIT}""",
        session_params,
    ).fetchall()
    return [{
        "id": str(row[0]),
        "title": row[1] or "",
        "model": row[2] or "",
        "started_at": float(row[3]) if row[3] is not None else None,
        "last_activity_at": float(row[4]) if row[4] is not None else None,
        "message_count": int(row[5] or 0),
        "tool_call_count": int(row[6] or 0),
        "api_call_count": int(row[7] or 0),
        "input_tokens": int(row[8] or 0),
        "output_tokens": int(row[9] or 0),
        "cache_read_tokens": int(row[10] or 0),
        "cost_usd": round(float(row[11] or 0.0), 6),
        "completed": row[12] is not None,
    } for row in rows]


def _waste_candidates(
    connection: sqlite3.Connection, session_where: str, session_params: tuple[Any, ...],
) -> list[dict[str, Any]]:
    rows = connection.execute(
        f"""SELECT s.id, COALESCE(s.input_tokens, 0), COALESCE(s.output_tokens, 0),
                   COALESCE(s.tool_call_count, 0), COALESCE(s.message_count, 0)
              FROM sessions s
             WHERE {session_where}
               AND COALESCE(s.input_tokens, 0) >= ?
               AND COALESCE(s.tool_call_count, 0) <= ?
               AND COALESCE(s.message_count, 0) >= ?
             ORDER BY COALESCE(s.input_tokens, 0) DESC, s.id
             LIMIT {WASTE_CANDIDATE_LIMIT}""",
        session_params + (_WASTE_MIN_INPUT_TOKENS, _WASTE_MAX_TOOL_CALLS, _WASTE_MIN_MESSAGES),
    ).fetchall()
    return [{
        "id": str(row[0]),
        "input_tokens": int(row[1] or 0),
        "output_tokens": int(row[2] or 0),
        "tool_call_count": int(row[3] or 0),
        "message_count": int(row[4] or 0),
    } for row in rows]


def _window_block(
    generated_at: float, window_days: int | None, window_start: float | None,
) -> dict[str, Any]:
    return {"days": window_days, "start": window_start, "end": generated_at}


def _zero_totals() -> dict[str, Any]:
    return {
        "sessions": 0, "completed_sessions": 0, "open_sessions": 0,
        "messages": 0, "user_messages": 0, "assistant_messages": 0, "tool_messages": 0,
        "turns": 0, "api_calls": 0, "input_tokens": 0, "output_tokens": 0,
        "cache_read_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0,
        "message_token_count": 0, "estimated_cost_usd": 0.0, "actual_cost_usd": 0.0,
        "cost_usd": 0.0, "cache_hit_rate": None, "last_activity_at": None,
    }


def _zero_latency() -> dict[str, Any]:
    return {
        "source": "message_timestamps", "samples": 0,
        "p50_ms": None, "p90_ms": None, "p99_ms": None, "max_ms": None, "mean_ms": None,
    }


def _zero_tools() -> dict[str, Any]:
    return {
        "source": None, "total_calls": 0, "total_errors": None, "error_rate": None,
        "error_detection": "finish_reason+json_error_body+text_prefix", "by_tool": [],
    }


def _is_priced(model: str) -> bool:
    return estimate_cost(model or "", input_tokens=1, output_tokens=1) is not None


def _percentile(ordered: list[float], percent: int) -> float:
    """Nearest-rank percentile of an ascending list."""
    rank = max(1, math.ceil(percent / 100.0 * len(ordered)))
    return round(ordered[min(rank, len(ordered)) - 1], 2)


def _days(window_days: int) -> float:
    return float(min(max(int(window_days), 0), MAX_WINDOW_DAYS))


def store_probe(source: str | Path) -> dict[str, Any]:
    """Cheap read-only facts about the store file (no session scan)."""
    path = Path(source)
    probe: dict[str, Any] = {
        "db_path": str(path),
        "exists": path.is_file(),
        "size_bytes": None,
        "journal_mode": None,
        "schema_present": False,
        "readable": False,
        "error": None,
    }
    if not probe["exists"]:
        probe["error"] = "database_not_found"
        return probe
    try:
        probe["size_bytes"] = path.stat().st_size
        connection = _connect_read_only(path)
    except (OSError, sqlite3.Error) as exc:
        probe["error"] = f"{type(exc).__name__}: {exc}"
        return probe
    try:
        row = connection.execute("PRAGMA journal_mode").fetchone()
        probe["journal_mode"] = str(row[0]).lower() if row is not None and row[0] else None
        probe["schema_present"] = _table_exists(connection, "sessions")
        probe["readable"] = True
    except sqlite3.Error as exc:
        probe["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()
    return probe


def _db_path_of(source: str | Path | Any) -> Path:
    if isinstance(source, (str, Path)):
        path = Path(source)
    else:
        db_path = getattr(source, "db_path", None)
        if db_path is None:
            raise ObservabilityStoreError("source is neither a path nor a session store handle")
        path = Path(db_path)
    if not path.is_file():
        raise ObservabilityStoreError(f"session store does not exist: {path}")
    return path


def _connect_read_only(path: Path) -> sqlite3.Connection:
    # ``as_uri`` percent-encodes ``?``/``#`` in the path; a raw ``file:{path}?mode=ro``
    # would truncate there and open the wrong database.
    uri = path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=2.0)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA busy_timeout = 2000")
    return connection


def _table_exists(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,),
    ).fetchone()
    return row is not None


def _session_filter(window_start: float | None) -> tuple[str, tuple[Any, ...]]:
    if window_start is None:
        return "1 = 1", ()
    clause = "(s.started_at >= ? OR COALESCE(s.last_activity_at, s.started_at) >= ?)"
    return clause, (window_start, window_start)


def _message_filter(alias: str, window_start: float | None) -> str:
    if window_start is None:
        return "1 = 1"
    return f"{alias}.timestamp >= ?"


__all__ = [
    "DEFAULT_WINDOW_DAYS",
    "MAX_WINDOW_DAYS",
    "ObservabilityStoreError",
    "snapshot_metrics",
    "store_probe",
]
