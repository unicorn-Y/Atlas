"""File-service batch/hidden/ignore APIs plus git discard/ignored/checkpoint APIs.

These routes close the ZCode parity gaps recorded for ``file-service`` and
``git-service``: one batch existence probe, an explicit hidden-file view,
editable ignore rules on tree/search/watcher, discard/ignored/ahead-behind, and
the four checkpoint operations (create/diff/restore/delete).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from atlas.agent.checkpoints import ShadowGitCheckpointStore
from atlas.api import workspace_router
from atlas.api.app_services import AppServices

pytestmark = pytest.mark.unit


def _fake_server(root: Path) -> SimpleNamespace:
    def _workspace_path(workspace: str, relative: str = "") -> tuple[Path, Path]:
        base = Path(workspace).resolve()
        target = (base / relative).resolve()
        if target != base and base not in target.parents:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        return base, target

    return SimpleNamespace(
        _workspace_path=_workspace_path,
        _WORKSPACE_IGNORES={".git", "node_modules", ".venv", "__pycache__"},
    )


@pytest.fixture()
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(workspace_router, "_server", lambda: _fake_server(tmp_path))
    app = FastAPI()
    app.state.services = AppServices()
    app.include_router(workspace_router.router)
    return TestClient(app), tmp_path


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=True,
    )


def _init_repo(root: Path) -> None:
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Atlas Test")
    (root / "tracked.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "-m", "initial")


# -- file service -----------------------------------------------------------


def test_tree_hidden_and_zcodeignore_filters(client) -> None:
    http, root = client
    (root / "visible.txt").write_text("v", encoding="utf-8")
    (root / ".hidden.txt").write_text("h", encoding="utf-8")
    (root / "drop.log").write_text("log", encoding="utf-8")
    (root / "keep.log").write_text("log", encoding="utf-8")
    (root / ".zcodeignore").write_text("*.log\n!keep.log\n", encoding="utf-8")

    shown = http.get("/api/workspace/tree", params={"root": str(root)}).json()["entries"]
    names = {entry["name"] for entry in shown}
    assert "visible.txt" in names
    assert ".hidden.txt" in names
    assert "keep.log" in names
    assert "drop.log" not in names

    hidden = http.get(
        "/api/workspace/tree", params={"root": str(root), "include_hidden": False},
    ).json()["entries"]
    hidden_names = {entry["name"] for entry in hidden}
    assert ".hidden.txt" not in hidden_names
    assert "visible.txt" in hidden_names


def test_search_applies_editable_ignore_rules(client) -> None:
    http, root = client
    (root / "drop.log").write_text("log", encoding="utf-8")
    (root / "keep.txt").write_text("keep", encoding="utf-8")
    (root / ".zcodeignore").write_text("*.log\n", encoding="utf-8")

    files = http.get(
        "/api/workspace/search", params={"root": str(root), "q": "log"},
    ).json()["files"]
    assert [item["path"] for item in files] == []


def test_check_files_exist_batch_preserves_order_and_rejects_escape(client) -> None:
    http, root = client
    (root / "a.txt").write_text("a", encoding="utf-8")
    (root / "sub").mkdir()
    response = http.post("/api/workspace/files/check", json={
        "root": str(root), "paths": ["a.txt", "missing.txt", "sub"],
    })
    assert response.status_code == 200, response.text
    files = response.json()["files"]
    assert [item["path"] for item in files] == ["a.txt", "missing.txt", "sub"]
    assert files[0]["exists"] is True and files[0]["type"] == "file"
    assert files[1]["exists"] is False
    assert files[2]["exists"] is True and files[2]["type"] == "dir"

    escaped = http.post("/api/workspace/files/check", json={
        "root": str(root), "paths": ["../outside.txt"],
    })
    assert escaped.status_code == 400


# -- git service ------------------------------------------------------------


def test_discard_restores_tracked_and_removes_untracked(client) -> None:
    http, root = client
    _init_repo(root)
    (root / "tracked.txt").write_text("two\n", encoding="utf-8")
    (root / "untracked.txt").write_text("new\n", encoding="utf-8")

    response = http.post("/api/git/discard", json={
        "root": str(root), "paths": ["tracked.txt", "untracked.txt"],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "discard"
    assert (root / "tracked.txt").read_text(encoding="utf-8") == "one\n"
    assert not (root / "untracked.txt").exists()


def test_discard_staged_resets_index_and_worktree(client) -> None:
    http, root = client
    _init_repo(root)
    (root / "tracked.txt").write_text("staged\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    assert "M " in _git(root, "status", "--porcelain").stdout

    response = http.post("/api/git/discard", json={
        "root": str(root), "paths": ["tracked.txt"], "staged": True,
    })
    assert response.status_code == 200, response.text
    assert (root / "tracked.txt").read_text(encoding="utf-8") == "one\n"
    assert _git(root, "status", "--porcelain").stdout == ""


def test_ignored_paths_returns_gitignored_files(client) -> None:
    http, root = client
    _init_repo(root)
    (root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (root / "ignored.txt").write_text("secret\n", encoding="utf-8")
    _git(root, "add", ".gitignore")

    body = http.get("/api/git/ignored", params={"root": str(root)}).json()
    assert body["paths"] == ["ignored.txt"]


def test_branch_comparison_reports_ahead_and_behind(client) -> None:
    http, root = client
    _init_repo(root)
    _git(root, "switch", "-c", "feature")
    (root / "feature.txt").write_text("feature\n", encoding="utf-8")
    _git(root, "add", "feature.txt")
    _git(root, "commit", "-m", "feature")

    body = http.get("/api/git/branch-comparison", params={
        "root": str(root), "base": "main", "head": "feature",
    }).json()
    assert body["ahead"] == 1
    assert body["behind"] == 0
    assert body["current"] == "feature"


def test_checkpoint_create_diff_restore_delete(client, tmp_path: Path, monkeypatch) -> None:
    http, root = client
    (root / "src.py").write_text("print(1)\n", encoding="utf-8")
    store = ShadowGitCheckpointStore(tmp_path / "store")
    app = FastAPI()
    app.state.services = AppServices(orchestrator=SimpleNamespace(checkpoints=store))
    app.include_router(workspace_router.router)
    checkpoint_client = TestClient(app)

    created = checkpoint_client.post("/api/checkpoints", json={
        "workspace": str(root), "paths": ["src.py"],
    })
    assert created.status_code == 201, created.text
    checkpoint_id = created.json()["id"]
    assert (store.storage_dir / checkpoint_id / "manifest.json").is_file()

    (root / "src.py").write_text("print(2)\n", encoding="utf-8")
    diff = checkpoint_client.get(f"/api/checkpoints/{checkpoint_id}/diff")
    assert diff.status_code == 200, diff.text
    changed = diff.json()["changes"][0]
    assert changed["status"] == "modified"
    assert "-print(1)" in changed["diff"]
    assert "+print(2)" in changed["diff"]

    restored = checkpoint_client.post(f"/api/checkpoints/{checkpoint_id}/restore")
    assert restored.status_code == 200, restored.text
    assert (root / "src.py").read_text(encoding="utf-8") == "print(1)\n"

    deleted = checkpoint_client.delete(f"/api/checkpoints/{checkpoint_id}")
    assert deleted.status_code == 200
    assert not (store.storage_dir / checkpoint_id).exists()
    assert checkpoint_client.delete(f"/api/checkpoints/{checkpoint_id}").status_code == 404