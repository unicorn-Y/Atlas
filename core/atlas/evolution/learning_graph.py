"""只读学习图谱：把「学到的东西」变成可直接渲染的节点/边，绝不进模型上下文。

两类一等节点：

* **技能**：来自技能索引元数据（``SKILL.md`` 的 name/category/description/related_skills，
  外加上一次使用时间与计数）；技能—技能边只来自声明的 ``related_skills``，两端都存在的才连。
* **记忆切片**：``MEMORY.md`` / ``USER.md`` 里 ``## 标题`` 切出的一段；记忆→技能边来自词法
  重叠（技能名命中加权，中英混合分词都过滤停用词）。

本模块是**只读**的：只 ``read``/``stat``，不调用模型、不写记忆库、不改技能文件。节点 id
由内容/名字确定性生成，输出 JSON 可序列化且与遍历顺序无关，:func:`render_timeline` 给出
终端时间线文本。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "MemorySlice",
    "SkillNode",
    "build_learning_graph",
    "dumps",
    "load_memory_slices",
    "load_skill_nodes",
    "memory_node_id",
    "render_timeline",
]

EXCLUDED_DIRS = frozenset({".git", ".archive", "node_modules", "__pycache__", ".pytest_cache"})
_FENCE = "---"
_MEMORY_EDGE_LIMIT = 4
_NAME_WEIGHT = 6
MAX_BODY_CHARS = 1_200
MAX_NODES = 5_000

_ZH_STOPWORDS = frozenset({
    "的", "了", "是", "我", "你", "他", "她", "它", "我们", "你们", "他们", "这", "那",
    "有", "和", "在", "与", "就", "都", "而", "及", "或", "一个", "不会", "到", "对",
    "为", "很", "也", "要", "会", "能", "可以", "什么", "哪些", "哪个", "怎么", "因为",
    "所以", "但是", "不过", "如果", "之前", "以前", "上次", "那个", "这个", "上面",
})
_EN_STOPWORDS = frozenset({
    "about", "after", "again", "also", "and", "any", "are", "been", "before", "but",
    "can", "could", "did", "does", "for", "from", "had", "has", "have", "how", "into",
    "its", "may", "might", "not", "our", "should", "that", "the", "their", "them",
    "then", "there", "these", "they", "this", "those", "was", "were", "what", "when",
    "where", "which", "who", "why", "with", "would", "you", "your", "use", "using",
})


@dataclass(frozen=True)
class SkillNode:
    """一个技能节点的只读元数据。"""

    name: str
    category: str = "general"
    source: str = "profile"
    description: str = ""
    timestamp: int | None = None
    use_count: int = 0
    state: str = "active"
    created_by: str | None = None
    pinned: bool = False
    related: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class MemorySlice:
    """``MEMORY.md`` / ``USER.md`` 里按 ``## 标题`` 切出的一段。"""

    source: str
    index: int
    heading: str
    body: str
    fingerprint: str
    timestamp: int | None = None


def memory_node_id(slice_: MemorySlice) -> str:
    """``memory:<source>:<index>:<fingerprint>``：位置定位出现、文本摘要定位身份。"""
    return f"memory:{slice_.source}:{slice_.index}:{slice_.fingerprint}"


def _skill_node_id(name: str) -> str:
    return f"skill:{name}"


def _to_epoch(value: Any) -> int | None:
    """数字/数字串/ISO 时间戳 → epoch 秒；其他 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return int((parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)).timestamp())


def _frontmatter(text: str) -> dict[str, Any]:
    """极简 YAML frontmatter 读取（只取本模块需要的标量/列表，失败按空处理）。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != _FENCE:
        return {}
    for index in range(1, len(lines)):
        if lines[index].strip() == _FENCE:
            block = "\n".join(lines[1:index])
            break
    else:
        return {}
    try:
        import yaml

        parsed = yaml.safe_load(block)
    except Exception:  # noqa: BLE001 - 元数据坏了只影响这一个节点
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _as_list(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        raw = value.strip().strip("[]").split(",")
    elif isinstance(value, (list, tuple)):
        raw = list(value)
    else:
        return ()
    return tuple(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))


def _metadata_field(front: Mapping[str, Any], key: str) -> Any:
    if key in front:
        return front[key]
    metadata = front.get("metadata")
    return metadata.get(key) if isinstance(metadata, Mapping) else None


