"""Synthetic public-source records, local temporary DBs, no real LLM/account calls."""
from __future__ import annotations

import json
import time

import pytest

from atlas.radar import briefing, cortex_bridge, pipeline
from atlas.radar.clustering import describe, group_items, iso, link_key
from atlas.radar.db import RadarDB
from atlas.radar.filter_engine import (DEFAULT_RULES_TEXT, cap_feed_page, evaluate, parse_rules, rules_to_text,
                                      test_rules_against_items as preview)
from atlas.radar.models import RadarItem
from atlas.radar.scoring import score_item

pytestmark = pytest.mark.unit


@pytest.fixture
def db(tmp_path):
    return RadarDB(tmp_path/"radar.db")


def story(key, title, *, age=0, source="rss", url=None, now=None):
    t = iso((now or time.time())-age*60)
    return RadarItem(id=key,source_id=source,platform=source,external_id=key,title=title,url=url or
                     f"https://example.org/news/{key}",published_at=t,fetched_at=t,category="AI")


def test_keyword_roundtrip_and_group_veto():
    raw = "!卖课\n[工具]\nfree tier\n+agent\n+sdk\n!推广\n@40%\n^3\n[论文]\npaper\n@2"
    rules = parse_rules(raw)
    assert parse_rules(rules_to_text(json.loads(json.dumps(rules.as_dict())))) == rules
    assert evaluate(rules,{"title":"Agent SDK Free Tier"})["required"]
    assert not evaluate(rules,{"title":"Reagent SDK Free Tier"})["matched_rules"]
    assert not evaluate(rules,{"title":"Agent Free Tier"})["matched_rules"]
    assert evaluate(rules,{"title":"Agent SDK Free Tier 推广"})["blocked"]
    assert evaluate(rules,{"title":"Agent SDK Free Tier 推广 paper"})["matched_rules"] == ["论文"]
    assert evaluate(rules,{"title":"paper 卖课"})["blocked"]
    report = preview(raw, [story("1","agent sdk free tier"), story("2","卖课"),story("3","other")])
    assert (report["total"],report["matched_count"],report["blocked_count"]) == (3,1,1)
    for bad in ("[A]\nx\n@101%", "[A]\ny\n[A]\nz", "[A]\nx\n@0", "x"*33000):
        with pytest.raises(ValueError):
            parse_rules(bad)


def test_stable_diversity_pages():
    rows = [{"id":i,"matched_rules":["活动"] if i<6 else ["其他"]} for i in range(12)]
    rules = parse_rules("[活动]\n免费\n@50%")
    p1, p2 = (cap_feed_page(iter(rows),rules,4,off) for off in [0,4])
    assert [r["id"] for r in p1] == [0,1,6,7]
    assert [r["id"] for r in p2] == [2,3,8,9]


def test_bilingual_exact_and_negative_clusters():
    items = [story("en","Qwen 3 model released"),story("zh","Qwen3 模型发布",source="news"),
             story("other","Qwen 2 模型发布",source="paper"),
             story("other-day","Qwen 3 model released",age=1500)]
    groups = [set(i["id"] for i in g) for g in group_items([vars(i) for i in items])]
    assert {"en","zh"} in groups and {"other"} in groups and {"other-day"} in groups
    assert link_key("https://github.com/example/alpha/releases/tag/v2") == link_key("https://github.com/example/ALPHA")
    assert link_key("https://arxiv.org/pdf/2501.12345v3.pdf") == link_key("https://huggingface.co/papers/2501.12345")
    assert link_key("https://example.org/item?utm_source=test&id=1") == link_key("https://example.org/item?id=1")
    same = [vars(story("a","A",url="https://arxiv.org/abs/2501.12345")),
            vars(story("b","完全不同",url="https://huggingface.co/papers/2501.12345"))]
    assert len(group_items(same)) == 1


