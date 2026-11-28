"""Workspace file watch (SSE), git stage/unstage, and SSH PTY cwd.

The watch tests exercise the pure snapshot/diff/debounce helpers, one live
poller, and the SSE route's ready/disconnect lifecycle.  Git tests use a real
temporary repository for both partitions and the stage/unstage whitelist.  The
SSH tests never open a network connection: the remote target is faked and the
PTY child is a local Python process, so only the cwd/metadata contract is
asserted.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from atlas.api import workspace_router
from atlas.api.app_services import AppServices
from atlas.api.terminal_pty_router import install_terminal_pty_lifecycle
from atlas.api.terminal_pty_router import router as terminal_pty_router
from atlas.api.workspace_router import (
    GitPathsRequest,
    _WatchBatchBuffer,
    _diff_watch_snapshots,
    _scan_watch_tree,
    _watch_sessions,
    get_git_status,
    stage_git_paths,
    unstage_git_paths,
)
from atlas.ssh import SSHWorkspaceManager
from atlas.tools import terminal_pty
from atlas.tools.terminal_pty import (
    TerminalPtyError,
    TerminalPtyManager,
    resolve_ssh_target,
    ssh_terminal_argv,
)

pytestmark = [pytest.mark.unit]


# -- watch helpers ----------------------------------------------------------


def _fake_server(base: Path) -> SimpleNamespace:
    def _workspace_path(root: str, relative: str = "") -> tuple[Path, Path]:
        root_path = Path(root).resolve()
        target = (root_path / relative).resolve()
        if target != root_path and root_path not in target.parents:
            raise HTTPException(status_code=400, detail="path escapes workspace root")
        return root_path, target

    return SimpleNamespace(
        _workspace_path=_workspace_path,
        _WORKSPACE_IGNORES={".git", "node_modules", ".venv", "__pycache__"},
    )


def test_watch_snapshot_ignores_dependency_and_git_trees(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print(1)\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (tmp_path / "node_modules" / "pkg").mkdir(parents=True)
    (tmp_path / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
    monkeypatch.setattr(workspace_router, "_server", lambda: _fake_server(tmp_path))

    snapshot, truncated = _scan_watch_tree(tmp_path, workspace_router._watch_ignores())
    assert truncated is False
    assert set(snapshot) == {"src/app.py"}
    assert snapshot["src/app.py"][1] == (tmp_path / "src" / "app.py").stat().st_size

    capped, capped_truncated = _scan_watch_tree(tmp_path, set(), max_files=1)
    assert capped_truncated is True
    assert len(capped) <= 1


def test_watch_diff_reports_create_modify_delete_and_rename(tmp_path):
    (tmp_path / "modify.txt").write_text("one", encoding="utf-8")
    (tmp_path / "delete.txt").write_text("bye", encoding="utf-8")
    (tmp_path / "rename-me.txt").write_text("stable content", encoding="utf-8")
    before, _ = _scan_watch_tree(tmp_path, set())

    (tmp_path / "modify.txt").write_text("one and two", encoding="utf-8")
    (tmp_path / "delete.txt").unlink()
    os.replace(tmp_path / "rename-me.txt", tmp_path / "renamed.txt")
    (tmp_path / "created.txt").write_text("new", encoding="utf-8")
    after, _ = _scan_watch_tree(tmp_path, set())

    events, truncated = _diff_watch_snapshots(before, after)
    assert truncated is False
    by_type: dict[str, list[dict[str, str]]] = {}
    for event in events:
        by_type.setdefault(event["type"], []).append(event)
    assert [item["path"] for item in by_type["modify"]] == ["modify.txt"]
    assert [item["path"] for item in by_type["delete"]] == ["delete.txt"]
    assert [item["path"] for item in by_type["create"]] == ["created.txt"]
    assert by_type["rename"] == [{"type": "rename", "path": "renamed.txt", "old_path": "rename-me.txt"}]

    limited, limited_truncated = _diff_watch_snapshots(before, after, max_events=1)
    assert limited_truncated is True
    assert len(limited) == 1


def test_watch_buffer_debounces_and_coalesces_edits():
    buffer = _WatchBatchBuffer(debounce_s=0.5, max_events=3)
    buffer.add([{"type": "create", "path": "a.txt"}], now=10.0)
    buffer.add([{"type": "modify", "path": "a.txt"}, {"type": "create", "path": "b.txt"}], now=10.2)
    # A create followed by writes stays one create; both wait for quiet.
    assert buffer.due(10.4) is False
    assert buffer.due(10.75) is True
    assert buffer.flush() == [
        {"type": "create", "path": "a.txt"},
        {"type": "create", "path": "b.txt"},
    ]

    # delete then recreate is a modification, not an unrelated pair.
    buffer.add([{"type": "delete", "path": "c.txt"}], now=20.0)
    buffer.add([{"type": "create", "path": "c.txt"}], now=20.1)
    assert buffer.flush() == [{"type": "modify", "path": "c.txt"}]

    # The per-batch cap bounds a pathological burst.
    buffer.add(
        [{"type": "create", "path": f"f{index}.txt"} for index in range(5)], now=30.0,
    )
    assert len(buffer.flush()) == 3


async def _next_batch(queue: asyncio.Queue[list[dict[str, object]]], timeout: float = 5.0) -> list[dict[str, object]]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return await asyncio.wait_for(queue.get(), timeout=max(0.05, deadline - time.monotonic()))
        except TimeoutError:
            continue
    raise AssertionError("watch poller produced no events")


async def test_watch_session_streams_events_and_stops_after_disconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_router, "_server", lambda: _fake_server(tmp_path))
    _watch_sessions.clear()
    session, queue = await workspace_router._acquire_watch_session(
        tmp_path.resolve(), interval_s=0.05, debounce_s=0.0,
    )
    poller = session.task
    try:
        # Ignored trees never surface, even when they change.
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "x.js").write_text("x", encoding="utf-8")
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("print('hi')\n", encoding="utf-8")
        batch = await _next_batch(queue)
        assert {"type": "create", "path": "src/app.py"} in batch
        assert all("node_modules" not in item["path"] for item in batch)

        (tmp_path / "src" / "app.py").write_text("print('changed')\n", encoding="utf-8")
        changed = await _next_batch(queue)
        assert {"type": "modify", "path": "src/app.py"} in changed
    finally:
        await workspace_router._release_watch_session(session, queue)

    assert _watch_sessions == {}
    assert poller is not None and poller.done()
    assert session.subscribers == set()


def test_watch_sse_route_ready_and_cleanup_on_close(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_router, "_server", lambda: _fake_server(tmp_path))
    _watch_sessions.clear()
    app = FastAPI()
    app.include_router(workspace_router.router)
    with TestClient(app) as live_client:
        with live_client.stream(
            "GET", "/api/workspace/watch",
            params={"root": str(tmp_path), "interval_ms": "100", "debounce_ms": "0"},
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            lines = response.iter_lines()
            first = next(lines)
            assert first == "event: ready"
            payload = next(lines)
            assert '"root"' in payload
    # Closing the stream releases the last subscriber and cancels its poller.
    deadline = time.monotonic() + 5.0
    while _watch_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _watch_sessions == {}


def test_watch_route_rejects_missing_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_router, "_server", lambda: _fake_server(tmp_path))
    app = FastAPI()
    app.include_router(workspace_router.router)
    client = TestClient(app)

    missing = client.get("/api/workspace/watch", params={"root": str(tmp_path / "nope")})
    assert missing.status_code == 404


# -- git stage / unstage ----------------------------------------------------


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _init_repo(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Watch Test")
    _git(root, "config", "user.email", "watch@example.test")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    (root / "b.txt").write_text("two\n", encoding="utf-8")
    (root / "c.txt").write_text("three\n", encoding="utf-8")
    _git(root, "add", "--", "a.txt", "b.txt", "c.txt")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _dirty_repo(tmp_path: Path) -> Path:
    root = _init_repo(tmp_path / "repo")
    (root / "a.txt").write_text("one changed\n", encoding="utf-8")
    (root / "c.txt").unlink()
    (root / "new.txt").write_text("brand new\n", encoding="utf-8")
    return root


async def test_git_status_partitions_staged_and_unstaged(tmp_path):
    root = _dirty_repo(tmp_path)
    status = await get_git_status(AppServices(), str(root))
    assert status["current"] == "master" or status["current"]
    assert {row["path"] for row in status["staged"]} == set()
    assert {row["path"] for row in status["unstaged"]} == {"a.txt", "c.txt", "new.txt"}
    assert {row["path"] for row in status["untracked"]} == {"new.txt"}
    assert status["clean"] is False

    _git(root, "add", "--", "a.txt")
    status = await get_git_status(AppServices(), str(root))
    assert {row["path"] for row in status["staged"]} == {"a.txt"}
    assert {row["path"] for row in status["unstaged"]} == {"c.txt", "new.txt"}
    assert status["counts"]["staged"] == 1


@pytest.mark.parametrize(
    ("action", "selected", "expect_staged", "expect_unstaged"),
    [
        ("stage", ["a.txt"], {"a.txt"}, {"c.txt", "new.txt"}),
        ("stage", ["a.txt", "c.txt", "new.txt"], {"a.txt", "c.txt", "new.txt"}, set()),
        ("unstage", ["a.txt"], set(), {"a.txt", "c.txt", "new.txt"}),
    ],
)
async def test_git_stage_unstage_parameterized(
    tmp_path, action, selected, expect_staged, expect_unstaged,
):
    root = _dirty_repo(tmp_path)
    if action == "unstage":
        _git(root, "add", "--", "a.txt")
    before = await get_git_status(AppServices(), str(root))
    if action == "stage":
        assert {row["path"] for row in before["unstaged"]} >= set(selected)
    else:
        assert {row["path"] for row in before["staged"]} >= set(selected)

    operation = stage_git_paths if action == "stage" else unstage_git_paths
    result = await operation(AppServices(), GitPathsRequest(root=str(root), paths=selected))
    assert result["action"] == action
    assert {row["path"] for row in result["staged"]} == expect_staged
    assert {row["path"] for row in result["unstaged"]} == expect_unstaged
    assert set(result["paths"]) == set(selected)


async def test_git_stage_rejects_escaping_batches_before_any_change(tmp_path):
    root = _dirty_repo(tmp_path)
    for bad in (["../outside.txt"], ["/etc/passwd"], ["C:\\Windows\\win.ini"], ["-n"]):
        with pytest.raises(HTTPException) as error:
            await stage_git_paths(AppServices(), GitPathsRequest(root=str(root), paths=bad))
        assert error.value.status_code in {400, 422}

    # A known-good path paired with an unknown one must stage nothing.
    with pytest.raises(HTTPException) as error:
        await stage_git_paths(AppServices(), GitPathsRequest(
            root=str(root), paths=["a.txt", "missing.txt"],
        ))
    assert error.value.status_code == 409
    status = await get_git_status(AppServices(), str(root))
    assert status["staged"] == []


async def test_git_stage_and_status_reject_non_repository(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(HTTPException) as error:
        await get_git_status(AppServices(), str(plain))
    assert error.value.status_code == 400

    with pytest.raises(HTTPException) as error:
        await stage_git_paths(AppServices(), GitPathsRequest(root=str(plain), paths=["a.txt"]))
    assert error.value.status_code == 400

    with pytest.raises(HTTPException) as error:
        await unstage_git_paths(AppServices(), GitPathsRequest(root=str(plain), paths=["a.txt"]))
    assert error.value.status_code == 400


async def test_git_unstage_without_first_commit_uses_index_removal(tmp_path):
    root = tmp_path / "fresh"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Watch Test")
    _git(root, "config", "user.email", "watch@example.test")
    (root / "first.txt").write_text("first\n", encoding="utf-8")
    await stage_git_paths(AppServices(), GitPathsRequest(root=str(root), paths=["first.txt"]))
    assert _git(root, "diff", "--cached", "--name-only").splitlines() == ["first.txt"]

    result = await unstage_git_paths(AppServices(), GitPathsRequest(root=str(root), paths=["first.txt"]))
    assert result["staged"] == []
    assert {row["path"] for row in result["unstaged"]} == {"first.txt"}


# -- SSH PTY cwd ------------------------------------------------------------


def test_ssh_terminal_target_quotes_remote_cwd_and_rejects_bad_aliases():
    target = SSHWorkspaceManager().terminal_cwd("ssh://build-host/srv/my project")
    assert target["host"] == "build-host"
    assert target["cwd"] == "/srv/my project"
    assert target["command"] == "cd -- '/srv/my project' && exec \"${SHELL:-/bin/sh}\" -l"
    assert target["workspace"] == "ssh://build-host/srv/my project"

    for bad in ("ssh://-oops/srv/app", "ssh://user@build-host/srv/app"):
        with pytest.raises(ValueError):
            SSHWorkspaceManager().terminal_cwd(bad)


def test_ssh_terminal_argv_uses_local_client_and_remote_command(monkeypatch):
    target = SSHWorkspaceManager().terminal_cwd("ssh://build-host/srv/app")
    monkeypatch.setattr(terminal_pty.shutil, "which", lambda name: "C:/Windows/System32/OpenSSH/ssh.exe" if name in {"ssh", "ssh.exe"} else None)
    argv = ssh_terminal_argv(target)
    assert argv == [
        "C:/Windows/System32/OpenSSH/ssh.exe", "-tt", "build-host", target["command"],
    ]

    monkeypatch.setattr(terminal_pty.shutil, "which", lambda _name: None)
    with pytest.raises(TerminalPtyError, match="OpenSSH"):
        ssh_terminal_argv(target)


async def test_ssh_pty_session_uses_fake_remote_cwd_without_network(tmp_path, monkeypatch):
    fake_target = {
        "host": "build-host",
        "cwd": "/srv/app",
        "workspace": "ssh://build-host/srv/app",
        "command": "cd -- /srv/app && exec \"${SHELL:-/bin/sh}\" -l",
        "shell": "posix",
        "limitation": "SSH terminal test limitation.",
    }
    monkeypatch.setattr(terminal_pty, "resolve_ssh_target", lambda uri: dict(fake_target))
    manager = TerminalPtyManager(output_limit=20_000)
    session = await manager.create_session(
        cwd="ssh://build-host/srv/app",
        argv=[sys.executable, "-u", "-c", "import time; print('REMOTE_READY', flush=True); time.sleep(30)"],
        force_pipe=True,
    )
    try:
        assert session["remote"] is True
        assert session["cwd"] == "ssh://build-host/srv/app"
        assert session["host"] == "build-host"
        assert session["remote_cwd"] == "/srv/app"
        assert session["shell"] == "ssh"
        assert session["local_cwd"] != "/srv/app"
        assert "SSH terminal test limitation." in session["limitation"]
        assert "pipes" in session["limitation"]

        offset = 0
        seen = ""
        deadline = time.monotonic() + 10
        while "REMOTE_READY" not in seen and time.monotonic() < deadline:
            chunk = await manager.read(session["id"], offset, 200)
            offset = chunk["next"]
            seen += chunk["data"]
        assert "REMOTE_READY" in seen
        assert (await manager.terminate(session["id"]))["orphaned"] == []
    finally:
        await manager.close_all()


async def test_local_session_metadata_is_unchanged(tmp_path):
    manager = TerminalPtyManager()
    session = await manager.create_session(
        cwd=str(tmp_path), argv=[sys.executable, "-u", "-c", "import time; time.sleep(5)"],
        force_pipe=True,
    )
    try:
        assert session["remote"] is False
        assert "host" not in session
        assert session["cwd"] == str(tmp_path.resolve())
    finally:
        await manager.close_all()


def test_ssh_invalid_workspace_is_a_clear_terminal_error():
    with pytest.raises(TerminalPtyError, match="Invalid SSH workspace"):
        resolve_ssh_target("ssh://user@build-host/srv/app")

    app = FastAPI()
    install_terminal_pty_lifecycle(app)
    app.include_router(terminal_pty_router)
    with TestClient(app) as client:
        response = client.post("/api/terminal-pty/sessions", json={
            "cwd": "ssh://user@build-host/srv/app", "shell": "powershell", "cols": 80, "rows": 24,
        })
        assert response.status_code == 400
        assert "Invalid SSH workspace" in response.json()["detail"]