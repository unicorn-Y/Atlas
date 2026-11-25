"""PACK-18: unified Agent presets, persona contracts and tool presentation.

Holds the upgraded compact in place:

* a preset declares its default model, tool allow/deny, permission ceiling and
  persona template, and the registry supports built-in + user/plugin
  registration with disposers plus session/workspace binding;
* merging a session's explicit permissions with a preset can only tighten —
  an explicit ``read_only`` is never erased by an ordinary preset (P0-6);
* one tool-presentation contract produces the title, summary, redacted
  arguments and result classification every surface renders.

The HTTP tests use a real FastAPI ``TestClient`` over the real router; the U4
test proves its session-preset endpoints now delegate to the presets package
instead of keeping a second copy of the persistence rules.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.permissions_router import router as permissions_router
from atlas.api.presets_router import get_preset_registry
from atlas.api.presets_router import router as presets_router
from atlas.presets import (
    PERSONA_PREFIX_SECTION,
    PERSONA_SUFFIX_SECTION,
    AgentPreset,
    AgentPresetRegistry,
    ModelSelection,
    Persona,
    PersonaTemplateError,
    PresetConflictError,
    PresetLockedError,
    PresetNotFoundError,
    resolve_effective_permissions,
)
from atlas.presets.permissions import assert_monotonic
from atlas.presets.presentation import classify_result, present_tool_call
from atlas.task_artifacts import AgentPresetStore

pytestmark = pytest.mark.unit


@pytest.fixture()
def registry(tmp_path) -> AgentPresetRegistry:
    return AgentPresetRegistry(tmp_path / "data")


@pytest.fixture()
def client(registry) -> TestClient:
    app = FastAPI()
    app.include_router(presets_router)
    app.dependency_overrides[get_preset_registry] = lambda: registry
    return TestClient(app)


def _writer_preset(**overrides) -> dict:
    payload = {
        "id": "docs-writer",
        "name": "文档写手",
        "description": "写文档但不碰命令",
        "capabilities": {
            "tools": {"allow": ["read_file", "write_file"], "deny": ["local_shell"]},
            "skills": [], "mcp_servers": [], "model": "fast-model", "mode": "act",
        },
        "permission_ceiling": "ask_writes",
        "persona": {"prefix": "你是文档写手，工作区：{{workspace}}；不要执行命令。"},
        "default_model": {"model": "fast-model"},
    }
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------- persona
def test_persona_templates_are_strict_and_complete_drops_the_suffix() -> None:
    persona = Persona(prefix="你是{{role}}，工作区 {{workspace}}。", suffix="尾注：{{workspace}}")
    persona.validate()
    sections = persona.sections({"role": "审查员", "workspace": "/repo"})
    assert [section["name"] for section in sections] == [
        PERSONA_PREFIX_SECTION, PERSONA_SUFFIX_SECTION,
    ]
    assert sections[0]["text"] == "你是审查员，工作区 /repo。"
    assert sections[1]["text"] == "尾注：/repo"
    with pytest.raises(PersonaTemplateError, match="workspace"):
        persona.sections({"role": "审查员"})

    complete = Persona(prefix="完整提示词", suffix="必须被抑制", complete=True)
    complete.validate()
    only = complete.sections({})
    assert len(only) == 1 and only[0]["name"] == PERSONA_PREFIX_SECTION
    assert only[0]["complete"] is True


def test_persona_rejects_malformed_groups_at_validation_time() -> None:
    with pytest.raises(ValueError, match="malformed"):
        Persona(prefix="坏模板 {{ }}").validate()
    with pytest.raises(ValueError, match="complete"):
        Persona(prefix="", complete=True).validate()


# ------------------------------------------------------- monotonic permissions
def test_explicit_read_only_is_absorbing_and_a_preset_never_widens_it() -> None:
    writer = AgentPreset(
        id="writer",
        capabilities={
            "tools": {
                "allow": ["read_file", "write_file"], "allow_all": False,
                "deny": ["local_shell"],
            },
            "mode": "act",
        },
        permission_ceiling="full_access",
    )
    effective = resolve_effective_permissions(
        writer,
        session_read_only=True,
        session_permission_mode="full_access",
        session_tool_allow=["read_file", "write_file", "web_search"],
    )
    assert effective.read_only is True
    assert effective.permission_mode == "read_only"
    assert "session:read_only" in effective.constraints
    assert effective.tool_allow == ["read_file", "write_file"]
    assert effective.tool_deny == ["local_shell"]

    baseline = resolve_effective_permissions(
        None,
        session_read_only=True,
        session_permission_mode="full_access",
        session_tool_allow=["read_file", "write_file", "web_search"],
    )
    assert assert_monotonic(baseline, effective) is True


def test_preset_permission_ceiling_only_tightens_a_writable_session() -> None:
    auditor = AgentPreset(
        id="auditor",
        capabilities={"tools": {"allow": [], "allow_all": True, "deny": []}, "mode": "act"},
        permission_ceiling="read_only",
    )
    effective = resolve_effective_permissions(auditor, session_permission_mode="full_access")
    assert effective.read_only is True and effective.permission_mode == "read_only"

    careful = AgentPreset(
        id="careful",
        capabilities={"tools": {"allow": [], "allow_all": True, "deny": []}, "mode": "act"},
        permission_ceiling="ask_writes",
    )
    assert resolve_effective_permissions(
        careful, session_permission_mode="full_access",
    ).permission_mode == "ask_writes"
    # A read-only session stays read-only even under a plan-mode preset; the
    # boolean and the mode agree.
    read_only_session = resolve_effective_permissions(careful, session_permission_mode="read_only")
    assert read_only_session.permission_mode == "read_only"
    assert read_only_session.read_only is True


def test_registry_resolution_matches_the_persisted_store_contract(registry) -> None:
    store = AgentPresetStore(registry.root)
    assert registry.resolve_capabilities("default") == store.resolve("default")
    assert registry.resolve_versioned("default")["revision"] == (
        store.resolve_versioned("default")["revision"]
    )
    # Built-ins are seeded through the TOML store, so their persona template and
    # permission ceiling survive the encode/decode round-trip.
    architect = registry.get("architect")
    assert architect.permission_ceiling == "read_only"
    assert architect.mode == "plan"
    assert "{{workspace}}" in architect.persona.prefix


# ---------------------------------------------------------- registry extension
def test_plugin_registration_returns_a_disposer_and_rejects_duplicates(registry) -> None:
    preset = AgentPreset(
        id="plugin-demo", name="插件预设", source="plugin",
        capabilities={
            "tools": {"allow": ["read_file"], "allow_all": False, "deny": []},
            "mode": "act",
        },
        permission_ceiling="ask_writes",
        persona=Persona(prefix="插件人格"),
        default_model=ModelSelection(model="inherit"),
    )
    dispose = registry.register(preset, source="plugin")
    assert registry.get("plugin-demo").name == "插件预设"
    dispose()
    dispose()  # idempotent
    with pytest.raises(PresetNotFoundError):
        registry.get("plugin-demo")

    with pytest.raises(PresetConflictError, match="already registered"):
        registry.register(
            {**preset.as_dict(), "id": "architect"}, source="plugin",
        )
    with pytest.raises(PresetConflictError, match="built-in"):
        registry.put_user_preset(_writer_preset(id="architect"))


def test_session_and_workspace_bindings_persist_and_lock(
    registry, tmp_path,
) -> None:
    registry.put_user_preset(_writer_preset())
    registry.bind_session("conv-1", "docs-writer")
    registry.bind_workspace(tmp_path / "workspace", "architect")

    reopened = AgentPresetRegistry(registry.root)
    assert reopened.preset_for_session("conv-1") == "docs-writer"
    assert reopened.preset_for_workspace(tmp_path / "workspace") == "architect"
    assert reopened.preset_for_session("unknown") is None

    with pytest.raises(PresetLockedError):
        reopened.bind_session("conv-1", "reviewer", session_started=True)
    assert reopened.bind_session("conv-1", "docs-writer", session_started=True) == "docs-writer"

    assert reopened.unbind_workspace(tmp_path / "workspace") is True
    reopened.delete_user_preset("docs-writer")
    assert reopened.preset_for_session("conv-1") is None


# ------------------------------------------------------------- HTTP smoke test
def test_http_smoke_register_query_switch_and_resolve_effective_session(client, tmp_path) -> None:
    listed = client.get("/api/presets")
    assert listed.status_code == 200
    body = listed.json()
    assert body["default"] == "default"
    assert {"default", "architect", "reviewer"} <= {row["id"] for row in body["presets"]}

    created = client.post("/api/presets", json=_writer_preset())
    assert created.status_code == 201, created.text
    created_body = created.json()
    assert created_body["revision"] == 1
    assert created_body["permission_ceiling"] == "ask_writes"

    fetched = client.get("/api/presets/docs-writer")
    assert fetched.status_code == 200
    assert fetched.json()["capabilities"]["tools"]["deny"] == ["local_shell"]

    updated = client.post("/api/presets", json=_writer_preset(description="更新后的描述"))
    assert updated.status_code == 200, updated.text
    assert updated.json()["revision"] == 2
    assert updated.json()["description"] == "更新后的描述"

    # Switch the session preset, then resolve the effective surface from the binding.
    bind = client.post("/api/presets/sessions/conv-9/bind", json={"preset_id": "docs-writer"})
    assert bind.status_code == 200 and bind.json()["preset_id"] == "docs-writer"
    bound = client.get("/api/presets/sessions/conv-9").json()
    assert bound["preset_id"] == bound["effective_preset_id"] == "docs-writer"

    resolved = client.post("/api/presets/resolve", json={
        "conversation_id": "conv-9",
        "session_read_only": True,
        "session_permission_mode": "full_access",
        "session_tool_allow": ["read_file", "write_file", "web_search"],
        "persona_variables": {"workspace": "/repo"},
    })
    assert resolved.status_code == 200, resolved.text
    resolution = resolved.json()
    assert resolution["preset_id"] == "docs-writer"
    assert resolution["model"] == "fast-model"
    assert resolution["mode"] == "act"
    assert resolution["permissions"]["read_only"] is True
    assert resolution["permissions"]["permission_mode"] == "read_only"
    assert resolution["permissions"]["tool_allow"] == ["read_file", "write_file"]
    assert resolution["permissions"]["tool_deny"] == ["local_shell"]
    assert resolution["persona"]["sections"][0]["text"].endswith("工作区：/repo；不要执行命令。")

    # An explicit model/mode from the session wins over the preset defaults.
    explicit = client.post("/api/presets/resolve", json={
        "preset_id": "docs-writer",
        "explicit_model": "user-model",
        "explicit_mode": "plan",
        "mode_explicit": True,
    }).json()
    assert explicit["model"] == "user-model"
    assert explicit["mode"] == "plan"

    # A started session cannot switch to another preset.
    locked = client.post("/api/presets/sessions/conv-9/bind", json={
        "preset_id": "reviewer", "session_started": True,
    })
    assert locked.status_code == 409
    assert locked.json()["detail"]["code"] == "preset_locked"

    bind_workspace = client.post("/api/presets/workspaces/bind", json={
        "workspace": str(tmp_path / "external-ws"), "preset_id": "docs-writer",
    })
    assert bind_workspace.status_code == 200
    assert client.get("/api/presets/workspaces", params={
        "workspace": str(tmp_path / "external-ws"),
    }).json()["preset_id"] == "docs-writer"


def test_http_tool_presentation_summarizes_and_redacts_sensitive_arguments(client) -> None:
    presented = client.post("/api/presets/tool-presentation", json={
        "tool": "local_file",
        "arguments": {
            "action": "write", "path": "notes.txt",
            "api_key": "sk-live-abcdefghijklmnopqrst", "content": "token=topsecretvalue",
        },
        "result": {"ok": True, "content": "wrote notes.txt"},
    })
    assert presented.status_code == 200
    body = presented.json()
    assert body["title"] == "文件操作"
    assert body["summary"] == "write notes.txt"
    assert body["arguments"]["api_key"] == "***"
    assert body["arguments"]["content"] == "token=***"
    assert body["result"] == {"kind": "ok", "summary": "wrote notes.txt"}

    typed = client.post("/api/presets/tool-presentation", json={
        "tool": "browser_type", "arguments": {"ref": "e2", "text": "password123"},
    }).json()
    assert typed["arguments"]["text"] == "***"
    assert typed["summary"] == "***"


def test_http_errors_are_structured_and_untrusted_origins_are_rejected(client) -> None:
    missing = client.get("/api/presets/nope")
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "preset_not_found"

    immutable = client.post("/api/presets", json=_writer_preset(id="reviewer"))
    assert immutable.status_code == 409 and immutable.json()["detail"]["code"] == "preset_conflict"

    invalid = client.post(
        "/api/presets", json=_writer_preset(id="bad-ceiling", permission_ceiling="root"),
    )
    assert invalid.status_code == 422 and invalid.json()["detail"]["code"] == "preset_invalid"

    hostile = client.post(
        "/api/presets", json=_writer_preset(id="hostile-write"),
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert hostile.status_code == 403
    assert hostile.json()["detail"]["code"] == "preset_untrusted"
    assert client.get("/api/presets/hostile-write").status_code == 404


def test_presentation_classifies_results_and_is_registry_extensible() -> None:
    assert classify_result({"is_error": True, "content": "boom"}) == "error"
    assert classify_result({"denied": True}) == "denied"
    assert classify_result({"ok": True, "truncated": True}) == "truncated"
    assert classify_result(None) == "empty"
    assert classify_result("Traceback: boom") == "error"

    call = present_tool_call("delegate_task", {"goal": "调查认证流程"})
    assert call["title"] == "委派子任务"
    assert call["summary"] == "调查认证流程"


# ----------------------------------------- existing surfaces now delegate here
def test_u4_session_presets_delegate_to_the_shared_store(tmp_path, monkeypatch) -> None:
    import atlas.api.u4_router as u4_router

    db_dir = tmp_path / "db"
    db_dir.mkdir()
    document = db_dir / "u4-data.json"
    document.write_text(
        json.dumps({"settings": {"language": "zh"}, "proposals": []}), encoding="utf-8",
    )
    monkeypatch.setattr(
        u4_router, "get_config", lambda: SimpleNamespace(db_path=db_dir / "atlas.sqlite3"),
    )
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(u4_router.router)
    client = TestClient(app)

    created = client.post("/api/u4/presets", json={
        "label": "写作会话", "workspace": str(tmp_path), "model": "m1", "skills": ["a", "a", "b"],
    })
    assert created.status_code == 200, created.text
    preset = created.json()
    assert preset["label"] == "写作会话"
    assert client.get("/api/u4/presets").json()["presets"] == [preset]
    # The shared document's unrelated keys survive the delegated write.
    assert json.loads(document.read_text(encoding="utf-8"))["settings"] == {"language": "zh"}

    assert client.post(
        "/api/u4/presets", json={"label": "x", "workspace": "relative"},
    ).status_code == 422
    assert client.delete(f"/api/u4/presets/{preset['id']}").json() == {"deleted": True}
    assert client.get("/api/u4/presets").json()["presets"] == []


def test_permissions_router_preset_table_uses_the_shared_view(tmp_path, monkeypatch) -> None:
    import atlas.approval_policy as policy

    monkeypatch.setattr(policy, "_path", lambda: tmp_path / "approval-permissions.json")
    app = FastAPI()
    app.include_router(permissions_router)
    client = TestClient(app)

    table = client.get("/api/permissions/presets").json()
    assert [item["name"] for item in table["presets"]] == ["observe", "ask", "trusted", "free"]
    assert client.get("/api/permissions").json()["presets"] == table["presets"]
