"""Local diagnostics."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Annotated, Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 compatibility
    import tomli as tomllib  # type: ignore[no-redef]

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.model_trajectory_router import router as model_trajectory_router
from atlas.api.schedule_compat import list_tasks
from atlas.config import CONFIG_PATH, DATA_ROOT, USER_SETTINGS_PATH
from atlas.diagnostic_alerts import _read as read_alerts
from atlas.diagnostic_alerts import record_alert

router = APIRouter()
# Model trajectory has its own module (store + API); mounting it here keeps the
# diagnostics router's single include point in application.py unchanged.
router.include_router(model_trajectory_router)


def _trace_redact(value: Any, key: str = "") -> Any:
    if any(part in key.casefold() for part in ("key", "token", "secret", "password", "authorization", "credential")):
        return "（已隐藏）"
    if isinstance(value, dict):
        return {str(name): _trace_redact(item, str(name)) for name, item in list(value.items())[:80]}
    if isinstance(value, (list, tuple)):
        return [_trace_redact(item, key) for item in value[:80]]
    if isinstance(value, str):
        value = re.sub(r"(?i)\bBearer\s+[^\s,;]+", "Bearer （已隐藏）", value)
        value = re.sub(r"\b(?:sk-ant-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,})\b", "（已隐藏凭据）", value)
        value = re.sub(r"(?i)([?&](?:api[_-]?key|access[_-]?token|token|secret|password|authorization)=)[^&#\s]+", r"\1（已隐藏）", value)
        value = re.sub(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@", r"\1（已隐藏）@", value)
        return value[:1200]
    return value if value is None or isinstance(value, (int, float, bool)) else str(value)[:1200]


@router.get("/api/diagnostics/model-traces")
async def get_model_trace_diagnostics(q: str = "", limit: int = 100) -> dict[str, Any]:
    """Local model request metadata with credentials removed."""
    from atlas.diagnostic_store import list_model_requests
    rows = list_model_requests(q, max(1, min(200, limit)))
    from atlas.run_replay import RunNotFoundError, load_run
    metrics: dict[str, tuple[int | None, int]] = {}
    for run_id in {str(row.get("run_id") or "") for row in rows if row.get("run_id")}:
        try:
            run = load_run(run_id)
            values = [call.first_token_ms for call in run.model_calls if call.first_token_ms is not None]
            retry_count = sum(1 for event in run.errors if event.get("retry") is True)
            metrics[run_id] = (values[0] if len(values) == 1 else None, retry_count)
        except (RunNotFoundError, OSError, ValueError, TypeError, KeyError):
            metrics[run_id] = (None, 0)
    traces = []
    for row in rows:
        safe = _trace_redact(row)
        ttft_ms, retries = metrics.get(str(row.get("run_id") or ""), (None, 0))
        traces.append({**safe, "ttft_ms": ttft_ms, "total_duration_ms": row.get("duration_ms"), "retry_count": retries})
    return {"traces": traces, "local_only": True, "secrets_included": False}
log = structlog.get_logger(__name__)

_RENDERER_LOG_MAX_LINES = 200
_RENDERER_LOG_MAX_BYTES = 8 * 1024 * 1024
_STARTUP_FAILURE_MAX_MESSAGE = 700
_RENDERER_LOG_LOCK = threading.Lock()
_STARTUP_FAILURE_LOCK = threading.Lock()
_SAFE_LEVELS = {"debug", "info", "warn", "warning", "error", "fatal"}


def _diagnostics_log_dir() -> Any:
    from atlas import config as atlas_config

    return atlas_config.DATA_ROOT / "data" / "logs"


def _startup_failures_for_report(limit: int = 5) -> list[dict[str, Any]]:
    """Best-effort startup-failure rows; the report must never fail on these."""
    try:
        from atlas.diagnostics_bundle import read_startup_failures

        return read_startup_failures(limit)
    except (OSError, ValueError, TypeError, ImportError):
        return []


def _append_diagnostic_jsonl(path: Any, lines: list[str], *, max_bytes: int) -> int:
    """Append pre-redacted JSON lines under a lock, rotating before growth."""
    if not lines:
        return 0
    from atlas.log_rotation import rotate_log

    path.parent.mkdir(parents=True, exist_ok=True)
    with _RENDERER_LOG_LOCK:
        try:
            rotate_log(path, max_bytes=max_bytes)
        except (OSError, ValueError, TypeError, RuntimeError):
            pass
        with path.open("a", encoding="utf-8") as stream:
            for line in lines:
                stream.write(line.rstrip("\n") + "\n")
    return len(lines)


def _renderer_record(value: Any) -> str | None:
    """One bounded, redacted renderer log line; malformed input is dropped."""
    if not isinstance(value, dict):
        return None
    from atlas.diagnostics_bundle import _redact

    level = str(value.get("level") or "info").strip().lower()
    if level not in _SAFE_LEVELS:
        level = "info"
    event = str(value.get("event") or "renderer.event").strip()[:120] or "renderer.event"
    at = str(value.get("at") or datetime.now(timezone.utc).isoformat())[:40]
    correlation = str(value.get("correlation_id") or "").strip()[:64]
    raw_fields = value.get("fields")
    fields = {
        str(key)[:80]: item
        for key, item in (raw_fields.items() if isinstance(raw_fields, dict) else ())
        if isinstance(item, (str, int, float, bool, type(None)))
    }
    record = {
        "at": at,
        "level": level,
        "event": event,
        "correlation_id": correlation,
        "fields": fields,
        "process": "renderer",
    }
    encoded = json.dumps(record, ensure_ascii=False, default=str)
    return _redact(encoded)[:4000]


@router.post("/api/diagnostics/renderer-logs")
async def ingest_renderer_logs(payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a bounded batch of renderer log records as redacted JSONL.

    The renderer keeps its own in-memory ring and posts batches here; this sink
    is what makes those lines survive a renderer restart and appear in the
    diagnostics bundle (``renderer.log``). No prompt contents are accepted:
    only level/event/time/correlation id and scalar fields.
    """
    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list):
        raise HTTPException(status_code=422, detail="lines must be a list")
    if len(raw_lines) > _RENDERER_LOG_MAX_LINES:
        raise HTTPException(
            status_code=422, detail=f"at most {_RENDERER_LOG_MAX_LINES} lines per batch"
        )
    lines = [line for item in raw_lines if (line := _renderer_record(item)) is not None]
    path = _diagnostics_log_dir() / "renderer.log"
    accepted = await asyncio.to_thread(
        _append_diagnostic_jsonl, path, lines, max_bytes=_RENDERER_LOG_MAX_BYTES
    )
    return {
        "accepted": accepted,
        "dropped": len(raw_lines) - accepted,
        "path": "renderer.log",
        "local_only": True,
    }


