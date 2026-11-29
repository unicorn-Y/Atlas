"""Remote workspace scope (remoteSessionId/generation) and editor targets."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.workspace_router import router as workspace_router
from atlas.remote import ide as remote_ide
from atlas.remote import workspace as remote_workspace

pytestmark = pytest.mark.unit


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(workspace_router)
    return TestClient(app)


def test_remote_workspace_scope_carries_session_and_generation() -> None:
    scope = remote_workspace.workspace_scope(
        "ssh://build-host/srv/project", remote_session_id="rs-7", generation=3,
    )
    assert scope.host_type == "ssh"
    assert scope.host_id == "build-host"
    assert scope.workspace_identity == "ssh://build-host/srv/project"
    assert scope.remote_session_id == "rs-7" and scope.generation == 3
    value = scope.as_dict()
    assert value["workspaceKey"] == {"host_type": "ssh", "host_id": "build-host"}
    assert value["scopeKey"] == scope.scope_key

    other_generation = remote_workspace.workspace_scope(
        "ssh://build-host/srv/project", remote_session_id="rs-7", generation=4,
    )
    assert other_generation.scope_key != scope.scope_key


def test_server_workspace_scope_gets_a_stable_key() -> None:
    scope = remote_workspace.workspace_scope(
        "server://BuildBox/srv/app", remote_session_id="rs-1", generation=1,
    )
    assert scope.host_type == "server" and scope.host_id == "buildbox"
    assert scope.workspace_identity == "server://buildbox/srv/app"
    assert scope.workspace_key


def test_remote_workspace_scope_rejects_partial_session_pairs() -> None:
    with pytest.raises(remote_workspace.WorkspaceScopeError):
        remote_workspace.workspace_scope("ssh://build-host/srv/project", generation=2)
    with pytest.raises(remote_workspace.WorkspaceScopeError):
        remote_workspace.workspace_scope("/tmp/local", remote_session_id="rs-1")
    with pytest.raises(remote_workspace.WorkspaceScopeError):
        remote_workspace.workspace_scope("ssh://build-host/srv/project", remote_session_id="bad id")
    with pytest.raises(remote_workspace.WorkspaceScopeError):
        remote_workspace.workspace_scope(
            "ssh://build-host/srv/project", remote_session_id="rs-1", generation=-1,
        )


def test_workspace_identity_endpoint_returns_remote_fields() -> None:
    response = _client().get(
        "/api/workspace/identity",
        params={
            "root": "ssh://build-host/srv/project",
            "remote_session_id": "rs-7",
            "generation": 3,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["remoteSessionId"] == "rs-7"
    assert body["generation"] == 3
    assert body["workspaceKey"]["host_id"] == "build-host"
    bad = _client().get(
        "/api/workspace/identity",
        params={"root": "ssh://build-host/srv/project", "generation": 2},
    )
    assert bad.status_code == 400


def test_remote_editor_target_builds_vscode_remote_uri() -> None:
    target = remote_ide.resolve_editor_target(
        "ssh://build-host/srv/project", "src/main app.py", "vscode",
    )
    assert target["kind"] == "ssh-remote"
    assert target["host"] == "build-host"
    assert target["remote_path"] == "/srv/project/src/main app.py"
    assert target["uri"] == "vscode-remote://ssh-remote+build-host/srv/project/src/main%20app.py"
    assert target["command"] == ["code", "--file-uri", target["uri"]]


def test_remote_editor_target_rejects_escape_and_bad_ssh_uri() -> None:
    with pytest.raises(remote_ide.EditorTargetError):
        remote_ide.resolve_editor_target("ssh://build-host/srv/project", "../etc/passwd")
    with pytest.raises(remote_ide.EditorTargetError):
        remote_ide.resolve_editor_target("ssh://user:secret@build-host/srv/project", "a.py")


def test_remote_editor_open_route_launches_validated_command(monkeypatch) -> None:
    import atlas.api.workspace_router as module

    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(
        module.subprocess,
        "Popen",
        lambda command, **kwargs: calls.append((command, kwargs)),
    )
    response = _client().post("/api/workspace/remote-editor/open", json={
        "workspace": "ssh://build-host/srv/project", "path": "src/app.py", "editor": "vscode",
    })
    assert response.status_code == 200, response.text
    assert response.json()["launched"] is True
    assert calls and calls[0][0][:2] == ["code", "--file-uri"]
    assert calls[0][0][2].startswith("vscode-remote://ssh-remote+build-host/")
    local = _client().post("/api/workspace/remote-editor/open", json={
        "workspace": str(module.DATA_ROOT), "path": "a.txt",
    })
    assert local.status_code == 400


def test_remote_editor_target_api_and_local_file(tmp_path) -> None:
    file = tmp_path / "note.txt"
    file.write_text("hello", encoding="utf-8")
    client = _client()
    remote = client.post("/api/workspace/remote-editor", json={
        "workspace": "ssh://build-host/srv/project", "path": "src/app.py", "editor": "vscode",
    })
    assert remote.status_code == 200, remote.text
    assert remote.json()["uri"].startswith("vscode-remote://ssh-remote+build-host/")
    local = client.post("/api/workspace/remote-editor", json={
        "workspace": str(tmp_path), "path": "note.txt", "editor": "vscode",
    })
    assert local.status_code == 200, local.text
    assert local.json()["kind"] == "local"
    assert local.json()["uri"].startswith("file://")
    escaped = client.post("/api/workspace/remote-editor", json={
        "workspace": str(tmp_path), "path": "../outside.txt",
    })
    assert escaped.status_code == 400
