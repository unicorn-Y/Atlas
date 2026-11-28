"""Durable ``hook.ran`` journal: whitelist, idempotency, and failure isolation.

The live hook event is the renderer's streaming source; the session journal is
what a reopened conversation reads. These tests pin the two properties that
make the journal safe to keep: only the render-facing whitelist is written
(never output, stderr, commands or paths), and a hook can never fail a turn.
"""

from __future__ import annotations

import json

import pytest

from atlas.engine import session_sync
from atlas.engine.state.atlas_state import SessionDB
from atlas.runtime import hook_history
from atlas.runtime import hooks as runtime_hooks

pytestmark = pytest.mark.unit

_WHITELIST = {
    "event", "name", "sourceKind", "status",
    "duration_ms", "exit_code", "run_id", "turn_id",
}


@pytest.fixture(autouse=True)
def _fresh_idempotency_cache():
    hook_history._reset_idempotency_cache()
    yield
    hook_history._reset_idempotency_cache()


def _journal(home, conversation_id: str) -> list[dict]:
    with SessionDB(db_path=home / "engine" / "state.db") as db:
        return [
            row for row in db.list_session_events(conversation_id)
            if row["event_type"] == "hook.ran"
        ]


def test_records_only_whitelisted_fields_and_redacts_payload_secrets(tmp_path):
    payload = {
        "hook_id": "lint-check", "name": "lint-check", "event": "PostToolUse",
        "source": "claude:project:C:\\Users\\me\\.claude\\settings.json",
        "status": "failed", "exit_code": 1, "duration_ms": 1250.4,
        "run_id": "run-1", "turn_id": "turn-1",
        "output": "SECRET_STDOUT", "stderr": "SECRET_STDERR",
        "command": "rm -rf C:\\secret", "path": "C:\\secret\\hook.py",
        "parameters": {"command": "SECRET_TOOL_INPUT"},
        "result": "SECRET_TOOL_RESULT", "trust_state": "approved",
    }

    assert hook_history.record_hook_run(tmp_path, "conv-1", "run-1", payload) is True

    rows = _journal(tmp_path, "conv-1")
    assert len(rows) == 1
    stored = rows[0]["payload"]
    assert set(stored) == _WHITELIST
    assert stored == {
        "event": "PostToolUse", "name": "lint-check", "sourceKind": "project",
        "status": "failed", "duration_ms": 1250.4, "exit_code": 1,
        "run_id": "run-1", "turn_id": "turn-1",
    }
    serialized = json.dumps(stored, ensure_ascii=False)
    for secret in (
        "SECRET_STDOUT", "SECRET_STDERR", "SECRET_TOOL_INPUT",
        "SECRET_TOOL_RESULT", "rm -rf", "C:\\secret", "settings.json",
    ):
        assert secret not in serialized


def test_path_bearing_name_is_dropped_instead_of_persisted(tmp_path):
    assert hook_history.record_hook_run(tmp_path, "conv-path", "run-1", {
        "event": "Stop", "name": "C:\\secret\\hook.py",
        "hook_id": "C:/secret/other-hook", "exit_code": 0,
    }) is True

    stored = _journal(tmp_path, "conv-path")[0]["payload"]
    assert "name" not in stored
    assert "secret" not in json.dumps(stored).lower()


def test_turn_id_falls_back_to_run_id_and_status_derives_from_exit_code(tmp_path):
    assert hook_history.record_hook_run(tmp_path, "conv-status", "run-9", {
        "event": "PreToolUse", "exit_code": 2, "duration_ms": 7,
    }) is True

    stored = _journal(tmp_path, "conv-status")[0]["payload"]
    assert stored["status"] == "blocked"
    assert stored["turn_id"] == "run-9"


