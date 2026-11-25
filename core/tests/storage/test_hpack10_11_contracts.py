"""HPACK-10 contract tests over real temporary SQLite state databases.

Every test opens the real Atlas ``SessionDB`` through ``AtlasSessionBackend``, so the
contract is proven against real rows and a real file: no repository is mocked, and the
restart cases close the handle and reopen the same path.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import pytest

from atlas.storage import (
    ATLAS_SQLITE_CAPABILITIES,
    AdmissionRepository,
    AtlasSessionBackend,
    BackendUnavailable,
    CapabilityUnsupported,
    LineageRepository,
    MessageRepository,
    PersistenceCapabilities,
    PersistenceBackend,
    PersistenceStore,
    SessionMaintenance,
    SessionRepository,
    SessionSearch,
    StorageHealth,
    StorageState,
    StoreAdmin,
    StoreScope,
    UsageRepository,
    WorkerExecutionRepository,
)

pytestmark = pytest.mark.unit


def _scope(tmp_path: Path) -> StoreScope:
    return StoreScope(home_dir=tmp_path / "profile", name="default", db_path=tmp_path / "state.db")


def _drop_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)


def test_store_scope_identity_is_the_resolved_store(tmp_path):
    one = StoreScope(home_dir=tmp_path, name="one")
    two = StoreScope(home_dir=tmp_path, name="two")
    assert one.db_path == (tmp_path / "state.db").resolve()
    assert one == two and hash(one) == hash(two), "the label is not part of the store identity"
    assert one.store_key == two.store_key
    with pytest.raises(ValueError):
        StoreScope(home_dir=tmp_path, name="")
    other = StoreScope(home_dir=tmp_path, name="one", db_path=tmp_path / "other.db")
    assert other != one


def test_declared_capabilities_are_explicit_and_truthful():
    caps = ATLAS_SQLITE_CAPABILITIES
    assert isinstance(caps, PersistenceCapabilities)
    assert caps.full_text_search is True
    assert caps.substring_search is True
    assert caps.transactional_claims is True
    assert caps.cross_process is True
    assert caps.remote is False
    assert caps.reopen_durability is True
    assert caps.authority_fences is True
    assert caps.durable_admissions is True
    assert caps.receipted_writes is True
    assert caps.physical_admin is False, "the physical admin module is a later capability pack"
    # No defaults: every flag must be stated by every backend.
    with pytest.raises(TypeError):
        PersistenceCapabilities(full_text_search=True)  # type: ignore[call-arg]


def test_backend_serves_session_rows_through_the_contract(tmp_path):
    scope = _scope(tmp_path)
    backend = AtlasSessionBackend()
    store = backend.open(scope)
    try:
        assert isinstance(backend, PersistenceBackend)
        assert isinstance(store, PersistenceStore)
        assert isinstance(store.health, StorageHealth)
        assert isinstance(store.sessions, SessionRepository)
        assert isinstance(store.messages, MessageRepository)
        assert isinstance(store.search, SessionSearch)
        assert isinstance(store.usage, UsageRepository)
        assert isinstance(store.lineage, LineageRepository)
        assert isinstance(store.admissions, AdmissionRepository)
        assert isinstance(store.worker_executions, WorkerExecutionRepository)
        assert isinstance(store.maintenance, SessionMaintenance)
        assert isinstance(store.admin, StoreAdmin)
        assert store.scope == scope
        assert store.read_only is False
        assert store.capabilities == ATLAS_SQLITE_CAPABILITIES
        assert store.db_path == scope.db_path
        created = store.sessions.create_session("sess-contract", "cli", model="atlas-test-model")
        assert created == "sess-contract"
        row = store.sessions.get_session("sess-contract")
        assert row is not None and row["id"] == "sess-contract" and row["source"] == "cli"
        assert store.sessions.session_count() == 1

        store.messages.append_message("sess-contract", "user", "hello contract world")
        stored = store.messages.get_messages("sess-contract")
        assert [message["role"] for message in stored] == ["user"]
        assert store.messages.latest_message_row_id("sess-contract", role="user") == stored[-1]["id"]
        hits = store.search.search_messages("contract")
        assert any(hit.get("session_id") == "sess-contract" for hit in hits)
        assert store.lineage.lineage("sess-contract") == ["sess-contract"]
    finally:
        backend.close()


def test_reopen_durability_and_serves_same_store(tmp_path):
    scope = _scope(tmp_path)
    first_backend = AtlasSessionBackend()
    first = first_backend.open(scope)
    first.sessions.create_session("sess-durable", "cli")

    second_backend = AtlasSessionBackend()
    second = second_backend.open(scope)
    try:
        assert first.serves_same_store(second) is True
        assert second.serves_same_store(first) is True
        assert second.sessions.get_session("sess-durable") is not None
    finally:
        second_backend.close()

    first_backend.close()
    third_backend = AtlasSessionBackend()
    third = third_backend.open(scope)
    try:
        reopened = third.sessions.get_session("sess-durable")
        assert reopened is not None and reopened["id"] == "sess-durable"
        assert first.serves_same_store(third) is False, "a closed handle serves no store"
    finally:
        third_backend.close()


def test_serves_same_store_is_false_after_an_out_of_band_replacement(tmp_path):
    scope = _scope(tmp_path)
    backend = AtlasSessionBackend()
    store = backend.open(scope)
    store.sessions.create_session("sess-replaced", "cli")
    # Close the concrete store but keep the contract handle open, so replacement detection
    # itself (not the closed-handle rule) decides the answer.
    store.session_db.close()
    _drop_sidecars(scope.db_path)
    snapshot = tmp_path / "state-copy.db"
    shutil.copyfile(scope.db_path, snapshot)
    os.replace(snapshot, scope.db_path)

    reopened_backend = AtlasSessionBackend()
    reopened = reopened_backend.open(scope)
    try:
        assert reopened.sessions.get_session("sess-replaced") is not None
        assert store.serves_same_store(reopened) is False, "the file was replaced under the older handle"
        assert reopened.serves_same_store(store) is False
    finally:
        reopened_backend.close()
        backend.close()


def test_health_report_and_unsupported_admin_door(tmp_path):
    scope = _scope(tmp_path)
    backend = AtlasSessionBackend()
    store = backend.open(scope)
    try:
        report = store.health.report()
        assert report.state is StorageState.OK
        assert report.detail is None
        assert report.healthy is True
        assert report.db_path == str(scope.db_path)
        assert isinstance(report.repositories, tuple)
        assert "sessions" in report.repositories
        assert "admin" not in report.repositories, "physical_admin is not declared by this backend"
        with pytest.raises(CapabilityUnsupported) as caught:
            store.admin.stats()
        assert caught.value.capability == "physical_admin"
    finally:
        backend.close()


def test_aio_facade_runs_the_same_sync_verbs(tmp_path):
    scope = _scope(tmp_path)
    backend = AtlasSessionBackend()
    store = backend.open(scope)
    try:
        store.sessions.create_session("sess-aio", "cli")
        row = asyncio.run(store.aio.sessions.get_session("sess-aio"))
        assert row is not None and row["id"] == "sess-aio"
        assert asyncio.run(store.aio.sessions.session_count()) == 1
        assert store.aio.capabilities is store.capabilities
        other_backend = AtlasSessionBackend()
        other = other_backend.open(scope)
        try:
            assert asyncio.run(store.aio.serves_same_store(other)) is True
        finally:
            other_backend.close()
    finally:
        backend.close()


def test_backend_refuses_after_close(tmp_path):
    backend = AtlasSessionBackend()
    backend.close()
    with pytest.raises(BackendUnavailable):
        backend.open(_scope(tmp_path))


def test_a_closed_handle_refuses_further_verbs(tmp_path):
    backend = AtlasSessionBackend()
    store = backend.open(_scope(tmp_path))
    store.sessions.create_session("sess-closed", "cli")
    store.close()
    try:
        with pytest.raises(BackendUnavailable):
            store.sessions.get_session("sess-closed")
    finally:
        backend.close()