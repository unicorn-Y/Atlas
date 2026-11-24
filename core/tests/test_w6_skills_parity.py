"""Wave 6 parity tests for the Skills core / filesystem / Office boundary slice.

Every test is a unit test and uses only ``tmp_path``; no real user directory is
read or written.  The suite covers the semantics this slice adds on top of the
pre-existing SkillManager: structured frontmatter diagnostics, invocation
visibility, conditional activation, multi-root precedence, hot reload,
contained resource reads, static script-risk annotation with the approval
bridge, and workspace dependency preflight.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from atlas.safety.approval_service import ApprovalOutcome
from atlas.skills import SkillManager, parse_skill_document
from atlas.skills.activation import current_os, evaluate_activation
from atlas.skills.filesystem_provider import FileSystemSkillProvider, SkillRoot
from atlas.skills.resources import (
    SkillResourceDenied,
    authorize_bundled_script,
    detect_bundled_file_risk,
    guard_for_skill,
    scan_bundled_scripts,
)
from atlas.skills.tool_skill import build_skill_tools
from atlas.skills.workspace_dependencies import (
    build_workspace_dependency_tool,
    preflight_workspace_dependencies,
)

pytestmark = pytest.mark.unit


def _skill_text(
    name: str,
    description: str,
    *,
    extra: str = "",
    body: str = "Do the work.",
) -> str:
    if extra and not extra.endswith("\n"):
        extra += "\n"
    return (
        "---\n"
        f"name: {name}\n"
        f'description: "{description}"\n'
        "version: 1.0.0\n"
        f"{extra}"
        "---\n\n"
        f"{body}"
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_skill(
    root: Path,
    relative: str,
    name: str,
    description: str,
    *,
    extra: str = "",
    body: str = "Do the work.",
) -> Path:
    return _write(root / relative, _skill_text(name, description, extra=extra, body=body))


def _manager_for(root: Path) -> SkillManager:
    manager = SkillManager(root)
    manager.scan_skills_sync()
    return manager


def _tool(tools: list, name: str):
    for tool in tools:
        if tool.name == name:
            return tool
    raise AssertionError(f"tool {name!r} not built: {[tool.name for tool in tools]}")


class _RecordingRegistry:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def register(self, **kwargs) -> None:
        self.calls.append(kwargs)


class _FakeApprovalService:
    def __init__(self, outcome: object) -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    async def request(self, **kwargs):
        self.calls.append(kwargs)
        return self.outcome


# ---------------------------------------------------------------------------
# Frontmatter parsing and damaged-file isolation
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_parse_skill_document_accepts_closing_fence_at_eof(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "SKILL.md",
        "---\nname: eof-skill\ndescription: \"Ends at EOF\"\nversion: 1.0.0\n---",
    )

    document = parse_skill_document(path)

    assert document.valid
    assert document.frontmatter is not None
    assert document.frontmatter["name"] == "eof-skill"
    assert document.body == ""


@pytest.mark.unit
def test_parse_skill_document_reports_missing_close_fence_and_invalid_yaml(
    tmp_path: Path,
) -> None:
    missing = _write(
        tmp_path / "missing" / "SKILL.md",
        "---\nname: missing\ndescription: No close\n",
    )
    invalid = _write(
        tmp_path / "invalid" / "SKILL.md",
        "---\nname: [broken\ndescription: bad\n---\nbody",
    )

    missing_doc = parse_skill_document(missing)
    invalid_doc = parse_skill_document(invalid)

    assert missing_doc.error_code == "missing_close_fence"
    assert invalid_doc.error_code == "invalid_yaml"
    assert not missing_doc.valid and not invalid_doc.valid


@pytest.mark.unit
def test_skill_manager_isolates_damaged_files_without_aborting_scan(tmp_path: Path) -> None:
    _write_skill(tmp_path, "cat/good/SKILL.md", "good", "A good skill")
    _write(tmp_path / "cat" / "broken" / "SKILL.md", "---\nname: broken\ndescription: x\n")
    _write(
        tmp_path / "cat" / "badyaml" / "SKILL.md",
        "---\nname: [badyaml\n---\n",
    )
    _write_skill(
        tmp_path,
        "cat/unsafe-condition/SKILL.md",
        "unsafe-condition",
        "Unsafe activation",
        extra='activation:\n  paths: ["../outside"]\n',
    )

    manager = _manager_for(tmp_path)

    assert manager.get_skill("good") is not None
    assert manager.skill_count == 1
    codes = {entry["code"] for entry in manager.invalid_skills}
    assert {"missing_close_fence", "invalid_yaml", "invalid_metadata"} <= codes
    assert all(entry["path"] for entry in manager.invalid_skills)


# ---------------------------------------------------------------------------
# Model visibility and conditional activation
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_model_visibility_filters_canonical_and_equivalent_flags(tmp_path: Path) -> None:
    _write_skill(
        tmp_path, "cat/canonical/SKILL.md", "canonical", "Canonical disable",
        extra="disable-model-invocation: true\n",
    )
    _write_skill(
        tmp_path, "cat/alias/SKILL.md", "alias", "Alias disable",
        extra="model_invocable: false\n",
    )
    _write_skill(
        tmp_path, "cat/hermes/SKILL.md", "hermes", "Hermes metadata disable",
        extra="metadata:\n  hermes:\n    disable_model_invocation: true\n",
    )
    _write_skill(
        tmp_path, "cat/user-only/SKILL.md", "user-only", "User-only invocation",
        extra="user-invocable: false\n",
    )
    _write_skill(tmp_path, "cat/normal/SKILL.md", "normal", "Normal skill")

    manager = _manager_for(tmp_path)
    visible = {skill.name for skill in manager.list_model_skills()}

    assert visible == {"user-only", "normal"}
    assert manager.get_skill("canonical") is not None
    assert manager.get_skill("canonical").disable_model_invocation is True
    assert manager.get_skill("alias").disable_model_invocation is True
    assert manager.get_skill("hermes").disable_model_invocation is True
    assert manager.get_skill("canonical").to_dict()["invocation"]["modelInvocable"] is False


@pytest.mark.unit
async def test_model_visibility_rejects_disabled_skill_on_activation(tmp_path: Path) -> None:
    _write_skill(
        tmp_path, "cat/canonical/SKILL.md", "canonical", "Canonical disable",
        extra="disable-model-invocation: true\n",
    )
    manager = _manager_for(tmp_path)

    with pytest.raises(PermissionError, match="model invocation is disabled"):
        await manager.activate_for_model("canonical")

    tools = build_skill_tools(manager)
    payload = json.loads(await _tool(tools, "skill").handler({"name": "canonical"}))
    assert payload["code"] == "skill_not_model_invocable"
    assert "content" not in payload


@pytest.mark.unit
async def test_conditional_activation_evaluates_paths_tools_and_os(tmp_path: Path) -> None:
    skills = tmp_path / "skills"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = current_os()
    _write_skill(
        skills, "cat/conditional/SKILL.md", "conditional", "Conditional skill",
        extra=(
            "activation:\n"
            '  paths: ["pyproject.toml", "docs/**/*.md"]\n'
            "  tools: [terminal]\n"
            f'  os: ["{host}"]\n'
        ),
        body="Conditional body.",
    )
    manager = _manager_for(skills)

    before = manager.list_model_skills(
        working_dir=workspace, available_tools={"terminal"}, os_name=host,
    )
    assert "conditional" not in {skill.name for skill in before}

    evaluation = manager.activation_evaluation(
        "conditional", working_dir=workspace,
        available_tools={"terminal"}, os_name=host,
    )
    assert evaluation is not None and not evaluation.active
    assert any(check.kind == "paths" for check in evaluation.unsatisfied)

    _write(workspace / "docs" / "nested" / "guide.md", "# Guide")
    glob_visible = manager.list_model_skills(
        working_dir=workspace, available_tools={"terminal"}, os_name=host,
    )
    assert "conditional" in {skill.name for skill in glob_visible}

    _write(workspace / "pyproject.toml", "[project]\nname = 'demo'\n")

    after = manager.list_model_skills(
        working_dir=workspace, available_tools={"terminal"}, os_name=host,
    )
    assert "conditional" in {skill.name for skill in after}
    assert manager.is_activated(
        "conditional", working_dir=workspace,
        available_tools={"terminal"}, os_name=host,
    )

    missing_tool = manager.list_model_skills(
        working_dir=workspace, available_tools=set(), os_name=host,
    )
    assert "conditional" not in {skill.name for skill in missing_tool}

    wrong_os = manager.list_model_skills(
        working_dir=workspace, available_tools={"terminal"}, os_name="plan9",
    )
    assert "conditional" not in {skill.name for skill in wrong_os}

    with pytest.raises(PermissionError, match="activation conditions"):
        # The foreign OS context is enough to deny activation.
        await manager.activate_for_model(
            "conditional", working_dir=workspace,
            available_tools={"terminal"}, os_name="plan9",
        )


@pytest.mark.unit
async def test_conditional_activation_allows_activation_with_satisfied_context(
    tmp_path: Path,
) -> None:
    skills = tmp_path / "skills"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    host = current_os()
    _write(workspace / "package.json", "{}")
    _write_skill(
        skills, "cat/conditional/SKILL.md", "conditional", "Conditional body",
        extra=(
            "activation:\n"
            '  paths: ["package.json"]\n'
            f'  os: ["{host}"]\n'
        ),
        body="Conditional activation body.",
    )
    manager = _manager_for(skills)

    body = await manager.activate_for_model(
        "conditional", working_dir=workspace, os_name=host,
    )

    assert body is not None and "Conditional activation body." in body


@pytest.mark.unit
def test_activation_rule_evaluation_is_fail_closed_without_context(tmp_path: Path) -> None:
    from atlas.skills.activation import ActivationRules

    rules = ActivationRules.from_mapping({"paths": ["pyproject.toml"], "tools": ["terminal"]})

    assert not evaluate_activation(
        rules, working_dir=None, available_tools=None, os_name=current_os(),
    ).active
    assert not evaluate_activation(
        rules, working_dir=tmp_path, available_tools=None, os_name=current_os(),
    ).active


# ---------------------------------------------------------------------------
# Multi-directory provider: precedence, isolation, hot reload
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_provider_project_overrides_global_and_builtin(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project = tmp_path / "project"
    _write_skill(builtin, "cat/shared/SKILL.md", "shared", "builtin description")
    _write_skill(global_root, "shared/SKILL.md", "shared", "global description")
    _write_skill(project, "shared/SKILL.md", "shared", "project description")

    provider = FileSystemSkillProvider([
        SkillRoot("builtin", builtin, "builtin", layout="category"),
        SkillRoot("global", global_root, "global"),
        SkillRoot("project", project, "project"),
    ])
    snapshot = provider.refresh().snapshot

    assert snapshot.names == ("shared",)
    winner = snapshot.get("shared")
    assert winner is not None
    assert winner.description == "project description"
    assert winner.source == "project"
    assert winner.source_priority == 30

    global_only = FileSystemSkillProvider([
        SkillRoot("builtin", builtin, "builtin", layout="category"),
        SkillRoot("global", global_root, "global"),
    ])
    assert global_only.get_skill("shared").description == "global description"


@pytest.mark.unit
def test_provider_attaches_to_manager_with_same_precedence(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project = tmp_path / "project"
    _write_skill(builtin, "cat/shared/SKILL.md", "shared", "builtin description")
    _write_skill(global_root, "shared/SKILL.md", "shared", "global description")
    _write_skill(project, "shared/SKILL.md", "shared", "project description")

    provider = FileSystemSkillProvider([
        SkillRoot("builtin", builtin, "builtin", layout="category"),
        SkillRoot("global", global_root, "global"),
        SkillRoot("project", project, "project"),
    ])
    manager = SkillManager(tmp_path / "manager-owned")
    provider.attach(manager)

    winner = manager.get_skill("shared")
    assert winner is not None and winner.description == "project description"

    assert provider.detach(manager) is True
    assert manager.get_skill("shared") is None


@pytest.mark.unit
def test_provider_isolates_corrupt_skills_and_reports_structured_warnings(
    tmp_path: Path,
) -> None:
    root = tmp_path / "global"
    _write_skill(root, "good/SKILL.md", "good", "Good skill")
    _write(root / "missing" / "SKILL.md", "---\nname: missing\ndescription: x\n")
    _write(root / "badyaml" / "SKILL.md", "---\nname: [broken\n---\n")
    _write(
        root / "badmeta" / "SKILL.md",
        "---\nname: badmeta\ndescription: y\nmetadata: nope\n---\n",
    )

    provider = FileSystemSkillProvider([SkillRoot("global", root, "global")])
    refresh = provider.refresh()

    assert refresh.snapshot.names == ("good",)
    assert refresh.snapshot.complete is False
    codes = {entry["code"] for entry in refresh.snapshot.invalid_skills}
    assert {"missing_close_fence", "invalid_yaml", "invalid_metadata"} <= codes
    assert provider.get_skill("good").description == "Good skill"


@pytest.mark.unit
def test_provider_hot_reload_detects_added_edited_and_removed_skills(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    alpha = _write_skill(root, "alpha/SKILL.md", "alpha", "alpha original")
    provider = FileSystemSkillProvider([SkillRoot("project", root, "project")])

    initial = provider.refresh()
    assert initial.changed
    assert str(alpha) in initial.added
    assert provider.refresh().changed is False

    _write_skill(root, "alpha/SKILL.md", "alpha", "alpha edited description")
    edited = provider.refresh()
    assert edited.changed
    assert str(alpha) in edited.modified
    assert provider.get_skill("alpha").description == "alpha edited description"

    beta = _write_skill(root, "beta/SKILL.md", "beta", "beta skill")
    added = provider.refresh()
    assert str(beta) in added.added
    assert set(provider.refresh().snapshot.names) == {"alpha", "beta"}

    alpha.unlink()
    alpha.parent.rmdir()
    removed = provider.refresh()
    assert str(alpha) in removed.removed
    assert provider.refresh().snapshot.names == ("beta",)


# ---------------------------------------------------------------------------
# On-demand loading and contained resource reads
# ---------------------------------------------------------------------------

@pytest.mark.unit
async def test_skill_tool_loads_body_and_declared_resource(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = tmp_path / "skills"
    skill_path = _write_skill(
        root, "cat/demo/SKILL.md", "demo", "Demo skill",
        extra="resources: [references]\n",
        body="# Instructions\n\nDo the demo work.",
    )
    _write(skill_path.parent / "references" / "guide.md", "Reference guidance.")

    manager = _manager_for(root)
    tools = build_skill_tools(
        manager, working_dir=workspace, available_tools={"terminal"},
        os_name=current_os(),
    )

    rendered = await _tool(tools, "skill").handler({"name": "demo"})
    assert '<skill_content name="demo">' in rendered
    assert "Do the demo work." in rendered
    assert "Base directory for this skill:" in rendered

    payload = json.loads(await _tool(tools, "skill_resource").handler({
        "name": "demo", "path": "references/guide.md",
    }))
    assert payload["content"] == "Reference guidance."
    assert payload["requires_approval"] is False
    assert payload["approved"] is True
    assert payload["risk"] is None


@pytest.mark.unit
def test_tool_definitions_do_not_register_at_import_or_build(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    manager = _manager_for(root)
    recorder = _RecordingRegistry()

    tools = build_skill_tools(manager)
    dependency_tool = build_workspace_dependency_tool(manager)

    assert recorder.calls == []
    assert {tool.name for tool in tools} == {"skill", "skill_resource"}
    tools[1].register(recorder)
    dependency_tool.register(recorder)
    assert [call["name"] for call in recorder.calls] == [
        "skill_resource", "load_workspace_dependencies",
    ]


@pytest.mark.unit
def test_resource_guard_denies_lexical_and_absolute_escapes(tmp_path: Path) -> None:
    secret_text = "TOP-SECRET-CONTENT-MUST-NOT-LEAK"
    secret = _write(tmp_path / "outside-secret.txt", secret_text)
    root = tmp_path / "skills"
    skill_path = _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    _write(skill_path.parent / "references" / "guide.md", "Guide.")
    manager = _manager_for(root)
    skill = manager.get_skill("demo")
    assert skill is not None
    guard = guard_for_skill(skill)

    for escape in ("../outside-secret.txt", "references/../../outside-secret.txt", str(secret)):
        with pytest.raises(SkillResourceDenied) as denied:
            guard.resolve(escape)
        assert secret_text not in str(denied.value)
        assert denied.value.reason in {"invalid_path", "outside_skill_root"}

    assert "Guide." in guard.read_text("references/guide.md").text


@pytest.mark.unit
async def test_resource_tool_reports_escape_denial_without_reading(tmp_path: Path) -> None:
    secret_text = "TOP-SECRET-CONTENT-MUST-NOT-LEAK"
    secret = _write(tmp_path / "outside-secret.txt", secret_text)
    root = tmp_path / "skills"
    _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    manager = _manager_for(root)
    tools = build_skill_tools(manager)

    for escape in ("../outside-secret.txt", str(secret)):
        payload = json.loads(await _tool(tools, "skill_resource").handler({
            "name": "demo", "path": escape,
        }))
        assert payload["code"] == "SKILL_RESOURCE_DENIED"
        assert payload.get("requires_approval") is False
        assert secret_text not in json.dumps(payload, ensure_ascii=False)


@pytest.mark.unit
async def test_resource_guard_denies_junction_escape(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("NTFS junctions are Windows-specific")
    outside = tmp_path / "outside"
    secret_text = "JUNCTION-SECRET-MUST-NOT-LEAK"
    _write(outside / "secret.txt", secret_text)
    root = tmp_path / "skills"
    skill_path = _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    references = skill_path.parent / "references"
    references.mkdir()
    link = references / "escape"
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"cannot create junction in this environment: {result.stderr.strip()}")

    try:
        manager = _manager_for(root)
        skill = manager.get_skill("demo")
        assert skill is not None
        guard = guard_for_skill(skill)
        with pytest.raises(SkillResourceDenied) as denied:
            guard.resolve("references/escape/secret.txt")
        assert denied.value.reason == "outside_skill_root"
        assert secret_text not in str(denied.value)

        tools = build_skill_tools(manager)
        payload = json.loads(await _tool(tools, "skill_resource").handler({
            "name": "demo", "path": "references/escape/secret.txt",
        }))
        assert payload["code"] == "SKILL_RESOURCE_DENIED"
        assert secret_text not in json.dumps(payload, ensure_ascii=False)
    finally:
        os.rmdir(link)


# ---------------------------------------------------------------------------
# Bundled executable/script risk annotation and approval
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_bundled_script_risk_is_statically_annotated(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill_path = _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    script = _write(
        skill_path.parent / "scripts" / "build.py",
        "#!/usr/bin/env python\nprint('build')\n",
    )
    _write(skill_path.parent / "references" / "notes.txt", "plain notes")
    manager = _manager_for(root)
    skill = manager.get_skill("demo")
    assert skill is not None
    guard = guard_for_skill(skill)

    risks = scan_bundled_scripts(guard)
    risk = next(item for item in risks if item.relative_path == "scripts/build.py")
    assert "extension:.py" in risk.reasons
    assert any(reason.startswith("shebang:#!") for reason in risk.reasons)
    assert risk.requires_approval is True
    assert risk.risk == "high"
    assert detect_bundled_file_risk(guard, "references/notes.txt") is None
    assert script.is_file()


@pytest.mark.unit
async def test_script_resource_requires_approval_then_reads_when_approved(
    tmp_path: Path,
) -> None:
    root = tmp_path / "skills"
    skill_path = _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    script_text = "#!/usr/bin/env python\nprint('approved')\n"
    _write(skill_path.parent / "scripts" / "build.py", script_text)
    manager = _manager_for(root)

    unapproved = build_skill_tools(manager)
    blocked = json.loads(await _tool(unapproved, "skill_resource").handler({
        "name": "demo", "path": "scripts/build.py",
    }))
    assert blocked["requires_approval"] is True
    assert blocked["approved"] is False
    assert "content" not in blocked
    assert blocked["risk"]["requires_approval"] is True

    allowed = _FakeApprovalService(ApprovalOutcome.ALLOWED_ONCE)
    approved_tools = build_skill_tools(manager, approval_service=allowed)
    payload = json.loads(await _tool(approved_tools, "skill_resource").handler({
        "name": "demo", "path": "scripts/build.py",
    }))
    assert payload["content"].splitlines() == script_text.splitlines()
    assert payload["requires_approval"] is False
    assert payload["approved"] is True
    assert len(allowed.calls) == 1
    call = allowed.calls[0]
    assert call["tool_name"] == "skill_resource"
    assert call["operation"] == "read"
    assert call["risk"] == "high"
    assert call["arguments"]["skill"] == "demo"
    assert call["arguments"]["path"] == "scripts/build.py"

    rejected = _FakeApprovalService(ApprovalOutcome.REJECTED)
    rejected_tools = build_skill_tools(manager, approval_service=rejected)
    denied = json.loads(await _tool(rejected_tools, "skill_resource").handler({
        "name": "demo", "path": "scripts/build.py",
    }))
    assert denied["requires_approval"] is True
    assert denied["approved"] is False
    assert "content" not in denied


@pytest.mark.unit
async def test_authorize_bundled_script_fails_closed_without_service(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    skill_path = _write_skill(root, "cat/demo/SKILL.md", "demo", "Demo skill")
    _write(skill_path.parent / "scripts" / "run.sh", "#!/bin/sh\necho hi\n")
    manager = _manager_for(root)
    skill = manager.get_skill("demo")
    assert skill is not None
    guard = guard_for_skill(skill)
    risk = next(
        item for item in scan_bundled_scripts(guard)
        if item.relative_path == "scripts/run.sh"
    )

    result = await authorize_bundled_script(risk, approval_service=None)

    assert result.requires_approval is True
    assert result.approved is False
    assert result.outcome is None
    assert "approval service is not wired" in result.detail


# ---------------------------------------------------------------------------
# Workspace dependency preflight
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_workspace_dependency_preflight_pass_and_missing_guidance() -> None:
    missing_name = "w6-parity-definitely-missing-distribution"
    passed = preflight_workspace_dependencies(packages=["pytest"])
    failed = preflight_workspace_dependencies(packages=["pytest", missing_name])

    assert passed["ready"] is True
    assert passed["missing"] == []
    assert failed["ready"] is False
    missing = {item["distribution"] for item in failed["missing"]}
    assert missing_name in missing
    assert any("pip install" in text and missing_name in text for text in failed["guidance"])
    assert failed["python"]["executable"]


@pytest.mark.unit
def test_workspace_dependency_preflight_includes_skill_contract_guidance(
    tmp_path: Path,
) -> None:
    missing_name = "w6-parity-definitely-missing-skill-package"
    root = tmp_path / "skills"
    _write_skill(
        root, "cat/dep-skill/SKILL.md", "dep-skill", "Dependency skill",
        extra=(
            "dependencies:\n"
            "  python_packages:\n"
            "    - pytest\n"
            f"    - {missing_name}\n"
        ),
    )
    manager = _manager_for(root)

    report = preflight_workspace_dependencies(skill="dep-skill", manager=manager)

    assert report["ready"] is False
    states = {
        item["name"]: item["state"] for item in report["skill_dependencies"]
    }
    assert states["pytest"] == "satisfied"
    assert states[missing_name] == "missing"
    assert any(
        missing_name in item.get("guidance", "") for item in report["skill_dependencies"]
    )
    assert any("pip install" in text for text in report["guidance"])


@pytest.mark.unit
def test_workspace_dependency_tool_returns_read_only_report() -> None:
    tool = build_workspace_dependency_tool()
    report = json.loads(tool.handler({
        "groups": ["office"],
        "packages": ["pytest"],
        "commands": ["w6-parity-definitely-missing-command"],
    }))

    assert report["python"]["executable"]
    assert report["python"]["version"]
    assert isinstance(report["packages"], list)
    assert report["commands"][0]["state"] == "missing"
    assert report["ready"] is False
    assert any("does not install" in note for note in report["notes"])
    assert any("PATH" in text for text in report["guidance"])


@pytest.mark.unit
def test_workspace_dependency_unknown_group_fails_closed() -> None:
    report = preflight_workspace_dependencies(groups=["not-a-real-group"])

    assert report["ready"] is False
    assert report["errors"]
    assert any("unknown package group" in message for message in report["errors"])
