"""DSH-style skill source ladder: .dsh/.agents roots, custom/runtime/bundled."""

from pathlib import Path

import pytest

from atlas.config import AtlasConfig
from atlas.skills import (
    PROJECT_SKILL_SOURCE_NAMES,
    SKILL_SOURCE_PRIORITY,
    SkillManager,
    SkillSource,
    default_skill_sources,
    project_skill_sources,
    skill_source_config_overrides,
)

pytestmark = pytest.mark.unit

# (ladder key, registered source name), highest priority first.
LADDER = (
    ("project-dsh", "project-dsh"),
    ("project-agents", "project-agents"),
    ("runtime", "runtime"),
    ("custom", "custom:custom-root"),
    ("user-dsh", "user-dsh"),
    ("user-agents", "user-agents"),
    ("bundled", "bundled"),
)


def write_skill(
    root: Path, name: str, description: str, extra: str = "", body: str | None = None,
) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "SKILL.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n"
        f"{body if body is not None else f'body of {name}'}\n",
        encoding="utf-8",
    )
    return path


def sources_by_name(**kwargs):
    return {source.name: source for source in default_skill_sources(**kwargs)}


def build_manager(sources: dict[str, SkillSource]) -> SkillManager:
    manager = SkillManager()
    for source in sources.values():
        manager.register_skill_source(source)
    manager.scan_skills_sync()
    return manager


def ladder_roots(tmp_path: Path) -> dict[str, Path]:
    workspace = tmp_path / "ws"
    home = tmp_path / "home"
    return {
        "project-dsh": workspace / ".dsh" / "skills",
        "project-agents": workspace / ".agents" / "skills",
        "runtime": tmp_path / "runtime-root",
        "custom": tmp_path / "custom-root",
        "user-dsh": home / ".dsh" / "skills",
        "user-agents": home / ".agents" / "skills",
        "bundled": tmp_path / "bundled-root",
    }


def ladder_sources(tmp_path: Path) -> dict[str, SkillSource]:
    roots = ladder_roots(tmp_path)
    return sources_by_name(
        workspace=tmp_path / "ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "home",
        custom_skill_dirs=[roots["custom"]],
        runtime_skills_dir=roots["runtime"],
        bundled_skills_dir=roots["bundled"],
    )


def write_ladder_copy(root: Path, source_name: str) -> None:
    if source_name == "bundled":
        # Bundled roots use the category layout: <root>/<category>/<skill>/SKILL.md.
        write_skill(root / "packaged", "ladder", f"copy from {source_name}")
    else:
        write_skill(root, "ladder", f"copy from {source_name}")