def load_skill_nodes(roots: Iterable[tuple[str, Path]]) -> list[SkillNode]:
    """扫描技能根目录下的 ``SKILL.md``；同名技能先出现者胜，结果按名字排序。"""
    nodes: dict[str, SkillNode] = {}
    for source, root in roots:
        base = Path(root)
        if not base.is_dir():
            continue
        for skill_md in sorted(base.rglob("SKILL.md")):
            relative_parts = skill_md.relative_to(base).parts
            if EXCLUDED_DIRS.intersection(relative_parts):
                continue
            try:
                text = skill_md.read_text(encoding="utf-8-sig")
            except OSError:
                continue
            front = _frontmatter(text)
            name = str(front.get("name") or skill_md.parent.name).strip()
            if not name or name in nodes:
                continue
            try:
                timestamp = int(skill_md.stat().st_mtime)
            except OSError:
                timestamp = None
            category = str(
                _metadata_field(front, "category")
                or (relative_parts[-3] if len(relative_parts) >= 3 else "general")
            )
            nodes[name] = SkillNode(
                name=name,
                category=category,
                source=source,
                description=str(front.get("description") or ""),
                timestamp=timestamp,
                use_count=int(_metadata_field(front, "use_count") or 0),
                state=str(_metadata_field(front, "state") or "active"),
                created_by=(
                    str(_metadata_field(front, "created_by"))
                    if _metadata_field(front, "created_by") else None
                ),
                pinned=bool(_metadata_field(front, "pinned") or False),
                related=_as_list(front.get("related_skills")),
            )
            if len(nodes) >= MAX_NODES:
                return sorted(nodes.values(), key=lambda node: node.name)
    return sorted(nodes.values(), key=lambda node: node.name)


def _has_body(lines: Sequence[str]) -> bool:
    """前导区只有标题/空行时不算一段（``# 记忆`` 这种文件标题不该变成切片）。"""
    return any(line.strip() and not line.lstrip().startswith("#") for line in lines)


def _split_slices(text: str) -> list[tuple[str, str]]:
    """按 ``## 标题`` 切片；首个标题前有正文时也算一段（标题为空）。"""
    slices: list[tuple[str, str]] = []
    heading = ""
    buffer: list[str] = []
    for line in text.splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            if _has_body(buffer):
                slices.append((heading, "\n".join(buffer).strip()))
            heading = match.group(1).strip()
            buffer = []
            continue
        buffer.append(line)
    if _has_body(buffer):
        slices.append((heading, "\n".join(buffer).strip()))
    return slices


def load_memory_slices(files: Iterable[tuple[str, Path]]) -> list[MemorySlice]:
    """读取（只读）记忆文件并切成段；``files`` 是 ``(source, path)``，顺序决定 index。"""
    slices: list[MemorySlice] = []
    for source, path in files:
        target = Path(path)
        try:
            text = target.read_text(encoding="utf-8-sig")
            timestamp = int(target.stat().st_mtime)
        except OSError:
            continue
        for heading, body in _split_slices(text):
            index = len(slices)
            digest = hashlib.sha256(f"{heading}\n{body}".strip().encode("utf-8")).hexdigest()[:12]
            slices.append(MemorySlice(
                source=source, index=index, heading=heading or target.stem,
                body=body[:MAX_BODY_CHARS], fingerprint=digest, timestamp=timestamp + index,
            ))
    return slices


def _tokens(text: str) -> set[str]:
    """中英混合词法 token：英文词 ≥3 字符 + 中文 2-gram，均过滤停用词。"""
    tokens: set[str] = set()
    for word in re.findall(r"[a-zA-Z][a-zA-Z0-9_]{2,}", text or ""):
        folded = word.casefold()
        if folded not in _EN_STOPWORDS:
            tokens.add(folded)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", text or ""):
        if run not in _ZH_STOPWORDS:
            tokens.add(run)
        for index in range(len(run) - 1):
            bigram = run[index:index + 2]
            if bigram not in _ZH_STOPWORDS:
                tokens.add(bigram)
    return tokens


def _skill_edges(nodes: Mapping[str, SkillNode]) -> list[tuple[str, str]]:
    """声明的 ``related_skills`` 边（两端都存在、去重、端点排序）。"""
    edges: set[tuple[str, str]] = set()
    for node in nodes.values():
        for target in node.related:
            if target in nodes and target != node.name:
                edges.add((min(node.name, target), max(node.name, target)))
    return sorted(edges)


def _memory_edges(
    slices: Sequence[MemorySlice], nodes: Mapping[str, SkillNode], limit: int = _MEMORY_EDGE_LIMIT,
) -> list[tuple[str, str]]:
    """每段记忆取词法重叠最高的前 ``limit`` 个技能（技能名命中加权）。"""
    prepared = [
        (node.name, _tokens(f"{node.name} {node.description}"), node.name.casefold())
        for node in nodes.values()
    ]
    edges: list[tuple[str, str]] = []
    for slice_ in slices:
        text = f"{slice_.heading}\n{slice_.body}"
        folded = text.casefold()
        tokens = _tokens(text)
        scored = []
        for name, skill_tokens, name_lower in prepared:
            score = (_NAME_WEIGHT if name_lower in folded else 0) + len(skill_tokens & tokens)
            if score > 0:
                scored.append((score, name))
        for _score, name in sorted(scored, key=lambda item: (-item[0], item[1]))[:limit]:
            edges.append((memory_node_id(slice_), _skill_node_id(name)))
    return edges


