"""Standard JSON-RPC 2.0 MCP server over stdio for Atlas Cortex.

Starts in <100ms, never affected by HTTP proxy settings, and connects directly to
the unified SQLite WAL database (`data/cortex/cortex.sqlite`).
"""

from __future__ import annotations

import json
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
    *HANDOFF_TOOLS,
    *EXPERIENCE_TOOLS,
    {
        "name": "cortex_search",
        "description": "Search across all multi-device, multi-agent sessions (Antigravity, Codex, ZCode, Hermes, DSH, PowerShell) using FTS5.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keyword, error message, file name, or topic (Chinese/English supported)."},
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


def _send(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle_tool(db: CortexDB, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name in ("cortex_lookup_experience", "cortex_report_experience"):
        return handle_experience(db, name, args)
    if name in ("cortex_list_projects", "cortex_handoff"):
        return handle_handoff(db, name, args)
    if name == "cortex_search":
        return search_with_experience(db,
            query=str(args.get("query") or ""),
            agent=str(args.get("agent") or "all"),
            limit=int(args.get("limit") or 15),
        )
    if name == "cortex_get_session":
        detail = db.get_session_detail(
            str(args.get("session_id") or ""), event_limit=int(args.get("limit") or 120),
            offset=int(args.get("offset") or 0), around_seq=args.get("around_seq"),
        )
        return detail or {"error": "session not found"}
    if name == "cortex_get_journals":
        d = str(args.get("date") or "").strip()
        if d:
            res = get_journal_for_date(db, d)
            if not args.get("detailed") and res.get("journal"):
                res["journal"] = {k: v for k, v in res["journal"].items() if k != "detailed_narrative"}
            return res
        return list_journals_overview(db, days_limit=30)
    if name == "cortex_get_habits":
        hdata = list_habits(db)
        active = [h for h in hdata["items"] if h["status"] == "active"]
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
                            "instructions": MCP_INSTRUCTIONS,
                            "serverInfo": {"name": "atlas-cortex", "version": "1.0.0"},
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
                try:
                    data = _handle_tool(db, name, args)
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                                "isError": False,
                            },
                        }
                    )
                except Exception as exc:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": req_id,
                            "result": {
                                "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                                "isError": True,
                            },
                        }
                    )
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