def test_same_run_hook_attempt_is_written_once_but_new_attempts_are_new_rows(
    tmp_path, monkeypatch,
):
    calls: list[tuple] = []

    def fake_append(home, conversation_id, event_type, payload):
        calls.append((home, conversation_id, event_type, dict(payload)))
        return len(calls)

    monkeypatch.setattr(session_sync, "append_session_event", fake_append)
    payload = {
        "hook_id": "hook-a", "attempt": 1, "event": "PostToolUse",
        "exit_code": 0, "run_id": "run-1", "parameters": {"path": "a.txt"},
    }

    assert hook_history.record_hook_run(tmp_path, "conv-idem", "run-1", payload) is True
    assert hook_history.record_hook_run(tmp_path, "conv-idem", "run-1", payload) is False
    assert len(calls) == 1
    home, conversation_id, event_type, stored = calls[0]
    assert home == tmp_path / "engine"
    assert conversation_id == "conv-idem"
    assert event_type == "hook.ran"
    assert set(stored) <= _WHITELIST
    assert stored["event"] == "PostToolUse" and stored["run_id"] == "run-1"

    assert hook_history.record_hook_run(
        tmp_path, "conv-idem", "run-1", {**payload, "attempt": 2},
    ) is True
    assert len(calls) == 2

    # A distinct tool invocation is a distinct execution even at the same attempt.
    assert hook_history.record_hook_run(
        tmp_path, "conv-idem", "run-1", {**payload, "parameters": {"path": "b.txt"}},
    ) is True
    assert len(calls) == 3


def test_append_failure_is_swallowed_and_not_retained_in_the_dedupe_cache(
    tmp_path, monkeypatch,
):
    attempts: list[int] = []

    def boom(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("session store unavailable")

    monkeypatch.setattr(session_sync, "append_session_event", boom)
    payload = {
        "hook_id": "hook-doomed", "event": "PostToolUse",
        "exit_code": 0, "run_id": "run-1", "parameters": {"path": "a.txt"},
    }

    assert hook_history.record_hook_run(tmp_path, "conv-boom", "run-1", payload) is False
    # The failed append released its identity: a retry may succeed.
    assert hook_history.record_hook_run(tmp_path, "conv-boom", "run-1", payload) is False
    assert len(attempts) == 2


def test_skips_sessions_without_conversation_identity(tmp_path, monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(
        session_sync, "append_session_event",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    assert hook_history.record_hook_run(tmp_path, "", "run-1", {
        "event": "Stop", "exit_code": 0,
    }) is False
    assert hook_history.record_hook_run(tmp_path, "   ", "run-1", {
        "event": "Stop", "exit_code": 0,
    }) is False
    assert calls == []


async def test_execute_claude_hooks_journals_next_to_the_live_event(
    tmp_path, monkeypatch,
):
    async def fake_run_command(spec, input_data, *, cwd, plugin_root):
        return 0, "SECRET_STDOUT", "SECRET_STDERR"

    monkeypatch.setattr(runtime_hooks, "_run_command", fake_run_command)
    emitted: list[tuple[str, dict]] = []

    async def emit(name, data):
        emitted.append((name, dict(data)))

    group = {
        "id": "claude-test-group", "event": "PostToolUse", "matcher": None,
        "source": "claude:project:C:\\secret\\settings.json",
        "hooks": [{"type": "command", "command": "SECRET_COMMAND"}],
    }

    await runtime_hooks.execute_claude_hooks(
        [group], "PostToolUse",
        {
            "session_id": "conv-wire", "conversation_id": "conv-wire",
            "run_id": "run-wire", "tool_name": "read_file",
            "parameters": {"path": "a.txt"},
        },
        emit=emit, home=tmp_path,
    )

    assert [name for name, _data in emitted] == ["hook.ran"]
    # The live event keeps its existing shape (the UI never renders these, but
    # the hook runtime contract and tests depend on them).
    assert emitted[0][1]["output"] == "SECRET_STDOUT"

    rows = _journal(tmp_path, "conv-wire")
    assert len(rows) == 1
    stored = rows[0]["payload"]
    assert set(stored) == _WHITELIST
    assert stored["sourceKind"] == "project"
    assert stored["event"] == "PostToolUse"
    assert stored["run_id"] == "run-wire"
    serialized = json.dumps(stored)
    assert "SECRET_STDOUT" not in serialized
    assert "SECRET_STDERR" not in serialized
    assert "SECRET_COMMAND" not in serialized


async def test_configuration_test_does_not_write_history(tmp_path, monkeypatch):
    async def fake_run_command(spec, input_data, *, cwd, plugin_root):
        return 0, "", ""

    monkeypatch.setattr(runtime_hooks, "_run_command", fake_run_command)
    group = {
        "id": "claude-test-group", "event": "PostToolUse",
        "source": "claude:user:C:\\secret\\settings.json",
        "hooks": [{"type": "command", "command": "echo ok"}],
    }

    await runtime_hooks.execute_claude_hooks(
        [group], "PostToolUse",
        {"session_id": "example-session", "conversation_id": "example-conversation"},
        emit=None, home=tmp_path,
    )

    assert _journal(tmp_path, "example-conversation") == []
