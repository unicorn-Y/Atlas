"""Skill availability, command availability and their HTTP seams."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api.app_services import AppServices
from atlas.api import usage_router
from atlas.api.skills_router import list_skills, set_skill_enabled
from atlas.runtime.command_availability import CommandAvailabilityStore
from atlas.runtime.commands import SlashCommandRegistry, UserCommand
from atlas.skills import SkillManager
from atlas.skills.availability import SkillAvailabilityStore

pytestmark = pytest.mark.unit


def _write_skill(root: Path, name: str = "demo-skill") -> Path:
    folder = root / "category" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        "---\n"
        f"name: {name}\n"
        "description: Demo skill for availability tests\n"
        "version: 1.0.0\n"
        "---\n\nBody.\n",
        encoding="utf-8",
    )
    return folder


def test_disabled_skill_is_excluded_from_available_catalogs(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    _write_skill(skills_root)
    store = SkillAvailabilityStore(tmp_path / "skill-availability.json")
    manager = SkillManager(skills_root, availability=store)
    manager.scan_skills_sync()

    assert [skill.name for skill in manager.list_skills()] == ["demo-skill"]
    assert manager.get_skill("demo-skill") is not None

    result = manager.set_enabled("demo-skill", False)
    assert result["changed"] is True
    assert manager.list_skills() == []
    assert manager.list_model_skills() == []
    assert manager.get_skill("demo-skill") is None
    assert manager.get_skill("demo-skill", include_disabled=True).enabled is False

    listed = manager.list_skills(include_disabled=True)
    assert len(listed) == 1 and listed[0].enabled is False
    assert store.disabled_names() == {"demo-skill"}

    reloaded = SkillManager(skills_root, availability=SkillAvailabilityStore(store.path))
    reloaded.scan_skills_sync()
    assert reloaded.list_skills() == []
    assert reloaded.list_skills(include_disabled=True)[0].enabled is False


def test_skill_toggle_endpoint_and_list_contract(tmp_path: Path) -> None:
    skills_root = tmp_path / "skills"
    _write_skill(skills_root)
    manager = SkillManager(skills_root, availability=SkillAvailabilityStore(tmp_path / "a.json"))
    manager.scan_skills_sync()
    services = AppServices(skill_mgr=manager)

    listed = asyncio.run(list_skills(services, category=None, include_disabled=False))
    assert listed["count"] == 1 and listed["disabled_count"] == 0

    disabled = asyncio.run(set_skill_enabled(services, "demo-skill", {"enabled": False}))
    assert disabled["enabled"] is False
    assert disabled["skill"]["enabled"] is False
    assert asyncio.run(list_skills(services, category=None, include_disabled=False))["count"] == 0
    with_disabled = asyncio.run(list_skills(services, category=None, include_disabled=True))
    assert with_disabled["count"] == 1 and with_disabled["disabled_count"] == 1


def test_command_availability_hides_and_blocks_disabled_commands(tmp_path: Path, monkeypatch) -> None:
    store = CommandAvailabilityStore(tmp_path / "commands.json")
    monkeypatch.setattr(usage_router, "_command_availability_store", store)
    command = UserCommand(
        id="atlas:review-notes", name="review-notes", description="Review",
        argument_hint="", source="atlas", source_priority=50,
    )
    monkeypatch.setattr(usage_router, "_user_commands", lambda workspace=None: [command])
    services = AppServices(slash_command_registry=SlashCommandRegistry())

    listed = asyncio.run(usage_router.list_commands(services, workspace=None, include_disabled=False))
    assert [item["id"] for item in listed["commands"]] == ["atlas:review-notes"]

    toggled = asyncio.run(usage_router.set_command_enabled(
        services, "atlas:review-notes", {"enabled": False}, workspace=None,
    ))
    assert toggled["enabled"] is False
    assert asyncio.run(usage_router.list_commands(services, workspace=None, include_disabled=False))["commands"] == []
    including = asyncio.run(usage_router.list_commands(services, workspace=None, include_disabled=True))
    assert including["commands"][0]["enabled"] is False
    assert including["disabled_count"] == 1

    with pytest.raises(Exception) as blocked:
        asyncio.run(usage_router.render_command(
            services, {"id": "atlas:review-notes", "arguments": ""},
        ))
    assert "停用" in str(blocked.value)
