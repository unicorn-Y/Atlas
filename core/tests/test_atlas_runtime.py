"""AtlasRuntime -> AtlasKernel bridge on the current production contract.

The fake provider speaks the real OpenAI wire format; the agent, kernel, model
router, session store and event protocol are Atlas objects. Assertions target
the bytes that reached the provider and the events the run path emitted.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.config import AtlasConfig
from atlas.engine.state.atlas_state import SessionDB
from atlas.engine.tool_registry import _translate
from atlas.memory import MemoryStore
from atlas.tools.local_execution import LocalExecutionRuntime
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_atlas_home
from tests.test_engine_model_wiring import _ProviderKeyManager


def _empty_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools_for_llm.return_value = []
    mcp.list_tools.return_value = []
    mcp.tool_count = 0
    return mcp


def _isolate_config(tmp_path, monkeypatch):
    data_root = tmp_path / "atlas-data"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    monkeypatch.setattr("atlas.config.load_user_settings", lambda: {})
    monkeypatch.setattr("atlas.config._config", AtlasConfig({
        "tools": {"servers": {}, "auto_start": []},
        "agent": {"verify_before_stop": False},
        "memory": {"db_path": str(tmp_path / "store.db")},
    }))
    return data_root


def _row(model_id: str, **overrides) -> dict:
    row = {
        "id": model_id, "provider": "atlas-fixture", "atlas_provider": "atlas-fixture",
        "litellm_model": f"openai/{model_id}", "native_model": model_id,
        "max_output_tokens": 256, "context_window": 128000,
    }
    row.update(overrides)
    return row


async def _agent(fake, memory, rows, current="main-model"):
    manager = _ProviderKeyManager(fake.base_url, current=current, rows=rows)
    local = LocalExecutionRuntime()
    agent = AgentOrchestrator(manager, memory, mcp_client=_empty_mcp(), local_execution=local)
    return agent, local, manager


def test_atlas_tool_calls_translate_to_atlas_tools():
    assert _translate("read_file", {"path": "notes.txt"}) == (
        "local_file", {"path": "notes.txt", "action": "read"},
    )
    assert _translate("patch", {
        "path": "notes.txt", "old_string": "old", "new_string": "new",
    }) == ("local_edit", {
        "path": "notes.txt", "old_string": "old", "new_string": "new",
    })
    assert _translate("search_files", {"pattern": "needle", "path": "src"}) == (
        "local_file", {"path": "src", "action": "search", "query": "needle"},
    )
    assert _translate("terminal", {
        "command": "Get-Location", "workdir": "D:/Atlas", "background": True,
    }) == ("local_shell", {
        "command": "Get-Location", "shell": "auto", "cwd": "D:/Atlas",
        "detached": True, "keep_stdin": True, "_atlas_conversation_id": "",
    })
    assert _translate("terminal", {
        "command": "python -i", "workdir": "D:/Atlas", "background": True, "pty": True,
    }) == ("local_shell", {
        "command": "python -i", "shell": "auto", "cwd": "D:/Atlas",
        "detached": True, "keep_stdin": True, "pty": True,
        "_atlas_conversation_id": "",
    })
    assert _translate("process_manage", {"action": "poll", "session_id": "proc-1"}) == (
        "local_process", {
            "action": "status", "execution_id": "proc-1", "_native_poll": True,
            "_atlas_conversation_id": "",
        },
    )
    for source, target in (
        ("list", "list"), ("log", "read"), ("wait", "wait"),
        ("kill", "cancel"), ("write", "write_stdin"),
        ("submit", "submit_stdin"), ("close", "close_stdin"),
        ("handoff", "handoff"),
    ):
        args = {"action": source}
        expected = {"action": target}
        if source != "list":
            args["session_id"] = expected["execution_id"] = "proc-1"
        else:
            expected["execution_id"] = ""
        if source in {"write", "submit", "handoff"}:
            args["data"] = expected["data"] = "answer"
        if source == "log":
            expected["_line_offsets"] = True
        expected["_atlas_conversation_id"] = ""
        assert _translate("process_manage", {
            **args,
        }) == ("local_process", expected)


@pytest.mark.asyncio
async def test_runtime_bridges_thread_callbacks_and_uses_atlas_session_home(tmp_path, monkeypatch):
    data_root = _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([
        ToolCall("todo_list", {"todos": []}),
        Text("reply", chunk_chars=2),
    ]) as fake:
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(
            fake, memory, [_row("main-model", max_output_tokens=1024)],
        )
        try:
            events = [event async for event in agent.run(
                "continue", "conversation-1", model="main-model",
                workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        types = [event.get("type") for event in events]
        for expected in ("chunk", "tool_call", "tool_result", "run_usage", "done"):
            assert expected in types, types
        done = next(event for event in events if event["type"] == "done")
        assert done["model"] == "main-model"
        assert "main-model" in {request["model"] for request in fake.main_requests()}
        # The durable transcript lives in the Atlas engine home, keyed by the
        # real conversation id (not in the faked provider or a temp thread).
        with SessionDB(db_path=home / "state.db") as db:
            transcript = db.get_messages_as_conversation("conversation-1")
        assert transcript[-1]["role"] == "assistant"
        assert transcript[-1]["content"] == "reply"
        assert all("sk-provider-secret" not in repr(event) for event in events)


@pytest.mark.asyncio
async def test_runtime_interrupts_atlas_when_atlas_cancel_is_set(tmp_path, monkeypatch):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([Text("slow answer", chunk_chars=2, delay_per_chunk=0.1)]) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])
        cancel = asyncio.Event()
        started = time.monotonic()
        try:
            events = []
            async for event in agent.run(
                "cancel me", "cancel-session", model="main-model",
                workspace=str(tmp_path), cancel_event=cancel,
            ):
                events.append(event)
                if event.get("type") == "chunk":
                    cancel.set()
        finally:
            await local.shutdown()
            await memory.close()

        assert any(event.get("type") == "cancelled" for event in events)
        assert not any(event.get("type") == "done" for event in events)
        assert time.monotonic() - started < 10


@pytest.mark.asyncio
async def test_runtime_moa_uses_atlas_models_and_fake_reference_consult(tmp_path, monkeypatch):
    data_root = _isolate_config(tmp_path, monkeypatch)
    monkeypatch.setattr("atlas.config._config", AtlasConfig({
        "tools": {"servers": {}, "auto_start": []},
        "agent": {"verify_before_stop": False},
        "memory": {"db_path": str(tmp_path / "store.db")},
        "moa": {"reference_models": ["ref-model"], "max_references": 2},
    }))
    with FakeLLMServer(
        [Text("primary answer")],
        aux=lambda _req: Text("reference says check the migration boundary"),
    ) as fake:
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(
            fake, memory, [_row("main-model"), _row("ref-model")],
        )
        try:
            events = [event async for event in agent.run(
                "review this migration", "moa-session", model="main-model",
                workspace=str(tmp_path), moa=True,
            )]
        finally:
            await local.shutdown()
            await memory.close()

        main_request = fake.main_requests()[-1]
        system_text = " ".join(
            str(item.get("content")) for item in main_request["messages"]
            if item.get("role") == "system"
        )
        assert "Reference model opinions" in system_text
        assert "[ref-model]" in system_text
        assert "reference says check the migration boundary" in system_text
        aux_requests = [r for r in fake.requests if r["kind"] == "aux"]
        assert aux_requests and aux_requests[0]["body"]["model"] == "ref-model"
        assert any(event.get("type") == "done" for event in events)


@pytest.mark.asyncio
async def test_budget_stopped_turn_is_reported_as_failed(tmp_path, monkeypatch):
    """A turn the input-token budget stopped must not look completed (exit 0)."""
    _isolate_config(tmp_path, monkeypatch)
    monkeypatch.setenv("ATLAS_RUN_INPUT_TOKEN_LIMIT", "1")
    monkeypatch.setenv("ATLAS_RUN_BUDGET_ID", f"budget-stop-{tmp_path.name}")
    with FakeLLMServer([Text("must never be sent")]) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])
        try:
            events = [event async for event in agent.run(
                "exceed the budget", "budget-session", model="main-model",
                workspace=str(tmp_path),
            )]
        finally:
            await local.shutdown()
            await memory.close()

        errors = [event for event in events if event.get("type") == "error"]
        assert errors, [event.get("type") for event in events]
        assert "预算" in str(errors[-1].get("detail"))
        assert not any(event.get("type") == "done" for event in events)
        assert fake.main_requests() == []
