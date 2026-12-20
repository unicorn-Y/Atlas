"""Local Radar API. The host's OriginGuard and remote-surface policy remain in force."""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Literal
from threading import Lock

_runtime_lock = Lock()

from fastapi import APIRouter, HTTPException, Query, Request

from atlas.radar.briefing import generate_radar_brief
from atlas.radar.cortex_bridge import save_item_to_cortex
from atlas.radar.db import RadarDB
from atlas.radar.filter_engine import DEFAULT_RULES_TEXT, cap_feed_page, parse_rules, test_rules_against_items
from atlas.radar.models import RadarSourceConfig
from atlas.radar.pipeline import run_pipeline
from atlas.radar.scheduler import RadarScheduler
from atlas.radar.sources.registry import validate_source

router = APIRouter(prefix="/api/radar", tags=["radar"])
_FIELDS = {"id", "name", "kind", "category", "enabled", "poll_interval_sec", "config_json"}
_CONFIG_KEYS = {"url", "channels", "bridge_url", "query", "list_id", "timeout_sec"}
_ITEM = ("id", "cluster_id", "source_id", "platform", "url", "title", "summary", "published_at",
         "fetched_at", "priority", "score", "score_reasons", "matched_rules", "is_read", "is_starred",
         "saved_to_cortex", "category")


def _runtime(request: Request):
    state = request.app.state
    with _runtime_lock:
        if not hasattr(state, "radar_db"):
            state.radar_db = RadarDB()
            state.radar_scheduler = RadarScheduler(state.radar_db, pipeline=run_pipeline)
    return state.radar_db, state.radar_scheduler


async def start_radar(app):
    # Respect the shared offline/test switch; manual reads remain available.
    if os.getenv("ATLAS_RADAR_SCHEDULER_ENABLED", os.getenv("ATLAS_SCHEDULER_ENABLED", "true")).lower() in {"0", "false", "off"}:
        return
    app.state.radar_db = await asyncio.to_thread(RadarDB)
    app.state.radar_scheduler = RadarScheduler(app.state.radar_db, pipeline=run_pipeline)
    await app.state.radar_scheduler.start()


async def stop_radar(app):
    scheduler = getattr(app.state, "radar_scheduler", None)
    if scheduler:
        await scheduler.stop()


async def _body(req, keys):
    # Reject opaque configuration and secrets without reflecting a rejected input.
    if req.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        raise HTTPException(415, "需要 JSON")
    raw = bytearray()
    async for chunk in req.stream():
        if len(raw) + len(chunk) > 32768:
            raise HTTPException(413, "配置过长")
        raw.extend(chunk)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError, UnicodeError):
        raise HTTPException(400, "JSON 无效") from None
    if not isinstance(value, dict) or value.keys() - keys:
        raise HTTPException(422, "不支持的字段")
    return value


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


def _item(row):
    result = {k: row[k] for k in _ITEM}
    for k in ("score_reasons", "matched_rules"):
        result[k] = _decode(result[k]) or []
    for k in ("is_read", "is_starred", "saved_to_cortex"):
        result[k] = bool(result[k])
    return result


def _rules(db):
    with db.connect() as c:
        row = c.execute("SELECT rules_text FROM radar_rules WHERE id='default'").fetchone()
    return row[0] if row else DEFAULT_RULES_TEXT


