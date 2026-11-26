"""HPACK-60 learning-graph tests: real temp files, expected edges, determinism, read-only."""

from __future__ import annotations

import json

import pytest

from atlas.evolution import learning_graph as lg


def _write_skill(
    root, dirname: str, name: str, *, description: str = "", related: tuple[str, ...] = (),
    use_count: int = 0, created_by: str | None = None, category: str = "general",
) -> str:
    path = root / dirname / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"name: {name}", f"description: {description}", f"category: {category}"]
    if related:
        lines.append(f"related_skills: [{', '.join(related)}]")
    if use_count:
        lines.append(f"metadata:\n  use_count: {use_count}")
    if created_by:
        lines.append(f"metadata:\n  created_by: {created_by}")
    lines.extend(["---", "", f"# {name}", "", "body"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def _fixture_tree(tmp_path):
    base = tmp_path / "base-skills"
    profile = tmp_path / "profile-skills"
    _write_skill(base, "core", "core", description="base bundled skill", use_count=50)
    _write_skill(profile, "alpha", "alpha", description="database migration",
                 related=("beta",), use_count=2)
    _write_skill(profile, "beta", "beta", description="PostgreSQL tuning",
                 related=("alpha",), created_by="agent")
    _write_skill(profile, "gamma", "gamma", description="unrelated", related=("missing",))
    memory_dir = tmp_path / "memories"
    memory_dir.mkdir()
    (memory_dir / "MEMORY.md").write_text(
        "# 记忆\n\n## 数据库偏好\n用户偏好 PostgreSQL，迁移用 alembic。\n\n"
        "## 部署\n蓝绿发布，回滚靠旧槽位。\n",
        encoding="utf-8",
    )
    (memory_dir / "USER.md").write_text(
        "## 我\n用户喜欢简洁的回答。\n",
        encoding="utf-8",
    )
    return base, profile, memory_dir


@pytest.mark.unit
def test_graph_edges_from_related_skills_and_memory_overlap(tmp_path):
    base, profile, memory_dir = _fixture_tree(tmp_path)
    skills = lg.load_skill_nodes([("base", base), ("profile", profile)])
    slices = lg.load_memory_slices([
        ("memory", memory_dir / "MEMORY.md"),
        ("profile", memory_dir / "USER.md"),
    ])
    graph = lg.build_learning_graph(skills, slices)

    node_ids = {node["id"] for node in graph["nodes"]}
    assert node_ids == {
        "skill:alpha", "skill:beta", "skill:gamma",
        lg.memory_node_id(slices[0]), lg.memory_node_id(slices[1]), lg.memory_node_id(slices[2]),
    }
    assert "skill:core" not in node_ids  # base 源默认排除

    edges = {(edge["source"], edge["target"], edge["kind"]) for edge in graph["edges"]}
    assert edges == {
        ("skill:alpha", "skill:beta", "skill_skill"),
        (lg.memory_node_id(slices[0]), "skill:beta", "memory_skill"),
    }
    assert graph["stats"] == {
        "skills": 3, "memory_nodes": 3, "skill_skill_edges": 1, "memory_skill_edges": 1,
        "edges_per_skill": 0.333, "linked_skills": 2, "isolated_pct": 33.3,
    }
    assert json.loads(lg.dumps(graph)) == json.loads(json.dumps(graph, ensure_ascii=False))


@pytest.mark.unit
def test_graph_is_deterministic_across_input_order(tmp_path):
    base, profile, memory_dir = _fixture_tree(tmp_path)
    skills = lg.load_skill_nodes([("base", base), ("profile", profile)])
    slices = lg.load_memory_slices([
        ("memory", memory_dir / "MEMORY.md"),
        ("profile", memory_dir / "USER.md"),
    ])
    first = lg.build_learning_graph(skills, slices)
    shuffled = lg.build_learning_graph(list(reversed(skills)), list(reversed(slices)))
    # 记忆切片的 index 跟着文件顺序走，这里只比较同一份切片顺序下的确定性。
    again = lg.build_learning_graph(list(reversed(skills)), slices)
    assert lg.dumps(first) == lg.dumps(again)
    assert [node["id"] for node in first["nodes"]] == [node["id"] for node in again["nodes"]]
    assert len(shuffled["nodes"]) == len(first["nodes"])


@pytest.mark.unit
def test_builder_is_read_only(tmp_path):
    base, profile, memory_dir = _fixture_tree(tmp_path)
    paths = [*profile.rglob("SKILL.md"), *base.rglob("SKILL.md"),
             memory_dir / "MEMORY.md", memory_dir / "USER.md"]
    before = {str(path): (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    listing_before = sorted(str(item) for item in profile.rglob("*")) + sorted(
        str(item) for item in memory_dir.rglob("*")
    )

    skills = lg.load_skill_nodes([("base", base), ("profile", profile)])
    slices = lg.load_memory_slices([
        ("memory", memory_dir / "MEMORY.md"),
        ("profile", memory_dir / "USER.md"),
    ])
    graph = lg.build_learning_graph(skills, slices)
    assert lg.render_timeline(graph).startswith("学习时间线")

    after = {str(path): (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}
    assert after == before
    listing_after = sorted(str(item) for item in profile.rglob("*")) + sorted(
        str(item) for item in memory_dir.rglob("*")
    )
    assert listing_after == listing_before


@pytest.mark.unit
def test_learning_signal_filter_and_missing_relationships(tmp_path):
    _base, profile, _memory = _fixture_tree(tmp_path)
    skills = lg.load_skill_nodes([("profile", profile)])
    only_learned = lg.build_learning_graph(skills, (), require_learning_signal=True)
    assert {node["label"] for node in only_learned["nodes"]} == {"alpha", "beta"}
    # gamma 的 related_skills 指向不存在的技能：不产生边。
    assert all(edge["kind"] != "skill_skill" or "gamma" not in edge["source"]
               for edge in only_learned["edges"])
    assert lg.build_learning_graph(skills, (), exclude_sources=())["stats"]["skills"] == 3


@pytest.mark.unit
def test_render_timeline_is_ordered_and_mentions_every_node(tmp_path):
    base, profile, memory_dir = _fixture_tree(tmp_path)
    skills = lg.load_skill_nodes([("base", base), ("profile", profile)])
    slices = lg.load_memory_slices([("memory", memory_dir / "MEMORY.md")])
    graph = lg.build_learning_graph(skills, slices)
    text = lg.render_timeline(graph, max_items=100)
    lines = text.splitlines()
    assert lines[0] == "学习时间线"
    body = lines[1:]
    assert len(body) == len(graph["nodes"])
    assert any("技能  alpha" in line for line in body)
    assert any("记忆  数据库偏好" in line for line in body)
    stamps = [line[:10] for line in body]
    assert stamps == sorted(stamps)
