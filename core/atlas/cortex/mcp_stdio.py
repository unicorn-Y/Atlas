"""Standard JSON-RPC 2.0 MCP server over stdio for Atlas Cortex.

Starts in <100ms, never affected by HTTP proxy settings, and connects directly to
the unified SQLite WAL database (`data/cortex/cortex.sqlite`).
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from atlas.cortex.db import CortexDB, resolve_db_path
from atlas.cortex.experience import (
    EXPERIENCE_TOOLS, MCP_INSTRUCTIONS, handle_experience, search_with_experience,
)
from atlas.cortex.projects import HANDOFF_TOOLS, handle_handoff
from atlas.cortex.habits_sync import compile_habits_markdown, create_habit, list_habits
from atlas.cortex.journals import get_journal_for_date, list_journals_overview

PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "cortex_search",
        "description": "Layered memory recall: prioritizes distilled procedures (SOPs/runbooks), world entities, active habits, and journal summaries first, then returns multi-term tokenized hits across all multi-device, multi-agent sessions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type":"string","description":"Prioritize hits in this workspace."},
                "query": {"type": "string", "description": "Natural keywords, workflow name, error message, file name, or topic (multi-word Chinese/English supported)."},
                "agent": {"type": "string", "default": "all", "description": "Optional filter: all | antigravity | codex | zcode | hermes | dsh | powershell"},
                "limit": {"type": "integer", "default": 15},
            },
            "required": ["query"],
        },
    },
    {
        "name": "cortex_get_session",
        "description": "Fetch full conversation messages and tool traces of a specific session_id returned by cortex_search.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "limit": {"type": "integer", "default": 120, "minimum": 1, "maximum": 2000},
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based event offset."},
                "tail": {"type":"boolean","default":False},
                "around_seq": {"type": "integer", "description": "Center page on a search result, overriding offset."},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "cortex_get_journals",
        "description": "Read distilled daily memory journals. Omit date to list recent journals; pass YYYY-MM-DD to read one day (set detailed=true for full chronological archive).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "Optional YYYY-MM-DD."},
                "detailed": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "cortex_get_habits",
        "description": "Get the user's active working habits and hard rules compiled for the calling agent.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent": {"type": "string", "default": "codex"},
            },
        },
    },
    {
        "name": "cortex_propose_habit",
        "description": "Propose a newly discovered user habit/preference into the user's candidate approval queue.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "enum": ["communication", "coding", "environment", "security", "ui_taste"]},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "strength": {"type": "string", "enum": ["must", "prefer", "hint"], "default": "prefer"},
                "source_note": {"type": "string", "default": ""},
            },
            "required": ["category", "title", "content"],
        },
    },
]


def _tool(name, description, properties, required=()):
    return dict(name=name, description=description, inputSchema=dict(type="object", properties=properties, required=list(required)))


TOOLS += [
    _tool("cortex_recent","Recent active sessions and last dialogue or errors.", {
        "hours":{"type":"number","default":24}, "agent":{"type":"string","default":"all"},
        "workspace":{"type":"string"}, "limit":{"type":"integer","default":15},
        "tail_events":{"type":"integer","default":3}}),
    _tool("cortex_world_query","Look up current entities and matching reusable procedures by key, alias or description.", {
        "query":{"type":"string"}, "limit":{"type":"integer","default":8}}, ["query"]),
    _tool("cortex_get_profile","Read active profile sections or the compact brief.",{
        "mode":{"type":"string","enum":["full","brief"],"default":"full"}}),
    _tool("cortex_revoke_memory","Mark one identified memory as revoked.",{
        "target_type":{"type":"string","enum":["world_entity","procedure","open_loop","journal","habit","fact","profile"]},
        "target_key":{"type":"string"}, "reason":{"type":"string"}, "superseded_by":{"type":"string"}},
        ["target_type","target_key"]),
    _tool("cortex_remember","Consolidate a verified reusable procedure (SOP/script/pitfalls) or update a world entity so future sessions recall and execute it immediately.",{
        "kind":{"type":"string","enum":["procedure","world_entity"],"default":"procedure"},
        "key":{"type":"string","description":"Stable slug key, e.g. dot_dispatch or laptop_hub."},
        "title":{"type":"string","description":"Short readable title (for procedure) or name (for world_entity)."},
        "summary":{"type":"string","description":"Concise one-line summary of what it is or does."},
        "triggers":{"type":"array","items":{"type":"string"},"description":"Aliases or trigger phrases."},
        "command":{"type":"string","description":"Executable command or fixed script path (for procedure)."},
        "steps":{"type":"array","items":{"type":"string"},"description":"Ordered actionable steps (for procedure)."},
        "pitfalls":{"type":"array","items":{"type":"string"},"description":"Known pitfalls and exact workarounds (for procedure)."},
        "verify":{"type":"string","description":"Verification check (for procedure)."},
        "workspace":{"type":"string","description":"Optional workspace scope."},
        "entity_kind":{"type":"string","description":"Entity category when kind=world_entity (device|service|project|environment|other)."}},
        ["kind","key","summary"]),
]
from atlas.cortex.sync_daemon import HubUnavailable, ensure_fresh_sync, hub_json


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def call_local_tool(db: CortexDB, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name in ("cortex_lookup_experience", "cortex_report_experience"):
        return handle_experience(db, name, args)
    if name in ("cortex_list_projects", "cortex_handoff"):
        return handle_handoff(db, name, args)
    if name in {"cortex_search","cortex_recent"}:
        ensure_fresh_sync(db)
    if name == "cortex_recent":
        return db.get_recent_sessions(**args)
    if name == "cortex_world_query":
        from .procedures import query_procedures
        from .world_state import query_world_entities
        lim = int(args.get("limit", 8))
        return {
            "items": query_world_entities(db, args["query"], limit=lim),
            "procedures": query_procedures(db, args["query"], limit=min(5, lim)),
        }
    if name == "cortex_get_profile":
        if args.get("mode") == "brief":
            from .brief_compiler import compile_brief
            return compile_brief(db)
        from .living_profile import get_living_profile
        return get_living_profile(db)
    if name == "cortex_revoke_memory":
        return {"ok":True, "tombstone":db.add_tombstone(**args)}
    if name == "cortex_remember":
        kind = str(args.get("kind") or "procedure").strip()
        if kind == "procedure":
            from .procedures import upsert_procedure
            payload = {
                "key": args.get("key", ""),
                "title": args.get("title") or args.get("key", ""),
                "summary": args.get("summary", ""),
                "triggers": args.get("triggers") or [],
                "command": args.get("command") or "",
                "steps": args.get("steps") or [],
                "pitfalls": args.get("pitfalls") or [],
                "verify": args.get("verify") or "",
                "workspace": args.get("workspace") or "",
            }
            return {"ok": True, "kind": "procedure", "item": upsert_procedure(db, payload)}
        if kind == "world_entity":
            from .world_state import upsert_world_entity
            payload = {
                "key": args.get("key", ""),
                "name": args.get("title") or args.get("name") or args.get("key", ""),
                "kind": args.get("entity_kind") or "other",
                "summary": args.get("summary", ""),
                "aliases": args.get("triggers") or args.get("aliases") or [],
            }
            return {"ok": True, "kind": "world_entity", "item": upsert_world_entity(db, payload)}
        raise ValueError(f"Unsupported remember kind: {kind}")
    if name == "cortex_search":
        from .procedures import query_distilled_memory
        query, agent = str(args.get("query") or ""), str(args.get("agent") or "all")
        limit = int(args.get("limit") or 15)
        workspace = str(args.get("workspace") or "")
        if workspace:
            result = db.search_events(query, agent, limit, workspace=workspace)
            if query.strip() and agent in ("", "all"):
                from .experience import lookup
                result["experiences"] = lookup(db, query, 2, automatic=True)["items"]
        else:
            result = search_with_experience(db, query, agent, limit)
        if query.strip() and agent in ("", "all"):
            distilled = query_distilled_memory(db, query, workspace=workspace, limit=min(5, limit))
            return {
                "query": result.get("query", query),
                "elapsed_ms": result.get("elapsed_ms", 0.0),
                "matched_mode": result.get("matched_mode", "exact"),
                "query_terms": result.get("query_terms", []),
                "procedures": distilled["procedures"],
                "entities": distilled["entities"],
                "habits": distilled["habits"],
                "journals": distilled["journals"],
                "total": result.get("total", 0),
                "hits": result.get("hits", []),
                "experiences": result.get("experiences", []),
            }
        return result

    if name == "cortex_get_session":
        detail = db.get_session_detail(
            str(args.get("session_id") or ""), event_limit=int(args.get("limit") or 120),
            offset=int(args.get("offset") or 0), tail=bool(args.get("tail",False)), around_seq=args.get("around_seq"),
        )
        return detail or {"error": "session not found"}
    if name == "cortex_get_journals":
        d = str(args.get("date") or "").strip()
        if d:
            if db.is_revoked("journal",d):
                return {"date":d,"journal":None}
            res = get_journal_for_date(db, d)
            if not args.get("detailed") and res.get("journal"):
                res["journal"] = {k: v for k, v in res["journal"].items() if k != "detailed_narrative"}
            return res
        result = list_journals_overview(db, days_limit=30)
        result["entries"] = [e for e in result["entries"] if not db.is_revoked("journal",e["date"])]
        result["journal_count"] = sum(e["has_journal"] for e in result["entries"])
        result["active_days"] = len(result["entries"])
        return result
    if name == "cortex_get_habits":
        hdata = list_habits(db)
        active = [h for h in hdata["items"] if h["status"] == "active" and not db.is_revoked("habit",h["id"])]
        md = compile_habits_markdown(active, target_agent=str(args.get("agent") or "codex"))
        return {"active_count": len(active), "compiled_markdown": md}
    if name == "cortex_propose_habit":
        created = create_habit(
            db,
            {
                "category": str(args.get("category") or "communication"),
                "title": str(args.get("title") or ""),
                "content": str(args.get("content") or ""),
                "strength": str(args.get("strength") or "prefer"),
                "scope_agents": ["all"],
                "status": "candidate",
                "source": "ai_extracted",
                "source_note": str(args.get("source_note") or "由外部 Agent 经 MCP 提议"),
            },
        )
        return {"ok": True, "queued_candidate": created}
    raise KeyError(f"Unknown tool: {name}")


# Compatibility for callers of the v1 local helper and four unlisted v1 tool names.
_handle_tool = call_local_tool
_READ_ONLY = {"cortex_recent","cortex_search","cortex_get_session","cortex_get_journals",
              "cortex_get_habits","cortex_world_query","cortex_get_profile","cortex_lookup_experience","cortex_list_projects"}


def _result(data,error=False):
    return {"content":[{"type":"text","text":json.dumps(data,ensure_ascii=False)}],"isError":error}


def mcp_tool_result(db, name, args, *, remote=False):
    try:
        if not isinstance(args,dict):
            raise ValueError("arguments must be an object")
        if remote and os.environ.get("ATLAS_CORTEX_HUB_URL"):
            # With pending local changes, recently interrupted work remains visible before the next push.
            pending = False
            if name in {"cortex_recent","cortex_search"}:
                ensure_fresh_sync(db)
                pending = bool(db.conn.execute("SELECT 1 FROM cortex_outbox LIMIT 1").fetchone())
            try:
                reply = hub_json("/mcp/cortex",{"jsonrpc":"2.0","id":1,"method":"tools/call",
                    "params":{"name":name,"arguments":args}})
                result = reply.get("result",{})
                if reply.get("id") != 1 or not isinstance(result.get("content"),list) or not isinstance(result.get("isError"),bool):
                    raise ValueError("invalid hub MCP response")
                if pending and not result["isError"]:
                    data = json.loads(result["content"][0]["text"])
                    local = call_local_tool(db,name,args)
                    key = "items" if name=="cortex_recent" else "hits"
                    rank = "updated_at" if key=="items" else "timestamp"
                    merged = {}
                    for hit in data[key]+local[key]:
                        k = (hit["session_id"],hit.get("seq"))
                        if k not in merged or hit.get(rank,0)>=merged[k].get(rank,0):
                            merged[k] = hit
                    data[key] = sorted(merged.values(),key=lambda h:
                        (bool(args.get("workspace")) and args["workspace"]==h.get("workspace"),h.get(rank,0)),
                        reverse=True)[:max(1,min(100,int(args.get("limit",15))))]
                    data["total"] = len(data[key])
                    return _result(data)
                return result
            except HubUnavailable:
                if name not in _READ_ONLY:
                    raise ValueError("hub write outcome unknown; not retried locally") from None
        return _result(call_local_tool(db,name,args))
    except Exception as exc:
        from .dlp import redact_text
        return _result({"ok":False,"error":redact_text(str(exc),300)},True)


def main() -> None:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    db = CortexDB(resolve_db_path())
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue

            req_id = req.get("id")
            method = req.get("method", "")
            params = req.get("params") or {}

            if method == "notifications/initialized" or req_id is None:
                continue
            if method == "initialize":
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "protocolVersion": req.get("params", {}).get("protocolVersion") or PROTOCOL_VERSION,
                            "capabilities": {"tools": {}},
                            "instructions": (
                                "Use cortex_search for layered memory recall (distilled procedures, entities, habits, journals first; raw sessions second). "
                                "After completing a reusable workflow or discovering environment pitfalls, call cortex_remember to consolidate it as a procedure or entity update. "
                                + MCP_INSTRUCTIONS
                            ),
                            "serverInfo": {"name": "atlas-cortex", "version": "2.1.0"},
                        },
                    }
                )
            elif method == "ping":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
            elif method == "resources/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}})
            elif method == "prompts/list":
                _send({"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}})
            elif method == "tools/call":
                name = str(params.get("name") or "")
                args = params.get("arguments") or {}
                _send({"jsonrpc":"2.0","id":req_id,"result":mcp_tool_result(db,name,args,remote=True)})
            else:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    }
                )
    finally:
        db.close()


if __name__ == "__main__":
    main()
