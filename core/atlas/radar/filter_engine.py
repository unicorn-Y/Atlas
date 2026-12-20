"""Bounded, literal (never regex/eval) rules. Each line is one term, so phrases survive round trips."""
from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from functools import lru_cache


DEFAULT_RULES_TEXT = """!招聘
!代充
!培训班
!卖课
[模型与发布]
GPT
Claude
Gemini
DeepSeek
Qwen
Llama
开源权重
发布
release
[限时活动与羊毛]
限免
免费
免费额度
API 降价
内测
公测
邀请码
waitlist
free tier
credits
[Agent 与开发工具]
MCP
AI Agent
Coding Agent
Multi-Agent
Codex
Cursor
Claude Code
开源框架
CLI
SDK
[研究与前沿突破]
paper
benchmark
SOTA
reasoning
multimodal
视频生成"""


@dataclass(frozen=True)
class Group:
    name: str
    words: tuple[str, ...]
    required: tuple[str, ...]
    blocked: tuple[str, ...]
    cap: str = ""
    weight: int = 1


@dataclass(frozen=True)
class RuleSet:
    blocked: tuple[str, ...]
    groups: tuple[Group, ...]

    def as_dict(self):
        return asdict(self)


def _term(value):
    if not isinstance(value, str) or not (1 <= len(value.strip()) <= 100):
        raise ValueError("规则词须为 1–100 字符")
    s = value.strip()
    if any(c in s for c in "\r\n") or s.startswith(("[", "+", "!", "@", "#", "^")):
        raise ValueError("规则词包含保留符号")
    return s


def _terms(values):
    if not isinstance(values, (list, tuple)) or len(values) > 100:
        raise ValueError("每类最多 100 个词")
    return tuple(dict.fromkeys(_term(v) for v in values))


def parse_rules(value):
    if isinstance(value, RuleSet):
        return value
    if isinstance(value, str):
        if len(value) > 32768:
            raise ValueError("规则过长")
        if value.lstrip().startswith("{"):
            return parse_rules(json.loads(value))
        data = {"blocked": [], "groups": []}
        g = None
        for s in (line.strip() for line in value.splitlines()):
            if not s or s.startswith("#"):
                continue
            if s.startswith("[") and s.endswith("]"):
                g = {"name": s[1:-1], "words": [], "required": [], "blocked": []}
                data["groups"].append(g)
            elif s.startswith("!") and g is None:
                data["blocked"].append(s[1:])
            else:
                if g is None:
                    g = {"name": "默认", "words": [], "required": [], "blocked": []}
                    data["groups"].append(g)
                if s.startswith("@"):
                    g["cap"] = s[1:].strip()
                elif s.startswith("^"):
                    try:
                        g["weight"] = int(s[1:].strip())
                    except ValueError:
                        raise ValueError("组权重应为整数") from None
                else:
                    key = {"+": "required", "!": "blocked"}.get(s[0], "words")
                    g[key].append(s if key == "words" else s[1:])
        return parse_rules(data)
    if not isinstance(value, Mapping) or set(value) - {"blocked", "groups"}:
        raise ValueError("规则须为文本或规则对象")
    groups = value.get("groups", [])
    if not isinstance(groups, (tuple, list)) or len(groups) > 32:
        raise ValueError("最多 32 个规则组")
    result = []
    for g in groups:
        if not isinstance(g, Mapping) or set(g) - {"name", "words", "required", "blocked", "cap", "weight"}:
            raise ValueError("规则组字段无效")
        name = _term(g.get("name"))
        if name in {v.name for v in result} or "[" in name or "]" in name:
            raise ValueError("规则组名称重复或无效")
        cap = str(g.get("cap", "")).strip()
        if cap and (not re.fullmatch(r"[1-9][0-9]{0,2}%?", cap) or
                    (cap.endswith("%") and int(cap[:-1]) > 100)):
            raise ValueError("上限示例：@3 或 @30%")
        w = g.get("weight", 1)
        if type(w) is not int or not 1 <= w <= 5:
            raise ValueError("组权重应为 1–5")
        result.append(Group(name, _terms(g.get("words", ())), _terms(g.get("required", ())),
                            _terms(g.get("blocked", ())), cap, w))
    return RuleSet(_terms(value.get("blocked", ())), tuple(result))