def _feed(db, mode, priority, category, platform, hours, q, unread_only, starred_only, limit, offset, cluster_id=""):
    after = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")
    predicates, args = ["i.is_dismissed=0", "i.suppressed=0", "COALESCE(NULLIF(i.published_at,''), i.fetched_at)>=?"], [after]
    for field, value in (("priority", None if priority == "all" else priority), ("platform", platform)):
        if value:
            predicates.append("i." + field + "=?")
            args.append(value)
    if category:
        predicates.append("(i.category=? OR EXISTS(SELECT 1 FROM json_each(i.matched_rules) WHERE value=?))")
        args.extend((category,category))
    if cluster_id:
        predicates.append("i.cluster_id=?")
        args.append(cluster_id)
    if unread_only:
        predicates.append("i.is_read=0")
    if starred_only:
        predicates.append("i.is_starred=1")
    if q.strip():
        predicates.append("i.id IN (SELECT value FROM json_each(?))")
        args.append(json.dumps(db.search_ids(q.strip())))
    where = " AND ".join(predicates)
    with db.connect() as c:
        # Collapse after filtering: a matching secondary mention may represent the event.
        base = "SELECT i.*,row_number() OVER (PARTITION BY COALESCE(NULLIF(i.cluster_id,''),i.id) ORDER BY i.score DESC,i.published_at DESC,i.id) AS n FROM radar_items i WHERE " + where
        query = "SELECT * FROM (" + base + ")" + (" WHERE n=1" if mode == "clusters" else "") + " ORDER BY score DESC,published_at DESC,id"
        use_cap = mode == "clusters" and not any((category, platform, q, starred_only, unread_only, cluster_id)) and priority == "all"
        if use_cap:
            def candidates():
                for row in c.execute(query,args):
                    entry = _item(row)
                    group = c.execute("SELECT matched_rules FROM radar_clusters WHERE id=?",(entry["cluster_id"],)).fetchone()
                    if group:
                        entry["matched_rules"] = _decode(group[0])
                    yield entry
            rows = cap_feed_page(candidates(), _rules(db), limit, offset)
        else:
            rows = [_item(r) for r in c.execute(query + " LIMIT ? OFFSET ?", [*args, limit, offset])]
        if mode == "clusters":
            for r in rows:
                cid = r["cluster_id"]
                cl = c.execute("SELECT source_count,item_count FROM radar_clusters WHERE id=?", (cid,)).fetchone()
                refs = c.execute("SELECT source_id,platform,title,url FROM radar_items WHERE cluster_id=? AND suppressed=0 AND is_dismissed=0 ORDER BY published_at DESC LIMIT 32", (cid,)).fetchall() if cid else []
                r.update(source_count=cl[0] if cl else 1, item_count=cl[1] if cl else 1,
                         mentions=[dict(m) for m in refs])
    return {"items": rows, "offset": offset, "limit": limit}


@router.get("/feed")
def feed(request: Request, mode: Literal["clusters", "items"]="clusters", priority: Literal["all","P0","P1","P2"]="all",
         category: str=Query("",max_length=120), platform: str=Query("",max_length=120), hours: int=Query(24,ge=1,le=168),
         q: str=Query("",max_length=256), unread_only: bool=False, starred_only: bool=False,
         limit: int=Query(50,ge=1,le=200), offset: int=Query(0,ge=0,le=100000), cluster_id: str=Query("",max_length=128)):
    return _feed(_runtime(request)[0], mode, priority, category, platform, hours, q, unread_only, starred_only, limit, offset, cluster_id)


@router.get("/boards")
def boards(request: Request, hours: int=Query(24,ge=1,le=168), priority: Literal["all","P0","P1","P2"]="all",
           category: str=Query("",max_length=120), q: str=Query("",max_length=256), starred_only: bool=False):
    db, _ = _runtime(request)
    health = {h.source_id: h for h in db.list_health()}
    after = (datetime.now(timezone.utc)-timedelta(hours=hours)).isoformat(timespec="seconds")
    ids = json.dumps(db.search_ids(q)) if q.strip() else None
    groups = {}
    with db.connect() as c:
        for s in db.list_sources():
            if not s.enabled:
                continue
            group = groups.setdefault(s.kind, {"platform":s.kind, "sources":[], "items":[], "count":0})
            where = "source_id=? AND suppressed=0 AND is_dismissed=0 AND COALESCE(NULLIF(published_at,''),fetched_at)>=?"
            args = [s.id, after]
            if priority != "all":
                where += " AND priority=?"
                args.append(priority)
            if category:
                where += " AND (category=? OR EXISTS(SELECT 1 FROM json_each(matched_rules) WHERE value=?))"
                args.extend((category,category))
            if starred_only:
                where += " AND is_starred=1"
            if ids is not None:
                where += " AND id IN (SELECT value FROM json_each(?))"
                args.append(ids)
            count = c.execute("SELECT count(*) FROM radar_items WHERE "+where, args).fetchone()[0]
            group["count"] += count
            group["sources"].append({"id":s.id, "name":s.name, "count":count,
                                     "last_success_at":getattr(health.get(s.id),"last_success_at",None)})
            group["items"].extend(_item(r) for r in c.execute("SELECT * FROM radar_items WHERE "+where+" ORDER BY published_at DESC,id LIMIT 20",args))
    for g in groups.values():
        g["items"] = sorted(g["items"], key=lambda r:r["published_at"] or r["fetched_at"],reverse=True)[:20]
    return {"boards":list(groups.values())}


