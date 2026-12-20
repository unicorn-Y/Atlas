"""0–100 transparent score: freshness 40, independent velocity 28, urgency 22, rules 10."""
from __future__ import annotations

import math
from .clustering import event_time, timestamp
from .filter_engine import contains, fold

URGENT = ("限时", "限免", "免费", "降价", "开放注册", "邀请码", "漏洞", "刚刚发布", "公测", "开源",
          "free tier", "free credits", "price cut", "open registration", "open source", "public beta", "waitlist",
          "刚发布", "正式发布", "model release", "api credits", "new api")


def score_item(item, cluster, match, now_ts):
    age = max(0, (now_ts-event_time(item))/60)
    fresh = 40 * math.exp(-math.log(2) * max(0,age-30)/180)
    v = cluster["mention_velocity"]
    velocity = min(28, (18 if v["sources_1h"] >= 2 else 0)
                   + 4*min(2,max(0,v["sources_15m"]-1)) + 2*min(3,max(0,v["sources_1h"]-2)))
    content = fold(item.get("title","") + " " + item.get("summary",""))
    words = [w for w in URGENT if contains(content, w)]
    # The same phrase in multiple translations is not multiple independent boosts.
    relevance = min(10, (4 + int(match["weight"]) + 3*match["required"] + (len(match["matched_rules"])>1))
                    if match["matched_rules"] else 0)
    score = round(fresh + velocity + 22*bool(words) + relevance, 1)
    age_seen = max(0, int((now_ts-timestamp(cluster["first_seen_at"]))/60))
    reasons = [f'{cluster["source_count"]} 源共现' if cluster["source_count"]>1 else "单源首报",
               f"{age_seen} 分钟前发现" if age_seen < 60 else f"{age_seen//60} 小时前发现"]
    if velocity:
        reasons.append(f'近 1 小时 {v["sources_1h"]} 源升温')
    if words:
        reasons.append("命中" + "/".join(words[:3]))
    if match["matched_rules"]:
        reasons.append("主题：" + "、".join(match["matched_rules"]))
    return {"score":score, "priority":"P0" if score >= 66 else "P1" if score >= 42 else "P2",
            "score_reasons":reasons, "urgent":bool(words)}
