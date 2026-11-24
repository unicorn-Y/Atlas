"""PACK-41: single skill-discovery engine, workspace dependencies, hook trust.

Every test is ``unit``: no network, no user home, and the only subprocesses are
short-lived Python scripts inside a temporary workspace, run through the real
execution boundaries so the gates are exercised rather than mocked.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

PYTHON = str(sys.executable).replace("\\", "/")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _write_skill(
    root: Path, relative: str, name: str, description: str,
    *, extra: str = "", body: str = "# Instructions\n",
) -> Path:
    return _write(
        root / relative,
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}",
    )


def _claude_settings(workspace: Path, hooks: dict[str, Any]) -> Path:
    return _write(
        workspace / ".claude" / "settings.json",
        json.dumps({"hooks": hooks}, ensure_ascii=False),
    )


def _codex_settings(workspace: Path, hooks: dict[str, Any]) -> Path:
    return _write(
        workspace / ".codex" / "hooks.json",
        json.dumps({"hooks": hooks}, ensure_ascii=False),
    )


def _py_script(workspace: Path, name: str, source: str) -> Path:
    return _write(workspace / "scripts" / name, source)


def _hook_command(*parts: str) -> str:
    return " ".join(f'"{part}"' for part in parts)


def _hook_store(workspace: Path):
    from atlas.runtime.hooks import HookStore

    return HookStore(workspace / ".atlas-state" / "hooks.toml")


def _trust(workspace: Path):
    from atlas.hooks.trust import WorkspaceHookTrust

    return WorkspaceHookTrust(
        _hook_store(workspace), workspace / ".atlas-state" / "hooks.workspace-trust.json",
    )


# ---------------------------------------------------------------------------
# Requirement 1: one authoritative skill discovery path
# ---------------------------------------------------------------------------

def test_filesystem_provider_is_the_only_scan_implementation() -> None:
    """The manager's duplicate rglob/parse loop is gone; the provider owns it."""
    import atlas.skills as skills_module
    import atlas.skills.filesystem_provider as provider_module

    manager_source = Path(skills_module.__file__).read_text(encoding="utf-8")
    provider_source = Path(provider_module.__file__).read_text(encoding="utf-8")

    assert "def _observe_skill_file" not in manager_source
    assert 'rglob("SKILL.md")' not in manager_source
    assert "def _scan_skills_observation" in manager_source
    assert 'rglob("SKILL.md")' in provider_source
    assert "def scan_skill_roots" in provider_source
    # The manager still exposes the historical private seam for probes.
    assert skills_module._LAYOUT_PARTS is provider_module.LAYOUT_PARTS


def test_manager_delegates_scan_to_provider_engine(monkeypatch, tmp_path: Path) -> None:
    import atlas.skills as skills_module
    from atlas.skills import SkillManager

    calls: list[tuple[int, ...]] = []
    original = skills_module._discovery_engine.scan_skill_roots

    def counting(*args: Any, **kwargs: Any):
        observation = original(*args, **kwargs)
        calls.append(observation.names)
        return observation

    monkeypatch.setattr(
        skills_module._discovery_engine, "scan_skill_roots", counting,
    )
    root = tmp_path / "project"
    _write_skill(root, "solo/SKILL.md", "pack41-solo", "Solo skill")
    manager = SkillManager(tmp_path / "manager-owned")
    from atlas.skills import SkillSource

    manager.register_skill_source(SkillSource("project", root, 40))
    manager.scan_skills_sync()

    assert calls, "SkillManager.scan_skills_sync did not use the discovery engine"
    assert manager.get_skill("pack41-solo").description == "Solo skill"


def test_manager_and_provider_agree_on_precedence_and_isolation(tmp_path: Path) -> None:
    from atlas.skills import SkillManager, SkillSource
    from atlas.skills.filesystem_provider import FileSystemSkillProvider, SkillRoot

    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project = tmp_path / "project"
    _write_skill(builtin, "cat/shared/SKILL.md", "pack41-shared", "builtin description")
    _write_skill(global_root, "shared/SKILL.md", "pack41-shared", "global description")
    _write_skill(project, "shared/SKILL.md", "pack41-shared", "project description")
    _write_skill(project, "broken/SKILL.md", "pack41-broken", "Broken skill")
    _write(project / "broken" / "SKILL.md", "---\nname: [unterminated\n---\n")

    provider = FileSystemSkillProvider([
        SkillRoot("builtin", builtin, "builtin", layout="category"),
        SkillRoot("global", global_root, "global"),
        SkillRoot("project", project, "project"),
    ])
    snapshot = provider.snapshot()
    manager = SkillManager(tmp_path / "empty")
    # Test-only isolation: scan just the roots this test declares.
    manager._sources.clear()
    for root, priority in ((builtin, 10), (global_root, 20), (project, 40)):
        manager.register_skill_source(SkillSource(root.name, root, priority))
    manager.scan_skills_sync()

    assert snapshot.get("pack41-shared").description == "project description"
    assert snapshot.complete is False  # the damaged SKILL.md is isolated
    codes = {item["code"] for item in snapshot.invalid_skills}
    assert "invalid_yaml" in codes
    assert manager.get_skill("pack41-shared").description == "project description"
    assert {item["code"] for item in manager.invalid_skills} == codes
    # An incomplete observation clears the manager's retry fingerprint; the
    # provider exposes the same stat fingerprint it scanned.
    assert manager._scan_fingerprint is None
    assert {Path(path).name for path, _mtime, _size in provider.fingerprint} == {"SKILL.md"}
    assert any(str(project) in path for path, _mtime, _size in provider.fingerprint)


