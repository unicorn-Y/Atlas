import asyncio

import pytest
from fastapi import HTTPException

from atlas.api.skills_router import (
    ProjectCommandPayload,
    create_project_command,
    delete_project_command,
    get_project_command,
    update_project_command,
    _project_command_path,
)
from atlas.runtime.command_registry import dynamic_commands_revision
from atlas.runtime.commands import list_user_commands


@pytest.mark.unit
def test_project_command_crud_refreshes_discovery(tmp_path):
    before = dynamic_commands_revision()
    workspace = str(tmp_path)
    payload = ProjectCommandPayload(name="summarize", description="Summarize", argument_hint="$FILE", body="Review $FILE")

    created = asyncio.run(create_project_command("atlas-project", payload, workspace))
    assert created["source"] == "atlas-project"
    assert (tmp_path / ".atlas" / "commands" / "summarize.md").is_file()
    assert dynamic_commands_revision() == before + 1
    assert any(item.source == "atlas-project" and item.name == "summarize" for item in list_user_commands(tmp_path))

    loaded = asyncio.run(get_project_command("atlas-project", "summarize", workspace))
    assert loaded["body"].strip() == "Review $FILE"
    updated = asyncio.run(update_project_command(
        "atlas-project", "summarize",
        ProjectCommandPayload(description="Updated", argument_hint="", body="New body"), workspace,
    ))
    assert updated["description"] == "Updated"
    assert asyncio.run(get_project_command("atlas-project", "summarize", workspace))["body"].strip() == "New body"

    deleted = asyncio.run(delete_project_command("atlas-project", "summarize", workspace))
    assert deleted["deleted"] is True
    assert not (tmp_path / ".atlas" / "commands" / "summarize.md").exists()
    assert dynamic_commands_revision() == before + 3


@pytest.mark.unit
def test_project_command_rejects_traversal_and_unknown_source(tmp_path):
    with pytest.raises(HTTPException) as traversal:
        _project_command_path(str(tmp_path), "atlas-project", "../escape")
    assert traversal.value.status_code == 422
    with pytest.raises(HTTPException) as source:
        _project_command_path(str(tmp_path), "other", "safe")
    assert source.value.status_code == 422


@pytest.mark.unit
def test_project_command_rejects_symlinked_command_root(tmp_path):
    external = tmp_path.parent / f"{tmp_path.name}-outside"
    external.mkdir(exist_ok=True)
    link = tmp_path / ".atlas"
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"directory symlinks unavailable: {exc}")
    with pytest.raises(HTTPException) as error:
        _project_command_path(str(tmp_path), "atlas-project", "safe", create=True)
    assert error.value.status_code == 409
