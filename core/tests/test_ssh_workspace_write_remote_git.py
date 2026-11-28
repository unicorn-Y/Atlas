"""SSH workspace write, remote Git routes, and remote watcher.

These tests never open a network connection: a fake SFTP session and a fake
git transport record the exact commands the backend would send.  The command
strings are re-parsed with ``shlex.split`` so a value that escaped its quoting
would show up as an extra argv element.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import shlex
import stat as stat_module
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from atlas import ssh_git
from atlas.api import workspace_router
from atlas.api.app_services import AppServices
from atlas.api.workspace_router import (
    GitPathsRequest,
    commit_git_changes,
    get_git_status,
    get_git_history,
    get_git_workspace,
    get_workspace_git_diff,
    git_branches,
    save_workspace_file,
    stage_git_paths,
    unstage_git_paths,
    update_git_branch,
    push_git_branch,
    WorkspaceFileSave,
)
from atlas.ssh import (
    RemoteWorkspaceFileConflict,
    RemoteWorkspaceFileError,
    RemoteWorkspaceFileTooLarge,
    SSHWorkspaceManager,
)

pytestmark = [pytest.mark.unit]

ROOT = "ssh://build-host/srv/app"


# -- fake SFTP for the file-write path --------------------------------------


def _attrs(data: bytes) -> SimpleNamespace:
    return SimpleNamespace(
        permissions=stat_module.S_IFREG | 0o644, size=len(data),
        mtime=1_700_000_000, mtime_ns=1_700_000_000_000_000_000,
    )


class _FakeHandle:
    def __init__(self, fs: "_FakeSftp", path: str, mode: str) -> None:
        self.fs, self.path, self.mode, self.buffer = fs, path, mode, b""

    async def __aenter__(self) -> "_FakeHandle":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if "w" in self.mode:
            self.fs.files[self.path] = bytes(self.buffer)

    async def read(self) -> bytes:
        return self.fs.files[self.path]

    async def write(self, data: bytes) -> None:
        self.buffer += bytes(data)


class _FakeSftp:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.removed: list[str] = []

    async def lstat(self, path: str) -> SimpleNamespace:
        if path not in self.files:
            raise FileNotFoundError(path)
        return _attrs(self.files[path])

    async def stat(self, path: str) -> SimpleNamespace:
        return await self.lstat(path)

    async def realpath(self, path: str, check: object = None) -> str:
        return path

    def open(self, path: str, mode: str) -> _FakeHandle:
        return _FakeHandle(self, path, mode)

    async def chmod(self, path: str, mode: int) -> None:
        return None

    async def remove(self, path: str) -> None:
        self.removed.append(path)
        self.files.pop(path, None)


class _SftpContext:
    def __init__(self, fs: _FakeSftp) -> None:
        self.fs = fs

    async def __aenter__(self) -> _FakeSftp:
        return self.fs

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeClient:
    def __init__(self, fs: _FakeSftp) -> None:
        self.fs = fs
        self.commands: list[str] = []

    def start_sftp_client(self) -> _SftpContext:
        return _SftpContext(self.fs)

    async def run(self, command: str, check: bool = False, timeout: float | None = None):
        self.commands.append(command)
        args = shlex.split(command)
        assert args[:3] == ["mv", "-f", "--"], command
        source, target = args[3], args[4]
        if source not in self.fs.files:
            return SimpleNamespace(exit_status=1, stdout="", stderr="missing temp")
        self.fs.files[target] = self.fs.files.pop(source)
        return SimpleNamespace(exit_status=0, stdout="", stderr="")


def _write_manager(monkeypatch, files: dict[str, bytes]) -> tuple[SSHWorkspaceManager, _FakeClient]:
    manager = SSHWorkspaceManager()
    fs = _FakeSftp(files)
    client = _FakeClient(fs)
    connection = SimpleNamespace(
        client=client, authority_id="aid", active_leases=0, last_used=0.0,
    )
    calls = {"connect": 0}

    async def _authority(alias: str) -> SimpleNamespace:
        return SimpleNamespace(id="aid")

    async def _connect(host: str, *, expected_authority_id: str | None = None):
        calls["connect"] += 1
        return connection

    async def _remote_os(host: str, *, expected_authority_id: str | None = None) -> str:
        return "linux"

    monkeypatch.setattr(manager, "resolve_authority", _authority)
    monkeypatch.setattr(manager, "_connect", _connect)
    monkeypatch.setattr(manager, "remote_os", _remote_os)
    monkeypatch.setattr(manager, "_connect_calls", calls, raising=False)
    return manager, client


async def test_ssh_write_rejects_traversal_and_size_before_connect(monkeypatch):
    manager, _client = _write_manager(monkeypatch, {})
    digest = hashlib.sha256(b"old").hexdigest()
    with pytest.raises(RemoteWorkspaceFileError):
        await manager.write_workspace_file(
            ROOT, "../outside.txt", b"x", expected_sha256=digest,
        )
    assert manager._connect_calls["connect"] == 0

    with pytest.raises(RemoteWorkspaceFileTooLarge):
        await manager.write_workspace_file(
            ROOT, "a.txt", b"x" * (512 * 1024 + 1), expected_sha256=digest,
        )
    assert manager._connect_calls["connect"] == 0


async def test_ssh_write_uses_same_directory_temp_then_atomic_mv(monkeypatch):
    current = b"old\n"
    manager, client = _write_manager(monkeypatch, {"/srv/app/a.txt": current})
    result = await manager.write_workspace_file(
        ROOT, "a.txt", b"new\n", expected_sha256=hashlib.sha256(current).hexdigest(),
    )
    assert result == {"path": "a.txt", "sha256": hashlib.sha256(b"new\n").hexdigest()}
    assert client.fs.files["/srv/app/a.txt"] == b"new\n"
    assert len(client.commands) == 1
    command = client.commands[0]
    assert re.fullmatch(
        r"mv -f -- \S*/\.atlas-write-[0-9a-f]{32}\.tmp /srv/app/a\.txt", command,
    )


async def test_ssh_write_conflict_does_not_rename(monkeypatch):
    current = b"old\n"
    manager, client = _write_manager(monkeypatch, {"/srv/app/a.txt": current})
    with pytest.raises(RemoteWorkspaceFileConflict):
        await manager.write_workspace_file(
            ROOT, "a.txt", b"new\n", expected_sha256=hashlib.sha256(b"other").hexdigest(),
        )
    assert client.commands == []
    assert client.fs.files["/srv/app/a.txt"] == current


def test_atomic_replace_command_quotes_posix_and_powershell():
    temp, target = "/srv/a it's; $(id).tmp", "/srv/a b; $(id).txt"
    command = SSHWorkspaceManager.atomic_replace_command(temp, target)
    assert shlex.split(command) == ["mv", "-f", "--", temp, target]

    windows = SSHWorkspaceManager.atomic_replace_command(
        "/D:/srv/it's.tmp", "/D:/srv/it's.txt", remote_os="windows",
    )
    assert windows.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    script = base64.b64decode(windows.rsplit(" ", 1)[1]).decode("utf-16le")
    assert "Move-Item -LiteralPath 'D:/srv/it''s.tmp'" in script
    assert "-Destination 'D:/srv/it''s.txt' -Force -ErrorAction Stop" in script


async def test_save_route_ssh_success_and_size_limit(monkeypatch):
    captured: dict[str, object] = {}

    async def _write(workspace, path, data, *, expected_sha256):
        captured.update(workspace=workspace, path=path, data=data, sha=expected_sha256)
        return {"path": path, "sha256": hashlib.sha256(data).hexdigest()}

    monkeypatch.setattr(
        workspace_router, "ssh_workspaces", SimpleNamespace(write_workspace_file=_write),
    )
    services = AppServices()
    result = await save_workspace_file(
        services, ROOT, "src/a.txt",
        WorkspaceFileSave(content="hi\n", expected_sha256="0" * 64),
    )
    assert result["path"] == "src/a.txt"
    assert captured["data"] == b"hi\n"
    assert captured["workspace"] == ROOT

    with pytest.raises(HTTPException) as error:
        await save_workspace_file(
            services, ROOT, "../escape.txt",
            WorkspaceFileSave(content="hi", expected_sha256="0" * 64),
        )
    assert error.value.status_code == 400
    with pytest.raises(HTTPException) as error:
        await save_workspace_file(
            services, ROOT, "a.txt",
            WorkspaceFileSave(content="x" * (512 * 1024 + 1), expected_sha256="0" * 64),
        )
    assert error.value.status_code == 413


# -- fake remote git --------------------------------------------------------


class _FakeGitTransport:
    parse_workspace = staticmethod(SSHWorkspaceManager.parse_workspace)

    def __init__(self) -> None:
        self.remote_os_name = "linux"
        self.staged: set[str] = set()
        self.unstaged: set[str] = {"a.txt", "odd name; $(touch pwned).txt"}
        self.untracked: set[str] = {"new.txt"}
        self.files = {"new.txt": b"hello\n"}
        self.commands: list[list[str]] = []
        self.timeouts: list[float | None] = []
        self.commit_message = ""
        self.fail_command: str | None = None
        self.fail_exit = 1
        self.fail_stderr = "fatal: synthetic failure"
        self.transport_error = False
        self.current_branch = "main"

    async def remote_os(self, host: str) -> str:
        return self.remote_os_name

    def _status_z(self) -> str:
        fields = [*(f"M  {p}" for p in sorted(self.staged)),
                  *(f" M {p}" for p in sorted(self.unstaged)),
                  *(f"?? {p}" for p in sorted(self.untracked))]
        return "\0".join(fields) + ("\0" if fields else "")

    def _status_lines(self) -> str:
        return self._status_z().replace("\0", "\n")

    async def run_result(self, host: str, command: str, *, timeout: float | None = None):
        if self.transport_error:
            raise OSError("connection lost")
        args = shlex.split(command)
        assert args[0] == "git" and args[1] == "-C" and args[2] == "/srv/app", command
        self.commands.append(args)
        self.timeouts.append(timeout)
        sub = args[3:]
        if sub[:2] == ["-c", "core.quotepath=off"]:
            sub = sub[2:]
        name = sub[0]
        if self.fail_command == name:
            return {"exit_code": self.fail_exit, "stdout": "", "stderr": self.fail_stderr}
        if name == "rev-parse" and sub[1] == "--show-toplevel":
            return {"exit_code": 0, "stdout": "/srv/app\n", "stderr": ""}
        if name == "rev-parse" and sub[1] == "--verify":
            return {"exit_code": 0, "stdout": "abc\n", "stderr": ""}
        if name == "rev-parse" and sub[1] == "--short":
            return {"exit_code": 0, "stdout": "abc1234\n", "stderr": ""}
        if name == "branch" and sub[1] == "--show-current":
            return {"exit_code": 0, "stdout": self.current_branch + "\n", "stderr": ""}
        if name == "branch" and sub[1] == "--list":
            return {"exit_code": 0, "stdout": "\n".join(dict.fromkeys([self.current_branch, "main", "dev"])) + "\n", "stderr": ""}
        if name == "status" and "-z" in sub:
            return {"exit_code": 0, "stdout": self._status_z(), "stderr": ""}
        if name == "status":
            return {"exit_code": 0, "stdout": self._status_lines(), "stderr": ""}
        if name == "diff":
            return {"exit_code": 0, "stdout": "diff --git a/a.txt b/a.txt\n+new\n", "stderr": ""}
        if name == "add":
            for path in sub[sub.index("--") + 1:]:
                self.unstaged.discard(path)
                self.untracked.discard(path)
                self.staged.add(path)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if name == "restore":
            for path in sub[sub.index("--") + 1:]:
                self.staged.discard(path)
                self.unstaged.add(path)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if name == "rm":
            for path in sub[sub.index("--") + 1:]:
                self.staged.discard(path)
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if name == "log":
            if "--graph" in sub:
                return {"exit_code": 0, "stdout": "* abc1234 (HEAD -> main) First commit\n", "stderr": ""}
            return {"exit_code": 0, "stdout": "abc1234\x1f\x1fFirst commit\x1fAda\x1f2026-01-01\n", "stderr": ""}
        if name == "check-ref-format":
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if name == "switch":
            target = sub[-1]
            self.current_branch = target
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        if name == "push":
            self.pushed = sub
            return {"exit_code": 0, "stdout": "pushed\n", "stderr": ""}
        if name == "commit":
            self.commit_message = sub[sub.index("-m") + 1]
            self.staged.clear()
            self.unstaged.clear()
            self.untracked.clear()
            return {"exit_code": 0, "stdout": "", "stderr": ""}
        raise AssertionError(f"unexpected git argv: {sub}")

    async def read_bytes(self, host, path, *, expected_authority_id=None, max_bytes=None):
        relative = path.split("/srv/app/", 1)[-1]
        data = self.files.get(relative, b"")
        if max_bytes is not None and len(data) > max_bytes:
            raise RemoteWorkspaceFileTooLarge("too large")
        return data


def _use_transport(monkeypatch, transport: _FakeGitTransport) -> None:
    monkeypatch.setattr(workspace_router, "ssh_workspaces", transport)


async def test_remote_git_status_workspace_and_branch_routes(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)

    status = await get_git_status(AppServices(), ROOT)
    assert status["root"] == ROOT
    assert status["current"] == "main"
    assert {row["path"] for row in status["unstaged"]} == {
        "a.txt", "odd name; $(touch pwned).txt", "new.txt",
    }
    assert {row["path"] for row in status["untracked"]} == {"new.txt"}
    assert 30.0 in transport.timeouts

    workspace = await get_git_workspace(AppServices(), ROOT)
    assert workspace["current"] == "main"
    assert workspace["branches"] == ["main", "dev"]
    assert {row["path"] for row in workspace["status"]} >= {"a.txt", "new.txt"}

    branches = await git_branches(AppServices(), ROOT)
    assert branches == {"current": "main", "branches": ["main", "dev"]}
    for args in transport.commands:
        assert args[:3] == ["git", "-C", "/srv/app"]


async def test_remote_git_stage_and_unstage_quote_paths(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)
    odd = "odd name; $(touch pwned).txt"

    staged = await stage_git_paths(
        AppServices(), GitPathsRequest(root=ROOT, paths=["a.txt", odd]),
    )
    assert staged["action"] == "stage"
    assert staged["paths"] == ["a.txt", odd]
    assert {"a.txt", odd} <= transport.staged
    add_argv = next(args for args in transport.commands if "add" in args)
    assert add_argv[add_argv.index("--") + 1:] == ["a.txt", odd]

    unstaged = await unstage_git_paths(
        AppServices(), GitPathsRequest(root=ROOT, paths=[odd]),
    )
    assert unstaged["action"] == "unstage"
    assert odd not in transport.staged
    restore_argv = next(args for args in transport.commands if "restore" in args)
    assert restore_argv[restore_argv.index("--") + 1:] == [odd]


async def test_remote_git_stage_rejects_escaping_paths_and_unknown_selection(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)
    for bad, status in (
        (["../outside.txt"], 400),
        (["/etc/passwd"], 422),
        (["C:\\Windows\\win.ini"], 422),
        (["-n"], 422),
    ):
        with pytest.raises(HTTPException) as error:
            await stage_git_paths(AppServices(), GitPathsRequest(root=ROOT, paths=bad))
        assert error.value.status_code == status
    with pytest.raises(HTTPException) as error:
        await stage_git_paths(
            AppServices(), GitPathsRequest(root=ROOT, paths=["a.txt", "missing.txt"]),
        )
    assert error.value.status_code == 409
    assert not any("add" in args for args in transport.commands)


async def test_remote_git_commit_keeps_injected_message_as_one_argument(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)
    message = "fix: it's $(touch /tmp/pwned)\nsecond line"
    result = await commit_git_changes(
        AppServices(), {"root": ROOT, "message": message, "paths": ["a.txt"]},
    )
    assert result["commit"] == "abc1234"
    assert transport.commit_message == message.strip()
    commit_argv = next(args for args in transport.commands if "commit" in args)
    assert commit_argv[commit_argv.index("-m") + 1] == message.strip()
    assert transport.timeouts[transport.commands.index(commit_argv)] == 120.0


async def test_remote_git_failures_map_to_http_statuses(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)

    transport.fail_command = "rev-parse"
    transport.fail_exit = 128
    transport.fail_stderr = "fatal: not a git repository"
    with pytest.raises(HTTPException) as error:
        await get_git_status(AppServices(), ROOT)
    assert error.value.status_code == 400

    transport.fail_command = "status"
    transport.fail_exit = 1
    with pytest.raises(HTTPException) as error:
        await stage_git_paths(AppServices(), GitPathsRequest(root=ROOT, paths=["a.txt"]))
    assert error.value.status_code == 409

    transport.fail_command = "rev-parse"
    transport.fail_exit = 127
    with pytest.raises(HTTPException) as error:
        await get_git_status(AppServices(), ROOT)
    assert error.value.status_code == 503

    transport.transport_error = True
    with pytest.raises(HTTPException) as error:
        await get_git_status(AppServices(), ROOT)
    assert error.value.status_code == 502


async def test_remote_workspace_git_diff_includes_untracked(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)
    result = await get_workspace_git_diff(ROOT)
    assert result["workspace"] == ROOT
    assert result["source"] == "git-worktree"
    assert "+new" in result["tracked_diff"]
    rows = {row["path"]: row for row in result["untracked"]}
    assert "hello" in rows["new.txt"]["diff"]
    assert result["untracked_truncated"] is False


def test_git_command_quoting_posix_and_windows():
    args = ["add", "--", "odd name; $(touch pwned).txt", "a'b.txt"]
    command = ssh_git.build_git_command("/srv/app", args)
    assert shlex.split(command) == ["git", "-C", "/srv/app", *args]

    windows = ssh_git.build_git_command("/D:/srv/app", args, remote_os="windows")
    assert windows.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    script = base64.b64decode(windows.rsplit(" ", 1)[1]).decode("utf-16le")
    assert "& git '-C' 'D:/srv/app'" in script
    assert "'a''b.txt'" in script
    assert "''" in script


# -- remote watcher ---------------------------------------------------------


async def _next_batch(queue, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return await asyncio.wait_for(
                queue.get(), timeout=max(0.05, deadline - time.monotonic()),
            )
        except TimeoutError:
            continue
    raise AssertionError("remote watch produced no events")


def _fake_watch_transport(snapshots: list[dict[str, tuple[int, int, int]]]):
    calls: list[dict[str, object]] = []

    async def snapshot_tree(workspace, **kwargs):
        calls.append({"workspace": workspace, **kwargs})
        index = min(len(calls) - 1, len(snapshots) - 1)
        return dict(snapshots[index]), False

    return SimpleNamespace(
        parse_workspace=staticmethod(SSHWorkspaceManager.parse_workspace),
        snapshot_tree=snapshot_tree,
        calls=calls,
    )


async def test_remote_watch_polls_events_and_cleans_up(monkeypatch):
    transport = _fake_watch_transport([
        {},
        {"a.txt": (1_000_000_000, 1, 0)},
        {"a.txt": (2_000_000_000, 2, 0)},
    ])
    monkeypatch.setattr(workspace_router, "ssh_workspaces", transport)
    monkeypatch.setattr(workspace_router, "_REMOTE_WATCH_MIN_INTERVAL_S", 0.05)
    workspace_router._remote_watch_sessions.clear()

    session, queue = await workspace_router._acquire_remote_watch_session(
        ROOT, interval_s=0.01, debounce_s=0.0,
    )
    poller = session.task
    try:
        assert session.interval_s == 0.05
        batch = await _next_batch(queue)
        assert {"type": "create", "path": "a.txt"} in batch
        changed = await _next_batch(queue)
        assert {"type": "modify", "path": "a.txt"} in changed
        first = transport.calls[0]
        assert first["max_files"] == workspace_router._REMOTE_WATCH_MAX_FILES
        assert first["max_dirs"] == workspace_router._REMOTE_WATCH_MAX_DIRS
        assert first["max_depth"] == workspace_router._REMOTE_WATCH_MAX_DEPTH
        assert ".git" in first["ignores"]
        assert first["timeout"] == workspace_router._REMOTE_WATCH_SCAN_TIMEOUT_S
    finally:
        await workspace_router._release_remote_watch_session(session, queue)

    assert workspace_router._remote_watch_sessions == {}
    assert poller is not None and poller.done()
    assert session.subscribers == set()
    assert len(transport.calls) >= 2


async def test_remote_watch_interval_is_at_least_two_seconds():
    session = workspace_router._RemoteWorkspaceWatchSession(
        ROOT, interval_s=0.1, debounce_s=0.0, ignores=set(),
    )
    assert session.interval_s == 2.0


def test_remote_watch_sse_route_ready_and_cleanup(monkeypatch):
    transport = _fake_watch_transport([{}])
    monkeypatch.setattr(workspace_router, "ssh_workspaces", transport)
    monkeypatch.setattr(workspace_router, "_REMOTE_WATCH_MIN_INTERVAL_S", 0.05)
    workspace_router._remote_watch_sessions.clear()
    app = FastAPI()
    app.include_router(workspace_router.router)
    with TestClient(app) as client:
        with client.stream("GET", "/api/workspace/watch", params={
            "root": ROOT, "interval_ms": "100", "debounce_ms": "0",
        }) as response:
            assert response.status_code == 200
            lines = response.iter_lines()
            assert next(lines) == "event: ready"
            payload = next(lines)
            ready = json.loads(payload.split("data: ", 1)[1])
            assert ready["transport"] == "ssh"
            assert ready["root"] == ROOT
    deadline = time.monotonic() + 5.0
    while workspace_router._remote_watch_sessions and time.monotonic() < deadline:
        time.sleep(0.05)
    assert workspace_router._remote_watch_sessions == {}

async def test_remote_git_history_and_branch_switch(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)

    history = await get_git_history(AppServices(), ROOT, limit=10, skip=0, source="all")
    assert history["commits"][0]["subject"] == "First commit"
    assert history["commits"][0]["author"] == "Ada"
    assert history["nodes"] and history["nodes"][0]["hash"] == "abc1234"
    assert history["source"] == "all" and history["limit"] == 10
    assert any("--all" in args for args in transport.commands if "log" in args)

    switched = await update_git_branch(
        AppServices(), {"root": ROOT, "name": "dev", "create": False},
    )
    assert switched["current"] == "dev"
    assert "dev" in switched["branches"]
    assert any(args[3:5] == ["switch", "dev"] for args in transport.commands)

    created = await update_git_branch(
        AppServices(), {"root": ROOT, "name": "feature/x", "create": True},
    )
    assert created["current"] == "feature/x"
    assert any(args[3:5] == ["switch", "-c"] and args[5] == "feature/x"
               for args in transport.commands)


async def test_remote_git_push_uses_current_branch_without_force(monkeypatch):
    transport = _FakeGitTransport()
    _use_transport(monkeypatch, transport)

    pushed = await push_git_branch(AppServices(), {"root": ROOT})

    assert pushed["pushed"] == "main"
    assert any(args[3:] == ["push", "-u", "origin", "HEAD"] for args in transport.commands)
    for args in transport.commands:
        assert "-f" not in args and "--force" not in args