def test_dsh_project_roots_join_only_when_present_and_win_same_name(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    write_skill(workspace / ".dsh" / "skills", "shared", "dsh copy")
    write_skill(workspace / ".agents" / "skills", "shared", "agents copy")
    write_skill(workspace / ".claude" / "skills", "shared", "claude copy")

    sources = sources_by_name(
        workspace=workspace, atlas_home=tmp_path / "atlas", user_home=tmp_path / "home",
    )
    assert sources["project-dsh"].priority > sources["project-agents"].priority
    assert sources["project-agents"].priority > sources["claude-project"].priority

    manager = build_manager(sources)
    shared = manager.get_skill("shared")
    assert shared is not None
    assert shared.source == "project-dsh"
    assert shared.description == "dsh copy"

    empty = sources_by_name(
        workspace=tmp_path / "empty", atlas_home=tmp_path / "atlas", user_home=tmp_path / "home",
    )
    assert "project-dsh" not in empty and "project-agents" not in empty


def test_dsh_user_roots_follow_dsh_precedence(tmp_path: Path) -> None:
    home = tmp_path / "home"
    write_skill(home / ".dsh" / "skills", "user-shared", "user dsh")
    write_skill(home / ".agents" / "skills", "user-shared", "user agents")
    hermes = tmp_path / "hermes" / "skills"
    write_skill(hermes / "cat", "user-shared", "hermes copy")

    sources = sources_by_name(
        atlas_home=tmp_path / "atlas", user_home=home, hermes_skills_dir=hermes,
    )
    assert sources["user-dsh"].priority > sources["user-agents"].priority
    assert sources["user-agents"].priority > sources["hermes"].priority
    assert sources["hermes"].priority > sources["atlas"].priority

    manager = build_manager(sources)
    skill = manager.get_skill("user-shared")
    assert skill is not None and skill.source == "user-dsh"


def test_custom_runtime_and_bundled_roots_follow_the_ladder(tmp_path: Path) -> None:
    custom_a = tmp_path / "custom-a"
    custom_b = tmp_path / "custom-b"
    runtime = tmp_path / "runtime"
    bundled = tmp_path / "bundled"
    home = tmp_path / "home"
    write_skill(custom_a, "portable", "custom a")
    write_skill(custom_b, "portable", "custom b")
    write_skill(runtime, "portable", "runtime")
    # Category layout keeps the packaged source scannable.
    write_skill(bundled / "packaged", "portable", "bundled")
    write_skill(home / ".dsh" / "skills", "portable", "user dsh")

    sources = sources_by_name(
        atlas_home=tmp_path / "atlas",
        user_home=home,
        custom_skill_dirs=[custom_a, custom_b, tmp_path / "missing"],
        runtime_skills_dir=runtime,
        bundled_skills_dir=bundled,
    )
    # This used to be a conditional ("if user-dsh exists else True") that was
    # never exercised; the user-dsh root now exists, so the assertion is real.
    assert sources["runtime"].priority > sources["custom:custom-a"].priority
    assert sources["custom:custom-a"].priority > sources["user-dsh"].priority
    assert sources["custom:custom-b"].priority == sources["custom:custom-a"].priority
    assert sources["bundled"].priority < sources["atlas"].priority
    assert "custom:missing" not in sources

    manager = build_manager(sources)
    portable = manager.get_skill("portable")
    assert portable is not None and portable.source == "runtime"


def test_invocation_policy_survives_new_sources(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    write_skill(
        workspace / ".dsh" / "skills", "manual-only", "human only",
        "disable-model-invocation: true\nuser-invocable: false\n",
    )
    sources = sources_by_name(
        workspace=workspace, atlas_home=tmp_path / "atlas", user_home=tmp_path / "home",
    )
    manager = build_manager(sources)
    skill = manager.get_skill("manual-only")
    assert skill is not None
    assert skill.disable_model_invocation is True
    assert skill.user_invocable is False


def test_absent_dsh_roots_leave_the_source_list_unchanged(tmp_path: Path) -> None:
    names = [source.name for source in default_skill_sources(
        workspace=tmp_path / "empty-ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "empty-home",
    )]
    assert names == ["atlas", "library", "claude-user", "claude-project"]
    no_workspace = [source.name for source in default_skill_sources(
        atlas_home=tmp_path / "atlas", user_home=tmp_path / "empty-home",
    )]
    assert no_workspace == ["atlas", "library", "claude-user"]


def test_extension_config_absent_or_invalid_values_change_nothing(tmp_path: Path) -> None:
    defaults = [source.name for source in default_skill_sources(
        workspace=tmp_path / "empty-ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "empty-home",
    )]
    assert skill_source_config_overrides(None) == {}
    assert skill_source_config_overrides(AtlasConfig({})) == {}
    assert skill_source_config_overrides(
        AtlasConfig({"extensions": {"custom_skill_dirs": 42, "runtime_skills_dir": []}}),
    ) == {}

    overrides = skill_source_config_overrides(AtlasConfig({"extensions": {
        "custom_skill_dirs": [],
        "runtime_skills_dir": "   ",
        "bundled_skills_dir": str(tmp_path / "missing-bundled"),
    }}))
    assert overrides == {"bundled_skills_dir": str(tmp_path / "missing-bundled")}
    names = [source.name for source in default_skill_sources(
        workspace=tmp_path / "empty-ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "empty-home",
        **overrides,
    )]
    assert names == defaults


def test_extension_config_wires_custom_runtime_and_bundled_roots(tmp_path: Path) -> None:
    custom = tmp_path / "custom-root"
    runtime = tmp_path / "runtime-root"
    bundled = tmp_path / "bundled-root"
    write_skill(custom, "wired", "custom")
    write_skill(runtime, "wired", "runtime")
    write_skill(bundled / "packaged", "wired", "bundled")

    cfg = AtlasConfig({"extensions": {
        "custom_skill_dirs": [str(custom), str(tmp_path / "missing")],
        "runtime_skills_dir": str(runtime),
        "bundled_skills_dir": str(bundled),
    }})
    overrides = skill_source_config_overrides(cfg)
    assert overrides == {
        "custom_skill_dirs": [str(custom), str(tmp_path / "missing")],
        "runtime_skills_dir": str(runtime),
        "bundled_skills_dir": str(bundled),
    }
    # A single string is accepted like ``extensions.hermes_skills`` is.
    assert skill_source_config_overrides(
        AtlasConfig({"extensions": {"custom_skill_dirs": str(custom)}}),
    ) == {"custom_skill_dirs": [str(custom)]}

    sources = sources_by_name(
        workspace=tmp_path / "ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "home",
        **overrides,
    )
    assert "custom:custom-root" in sources
    assert "runtime" in sources
    assert "bundled" in sources
    assert "custom:missing" not in sources

    manager = build_manager(sources)
    wired = manager.get_skill("wired")
    assert wired is not None and wired.source == "runtime"


def test_external_skills_config_accepts_new_key_and_legacy_alias(tmp_path: Path) -> None:
    external = tmp_path / "external-root"
    legacy = tmp_path / "legacy-root"
    write_skill(external, "external-skill", "external root")
    write_skill(legacy, "legacy-skill", "legacy root")

    overrides = skill_source_config_overrides(
        AtlasConfig({"extensions": {"external_skills": str(external)}}),
    )
    assert overrides == {"external_skills_dir": str(external)}
    sources = sources_by_name(
        atlas_home=tmp_path / "atlas", user_home=tmp_path / "home", **overrides,
    )
    assert sources["hermes"].root == external

    legacy_overrides = skill_source_config_overrides(
        AtlasConfig({"extensions": {"hermes_skills": str(legacy)}}),
    )
    assert legacy_overrides == {"external_skills_dir": str(legacy)}

    both_overrides = skill_source_config_overrides(AtlasConfig({"extensions": {
        "external_skills": str(external),
        "hermes_skills": str(legacy),
    }}))
    assert both_overrides == {"external_skills_dir": str(external)}

    assert skill_source_config_overrides(
        AtlasConfig({"extensions": {"external_skills": ""}}),
    ) == {}


def test_project_sources_do_not_escape_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    sibling = tmp_path / "sibling"
    write_skill(sibling / ".dsh" / "skills", "sibling-dsh", "sibling dsh")
    write_skill(sibling / ".agents" / "skills", "sibling-agents", "sibling agents")
    # Only <workspace>/.dsh/skills is a project root; nested copies are not.
    write_skill(workspace / "nested" / ".dsh" / "skills", "nested-dsh", "nested dsh")
    write_skill(workspace / "nested" / ".agents" / "skills", "nested-agents", "nested agents")

    sources = sources_by_name(
        workspace=workspace, atlas_home=tmp_path / "atlas", user_home=tmp_path / "home",
    )
    assert "project-dsh" not in sources and "project-agents" not in sources
    manager = build_manager(sources)
    assert manager.get_skill("sibling-dsh") is None
    assert manager.get_skill("sibling-agents") is None
    assert manager.get_skill("nested-dsh") is None
    assert manager.get_skill("nested-agents") is None

    write_skill(workspace / ".dsh" / "skills", "own-dsh", "own dsh")
    write_skill(workspace / ".agents" / "skills", "own-agents", "own agents")
    sources = sources_by_name(
        workspace=workspace, atlas_home=tmp_path / "atlas", user_home=tmp_path / "home",
    )
    assert sources["project-dsh"].root == workspace / ".dsh" / "skills"
    assert sources["project-agents"].root == workspace / ".agents" / "skills"
    manager = build_manager(sources)
    assert manager.get_skill("own-dsh").source == "project-dsh"
    assert manager.get_skill("own-agents").source == "project-agents"
    assert manager.get_skill("sibling-dsh") is None


def test_runtime_root_is_a_filesystem_source_only(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime-root"
    missing = tmp_path / "missing-runtime"
    sources = sources_by_name(
        workspace=tmp_path / "ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "home",
        runtime_skills_dir=missing,
    )
    assert "runtime" not in sources

    # A plain file is not a skill root: the source gate is is_dir(), not a
    # provider call, so nothing can appear without an on-disk directory.
    runtime.write_text("not a directory", encoding="utf-8")
    sources = sources_by_name(
        workspace=tmp_path / "ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "home",
        runtime_skills_dir=runtime,
    )
    assert "runtime" not in sources

    runtime.unlink()
    runtime.mkdir()
    write_skill(runtime, "disk-only", "on disk")
    sources = sources_by_name(
        workspace=tmp_path / "ws",
        atlas_home=tmp_path / "atlas",
        user_home=tmp_path / "home",
        runtime_skills_dir=runtime,
    )
    assert sources["runtime"].root == runtime
    manager = build_manager(sources)
    skill = manager.get_skill("disk-only")
    assert skill is not None and skill.source == "runtime"
    assert Path(skill.path) == runtime / "disk-only" / "SKILL.md"
    runtime_skills = [
        item.name for item in manager.list_skills() if item.source == "runtime"
    ]
    assert runtime_skills == ["disk-only"]


def test_same_name_precedence_walks_the_whole_dsh_ladder(tmp_path: Path) -> None:
    roots = ladder_roots(tmp_path)
    for key, source_name in LADDER:
        write_ladder_copy(roots[key], source_name)

    sources = ladder_sources(tmp_path)
    present = [sources[source_name] for _key, source_name in LADDER]
    assert [source.priority for source in present] == [
        SKILL_SOURCE_PRIORITY[key] for key, _source_name in LADDER
    ]
    assert all(
        higher.priority > lower.priority
        for higher, lower in zip(present, present[1:])
    )

    manager = build_manager(sources)
    winner = manager.get_skill("ladder")
    assert winner is not None
    assert winner.source == "project-dsh"
    assert winner.description == "copy from project-dsh"
    assert Path(winner.path) == roots["project-dsh"] / "ladder" / "SKILL.md"


@pytest.mark.parametrize(
    ("higher", "lower"),
    list(zip(LADDER, LADDER[1:])),
    ids=[f"{high[0]}-beats-{low[0]}" for high, low in zip(LADDER, LADDER[1:])],
)
def test_adjacent_dual_source_same_name_prefers_higher_priority(
    tmp_path: Path,
    higher: tuple[str, str],
    lower: tuple[str, str],
) -> None:
    """Real two-source resolution: the higher ladder rung owns the duplicate."""
    higher_key, higher_name = higher
    lower_key, lower_name = lower
    roots = ladder_roots(tmp_path)
    write_ladder_copy(roots[higher_key], higher_name)
    write_ladder_copy(roots[lower_key], lower_name)

    sources = ladder_sources(tmp_path)
    assert sources[higher_name].priority > sources[lower_name].priority
    manager = SkillManager()
    manager.register_skill_source(sources[higher_name])
    manager.register_skill_source(sources[lower_name])
    manager.scan_skills_sync()

    winner = manager.get_skill("ladder")
    assert winner is not None
    assert winner.source == higher_name
    assert winner.description == f"copy from {higher_name}"
    assert Path(winner.path).parent.parent == roots[higher_key]


# ---------------------------------------------------------------------------
# Per-run workspace scoping: the desktop server no longer holds one global
# project source set; every run composes its own view from the session dir.
# ---------------------------------------------------------------------------


def test_project_skill_sources_only_cover_the_given_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    sibling = tmp_path / "sibling"
    write_skill(workspace / ".dsh" / "skills", "own-dsh", "dsh")
    write_skill(workspace / ".agents" / "skills", "own-agents", "agents")
    write_skill(sibling / ".dsh" / "skills", "sibling-dsh", "sibling")

    sources = {source.name: source for source in project_skill_sources(workspace)}
    assert set(sources) == {"claude-project", "project-dsh", "project-agents"}
    assert sources["project-dsh"].root == workspace / ".dsh" / "skills"
    assert sources["project-agents"].root == workspace / ".agents" / "skills"
    assert sources["claude-project"].root == workspace / ".claude" / "skills"
    assert sources["claude-project"].priority == SKILL_SOURCE_PRIORITY["claude-project"]
    assert project_skill_sources(None) == []


def test_workspace_views_isolate_same_name_winner_and_unique_skills(tmp_path: Path) -> None:
    base_dir = tmp_path / "atlas-root"
    write_skill(base_dir / "builtin", "base-only", "base")
    base = SkillManager(base_dir)
    workspace_a = tmp_path / "ws-a"
    workspace_b = tmp_path / "ws-b"
    write_skill(workspace_a / ".dsh" / "skills", "shared", "A dsh copy", body="A dsh body")
    write_skill(workspace_a / ".agents" / "skills", "shared", "A agents copy", body="A agents body")
    write_skill(workspace_a / ".dsh" / "skills", "only-a", "A only", body="A only body")
    write_skill(workspace_b / ".dsh" / "skills", "shared", "B dsh copy", body="B dsh body")
    write_skill(workspace_b / ".agents" / "skills", "only-b", "B only", body="B only body")

    view_a = base.with_sources(
        project_skill_sources(workspace_a),
        drop_sources=tuple(PROJECT_SKILL_SOURCE_NAMES),
    )
    view_b = base.with_sources(
        project_skill_sources(workspace_b),
        drop_sources=tuple(PROJECT_SKILL_SOURCE_NAMES),
    )

    shared_a = view_a.get_skill("shared")
    shared_b = view_b.get_skill("shared")
    assert (shared_a.source, shared_a.description) == ("project-dsh", "A dsh copy")
    assert (shared_b.source, shared_b.description) == ("project-dsh", "B dsh copy")
    assert view_a.get_skill("only-a") is not None
    assert view_a.get_skill("only-b") is None
    assert view_b.get_skill("only-b") is not None
    assert view_b.get_skill("only-a") is None
    assert len(view_a.list_skills()) == 2 + 1  # base + A's two project skills
    assert len(view_b.list_skills()) == 2 + 1
    # The shared base manager never acquires a workspace's project roots.
    assert base.get_skill("base-only") is not None
    assert base.get_skill("only-a") is None
    assert base.get_skill("only-b") is None


def test_with_sources_drop_removes_stale_project_family_from_the_view_only(tmp_path: Path) -> None:
    base = SkillManager(tmp_path / "atlas-root")
    stale_root = tmp_path / "old-default-ws" / ".dsh" / "skills"
    write_skill(stale_root, "stale", "old default workspace")
    base.register_skill_source(SkillSource(
        "project-dsh", stale_root, SKILL_SOURCE_PRIORITY["project-dsh"],
    ))
    base.scan_skills_sync()
    assert base.get_skill("stale") is not None

    # An unscoped view inherits the base ladder (existing with_sources contract).
    inherited = base.with_sources([])
    assert inherited.get_skill("stale") is not None
    dropped = base.with_sources([], drop_sources=tuple(PROJECT_SKILL_SOURCE_NAMES))
    assert dropped.get_skill("stale") is None
    assert dropped is not inherited
    # Dropping only changes the view; the base manager keeps its source.
    assert base.get_skill("stale") is not None


async def test_scoped_project_skill_activation_keeps_the_source_policy_gate(
    tmp_path: Path, monkeypatch,
) -> None:
    """An existing disable switch is not bypassed by the new scoped view."""
    from atlas import server
    from atlas.skills import source_policy

    monkeypatch.setattr(source_policy, "_path", lambda: tmp_path / "skill-source-policy.json")
    workspace = tmp_path / "ws"
    write_skill(workspace / ".dsh" / "skills", "blocked-skill", "blocked")
    base = SkillManager(tmp_path / "atlas-root")
    monkeypatch.setattr(server, "skill_mgr", base)
    monkeypatch.setattr(server, "skill_registry", None)
    monkeypatch.setattr(server, "mcp_client", None)
    source_policy.set_policy({"load": {"local": False}})

    with pytest.raises(PermissionError, match="source policy"):
        await server._resolve_active_skill_instructions(
            ["blocked-skill"], workspace=str(workspace),
        )


def _install_run_env(monkeypatch, tmp_path: Path, base: SkillManager):
    from types import SimpleNamespace

    from atlas import server
    from atlas.api.runtime import RuntimeManager

    runtime = RuntimeManager()
    sent: list[dict] = []

    async def spy_send(conn_id: str, envelope: dict) -> None:
        sent.append(envelope)

    async def spy_send_run(run, envelope: dict, fallback_conn_id: str) -> None:
        sent.append(envelope)

    monkeypatch.setattr(runtime, "send", spy_send)
    monkeypatch.setattr(runtime, "send_run", spy_send_run)
    monkeypatch.setattr(server, "runtime_mgr", runtime)
    monkeypatch.setattr(server, "memory", None)
    monkeypatch.setattr(server, "projects", None)
    monkeypatch.setattr(server, "model_mgr", SimpleNamespace(current_model="model"))
    monkeypatch.setattr(server, "orchestrator", None)
    monkeypatch.setattr(server, "skill_mgr", base)
    monkeypatch.setattr(server, "skill_registry", None)
    monkeypatch.setattr(server, "mcp_client", None)
    return server, runtime, sent


async def test_desktop_run_start_resolves_skills_in_the_session_workspace(
    tmp_path: Path, monkeypatch,
) -> None:
    """Actual run entry: same-name winner and unique Skills follow the run workspace."""
    base_dir = tmp_path / "atlas-root"
    write_skill(base_dir / "builtin", "base-only", "base")
    base = SkillManager(base_dir)
    workspace_a = tmp_path / "ws-a"
    workspace_b = tmp_path / "ws-b"
    write_skill(workspace_a / ".dsh" / "skills", "shared", "A dsh copy", body="A dsh body")
    write_skill(workspace_a / ".agents" / "skills", "shared", "A agents copy", body="A agents body")
    write_skill(workspace_a / ".dsh" / "skills", "only-a", "A only", body="A only body")
    write_skill(workspace_b / ".dsh" / "skills", "shared", "B dsh copy", body="B dsh body")
    write_skill(workspace_b / ".agents" / "skills", "only-b", "B only", body="B only body")
    server, runtime, sent = _install_run_env(monkeypatch, tmp_path, base)
    captured: dict = {}

    async def fake_execute(conn_id, run, content, model_id, **kwargs):
        captured.clear()
        captured.update(kwargs=kwargs, run=run, content=content, model_id=model_id)

    monkeypatch.setattr(server, "_execute_run", fake_execute)

    await server._handle_run_start("test", {
        "run_id": "run-a", "content": "hi", "workspace": str(workspace_a),
        "active_skills": ["shared", "only-a"],
    })
    await runtime.runs["run-a"].task
    instructions = {
        item["name"]: item["content"] for item in captured["kwargs"]["active_skill_instructions"]
    }
    assert captured["run"].workspace == str(workspace_a)
    assert captured["kwargs"]["workspace"] == str(workspace_a)
    assert "A dsh body" in instructions["shared"]
    assert "A agents body" not in instructions["shared"]
    assert "A only body" in instructions["only-a"]

    await server._handle_run_start("test", {
        "run_id": "run-b", "content": "hi", "workspace": str(workspace_b),
        "active_skills": ["shared", "only-b"],
    })
    await runtime.runs["run-b"].task
    instructions = {
        item["name"]: item["content"] for item in captured["kwargs"]["active_skill_instructions"]
    }
    assert "B dsh body" in instructions["shared"]
    assert "A dsh body" not in instructions["shared"]
    assert "B only body" in instructions["only-b"]
    assert "only-a" not in instructions

    # A's unique Skill is invisible from B: the run fails before execution.
    await server._handle_run_start("test", {
        "run_id": "run-b-cross", "content": "hi", "workspace": str(workspace_b),
        "active_skills": ["only-a"],
    })
    assert "run-b-cross" not in runtime.runs
    assert sent[-1]["event"] == "run.failed"
    assert sent[-1]["data"]["category"] == "skill"
    assert sent[-1]["data"]["detail"] == "Skill not found: only-a"

    # No workspace: no project roots at all, but workspace-independent base
    # skills still resolve unchanged.
    await server._handle_run_start("test", {
        "run_id": "run-none", "content": "hi", "active_skills": ["only-a"],
    })
    assert sent[-1]["data"]["detail"] == "Skill not found: only-a"
    await server._handle_run_start("test", {
        "run_id": "run-base", "content": "hi", "active_skills": ["base-only"],
    })
    await runtime.runs["run-base"].task
    instructions = {
        item["name"]: item["content"] for item in captured["kwargs"]["active_skill_instructions"]
    }
    assert "base" in instructions["base-only"]
    assert captured["run"].workspace is None
    assert base.get_skill("shared") is None


def test_cli_exec_preload_reads_the_command_workspace_project_sources(
    tmp_path: Path, monkeypatch,
) -> None:
    """CLI `atlas exec` keeps its own file-based wiring, scoped to --workspace."""
    import json
    from types import SimpleNamespace

    from click.testing import CliRunner

    from atlas.cli import main

    workspace_a = tmp_path / "ws-a"
    workspace_b = tmp_path / "ws-b"
    write_skill(workspace_a / ".dsh" / "skills", "shared", "A dsh copy", body="A cli body")
    write_skill(workspace_b / ".dsh" / "skills", "shared", "B dsh copy", body="B cli body")
    seen: list[list[dict]] = []

    class Memory:
        async def init(self): pass
        async def save_conversation_metadata(self, *_args, **_kwargs): pass
        async def close(self): pass

    class Orchestrator:
        def __init__(self, **_kwargs): pass

        def run(self, _prompt, _conversation, **kwargs):
            seen.append(list(kwargs.get("active_skill_instructions") or []))
            async def events():
                yield {"type": "chunk", "content": "ok"}
            return events()

    monkeypatch.setattr("atlas.memory.MemoryStore", Memory)
    monkeypatch.setattr("atlas.agent.AgentOrchestrator", Orchestrator)
    monkeypatch.setattr("atlas.cli._daybreak_enabled", lambda: False)

    async def migration_ready(*_args):
        return SimpleNamespace(status="ready", error="")

    monkeypatch.setattr("atlas.engine.session_migration.migrate_legacy_sessions", migration_ready)

    async def passthrough(_project_id, events, **_kwargs):
        async for event in events:
            yield event

    monkeypatch.setattr("atlas.project_context.project_scoped_events", passthrough)

    for workspace, expected in ((workspace_a, "A cli body"), (workspace_b, "B cli body")):
        result = CliRunner().invoke(main, [
            "exec", "go", "--workspace", str(workspace), "--skills", "shared", "--json",
        ])
        assert result.exit_code == 0, result.output
        events = [json.loads(line) for line in result.stdout.splitlines()]
        preloaded = next(item for item in events if item["type"] == "skills.preloaded")
        assert preloaded["skills"][0]["name"] == "shared"
        assert preloaded["skills"][0]["source"] == "project-dsh"
        assert preloaded["skills"][0]["scope"] == "explicit"
        assert expected in seen[-1][0]["content"]
