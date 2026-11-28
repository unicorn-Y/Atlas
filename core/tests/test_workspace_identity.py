"""Workspace identity: the shared normalizer and its cross-record propagation.

The normalizer must agree with :mod:`atlas.task_index.repo` (same workspace →
same key everywhere). The propagation tests cover the three record families
that only had a raw ``workspace`` before: automations, persistent agents and
idle tasks, including their HTTP projections and the idle-task SQLite
migration.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tomllib
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from atlas.api import agent_router
from atlas.api import automation_router as automation_router_module
from atlas.api import integrations_router
from atlas.api.app_services import AppServices
from atlas.automation.store import AutomationStore, normalize_record
from atlas.background_tasks import IdleTaskQueue
from atlas.persistent_agents import PersistentAgentService
from atlas.persistent_agents.store import PersistentAgentStore
from atlas.task_artifacts import TomlRecordStore
from atlas.task_index.repo import workspace_identity_for, workspace_key_for
from atlas.workspace_identity import (
    IDENTITY_LIMIT,
    NO_WORKSPACE_IDENTITY,
    normalize_workspace,
    workspace_fields,
    workspace_identity,
    workspace_key,
)

# ---------------------------------------------------------------------------
# shared normalizer
# ---------------------------------------------------------------------------


def test_normalize_local_path_is_realpath_forward_slash_and_platform_case(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "Repo"
    repo.mkdir()
    dotted = str(repo / "sub" / "..")
    assert normalize_workspace(dotted) == normalize_workspace(str(repo))
    assert "\\" not in normalize_workspace(str(repo))
    if os.name == "nt":
        # The same directory spelled in another case is one scope on Windows.
        assert normalize_workspace(str(repo).upper()) == normalize_workspace(str(repo))
        assert workspace_key(str(repo).upper()) == workspace_key(str(repo))


def test_workspace_key_is_task_index_compatible() -> None:
    for value in ("C:/Users/example/../example/repo", "ssh://user@Host:2222/a/../b?q=1"):
        assert workspace_key(value) == workspace_key_for(value)
        assert len(workspace_key(value)) == 64
    # The readable identity matches the index for a real workspace; only the
    # absent-workspace sentinel differs ("no-workspace" vs "").
    assert workspace_identity("ssh://user@Host/a/../b") == workspace_identity_for(
        "ssh://user@Host/a/../b"
    )
    assert workspace_key("ssh://user@Host:2222/a/../b?q=1") == hashlib.sha256(
        normalize_workspace("ssh://user@Host:2222/a/../b?q=1").encode("utf-8")
    ).hexdigest()


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            "SSH://User:secret@EXAMPLE.com:2222/a/../b/?x=1#fragment",
            "ssh://User@example.com:2222/b?x=1",
        ),
        (
            "wsl://Ubuntu/opt/../home/dev?profile=work",
            "wsl://ubuntu/home/dev?profile=work",
        ),
        (
            "docker://Registry.LOCAL:5000/app/./svc/",
            "docker://registry.local:5000/app/svc",
        ),
    ],
)
def test_remote_workspace_normalization(raw: str, expected: str) -> None:
    normalized = normalize_workspace(raw)
    assert normalized == expected
    assert "secret" not in normalized
    assert workspace_identity(raw) == expected


def test_no_workspace_yields_empty_key_and_sentinel_identity() -> None:
    for value in (None, "", "   "):
        assert normalize_workspace(value) == ""
        assert workspace_key(value) == ""
        assert workspace_identity(value) == NO_WORKSPACE_IDENTITY
    assert workspace_fields("") == {
        "workspace_key": "",
        "workspace_identity": NO_WORKSPACE_IDENTITY,
    }


def test_workspace_identity_is_truncated_readably() -> None:
    long_remote = "ssh://host/" + "a" * (IDENTITY_LIMIT + 100)
    identity = workspace_identity(long_remote)
    assert len(identity) == IDENTITY_LIMIT
    assert identity.startswith("ssh://host/")
    assert workspace_key(long_remote)  # the key still covers the full value


# ---------------------------------------------------------------------------
# automations
# ---------------------------------------------------------------------------


def _automation(automation_id: str, *, base_directory: str = "", **payload: Any) -> dict[str, Any]:
    return normalize_record(
        {
            "id": automation_id,
            "name": automation_id,
            "enabled": False,
            "trigger": {"kind": "interval", "every_seconds": 3600},
            "payload": {"kind": "agent_turn", "base_directory": base_directory, **payload},
        }
    )


def test_automation_record_derives_workspace_from_base_directory(tmp_path: Path) -> None:
    record = _automation("digest", base_directory=str(tmp_path))
    assert record["workspace_key"] == workspace_key(str(tmp_path))
    assert record["workspace_identity"] == workspace_identity(str(tmp_path))


def test_automation_worktree_fallback_and_base_directory_priority(tmp_path: Path) -> None:
    base = tmp_path / "base"
    worktree = tmp_path / "worktree"
    fallback = _automation("wt-only", worktree_path=str(worktree))
    assert fallback["workspace_key"] == workspace_key(str(worktree))
    preferred = _automation("both", base_directory=str(base), worktree_path=str(worktree))
    assert preferred["workspace_key"] == workspace_key(str(base))


def test_automation_without_workspace_uses_sentinel_identity() -> None:
    record = _automation("nospace")
    assert record["workspace_key"] == ""
    assert record["workspace_identity"] == NO_WORKSPACE_IDENTITY


def test_automation_store_backfills_pre_field_toml(tmp_path: Path) -> None:
    path = tmp_path / "automations.toml"
    path.write_text(
        "[automations.legacy]\n"
        'id = "legacy"\n'
        'name = "旧记录"\n'
        "\n"
        "[automations.legacy.payload]\n"
        'kind = "agent_turn"\n'
        f"base_directory = '{tmp_path.as_posix()}'\n"
        "\n"
        "[automations.legacy-nospace]\n"
        'id = "legacy-nospace"\n'
        'name = "无工作区"\n',
        encoding="utf-8",
    )
    store = AutomationStore(path)

    legacy = store.get("legacy")
    assert legacy is not None
    assert legacy["workspace_key"] == workspace_key(str(tmp_path))
    assert legacy["workspace_identity"] == workspace_identity(str(tmp_path))
    nospace = store.get("legacy-nospace")
    assert nospace is not None
    assert nospace["workspace_key"] == ""
    assert nospace["workspace_identity"] == NO_WORKSPACE_IDENTITY

    # A normal update persists the projected fields without disturbing the rest.
    saved = store.put({**legacy, "name": "改名"})
    assert saved["workspace_key"] == workspace_key(str(tmp_path))
    parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    assert parsed["automations"]["legacy"]["workspace_key"] == workspace_key(str(tmp_path))
    assert parsed["automations"]["legacy"]["name"] == "改名"


def test_automation_store_rederives_when_base_directory_changes(tmp_path: Path) -> None:
    store = AutomationStore(tmp_path / "automations.toml")
    first = store.put(_automation("move", base_directory=str(tmp_path / "one")))
    second = store.put({
        **first,
        "payload": {**first["payload"], "base_directory": str(tmp_path / "two")},
    })
    assert second["workspace_key"] == workspace_key(str(tmp_path / "two"))
    assert store.get("move")["workspace_key"] == workspace_key(str(tmp_path / "two"))

    cleared = store.put({
        **second,
        "payload": {**second["payload"], "base_directory": ""},
    })
    assert cleared["workspace_key"] == ""
    assert cleared["workspace_identity"] == NO_WORKSPACE_IDENTITY


class _FakeAutomationStore:
    def __init__(self, records: dict[str, dict[str, Any]]) -> None:
        self._records = records

    def list(self) -> list[dict[str, Any]]:
        return [normalize_record(record) for record in self._records.values()]

    def get(self, automation_id: str) -> dict[str, Any] | None:
        raw = self._records.get(automation_id)
        return normalize_record(raw) if raw is not None else None

    @staticmethod
    def max_automations() -> int:
        return 20


class _FakeAutomationEngine:
    started = True

    def __init__(self, records: dict[str, dict[str, Any]], run_workspace: str) -> None:
        self.store = _FakeAutomationStore(records)
        self._run_workspace = run_workspace

    async def get_runs(self, automation_id: str, limit: int = 20) -> list[dict[str, Any]]:
        return [
            {"run_id": "run-with-workspace", "result": {"workspace": self._run_workspace}},
            {"run_id": "run-without-workspace"},
        ][:limit]


def test_automation_api_exposes_fields_and_filters_by_workspace_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = _automation("alpha", base_directory=str(tmp_path / "alpha"))
    second = _automation("beta", base_directory=str(tmp_path / "beta"))
    engine = _FakeAutomationEngine(
        {"alpha": first, "beta": second}, run_workspace=str(tmp_path / "run"),
    )
    monkeypatch.setattr(automation_router_module, "get_automation_engine", lambda: engine)

    app = FastAPI()
    app.include_router(automation_router_module.automation_router)
    with TestClient(app) as client:
        listed = client.get("/api/automations").json()["automations"]
        assert {item["workspace_key"] for item in listed} == {
            first["workspace_key"], second["workspace_key"],
        }
        for item in listed:
            assert item["workspace_identity"]

        filtered = client.get(
            "/api/automations", params={"workspace_key": second["workspace_key"]},
        ).json()["automations"]
        assert [item["id"] for item in filtered] == ["beta"]

        detail = client.get("/api/automations/beta").json()["automation"]
        assert detail["workspace_key"] == second["workspace_key"]
        assert detail["workspace_identity"] == second["workspace_identity"]

        runs = client.get("/api/automations/beta/runs").json()["runs"]
        assert runs[0]["result"]["workspace"] == str(tmp_path / "run")
        assert runs[0]["workspace_key"] == workspace_key(str(tmp_path / "run"))
        assert runs[1]["workspace_key"] == second["workspace_key"]
        assert runs[1]["workspace_identity"] == second["workspace_identity"]


# ---------------------------------------------------------------------------
# persistent agents
# ---------------------------------------------------------------------------


def _agent_service(tmp_path: Path) -> PersistentAgentService:
    return PersistentAgentService(store=PersistentAgentStore(tmp_path))


def test_persistent_agent_derives_fields_from_agent_workspace(tmp_path: Path) -> None:
    service = _agent_service(tmp_path)
    created = service.create({
        "name": "值班助手",
        "agent": {"workspace": str(tmp_path)},
    })
    assert created["workspace_key"] == workspace_key(str(tmp_path))
    assert created["workspace_identity"] == workspace_identity(str(tmp_path))
    loaded = service.get(created["id"])
    assert loaded is not None
    assert loaded["workspace_key"] == created["workspace_key"]
    assert loaded["workspace_identity"] == created["workspace_identity"]
    # The raw agent field keeps its existing meaning and value.
    assert loaded["agent"]["workspace"] == str(tmp_path)


def test_persistent_agent_derives_fields_from_channel_binding(tmp_path: Path) -> None:
    service = _agent_service(tmp_path)
    created = service.create({
        "name": "频道代理",
        "agent": {
            "workspace": "",
            "channels": [{
                "channel": "telegram", "target": "42", "account": "",
                "workspace": str(tmp_path),
            }],
        },
    })
    assert created["workspace_key"] == workspace_key(str(tmp_path))
    assert service.list_channels(created["id"])[0]["workspace"] == str(tmp_path)
    assert service.get(created["id"])["workspace_identity"] == workspace_identity(
        str(tmp_path)
    )


def test_persistent_agent_api_returns_fields_for_legacy_record(tmp_path: Path) -> None:
    # Write through the plain record store to simulate a TOML profile written
    # before the workspace fields existed (no validation, no derived fields).
    TomlRecordStore(tmp_path, "profiles").put({
        "id": "legacy-agent",
        "name": "旧代理",
        "kind": "persistent",
        "agent": {"workspace": str(tmp_path)},
    })
    service = _agent_service(tmp_path)

    loaded = service.get("legacy-agent")
    assert loaded is not None
    assert loaded["workspace_key"] == workspace_key(str(tmp_path))
    assert loaded["workspace_identity"] == workspace_identity(str(tmp_path))

    app = FastAPI()
    app.state.services = AppServices(persistent_agents=service)
    app.include_router(agent_router.router)
    with TestClient(app) as client:
        detail = client.get("/api/agents/legacy-agent").json()
        assert detail["workspace_key"] == workspace_key(str(tmp_path))
        listed = client.get("/api/agents").json()["agents"]
        assert [item["id"] for item in listed] == ["legacy-agent"]
        assert listed[0]["workspace_identity"] == workspace_identity(str(tmp_path))


def test_persistent_agent_channel_post_carries_workspace(tmp_path: Path) -> None:
    service = _agent_service(tmp_path)
    record = service.create({"name": "频道代理", "agent": {"workspace": ""}})
    app = FastAPI()
    app.state.services = AppServices(persistent_agents=service)
    app.include_router(agent_router.router)
    with TestClient(app) as client:
        response = client.post(
            f"/api/agents/{record['id']}/channels",
            json={"channel": "slack", "target": "ops", "workspace": str(tmp_path)},
        )
        assert response.status_code == 201
        assert response.json()["channels"][-1]["workspace"] == str(tmp_path)
        detail = client.get(f"/api/agents/{record['id']}").json()
        assert detail["workspace_key"] == workspace_key(str(tmp_path))


def test_roles_stay_scopeless(tmp_path: Path) -> None:
    service = _agent_service(tmp_path)
    for role in service.list_agents(include_roles=True):
        if role["id"] in {"default", "architect", "reviewer"}:
            assert role["workspace_key"] == ""
            assert role["workspace_identity"] == NO_WORKSPACE_IDENTITY


# ---------------------------------------------------------------------------
# idle tasks (offpeak)
# ---------------------------------------------------------------------------


@pytest.fixture
def idle_queue(tmp_path: Path) -> IdleTaskQueue:
    return IdleTaskQueue(tmp_path / "idle-tasks.db")


def test_idle_task_add_derives_and_list_returns_fields(idle_queue: IdleTaskQueue, tmp_path: Path) -> None:
    created = idle_queue.add("t1", "summarize", str(tmp_path))
    assert created["workspace_key"] == workspace_key(str(tmp_path))
    assert created["workspace_identity"] == workspace_identity(str(tmp_path))
    assert idle_queue.list()[0]["workspace_identity"] == workspace_identity(str(tmp_path))

    nospace = idle_queue.add("t2", "noop")
    assert nospace["workspace_key"] == ""
    assert nospace["workspace_identity"] == NO_WORKSPACE_IDENTITY


def test_idle_task_legacy_table_gains_and_backfills_workspace_columns(tmp_path: Path) -> None:
    path = tmp_path / "legacy-idle.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE idle_tasks (id TEXT PRIMARY KEY, prompt TEXT NOT NULL, "
            "workspace TEXT NOT NULL DEFAULT '', position INTEGER NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'queued', run_id TEXT NOT NULL DEFAULT '', "
            "run_now INTEGER NOT NULL DEFAULT 0, execution_model TEXT NOT NULL DEFAULT '', "
            "execution_reasoning_effort TEXT NOT NULL DEFAULT '', "
            "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)",
        )
        db.execute(
            "INSERT INTO idle_tasks(id,prompt,workspace,position) VALUES('legacy','old',?,1)",
            (str(tmp_path),),
        )
        db.execute("INSERT INTO idle_tasks(id,prompt,workspace,position) VALUES('blank','old','',2)")

    queue = IdleTaskQueue(path)
    columns = {
        row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(idle_tasks)")
    }
    assert {"workspace_key", "workspace_identity"} <= columns
    legacy = queue.get("legacy")
    assert legacy["workspace_key"] == workspace_key(str(tmp_path))
    assert legacy["workspace_identity"] == workspace_identity(str(tmp_path))
    assert queue.get("blank")["workspace_identity"] == NO_WORKSPACE_IDENTITY

    # Re-opening an already migrated database is a no-op, not an error.
    IdleTaskQueue(path)


def test_idle_task_resume_rederives_blank_workspace_fields(tmp_path: Path) -> None:
    path = tmp_path / "idle-tasks.db"
    queue = IdleTaskQueue(path)
    queue.add("t1", "summarize", str(tmp_path))
    queue.claim_next()
    queue.attach_run("t1", "run-1")
    queue.mark_paused("t1", "run-1")
    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE idle_tasks SET workspace_key='',workspace_identity='' WHERE id='t1'",
        )

    resumed = queue.mark_running("t1", "run-1", reset_timer=True)
    assert resumed["status"] == "running"
    assert resumed["workspace_key"] == workspace_key(str(tmp_path))
    assert resumed["workspace_identity"] == workspace_identity(str(tmp_path))


def test_idle_task_api_list_returns_workspace_fields(
    idle_queue: IdleTaskQueue, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    idle_queue.add("t1", "summarize", str(tmp_path))
    monkeypatch.setattr(integrations_router, "_idle_queue", lambda: idle_queue)
    app = FastAPI()
    app.include_router(integrations_router.router)
    with TestClient(app) as client:
        tasks = client.get("/api/idle-tasks").json()["tasks"]
    assert tasks[0]["workspace_key"] == workspace_key(str(tmp_path))
    assert tasks[0]["workspace_identity"] == workspace_identity(str(tmp_path))