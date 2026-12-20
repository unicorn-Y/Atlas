"""Explicit owner action only. This module is never imported by ingestion or briefing."""
from __future__ import annotations

import hashlib
from urllib.parse import urlsplit, urlunsplit


def _write_card(item, note):
    from atlas.api.cortex_router import get_cortex_db
    from atlas.cortex.world_state import upsert_world_entity
    # Preserve provenance, not instructions. Do not import article/summary/body into
    # Cortex context. Never copy URL query, userinfo or fragments into persistent notes.
    p = urlsplit(item["url"])
    url = (urlunsplit((p.scheme,p.hostname or "",p.path,"","")) if p.scheme in {"http","https"} else "")
    ref = "radar:" + hashlib.sha256(item["id"].encode()).hexdigest()[:32]
    headline = " ".join(item["title"].split())[:130]
    upsert_world_entity(get_cortex_db(), {"key":ref,"kind":"雷达收藏","name":"雷达摘录：" + headline,
        "summary":("用户收藏的公开来源（标题未经核实）："+headline+"；原文："+url[:450]
                   + ("；我的备注：" + note[:900] if note else ""))[:1900]})
    return ref


def save_item_to_cortex(db, item_id, note=""):
    try:
        with db.transaction() as con:
            row = con.execute("SELECT id,title,url,saved_to_cortex FROM radar_items WHERE id=?", (item_id,)).fetchone()
            if row is None:
                return {"ok":False,"status":"not_found","message":"未找到该条目。"}
            item = dict(row)
            con.execute("UPDATE radar_items SET is_starred=1 WHERE id=?", (item_id,))
            if item["saved_to_cortex"]:
                return {"ok":True,"status":"already_saved","message":"此条目已收入记忆。"}
            try:
                _write_card(item, str(note or "").strip())
            except Exception:
                return {"ok":False,"status":"starred_only","message":"暂未收入记忆，已保留雷达星标。"}
            con.execute("UPDATE radar_items SET saved_to_cortex=1 WHERE id=?", (item_id,))
        return {"ok":True,"status":"saved","message":"已收入记忆并保留星标。"}
    except Exception:
        return {"ok":False,"status":"local_error","message":"无法确认保存状态，请检查雷达存储后再查看。"}
