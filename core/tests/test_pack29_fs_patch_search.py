"""PACK-29 acceptance: unified fs observation/patch/search policy and async routes.

Covers the three hard problems from the batch taskbook:

1. session-scoped observation tokens (nanosecond mtime + content hash) that
   refuse a stale overwrite, and strict physical workspace containment that
   refuses symlink/junction escapes;
2. one patch/str-replace/search implementation: multi-block Codex patches with
   dry-run, all-or-nothing multi-file commit and rollback, unique-match literal
   replacement, bounded ignore-aware search;
3. ``workspace_router`` async routes never execute a blocking subprocess on the
   event loop (proved statically and with a real ASGI concurrent-request test).

All cases are ``@pytest.mark.unit``; the ASGI smoke uses the real
``atlas.server.app`` without its lifespan, exactly like other router suites.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import os
import subprocess
import time
import types
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from atlas import atomic_io
from atlas.fs import observation_policy as fs_observation
from atlas.fs import patch_engine as fs_patch
from atlas.fs import search as fs_search
from atlas.fs import str_replace as fs_replace
from atlas.fs import workspace_path as fs_workspace
from atlas.tools.local_execution import LocalExecutionRuntime

pytestmark = pytest.mark.unit

CORE_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
async def runtime():
    instance = LocalExecutionRuntime()
    try:
        yield instance
    finally:
        await instance.shutdown()


def _workspace_args(workspace: Path) -> dict[str, object]:
    """Workspace-write with no ambient temp grant (mirrors other tool tests)."""
    return {
        "_atlas_workspace": str(workspace),
        "_atlas_sandbox_mode": "workspace-write",
        "_atlas_temp_roots": [],
    }


def _make_dir_link(link: Path, target: Path) -> bool:
    """Create a directory symlink, falling back to an NTFS junction on Windows."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        return result.returncode == 0
    return False


# --- 1. observation policy -------------------------------------------------


def test_file_version_records_nanosecond_mtime_and_content_hash(tmp_path: Path) -> None:
    target = tmp_path / "observed.txt"
    target.write_bytes(b"alpha\n")

    token = fs_observation.file_version(target)
    info = target.stat()
    assert token.exists and token.is_file
    assert token.mtime_ns == info.st_mtime_ns
    assert token.size == info.st_size
    assert token.sha256 == hashlib.sha256(b"alpha\n").hexdigest()
    assert token.version.startswith("file:")

    target.write_bytes(b"bravo\n")
    newer = fs_observation.file_version(target)
    assert newer.sha256 != token.sha256
    assert newer.version != token.version

    assert not fs_observation.file_version(tmp_path / "missing.txt").exists


def test_observation_policy_rejects_stale_and_requires_read(tmp_path: Path) -> None:
    target = tmp_path / "policy.txt"
    target.write_text("one\n", encoding="utf-8")
    missing = tmp_path / "new.txt"
    policy = fs_observation.ObservationPolicy()

    with pytest.raises(fs_observation.NotObservedError, match="read the file first"):
        policy.require_current("", target)
    absent = policy.require_current("", missing, allow_unobserved_create=True)
    assert absent.exists is False
    assert policy.write_intent("", missing) == "create"

    token = fs_observation.file_version(target)
    policy.record("", target, token)
    assert policy.require_current("", target) == token
    assert policy.write_intent("", target) == "replace"

    target.write_text("two\n", encoding="utf-8")
    with pytest.raises(fs_observation.StaleObservationError, match="changed since this session observed it"):
        policy.require_current("", target)
    with pytest.raises(fs_observation.StaleObservationError):
        policy.require_not_stale("", target)


def test_session_observation_persists_across_policy_instances(tmp_path: Path) -> None:
    from atlas.engine.state.atlas_state import SessionDB

    home = tmp_path / "engine"
    home.mkdir()
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("session-a", "api_server")

    target = tmp_path / "durable.txt"
    target.write_text("durable\n", encoding="utf-8")
    token = fs_observation.file_version(target)

    first = fs_observation.ObservationPolicy(session_home=home)
    first.record("session-a", str(target), token)

    restarted = fs_observation.ObservationPolicy(session_home=home)
    assert restarted.get("session-a", str(target)) == token
    assert restarted.get("session-b", str(target)) is None
    assert restarted.require_current("session-a", str(target)) == token
    target.write_text("external\n", encoding="utf-8")
    with pytest.raises(fs_observation.StaleObservationError):
        restarted.require_current("session-a", str(target))


# --- 2. workspace containment ---------------------------------------------


