"""Project-management projection: device, usage, missing dirs and idle filters."""

from __future__ import annotations

import pytest

from atlas.projects.management import (
    build_project_management_rows,
    project_device,
    summarize_management_rows,
)

pytestmark = pytest.mark.unit

NOW = 1_800_000_000.0


def test_project_device_encodes_local_and_ssh_hosts() -> None:
    assert project_device("C:/work/app") == "local"
    assert project_device("ssh://buildbox/srv/app") == "ssh:buildbox"
    assert project_device("") == "local"


def test_rows_carry_sessions_last_active_and_flags() -> None:
    rows = build_project_management_rows(
        [
            {"project_id": "a", "name": "Alpha", "workspace_path": "C:/work/alpha", "status": "active", "updated_at": "2026-11-01T00:00:00Z"},
            {"project_id": "b", "name": "Beta", "workspace_path": "D:/missing/beta", "status": "archived"},
            {"project_id": "c", "name": "Gamma", "workspace_path": "ssh://box/srv/gamma", "status": "active", "pinned": True},
        ],
        {"a": ["conv-1", "conv-2"], "b": [], "c": ["conv-3"]},
        {
            "conv-1": {"updated_at": "2026-11-01T00:00:00Z"},
            "conv-2": {"updated_at": "2026-11-20T00:00:00Z"},
            "conv-3": {"updated_at": "2025-01-01T00:00:00Z"},
        },
        now=NOW,
        directory_exists=lambda path: path != "D:/missing/beta",
    )
    by_id = {row["project_id"]: row for row in rows}
    assert by_id["a"]["conversation_count"] == 2
    assert by_id["a"]["unused"] is False and by_id["a"]["missing_directory"] is False
    assert by_id["b"]["unused"] is True and by_id["b"]["missing_directory"] is True
    assert by_id["b"]["idle_90d"] is False
    assert by_id["c"]["device"] == "ssh:box" and by_id["c"]["idle_90d"] is True
    # Pinned first, then most recent activity.
    assert [row["project_id"] for row in rows] == ["c", "a", "b"]


def test_summary_counts_filters() -> None:
    summary = summarize_management_rows([
        {"status": "active", "unused": True, "missing_directory": False, "idle_90d": False, "pinned": True},
        {"status": "active", "unused": False, "missing_directory": True, "idle_90d": True, "pinned": False},
        {"status": "archived", "unused": False, "missing_directory": False, "idle_90d": False, "pinned": False},
    ])
    assert summary == {
        "total": 3, "active": 2, "archived": 1, "unused": 1,
        "missing_directory": 1, "idle_90d": 1, "pinned": 1,
    }