@router.post("/api/diagnostics/startup-failure")
async def record_startup_failure(payload: dict[str, Any]) -> dict[str, Any]:
    """Record one renderer/desktop boot failure with a stable diagnostic id.

    The id is generated here when the caller omits it. Records are redacted and
    bounded; the diagnostics panel reads them back and the next bundle embeds
    them, so a user can quote one id instead of pasting a stack trace.
    """
    from atlas.diagnostics_bundle import _redact, startup_failure_path

    code = str(payload.get("code") or "").strip()[:120]
    if not code:
        raise HTTPException(status_code=422, detail="code is required")
    failure_id = str(payload.get("id") or "").strip()
    if not failure_id or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", failure_id):
        failure_id = f"boot-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
    app_info = payload.get("app") if isinstance(payload.get("app"), dict) else {}
    record = {
        "id": failure_id[:64],
        "code": code,
        "message": _redact(str(payload.get("message") or ""))[:_STARTUP_FAILURE_MAX_MESSAGE],
        "path": _redact(str(payload.get("path") or ""))[:300],
        "hint": _redact(str(payload.get("hint") or ""))[:300],
        "occurred_at": str(payload.get("occurred_at") or datetime.now(timezone.utc).isoformat())[:40],
        "source": str(payload.get("source") or "renderer")[:40],
        "app": {
            key: str(app_info.get(key) or "")[:160]
            for key in ("platform", "electron", "chromium", "app_version", "user_agent")
        },
    }
    line = _redact(json.dumps(record, ensure_ascii=False, default=str))[:4000]
    path = startup_failure_path()

    def write() -> int:
        with _STARTUP_FAILURE_LOCK:
            return _append_diagnostic_jsonl(
                path, [line], max_bytes=_RENDERER_LOG_MAX_BYTES
            )

    await asyncio.to_thread(write)
    return {"recorded": True, "id": record["id"], "local_only": True}


@router.get("/api/diagnostics/startup-failures")
async def list_startup_failures(limit: int = Query(default=10, ge=1, le=50)) -> dict[str, Any]:
    """Newest recorded startup failures (redacted, local only)."""
    from atlas.diagnostics_bundle import read_startup_failures

    rows = await asyncio.to_thread(read_startup_failures, limit)
    return {"failures": rows, "count": len(rows), "local_only": True}


def _usage_ledger(services: AppServices) -> Any:
    ledger = getattr(services, "usage_ledger", None)
    if ledger is None:
        from atlas import server as atlas_server

        ledger = getattr(atlas_server, "usage_ledger", None)
    return ledger


def _public_usage_fact(row: dict[str, Any]) -> dict[str, Any]:
    """One per-request fact with only aggregate token fields and scrubbed text."""
    data = {
        key: value for key, value in row.items()
        if key not in {"raw_usage", "provider_metadata", "raw_usage_json",
                       "provider_metadata_json"}
    }
    if data.get("error_message"):
        data["error_message"] = _trace_redact(str(data["error_message"]), "error_message")
    raw = row.get("raw_usage")
    data["raw_usage"] = (
        {
            str(key): value for key, value in raw.items()
            if isinstance(value, (int, float, bool))
        }
        if isinstance(raw, dict) else {}
    )
    data["secrets_included"] = False
    return data


async def _usage_fact_query(
    ledger: Any, days: int, model: str | None, status: str | None, limit: int,
) -> list[dict[str, Any]]:
    if ledger is None:
        return []
    query = getattr(ledger, "model_usage_rows", None)
    if not callable(query):
        return []
    rows = query(days=days, model=model, status=status, limit=limit)
    if hasattr(rows, "__await__"):
        rows = await rows
    return rows if isinstance(rows, list) else []