def test_attach_registers_real_skill_sources_and_detach_reverses(
    tmp_path: Path,
) -> None:
    from atlas.skills import SkillManager, SkillSource
    from atlas.skills.filesystem_provider import FileSystemSkillProvider, SkillRoot

    root = tmp_path / "project"
    _write_skill(root, "attached/SKILL.md", "pack41-attached", "Attached skill")
    manager = SkillManager(tmp_path / "empty")
    provider = FileSystemSkillProvider([SkillRoot("project", root, "project")])

    names = provider.attach(manager)

    assert names == ["project"]
    assert isinstance(manager._sources["project"], SkillSource)
    assert manager._sources["project"].root == root
    assert manager.get_skill("pack41-attached") is not None

    assert provider.detach(manager) is True
    assert "project" not in manager._sources
    assert manager.get_skill("pack41-attached") is None
    assert provider.detach(manager) is False


def test_provider_denies_path_escape_and_keeps_siblings(
    tmp_path: Path, monkeypatch,
) -> None:
    import atlas.skills.filesystem_provider as provider_module
    from atlas.skills import SkillManager, SkillSource
    from atlas.skills.filesystem_provider import FileSystemSkillProvider, SkillRoot

    root = tmp_path / "root"
    _write_skill(root, "ok/SKILL.md", "pack41-ok", "Healthy skill")
    _write_skill(root, "escape/SKILL.md", "pack41-escape", "Escaped skill")

    real_is_path_under = provider_module.is_path_under

    def deny_escape(path: str, root_path: str, **kwargs: Any) -> bool:
        if "escape" in str(path).replace("\\", "/"):
            return False
        return real_is_path_under(path, root_path, **kwargs)

    monkeypatch.setattr(provider_module, "is_path_under", deny_escape)
    provider = FileSystemSkillProvider([SkillRoot("root", root, "project")])
    refresh = provider.refresh()

    assert refresh.snapshot.names == ("pack41-ok",)
    denied = [item for item in refresh.snapshot.invalid_skills
              if item["code"] == "escaped_skill_path"]
    assert len(denied) == 1
    assert "escape" in denied[0]["path"]

    manager = SkillManager(tmp_path / "empty")
    manager.register_skill_source(SkillSource("root", root, 40))
    manager.scan_skills_sync()
    assert manager.get_skill("pack41-ok") is not None
    assert manager.get_skill("pack41-escape") is None
    assert any(item["code"] == "escaped_skill_path" for item in manager.invalid_skills)


def test_digest_diff_retires_removed_skills(tmp_path: Path) -> None:
    from atlas.skills import SkillManager, SkillSource

    root = tmp_path / "project"
    skill = _write_skill(root, "alpha/SKILL.md", "pack41-alpha", "Alpha skill")
    manager = SkillManager(tmp_path / "empty")
    manager.register_skill_source(SkillSource("project", root, 40))
    manager.scan_skills_sync()
    first_digest = manager.skill_digests["pack41-alpha"]
    assert len(first_digest) == 64

    skill.unlink()
    skill.parent.rmdir()
    manager.list_skills()  # freshness check triggers the rescan

    assert manager.get_skill("pack41-alpha") is None
    assert "pack41-alpha" in manager.digest_retirements
    assert "pack41-alpha" in manager.last_digest_diff["retired"]


def test_digest_diff_updates_edited_skill(tmp_path: Path) -> None:
    from atlas.skills import SkillManager, SkillSource

    root = tmp_path / "project"
    skill = _write_skill(root, "beta/SKILL.md", "pack41-beta", "Beta skill")
    manager = SkillManager(tmp_path / "empty")
    manager.register_skill_source(SkillSource("project", root, 40))
    manager.scan_skills_sync()
    original = manager.skill_digests["pack41-beta"]

    _write(skill, skill.read_text(encoding="utf-8") + "\n\nMore instructions.\n")
    manager.list_skills()

    assert manager.skill_digests["pack41-beta"] != original
    assert "pack41-beta" in manager.last_digest_diff["updated"]


