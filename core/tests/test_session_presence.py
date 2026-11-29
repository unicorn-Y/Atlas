"""Session runtime presence: registration, conflicts, stale takeover, removal."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from atlas.engine import session_presence
from atlas.engine.session_presence import (
    SessionPresenceConflictError,
    list_session_presence,
    read_session_presence,
    register_session_presence,
    unregister_session_presence,
)

pytestmark = pytest.mark.unit


def test_register_read_list_and_unregister(tmp_path: Path) -> None:
    record = register_session_presence(
        tmp_path, "conv-a", workspace="C:/work/one", generation=3,
    )
    assert record["pid"] == os.getpid()
    assert record["generation"] == 3
    read = read_session_presence(tmp_path, "conv-a")
    assert read is not None and read["state"] == "ready" and not read["stale"]
    assert [item["session_id"] for item in list_session_presence(tmp_path)] == ["conv-a"]

    assert unregister_session_presence(tmp_path, "conv-a") is True
    assert read_session_presence(tmp_path, "conv-a") is None
    assert unregister_session_presence(tmp_path, "conv-a") is False


def test_live_workspace_conflict_is_reported(tmp_path: Path) -> None:
    register_session_presence(tmp_path, "conv-a", workspace="C:/shared")
    with pytest.raises(SessionPresenceConflictError) as error:
        register_session_presence(tmp_path, "conv-b", workspace="C:/shared")
    assert error.value.owner == "conv-a"
    assert error.value.owner_pid == os.getpid()
    # Re-registering the same session is idempotent.
    again = register_session_presence(tmp_path, "conv-a", workspace="C:/shared")
    assert again["session_id"] == "conv-a"


def test_dead_owner_is_stale_and_can_be_taken_over(tmp_path: Path) -> None:
    register_session_presence(tmp_path, "dead", workspace="C:/shared", pid=999_999_999)
    register_session_presence(tmp_path, "alive", workspace="C:/shared")
    assert read_session_presence(tmp_path, "dead")["stale"] is True
    assert [item["session_id"] for item in list_session_presence(tmp_path, include_stale=False)] == ["alive"]


def test_restart_replaces_same_session_record(tmp_path: Path) -> None:
    first = register_session_presence(tmp_path, "conv", workspace="C:/w", generation=1)
    second = register_session_presence(tmp_path, "conv", workspace="C:/w", generation=2, state="starting")
    assert second["generation"] == 2 and second["state"] == "starting"
    assert first["started_at"] <= second["started_at"]


def test_cleanup_removes_stale_records(tmp_path: Path) -> None:
    register_session_presence(tmp_path, "dead", workspace="C:/dead", pid=999_999_999)
    assert session_presence.cleanup_stale_presence(tmp_path) >= 1
    assert read_session_presence(tmp_path, "dead") is None