def test_freshness_velocity_and_urgency():
    now = int(time.time())
    first, second = (vars(story(k,"Qwen 免费额度公测",source=k,now=now)) for k in ["a","b"])
    c = describe([first,second],now)
    result = score_item(first,c,evaluate(parse_rules(DEFAULT_RULES_TEXT),first),now)
    assert result["urgent"] and result["priority"] == "P0"
    assert c["mention_velocity"] == {"mentions_15m":2,"mentions_1h":2,"sources_15m":2,"sources_1h":2}
    later = now+8*3600
    old = score_item(first,describe([first,second],later),evaluate(parse_rules(DEFAULT_RULES_TEXT),first),later)
    assert old["score"] < result["score"] and old["priority"]=="P2"
    amp = describe([first,first,first],now)
    assert amp["mention_velocity"]["sources_1h"] == amp["source_count"] == 1


def test_pipeline_rerun_and_stale_brief(db, monkeypatch):
    monkeypatch.delenv("ATLAS_CORTEX_LLM_URL",raising=False)
    monkeypatch.delenv("ATLAS_CORTEX_LLM_MODEL",raising=False)
    from atlas.cortex import llm_client
    monkeypatch.setattr(llm_client, "resolve_llm_config",lambda cfg:None)
    db.upsert_items([story("a","Qwen 3 model released"),story("b","Qwen3 模型发布",source="news"),
                     story("c","GPT 卖课"),story("d","SDK free tier",age=500)])
    assert pipeline.run_pipeline(db) == {"processed":4,"clusters":2,"suppressed":1}
    with db.transaction() as c:
        cid = c.execute("SELECT cluster_id FROM radar_items WHERE id='a'").fetchone()[0]
        c.execute("UPDATE radar_items SET is_starred=1,is_read=1 WHERE id='a'")
    db.upsert_item(story("a","Qwen 3 model released"))
    pipeline.run_pipeline(db)
    with db.connect() as c:
        assert tuple(c.execute("SELECT source_count,item_count FROM radar_clusters WHERE id=?",(cid,)).fetchone()) == (2,2)
        assert tuple(c.execute("SELECT is_starred,is_read,saved_to_cortex FROM radar_items WHERE id='a'").fetchone()) == (1,1,0)
    b = briefing.generate_radar_brief(db,2)
    assert b["mode"] == "rule_fallback" and [p["cluster_id"] for p in b["points"]] == [cid]
    assert "2 个来源" in b["points"][0]["text"]
    with db.transaction() as c:
        c.execute("UPDATE radar_items SET is_dismissed=1 WHERE id IN ('a','b')")
    pipeline.run_pipeline(db)
    fallback = briefing.generate_radar_brief(db, 2, False)
    assert fallback["fallback_used"] is True and fallback["effective_window_hours"] == 24
    assert len(fallback["points"]) == 1 and "SDK free tier" in fallback["points"][0]["text"]
    assert cid not in {p["cluster_id"] for p in fallback["points"]}


def test_concurrent_change_retried_without_lost_update(db, monkeypatch):
    db.upsert_item(story("a","model release"))
    orig = pipeline._project
    reads = []
    def intercept(*args):
        reads.append(True)
        if len(reads) == 1:
            # Independent real connection can write DURING clustering computation.
            with db.transaction() as conn:
                conn.execute("UPDATE radar_items SET is_dismissed=1 WHERE id='a'")
        return orig(*args)
    monkeypatch.setattr(pipeline,"_project",intercept)
    stats = pipeline.run_pipeline(db)
    assert len(reads) == 2 and stats["clusters"] == 0


@pytest.mark.parametrize("reply",["valid","bad_id","redirect","timeout"])
def test_configured_llm_citations_and_fallback(db,monkeypatch,reply):
    import httpx
    db.upsert_item(story("a","Example SDK free credits"))
    pipeline.run_pipeline(db)
    seen = []
    original = httpx.Client
    def handle(request):
        seen.append(request)
        payload = json.loads(request.content)
        assert "tools" not in payload and len(payload["messages"])==2
        event = json.loads(payload["messages"][1]["content"])[0]
        if reply=="redirect":
            return httpx.Response(302,headers={"Location":"https://other.example.org/chat"})
        if reply=="timeout":
            raise httpx.ReadTimeout("synthetic timeout")
        content=json.dumps([{"cluster_id":event["cluster_id"] if reply=="valid" else "unknown","text":"示例动态"}])
        return httpx.Response(200,json={"choices":[{"message":{"content":content}}]})
    monkeypatch.setattr(httpx,"Client",lambda **kw:original(transport=httpx.MockTransport(handle),**kw))
    result=briefing.generate_radar_brief(db,2,{"base_url":"https://provider.example.org/v1","model":"fixture"})
    assert result["mode"] == ("llm" if reply=="valid" else "rule_fallback")
    assert len(seen) == 1
    assert briefing.generate_radar_brief(db,2,{"base_url":"http://provider.example.org","model":"fixture"})["mode"] == "rule_fallback"
    assert len(seen) == 1