def rules_to_text(value):
    rules = parse_rules(value)
    out = ["!" + v for v in rules.blocked]
    for g in rules.groups:
        out += [f"[{g.name}]", *g.words, *("+" + v for v in g.required), *("!" + v for v in g.blocked)]
        if g.cap:
            out.append("@" + g.cap)
        if g.weight != 1:
            out.append("^" + str(g.weight))
    return "\n".join(out)


def fold(text):
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


@lru_cache(maxsize=1024)
def _pattern(raw):
    term = fold(raw)
    # English tokens do not accidentally match 'agent' in 'reagent'; CJK needs substrings.
    left = r"(?<![a-z0-9])" if re.match(r"[a-z0-9]", term) else ""
    right = r"(?![a-z0-9])" if re.search(r"[a-z0-9]$", term) else ""
    return re.compile(left + re.escape(term) + right)


def contains(text, raw):
    return bool(_pattern(raw).search(text))


def evaluate(rules, item):
    text = fold(f"{item.get('title', '')} {item.get('summary', '')} {item.get('tags', '')}")
    blocked = [s for s in rules.blocked if contains(text, s)]
    matches, weight, required = [], 0, False
    local_blocks = []
    if not blocked:
        for g in rules.groups:
            if not all(contains(text, s) for s in g.required):
                continue
            if g.words and not any(contains(text, s) for s in g.words):
                continue
            if g.words or g.required:
                veto = [s for s in g.blocked if contains(text, s)]
                if veto:
                    local_blocks.extend(veto)
                    continue
                matches.append(g.name)
                weight = max(weight, g.weight)
                required |= bool(g.required)
    if not matches:
        blocked.extend(local_blocks)
    return {"matched_rules": matches, "blocked": bool(blocked), "blocked_by": blocked,
            "weight": weight, "required": required}


def test_rules_against_items(rules_text, items):
    rules = parse_rules(rules_text)
    samples = []
    matched = blocked = total = 0
    for raw in items:
        item = asdict(raw) if hasattr(raw, "__dataclass_fields__") else dict(raw)
        result = evaluate(rules, item)
        total += 1
        matched += bool(result["matched_rules"])
        blocked += result["blocked"]
        if len(samples) < 12 and (result["matched_rules"] or result["blocked"]):
            samples.append({"id": item.get("id"), "title": item.get("title"), **result})
    return {"total": total, "matched_count": matched, "blocked_count": blocked, "samples": samples}


def cap_feed_page(rows, rules, limit, offset=0):
    """Stable score-ordered diversity pages. Deferred results occupy a later page
    instead of disappearing or moving when requesting another offset.

    Offsets count page slots, including empty slots when all topics hit their caps.
    """
    if limit <= 0 or offset < 0:
        return []
    target, slot = divmod(offset,limit)
    caps = {g.name: (max(1, math.floor(limit * int(g.cap[:-1]) / 100)) if g.cap.endswith("%") else int(g.cap))
            for g in parse_rules(rules).groups if g.cap}
    occupied, counts, earliest = Counter(), Counter(), Counter()
    first_free = 0
    out = []
    for row in rows:
        names = row.get("matched_rules") or []
        if isinstance(names, str):
            names = json.loads(names)
        topics = {k for k in names if k in caps}
        page = max([first_free, *(earliest[k] for k in topics)])
        while page <= target + 1 and (occupied[page] >= limit or any(counts[page,k] >= caps[k] for k in topics)):
            page += 1
        if page > target + 1:
            continue
        position = page*limit + occupied[page]
        if offset <= position < offset + limit:
            out.append((position,row))
        occupied[page] += 1
        for k in topics:
            counts[page,k] += 1
            while earliest[k] <= target+1 and counts[earliest[k],k] >= caps[k]:
                earliest[k] += 1
        while first_free <= target+1 and occupied[first_free] >= limit:
            first_free += 1
        if first_free*limit >= offset+limit:
            break
    return [row for _,row in sorted(out, key=lambda x:x[0])]


def cap_default_feed(rows, rules, page_size):
    return cap_feed_page(rows,rules,page_size)