@router.get("/api/diagnostics/usage-facts")
async def get_usage_facts_diagnostics(
    services: Annotated[AppServices, Depends(get_app_services)],
    days: int = Query(default=30, ge=1, le=3650),
    model: str | None = Query(default=None, max_length=256),
    status: str | None = Query(default=None, pattern="^(running|completed|error|cancelled)$"),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    """Read canonical ``model_usage`` rows locally; no prompt or credential text."""
    rows = await _usage_fact_query(
        _usage_ledger(services), days, model, status, limit)
    facts = [_public_usage_fact(row) for row in rows]
    return {
        "facts": facts,
        "rows": facts,
        "count": len(rows),
        "days": days,
        "local_only": True,
        "secrets_included": False,
    }


@router.get("/api/diagnostics/usage-facts/export")
async def export_usage_facts(
    services: Annotated[AppServices, Depends(get_app_services)],
    days: int = Query(default=30, ge=1, le=3650),
    model: str | None = Query(default=None, max_length=256),
    status: str | None = Query(default=None, pattern="^(running|completed|error|cancelled)$"),
    limit: int = Query(default=500, ge=1, le=1000),
) -> Response:
    """Download canonical per-request usage facts as local NDJSON."""
    rows = await _usage_fact_query(
        _usage_ledger(services), days, model, status, limit)
    body = "".join(
        json.dumps(_public_usage_fact(row), ensure_ascii=False, separators=(",", ":")) + "\n"
        for row in rows
    )
    filename = f"atlas-usage-facts-{datetime.now(timezone.utc).strftime('%Y%m%d')}.jsonl"
    return Response(
        content=body,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Atlas-Local-Only": "1",
        },
    )


@router.get("/api/diagnostics/ttft")
async def get_ttft_diagnostics(
    services: Annotated[AppServices, Depends(get_app_services)],
    days: int = Query(default=7, ge=1, le=365),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    """Bounded TTFT stage report from canonical model_usage rows."""
    from atlas.usage import aggregate_ttft

    ledger = _usage_ledger(services)
    rows: list[dict[str, Any]] = []
    if ledger is not None:
        query = getattr(ledger, "model_usage_rows", None)
        if callable(query):
            rows = query(days=days, limit=limit)
            if hasattr(rows, "__await__"):
                rows = await rows
    summary = aggregate_ttft(rows)
    samples = [{
        "id": row.get("id"),
        "request_id": row.get("logical_request_id"),
        "session_id": row.get("session_id"),
        "turn_id": row.get("turn_id"),
        "model": row.get("model_id"),
        "provider": row.get("provider_id"),
        "status": row.get("status"),
        "started_at": row.get("started_at"),
        "duration_ms": row.get("duration_ms"),
        "ttft_ms": row.get("time_to_first_token_ms"),
        "stages": row.get("ttft_stage") or {},
    } for row in rows]
    return {
        "days": days,
        "summary": {**summary, "avgTimeToFirstTokenMs": summary.get("avg_ms")},
        "samples": samples,
        "local_only": True,
        "secrets_included": False,
    }


@router.get("/api/diagnostics/performance")
async def get_performance_diagnostics(
    days: int = Query(default=7, ge=1, le=365),
) -> dict[str, Any]:
    """Startup/session/tool/model latency, error rate and slow-operation alerts."""
    from atlas.observability import performance

    return await asyncio.to_thread(performance.performance_report, days=days)


@router.post("/api/diagnostics/performance/events")
async def record_performance_events(req: dict[str, Any]) -> dict[str, Any]:
    """Accept a bounded batch of local performance samples (no network, no prompt text)."""
    from atlas.observability import performance

    events = req.get("events")
    if not isinstance(events, list) or not events:
        raise HTTPException(status_code=422, detail="events must be a non-empty list")
    if len(events) > performance.MAX_BATCH_EVENTS:
        raise HTTPException(status_code=422, detail=f"at most {performance.MAX_BATCH_EVENTS} events")
    store = performance.PerformanceStore()
    try:
        accepted = await asyncio.to_thread(store.record, events)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except performance.PerformanceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "accepted": accepted,
        "kinds": sorted({str(event.get("kind")) for event in events if isinstance(event, dict)}),
        "local_only": True,
    }


@router.get("/api/diagnostics/performance/events")
async def list_performance_events(
    days: int = Query(default=7, ge=1, le=365),
    kind: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    """Recent raw samples for the diagnostics panel's drill-down."""
    from atlas.observability import performance

    kinds = [kind] if kind else None
    store = performance.PerformanceStore()
    rows = await asyncio.to_thread(store.events, days=days, kinds=kinds, limit=limit)
    return {"events": rows, "count": len(rows), "local_only": True}


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            result.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key)))
        return result
    return {prefix: value}


