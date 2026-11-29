"""Session runtime lifecycle: phase/generation/revision and workspace arbitration."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from atlas.session_projections import (
    SessionLifecycleError,
    SessionLifecyclePhase,
    SessionLifecycleRegistry,
    SessionWorkspaceConflictError,
    SessionProjections,
)

pytestmark = pytest.mark.unit


def test_registry_generation_revision_and_restart() -> None:
    registry = SessionLifecycleRegistry()
    assert registry.snapshot("s1").phase is SessionLifecyclePhase.UNLOADED

    starting = registry.begin("s1", workspace="C:/work/one")
    assert starting.phase is SessionLifecyclePhase.STARTING
    assert starting.generation == 1
    assert starting.revision == 1

    ready = registry.ready("s1")
    assert ready.phase is SessionLifecyclePhase.READY
    assert ready.generation == 1
    assert ready.revision == 2

    restarted = registry.restart("s1")
    assert restarted.phase is SessionLifecyclePhase.STARTING
    assert restarted.generation == 2
    assert restarted.workspace is not None


def test_invalid_transition_is_refused() -> None:
    registry = SessionLifecycleRegistry()
    with pytest.raises(SessionLifecycleError):
        registry.ready("missing")
    registry.begin("s1")
    with pytest.raises(SessionLifecycleError):
        registry.ready("s1")
        registry.ready("s1")


def test_workspace_conflict_blocks_a_second_live_session() -> None:
    registry = SessionLifecycleRegistry()
    registry.begin("a", workspace="C:/shared")
    registry.ready("a")
    with pytest.raises(SessionWorkspaceConflictError) as error:
        registry.begin("b", workspace="C:/shared")
    assert error.value.owner == "a"
    assert "shared" in str(error.value)

    # Fault/unload releases the workspace for takeover.
    registry.fail("a", "crash")
    assert registry.begin("b", workspace="C:/shared").generation == 1


def test_reconcile_folds_durable_watermarks_without_changing_phase() -> None:
    registry = SessionLifecycleRegistry()
    snapshot = registry.reconcile(
        "s1", durable_revision=17, durable_generation=4,
    )
    assert snapshot.phase is SessionLifecyclePhase.UNLOADED
    assert snapshot.durable_revision == 17
    assert snapshot.durable_generation == 4
    # Durable generation must not be lowered by a later local begin.
    registry.begin("s1")
    assert registry.snapshot("s1").generation == 1
    assert registry.snapshot("s1").durable_generation == 4


def test_projections_container_owns_one_lifecycle_registry() -> None:
    projections = SessionProjections()
    assert isinstance(projections.lifecycle, SessionLifecycleRegistry)
    assert projections.lifecycle is projections.lifecycle


def test_expected_generation_fence() -> None:
    registry = SessionLifecycleRegistry()
    registry.begin("s1")
    registry.ready("s1")
    with pytest.raises(SessionLifecycleError):
        registry.begin("s1", expected_generation=0)


@pytest.mark.asyncio
async def test_lifecycle_route_ensure_ready_and_stop(monkeypatch) -> None:
    from atlas.api import conversations_router

    class Memory:
        async def get_conversation(self, conversation_id: str):
            return {"id": conversation_id, "workspace": "C:/route/work"}

    monkeypatch.setattr(
        "atlas.engine.session_sync.read_session_lifecycle",
        lambda home, session_id: {
            "session_id": session_id, "exists": True,
            "durable_revision": 9, "durable_generation": 2,
            "workspace": "C:/route/work",
        },
    )
    services = SimpleNamespace(
        memory=Memory(), session_projections=SessionProjections(),
    )
    response = await conversations_router.update_conversation_lifecycle(
        services, "conv-1",
        conversations_router.SessionLifecycleAction(action="ensure_ready"),
    )
    assert response["phase"] == "ready"
    assert response["generation"] == 1
    assert response["durable_revision"] == 9

    stopped = await conversations_router.update_conversation_lifecycle(
        services, "conv-1",
        conversations_router.SessionLifecycleAction(action="stop"),
    )
    assert stopped["phase"] == "unloaded"


def test_admissions_claim_path_is_idempotent_and_advances_generation(tmp_path):
    from atlas.engine.session_sync import claim_session_admission

    home = tmp_path / "engine"
    first = claim_session_admission(
        home, "conv-admission", request_id="lifecycle:conv-admission",
        workspace="C:/work",
    )
    assert first["claimed"] is True
    assert str(first["status"]) == "started"
    assert first["generation"] == 1

    second = claim_session_admission(
        home, "conv-admission", request_id="lifecycle:conv-admission",
        workspace="C:/work",
    )
    assert second["admission_id"] == first["admission_id"]
    assert second["generation"] == first["generation"]

    other = claim_session_admission(
        home, "conv-admission", request_id="lifecycle:conv-admission:restart",
        workspace="C:/work",
    )
    assert other["admission_id"] != first["admission_id"]
    # A queued row behind the started FIFO head refuses to claim; the caller
    # sees the honest conflict instead of a second "ready" for the session.
    assert other["claimed"] is False
    assert other["claim_error"] == "AdmissionConflict"