def test_workspace_path_refuses_dotdot_and_link_escapes(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret\n", encoding="utf-8")

    with pytest.raises(fs_workspace.WorkspaceEscapeError, match="outside the workspace root"):
        fs_workspace.resolve_workspace_path(workspace, "../outside/secret.txt", operation="write")
    (workspace / "inside.txt").write_text("inside\n", encoding="utf-8")
    assert fs_workspace.is_within_workspace(workspace, workspace / "inside.txt")
    assert not fs_workspace.is_within_workspace(workspace, outside / "secret.txt")

    link = workspace / "jump"
    assert _make_dir_link(link, outside), "could not create a symlink or junction for the escape test"
    with pytest.raises(fs_workspace.WorkspaceEscapeError) as info:
        fs_workspace.assert_within_workspace(workspace, link / "secret.txt", operation="write")
    assert info.value.code == fs_workspace.FS_PATH_ESCAPE
    assert str(outside) in info.value.canonical_path

    inside_dir = workspace / "sub"
    inside_dir.mkdir()
    inside_link = workspace / "inside-link"
    assert _make_dir_link(inside_link, inside_dir)
    assert fs_workspace.is_within_workspace(workspace, inside_link / "new.txt")


async def test_local_tool_refuses_write_through_junction(tmp_path: Path, runtime) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / "jump"
    assert _make_dir_link(link, outside)

    result = await runtime.call_tool("local_file", {
        **_workspace_args(workspace),
        "action": "write",
        "path": str(link / "victim.txt"),
        "content": "escaped",
    })
    assert result["is_error"] is True
    assert not (outside / "victim.txt").exists()


# --- 3. patch engine -------------------------------------------------------


def test_patch_engine_multi_file_dry_run_and_apply(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("alpha\nbeta\ngamma\ndelta\nepsilon\n", encoding="utf-8")
    (workspace / "b.txt").write_text("one\ntwo\n", encoding="utf-8")

    patch = """*** Begin Patch
*** Update File: a.txt
@@
 alpha
-beta
+BETA
 gamma
@@
-delta
+DELTA
*** Update File: b.txt
@@
 one
-two
+2
*** Add File: c.txt
+hello
*** End Patch"""

    preview = fs_patch.apply_codex_patch(patch, root=workspace, dry_run=True)
    assert preview.dry_run
    assert len(preview.operations) == 3
    assert set(preview.affected_paths) == {
        str(workspace / "a.txt"), str(workspace / "b.txt"), str(workspace / "c.txt"),
    }
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nbeta\ngamma\ndelta\nepsilon\n"
    assert not (workspace / "c.txt").exists()

    report = fs_patch.apply_codex_patch(patch, root=workspace)
    assert report.as_payload()["format"] == "codex"
    assert (workspace / "a.txt").read_text(encoding="utf-8") == "alpha\nBETA\ngamma\nDELTA\nepsilon\n"
    assert (workspace / "b.txt").read_text(encoding="utf-8") == "one\n2\n"
    assert (workspace / "c.txt").read_text(encoding="utf-8") == "hello\n"


def test_patch_engine_mismatch_changes_no_file(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = workspace / "first.txt"
    second = workspace / "second.txt"
    first.write_text("alpha\nbeta\n", encoding="utf-8")
    second.write_text("one\ntwo\n", encoding="utf-8")
    patch = """*** Begin Patch
*** Update File: first.txt
@@
 alpha
-beta
+B
*** Update File: second.txt
@@
 not-there
-two
+2
*** End Patch"""
    with pytest.raises(fs_patch.PatchMismatchError, match="not found"):
        fs_patch.apply_codex_patch(patch, root=workspace)
    assert first.read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert second.read_text(encoding="utf-8") == "one\ntwo\n"


def test_patch_engine_commit_failure_rolls_back_committed_files(
    tmp_path: Path, monkeypatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = workspace / "first.txt"
    second = workspace / "second.txt"
    first.write_text("alpha\n", encoding="utf-8")
    second.write_text("one\n", encoding="utf-8")
    patch = """*** Begin Patch
*** Update File: first.txt
@@
-alpha
+ALPHA
*** Update File: second.txt
@@
-one
+ONE
*** End Patch"""

    real_replace = atomic_io.atomic_replace
    calls = {"count": 0}

    def flaky_replace(source, destination, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("injected commit failure")
        return real_replace(source, destination, **kwargs)

    monkeypatch.setattr(fs_patch.atomic_io, "atomic_replace", flaky_replace)
    with pytest.raises(fs_patch.PatchCommitError, match="rolled back"):
        fs_patch.apply_codex_patch(patch, root=workspace)
    assert first.read_text(encoding="utf-8") == "alpha\n"
    assert second.read_text(encoding="utf-8") == "one\n"
    assert list(workspace.glob("*.atlas-tmp")) == []


def test_patch_engine_validates_workspace_and_syntax(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x\n", encoding="utf-8")
    with pytest.raises(fs_patch.PatchParseError):
        fs_patch.parse_patch("*** Update File: a.txt\n")
    with pytest.raises(fs_workspace.WorkspaceEscapeError):
        fs_patch.apply_codex_patch(
            "*** Begin Patch\n*** Add File: ../outside.txt\n+x\n*** End Patch",
            root=workspace, workspace_root=workspace,
        )
    assert outside.read_text(encoding="utf-8") == "x\n"


def test_patch_input_dispatches_codex_and_unified(tmp_path: Path) -> None:
    target = tmp_path / "note.txt"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    unified = fs_patch.apply_patch_input(
        target, "--- a/note.txt\n+++ b/note.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n",
    )
    assert unified["format"] == "unified" and unified["hunks_applied"] == 1
    assert target.read_text(encoding="utf-8") == "alpha\nBETA\n"

    codex = fs_patch.apply_patch_input(
        target, "*** Begin Patch\n*** Update File: note.txt\n@@\n BETA\n+gamma\n*** End Patch",
        root=tmp_path,
    )
    assert codex["format"] == "codex"
    assert target.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


async def test_local_patch_dry_run_and_codex_multi_file(tmp_path: Path, runtime) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "app.py"
    target.write_text("def value():\n    return 1\n", encoding="utf-8")
    args = {**_workspace_args(workspace), "action": "patch", "path": str(target)}

    preview = await runtime.call_tool("local_file", {
        **args,
        "patch": "@@ -1,2 +1,2 @@\n def value():\n-    return 1\n+    return 2\n",
        "dry_run": True,
    })
    assert preview["is_error"] is False
    assert preview["data"]["dry_run"] is True
    assert target.read_text(encoding="utf-8") == "def value():\n    return 1\n"

    codex = """*** Begin Patch
*** Update File: app.py
@@
 def value():
-    return 1
+    return 2
*** Add File: helper.py
+HELPER = True
*** End Patch"""
    result = await runtime.call_tool("local_file", {**args, "patch": codex})
    assert result["is_error"] is False
    assert result["data"]["format"] == "codex"
    assert (workspace / "helper.py").read_text(encoding="utf-8") == "HELPER = True\n"


# --- 4. str_replace --------------------------------------------------------


def test_str_replace_unique_match_errors_and_line_endings(tmp_path: Path) -> None:
    target = tmp_path / "crlf.txt"
    target.write_bytes(b"alpha\r\nbeta\r\n")
    outcome = fs_replace.edit_file(target, "beta", "BETA")
    assert outcome.replacements == 1
    assert target.read_bytes() == b"alpha\r\nBETA\r\n"

    with pytest.raises(ValueError, match="not found"):
        fs_replace.edit_file(target, "missing", "x")

    duplicate = tmp_path / "dup.txt"
    duplicate.write_text("same\nsame\n", encoding="utf-8")
    with pytest.raises(ValueError, match="2 locations"):
        fs_replace.edit_file(duplicate, "same", "x")
    assert duplicate.read_text(encoding="utf-8") == "same\nsame\n"

    outcome = fs_replace.edit_file(duplicate, "same", "x", replace_all=True)
    assert outcome.replacements == 2
    assert duplicate.read_text(encoding="utf-8") == "x\nx\n"


def test_str_replace_batch_validates_before_writing_and_rolls_back(tmp_path: Path) -> None:
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("alpha\n", encoding="utf-8")
    second.write_text("one\n", encoding="utf-8")

    with pytest.raises(ValueError, match="not found"):
        fs_replace.edit_files_batch([
            fs_replace.PendingEdit(first, "alpha", "ALPHA"),
            fs_replace.PendingEdit(second, "missing", "x"),
        ])
    assert first.read_text(encoding="utf-8") == "alpha\n"
    assert second.read_text(encoding="utf-8") == "one\n"

    outcome = fs_replace.edit_files_batch([
        fs_replace.PendingEdit(first, "alpha", "ALPHA"),
        fs_replace.PendingEdit(second, "one", "ONE"),
    ])
    assert outcome.applied == 2
    assert first.read_text(encoding="utf-8") == "ALPHA\n"
    assert second.read_text(encoding="utf-8") == "ONE\n"

    real_write = fs_replace.atomic_write_file
    calls = {"count": 0}

    def flaky_write(path, payload, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise OSError("injected batch failure")
        return real_write(path, payload, **kwargs)

    first.write_text("alpha\n", encoding="utf-8")
    second.write_text("one\n", encoding="utf-8")
    fs_replace.atomic_write_file = flaky_write  # type: ignore[assignment]
    try:
        with pytest.raises(OSError, match="injected batch failure"):
            fs_replace.edit_files_batch([
                fs_replace.PendingEdit(first, "alpha", "ALPHA"),
                fs_replace.PendingEdit(second, "one", "ONE"),
            ])
    finally:
        fs_replace.atomic_write_file = real_write  # type: ignore[assignment]
    assert first.read_text(encoding="utf-8") == "alpha\n"
    assert second.read_text(encoding="utf-8") == "one\n"


# --- 5. search -------------------------------------------------------------


def test_search_is_bounded_ignores_vcs_deps_and_skips_binary(tmp_path: Path) -> None:
    root = tmp_path / "search"
    (root / "src").mkdir(parents=True)
    (root / "src" / "one.txt").write_text("needle one\n", encoding="utf-8")
    (root / "src" / "two.txt").write_text("needle two\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "ignored.txt").write_text("needle ignored\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "index.js").write_text("needle dep\n", encoding="utf-8")
    (root / "blob.bin").write_bytes(b"\x00needle")
    (root / "huge.txt").write_bytes(b"needle" + b"x" * 64)

    result = fs_search.search_files(root, "needle", max_results=2)
    assert len(result["matches"]) == 2
    assert result["overflow"] is True
    assert result["partial"] is True
    assert result["skipped_binary"] >= 1
    assert result["skipped_ignored_directories"] >= 2
    assert all(".git" not in item["path"] and "node_modules" not in item["path"]
               for item in result["matches"])

    limited = fs_search.search_files(root, "needle", max_file_bytes=8)
    assert limited["matches"] == []
    assert limited["skipped_large"] >= 1
    assert limited["partial"] is True

    with pytest.raises(TimeoutError, match="Search timed out"):
        fs_search.search_files(root, "absent-token", timeout_seconds=0)
    with pytest.raises(fs_search.SearchCancelledError):
        fs_search.search_files(root, "needle", cancel_check=lambda: True)


# --- 6. workspace_router async safety --------------------------------------


def test_workspace_router_has_no_direct_blocking_subprocess_in_async_routes() -> None:
    source = (CORE_ROOT / "atlas" / "api" / "workspace_router.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders: list[str] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[tuple[str, bool]] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append((node.name, False))
            self.generic_visit(node)
            self.stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.stack.append((node.name, True))
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            function = node.func
            blocking = None
            if (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id in {"subprocess", "os"}
                and function.attr in {"run", "Popen", "check_output", "check_call", "system", "popen"}
            ):
                blocking = f"{function.value.id}.{function.attr}"
            if blocking is not None:
                async_index = None
                for index, (_name, is_async) in enumerate(self.stack):
                    if is_async:
                        async_index = index
                if async_index is not None:
                    nested = self.stack[async_index + 1:]
                    if not any(not is_async for _name, is_async in nested):
                        offenders.append(f"line {node.lineno}: {blocking} inside async route")
            self.generic_visit(node)

    Visitor().visit(tree)
    assert offenders == []


async def test_workspace_tree_git_probe_does_not_block_event_loop(
    tmp_path: Path, monkeypatch,
) -> None:
    import atlas.api.workspace_router as workspace_router
    from atlas.server import app

    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "file.txt").write_text("hello\n", encoding="utf-8")

    real_run = subprocess.run
    delay = 1.2

    def slow_run(*args, **kwargs):
        time.sleep(delay)
        return real_run(*args, **kwargs)

    shim = types.SimpleNamespace(**{
        name: getattr(subprocess, name)
        for name in dir(subprocess)
        if not name.startswith("_")
    })
    shim.run = slow_run
    monkeypatch.setattr(workspace_router, "subprocess", shim)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        slow_started = time.perf_counter()
        slow = asyncio.create_task(client.get(
            "/api/workspace/tree", params={"root": str(workspace)},
        ))
        await asyncio.sleep(0.15)
        fast_started = time.perf_counter()
        fast = await client.get("/api/workspace/trust", params={"root": str(workspace)})
        fast_elapsed = time.perf_counter() - fast_started
        tree = await slow
        slow_elapsed = time.perf_counter() - slow_started

    assert fast.status_code == 200
    assert tree.status_code == 200, tree.text
    assert tree.json()["entries"][0]["name"] == "file.txt"
    assert slow_elapsed >= delay
    # A blocked loop would delay this request by the full git probe; a worker
    # thread keeps it comfortably under the injected delay.
    assert fast_elapsed < delay / 2, f"event loop stalled for {fast_elapsed:.2f}s"


# --- 7. end-to-end smoke ---------------------------------------------------


async def test_real_smoke_search_observe_patch_stale_escape_and_http(tmp_path: Path, runtime) -> None:
    """Real workspace: search, read snapshot, patch, stale refusal, escape, HTTP concurrency."""
    workspace = tmp_path / "ws"
    (workspace / "src").mkdir(parents=True)
    app_file = workspace / "src" / "app.py"
    app_file.write_text("def value():\n    return 1\n", encoding="utf-8")
    (workspace / "notes.txt").write_text("needle here\n", encoding="utf-8")
    (workspace / ".git").mkdir()
    (workspace / ".git" / "hit.txt").write_text("needle in vcs\n", encoding="utf-8")
    (workspace / "node_modules" / "pkg").mkdir(parents=True)
    (workspace / "node_modules" / "pkg" / "hit.js").write_text("needle in dep\n", encoding="utf-8")
    (workspace / "blob.bin").write_bytes(b"\x00needle")
    args = _workspace_args(workspace)

    # 1) bounded search with ignore rules
    found = await runtime.call_tool("local_file", {
        **args, "action": "search", "path": str(workspace), "query": "needle",
    })
    assert found["is_error"] is False
    paths = [item["path"] for item in found["data"]["matches"]]
    assert any(path.endswith("notes.txt") for path in paths)
    assert all(".git" not in path and "node_modules" not in path for path in paths)
    assert found["data"]["skipped_binary"] >= 1
    assert found["data"]["skipped_ignored_directories"] >= 2

    # 2) read establishes the observation snapshot
    read = await runtime.call_tool("local_file", {
        **args, "action": "read", "path": str(app_file),
    })
    assert read["is_error"] is False
    assert "return 1" in read["data"]["content"]

    # 3) a normal patch succeeds
    patched = await runtime.call_tool("local_file", {
        **args, "action": "patch", "path": str(app_file),
        "patch": "@@ -1,2 +1,2 @@\n def value():\n-    return 1\n+    return 2\n",
    })
    assert patched["is_error"] is False, patched
    assert app_file.read_text(encoding="utf-8") == "def value():\n    return 2\n"

    # 4) an external write makes the recorded observation stale
    app_file.write_text("def value():\n    return 99\n", encoding="utf-8")
    stale = await runtime.call_tool("local_file", {
        **args, "action": "patch", "path": str(app_file),
        "patch": "@@ -1,2 +1,2 @@\n def value():\n-    return 99\n+    return 3\n",
    })
    assert stale["is_error"] is True
    assert "changed since this session observed it" in stale["data"]["error"]
    assert app_file.read_text(encoding="utf-8") == "def value():\n    return 99\n"

    # 5) a junction inside the workspace cannot redirect a write outside it
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace / "jump"
    assert _make_dir_link(link, outside)
    escaped = await runtime.call_tool("local_file", {
        **args, "action": "write", "path": str(link / "evil.txt"), "content": "escaped",
    })
    assert escaped["is_error"] is True
    assert not (outside / "evil.txt").exists()

    # 6) concurrent HTTP: a slow git probe must not freeze the event loop
    import atlas.api.workspace_router as workspace_router
    from atlas.server import app

    real_run = subprocess.run
    delay = 1.2

    def slow_run(*call_args, **kwargs):
        time.sleep(delay)
        return real_run(*call_args, **kwargs)

    shim = SimpleNamespace(**{
        name: getattr(subprocess, name)
        for name in dir(subprocess)
        if not name.startswith("_")
    })
    shim.run = slow_run
    original = workspace_router.subprocess
    workspace_router.subprocess = shim
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ) as client:
            slow = asyncio.create_task(client.get(
                "/api/workspace/tree", params={"root": str(workspace)},
            ))
            await asyncio.sleep(0.15)
            started = time.perf_counter()
            fast = await client.get("/api/workspace/trust", params={"root": str(workspace)})
            elapsed = time.perf_counter() - started
            tree = await slow
    finally:
        workspace_router.subprocess = original

    assert fast.status_code == 200
    assert tree.status_code == 200
    assert elapsed < delay / 2, f"event loop stalled for {elapsed:.2f}s"