def _safe_value(key: str, value: Any) -> Any:
    """Redact one projected configuration value through the one authority.

    The previous local hint tuple (``key``/``token``/``secret``/``password``/
    ``credential``) missed ordinary credential names — ``authorization``,
    ``cookie``, ``dsn``, ``webhook`` — and had no content rule at all, so a
    token embedded in an innocently named value (``notes = "sk-…"``) was echoed
    verbatim. ``secrets_store`` owns both rules and is already the authority the
    config editor and introspection providers use; ``（已隐藏）`` stays the
    visible placeholder for a name-based hit so the diagnostics UI is unchanged.
    """
    from atlas import secrets_store

    if isinstance(value, dict):
        return {str(name): _safe_value(f"{key}.{name}", item) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_value(key, item) for item in value]
    if secrets_store.is_secret_key(key):
        return "（已隐藏）"
    if isinstance(value, (str, int, float, bool)) or value is None:
        return secrets_store.scrub(value) if isinstance(value, str) else value
    try:
        return secrets_store.scrub(json.dumps(value, ensure_ascii=False)[:500])
    except (TypeError, ValueError):
        return "（已隐藏）"


@router.get("/api/diagnostics/config-sources")
async def get_config_sources(root: str = "") -> dict[str, Any]:
    """Show effective, non-secret values and the file that supplied each value."""
    try:
        toml_data = tomllib.loads(CONFIG_PATH.read_text(encoding="utf-8")) if CONFIG_PATH.exists() else {}
    except (OSError, UnicodeError, ValueError):
        toml_data = {}
    try:
        user_data = json.loads(USER_SETTINGS_PATH.read_text(encoding="utf-8")) if USER_SETTINGS_PATH.exists() else {}
        if not isinstance(user_data, dict): user_data = {}
    except (OSError, UnicodeError, ValueError):
        user_data = {}
    base = _flatten(toml_data)
    defaults: dict[str, Any] = {
        "server.host": "0.0.0.0", "server.port": 8765, "models.default": "claude-sonnet-4",
        "models.gateway.base_url": "https://api.monkeyapi.net", "memory.db_path": "./data/atlas.db",
        "memory.max_context_messages": 50, "scheduler.enabled": False, "scheduler.timezone": "Asia/Shanghai",
        "notifications.toast_enabled": True,
    }
    override = _flatten(user_data)
    project_data: dict[str, Any] = {}
    project_label = "项目 .atlas/ 配置"
    if root:
        try:
            from atlas import server as atlas_server
            workspace, _ = atlas_server._workspace_path(root)
            directory = workspace / ".atlas"
            if directory.is_dir():
                for candidate in ("config.toml", "atlas.toml", "settings.toml", "config.json", "settings.json"):
                    path = directory / candidate
                    if not path.is_file(): continue
                    if path.stat().st_size > 256 * 1024: continue
                    raw = path.read_text(encoding="utf-8")
                    parsed = json.loads(raw) if path.suffix == ".json" else tomllib.loads(raw)
                    if isinstance(parsed, dict): project_data.update(_flatten(parsed))
        except (OSError, UnicodeError, ValueError, TypeError):
            pass
    project_overrides = project_data
    keys = sorted(set(base) | set(override) | set(project_overrides) | set(defaults))
    rows = []
    for key in keys:
        sources = []
        if key in defaults: sources.append({"source": "默认值", "value": _safe_value(key, defaults[key]), "active": key not in base and key not in override and key not in project_overrides})
        if key in base: sources.append({"source": "config/atlas.toml", "value": _safe_value(key, base[key]), "active": key not in override and key not in project_overrides})
        if key in override: sources.append({"source": "data/user-settings.json", "value": _safe_value(key, override[key]), "active": key not in project_overrides})
        if key in project_overrides: sources.append({"source": project_label, "value": _safe_value(key, project_overrides[key]), "active": True})
        env_key = "ATLAS_" + key.upper().replace(".", "_").replace("-", "_")
        if env_key in os.environ:
            sources = [{"source": "环境变量 " + env_key, "value": _safe_value(key, os.environ[env_key]), "active": True}, *[{**item, "active": False} for item in sources]]
        rows.append({"key": key, "value": next((item["value"] for item in sources if item["active"]), "（默认值）"), "sources": sources})
    cli = [arg for arg in sys.argv[1:] if arg.startswith("--") and any(word in arg.lower() for word in ("model", "workspace", "config", "profile"))]
    rows.extend({"key": arg.split("=", 1)[0], "value": _safe_value(arg.split("=", 1)[0], arg.split("=", 1)[1] if "=" in arg else "已传入"),
                 "sources": [{"source": "命令行", "value": "已传入" if "=" not in arg else _safe_value(arg.split("=", 1)[0], arg.split("=", 1)[1]), "active": True}]} for arg in cli)
    return {"sources": rows, "project_sources": ["项目 .atlas/ 配置", "命令行参数"],
            "note": "仅已显式保存的值显示在树中；未覆盖的值由代码默认值补齐。命令行仅显示与模型/工作区/配置/预设有关的参数。"}