def _has_learning_signal(node: SkillNode) -> bool:
    """值得进图：被整理员/用户教的（agent/learn）或被真正用过。"""
    return node.created_by in {"agent", "learn"} or node.use_count > 0


def build_learning_graph(
    skills: Sequence[SkillNode],
    memory_slices: Sequence[MemorySlice] = (),
    *,
    exclude_sources: Sequence[str] = ("base",),
    require_learning_signal: bool = False,
    memory_edge_limit: int = _MEMORY_EDGE_LIMIT,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """组装 JSON 可序列化的图：确定性 id、排序后的节点/边、簇统计。"""
    excluded = {str(source) for source in exclude_sources}
    included = {
        node.name: node for node in skills
        if node.source not in excluded
        and (not require_learning_signal or _has_learning_signal(node))
    }
    graph_nodes: list[dict[str, Any]] = [
        {
            "id": _skill_node_id(node.name),
            "label": node.name,
            "kind": "skill",
            "category": node.category,
            "source": node.source,
            "description": node.description,
            "timestamp": node.timestamp,
            "useCount": node.use_count,
            "state": node.state,
            "createdBy": node.created_by,
            "pinned": node.pinned,
        }
        for node in sorted(included.values(), key=lambda item: item.name)
    ]
    skill_edges = _skill_edges(included)
    memory_edges = (
        _memory_edges(memory_slices, included, memory_edge_limit) if memory_slices else []
    )
    for slice_ in memory_slices:
        graph_nodes.append({
            "id": memory_node_id(slice_),
            "label": slice_.heading,
            "kind": "memory",
            "category": "memory",
            "source": slice_.source,
            "description": "",
            "timestamp": slice_.timestamp,
            "useCount": 0,
            "state": "active",
            "createdBy": "memory",
            "pinned": False,
        })
    graph_nodes.sort(key=lambda item: str(item["id"]))
    edges = [
        {"source": _skill_node_id(left), "target": _skill_node_id(right), "kind": "skill_skill"}
        for left, right in skill_edges
    ] + [
        {"source": source, "target": target, "kind": "memory_skill"}
        for source, target in sorted(memory_edges)
    ]
    clusters = Counter(node.category for node in included.values())
    if memory_slices:
        clusters["memory"] = len(memory_slices)
    linked = {endpoint for edge in skill_edges for endpoint in edge}
    total_skills = len(included) or 1
    stats = {
        "skills": len(included),
        "memory_nodes": len(memory_slices),
        "skill_skill_edges": len(skill_edges),
        "memory_skill_edges": len(memory_edges),
        "edges_per_skill": round(len(skill_edges) / total_skills, 3),
        "linked_skills": len(linked),
        "isolated_pct": round(100 * (len(included) - len(linked)) / total_skills, 1),
    }
    graph: dict[str, Any] = {
        "nodes": graph_nodes,
        "edges": edges,
        "clusters": [
            {"category": category, "count": count}
            for category, count in sorted(clusters.items(), key=lambda item: (-item[1], item[0]))
        ],
        "stats": stats,
    }
    if generated_at is not None:
        graph["generatedAt"] = generated_at
    return graph


def render_timeline(graph: Mapping[str, Any], *, max_items: int = 20) -> str:
    """终端时间线：按时间（未知时间排最后）再按 id 排序，一行一条。"""
    nodes = [node for node in graph.get("nodes") or () if isinstance(node, Mapping)]
    ordered = sorted(
        nodes,
        key=lambda node: (
            node.get("timestamp") is None,
            int(node.get("timestamp") or 0),
            str(node.get("id")),
        ),
    )
    lines = ["学习时间线"]
    for node in ordered[: max(0, int(max_items))]:
        stamp = _day(node.get("timestamp"))
        kind = "技能" if node.get("kind") == "skill" else "记忆"
        label = str(node.get("label") or node.get("id"))
        lines.append(f"{stamp}  {kind}  {label}")
    return "\n".join(lines)


def _day(timestamp: Any) -> str:
    try:
        seconds = int(timestamp)
    except (TypeError, ValueError):
        return "   未知   "
    return datetime.fromtimestamp(seconds, tz=UTC).strftime("%Y-%m-%d")


def dumps(graph: Mapping[str, Any]) -> str:
    """稳定 JSON 文本（键排序）；供调用方落盘或比对。"""
    return json.dumps(graph, ensure_ascii=False, sort_keys=True)
