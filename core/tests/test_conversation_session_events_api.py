"""`GET /api/conversations/{id}/session-events` projection for hook history."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from atlas.api.conversations_router import get_conversation_session_events
from atlas.engine import session_sync

pytestmark = pytest.mark.unit

_WHITELIST = {
    "event", "name", "sourceKind", "status",
    "duration_ms", "exit_code", "run_id", "turn_id",
}


class _Memory:
    def __init__(self, conversation: dict | None):
        self.conversation = conversation

    async def get_conversation(self, conversation_id: str):
        return self.conversation


def _services(conversation: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(memory=_Memory(conversation or {"id": "conv-1"}))


def _append(home, payload: dict) -> None:
    session_sync.append_session_event(home / "engine", "conv-1", "hook.ran", payload)


async def test_returns_latest_whitelisted_hook_events_up_to_limit(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    _append(tmp_path, {
        "event": "SessionStart", "name": "boot", "sourceKind": "user",
        "status": "success", "duration_ms": 12, "run_id": "run-1", "turn_id": "run-1",
    })
    _append(tmp_path, {
        "event": "PreToolUse", "sourceKind": "project", "status": "failed",
        "exit_code": 1, "run_id": "run-2", "turn_id": "run-2",
        # A dirty legacy/foreign row must not leak through the projection.
        "output": "SECRET_STDOUT", "stderr": "SECRET_STDERR",
        "command": "rm -rf C:\\secret", "path": "C:\\secret\\hook.py",
    })
    _append(tmp_path, {
        "event": "Stop", "sourceKind": "plugin", "status": "blocked",
        "exit_code": 2, "run_id": "run-3", "turn_id": "run-3",
    })

    rows = await get_conversation_session_events(
        _services(), "conv-1", kind="hook.ran", limit=2,
    )

    assert [row["payload"]["run_id"] for row in rows] == ["run-2", "run-3"]
    for row in rows:
        assert row["event_type"] == "hook.ran"
        assert set(row["payload"]) <= _WHITELIST
    serialized = str(rows)
    for secret in ("SECRET_STDOUT", "SECRET_STDERR", "rm -rf", "C:\\secret", "hook.py"):
        assert secret not in serialized


async def test_limit_one_returns_the_newest_execution(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    for run_id in ("run-1", "run-2"):
        _append(tmp_path, {"event": "Stop", "run_id": run_id, "exit_code": 0})

    rows = await get_conversation_session_events(
        _services(), "conv-1", kind="hook.ran", limit=1,
    )
    assert len(rows) == 1
    assert rows[0]["payload"]["run_id"] == "run-2"


async def test_missing_conversation_is_404(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    with pytest.raises(HTTPException) as error:
        await get_conversation_session_events(
            SimpleNamespace(memory=_Memory(None)), "gone", kind="hook.ran", limit=10,
        )
    assert error.value.status_code == 404


async def test_unknown_kind_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    with pytest.raises(HTTPException) as error:
        await get_conversation_session_events(
            _services(), "conv-1", kind="message/append", limit=10,
        )
    assert error.value.status_code == 422


async def test_absent_state_db_is_an_empty_page(tmp_path, monkeypatch):
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    assert await get_conversation_session_events(
        _services(), "conv-1", kind="hook.ran", limit=10,
    ) == []