@router.get("/api/diagnostics/alerts")
async def get_diagnostic_alerts(
    services: Annotated[AppServices, Depends(get_app_services)], unread_only: bool = False,
) -> dict[str, Any]:
    # The desktop bell polls this lightweight health sweep, so background outages
    # enter the durable stream even when the diagnostics page is closed.
    startup = getattr(services, "startup", None)
    try:
        snapshot = startup.snapshot() if startup is not None else {}
        for name, state in snapshot.items():
            if str(state).lower() in {"failed", "error"}:
                record_alert("startup", f"启动组件失败：{name}", "启动检查发现该组件未能就绪。", dedupe_key=f"startup:{name}:failed")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        pass
    try:
        free = shutil.disk_usage(DATA_ROOT).free
        if free < 2 * 1024 ** 3:
            record_alert("disk", "磁盘空间不足", f"数据盘可用空间约 {free // 1024 ** 3} GB。", dedupe_key="disk:low")
    except OSError:
        pass
    if services.mcp_client is not None and hasattr(services.mcp_client, "get_runtime_status"):
        try:
            for item in services.mcp_client.get_runtime_status().get("servers", []):
                if str(item.get("state", "")).lower() in {"error", "failed", "disconnected", "unreachable"}:
                    name = str(item.get("name", "MCP"))
                    record_alert("mcp", f"MCP 服务器异常：{name}", str(item.get("blocking_reason") or item.get("error") or item.get("detail") or item.get("state")), dedupe_key=f"mcp:{name}:{item.get('state')}")
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            log.warning("diagnostics.mcp_scan_failed")
    for task in list_tasks(services):
        runs = task.get("runs")
        latest = runs[-1] if isinstance(runs, list) and runs else {}
        if isinstance(latest, dict) and str(latest.get("status", "")).lower() in {"failed", "error"}:
            task_id = str(task.get("id") or "")
            record_alert("scheduler", f"定时任务失败：{task.get('name') or task_id}",
                         str(latest.get("error") or latest.get("detail") or "任务执行失败。"),
                         dedupe_key=f"scheduler:{task_id}:{latest.get('run_id') or latest.get('finished_at')}")
    rows = read_alerts()
    if unread_only: rows = [row for row in rows if not row.get("read")]
    return {"alerts": list(reversed(rows[-300:])), "unread": sum(not row.get("read") for row in read_alerts())}


@router.post("/api/diagnostics/alerts/{alert_id}/read")
async def mark_diagnostic_alert_read(alert_id: str) -> dict[str, Any]:
    from atlas.diagnostic_alerts import _LOCK, _PATH
    with _LOCK:
        rows = read_alerts()
        found = next((row for row in rows if row.get("id") == alert_id), None)
        if found is None: return {"updated": False}
        found["read"] = True
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        _PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"updated": True}


@router.get("/api/diagnostics/tasks")
async def get_diagnostic_tasks(services: Annotated[AppServices, Depends(get_app_services)]) -> dict[str, Any]:
    tasks = []
    manager = services.runtime_mgr
    for run in getattr(manager, "runs", {}).values():
        if run.status in {"running", "waiting", "paused"}:
            usage = run.usage[-1] if run.usage else {}
            if not isinstance(usage, dict): usage = {}
            cpu, memory = _process_resources()
            tool_starts: dict[str, tuple[str, float]] = {}
            recent_tools: list[dict[str, Any]] = []
            for event in run.events[-100:]:
                event_data = event.get("data", {}) if isinstance(event, dict) else {}
                call_id = str(event_data.get("tool_call_id", "")) if isinstance(event_data, dict) else ""
                if not call_id: continue
                timestamp = str(event.get("timestamp", ""))
                try: moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).timestamp()
                except (ValueError, TypeError): continue
                if event.get("event") == "tool.started": tool_starts[call_id] = (str(event_data.get("tool_name") or event_data.get("name") or "工具"), moment)
                elif event.get("event") == "tool.completed" and call_id in tool_starts:
                    name, started = tool_starts.pop(call_id)
                    recent_tools.append({"name": name, "duration_ms": round((moment - started) * 1000)})
            for name, started in tool_starts.values(): recent_tools.append({"name": name, "duration_ms": round((time.time() - started) * 1000), "running": True})
            tasks.append({"id": run.run_id, "kind": "会话运行", "name": run.user_input[:100] or run.conversation_id,
                          "status": run.status, "model": usage.get("model", run.model), "duration_ms": usage.get("duration_ms"),
                          "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
                          "cached_tokens": usage.get("cached_tokens", usage.get("cache_read")),
                          "cpu_percent": cpu, "memory_bytes": memory, "recent_tools": recent_tools[-5:], "stoppable": True})
        for sub_id, child in getattr(run, "subtasks", {}).items():
            if isinstance(child, dict) and str(child.get("status", "running")) in {"running", "waiting"}:
                tasks.append({"id": f"subagent:{run.run_id}:{sub_id}", "kind": "子 agent", "name": str(child.get("goal") or child.get("title") or child.get("task") or sub_id),
                              "status": str(child.get("status", "running")), "stoppable": True})
    local = services.local_execution
    for item in getattr(local, "_processes", {}).values() if local is not None else []:
        if item.state == "running":
            cpu, memory = _process_resources(getattr(item.process, "pid", None))
            tasks.append({"id": f"process:{item.execution_id}", "kind": "后台进程", "name": str(item.command)[:160],
                          "status": "running", "stoppable": True, "cpu_percent": cpu, "memory_bytes": memory})
    browser_module = sys.modules.get("atlas.engine.tools.browser_tool")
    for session_key, info in getattr(browser_module, "_active_sessions", {}).items() if browser_module else []:
        tasks.append({"id": f"browser:{session_key}", "kind": "浏览器会话", "name": str(info.get("session_name") or session_key),
                      "status": "active", "stoppable": True})
    for task in list_tasks(services):
        runs = task.get("runs")
        latest = runs[-1] if isinstance(runs, list) and runs else {}
        task_id = str(task.get("id") or "")
        task_name = str(task.get("name") or task_id)
        if isinstance(latest, dict) and str(latest.get("status", "")).lower() in {"failed", "error"}:
            record_alert("scheduler", f"定时任务失败：{task_name}",
                         str(latest.get("error") or latest.get("detail") or "任务执行失败。"),
                         target="diagnostics", dedupe_key=f"scheduler:{task_id}:{latest.get('run_id') or latest.get('finished_at')}")
        status = str(task.get("status") or "")
        tasks.append({"id": f"schedule:{task_id}", "kind": "定时任务", "name": task_name,
                      "status": status, "stoppable": status == "active"})
    mcp = services.mcp_client
    if mcp is not None and hasattr(mcp, "get_runtime_status"):
        try:
            for item in mcp.get_runtime_status().get("servers", []):
                server_name = str(item.get("name", "MCP"))
                if str(item.get("state", "")).lower() in {"error", "failed", "disconnected", "unreachable"}:
                    record_alert("mcp", f"MCP 服务器异常：{server_name}", str(item.get("blocking_reason") or item.get("error") or item.get("detail") or item.get("state")),
                                 target="diagnostics", dedupe_key=f"mcp:{server_name}:{item.get('state')}")
                if item.get("state") in {"connected", "ready", "running", "reconnecting"}:
                    tasks.append({"id": f"mcp:{server_name}", "kind": "MCP 服务器", "name": server_name, "status": item.get("state"), "stoppable": True})
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            pass
    return {"tasks": tasks, "event_queue_length": sum(run.steer_queue.qsize() for run in getattr(manager, "runs", {}).values()),
            "note": "CPU/内存仅对操作系统可枚举子进程提供；当前 Python 运行时未暴露该数据。"}