def test_explicit_bridge_fallback(db,monkeypatch):
    db.upsert_item(story("a","Example paper"))
    def failing(*args):
        raise OSError("private backend error detail")
    monkeypatch.setattr(cortex_bridge,"_write_card",failing)
    result = cortex_bridge.save_item_to_cortex(db,"a")
    assert result["status"]=="starred_only" and "private" not in str(result)
    assert cortex_bridge.save_item_to_cortex(db,"absent")["status"]=="not_found"
    with db.connect() as con:
        assert tuple(con.execute("SELECT is_starred,saved_to_cortex FROM radar_items").fetchone())==(1,0)


def test_explicit_bridge_real_isolated_cortex(db,tmp_path,monkeypatch):
    from atlas.api import cortex_router
    from atlas.cortex.db import CortexDB
    from atlas.cortex.world_state import list_world_entities
    cortex = CortexDB(tmp_path/"isolated"/"cortex.sqlite")
    monkeypatch.setattr(cortex_router,"get_cortex_db",lambda:cortex)
    db.upsert_item(story("a","公开的示例论文",url="https://example.org/paper?tracked=yes"))
    pipeline.run_pipeline(db)
    assert list_world_entities(cortex)==[]
    assert cortex_bridge.save_item_to_cortex(db,"a","读后备注")["status"]=="saved"
    assert cortex_bridge.save_item_to_cortex(db,"a")["status"]=="already_saved"
    entity, = list_world_entities(cortex)
    assert entity["version"]==1 and "读后备注" in entity["summary"] and "tracked=" not in entity["summary"]
    cortex.conn.close()


def test_late_backfill_is_discovered_now_but_not_presented_as_breaking(db):
    now = int(time.time())
    x = story("delayed","Qwen 开源权重",age=25*60,now=now)
    x.fetched_at=iso(now)
    db.upsert_item(x)
    pipeline.run_pipeline(db,now=now)
    with db.connect() as c:
        row=c.execute("SELECT first_seen_at,last_seen_at,priority,mention_velocity FROM radar_clusters").fetchone()
    assert row[0] == row[1] == iso(now)
    assert row[2]=="P2" and json.loads(row[3])["mentions_1h"]==0
    assert briefing.generate_radar_brief(db,2,False)["points"]==[]


@pytest.mark.parametrize(("age", "published", "expected"), [
    (12, "valid", "12 分钟前发布"),
    (189, "valid", "3 小时前发布"),
    (24 * 60 + 12, "valid", "1 天前发布"),
    (0, "", "来源未提供有效发布时间"),
    (0, "not-a-date", "来源未提供有效发布时间"),
    (-5, "valid", "来源发布时间晚于当前时间"),
])
def test_reasons_use_publication_not_today_ingest(age, published, expected):
    now = int(time.time())
    item = vars(story("clock", "背景访谈", age=age, now=now))
    item["fetched_at"] = iso(now)
    if published != "valid":
        item["published_at"] = published
    result = score_item(item, describe([item], now), evaluate(parse_rules(""), item), now)
    assert expected in result["score_reasons"]
    assert not any("前发现" in reason for reason in result["score_reasons"])
    assert result["priority"] == "P2"