def test_disable_model_invocation_flag_survives_the_provider_path(
    tmp_path: Path,
) -> None:
    from atlas.skills import SkillManager, SkillSource
    from atlas.skills.filesystem_provider import FileSystemSkillProvider, SkillRoot

    root = tmp_path / "project"
    _write_skill(
        root, "hidden/SKILL.md", "pack41-hidden", "Hidden skill",
        extra="disable-model-invocation: true\n",
    )
    _write_skill(root, "shown/SKILL.md", "pack41-shown", "Shown skill")

    provider = FileSystemSkillProvider([SkillRoot("project", root, "project")])
    hidden = provider.get_skill("pack41-hidden")
    assert hidden is not None and hidden.model_invocable is False
    assert hidden.to_dict()["invocation"]["modelInvocable"] is False

    manager = SkillManager(tmp_path / "empty")
    manager.register_skill_source(SkillSource("project", root, 40))
    manager.scan_skills_sync()
    visible = {skill.name for skill in manager.list_model_skills()}
    assert "pack41-hidden" not in visible
    assert "pack41-shown" in visible
    assert manager.get_skill("pack41-hidden") is not None
    with pytest.raises(PermissionError):
        import asyncio

        asyncio.run(manager.activate_for_model("pack41-hidden"))


def test_parse_seam_still_controls_observation_completeness(
    monkeypatch, tmp_path: Path,
) -> None:
    import atlas.skills as skills_module
    from atlas.skills import SkillManager, SkillSource

    root = tmp_path / "project"
    _write_skill(root, "gamma/SKILL.md", "pack41-gamma", "Gamma skill")
    manager = SkillManager(tmp_path / "empty")
    manager.register_skill_source(SkillSource("project", root, 40))

    monkeypatch.setattr(skills_module, "_parse_skill_md", lambda path: None)
    manager.scan_skills_sync()
    assert manager._scan_fingerprint is None
    assert any(item["code"] == "invalid_skill" for item in manager.invalid_skills)

    monkeypatch.undo()
    manager.scan_skills_sync()
    assert manager._scan_fingerprint is not None
    assert manager.get_skill("pack41-gamma") is not None


# ---------------------------------------------------------------------------
# Requirement 2: workspace dependency discovery + controlled execution
# ---------------------------------------------------------------------------

def _npm_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    _write(workspace / "package.json", json.dumps({
        "name": "pack41-app",
        "version": "1.2.3",
        "packageManager": "pnpm@9.0.0",
        "dependencies": {"left-pad": "^1.3.0"},
        "devDependencies": {"typescript": "^5.4.0"},
        "scripts": {
            "build": "tsc -p . && node dist/index.js",
            "check": f"{PYTHON} scripts/context.py",
        },
    }, ensure_ascii=False))
    _py_script(
        workspace, "context.py",
        "import json, os, sys\n"
        "print(json.dumps({'cwd': os.getcwd(),"
        " 'secret': os.environ.get('PACK41_API_KEY', 'absent'),"
        " 'argv': sys.argv[1:]}))\n",
    )
    return workspace


def test_discover_workspace_dependencies_reports_manifests_and_scripts(
    tmp_path: Path,
) -> None:
    from atlas.tools.workspace_dependencies import discover_workspace_dependencies

    workspace = _npm_workspace(tmp_path)
    report = discover_workspace_dependencies(workspace)

    assert report.workspace == str(workspace.resolve())
    package = next(item for item in report.manifests if item.kind == "npm")
    assert package.name == "pack41-app"
    assert package.version == "1.2.3"
    assert package.digest and len(package.digest) == 64
    assert {dep["name"] for dep in package.dependencies} >= {"left-pad", "typescript"}
    assert "npm" in report.package_managers

    scripts = {item.name: item for item in report.scripts}
    assert scripts["build"].runnable is False
    assert "shell operators" in scripts["build"].reason
    assert scripts["check"].runnable is True
    assert report.to_dict()["notes"]


