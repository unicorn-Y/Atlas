"""Offline compiler. UTF-8 byte length upper-bounds byte-level BPE text tokens."""
from __future__ import annotations

import json
import unicodedata
from datetime import datetime, timedelta, timezone

from .world_state import SCHEMA, _active, blocked, connection, denies

BEGIN = "<!-- atlas-cortex-brief:begin -->"
END = "<!-- atlas-cortex-brief:end -->"
MAX_TOKENS = 1200
WAKE = ("刚才/接着干：cortex_recent。",
        "历史细节：cortex_search。",
        "设备/冷门入口：cortex_world_query。",
        "无关新任务不拉记忆。",
        "/clean：本轮忽略历史资料，不调用记忆工具。")


def _line(value):
    value = "".join(" " if unicodedata.category(c) in {"Cc","Cf","Zl","Zp"} else c for c in str(value))
    # The compiler owns headings, markers, newlines and instruction structure.
    return " ".join(value.replace("<","‹").replace(">","›").replace("\x60","′").split())


def _bound(s):
    return len(s.encode("utf-8"))


def _short(s, budget):
    b = s.encode("utf-8")
    if len(b) <= budget:
        return s
    return b[:max(0,budget-3)].decode("utf-8","ignore") + "…"


def _pack(rows, budget, per_line):
    out = []
    for row in rows:
        room = min(per_line, budget - 1)
        if room < 14:
            break
        line = _short(row, room)
        budget -= _bound(line) + 1
        out.append(line)
    return out


def compile_brief(db, target_agent="all"):
    with connection(db, SCHEMA) as con:
        excluded, terms = denies(con)
        habits = []
        for r in con.execute("""SELECT * FROM habits WHERE status='active'
                             ORDER BY CASE strength WHEN 'must' THEN 0 WHEN 'prefer' THEN 1 ELSE 2 END,
                             locked DESC,updated_at DESC,id"""):
            scope = json.loads(r["scope_agents_json"] or '["all"]')
            if target_agent not in {"all","export"} and "all" not in scope and target_agent not in scope:
                continue
            if ("habit",r["id"].casefold()) not in excluded and not blocked(r["title"]+r["content"],terms):
                habits.append("- " + _line(r["title"]) + ": " + _line(r["content"]))
        cards = ["- " + _line((c["aliases"] or [c["key"]])[0]) + " → " + _line(c["name"]) + ": " + _line(c["summary"])
                 for c in _active(con)[:15]]
        today = datetime.now(timezone(timedelta(hours=8))).date()
        journals = ["- " + d + ": " + _line(title) for d,title in con.execute(
            "SELECT date,title FROM journals WHERE date BETWEEN ? AND ? ORDER BY date DESC LIMIT 5",
            ((today-timedelta(days=4)).isoformat(), today.isoformat()))
                    if ("journal",d) not in excluded and not blocked(title, terms)]
    # All fixed lines (including markers and final newline) count. Partition, then
    # redistribute available bytes rather than crowding the protocol off the end.
    sections = [("习惯",habits,175),("实体（资料）",cards,100),("近日标题（资料）",journals,70)]
    base = [BEGIN, *(s[0] for s in sections), *WAKE, END]
    free = MAX_TOKENS - _bound("\n".join(base)+"\n")
    caps = [int(free*.39),int(free*.46),0]
    caps[2] = free-sum(caps)
    wanted = [sum(min(_bound(r),limit)+1 for r in rows) for _,rows,limit in sections]
    extra = sum(max(0,c-w) for c,w in zip(caps,wanted))
    lines = [BEGIN]
    for i,(title, rows, limit) in enumerate(sections):
        allowance = min(extra, max(0,wanted[i]-caps[i]))
        extra -= allowance
        lines.append(title)
        available = caps[i]+allowance
        # Give every hot card a slot before giving early cards long descriptions.
        if i == 1 and rows:
            limit = min(limit,max(14, available//len(rows)-1))
        lines.extend(_pack(rows,available,limit))
    lines.extend([*WAKE, END])
    block = "\n".join(lines)+"\n"
    return {"compiled_markdown":block,"est_tokens":_bound(block),"max_tokens":MAX_TOKENS,
            "chars":len(block),"token_method":"utf8_byte_upper_bound"}
