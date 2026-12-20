"""Transparent scoring: publication freshness, independent velocity, one event signal and rules."""
from __future__ import annotations

import json
import math
import re
from urllib.parse import urlsplit

from .clustering import timestamp
from .filter_engine import contains, fold

URGENT = (
    "限时", "限免", "免费", "降价", "开放注册", "邀请码", "漏洞", "刚刚发布", "公测", "开源",
    "free tier", "free credits", "price cut", "open registration", "open source", "open-source",
    "public beta", "waitlist", "刚发布", "正式发布", "model release", "api credits", "new api",
)
RELEASE = (
    "introducing", "announcing", "introduces", "launch", "launches", "launched", "release", "releases",
    "released", "unveils", "available", "发布", "推出", "上线", "开放权重",
)
MODEL = re.compile(r"\b(?:gpt|claude|gemini|llama|qwen|deepseek|gemma|llm|models?|weights)(?![a-z])|模型|权重")
# An aggregator/category or a keyword in a headline does not establish first-party provenance.
OFFICIAL_HOSTS = {
    "openai": "openai.com", "deepmind": "deepmind.google", "anthropic": "anthropic.com",
    "hf_blog": "huggingface.co",
}


def _signal(item, content, words):
    title = fold(item.get("title"))
    try:
        host = urlsplit(item.get("url") or "").hostname or ""
    except ValueError:
        host = ""
    domain = OFFICIAL_HOSTS.get(item.get("source_id"))
    release = any(contains(title, term) for term in RELEASE) and MODEL.search(content)
    official = domain and (host == domain or host.endswith("." + domain))
    if release and official:
        return 32, "官方模型发布"
    metrics = item.get("metrics_json") or {}
    if isinstance(metrics, str):
        try:
            metrics = json.loads(metrics)
        except ValueError:
            metrics = {}
    stars = metrics.get("stars") if isinstance(metrics, dict) else None
    if item.get("platform") == "github" and host == "github.com" and type(stars) is int and stars >= 500:
        return 29, "新兴 GitHub 项目已获至少 500 星"
    if release:
        return 24, "模型发布动态"
    return (24, None) if words else (0, None)


def _publication(item, now):
    published = timestamp(item.get("published_at"))
    if not published:
        return 0, "来源未提供有效发布时间"
    if published > now:
        return 0, "来源发布时间晚于当前时间"
    age = int((now - published) / 60)
    freshness = 38 * math.exp(-math.log(2) * max(0, age - 30) / 180)
    if age < 1:
        label = "刚刚发布"
    elif age < 60:
        label = f"{age} 分钟前发布"
    elif age < 1440:
        label = f"{age // 60} 小时前发布"
    else:
        label = f"{age // 1440} 天前发布"
    return freshness, label


def score_item(item, cluster, match, now_ts):
    fresh, publication = _publication(item, now_ts)
    v = cluster["mention_velocity"]
    velocity = min(
        30,
        24 * (v["sources_1h"] >= 2)
        + 3 * min(2, max(0, v["sources_15m"] - 1))
        + 2 * min(3, max(0, v["sources_1h"] - 2)),
    )
    content = fold(f"{item.get('title', '')} {item.get('summary', '')}")
    words = [w for w in URGENT if contains(content, w)]
    signal, signal_reason = _signal(item, content, words)
    matched = match["matched_rules"]
    relevance = min(10, 4 + int(match["weight"]) + 3 * match["required"] + (len(matched) > 1)) if matched else 0
    score = min(100, round(fresh + velocity + signal + relevance, 1))
    sources = cluster["source_count"]
    reasons = [f"{sources} 源共现" if sources > 1 else "单源首报", publication]
    if velocity:
        reasons.append(f'近 1 小时 {v["sources_1h"]} 源升温')
    if signal_reason:
        reasons.append(signal_reason)
    if words:
        reasons.append("命中" + "/".join(words[:3]))
    if matched:
        reasons.append("主题：" + "、".join(matched))
    return {
        "score": score,
        "priority": "P0" if score >= 65 else "P1" if score >= 45 else "P2",
        "score_reasons": reasons,
        "urgent": bool(signal),
    }
