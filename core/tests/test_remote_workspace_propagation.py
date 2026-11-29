"""Remote workspace address propagation and conflict detection.

Covers the three record families that now carry ``remoteSessionId`` +
``generation`` + ``scopeKey``: the task index, automations and a run's resume
context. The same address must compare identically in all of them, and a stale
or foreign host must be refused instead of silently rebinding.
"""
from __future__ import annotations

from typing import Any

import pytest

from atlas.api.runtime import RunState, _resume_context
from atlas.automation.store import AutomationStore, AutomationValidationError
from atlas.remote.workspace import (
    WorkspaceScopeConflict,
    detect_scope_conflict,
    require_compatible_scope,
    scope_fields,
    workspace_scope,
)
from atlas.task_index.repo import TaskIndexRepo

pytestmark = pytest.mark.unit


def test_scope_fields_and_conflict_matrix() -> None:
    base = workspace_scope("ssh://build-host/srv/app", remote_session_id="rs-1", generation=2)
    fields = scope_fields(base)
    assert fields["workspace_identity"] == "ssh://build-host/srv/app"
    assert fields["remote_session_id"] == "rs-1" and fields["generation"] == 2
    assert fields["scope_key"] == base.scope_key

    assert detect_scope_conflict(base)["state"] == "fresh"
    same = detect_scope_conflict(
        base, stored_workspace_key=base.workspace_key,
        stored_remote_session_id="rs-1", stored_generation=2,
        stored_scope_key=base.scope_key,
    )
    assert same["state"] == "same"

    rebind = workspace_scope("ssh://build-host/srv/app", remote_session_id="rs-2", generation=3)
    assert detect_scope_conflict(
        rebind, stored_workspace_key=base.workspace_key,
        stored_remote_session_id="rs-1", stored_generation=2,
        stored_scope_key=base.scope_key,
    )["state"] == "rebind"

    with pytest.raises(WorkspaceScopeConflict) as conflict:
        require_compatible_scope(
            base, stored_workspace_key=base.workspace_key,
            stored_remote_session_id="rs-2", stored_generation=2,
        )
    assert conflict.value.reason == "session-conflict"

    stale = workspace_scope("ssh://build-host/srv/app", remote_session_id="rs-1", generation=1)
    assert detect_scope_conflict(
        stale, stored_workspace_key=base.workspace_key,
        stored_remote_session_id="rs-1", stored_generation=2,
    )["reason"] == "generation-regression"


def test_task_index_persists_scope_and_refuses_conflicts(tmp_path) -> None:
    repo = TaskIndexRepo(tmp_path / "index.db", enable_fts=False)
    scope = workspace_scope(
        "ssh://build-host/srv/app", remote_session_id="rs-1", generation=2,
    )
    row = repo.upsert_task(
        "task-a", title="A", workspace="ssh://build-host/srv/app",
        remote_session_id="rs-1", generation=2, scope_key=scope.scope_key,
    )
    assert row["remote_session_id"] == "rs-1"
    assert row["remoteSessionId"] == "rs-1"
    assert row["generation"] == 2
    assert row["scope_key"] == scope.scope_key

    # Same generation naming another session is a conflict.
    with pytest.raises(ValueError, match="冲突"):
        repo.upsert_task(
            "task-a", workspace="ssh://build-host/srv/app",
            remote_session_id="rs-2", generation=2,
        )
    # A generation regression is refused too.
    with pytest.raises(ValueError, match="冲突"):
        repo.upsert_task(
            "task-a", workspace="ssh://build-host/srv/app",
            remote_session_id="rs-1", generation=1,
        )
    # A newer generation is the host reconnecting: accepted and rebinds.
    rebound = repo.upsert_task(
        "task-a", workspace="ssh://build-host/srv/app",
        remote_session_id="rs-2", generation=3,
    )
    assert rebound["remote_session_id"] == "rs-2" and rebound["generation"] == 3
    assert rebound["scope_key"] == workspace_scope(
        "ssh://build-host/srv/app", remote_session_id="rs-2", generation=3,
    ).scope_key

    # A mismatched scopeKey is rejected instead of stored.
    with pytest.raises(ValueError, match="scopeKey"):
        repo.upsert_task(
            "task-a", workspace="ssh://build-host/srv/app",
            remote_session_id="rs-2", generation=3, scope_key="not-the-scope",
        )

    # Moving to a local workspace clears the remote address.
    local = repo.upsert_task("task-a", workspace=str(tmp_path))
    assert local["remote_session_id"] == ""
    assert local["generation"] == 0 and local["scope_key"] == ""


def _automation(automation_id: str, workspace: str, **payload: Any) -> dict[str, Any]:
    return {
        "id": automation_id,
        "name": automation_id,
        "enabled": False,
        "trigger": {"kind": "interval", "every_seconds": 3600},
        "payload": {"kind": "agent_turn", "base_directory": workspace, **payload},
    }


def test_automation_record_projects_scope_and_guards_generation(tmp_path) -> None:
    store = AutomationStore(tmp_path / "automations.toml")
    record = store.put(_automation(
        "remote", "ssh://build-host/srv/app",
        remoteSessionId="rs-1", generation=2,
    ))
    assert record["remote_session_id"] == "rs-1" and record["generation"] == 2
    assert record["scope_key"]

    # A partial edit keeps the bound address.
    kept = store.put({**record, "name": "renamed"})
    assert kept["remote_session_id"] == "rs-1" and kept["scope_key"] == record["scope_key"]

    with pytest.raises(AutomationValidationError):
        store.put({**kept, "payload": {
            **kept["payload"], "remote_session_id": "rs-2", "generation": 2,
        }})
    with pytest.raises(AutomationValidationError):
        store.put({**kept, "payload": {
            **kept["payload"], "remote_session_id": "rs-1", "generation": 1,
        }})

    rebound = store.put({**kept, "payload": {
        **kept["payload"], "remote_session_id": "rs-2", "generation": 3,
    }})
    assert rebound["remote_session_id"] == "rs-2" and rebound["generation"] == 3


def test_run_resume_context_carries_remote_scope() -> None:
    run = RunState("run-1", "conv-1", "model")
    run.workspace = "ssh://build-host/srv/app"
    run.remote_session_id = "rs-1"
    run.generation = 2
    run.scope_key = workspace_scope(
        run.workspace, remote_session_id="rs-1", generation=2,
    ).scope_key
    context = _resume_context(run)
    assert context["remote_session_id"] == "rs-1"
    assert context["generation"] == 2
    assert context["scope_key"] == run.scope_key