@router.get("/brief")
def brief(request: Request, window_hours: int = Query(24, ge=1, le=168)):
    from atlas.radar.briefing import _select

    db, _ = _runtime(request)
    now = datetime.now(timezone.utc)
    fresh = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    with db.connect() as con:
        # Read the cached points and current selection on the same WAL snapshot.
        # Old cache rows have no fallback metadata; derive it without a migration.
        con.execute("BEGIN")
        row = con.execute(
            "SELECT * FROM radar_briefs WHERE window_hours=?", (window_hours,)
        ).fetchone()
        if row and row["generated_at"] >= fresh:
            effective, selected = _select(con, now.timestamp(), window_hours)
            try:
                points = _decode(row["points"])
            except ValueError:
                points = None
            if isinstance(points, list) and all(isinstance(point, dict) for point in points):
                if [point.get("cluster_id") for point in points] == [item["id"] for item in selected]:
                    return {
                        **dict(row),
                        "effective_window_hours": effective,
                        "fallback_used": effective != window_hours,
                        "points": points,
                    }
    return generate_radar_brief(db, window_hours, llm_config=False)


@router.post("/brief/refresh")
def refresh_brief(request: Request, window_hours: int = Query(24, ge=1, le=168)):
    return generate_radar_brief(_runtime(request)[0], window_hours)


