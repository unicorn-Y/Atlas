"""Rolling event groups. Exact links first, then anchored bilingual title overlap.

Candidate selection uses an inverted index rather than a quadratic all-pairs scan.
Only a group's representative is used for fuzzy joins (no single-link topic drift).
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .filter_engine import fold

ALIASES = {
    "release": ("released", "releases", "launches", "launch", "发布", "推出", "上线"),
    "weights": ("模型权重", "开源权重", "权重"),
    "open-source": ("open source", "open-source", "开源"),
    "free": ("免费", "限免", "free of charge"),
    "credits": ("免费额度", "额度", "credit"),
    "pricing": ("api 降价", "降价", "price cuts", "price cut"),
    "research": ("论文", "paper", "研究"),
    "reasoning": ("推理",), "model": ("模型",), "preview": ("预览",),
    "public-beta": ("公测", "public beta"), "video": ("视频",), "benchmark": ("基准",),
}
BORING = set("a an the to and of with for from in by is new now this its ai llm latest version official today just".split())
CJK = re.compile(r"[\u3400-\u9fff]+")


def timestamp(s):
    if isinstance(s, datetime):
        dt = s
    else:
        try:
            dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        except (TypeError, ValueError, OverflowError):
            return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def event_time(item):
    published, fetched = timestamp(item.get("published_at")), timestamp(item.get("fetched_at"))
    # A broken publisher clock must not keep a story permanently at the top.
    if published and fetched:
        return min(published, fetched)
    return published or fetched


def link_key(url):
    try:
        p = urlsplit(str(url))
        if p.scheme.lower() not in ("https", "http") or not p.hostname:
            return ""
        host = p.hostname.lower().removeprefix("www.")
        path = p.path.rstrip("/")
        if host == "github.com":
            m = re.fullmatch(r"/([\w.-]+)/([\w.-]+)(?:/(?:releases|tree|blob|issues|pull)(?:/.*)?)?", path)
            if m:
                return "gh:" + (m[1] + "/" + m[2].removesuffix(".git")).lower()
        if host in {"arxiv.org", "export.arxiv.org", "huggingface.co"}:
            m = re.fullmatch(r"/(?:abs|pdf|html|papers)/(\d{4}\.\d{4,5}|[a-z-]+/\d{7})(?:v\d+)?(?:\.pdf)?", path, re.I)
            if m:
                return "paper:" + m[1].lower()
        query = [(k,v) for k,v in parse_qsl(p.query, keep_blank_values=True)
                 if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid", "mc_cid", "mc_eid"}]
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), path or "/", urlencode(sorted(query)), ""))
    except ValueError:
        return ""


def title_features(title):
    s = fold(title)[:400]
    for tag, variants in ALIASES.items():
        for v in variants:
            pat = re.escape(v)
            if v.isascii():
                pat = r"(?<![a-z0-9])" + pat + r"(?![a-z0-9])"
            s = re.sub(pat, " " + tag + " ", s)
    tokens = set(re.findall(r"[a-z0-9]+(?:[.-][a-z0-9]+)*", s)) - BORING
    # Make 'Qwen3' and 'Qwen 3' comparable without losing version identities.
    for token in tuple(tokens):
        m = re.fullmatch(r"([a-z]+)-?(\d+(?:\.\d+)*)", token)
        if m:
            tokens.discard(token)
            tokens.update(m.groups())
    for part in CJK.findall(s):
        tokens.update(part[i:i+2] for i in range(len(part)-1))
    return tokens


def group_items(items, *, threshold=0.57, window_hours=24):
    if not 0 < threshold <= 1 or not 1 <= window_hours <= 168:
        raise ValueError("聚类窗口或阈值无效")
    groups = []
    links, postings = {}, defaultdict(list)
    for item in sorted(items, key=lambda i: (event_time(i), i["id"])):
        t = event_time(item)
        key = link_key(item.get("canonical_url") or item.get("url"))
        tokens = title_features(item.get("title"))
        ids = Counter()
        for tok in tokens:
            # Newest strong candidates suffice for common one-word topics.
            ids.update(postings[tok][-64:])
        i = links.get(key) if key else None
        if i is not None and t - groups[i]["start"] > window_hours*3600:
            i = None
        if i is None and len(tokens) >= 2:
            best = (0.0, -1)
            for j,_ in ids.most_common(64):
                other = groups[j]
                ref = other["tokens"]
                if t - other["start"] > window_hours*3600:
                    continue
                a, b = ({w for w in x if re.fullmatch(r"\d+(?:\.\d+)*", w)} for x in (tokens, ref))
                if a and b and a != b:
                    continue
                overlap = ref & tokens
                if not any(w not in ALIASES and w not in {"open", "source", "public", "beta"} and
                           (not w.isdigit()) for w in overlap):
                    continue
                score = len(overlap) / len(ref | tokens)
                if len(overlap) >= 2 and score >= threshold and (score,-j) > best:
                    best, i = (score,-j), j
        if i is None:
            i = len(groups)
            groups.append({"tokens": tokens, "start": t, "members": []})
            for tok in tokens:
                postings[tok].append(i)
        groups[i]["members"].append(item)
        if key:
            links[key] = i
    return [g["members"] for g in groups]


def describe(members, now_ts):
    representative = members[0]
    times = [event_time(i) for i in members]
    # DB upsert preserves the original fetched_at: these are first detections per
    # source mention, not repeated poll times and not the publisher's release date.
    observed = [timestamp(i.get("fetched_at")) or t for i,t in zip(members,times)]
    in_window = lambda seconds: [i for i,t in zip(members,times) if now_ts-seconds <= t <= now_ts]
    recent, hourly = in_window(900), in_window(3600)
    return {
        "id": "rcl-" + hashlib.sha256(representative["id"].encode()).hexdigest()[:24],
        "representative_item_id": representative["id"], "title": representative["title"],
        "url": representative["url"], "first_seen_at": iso(min(observed)), "last_seen_at": iso(max(observed)),
        "platforms": sorted({i["platform"] for i in members}), "source_count": len({i["source_id"] for i in members}),
        "item_count": len(members),
        "mention_velocity": {"mentions_15m": len(recent), "mentions_1h": len(hourly),
                             "sources_15m": len({i["source_id"] for i in recent}),
                             "sources_1h": len({i["source_id"] for i in hourly})},
    }