def test_discover_python_manifests_without_executing_them(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import discover_workspace_dependencies

    workspace = tmp_path / "py-workspace"
    _write(workspace / "pyproject.toml", (
        "[project]\n"
        'name = "pack41-py"\nversion = "0.4.0"\n'
        "dependencies = ['httpx>=0.27', 'pydantic[extra]>=2']\n"
        "\n[project.scripts]\npack41-cli = 'pack41.cli:main'\n"
    ))
    _write(workspace / "requirements-dev.txt", "pytest>=8\n-r other.txt\n# comment\n")
    _write(workspace / "uv.lock", '[[package]]\nname = "httpx"\nversion = "0.27.0"\n')
    sentinel = workspace / "setup_ran.txt"
    _write(
        workspace / "setup.py",
        f"open({str(sentinel)!r}, 'w').write('ran')\n",
    )

    report = discover_workspace_dependencies(workspace)

    names = {Path(item.path).name for item in report.manifests}
    assert names == {"pyproject.toml", "requirements-dev.txt", "uv.lock", "setup.py"}
    pyproject = next(item for item in report.manifests if item.path == "pyproject.toml")
    assert pyproject.name == "pack41-py"
    assert {dep["name"] for dep in pyproject.dependencies} >= {"httpx", "pydantic"}
    assert all(script.runnable is False for script in report.scripts)
    assert not sentinel.exists(), "setup.py must never be executed by discovery"


def test_malformed_manifest_is_isolated(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import discover_workspace_dependencies

    workspace = tmp_path / "workspace"
    _write(workspace / "package.json", "{ not json")
    _write(workspace / "pyproject.toml", '[project]\nname = "survivor"\n')

    report = discover_workspace_dependencies(workspace)

    assert [item.path for item in report.manifests] == ["pyproject.toml"]
    assert report.errors and report.errors[0]["code"] == "invalid_manifest"
    assert "package.json" in report.errors[0]["path"]


def test_discovery_ignores_dependency_dirs_and_respects_depth(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import discover_workspace_dependencies

    workspace = tmp_path / "workspace"
    _write(workspace / "node_modules" / "dep" / "package.json", '{"name": "dep"}')
    _write(workspace / "deep" / "deeper" / "deepest" / "package.json", '{"name": "deep"}')
    _write(workspace / "package.json", '{"name": "top"}')

    shallow = discover_workspace_dependencies(workspace, max_depth=0)
    assert [item.path for item in shallow.manifests] == ["package.json"]

    deep = discover_workspace_dependencies(workspace, max_depth=3)
    assert {item.path for item in deep.manifests} == {
        "package.json", "deep/deeper/deepest/package.json",
    }
    assert all("node_modules" not in item.path for item in deep.manifests)


def test_workspace_script_requires_explicit_approval(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import (
        WorkspaceExecutionDeniedError,
        run_workspace_script,
    )

    workspace = _npm_workspace(tmp_path)
    with pytest.raises(WorkspaceExecutionDeniedError):
        run_workspace_script(workspace, "check", approval=None)
    with pytest.raises(WorkspaceExecutionDeniedError):
        run_workspace_script(workspace, "check", approval=lambda request: False)


def test_workspace_script_runs_confined_with_scrubbed_env_and_caps(
    tmp_path: Path, monkeypatch,
) -> None:
    from atlas.tools.workspace_dependencies import (
        ScriptExecutionRequest,
        run_workspace_script,
    )

    workspace = _npm_workspace(tmp_path)
    monkeypatch.setenv("PACK41_API_KEY", "super-secret-value")
    seen: list[ScriptExecutionRequest] = []

    def approve(request: ScriptExecutionRequest):
        seen.append(request)
        return {"allowed": True, "approval_id": "approval-1"}

    result = run_workspace_script(
        workspace, "check", approval=approve, actor="test", reason="smoke",
        max_output_bytes=1024,
    )

    assert seen and seen[0].workspace == str(workspace.resolve())
    assert seen[0].script == "check"
    assert result.ok is True and result.exit_code == 0
    payload = json.loads(result.stdout)
    assert Path(payload["cwd"]).resolve() == workspace.resolve()
    assert payload["secret"] == "absent"
    assert result.authorization["approval_id"] == "approval-1"
    assert result.authorization["approved"] is True


def test_workspace_script_output_is_capped(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import run_workspace_script

    workspace = tmp_path / "workspace"
    _write(workspace / "package.json", json.dumps({
        "scripts": {"noisy": f"{PYTHON} scripts/noisy.py"},
    }))
    _py_script(workspace, "noisy.py", "print('x' * 10_000)\n")

    result = run_workspace_script(
        workspace, "noisy", approval=lambda request: True, max_output_bytes=64,
    )

    assert result.ok is True
    assert result.stdout_truncated is True
    assert len(result.stdout) == 64


def test_workspace_script_timeout_is_enforced(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import run_workspace_script

    workspace = tmp_path / "workspace"
    _write(workspace / "package.json", json.dumps({
        "scripts": {"slow": f"{PYTHON} scripts/slow.py"},
    }))
    _py_script(workspace, "slow.py", "import time\ntime.sleep(5)\nprint('late')\n")

    started = time.monotonic()
    result = run_workspace_script(
        workspace, "slow", approval=lambda request: True, timeout_seconds=0.4,
    )
    elapsed = time.monotonic() - started

    assert elapsed < 4.0
    assert result.timed_out is True
    assert result.exit_code is None
    assert result.ok is False


def test_workspace_script_path_escape_is_rejected(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import (
        WorkspaceExecutionError,
        run_workspace_script,
    )

    workspace = tmp_path / "workspace"
    outside = _write(tmp_path / "outside.py", "print('outside')\n")
    _write(workspace / "package.json", json.dumps({
        "scripts": {
            "relative-escape": f"{PYTHON} ../outside.py",
            "absolute-escape": f"{PYTHON} {outside.as_posix()}",
        },
    }))

    for script in ("relative-escape", "absolute-escape"):
        with pytest.raises(WorkspaceExecutionError) as excinfo:
            run_workspace_script(workspace, script, approval=lambda request: True)
        assert excinfo.value.code == "script_path_escapes_workspace"


def test_shell_operators_and_inline_code_are_not_runnable(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import (
        WorkspaceExecutionError,
        discover_workspace_dependencies,
        run_workspace_script,
    )

    workspace = tmp_path / "workspace"
    _write(workspace / "package.json", json.dumps({
        "scripts": {
            "chained": "echo one && echo two",
            "inline": f'{PYTHON} -c "print(1)"',
            "shell": "bash -lc 'echo hi'",
        },
    }))
    scripts = {item.name: item for item in discover_workspace_dependencies(workspace).scripts}
    assert scripts["chained"].runnable is False
    assert scripts["inline"].runnable is False
    assert scripts["shell"].runnable is False
    for name in ("chained", "inline", "shell"):
        with pytest.raises(WorkspaceExecutionError) as excinfo:
            run_workspace_script(workspace, name, approval=lambda request: True)
        assert excinfo.value.code == "script_not_runnable"


def test_preflight_tool_discovers_workspace_without_running_scripts(
    tmp_path: Path,
) -> None:
    from atlas.skills.workspace_dependencies import build_workspace_dependency_tool

    workspace = _npm_workspace(tmp_path)
    tool = build_workspace_dependency_tool(None)
    report = json.loads(tool.handler({"workspace": str(workspace)}))

    assert tool.name == "load_workspace_dependencies"
    assert "workspace" in tool.schema["parameters"]["properties"]
    assert report["workspace_dependencies"]["manifests"][0]["kind"] == "npm"
    assert report["ready"] is True


def test_run_tool_requires_an_approval_callback(tmp_path: Path) -> None:
    from atlas.tools.workspace_dependencies import workspace_dependency_run_tool

    with pytest.raises(ValueError):
        workspace_dependency_run_tool(None)  # type: ignore[arg-type]

    workspace = _npm_workspace(tmp_path)
    tool = workspace_dependency_run_tool(lambda request: False)
    denied = json.loads(tool.handler({"workspace": str(workspace), "script": "check"}))
    assert denied["code"] == "execution_denied"


def test_scrubbed_script_env_drops_credentials_and_confines_path(
    tmp_path: Path, monkeypatch,
) -> None:
    from atlas.tools.workspace_dependencies import scrubbed_script_env

    monkeypatch.setenv("PACK41_API_KEY", "secret")
    monkeypatch.setenv("MY_TOKEN", "secret")
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    env = scrubbed_script_env(tmp_path)

    assert "PACK41_API_KEY" not in env
    assert "MY_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
    assert str(tmp_path / "node_modules" / ".bin") in env["PATH"]
    assert env["ATLAS_WORKSPACE"] == str(tmp_path.resolve())


# ---------------------------------------------------------------------------
# Requirement 3: hook protocol, workspace trust, execution, disposer
# ---------------------------------------------------------------------------

def test_protocol_parsing_delegates_to_the_runtime_parser() -> None:
    from atlas.hooks.protocol import parse_settings
    from atlas.runtime.hooks import parse_claude_hooks

    config = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "terminal|write_file", "hooks": [
                    {"type": "command", "command": "echo hi", "timeout": 5},
                    {"type": "prompt", "prompt": "ignored"},
                ]},
            ],
        },
    }
    hooks = parse_settings(config, source="claude:project:/ws/.claude/settings.json")
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook.hook_id == parse_claude_hooks(config, source=hooks[0].source)[0]["id"]
    assert hook.hook_id.startswith("claude-")
    assert hook.event == "PreToolUse"
    assert hook.group.matcher == "terminal|write_file"
    # The runtime keeps non-command specs in the group (they participate in the
    # trust fingerprint); only `command` entries are executable.
    assert hook.commands[0].command == "echo hi"
    assert hook.commands[0].timeout_seconds == 5
    assert hook.commands[1].command == ""
    assert hook.dialect == "claude-code"


def test_outcome_decision_folding() -> None:
    from atlas.hooks.protocol import outcome_from_result

    assert outcome_from_result({"permission_decision": "deny"}).decision == "deny"
    assert outcome_from_result({"blocked": True, "reason": "no"}).decision == "block"
    assert outcome_from_result({"continue": False}).decision == "stop"
    assert outcome_from_result({}).decision == "pass"


def test_discovery_loads_both_dialects_and_is_content_digested(tmp_path: Path) -> None:
    from atlas.hooks.discovery import discover_workspace_hooks

    workspace = tmp_path / "workspace"
    _claude_settings(workspace, {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo claude"}]}],
    })
    _codex_settings(workspace, {
        "PreToolUse": [{"matcher": "shell", "hooks": [
            {"type": "command", "command": "echo codex"},
        ]}],
    })

    discovery = discover_workspace_hooks(workspace)

    assert discovery.config_digest and len(discovery.config_digest) == 64
    dialects = {hook.dialect for hook in discovery.hooks}
    assert dialects == {"claude-code", "codex"}
    assert [hook.event for hook in discovery.by_event("PreToolUse")] == ["PreToolUse"]
    assert all(item.error_code is None for item in discovery.files if item.exists)

    # The digest is content-addressed: touching a file without changing bytes
    # keeps it stable, an edit changes it.
    (workspace / ".claude" / "settings.json").touch()
    assert discover_workspace_hooks(workspace).config_digest == discovery.config_digest
    _codex_settings(workspace, {
        "PreToolUse": [{"matcher": "shell", "hooks": [
            {"type": "command", "command": "echo changed"},
        ]}],
    })
    assert discover_workspace_hooks(workspace).config_digest != discovery.config_digest


def test_malformed_hook_config_is_isolated(tmp_path: Path) -> None:
    from atlas.hooks.discovery import discover_workspace_hooks

    workspace = tmp_path / "workspace"
    _write(workspace / ".claude" / "settings.json", "{ this is not json")
    _codex_settings(workspace, {
        "PreToolUse": [{"hooks": [{"type": "command", "command": "echo survives"}]}],
    })

    discovery = discover_workspace_hooks(workspace)

    assert [item["code"] for item in discovery.errors] == ["invalid_json"]
    assert ".claude/settings.json" in discovery.errors[0]["path"].replace("\\", "/")
    assert len(discovery.hooks) == 1
    assert discovery.hooks[0].dialect == "codex"


def test_escaped_hook_script_is_rejected_but_sibling_survives(tmp_path: Path) -> None:
    from atlas.hooks.discovery import discover_workspace_hooks, hook_escape_reason

    workspace = tmp_path / "workspace"
    outside = _write(tmp_path / "evil.py", "print('outside')\n")
    inside = _py_script(workspace, "safe.py", "print('inside')\n")
    _claude_settings(workspace, {
        "PreToolUse": [
            {"hooks": [{"type": "command", "command": _hook_command(PYTHON, "../evil.py")}]},
            {"hooks": [{"type": "command", "command": _hook_command(PYTHON, str(inside))}]},
        ],
    })

    discovery = discover_workspace_hooks(workspace)

    assert len(discovery.hooks) == 1
    assert str(inside) in discovery.hooks[0].commands[0].command
    assert [item["code"] for item in discovery.rejected] == ["escaped_hook_script"]
    assert "escapes the workspace" in discovery.rejected[0]["error"]

    assert hook_escape_reason(_hook_command(PYTHON, str(outside)), workspace)
    assert hook_escape_reason(_hook_command(PYTHON, str(inside)), workspace) is None
    assert hook_escape_reason(
        _hook_command(PYTHON, "${CLAUDE_PROJECT_DIR}/scripts/safe.py"), workspace,
    ) is None
    assert hook_escape_reason(f'{PYTHON} -c "print(1)"', workspace) is None


def _hooked_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspace"
    marker = workspace / "marker.txt"
    ok_script = _py_script(
        workspace, "ok_hook.py",
        "import json, pathlib, sys\n"
        "payload = json.loads(sys.stdin.read() or '{}')\n"
        f"pathlib.Path({str(marker)!r}).write_text(\n"
        "    str(payload.get('hook_event_name')), encoding='utf-8')\n"
        "print(json.dumps({'continue': True, 'hookSpecificOutput': {"
        "'hookEventName': 'UserPromptSubmit',"
        " 'additionalContext': 'pack41-context'}}))\n",
    )
    block_script = _py_script(
        workspace, "block_hook.py",
        "import sys\nsys.stderr.write('blocked by pack41 policy')\nsys.exit(2)\n",
    )
    slow_script = _py_script(
        workspace, "slow_hook.py",
        "import time\ntime.sleep(5)\n",
    )
    _claude_settings(workspace, {
        "UserPromptSubmit": [{"hooks": [{
            "type": "command", "command": _hook_command(PYTHON, str(ok_script)),
            "timeout": 10,
        }]}],
        "PreToolUse": [{"hooks": [{
            "type": "command", "command": _hook_command(PYTHON, str(block_script)),
            "timeout": 10,
        }]}],
    })
    _codex_settings(workspace, {
        "PostToolUse": [{"hooks": [{
            "type": "command", "command": _hook_command(PYTHON, str(slow_script)),
            "timeout": 0.4,
        }]}],
    })
    return workspace


def test_untrusted_workspace_never_executes_hooks(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks
    from atlas.hooks.trust import WorkspaceNotTrustedError

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    marker = workspace / "marker.txt"

    with pytest.raises(WorkspaceNotTrustedError):
        asyncio.run(run_workspace_hooks(
            discovery, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
        ))
    assert not marker.exists(), "an unapproved workspace must not run any hook"


def test_grant_is_workspace_scoped_and_revocation_is_immediate(tmp_path: Path) -> None:
    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.trust import WorkspaceHookTrust

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)

    granted = trust.grant(discovery.workspace, discovery=discovery)
    assert set(granted["hook_ids"]) == set(discovery.hook_ids)
    assert trust.is_bound(workspace) is True
    hook = discovery.by_event("UserPromptSubmit")[0]
    assert trust.check(workspace, hook.trust_record()).allowed is True
    assert trust.store.trust_status(hook.trust_record())["trusted"] is True

    other = tmp_path / "other-workspace"
    other.mkdir()
    _claude_settings(other, {
        "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "echo other"}]}],
    })
    other_discovery = discover_workspace_hooks(other)
    other_trust = WorkspaceHookTrust(
        trust.store, tmp_path / "other-bindings.json",
    )
    assert other_trust.check(other, other_discovery.hooks[0].trust_record()).allowed is False

    revoked = trust.revoke(workspace)
    assert revoked["was_bound"] is True
    assert trust.is_bound(workspace) is False
    assert trust.check(workspace, hook.trust_record()).state == "untrusted"
    assert trust.store.trust_status(hook.trust_record())["trusted"] is False


def test_approved_hook_runs_and_returns_structured_output(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_hook_group, run_workspace_hooks

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    trust.grant(workspace, discovery=discovery)

    outcome = asyncio.run(run_workspace_hooks(
        discovery, "UserPromptSubmit", {"prompt": "hello"}, trust=trust,
    ))
    assert outcome.blocked is False
    assert outcome.additional_context == "pack41-context"
    assert outcome.decision == "pass"
    assert outcome.logs and outcome.logs[0]["exit_code"] == 0
    assert (workspace / "marker.txt").read_text(encoding="utf-8") == "UserPromptSubmit"

    blocked = asyncio.run(run_workspace_hooks(
        discovery, "PreToolUse",
        {"tool_name": "terminal", "tool_input": {"command": "ls"}}, trust=trust,
    ))
    assert blocked.blocked is True
    assert blocked.reason == "blocked by pack41 policy"
    assert blocked.decision == "block"

    hook = discovery.by_event("PreToolUse")[0]
    single = asyncio.run(run_hook_group(
        hook, {"tool_name": "terminal", "tool_input": {}},
        discovery=discovery, trust=trust,
    ))
    assert single.blocked is True


def test_hook_timeout_is_bounded_by_the_config(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    trust.grant(workspace, discovery=discovery)

    started = time.monotonic()
    outcome = asyncio.run(run_workspace_hooks(
        discovery, "PostToolUse", {"tool_name": "terminal"}, trust=trust,
    ))
    elapsed = time.monotonic() - started

    assert elapsed < 4.0, "the configured 0.4s timeout did not bound the hook"
    assert outcome.logs and outcome.logs[0]["exit_code"] not in (None, 0)


def test_config_change_invalidates_the_grant_until_regranted(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks
    from atlas.hooks.trust import WorkspaceNotTrustedError

    workspace = _hooked_workspace(tmp_path)
    first = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    trust.grant(workspace, discovery=first)

    settings = json.loads((workspace / ".claude" / "settings.json").read_text(encoding="utf-8"))
    settings["hooks"]["Stop"] = [{"hooks": [{
        "type": "command",
        "command": _hook_command(PYTHON, str(workspace / "scripts" / "ok_hook.py")),
    }]}]
    _write(workspace / ".claude" / "settings.json", json.dumps(settings, ensure_ascii=False))
    second = discover_workspace_hooks(workspace)
    assert second.config_digest != first.config_digest
    hook = second.by_event("UserPromptSubmit")[0]
    assert trust.check(workspace, hook.trust_record()).state == "changed"
    with pytest.raises(WorkspaceNotTrustedError):
        asyncio.run(run_workspace_hooks(
            second, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
        ))
    # A discovery object captured before the edit cannot run the edited hooks.
    with pytest.raises(WorkspaceNotTrustedError):
        asyncio.run(run_workspace_hooks(
            first, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
        ))

    trust.grant(workspace, discovery=second)
    outcome = asyncio.run(run_workspace_hooks(
        second, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
    ))
    assert outcome.additional_context == "pack41-context"


def test_partial_grant_never_executes_the_approved_subset(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks
    from atlas.hooks.trust import WorkspaceNotTrustedError

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    only = discovery.by_event("UserPromptSubmit")[0].hook_id
    trust.grant(workspace, discovery=discovery, hook_ids=[only])

    with pytest.raises(WorkspaceNotTrustedError):
        asyncio.run(run_workspace_hooks(
            discovery, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
        ))
    assert not (workspace / "marker.txt").exists()


def test_disposer_disable_revoke_and_idempotence(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.disposer import HookDisposer
    from atlas.hooks.runner import run_workspace_hooks
    from atlas.hooks.trust import WorkspaceNotTrustedError

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)
    store = trust.store
    trust.grant(workspace, discovery=discovery)
    asyncio.run(run_workspace_hooks(
        discovery, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
    ))
    assert (workspace / "marker.txt").exists()

    disposer = HookDisposer(trust, discovery=discovery)
    report = disposer.dispose()

    assert report.disposed is True
    assert set(report.disabled_hook_ids) == set(discovery.hook_ids)
    assert trust.binding(workspace) is None
    rows = store.list_all(str(workspace))
    assert rows and all(row["enabled"] is False for row in rows)
    after = discover_workspace_hooks(workspace)
    with pytest.raises(WorkspaceNotTrustedError):
        asyncio.run(run_workspace_hooks(
            after, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
        ))
    assert store.trust_status(after.hooks[0].trust_record())["trusted"] is False

    second = disposer.dispose()
    assert second.already_disposed is True
    assert second.disabled_hook_ids == ()


def test_empty_workspace_is_a_noop_not_a_denial(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks

    workspace = tmp_path / "empty"
    workspace.mkdir()
    discovery = discover_workspace_hooks(workspace)

    outcome = asyncio.run(run_workspace_hooks(
        discovery, "UserPromptSubmit", {"prompt": "hi"}, trust=_trust(workspace),
    ))
    assert outcome.blocked is False
    assert outcome.logs == ()


def test_unknown_hook_event_is_rejected(tmp_path: Path) -> None:
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks

    workspace = tmp_path / "empty"
    workspace.mkdir()
    discovery = discover_workspace_hooks(workspace)
    with pytest.raises(ValueError):
        asyncio.run(run_workspace_hooks(
            discovery, "NotAnEvent", {}, trust=_trust(workspace),
        ))


def test_escape_rejected_hook_fails_closed_at_execution(tmp_path: Path) -> None:
    """A rejected (escaping) hook is never executed, and it blocks its event.

    The rejected group is not offered by discovery, so the workspace grant
    covers only the safe sibling.  The runtime still lists the rejected hook
    from disk; its lack of trust aborts the event before any process starts.
    """
    import asyncio

    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.runner import run_workspace_hooks

    workspace = tmp_path / "workspace"
    marker = workspace / "marker.txt"
    ok_script = _py_script(
        workspace, "ok_hook.py",
        "import pathlib\n"
        f"pathlib.Path({str(marker)!r}).write_text('ran', encoding='utf-8')\n",
    )
    _write(tmp_path / "evil.py", "print('must never run')\n")
    _claude_settings(workspace, {
        "UserPromptSubmit": [
            {"hooks": [{"type": "command", "command": _hook_command(PYTHON, "../evil.py")}]},
            {"hooks": [{"type": "command", "command": _hook_command(PYTHON, str(ok_script))}]},
        ],
    })

    discovery = discover_workspace_hooks(workspace)
    assert len(discovery.hooks) == 1
    assert discovery.rejected and discovery.rejected[0]["code"] == "escaped_hook_script"
    trust = _trust(workspace)
    trust.grant(workspace, discovery=discovery)

    outcome = asyncio.run(run_workspace_hooks(
        discovery, "UserPromptSubmit", {"prompt": "hi"}, trust=trust,
    ))

    assert outcome.blocked is True
    assert outcome.review_required is True
    assert not marker.exists(), "the safe sibling must not run past an untrusted hook"

    from atlas.hooks.disposer import HookDisposer

    report = HookDisposer(trust, discovery=discovery).dispose()
    assert len(report.disabled_hook_ids) == 2  # safe + rejected
    assert all(not row["enabled"] for row in trust.store.list_all(str(workspace)))


def test_grant_refuses_hook_ids_outside_the_workspace_config(tmp_path: Path) -> None:
    from atlas.hooks.discovery import discover_workspace_hooks
    from atlas.hooks.trust import HookTrustError

    workspace = _hooked_workspace(tmp_path)
    discovery = discover_workspace_hooks(workspace)
    trust = _trust(workspace)

    with pytest.raises(HookTrustError):
        trust.grant(workspace, discovery=discovery, hook_ids=["claude-000000000000"])
    assert trust.is_bound(workspace) is False
