"""Atomically project the active (7-day UI) window, without touching user state.

Rebuild the affected clusters from item rows; never sum older aggregates on top of a
repoll. Rules/flags/cluster projections cannot be observed half-updated by readers.
"""
from __future__ import annotations

import json
import time

from .clustering import describe, group_items, iso, timestamp
from .filter_engine import DEFAULT_RULES_TEXT, evaluate, parse_rules
from .scoring import score_item


def _json(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def _list(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []


_JSON_COLS = {"score_reasons","platforms","mention_velocity","tags","matched_rules"}
_COLUMNS = ("id", "representative_item_id", "title", "url", "first_seen_at", "last_seen_at",
            "platforms", "source_count", "item_count", "mention_velocity", "score", "priority",
            "category", "score_reasons", "tags", "matched_rules")


def _project(rows, rules, now_ts):
    ready, matched, old = [], {}, set()
    blocked_rows, cluster_rows, item_rows = [], [], []
    for row in rows:
        item_id = row["id"]
        if row.get("cluster_id"):
            old.add(row["cluster_id"])
        # Urgency is a derived tag: do not allow it to feed itself into matching.
        row["tags"] = [s for s in _list(row.get("tags")) if s != "urgent"]
        m = evaluate(rules, row)
        matched[item_id] = m
        if m["blocked"] or row.get("is_dismissed"):
            blocked_rows.append((int(m["blocked"]), _json(m["matched_rules"]), _json(row["tags"]), item_id))
        else:
            ready.append(row)
    active = set()
    for members in group_items(ready):
        group = describe(members, now_ts)
        scored = []
        for it in members:
            match = matched[it["id"]]
            score = score_item(it,group,match,now_ts)
            tags = [*it["tags"], *(["urgent"] if score["urgent"] else [])]
            scored.append((it, score, tags))
        # Preserve existing ids through a late-arriving earlier mention and rule refreshes.
        # If a former group splits, only the first partition may keep the original id.
        inherited = sorted({i["cluster_id"] for i in members if i.get("cluster_id")} - active)
        cid = inherited[0] if inherited else group["id"]
        if cid in active:
            cid = group["id"] + "-split"
        group["id"] = cid
        active.add(cid)
        dominant = max(scored, key=lambda t:(t[1]["score"],t[0]["id"]))
        groups = list(dict.fromkeys(n for it,_,_ in [dominant,*scored] for n in matched[it["id"]]["matched_rules"]))
        category = groups[0] if groups else str(dominant[0].get("category") or "")
        group.update(score=dominant[1]["score"], priority=dominant[1]["priority"],
                     category=category, score_reasons=dominant[1]["score_reasons"],
                     tags=sorted({t for _,_,tags in scored for t in tags}), matched_rules=groups)
        cluster_rows.append(tuple(_json(group[k]) if k in _JSON_COLS else group[k] for k in _COLUMNS))
        for it, score, tags in scored:
            groups = matched[it["id"]]["matched_rules"]
            item_rows.append((cid,score["score"],score["priority"],_json(score["score_reasons"]),
                              _json(groups),_json(tags),it["id"]))
    return (blocked_rows, cluster_rows, item_rows, [(cid,cid) for cid in old-active],
            {"processed":len(rows),"clusters":len(active),"suppressed":sum(m["blocked"] for m in matched.values())})


def run_pipeline(db, *, now=None):
    """Compute without a writer lock; validate the same WAL snapshot before publishing.

    PRAGMA data_version comparisons are only meaningful on the same connection.
    BEGIN IMMEDIATE prevents another writer between validation and applying the plan.
    """
    now_ts = time.time() if now is None else float(now) if isinstance(now,(int,float)) else timestamp(now)
    cutoff = iso(now_ts-7*86400)
    for _ in range(3):
        with db.connect() as con:
            con.execute("BEGIN")
            version = con.execute("PRAGMA data_version").fetchone()[0]
            rule_row = con.execute("SELECT rules_text FROM radar_rules WHERE id='default'").fetchone()
            rows = [dict(r) for r in con.execute("SELECT * FROM radar_items WHERE published_at >= ? "
                    "OR ((published_at IS NULL OR published_at='') AND fetched_at >= ?)", (cutoff,cutoff))]
            con.rollback()
            plan = _project(rows,parse_rules(rule_row[0] if rule_row else DEFAULT_RULES_TEXT),now_ts)
            excluded, clusters, items, obsolete, stats = plan
            con.execute("BEGIN IMMEDIATE")
            with con:
                if con.execute("PRAGMA data_version").fetchone()[0] != version:
                    continue
                con.executemany("""UPDATE radar_items SET suppressed=?,cluster_id=NULL,matched_rules=?,
                    score=0,priority='P2',score_reasons='[]',tags=? WHERE id=?""",excluded)
                con.executemany(f"INSERT INTO radar_clusters ({','.join(_COLUMNS)}) "
                    f"VALUES ({','.join('?' for _ in _COLUMNS)}) ON CONFLICT(id) DO UPDATE SET "
                    + ",".join(f"{k}=excluded.{k}" for k in _COLUMNS if k != "id"),clusters)
                con.executemany("""UPDATE radar_items SET suppressed=0,cluster_id=?,score=?,priority=?,
                    score_reasons=?,matched_rules=?,tags=? WHERE id=?""",items)
                con.executemany("DELETE FROM radar_clusters WHERE id=? AND NOT EXISTS "
                    "(SELECT 1 FROM radar_items WHERE cluster_id=?)",obsolete)
                con.execute("DELETE FROM radar_briefs")
            return stats
    raise RuntimeError("雷达数据连续变更，本次未覆盖较新内容")
