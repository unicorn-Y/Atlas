"""FastAPI REST (`/api/cortex/*`) + Streamable-HTTP MCP (`/mcp/cortex`) for Atlas Cortex unified memory."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from atlas.cortex.db import CortexDB, resolve_db_path
from atlas.cortex.experience import (
    EXPERIENCE_TOOLS, MCP_INSTRUCTIONS, handle_experience, search_with_experience,
)
from atlas.cortex.experience import lookup, refresh_index, review
from atlas.cortex.projects import HANDOFF_TOOLS, get_handoff, handle_handoff, list_projects, set_focus
from atlas.cortex.habits_sync import (
    apply_sync,
    create_habit,
    delete_habit,
    get_habit_history,
    list_habits,
    preview_sync,
    update_habit,
)
from atlas.cortex.ingest import run_sync
from atlas.cortex.journals import (
    generate_journal_with_llm,
    get_journal_for_date,
    list_journals_overview,
    upsert_journal,
)
from atlas.cortex.models import UnifiedEvent, UnifiedSession

router = APIRouter(tags=["cortex"])

_DB_LOCK = threading.Lock()
_DB_INSTANCE: CortexDB | None = None
MCP_PROTOCOL_VERSION = "2024-11-05"


def get_cortex_db() -> CortexDB:
    global _DB_INSTANCE
    if _DB_INSTANCE is None:
        _DB_INSTANCE = CortexDB(resolve_db_path())
    return _DB_INSTANCE


# ------------------------------------------------------------------ REST API (/api/cortex/*)
@router.get("/api/cortex/health")
@router.get("/api/cortex/stats")
def cortex_health() -> dict[str, Any]:
    with _DB_LOCK:
        data = get_cortex_db().get_stats()
    return {"ok": True, **data}


@router.get("/api/cortex/experiences")
def cortex_experiences(q: str = Query("", max_length=6000), limit: int = Query(30, ge=1, le=200),
                       include_disabled: bool = False) -> dict[str, Any]:
    with _DB_LOCK:
        db = get_cortex_db()
        refresh_index(db)
        return lookup(db, q, limit, include_disabled=include_disabled)


@router.post("/api/cortex/experiences/search")
def cortex_experience_search(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    # Pasted diagnostics can include private paths. Keep them out of access-log URLs.
    q = body.get("query", "")
    offset = body.get("offset", 0)
    if not isinstance(q, str) or len(q)>100000 or type(offset) is not int or offset<0:
        raise HTTPException(status_code=400, detail="请缩短报错内容或检查分页")
    with _DB_LOCK:
        db = get_cortex_db()
        refresh_index(db)
        return lookup(db, q, 40, include_disabled=True, offset=offset)


@router.put("/api/cortex/experiences/{exp_id}")
def cortex_experience_review(exp_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    with _DB_LOCK:
        try:
            return review(get_cortex_db(), exp_id, body.get("status"), body.get("steps"))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="经验已不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/projects")
def cortex_projects(q: str = Query("", max_length=96)) -> dict[str, Any]:
    with _DB_LOCK:
        return list_projects(get_cortex_db(), q)


@router.get("/api/cortex/handoff")
def cortex_handoff(project_id: str = "", q: str = Query("", max_length=96),
                   limit: int = Query(24, ge=1, le=60)) -> dict[str, Any]:
    with _DB_LOCK:
        result = get_handoff(get_cortex_db(), project_id, q, limit)
    if "error" in result:
        raise HTTPException(status_code=404, detail=result["error"])
    return result


@router.put("/api/cortex/focus")
def cortex_focus(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    if not isinstance(body.get("project_id"), str):
        raise HTTPException(status_code=400, detail="需要主线标识")
    with _DB_LOCK:
        try:
            return set_focus(get_cortex_db(), body["project_id"], str(body.get("query") or ""),
                             str(body.get("note") or ""))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/sessions")
def cortex_sessions(
    agent: str = Query(default="all"),
    q: str = Query(default=""),
    limit: int = Query(default=100, ge=1, le=300),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    with _DB_LOCK:
        data = get_cortex_db().list_sessions(agent=agent, query=q, limit=limit, offset=offset)
    return {"ok": True, **data}


@router.get("/api/cortex/sessions/{session_id:path}")
def cortex_session_detail(
    session_id: str,
    limit: int = Query(default=600, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    around_seq: int | None = Query(default=None),
) -> dict[str, Any]:
    with _DB_LOCK:
        detail = get_cortex_db().get_session_detail(session_id, event_limit=limit, offset=offset, around_seq=around_seq)
    if not detail:
        raise HTTPException(status_code=404, detail="session not found")
    return {"ok": True, "session": detail}


@router.get("/api/cortex/search")
def cortex_search(
    q: str = Query(default=""),
    agent: str = Query(default="all"),
    limit: int = Query(default=40, ge=1, le=100),
) -> dict[str, Any]:
    with _DB_LOCK:
        res = get_cortex_db().search_events(query=q, agent=agent, limit=limit)
    return {"ok": True, **res}


@router.get("/api/cortex/timeline/daily")
def cortex_daily_timeline(
    agent: str = Query(default="all"),
    q: str = Query(default=""),
    days: int = Query(default=120, ge=1, le=365),
) -> dict[str, Any]:
    with _DB_LOCK:
        res = get_cortex_db().get_daily_timeline(agent=agent, query=q, days_limit=days)
    return {"ok": True, **res}


@router.post("/api/cortex/sync")
async def cortex_sync(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    days = int(body.get("days", 45))
    max_per_agent = int(body.get("max_per_agent", 120))
    agents = body.get("agents")

    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            return run_sync(get_cortex_db(), agents=agents, days=days, max_per_agent=max_per_agent)

    return await asyncio.to_thread(_run)


@router.post("/api/cortex/ingest/sessions")
def cortex_ingest_remote_sessions(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """接收外部设备（如台式主机）增量推送的标准化会话批次，汇聚进唯一主脑。"""
    raw_sessions = body.get("sessions") or []
    if not isinstance(raw_sessions, list):
        raise HTTPException(status_code=400, detail="sessions must be a list")

    ingested = 0
    events_total = 0
    redactions_total = 0
    with _DB_LOCK:
        db = get_cortex_db()
        with db.conn:
            for item in raw_sessions:
                evs = [
                    UnifiedEvent(
                        seq=int(e.get("seq", idx)),
                        role=str(e.get("role", "assistant")),
                        event_type=str(e.get("event_type", "message")),
                        timestamp=float(e.get("timestamp", 0)),
                        text_content=str(e.get("text_content", "")),
                        tool_name=str(e.get("tool_name", "")),
                        tool_args=str(e.get("tool_args", "")),
                        tool_output=str(e.get("tool_output", "")),
                        file_paths=list(e.get("file_paths") or []),
                        model=str(e.get("model", "")),
                        tokens=int(e.get("tokens", 0)),
                        is_error=bool(e.get("is_error", False)),
                    )
                    for idx, e in enumerate(item.get("events") or [], 1)
                ]
                sess = UnifiedSession(
                    session_id=str(item["session_id"]),
                    source_agent=str(item["source_agent"]),
                    device_id=str(item.get("device_id") or "remote-node"),
                    native_id=str(item.get("native_id") or item["session_id"]),
                    title=str(item.get("title") or "(未命名会话)"),
                    workspace=str(item.get("workspace") or ""),
                    model=str(item.get("model") or ""),
                    started_at=float(item.get("started_at") or 0),
                    updated_at=float(item.get("updated_at") or 0),
                    source_path=str(item.get("source_path") or ""),
                    tokens_in=int(item.get("tokens_in") or 0),
                    tokens_out=int(item.get("tokens_out") or 0),
                    raw_meta=dict(item.get("raw_meta") or {}),
                    events=evs,
                )
                ec, rc = db.upsert_session(sess)
                ingested += int(ec > 0)
                events_total += ec
                redactions_total += rc
    return {
        "ok": True,
        "sessions_ingested": ingested,
        "sessions_skipped": len(raw_sessions) - ingested,
        "events_ingested": events_total,
        "redactions": redactions_total,
    }


# ------------------------------------------------------------------ Journals
@router.get("/api/cortex/journals")
def cortex_journals_list(days: int = Query(default=120, ge=1, le=365)) -> dict[str, Any]:
    with _DB_LOCK:
        res = list_journals_overview(get_cortex_db(), days_limit=days)
    return {"ok": True, **res}


@router.get("/api/cortex/journals/{date_str}")
def cortex_journal_detail(date_str: str) -> dict[str, Any]:
    with _DB_LOCK:
        res = get_journal_for_date(get_cortex_db(), date_str)
    return {"ok": True, **res}


@router.put("/api/cortex/journals/{date_str}")
def cortex_journal_save(date_str: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    body["date"] = date_str
    with _DB_LOCK:
        res = upsert_journal(get_cortex_db(), body)
    return {"ok": True, **res}


@router.post("/api/cortex/journals/{date_str}/generate")
async def cortex_journal_generate(date_str: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    def _run() -> dict[str, Any]:
        with _DB_LOCK:
            return generate_journal_with_llm(
                get_cortex_db(),
                date_str=date_str,
                base_url=str(body.get("base_url") or ""),
                api_key=str(body.get("api_key") or ""),
                model=str(body.get("model") or ""),
            )

    try:
        res = await asyncio.to_thread(_run)
        return {"ok": True, **res}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


# ------------------------------------------------------------------ Habits
@router.get("/api/cortex/habits")
def cortex_habits_list() -> dict[str, Any]:
    with _DB_LOCK:
        res = list_habits(get_cortex_db())
    return {"ok": True, **res}


@router.post("/api/cortex/habits")
def cortex_habits_create(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with _DB_LOCK:
            created = create_habit(get_cortex_db(), body)
        return {"ok": True, "habit": created}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/api/cortex/habits/sync/preview")
def cortex_habits_sync_preview() -> dict[str, Any]:
    with _DB_LOCK:
        res = preview_sync(get_cortex_db())
    return {"ok": True, **res}


@router.post("/api/cortex/habits/sync/apply")
def cortex_habits_sync_apply(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    selected = body.get("agents") or []
    if not isinstance(selected, list) or not selected:
        raise HTTPException(status_code=400, detail="请至少勾选一个同步目标")
    with _DB_LOCK:
        return apply_sync(get_cortex_db(), [str(x) for x in selected])


@router.get("/api/cortex/habits/{habit_id}/history")
def cortex_habit_history(habit_id: str) -> dict[str, Any]:
    with _DB_LOCK:
        hist = get_habit_history(get_cortex_db(), habit_id)
    return {"ok": True, "habit_id": habit_id, "history": hist}


@router.put("/api/cortex/habits/{habit_id}")
def cortex_habits_update(habit_id: str, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
    try:
        with _DB_LOCK:
            updated = update_habit(get_cortex_db(), habit_id, body)
        return {"ok": True, "habit": updated}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/api/cortex/habits/{habit_id}")
def cortex_habits_delete(habit_id: str) -> dict[str, Any]:
    with _DB_LOCK:
        ok = delete_habit(get_cortex_db(), habit_id)
    if not ok:
        raise HTTPException(status_code=404, detail="habit not found")
    return {"ok": True, "deleted": habit_id}


# ------------------------------------------------------------------ Streamable-HTTP MCP (/mcp/cortex)
def _rpc_ok(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _rpc_err(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


_MCP_TOOLS = [
    *HANDOFF_TOOLS,
    *EXPERIENCE_TOOLS,
    {
        "name": "cortex_search",
        "description": "Search across all ingested multi-agent sessions (Antigravity, Codex, ZCode, Hermes, DSH, PowerShell) with FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword, error text, file name, or topic."},
                "agent": {"type": "string", "default": "all"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "cortex_get_session",
        "description": "Fetch full conversation turns and tool traces of a specific session_id returned by cortex_search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 2000},
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based event offset."},
                "around_seq": {"type": "integer", "description": "Center page on a search result, overriding offset."},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "cortex_get_journals",
        "description": "Read recent distilled daily memory journals (or a specific YYYY-MM-DD date).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD. Omit to list recent journals."},
                "detailed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "cortex_get_habits",
        "description": "Fetch the user's active working habits & hard rules compiled for the calling agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "default": "all"},
            },
        },
    },
]


@router.post("/mcp/cortex")
async def cortex_mcp_endpoint(request: Request) -> JSONResponse:
    payload = await request.json()
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method == "initialize":
        return _rpc_ok(
            req_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "instructions": MCP_INSTRUCTIONS,
                "serverInfo": {"name": "atlas-cortex", "version": "1.0.0"},
            },
        )

    if method == "notifications/initialized":
        return JSONResponse({}, status_code=202)

    if method == "tools/list":
        return _rpc_ok(req_id, {"tools": _MCP_TOOLS})

    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            with _DB_LOCK:
                db = get_cortex_db()
                if name in ("cortex_lookup_experience", "cortex_report_experience"):
                    res = handle_experience(db, name, args)
                elif name in ("cortex_list_projects", "cortex_handoff"):
                    res = handle_handoff(db, name, args)
                elif name == "cortex_search":
                    res = search_with_experience(db,
                        query=str(args.get("query") or ""),
                        agent=str(args.get("agent") or "all"),
                        limit=int(args.get("limit") or 15),
                    )
                elif name == "cortex_get_session":
                    res = db.get_session_detail(
                        str(args.get("session_id") or ""),
                        event_limit=int(args.get("limit") or 120),
                        offset=int(args.get("offset") or 0), around_seq=args.get("around_seq"),
                    )
                    if not res:
                        res = {"error": "session not found"}
                elif name == "cortex_get_journals":
                    d = str(args.get("date") or "").strip()
                    if d:
                        res = get_journal_for_date(db, d)
                    else:
                        res = list_journals_overview(db, days_limit=30)
                elif name == "cortex_get_habits":
                    from atlas.cortex.habits_sync import compile_habits_markdown

                    hdata = list_habits(db)
                    active = [h for h in hdata["items"] if h["status"] == "active"]
                    md = compile_habits_markdown(active, target_agent=str(args.get("agent") or "all"))
                    res = {"active_count": len(active), "compiled_markdown": md}
                else:
                    return _rpc_err(req_id, -32601, f"Unknown tool: {name}")
            return _rpc_ok(
                req_id,
                {"content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False)}], "isError": False},
            )
        except Exception as exc:
            return _rpc_ok(
                req_id,
                {"content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}], "isError": True},
            )

    return _rpc_err(req_id, -32601, f"Method not found: {method}")
