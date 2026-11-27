from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from atlas.api import conversations_router
from atlas.api.ws_backpressure import WSBackpressureHub

pytestmark = pytest.mark.unit


class _Memory:
    async def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        return {"id": conversation_id, "title": "Parent"} if conversation_id == "parent" else None

    async def list_conversations(self, limit: int | None = None) -> list[dict[str, Any]]:
        return [{"id": "child", "title": "Child", "parent_conversation_id": "parent"}]


class _WebSocket:
    def __init__(self, release: asyncio.Event) -> None:
        self.release = release
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, value: dict[str, Any]) -> None:
        await self.release.wait()
        self.sent.append(value)


async def test_delete_preflight_reports_live_runs_and_independent_forks(monkeypatch: pytest.MonkeyPatch) -> None:
    live_run = SimpleNamespace(run_id="run-1", conversation_id="parent", status="running")
    monkeypatch.setattr(
        conversations_router, "_server",
        lambda: SimpleNamespace(runtime_mgr=SimpleNamespace(runs={"run-1": live_run})),
    )
    result = await conversations_router._conversation_delete_preflight(_Memory(), "parent")
    assert result["blocked"] is True
    assert result["active_runs"] == [{"run_id": "run-1", "status": "running"}]
    assert result["fork_children"] == [{"conversation_id": "child", "title": "Child"}]


@pytest.mark.asyncio
async def test_delete_failure_restores_session_index_after_sessiondb_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.memory import MemoryStore
    from atlas.engine.session_sync import capture_session, delete_session
    from tests.fakes.session_store import save_memory_fixture_message

    data_root = tmp_path / "atlas-data"
    (data_root / "engine").mkdir(parents=True)
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    await memory.init()
    conversation_id = await memory.create_conversation("delete-compensation")
    await save_memory_fixture_message(memory, conversation_id, "user", "keep indexed")

    async def delete_session_then_fail(_conversation_id: str) -> bool:
        assert delete_session(data_root / "engine", conversation_id)
        raise sqlite3.OperationalError("metadata database write failed")

    monkeypatch.setattr(memory, "delete_conversation", delete_session_then_fail)
    with pytest.raises(sqlite3.OperationalError):
        await conversations_router._delete_conversation_with_session_compensation(
            memory, conversation_id,
        )

    assert await memory.get_conversation(conversation_id) is not None
    restored = capture_session(data_root / "engine", conversation_id)
    assert restored is not None
    assert restored["id"] == conversation_id
    await memory.close()


def test_fork_inherits_workspace_model_execution_and_permission_policy() -> None:
    inherited = conversations_router._fork_inherited_metadata({
        "workspace": "C:/project", "permission_mode": "ask", "allowed_paths": ["src"],
        "executor": "local", "sandbox": {"mode": "workspace"},
        "extra_roots": ["C:/shared"], "source": "desktop", "title": "Parent",
    })
    assert inherited == {
        "workspace": "C:/project", "permission_mode": "ask", "allowed_paths": ["src"],
        "executor": "local", "sandbox": {"mode": "workspace"},
        "extra_roots": ["C:/shared"], "source": "desktop",
    }


def test_fork_copies_goal_progress_with_independent_disarmed_identity(tmp_path: Path) -> None:
    from atlas.engine.goals import GoalManager
    from atlas.engine.session_sync import copy_goal_state

    parent = GoalManager("parent", home=tmp_path)
    goal = parent.set("Ship the change", max_turns=12)
    goal.turns_used = 4
    goal.subgoals = ["Implement", "Verify"]
    goal.completed_subgoals = [1]
    parent._save()

    assert copy_goal_state(tmp_path, "parent", "fork") is True
    child = GoalManager("fork", home=tmp_path).state
    assert child is not None
    assert child.goal == "Ship the change"
    assert child.turns_used == 4
    assert child.subgoals == ["Implement", "Verify"]
    assert child.completed_subgoals == [1]
    assert child.goal_id != goal.goal_id
    assert child.armed is False


def test_cross_session_artifact_reference_preflight_uses_paths_only(tmp_path: Path) -> None:
    from atlas.deliverables.store import DeliverableStore

    store = DeliverableStore(tmp_path / "deliverables.sqlite3")
    store.upsert({"deliverable_id": "d1", "conversation_id": "parent", "path": "C:/shared/out.txt"})
    store.upsert({"deliverable_id": "d2", "conversation_id": "other", "path": "C:/shared/out.txt"})
    assert conversations_router._read_deliverable_references(store, "parent") == [
        {"path": "C:/shared/out.txt", "conversation_id": "other"},
    ]


