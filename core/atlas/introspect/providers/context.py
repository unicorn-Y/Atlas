"""Introspection provider: how full each live context is.

``context_breakdown.py`` can already draw a breakdown, but it answers "what is
in the prompt", not "am I about to be compacted". The four watermarks that
decide that (warning / auto-compact / blocking / effective window) are computed
by ``ContextManager.thresholds`` from a model window, and the window is only
known for a model that has metadata. Nothing outside the kernel could ask.

So this provider exposes the *decision*, not the token list: a band name, the
watermarks, and how much room is left before each. A model whose window is
unknown reports ``pressure: "unknown"`` rather than a reassuring zero — the
whole value here is that the answer is never a guess dressed as a measurement.

Read-only by construction: it computes bands from constants and never mutates a
compressor, a message list, or a session row.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from atlas.introspect.registry import Context, Method, Provider, object_schema


def _config(ctx: Context) -> Any:
    """The live config service, or the process config as a last resort."""
    config = getattr(getattr(ctx, "services", None), "config", None)
    if config is not None:
        return config
    try:
        from atlas.config import get_config

        return get_config()
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):  # no config is an answer, not a 500
        return None


def _custom_entries(config: Any) -> list[dict[str, Any]]:
    """``config.raw["models"]["custom"]`` — the file the app actually loaded.

    ``AtlasConfig`` has no ``.models`` attribute, so the previous
    ``config.models.custom`` probe silently returned ``[]`` for every real
    installation: ``context.windows`` was green and empty. Read the raw mapping
    first, then accept ``models.custom``/``custom_models`` for the lightweight
    config doubles used in tests and embedders.
    """
    raw = getattr(config, "raw", None)
    if isinstance(raw, dict):
        models = raw.get("models")
        if isinstance(models, dict):
            entries = models.get("custom")
            if isinstance(entries, list):
                return [entry for entry in entries if isinstance(entry, dict)]
    models = getattr(config, "models", None)
    entries = getattr(models, "custom", None)
    if isinstance(entries, list):
        return [entry for entry in entries if isinstance(entry, dict)]
    entries = getattr(config, "custom_models", None)
    if isinstance(entries, list):
        return [entry for entry in entries if isinstance(entry, dict)]
    return []


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _declared_window(entry: dict[str, Any]) -> int | None:
    for key in ("context_window", "context_length", "context_max", "max_context_tokens"):
        window = _positive_int(entry.get(key))
        if window is not None:
            return window
    return None


def _manager_window(ctx: Context, entry: dict[str, Any]) -> int | None:
    """Ask the model manager for a window the config entry does not declare.

    The shipped config usually omits ``context_window``; the manager has the
    capability table (and the 1M-beta routing rules), so this is the difference
    between a real window and a "known: false" row for every model.
    """
    manager = getattr(getattr(ctx, "services", None), "model_mgr", None)
    resolver = getattr(manager, "context_window_for_model", None)
    if not callable(resolver):
        return None
    for key in ("id", "model", "name"):
        candidate = entry.get(key)
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            window = _positive_int(resolver(candidate))
        except (AttributeError, TypeError, ValueError, RuntimeError, KeyError, OSError):  # a bad roster row must not fail the query
            window = None
        if window is not None:
            return window
    return None


def _models(ctx: Context) -> list[dict[str, Any]]:
    """Every configured model with the window size it declares or resolves."""
    config = _config(ctx)
    if config is None:
        return []
    rows: list[dict[str, Any]] = []
    for entry in _custom_entries(config):
        window = _declared_window(entry) or _manager_window(ctx, entry)
        rows.append(
            {
                "id": entry.get("id") or entry.get("name") or entry.get("model"),
                "context_window": window,
                "max_output_tokens": _positive_int(entry.get("max_output_tokens")),
                "known": window is not None,
            }
        )
    return rows


def _windows(ctx: Context, _args: dict[str, Any]) -> dict[str, Any]:
    """The watermark table for every model, so a UI can show the real limits."""
    from atlas.engine.agent.token_meter import DEFAULT_CONTEXT_WINDOW, measure

    models = _models(ctx)
    out: list[dict[str, Any]] = []
    for model in models:
        window = model.get("context_window")
        probe = measure(used=0, model_window=window or DEFAULT_CONTEXT_WINDOW)
        out.append({**model, "thresholds": probe["thresholds"], "known": window is not None})
    return {
        "default_window": DEFAULT_CONTEXT_WINDOW,
        "levels": ["idle", "roomy", "filling", "tight", "critical"],
        "models": out,
        "note": (
            "阈值由 ContextManager.thresholds 按模型窗口现算；窗口小于内部保留量时"
            "四个水位会同时归零，内核据此直接拒绝该轮，所以那种情况会报 critical。"
        ),
    }


def _from_session_row(row: dict[str, Any] | None) -> dict[str, Any]:
    """Project a SessionDB row onto the fields ``measure_session`` understands."""
    if not row:
        return {}
    usage: dict[str, Any] = {}
    for target, sources in {
        "context_tokens": ("context_tokens", "last_context_tokens"),
        "prompt_tokens": ("prompt_tokens",),
        "input_tokens": ("input_tokens",),
        "context_window": ("context_window", "context_max"),
    }.items():
        for source in sources:
            value = row.get(source)
            if isinstance(value, int) and not isinstance(value, bool):
                usage[target] = value
                break
    model = row.get("model")
    if isinstance(model, str) and model:
        usage["model"] = model
    return usage


def _session_usage(ctx: Context, session_id: str) -> tuple[dict[str, Any], str, str | None]:
    """Read the last stored usage for a session, from the live app or its DB.

    ``AppServices`` exposes no ``state`` field, so the state getter is only a
    hook for embedders and tests. The production path opens the shared
    ``SessionDB`` read-only; opening must never create or migrate the database,
    and a missing/locked DB is reported rather than turning into a 500.
    """
    services = getattr(ctx, "services", None)
    if services is None:
        return {}, "none", "当前进程没有 AppServices，读不到会话用量。"
    state = getattr(services, "state", None)
    getter = getattr(state, "get_session_usage", None)
    if callable(getter):
        try:
            return dict(getter(session_id) or {}), "services.state", None
        except (AttributeError, TypeError, ValueError, KeyError, RuntimeError, OSError) as exc:
            return {}, "services.state", f"{type(exc).__name__}: {exc}"

    try:
        from atlas.engine.state.atlas_state import SessionDB

        with SessionDB(read_only=True) as db:
            row = db.get_session(session_id)
    except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            ImportError) as exc:  # absent/locked DB is a fact, not a crash
        return {}, "session_db", f"{type(exc).__name__}: {exc}"
    return _from_session_row(row), "session_db", None


def _pressure(ctx: Context, args: dict[str, Any]) -> dict[str, Any]:
    """Measure one live number, or a stored session's last reading."""
    from atlas.engine.agent.token_meter import measure, measure_session

    session_id = str(args.get("session_id") or "").strip()
    window = args.get("model_window")
    used = args.get("used_tokens")

    if session_id:
        usage, source, error = _session_usage(ctx, session_id)
        result = measure_session(usage, window)
        result["session_id"] = session_id
        result["usage_source"] = source
        if error:
            result["error"] = error
        model = usage.get("model")
        if isinstance(model, str) and model:
            manager = getattr(getattr(ctx, "services", None), "model_mgr", None)
            resolver = getattr(manager, "context_window_for_model", None)
            if callable(resolver) and not result.get("model_window"):
                try:
                    resolved = _positive_int(resolver(model))
                except (AttributeError, TypeError, ValueError, RuntimeError, KeyError, OSError):
                    resolved = None
                if resolved is not None:
                    # Re-measure with the window the row's model actually has;
                    # without this the honest answer is "unknown" even though
                    # the app knows the model.
                    result = measure_session(usage, resolved)
                    result["session_id"] = session_id
                    result["usage_source"] = source
                    if error:
                        result["error"] = error
            result["model"] = model
        return result

    if used is None and window is None:
        return {
            "pressure": "unknown",
            "sentence": "没有给 used_tokens 或 session_id，也没有可读的窗口，无法判断。",
            "used_tokens": None,
            "model_window": None,
            "used_percent": None,
            "thresholds": None,
            "headroom": {},
        }
    return measure(used=used, model_window=window)


PROVIDER = Provider(
    id="context",
    title="上下文压力",
    summary="每个模型的上下文水位线，以及「现在这个上下文还剩多少空间」的分档结论。",
    methods=(
        Method(
            name="windows",
            summary="所有已配置模型的窗口大小与四档水位（warning/auto_compact/blocking/有效窗口）。",
            input_schema=object_schema({}),
            run=_windows,
        ),
        Method(
            name="pressure",
            summary=(
                "按已用 token 数或某个会话的最后读数，给出 "
                "idle/roomy/filling/tight/critical 分档与余额。"
            ),
            input_schema=object_schema(
                {
                    "session_id": {
                        "type": "string",
                        "description": "读该会话最后一次记录的用量；给了它就忽略 used_tokens。",
                    },
                    "used_tokens": {
                        "type": "integer",
                        "description": "直接给一个已用 token 数。",
                    },
                    "model_window": {
                        "type": "integer",
                        "description": "模型窗口；不给则尝试从会话行里读。",
                    },
                }
            ),
            run=_pressure,
        ),
    ),
)
