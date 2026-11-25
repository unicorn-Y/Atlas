"""PACK-30 evidence: SSH path/symlink fencing, bounded output, cleanup and
non-idempotent replay refusal.

These tests use fake SFTP/exec surfaces and temporary directories only; no
real SSH server or network target is touched.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.ssh import SSHAuthority, SSHWorkspaceManager, _Connection
from atlas.ssh_lifecycle import (
    DEFAULT_MAX_PROCESS_STREAM_BYTES,
    MAX_OUTPUT_READ_BYTES,
    BoundedOutputBuffer,
    classify_remote_command,
    is_idempotent_remote_command,
)
from atlas.workspace_transfer import (
    WorkspaceAuthority,
    assert_same_authority,
    plan_transfer,
    resolve_target,
)

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeAttrs(SimpleNamespace):
    def __init__(self, permissions: int | None, size: int = 0) -> None:
        super().__init__(permissions=permissions, size=size)


class _FakeEntry(SimpleNamespace):
    def __init__(self, filename: str, permissions: int | None) -> None:
        super().__init__(filename=filename, attrs=_FakeAttrs(permissions))


class _FakeHandle:
    def __init__(self, content: bytes = b"") -> None:
        self.content = content
        self.position = 0
        self.written = bytearray()

    async def read(self, size: int = -1) -> bytes:
        if size < 0:
            data = self.content[self.position:]
            self.position = len(self.content)
            return data
        data = self.content[self.position:self.position + size]
        self.position += len(data)
        return data

    async def write(self, data: bytes) -> None:
        self.written.extend(data)

    async def __aenter__(self) -> _FakeHandle:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeSFTP:
    """A strict in-memory SFTP view; readdir on a link is an assertion failure."""

    def __init__(
        self,
        realpaths: dict[str, str],
        *,
        dirs: set[str] | None = None,
        files: dict[str, bytes] | None = None,
        symlinks: set[str] | None = None,
        entries: dict[str, list[_FakeEntry]] | None = None,
        unknown_permissions: set[str] | None = None,
    ) -> None:
        self.realpaths = realpaths
        self.dirs = dirs or set()
        self.files = files or {}
        self.symlinks = symlinks or set()
        self.entries = entries or {}
        self.unknown_permissions = unknown_permissions or set()
        self.calls: list[tuple[str, str]] = []
        self.removed: list[str] = []
        self.opened: list[tuple[str, str]] = []

    async def realpath(self, path: str, check: object = None) -> object:
        self.calls.append(("realpath", path))
        if path in self.realpaths:
            return SimpleNamespace(filename=self.realpaths[path])
        raise FileNotFoundError(path)

    async def lstat(self, path: str) -> _FakeAttrs:
        self.calls.append(("lstat", path))
        if path in self.unknown_permissions:
            return _FakeAttrs(None)
        if path in self.symlinks:
            return _FakeAttrs(stat.S_IFLNK | 0o777)
        if path in self.dirs:
            return _FakeAttrs(stat.S_IFDIR | 0o755)
        if path in self.files:
            return _FakeAttrs(stat.S_IFREG | 0o644, len(self.files[path]))
        raise FileNotFoundError(path)

    async def stat(self, path: str) -> _FakeAttrs:
        self.calls.append(("stat", path))
        if path in self.dirs:
            return _FakeAttrs(stat.S_IFDIR | 0o755)
        if path in self.files:
            return _FakeAttrs(stat.S_IFREG | 0o644, len(self.files[path]))
        raise FileNotFoundError(path)

    async def readdir(self, path: str) -> list[_FakeEntry]:
        if path in self.symlinks:
            raise AssertionError(f"readdir followed a symlink: {path}")
        self.calls.append(("readdir", path))
        if path in self.entries:
            return self.entries[path]
        raise FileNotFoundError(path)

    async def remove(self, path: str) -> None:
        self.calls.append(("remove", path))
        self.removed.append(path)

    async def rmdir(self, path: str) -> None:
        self.calls.append(("rmdir", path))

    async def makedirs(self, path: str, exist_ok: bool = False) -> None:
        self.calls.append(("makedirs", path))
        self.dirs.add(path)

    async def rename(self, source: str, destination: str) -> None:
        self.calls.append(("rename", f"{source}->{destination}"))

    def open(self, path: str, mode: str) -> _FakeHandle:
        self.opened.append((path, mode))
        if mode.startswith("w") or mode.startswith("a"):
            return _FakeHandle()
        if path not in self.files:
            raise FileNotFoundError(path)
        return _FakeHandle(self.files[path])


class _AsyncCM:
    def __init__(self, value: object) -> None:
        self.value = value

    async def __aenter__(self) -> object:
        return self.value

    async def __aexit__(self, *_exc: object) -> None:
        return None


class _FakeClient:
    def __init__(self, sftp: _FakeSFTP | None = None) -> None:
        self.sftp = sftp
        self.closed = False

    def start_sftp_client(self) -> _AsyncCM:
        return _AsyncCM(self.sftp)

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None


def _authority(alias: str = "example-host") -> SSHAuthority:
    return SSHAuthority(
        alias=alias, hostname="127.0.0.1", port=22, username="z6",
        identity_files=(), host_key_alias=alias, known_hosts=(),
        config_digest=f"pack30-{alias}",
    )


def _wired_manager(
    sftp: _FakeSFTP | None = None, *, alias: str = "example-host",
    client: object | None = None,
) -> tuple[SSHWorkspaceManager, _Connection, SSHAuthority]:
    authority = _authority(alias)
    fake_client = client if client is not None else _FakeClient(sftp)
    connection = _Connection(
        client=fake_client, last_used=time.monotonic(), authority_id=authority.id,
        authority=authority,
    )
    manager = SSHWorkspaceManager()

    async def connect(_host: str, *, expected_authority_id: str | None = None) -> _Connection:
        if expected_authority_id not in (None, authority.id):
            raise PermissionError("fixture authority mismatch")
        connection.last_used = time.monotonic()
        return connection

    async def resolve(_host: str) -> SSHAuthority:
        return authority

    manager._connect = connect
    manager.resolve_authority = resolve
    return manager, connection, authority


# ---------------------------------------------------------------------------
# Path traversal / symlink fencing
# ---------------------------------------------------------------------------


def test_parse_workspace_normalizes_root_spelling():
    assert SSHWorkspaceManager.parse_workspace("ssh://Example/srv/work/") == (
        "example", "/srv/work",
    )
    assert SSHWorkspaceManager.parse_workspace("ssh://example/srv/work/../other") == (
        "example", "/srv/other",
    )
    assert SSHWorkspaceManager.parse_workspace("ssh://example/D:\\Atlas\\core") == (
        "example", "/D:/Atlas/core",
    )


async def test_local_file_rejects_parent_and_absolute_escapes():
    root = "/workspace"
    sftp = _FakeSFTP({root: root}, dirs={root})
    manager, _connection, _authority_obj = _wired_manager(sftp)
    workspace = "ssh://example-host/workspace"

    for candidate in ("../outside.txt", "../../etc/passwd", "/etc/passwd", "link/../../escape"):
        with pytest.raises(ValueError, match="escapes workspace root"):
            await manager.call_tool(
                "local_file", {"action": "read", "path": candidate}, workspace,
            )
    assert sftp.opened == []


async def test_local_file_read_rejects_symlink_that_resolves_outside():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/link/secret.txt": "/etc/secret.txt",
    }, dirs={root}, files={"/etc/secret.txt": b"secret"})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.call_tool(
            "local_file", {"action": "read", "path": "link/secret.txt"},
            "ssh://example-host/workspace",
        )
    assert sftp.opened == []


async def test_local_file_write_rejects_symlinked_parent():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/link": "/etc",
    }, dirs={root}, symlinks={"/workspace/link"})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.call_tool(
            "local_file", {"action": "write", "path": "link/evil.txt", "content": "pwn"},
            "ssh://example-host/workspace",
        )
    assert sftp.opened == []


async def test_remove_tree_never_recurses_through_a_child_symlink():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/dir": "/workspace/dir",
    }, dirs={root, "/workspace/dir"},
        files={"/workspace/dir/keep.txt": b"keep"},
        symlinks={"/workspace/dir/escape"},
        entries={"/workspace/dir": [
            _FakeEntry("escape", stat.S_IFLNK | 0o777),
            _FakeEntry("keep.txt", stat.S_IFREG | 0o644),
        ]})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    result = await manager.call_tool(
        "local_file", {"action": "delete", "path": "dir"},
        "ssh://example-host/workspace",
    )
    assert result["data"]["deleted"] is True
    assert "/workspace/dir/escape" in sftp.removed
    assert "/workspace/dir/keep.txt" in sftp.removed
    # The fake raises AssertionError if readdir is ever called on the link.
    assert all(path != "/workspace/dir/escape" for kind, path in sftp.calls if kind == "readdir")


async def test_remove_tree_top_level_symlink_only_unlinks():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/link": "/outside",
    }, dirs={root}, symlinks={"/workspace/link"})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    await manager.call_tool(
        "local_file", {"action": "delete", "path": "link"},
        "ssh://example-host/workspace",
    )
    assert sftp.removed == ["/workspace/link"]
    assert all(kind != "readdir" for kind, _path in sftp.calls)


async def test_remove_tree_refuses_directory_alias_that_resolves_outside():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/dir": "/workspace/dir",
        "/workspace/dir/escape": "/outside",
    }, dirs={root, "/workspace/dir", "/workspace/dir/escape"},
        entries={"/workspace/dir": [_FakeEntry("escape", stat.S_IFDIR | 0o755)]})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.call_tool(
            "local_file", {"action": "delete", "path": "dir"},
            "ssh://example-host/workspace",
        )
    assert "/workspace/dir/escape" not in sftp.removed


async def test_remove_tree_refuses_the_workspace_root():
    root = "/workspace"
    sftp = _FakeSFTP({root: root}, dirs={root}, entries={root: []})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    for candidate in (".", root):
        with pytest.raises(PermissionError, match="workspace root"):
            await manager.call_tool(
                "local_file", {"action": "delete", "path": candidate},
                "ssh://example-host/workspace",
            )
    assert sftp.removed == []


async def test_remove_tree_fails_closed_when_entry_type_is_unknown():
    root = "/workspace"
    sftp = _FakeSFTP({root: root, "/workspace/dir": "/workspace/dir"},
                     dirs={root, "/workspace/dir"},
                     entries={"/workspace/dir": [_FakeEntry("opaque", None)]},
                     unknown_permissions={"/workspace/dir/opaque"})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="could not be determined"):
        await manager.call_tool(
            "local_file", {"action": "delete", "path": "dir"},
            "ssh://example-host/workspace",
        )
    assert "/workspace/dir/opaque" not in sftp.removed


async def test_remove_tree_refuses_symlinked_workspace_root_itself():
    lexical_root = "/workspace-link"
    sftp = _FakeSFTP({lexical_root: "/workspace-link"}, symlinks={lexical_root})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="workspace root"):
        await manager.call_tool(
            "local_file", {"action": "delete", "path": "."},
            "ssh://example-host/workspace-link",
        )
    assert sftp.removed == []


async def test_read_workspace_file_rejects_symlink_escape():
    root = "/workspace"
    sftp = _FakeSFTP({
        root: root,
        "/workspace/link.txt": "/etc/secret.txt",
    }, dirs={root}, files={"/etc/secret.txt": b"secret"})
    manager, _connection, authority = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="outside the active SSH workspace"):
        await manager.read_workspace_file("ssh://example-host/workspace", "link.txt")


# ---------------------------------------------------------------------------
# Output retention and paged reads
# ---------------------------------------------------------------------------


def test_bounded_output_buffer_truncates_the_front_and_reports_offsets():
    buffer = BoundedOutputBuffer(8)
    buffer.append(b"abcdefghij")

    assert buffer.total_bytes == 10
    assert len(buffer) == 8
    assert buffer.omitted_bytes == 2

    page = buffer.read(0, 100, running=False)
    assert page.text == "cdefghij"
    assert page.offset == 2
    assert page.next_offset == 10
    assert page.total_bytes == 10
    assert page.omitted_bytes == 2
    assert page.complete is True

    tail = buffer.read(8, 2, running=True)
    assert tail.text == "ij"
    assert tail.complete is False
    assert DEFAULT_MAX_PROCESS_STREAM_BYTES == 4 * 1024 * 1024


def test_bounded_output_buffer_caps_one_read_page():
    buffer = BoundedOutputBuffer()
    buffer.append(b"x" * (MAX_OUTPUT_READ_BYTES + 4096))
    page = buffer.read(0, 10_000_000, running=False)
    assert len(page.text.encode("utf-8")) == MAX_OUTPUT_READ_BYTES
    assert page.next_offset == MAX_OUTPUT_READ_BYTES
    assert page.total_bytes == MAX_OUTPUT_READ_BYTES + 4096
    assert page.complete is False


def test_manager_process_output_uses_bounded_buffer_and_reports_omitted_bytes():
    manager = SSHWorkspaceManager()
    record = SimpleNamespace(
        execution_id="exec-1", state="running",
        streams={"stdout": BoundedOutputBuffer(16), "stderr": BoundedOutputBuffer(16)},
    )
    for chunk in (b"AAAA", b"BBBB", b"CCCC", b"DDDD"):
        manager._append_process_output(record, "stdout", chunk)

    assert record.streams["stdout"].total_bytes == 16
    data = manager._read_process_output(record, "stdout", 0, 4)
    assert data["offset"] == 0
    assert data["text"] == "AAAA"
    assert data["next_offset"] == 4

    record.state = "completed"
    done = manager._read_process_output(record, "stdout", 0, 100)
    assert done["offset"] == 0
    assert done["text"] == "AAAABBBBCCCCDDDD"
    assert done["next_offset"] == 16
    assert done["complete"] is True
    assert done["omitted_bytes"] == 0


def test_manager_process_output_marks_front_drops_as_omitted():
    manager = SSHWorkspaceManager()
    record = SimpleNamespace(
        execution_id="exec-2", state="completed",
        streams={"stdout": BoundedOutputBuffer(4), "stderr": BoundedOutputBuffer(4)},
    )
    manager._append_process_output(record, "stdout", b"abcdefgh")
    data = manager._read_process_output(record, "stdout", 0, 100)
    assert data["text"] == "efgh"
    assert data["offset"] == 4
    assert data["total_bytes"] == 8
    assert data["omitted_bytes"] == 4
    assert data["complete"] is True


# ---------------------------------------------------------------------------
# Non-idempotent remote commands are never replayed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", [
    "pwd",
    "ls -la /workspace",
    "cd '/srv/my workspace' && git status --short --branch",
    "git diff --no-ext-diff --binary HEAD",
    "git branch --show-current",
    "grep -R -n -- needle /workspace",
    "find /workspace -type f -name '*.py'",
])
def test_retry_policy_accepts_read_only_commands(command: str) -> None:
    assert is_idempotent_remote_command(command), classify_remote_command(command)


@pytest.mark.parametrize("command", [
    "git push origin main",
    "git commit -m done",
    "git branch -D main",
    "git show --output=/tmp/leak HEAD",
    "git diff --ext-diff",
    "rm -rf /tmp/x",
    "echo pwn > /workspace/file",
    "echo pwn >> /workspace/file",
    "find . -delete",
    "find . -exec rm {} ;",
    "find . -fprint /tmp/names",
    "date -s 2026-01-01",
    "ls | xargs rm",
    "cd /workspace && rm -rf x",
    "python script.py",
    "powershell -NoProfile -NonInteractive -EncodedCommand AAAA",
    "sh -c 'touch x'",
])
def test_retry_policy_rejects_mutating_or_opaque_commands(command: str) -> None:
    policy = classify_remote_command(command)
    assert policy.idempotent is False, policy


class _TimeoutClient(_FakeClient):
    def __init__(self) -> None:
        super().__init__(None)
        self.runs: list[str] = []

    async def run(self, command: str, check: bool = False, timeout: float | None = None):
        self.runs.append(command)
        raise TimeoutError("transient transport failure")


async def test_run_result_retries_only_the_read_only_command():
    client = _TimeoutClient()
    manager, connection, _authority_obj = _wired_manager(client=client)
    manager._pool[connection.authority_id] = connection

    with pytest.raises(TimeoutError):
        await manager.run_result("example-host", "git push origin main")
    assert client.runs == ["git push origin main"]

    client.runs.clear()
    with pytest.raises(TimeoutError):
        await manager.run_result("example-host", "pwd")
    assert client.runs == ["pwd", "pwd"]

    client.runs.clear()
    with pytest.raises(TimeoutError):
        await manager.run_result("example-host", "echo pwn > /workspace/out")
    assert client.runs == ["echo pwn > /workspace/out"]


# ---------------------------------------------------------------------------
# Disconnect/cancel cleanup idempotence
# ---------------------------------------------------------------------------


class _EmptyReader:
    async def read(self, _size: int = -1) -> bytes:
        return b""


class _FakeStdin:
    def __init__(self) -> None:
        self.closed = False

    def write(self, _data: bytes) -> None:
        return None

    async def drain(self) -> None:
        return None

    def write_eof(self) -> None:
        self.closed = True


class _TerminableProcess:
    def __init__(self) -> None:
        self.exit_status = None
        self.exit_signal = None
        self.stdout = _EmptyReader()
        self.stderr = _EmptyReader()
        self.stdin = _FakeStdin()
        self.exited = asyncio.Event()
        self.terminate_calls = 0

    def terminate(self) -> None:
        self.terminate_calls += 1
        self.exit_status = 143
        self.exited.set()

    def kill(self) -> None:
        self.exit_status = 137
        self.exited.set()

    async def wait_closed(self) -> None:
        await self.exited.wait()
        if self.exit_status is None:
            self.exit_status = 0


class _ProcessClient(_FakeClient):
    def __init__(self) -> None:
        super().__init__(None)
        self.process = _TerminableProcess()
        self.create_calls = 0

    async def create_process(self, _command: str, **_kwargs: object):
        self.create_calls += 1
        return self.process


async def test_cancel_and_close_are_idempotent_and_release_the_lease():
    client = _ProcessClient()
    manager, connection, _authority_obj = _wired_manager(client=client)

    async def command(_host: str, _cwd: str, _arguments: dict, *, expected_authority_id=None):
        return "python -c pass"

    manager._process_command = command
    workspace = "ssh://example-host/workspace"
    started = await manager.call_process(
        {"action": "start", "executable": "python", "args": ["-c", "pass"]},
        workspace, run_id="run-a",
    )
    execution_id = started["data"]["execution_id"]
    assert connection.active_leases == 1

    first = await manager.call_process(
        {"action": "cancel", "execution_id": execution_id}, workspace, run_id="run-a",
    )
    second = await manager.call_process(
        {"action": "cancel", "execution_id": execution_id}, workspace, run_id="run-a",
    )
    assert first["data"]["state"] == "cancelled"
    assert second["data"]["state"] == "cancelled"
    assert client.process.terminate_calls == 1
    assert connection.active_leases == 0

    await manager.close()
    await manager.close()
    assert connection.active_leases == 0


async def test_start_requires_a_run_or_conversation_owner():
    client = _ProcessClient()
    manager, connection, _authority_obj = _wired_manager(client=client)

    async def command(_host: str, _cwd: str, _arguments: dict, *, expected_authority_id=None):
        return "python -c pass"

    manager._process_command = command
    workspace = "ssh://example-host/workspace"
    with pytest.raises(PermissionError, match="run or conversation"):
        await manager.call_process(
            {"action": "start", "executable": "python", "args": ["-c", "pass"]}, workspace,
        )

    started = await manager.call_process(
        {"action": "start", "executable": "python", "args": ["-c", "pass"]},
        workspace, conversation_id="conversation-a",
    )
    execution_id = started["data"]["execution_id"]
    denied = await manager.call_process(
        {"action": "status", "execution_id": execution_id},
        workspace, conversation_id="conversation-b",
    )
    assert denied["is_error"] is True
    allowed = await manager.call_process(
        {"action": "status", "execution_id": execution_id},
        workspace, conversation_id="conversation-a",
    )
    assert allowed["data"]["state"] == "running"
    await manager.close()


class _DroppedStartClient(_FakeClient):
    def __init__(self) -> None:
        super().__init__(None)
        self.create_calls = 0

    async def create_process(self, _command: str, **_kwargs: object):
        self.create_calls += 1
        raise ConnectionResetError("transport dropped after the request")


async def test_disconnected_start_is_unknown_and_never_replayed():
    client = _DroppedStartClient()
    manager, connection, authority = _wired_manager(client=client)

    async def command(_host: str, _cwd: str, _arguments: dict, *, expected_authority_id=None):
        return "python -c side_effect()"

    manager._process_command = command
    workspace = "ssh://example-host/workspace"
    result = await manager.call_process(
        {"action": "start", "executable": "python", "args": ["-c", "side_effect()"]},
        workspace, run_id="run-a",
    )
    assert client.create_calls == 1
    record = manager._processes[result["data"]["execution_id"]]
    assert record.state == "unknown"
    assert record.lease_released is True
    assert connection.active_leases == 0
    await manager.close()


# ---------------------------------------------------------------------------
# Transfer target normalization and conflict policy
# ---------------------------------------------------------------------------


def test_ssh_transfer_normalizes_windows_spellings_and_relative_paths():
    authority = WorkspaceAuthority.ssh("/D:/Atlas", authority_id="auth-d")
    expected = "auth-d"

    relative = resolve_target(
        authority, "src\\..\\main.py", expected_authority_id=expected,
    )
    assert relative.path == "/D:/Atlas/main.py"

    drive = resolve_target(
        authority, "D:\\Atlas\\core\\x.py", expected_authority_id=expected,
    )
    assert drive.path == "/D:/Atlas/core/x.py"

    inside_absolute = resolve_target(
        authority, "/D:/Atlas/core/y.py", expected_authority_id=expected,
    )
    assert inside_absolute.path == "/D:/Atlas/core/y.py"


def test_ssh_transfer_rejects_tilde_drive_and_parent_escapes():
    authority = WorkspaceAuthority.ssh("/srv/work", authority_id="auth-s")

    with pytest.raises(ValueError, match="cannot use '~'"):
        resolve_target(authority, "~/secrets.env", expected_authority_id="auth-s")
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(authority, "C:\\Windows\\system.ini", expected_authority_id="auth-s")
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(authority, "../../etc/passwd", expected_authority_id="auth-s")
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(authority, "/etc/passwd", expected_authority_id="auth-s")


def test_local_transfer_expands_tilde_inside_the_workspace(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    authority = WorkspaceAuthority.local(workspace)

    target = resolve_target(
        authority, "~/workspace/file.txt", expected_authority_id=authority.authority_id,
    )
    assert target.path == str(workspace / "file.txt")

    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("USERPROFILE", str(outside))
    monkeypatch.setenv("HOME", str(outside))
    with pytest.raises(PermissionError, match="outside"):
        resolve_target(
            authority, "~/escape.txt", expected_authority_id=authority.authority_id,
        )


def _make_directory_alias(link: Path, target: Path) -> bool:
    """Create a directory symlink or Windows junction without admin rights."""
    try:
        link.symlink_to(target, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name != "nt":
        return False
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, timeout=20,
    )
    return result.returncode == 0 and link.exists()


def test_local_transfer_rejects_directory_alias_escape(tmp_path: Path):
    root = tmp_path / "workspace"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = root / "escape"
    if not _make_directory_alias(link, outside):
        pytest.skip("this Windows account cannot create symlinks or junctions")
    authority = WorkspaceAuthority.local(root)

    with pytest.raises(PermissionError, match="outside"):
        resolve_target(
            authority, "escape/secret.txt", expected_authority_id=authority.authority_id,
        )


def test_transfer_conflict_policy_fails_closed_by_default(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    authority = WorkspaceAuthority.local(root)
    source = resolve_target(authority, "in.txt", expected_authority_id=authority.authority_id)
    destination = resolve_target(
        authority, "out.txt", expected_authority_id=authority.authority_id,
    )

    with pytest.raises(FileExistsError, match="already exists"):
        plan_transfer(source, destination, destination_exists=True)
    overwrite = plan_transfer(
        source, destination, conflict="overwrite", destination_exists=True,
    )
    assert overwrite.overwrite is True and overwrite.skip is False
    skip = plan_transfer(source, destination, conflict="skip", destination_exists=True)
    assert skip.skip is True and skip.overwrite is False
    fresh = plan_transfer(source, destination)
    assert fresh.overwrite is False and fresh.skip is False

    with pytest.raises(PermissionError, match="same path"):
        plan_transfer(source, source)


def test_transfer_pair_across_transports_is_rejected(tmp_path: Path):
    root = tmp_path / "workspace"
    root.mkdir()
    local = WorkspaceAuthority.local(root)
    remote = WorkspaceAuthority.ssh("/srv/work", authority_id=local.authority_id)
    local_target = resolve_target(local, "a", expected_authority_id=local.authority_id)
    remote_target = resolve_target(remote, "b", expected_authority_id=local.authority_id)
    with pytest.raises(PermissionError, match="different authorities"):
        assert_same_authority(local_target, remote_target)


# ---------------------------------------------------------------------------
# Bounded remote file reads
# ---------------------------------------------------------------------------


async def test_read_workspace_file_pages_lines_without_loading_the_whole_file():
    root = "/workspace"
    line = b"0123456789abcdef\n"
    content = line * (MAX_OUTPUT_READ_BYTES // len(line) + 500)
    assert len(content) > MAX_OUTPUT_READ_BYTES
    sftp = _FakeSFTP({root: root, "/workspace/big.txt": "/workspace/big.txt"},
                     dirs={root}, files={"/workspace/big.txt": content})
    manager, _connection, authority = _wired_manager(sftp)

    page = await manager.read_workspace_file(
        "ssh://example-host/workspace", "big.txt", offset=2, limit=3,
        observation_owner_id="conversation-a",
    )
    assert page == line.decode() * 3
    assert sftp.opened == [("/workspace/big.txt", "rb")]

    whole = await manager.read_workspace_file(
        "ssh://example-host/workspace", "big.txt", observation_owner_id="conversation-b",
    )
    assert len(whole.encode("utf-8")) <= MAX_OUTPUT_READ_BYTES
    observation = manager._remote_file_observations[("conversation-b", authority.id,
                                                      "/workspace/big.txt")]
    assert observation == hashlib.sha256(content).hexdigest()


async def test_read_workspace_file_rejects_absolute_escape_and_directory_target():
    root = "/workspace"
    sftp = _FakeSFTP({root: root}, dirs={root})
    manager, _connection, _authority_obj = _wired_manager(sftp)

    with pytest.raises(PermissionError, match="outside"):
        await manager.read_workspace_file("ssh://example-host/workspace", "/etc/passwd")

    sftp.realpaths["/workspace/dir"] = "/workspace/dir"
    sftp.dirs.add("/workspace/dir")
    with pytest.raises(ValueError, match="regular file"):
        await manager.read_workspace_file("ssh://example-host/workspace", "dir")