async def test_backpressure_overflow_sends_resync_control_and_counts_it() -> None:
    hub = WSBackpressureHub(max_queue=1, send_timeout=2.0)
    release = asyncio.Event()
    ws = _WebSocket(release)
    try:
        assert hub.enqueue("conn", ws, {
            "type": "agent_event", "run_id": "r", "sequence": 1,
            "event": "message.delta", "data": {"content": "a", "attempt_id": "a"},
        })
        assert not hub.enqueue("conn", ws, {
            "type": "agent_event", "run_id": "r", "sequence": 2,
            "event": "message.delta", "data": {"content": "b", "attempt_id": "b"},
        })
        assert hub.stats()["resync_required"] == 1
        release.set()
        for _ in range(100):
            if any(frame.get("control") == "resync_required" for frame in ws.sent):
                break
            await asyncio.sleep(0.01)
        assert any(frame.get("control") == "resync_required" for frame in ws.sent)
    finally:
        hub.detach("conn")
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_checkpoint_rollback_classifies_post_run_edits_and_restores_only_safe_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.agent.checkpoints import ShadowGitCheckpointStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    safe_path = workspace / "safe.txt"
    unsafe_path = workspace / "unsafe.txt"
    safe_path.write_text("before safe", encoding="utf-8")
    unsafe_path.write_text("before unsafe", encoding="utf-8")
    store = ShadowGitCheckpointStore(storage_dir=tmp_path / "checkpoints")
    manifest = store.create_checkpoint(
        workspace, ["."], run_id="run-1", conversation_id="session-1",
    )
    run_finished = time.time()
    safe_path.write_text("run output", encoding="utf-8")
    os.utime(safe_path, (run_finished - 2, run_finished - 2))
    unsafe_path.write_text("later manual edit", encoding="utf-8")
    os.utime(unsafe_path, (run_finished + 3, run_finished + 3))
    monkeypatch.setattr(
        conversations_router, "_server",
        lambda: SimpleNamespace(
            runtime_mgr=SimpleNamespace(runs={"run-1": SimpleNamespace(
                status="completed", updated_at=datetime.fromtimestamp(run_finished, UTC).isoformat(),
            )}),
            orchestrator=SimpleNamespace(checkpoints=store),
        ),
    )
    point = SimpleNamespace(turn_id="run-1", workspace=str(workspace))
    changes = [SimpleNamespace(path="safe.txt"), SimpleNamespace(path="unsafe.txt")]

    classification = conversations_router._classify_point_file_changes(point, changes)
    assert classification["safeFiles"] == ["safe.txt"]
    assert classification["unsafeFiles"] == ["unsafe.txt"]
    baseline = conversations_router._point_baseline_snapshots(
        manifest["id"], str(workspace), classification["safeFiles"],
    )
    restored, skipped = await conversations_router._restore_safe_point_files(
        baseline, classification["signatures"],
    )
    assert restored == ["safe.txt"]
    assert skipped == []
    assert safe_path.read_text(encoding="utf-8") == "before safe"
    assert unsafe_path.read_text(encoding="utf-8") == "later manual edit"


@pytest.mark.asyncio
async def test_checkpoint_restore_rechecks_file_after_preview(tmp_path: Path) -> None:
    path = tmp_path / "file.txt"
    path.write_text("changed", encoding="utf-8")
    snapshot = [{
        "root": str(tmp_path), "path": "file.txt", "exists": True, "data": "YmFzZWxpbmU=",
    }]
    import hashlib

    signature = {"file.txt": hashlib.sha256(b"changed").hexdigest()}
    path.write_text("edited after preview", encoding="utf-8")
    restored, skipped = await conversations_router._restore_safe_point_files(snapshot, signature)
    assert restored == []
    assert skipped[0]["path"] == "file.txt"
    assert path.read_text(encoding="utf-8") == "edited after preview"


@pytest.mark.asyncio
async def test_rewind_endpoint_skips_later_edits_and_reports_file_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas import server
    from atlas.agent.checkpoints import ShadowGitCheckpointStore
    from atlas.memory import MemoryStore
    from atlas.rewind import RewindManager
    from tests.fakes.session_store import save_memory_fixture_message

    data_root = tmp_path / "atlas-data"
    (data_root / "engine").mkdir(parents=True)
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    memory = MemoryStore(tmp_path / "memory.sqlite3")
    await memory.init()
    store = ShadowGitCheckpointStore(tmp_path / "checkpoints")
    manager = RewindManager(store=store)
    monkeypatch.setattr("atlas.rewind._default_manager", manager)
    monkeypatch.setattr(server.runtime_mgr, "runs", {})

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    safe_path, unsafe_path = workspace / "safe.txt", workspace / "unsafe.txt"
    safe_path.write_text("baseline-safe", encoding="utf-8")
    unsafe_path.write_text("baseline-unsafe", encoding="utf-8")
    conversation_id = await memory.create_conversation("rewind-conflicts")
    await save_memory_fixture_message(memory, conversation_id, "user", "first")
    first_answer = await save_memory_fixture_message(memory, conversation_id, "assistant", "done")
    point_id = manager.checkpoint_before_turn(
        conversation_id, "turn-2", str(workspace), after_message_id=first_answer,
    )
    await save_memory_fixture_message(memory, conversation_id, "user", "second")
    await save_memory_fixture_message(memory, conversation_id, "assistant", "done")
    run_finished = time.time()
    safe_path.write_text("run output", encoding="utf-8")
    os.utime(safe_path, (run_finished - 2, run_finished - 2))
    unsafe_path.write_text("later manual edit", encoding="utf-8")
    os.utime(unsafe_path, (run_finished + 3, run_finished + 3))
    server.runtime_mgr.runs["turn-2"] = SimpleNamespace(
        run_id="turn-2", conversation_id=conversation_id, status="completed",
        updated_at=datetime.fromtimestamp(run_finished, UTC).isoformat(),
    )

    from atlas.api.conversations_router import rewind_conversation

    result = await rewind_conversation(
        SimpleNamespace(memory=memory), conversation_id,
        {"mode": "both", "point_id": point_id},
    )
    assert result["safeFiles"] == ["safe.txt"]
    assert result["unsafeFiles"] == ["unsafe.txt"]
    assert result["restored_files"] == ["safe.txt"]
    assert result["skipped"][0]["path"] == "unsafe.txt"
    assert safe_path.read_text(encoding="utf-8") == "baseline-safe"
    assert unsafe_path.read_text(encoding="utf-8") == "later manual edit"
    await memory.close()
