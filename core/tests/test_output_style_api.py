"""Output-style HTTP surface: built-ins, custom files and active selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.api import output_style_settings_router as router

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings: dict = {}
    monkeypatch.setenv("ATLAS_OUTPUT_STYLES_DIR", str(tmp_path / "styles"))
    monkeypatch.setattr(router, "load_user_settings", lambda: dict(settings))
    monkeypatch.setattr(router, "save_user_settings", lambda value: settings.update(value))
    return settings


def test_default_response_lists_builtins() -> None:
    response = router.get_output_style_settings()
    assert response["preset"] == "balanced"
    assert response["builtin_styles"][:5] == ["default", "concise", "detailed", "explanatory", "learning"]
    assert any(item["id"] == "learning" for item in response["styles"])


def test_create_and_activate_custom_style() -> None:
    created = router.post_output_style(router.OutputStyleFileCreate(
        name="Team voice", persona="先给结论，再解释。", description="团队默认",
    ))
    style_id = created["id"]
    assert created["styles"][-1]["id"] == style_id

    saved = router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="", style_id=style_id,
    ))
    assert saved["active_style"] == style_id
    assert saved["style_id"] == style_id
    assert router.get_output_style_settings()["active_style"] == style_id


def test_builtin_style_can_be_active_without_persona() -> None:
    saved = router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="", style_id="learning",
    ))
    assert saved["active_style"] == "learning"


def test_unknown_style_is_rejected() -> None:
    with pytest.raises(Exception) as error:
        router.update_output_style_settings(router.OutputStyleSettingsUpdate(
            preset="balanced", custom_persona="", style_id="missing-style",
        ))
    assert "422" in str(error.value) or "未知" in str(error.value)


def test_delete_custom_style_clears_active_style() -> None:
    created = router.post_output_style(router.OutputStyleFileCreate(name="Temp", persona="x"))
    router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="", style_id=created["id"],
    ))
    deleted = router.remove_output_style(created["id"])
    assert deleted["deleted"] == created["id"]
    assert router.get_output_style_settings()["active_style"] == ""

def test_multiple_styles_can_be_enabled_with_priority() -> None:
    saved = router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="",
        enabled_styles=["learning", "concise", "learning"],
    ))
    assert saved["enabled_styles"] == ["learning", "concise"]
    assert saved["active_style"] == "learning"  # single-active compatibility
    assert saved["effective_styles"] == ["learning", "concise"]

    # An old client that only sends preset/style_id keeps the multi-style list.
    kept = router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="", style_id="concise",
    ))
    assert kept["enabled_styles"] == ["learning", "concise"]


def test_unknown_style_in_enabled_list_is_rejected() -> None:
    with pytest.raises(Exception) as error:
        router.update_output_style_settings(router.OutputStyleSettingsUpdate(
            preset="balanced", custom_persona="", enabled_styles=["concise", "nope"],
        ))
    assert "422" in str(error.value) or "未知" in str(error.value)


def test_deleting_an_enabled_style_removes_it_from_the_list() -> None:
    created = router.post_output_style(router.OutputStyleFileCreate(name="Temp2", persona="x"))
    router.update_output_style_settings(router.OutputStyleSettingsUpdate(
        preset="balanced", custom_persona="", enabled_styles=["concise", created["id"]],
    ))
    router.remove_output_style(created["id"])
    response = router.get_output_style_settings()
    assert created["id"] not in response["enabled_styles"]
    assert response["active_style"] == "concise"
