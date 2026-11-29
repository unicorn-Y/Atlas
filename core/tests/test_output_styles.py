"""Output-style catalog: built-ins, file-backed styles and active selection."""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas import output_styles
from atlas.output_styles import (
    create_output_style,
    delete_output_style,
    get_output_style,
    list_output_styles,
    resolve_active_output_style,
    update_output_style,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _styles_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "output-styles"
    monkeypatch.setenv("ATLAS_OUTPUT_STYLES_DIR", str(directory))
    return directory


def test_builtins_include_explanatory_and_learning() -> None:
    ids = [item["id"] for item in list_output_styles(include_builtin=True)]
    assert ids[:5] == ["default", "concise", "detailed", "explanatory", "learning"]
    assert "教学" in get_output_style("learning")["persona"]


def test_create_update_delete_round_trip(tmp_path: Path) -> None:
    created = create_output_style("我的风格", "语气轻松，先给结论。", "团队默认")
    assert created["id"].startswith("style-")
    assert get_output_style(created["id"])["name"] == "我的风格"
    assert (output_styles.output_styles_dir() / f"{created['id']}.md").is_file()

    updated = update_output_style(created["id"], name="新名字", persona="更简洁")
    assert updated["name"] == "新名字" and updated["persona"] == "更简洁"
    assert delete_output_style(created["id"]) is True
    assert get_output_style(created["id"]) is None


def test_create_avoids_builtin_and_existing_ids() -> None:
    first = create_output_style("Concise", "x")
    assert first["id"] != "concise"
    with pytest.raises(FileExistsError):
        create_output_style("My style", "x", style_id=first["id"])


def test_active_style_wins_over_preset() -> None:
    created = create_output_style("File style", "文件里的 persona")
    resolved = resolve_active_output_style({
        "output_style": {
            "preset": "balanced",
            "custom_persona": "",
            "active_style": created["id"],
        },
    })
    assert resolved is not None and resolved["persona"] == "文件里的 persona"
    fallback = resolve_active_output_style({"output_style": {"preset": "custom", "custom_persona": "内联"}})
    assert fallback is not None and fallback["persona"] == "内联"


def test_builtin_cannot_be_deleted_or_edited() -> None:
    assert delete_output_style("learning") is False
    with pytest.raises(ValueError):
        update_output_style("learning", name="x")

def test_multiple_enabled_styles_compose_in_priority_order() -> None:
    first = create_output_style("Concise teaching", "先给结论，再用一句话解释。")
    second = create_output_style("Warm", "语气自然友好。")
    settings = {
        "output_style": {
            "preset": "balanced",
            "active_style": first["id"],
            "enabled_styles": [first["id"], second["id"], "missing-file"],
        },
    }
    resolved = output_styles.resolve_enabled_output_styles(settings)
    assert [item["id"] for item in resolved] == [first["id"], second["id"]]

    prompt = output_styles.compose_output_style_prompt(resolved)
    assert "earlier style has priority" in prompt
    assert prompt.index(first["name"]) < prompt.index(second["name"])
    assert "先给结论" in prompt and "语气自然友好" in prompt


def test_single_enabled_style_keeps_the_legacy_prompt_bytes() -> None:
    style = get_output_style("learning")
    assert style is not None
    prompt = output_styles.compose_output_style_prompt([style])
    assert prompt.startswith("Use this user-selected output style only")
    assert "Persona text:" in prompt
    assert style["persona"] in prompt


def test_enabled_styles_fall_back_to_active_style_when_absent() -> None:
    settings = {"output_style": {"preset": "concise", "active_style": "learning"}}
    assert output_styles.enabled_output_style_ids(settings) == []
    resolved = output_styles.resolve_enabled_output_styles(settings)
    assert [item["id"] for item in resolved] == ["learning"]