@router.get("/api/diagnostics/battery")
async def get_battery_status() -> dict[str, Any]:
    """Return local battery state without exposing device identifiers or paths."""
    try:
        import psutil
        battery = psutil.sensors_battery()
    except (ImportError, OSError, RuntimeError, NotImplementedError):
        battery = None
    if battery is None:
        return {"supported": False, "level": None, "charging": None, "seconds_left": None}
    if not isinstance(battery.percent, (int, float)):
        return {"supported": False, "level": None, "charging": None, "seconds_left": None}
    seconds_left = battery.secsleft
    return {
        "supported": True,
        "level": max(0, min(100, round(float(battery.percent)))),
        "charging": bool(battery.power_plugged),
        "seconds_left": int(seconds_left) if isinstance(seconds_left, (int, float)) and seconds_left >= 0 else None,
    }


_EMERGENCY_KINDS = {"会话运行", "子 agent", "后台进程", "浏览器会话"}


async def stop_all_activity(services: AppServices) -> dict[str, Any]:
    """Emergency brake for everything Atlas is actively doing outside the automation engine.

    Reuses the task manager's listing and per-item stop so both paths stay identical. Stopped
    conversation runs are cancelled (not resumable); the caller reports them so the user knows.
    """
    listing = await get_diagnostic_tasks(services)
    stopped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for task in listing.get("tasks", []):
        if task.get("kind") not in _EMERGENCY_KINDS or not task.get("stoppable", True):
            continue
        if str(task.get("status") or "").lower() in {"completed", "failed", "cancelled", "exited", "done"}:
            continue
        try:
            result = await stop_diagnostic_task(services, str(task["id"]))
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError, AssertionError) as exc:  # one stuck item must not abort the brake for the rest
            result = {"stopped": False, "reason": str(exc)}
        row = {"id": task["id"], "kind": task.get("kind"), "name": task.get("name")}
        (stopped if result.get("stopped") else failed).append({**row, **({"reason": result.get("reason")} if not result.get("stopped") else {})})
    return {"stopped": stopped, "failed": failed}


