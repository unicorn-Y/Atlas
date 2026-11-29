"""Task-index consumer fields mirror the ZCode task metadata surface."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.task_index.repo import TaskIndexRepo
from atlas.task_index.sync import sync_task_index
from atlas.api.service_registry import ServiceRegistry
from atlas.task_index.repo import SERVICE_NAME

pytestmark = pytest.mark.unit


def _repo(tmp_path: Path) -> TaskIndexRepo:
    return TaskIndexRepo(tmp_path / "task-index.db")


def test_upsert_and_list_expose_consumer_fields(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task(
        "task-1",
        title="Indexed",
        workspace=str(tmp_path),
        provider="anthropic",
        mode="guarded",
        model="claude-sonnet",
        migration_source="zcode",
        forked_from_task_id="parent-1",
        task_status="running",
        root_path=str(tmp_path),
        worktree_root=str(tmp_path / "wt"),
        cron_automation_id="cron-1",
        off_peak_task_id="off-1",
    )
    item = repo.list_tasks()["items"][0]
    assert item["provider"] == "anthropic"
    assert item["mode"] == "guarded"
    assert item["model"] == "claude-sonnet"
    assert item["migration_source"] == "zcode"
    assert item["forked_from_task_id"] == "parent-1"
    assert item["task_status"] == "running"
    assert item["root_path"] == str(tmp_path)
    assert item["worktree_root"] == str(tmp_path / "wt")
    assert item["cron_automation_id"] == "cron-1"
    assert item["off_peak_task_id"] == "off-1"


def test_partial_upsert_preserves_consumer_fields(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.upsert_task("task-1", provider="openai", mode="auto", task_status="running")
    repo.upsert_task("task-1", title="renamed")
    item = repo.list_tasks()["items"][0]
    assert item["title"] == "renamed"
    assert item["provider"] == "openai"
    assert item["mode"] == "auto"
    assert item["task_status"] == "running"


def test_sync_maps_conversation_metadata(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    registry = ServiceRegistry()
    registry.register(SERVICE_NAME, lambda: repo)
    services = SimpleNamespace(service_registry=registry)
    conversation = {
        "id": "conv-1",
        "title": "Task",
        "workspace": str(tmp_path),
        "worktree_path": str(tmp_path / "worktree"),
        "parent_conversation_id": "conv-parent",
        "permission_mode": "edit",
        "archived": False,
        "metadata": json.dumps({
            "provider": "deepseek",
            "model": "deepseek-v4",
            "migration_source": "zcode",
            "cron_automation_id": "cron-9",
        }),
    }
    assert sync_task_index(services, conversation) is True
    item = repo.list_tasks()["items"][0]
    assert item["provider"] == "deepseek"
    assert item["mode"] == "edit"
    assert item["model"] == "deepseek-v4"
    assert item["migration_source"] == "zcode"
    assert item["forked_from_task_id"] == "conv-parent"
    assert item["task_status"] == "active"
    assert item["worktree_root"] == str(tmp_path / "worktree")
    assert item["cron_automation_id"] == "cron-9"
    filtered = repo.list_tasks(task_status="active", provider="deepseek", mode="edit")
    assert len(filtered["items"]) == 1
    assert repo.list_tasks(provider="other")["items"] == []


def test_existing_old_schema_is_migrated_in_place(tmp_path: Path) -> None:
    database = tmp_path / "task-index.db"
    db = sqlite3.connect(database)
    try:
        db.execute(
            """
            CREATE TABLE task_index (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                workspace_key TEXT NOT NULL DEFAULT '',
                workspace_identity TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                pinned INTEGER NOT NULL DEFAULT 0,
                archived INTEGER NOT NULL DEFAULT 0,
                unread INTEGER NOT NULL DEFAULT 0,
                searchable_text TEXT NOT NULL DEFAULT '',
                preview TEXT NOT NULL DEFAULT '',
                message_count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        db.execute(
            "INSERT INTO task_index (task_id, title, updated_at, created_at) "
            "VALUES ('old', 'old row', '2026-01-01', '2026-01-01')"
        )
        db.commit()
    finally:
        db.close()

    repo = TaskIndexRepo(database)
    item = repo.list_tasks()["items"][0]
    assert item["task_id"] == "old"
    assert item["task_status"] == "active"
    assert item["provider"] == ""
    repo.upsert_task("old", provider="local")
    assert repo.list_tasks()["items"][0]["provider"] == "local"