def _public_source(s):
    # Explicit projection, never export arbitrary DB/config fields.
    d = asdict(s)
    cfg = d.get("config_json") or {}
    # URLs/queries may contain provider secrets even in unexpected positions.
    # These are write-only; omitting them on PUT preserves the existing value.
    safe = {}
    if isinstance(cfg,dict) and isinstance(cfg.get("channels"),list):
        safe["channels"] = [v for v in cfg["channels"] if isinstance(v,str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}",v)][:12]
    return {**{k:d[k] for k in _FIELDS-{"config_json"}}, "config_json":safe,
            "has_credentials":bool((s.kind=="x_latest" and os.getenv("ATLAS_RADAR_X_BEARER"))
                                   or (s.kind=="github" and os.getenv("GITHUB_TOKEN")))}


@router.get("/sources")
def sources(request: Request):
    return {"sources":[_public_source(s) for s in _runtime(request)[0].list_sources()]}


def _save(db, body, old=None):
    generated = old.id if old else "custom-"+uuid.uuid4().hex
    try:
        cfg = body.get("config_json",asdict(old)["config_json"] if old else {})
        if not isinstance(cfg,dict) or cfg.keys()-_CONFIG_KEYS:
            raise ValueError
        if not old and body.get("kind") not in {"rss","telegram","x_latest"}:
            raise ValueError
        if old and ("kind" in body and body["kind"]!=old.kind or "id" in body and body["id"]!=old.id):
            raise ValueError
        if old is None and "id" in body:
            raise ValueError
        values = {**({"name":"", "category":"AI", "enabled":True,"poll_interval_sec":900} if old is None else asdict(old)),**body,"id":generated,"config_json":cfg}
        if type(values["enabled"]) is not bool or type(values["poll_interval_sec"]) is not int or not 60 <= values["poll_interval_sec"] <= 86400:
            raise ValueError
        if any(not isinstance(values[k],str) or not values[k].strip() or len(values[k])>96 for k in ("name","category")):
            raise ValueError
        s = RadarSourceConfig(**values)
        validate_source(s)
    except (KeyError,TypeError,ValueError):
        raise HTTPException(422,"采集源配置无效；不接受凭据或非公开地址") from None
    db.save_source(s)
    return _public_source(s)


@router.post("/sources",status_code=201)
async def add_source(request: Request):
    payload = await _body(request,_FIELDS)
    return await asyncio.to_thread(_save,_runtime(request)[0],payload)


@router.put("/sources/{source_id}")
async def edit_source(source_id: str, request: Request):
    db,_ = _runtime(request)
    old = db.get_source(source_id)
    if not old:
        raise HTTPException(404,"采集源不存在")
    return await asyncio.to_thread(_save,db,await _body(request,_FIELDS),old)


@router.delete("/sources/{source_id}")
def delete_source(source_id: str, request: Request):
    db,_ = _runtime(request)
    if not db.get_source(source_id):
        raise HTTPException(404,"采集源不存在")
    db.delete_source(source_id)
    return {"ok":True}


@router.post("/sources/{source_id}/poll")
async def poll_source(source_id: str, request: Request):
    db,scheduler = _runtime(request)
    if not db.get_source(source_id):
        raise HTTPException(404,"采集源不存在")
    return await scheduler.poll_source(source_id)


@router.post("/poll-all")
async def poll_all(request: Request):
    return {"results":await _runtime(request)[1].poll_all_enabled()}


@router.get("/rules")
def rules(request: Request):
    return {"rules_text":_rules(_runtime(request)[0])}


async def _rule_input(request):
    text = (await _body(request,{"rules_text"})).get("rules_text")
    if not isinstance(text,str) or len(text)>16000:
        raise HTTPException(422,"规则格式无效")
    try:
        parse_rules(text)
    except (TypeError,ValueError,RecursionError):
        raise HTTPException(422,"无法解析规则") from None
    return text


@router.put("/rules")
async def put_rules(request: Request):
    db,_ = _runtime(request)
    text = await _rule_input(request)
    def apply():
        with db.transaction() as c:
            c.execute("INSERT INTO radar_rules(id,rules_text) VALUES ('default',?) ON CONFLICT(id) DO UPDATE SET rules_text=excluded.rules_text",(text,))
        run_pipeline(db)
    await asyncio.to_thread(apply)
    return {"rules_text":text}


@router.post("/rules/test")
async def test_rules(request: Request):
    db,_ = _runtime(request)
    text = await _rule_input(request)
    with db.connect() as c:
        items = [dict(r) for r in c.execute("SELECT id,title,summary,tags FROM radar_items ORDER BY fetched_at DESC LIMIT 1000")]
    for item in items:
        item["tags"] = [v for v in _decode(item["tags"]) if v != "urgent"]
    return await asyncio.to_thread(test_rules_against_items,text,items)


@router.post("/items/{item_id}/action")
async def action(item_id: str, request: Request):
    db,_ = _runtime(request)
    body = await _body(request,{"action","note","scope"})
    name = body.get("action")
    ops = {"read":("is_read",1),"unread":("is_read",0),"star":("is_starred",1),"unstar":("is_starred",0),"dismiss":("is_dismissed",1)}
    if not isinstance(name,str) or name not in {*ops,"save_to_cortex"}:
        raise HTTPException(422,"不支持的操作")
    scope = body.get("scope","item")
    if scope not in ("cluster","item") or (scope=="cluster" and name!="dismiss"):
        raise HTTPException(422,"操作范围无效")
    note = body.get("note","")
    if not isinstance(note,str) or len(note)>2000:
        raise HTTPException(422,"备注无效")
    with db.transaction() as c:
        if not c.execute("SELECT 1 FROM radar_items WHERE id=?", (item_id,)).fetchone():
            raise HTTPException(404,"条目不存在")
        if name in ops:
            field,value=ops[name]
            if scope=="cluster":
                c.execute("UPDATE radar_items SET is_dismissed=1 WHERE id=? OR cluster_id=(SELECT cluster_id FROM radar_items WHERE id=?)",(item_id,item_id))
            else:
                c.execute("UPDATE radar_items SET "+field+"=? WHERE id=?",(value,item_id))
    if name in ops:
        if name == "dismiss":
            await asyncio.to_thread(run_pipeline,db)
        return {"ok":True,"status":name}
    return await asyncio.to_thread(save_item_to_cortex,db,item_id,note)


def _error_code(value):
    allowed = {"timeout","unsafe_destination","unsupported_proxy","unsupported_encoding","response_too_large",
               "invalid_feed","channel_preview_unavailable","pipeline_failed"}
    return value if value in allowed or re.fullmatch(r"http_[1-5][0-9]{2}", value or "") else "collection_failed"


@router.get("/health")
def health(request: Request):
    db,_ = _runtime(request)
    names = {s.id:s.name for s in db.list_sources() if s.enabled}
    rows = [h for h in db.list_health() if h.source_id in names]
    return {"last_success_at":max((r.last_success_at for r in rows if r.last_success_at),default=None),
            "errors":[{"source_id":r.source_id,"name":names[r.source_id],"last_error":_error_code(r.last_error),
                       "consecutive_failures":r.consecutive_failures} for r in rows if r.consecutive_failures>0]}