@router.post("/api/diagnostics/tasks/{run_id}/stop")
async def stop_diagnostic_task(services: Annotated[AppServices, Depends(get_app_services)], run_id: str) -> dict[str, Any]:
    if run_id.startswith("browser:"):
        module = sys.modules.get("atlas.engine.tools.browser_tool")
        if module is None: return {"stopped": False, "reason": "浏览器运行时已关闭。"}
        try:
            module._lifecycle._cleanup_single_browser_session(run_id[8:])
            return {"stopped": True}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError) as exc:
            return {"stopped": False, "reason": str(exc)}
    if run_id.startswith("subagent:"):
        _, parent_id, child_id = run_id.split(":", 2)
        run = getattr(services.runtime_mgr, "runs", {}).get(parent_id)
        child = run.subtasks.get(child_id) if run is not None else None
        cancel = child.get("cancel_event") if isinstance(child, dict) else None
        if cancel is None: return {"stopped": False, "reason": "子 agent 已结束或不存在。"}
        cancel.set()
        return {"stopped": True}
    if run_id.startswith("process:") and services.local_execution is not None:
        process_id = run_id[8:]
        record = services.local_execution._processes.get(process_id)
        if record is None: return {"stopped": False, "reason": "后台进程不存在。"}
        await services.local_execution._cancel_process(record)
        return {"stopped": True}
    if run_id.startswith("mcp:") and services.mcp_client is not None:
        name = run_id[4:]
        try:
            await services.mcp_client.disconnect_server(name)
            return {"stopped": True}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                ImportError, AssertionError) as exc:
            return {"stopped": False, "reason": str(exc)}
    if run_id.startswith("schedule:"):
        from atlas.api.schedule_compat import pause_run_task

        stopped = await pause_run_task(services, run_id)
        return {"stopped": stopped, "reason": None if stopped else "定时任务不存在。"}
    run = getattr(services.runtime_mgr, "runs", {}).get(run_id)
    if run is None or run.status not in {"running", "waiting", "paused"}:
        return {"stopped": False, "reason": "任务不存在或已结束。"}
    run.cancel_event.set()
    return {"stopped": True}


def _process_resources(pid: Any = None) -> tuple[float | None, int | None]:
    try:
        import psutil
        process = psutil.Process(int(pid)) if pid else psutil.Process()
        return float(process.cpu_percent(interval=0.0)), int(process.memory_info().rss)
    except (ImportError, OSError, ValueError, TypeError):
        return None, None


def _model_mgr(services: AppServices) -> Any:
    return services.model_mgr


def _file_state(path: Any, parser: Any) -> str:
    """Inspect a local config file without returning its path or contents."""
    try:
        if not path.is_file():
            return "missing"
        if path.stat().st_size > 1024 * 1024:
            return "too_large"
        content = path.read_text(encoding="utf-8")
        parser(content)
        return "valid"
    except FileNotFoundError:
        return "missing"
    except (OSError, UnicodeError, ValueError, TypeError):
        return "unreadable"


def _toml_parser(text: str) -> Any:
    return tomllib.loads(text)


def _json_object_parser(text: str) -> Any:
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("settings must be an object")
    return value


def _public_state(value: Any) -> str:
    state = str(value or "unknown").lower()
    return state if state in {"ready", "starting", "failed"} else "unknown"


def _config_check_state(state: str) -> tuple[str, str]:
    if state == "valid":
        return "ok", "配置文件可读取且格式有效。"
    if state == "missing":
        return "ok", "未创建配置文件；Atlas 使用默认配置。"
    return "warning", "配置文件不可读取或格式无效；详细内容未包含在报告中。"