def test_recent_priority_tiers_and_independent_evidence():
    now = int(time.time())
    rules = parse_rules(DEFAULT_RULES_TEXT)

    def rank(item, others=()):
        return score_item(item, describe([item, *others], now), evaluate(rules, item), now)

    announcement = vars(story("release", "Introducing GPT-8 model", source="openai", age=87,
                              url="https://openai.com/example", now=now))
    assert rank(announcement)["priority"] == "P0"
    assert "官方模型发布" in rank(announcement)["score_reasons"]
    indirect = {**announcement, "url": "https://openai.com.example.org/report"}
    assert rank(indirect)["priority"] == "P1"
    assert "官方模型发布" not in rank(indirect)["score_reasons"]

    project = vars(story("project", "Example project", source="github", age=119,
                         url="https://github.com/example/project", now=now))
    project["metrics_json"] = '{"stars":720}'
    assert rank(project)["priority"] == "P1"
    project["metrics_json"] = '{"stars":2}'
    assert rank(project)["priority"] == "P2"
    offer = vars(story("offer", "限时限免 API 额度", age=119, now=now))
    assert rank(offer)["priority"] == "P1"
    routine = vars(story("routine", "背景访谈", age=20, now=now))
    assert rank(routine, [dict(routine)])["priority"] == "P2"
    assert rank(routine, [{**routine, "source_id": "news"}])["priority"] in {"P0", "P1"}


def test_short_window_top5_fallback_and_publication_cutoff(db, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(briefing.time, "time", lambda: now)
    db.upsert_items([
        story(f"entry-{n}", f"Example {n} paper", age=360 + n, now=now) for n in range(7)
    ] + [story("yesterday", "已过截止时间", age=1441, now=now)])
    pipeline.run_pipeline(db, now=now)
    daily = briefing.generate_radar_brief(db, llm_config=False)
    short = briefing.generate_radar_brief(db, 2, False)
    assert (daily["window_hours"], daily["effective_window_hours"], daily["fallback_used"]) == (24, 24, False)
    assert (short["window_hours"], short["effective_window_hours"], short["fallback_used"]) == (2, 24, True)
    assert short["points"] == daily["points"] and len(short["points"]) == 5
    assert all("截止" not in p["text"] for p in short["points"])
    # A low-priority new mention is not a breaking headline.
    db.upsert_item(story("routine", "背景访谈", now=now))
    pipeline.run_pipeline(db, now=now)
    assert briefing.generate_radar_brief(db, 2, False)["fallback_used"] is True
    db.upsert_item(story("launch", "限时限免 API 额度", now=now))
    pipeline.run_pipeline(db, now=now)
    breaking = briefing.generate_radar_brief(db, 2, False)
    assert breaking["effective_window_hours"] == 2 and breaking["fallback_used"] is False
    assert len(breaking["points"]) == 1 and "限免" in breaking["points"][0]["text"]


def test_short_window_does_not_treat_an_undated_item_as_breaking(db):
    undated = story("undated", "限时限免 API 额度")
    undated.published_at = ""
    db.upsert_item(undated)
    pipeline.run_pipeline(db)
    result = briefing.generate_radar_brief(db, 2, False)
    assert result["fallback_used"] is True and len(result["points"]) == 1


def test_empty_daily_after_fallback(db):
    result = briefing.generate_radar_brief(db, 2, False)
    assert result["points"] == [] and result["effective_window_hours"] == 24
    assert result["fallback_used"] is True
    extended = briefing.generate_radar_brief(db, 72, False)
    assert extended["effective_window_hours"] == 72 and extended["fallback_used"] is False


def test_revalidate_scope_after_llm_finishes(db, monkeypatch):
    db.upsert_item(story("backfill", "每日回顾", age=180))
    pipeline.run_pipeline(db)

    def model(candidates, _config):
        db.upsert_item(story("breaking", "限免 今日开放注册", age=3))
        pipeline.run_pipeline(db)
        return [{"cluster_id": c["cluster_id"], "text": "旧候选"} for c in candidates]

    monkeypatch.setattr(briefing, "_llm_points", model)
    result = briefing.generate_radar_brief(db, 2)
    assert result["fallback_used"] is False and result["effective_window_hours"] == 2
    assert result["mode"] == "rule_fallback" and len(result["points"]) == 1
    assert "旧候选" not in result["points"][0]["text"] and "开放注册" in result["points"][0]["text"]