@router.get("/api/diagnostics")
async def get_diagnostics(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Return a copyable local report; this endpoint performs no network I/O."""
    startup = getattr(services, "startup", None)
    try:
        component_snapshot = startup.snapshot() if startup is not None else {}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):  # diagnostics must not expose internals
        component_snapshot = {}
    components = {
        str(name): _public_state(state)
        for name, state in sorted(component_snapshot.items())
    }
    backend_state = (
        "failed" if "failed" in components.values()
        else "starting" if "starting" in components.values()
        else "ready"
    )
    checks: list[dict[str, str]] = [{
        "id": "backend",
        "label": "Atlas 后端",
        "status": "error" if backend_state == "failed" else "warning" if backend_state == "starting" else "ok",
        "detail": {"ready": "服务已就绪。", "starting": "部分组件仍在启动。", "failed": "有组件启动失败；报告不包含原始错误或路径。"}[backend_state],
    }]
    checks.append({
        "id": "python_runtime", "label": "Python 运行环境",
        "status": "ok" if sys.version_info >= (3, 11) else "warning",
        "detail": f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}。" +
                  ("运行版本满足当前要求。" if sys.version_info >= (3, 11) else "建议使用 Python 3.11 或更新版本。"),
    })
    missing_modules = [name for name in ("fastapi", "uvicorn", "litellm") if importlib.util.find_spec(name) is None]
    checks.append({
        "id": "python_dependencies", "label": "Python 依赖",
        "status": "warning" if missing_modules else "ok",
        "detail": f"缺少依赖：{', '.join(missing_modules)}。建议在 Atlas 的 core 环境重新安装依赖。" if missing_modules else "核心运行依赖均可导入。",
    })
    try:
        free_bytes = shutil.disk_usage(DATA_ROOT).free
        checks.append({
            "id": "disk_space", "label": "数据盘空间",
            "status": "warning" if free_bytes < 2 * 1024 ** 3 else "ok",
            "detail": f"可用空间约 {free_bytes // 1024 ** 3} GB。" + ("建议清理磁盘后重试。" if free_bytes < 2 * 1024 ** 3 else "空间充足。"),
        })
    except OSError:
        checks.append({"id": "disk_space", "label": "数据盘空间", "status": "unknown", "detail": "无法读取数据盘空间；检查目录访问权限。"})
    proxy_configured = any(os.environ.get(key) for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"))
    checks.append({
        "id": "network_proxy", "label": "网络代理配置",
        "status": "ok" if proxy_configured else "unknown",
        "detail": "检测到代理环境变量（值已隐藏）。" if proxy_configured else "未检测到代理；需要代理时请在系统网络或启动环境中配置。此检查不会连接外网。",
    })
    from atlas.engine.state.atlas_state_wal import is_sqlite_wal_reset_vulnerable

    sqlite_unsafe = is_sqlite_wal_reset_vulnerable(sqlite3.sqlite_version_info)
    checks.append({
        "id": "sqlite_runtime", "label": "SQLite 运行时",
        "status": "warning" if sqlite_unsafe else "ok",
        "detail": f"SQLite {sqlite3.sqlite_version}；" +
                  ("此版本受 WAL-reset 问题影响，请使用新版桌面包。" if sqlite_unsafe else "已包含 WAL-reset 修复。"),
    })

    config_state = _file_state(CONFIG_PATH, _toml_parser)
    config_status, config_detail = _config_check_state(config_state)
    checks.append({"id": "atlas_config", "label": "Atlas 配置", "status": config_status, "detail": config_detail})

    user_settings_state = _file_state(USER_SETTINGS_PATH, _json_object_parser)
    if user_settings_state == "valid":
        settings_status, settings_detail = "ok", "用户设置文件可读取且格式有效。"
    elif user_settings_state == "missing":
        settings_status, settings_detail = "ok", "未创建用户设置文件；Atlas 使用默认值。"
    else:
        settings_status, settings_detail = "warning", "用户设置文件不可读取或格式无效；敏感内容未读取到报告中。"
    checks.append({"id": "user_settings", "label": "用户设置", "status": settings_status, "detail": settings_detail})

    model_mgr = _model_mgr(services)
    if model_mgr is None:
        checks.append({"id": "model_config", "label": "模型配置", "status": "unknown", "detail": "模型服务当前不可用。"})
    else:
        try:
            model_count = len(model_mgr.list_models())
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            model_count = 0
        has_key = bool(getattr(model_mgr, "api_key_configured", False))
        from atlas.models import ModelManager

        credential_error = (model_mgr.missing_model_credentials(model_mgr.current_model)
                            if isinstance(model_mgr, ModelManager) else None)
        checks.append({
            "id": "model_config",
            "label": "模型配置",
            "status": "warning" if not model_count or credential_error else "ok",
            "detail": credential_error or f"已登记 {model_count} 个模型；网关密钥{'已配置' if has_key else '未配置（本地模型或其他登录方式可能无需网关密钥）'}。不会显示模型地址或密钥。此检查不验证远端连接。",
        })

    for name, state in components.items():
        checks.append({
            "id": f"component:{name}",
            "label": f"启动组件：{name}",
            "status": "error" if state == "failed" else "warning" if state != "ready" else "ok",
            "detail": {"ready": "就绪。", "starting": "正在启动。", "failed": "启动失败；原始错误已省略。", "unknown": "状态未知。"}[state],
        })

    for check in checks:
        if check["status"] in {"warning", "error"}:
            record_alert("startup", check["label"], check["detail"], target="diagnostics", dedupe_key=f"startup:{check['id']}:{check['status']}")

    failed = sum(check["status"] == "error" for check in checks)
    warnings = sum(check["status"] in {"warning", "unknown"} for check in checks)
    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "summary": {
            "status": "error" if failed else "warning" if warnings else "ok",
            "check_count": len(checks),
            "warning_count": warnings,
            "error_count": failed,
        },
        "checks": checks,
        # Renderer/desktop boot failures recorded before the UI was usable.
        "startup_failures": _startup_failures_for_report(),
        "privacy": {
            "local_only": True,
            "network_requests": 0,
            "uploaded": False,
            "secrets_included": False,
            "paths_included": False,
        },
    }


@router.get("/api/diagnostics/memory")
async def get_memory_diagnostics() -> dict[str, Any]:
    """Read-only snapshot of the memory library queue and consolidation state."""
    from atlas.memory.library.health import memory_health

    return memory_health()


@router.post("/api/diagnostics/memory/retry")
async def retry_memory_diagnostics() -> dict[str, Any]:
    """Make failed memory turns due again without touching their content."""
    from atlas.memory.library.health import memory_root, queue_path
    from atlas.memory.library.queue import TurnQueue

    path = queue_path(memory_root())
    if not path.exists():
        return {"reset": 0}
    try:
        return {"reset": TurnQueue(path.parent).reset_attempts()}
    except sqlite3.Error as exc:
        return {"reset": 0, "error": f"{type(exc).__name__}: {exc}"}


@router.post("/api/diagnostics/bundle")
async def create_diagnostics_bundle_endpoint(
    services: Annotated[AppServices, Depends(get_app_services)],
) -> dict[str, Any]:
    """Write one redacted diagnostics zip (report + logs + device snapshot).

    The archive stays under ``DATA_ROOT/data/diagnostics``; the response returns
    its local path so a feedback ticket can reference it. No bytes leave the
    machine and the report's privacy flags describe the same policy.
    """
    from atlas.diagnostics_bundle import create_diagnostics_bundle

    report = await get_diagnostics(services)
    try:
        return create_diagnostics_bundle(report)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"无法写入诊断包：{exc}") from exc
