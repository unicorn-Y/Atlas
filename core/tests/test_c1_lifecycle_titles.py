"""C1 lifecycle: automatic session titles on the real AgentOrchestrator path.

The provider is the loopback fake; AgentOrchestrator, AtlasKernel, SessionDB,
MemoryStore and the title generator are production objects. Only the provider
and the title-upgrade gate are controlled by the test.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.config import AtlasConfig
from atlas.engine.state.atlas_state import SessionDB
from atlas.memory import MemoryStore
from atlas.tools.local_execution import LocalExecutionRuntime
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, write_atlas_home
from tests.test_engine_model_wiring import _ProviderKeyManager


def _empty_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools_for_llm.return_value = []
    mcp.list_tools.return_value = []
    mcp.tool_count = 0
    return mcp


async def _run_title_turn(
    tmp_path, monkeypatch, *, starting_title="New Conversation",
    delayed_title=False, runtime_events=None, rename_after_run=False,
):
    data_root = tmp_path / "atlas-data"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    monkeypatch.setattr("atlas.config._config", AtlasConfig({
        "tools": {"servers": {}, "auto_start": []},
        "agent": {"verify_before_stop": False},
        "memory": {"db_path": str(tmp_path / "store.db")},
    }))
    # The title generator reads its opt-in switch straight from the Atlas
    # config path (never the engine config or user settings).
    title_config = tmp_path / "config" / "atlas.toml"
    title_config.parent.mkdir(parents=True, exist_ok=True)
    title_config.write_text("[title_generation]\nmodel_upgrade_enabled = true\n", encoding="utf-8")
    monkeypatch.setattr("atlas.config.CONFIG_PATH", title_config)
    # A delayed aux title must land AFTER the main run finished — that is the
    # lifecycle under test — so it waits on an explicit gate the fixture
    # releases once agent.run() has returned (a fixed sleep races the run).
    title_gate = threading.Event()

    def title_response(_request):
        if delayed_title and not title_gate.wait(timeout=15):
            raise RuntimeError("title gate was never released")
        return Text("Generated session title")

    with FakeLLMServer([Text("Session work completed")], aux=title_response) as fake:
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        models = _ProviderKeyManager(fake.base_url, current="parent-model", rows=[{
            "id": "parent-model", "provider": "atlas-fixture",
            "atlas_provider": "atlas-fixture",
            "litellm_model": "openai/parent-model", "native_model": "parent-model",
            "max_output_tokens": 256, "context_window": 128000,
        }])
        memory = MemoryStore(db_path=tmp_path / "atlas-memory.sqlite3")
        await memory.init()
        conversation_id = await memory.create_conversation(starting_title)
        with SessionDB(db_path=home / "state.db") as db:
            db.ensure_session(conversation_id, source="test", model="parent-model")
        local = LocalExecutionRuntime()
        agent = AgentOrchestrator(models, memory, mcp_client=_empty_mcp(), local_execution=local)
        run_finished = False

        async def on_runtime_event(event):
            runtime_events.append({**event, "after_run": run_finished})

        try:
            events = [event async for event in agent.run(
                "Explain the title lifecycle for this conversation", conversation_id,
                workspace=str(tmp_path),
                runtime_event_callback=on_runtime_event if runtime_events is not None else None,
            )]
            run_finished = True
            if delayed_title:
                title_gate.set()
            if rename_after_run:
                await memory.update_conversation_title(
                    conversation_id, "User chosen during title upgrade",
                )
            if delayed_title:
                deadline = asyncio.get_running_loop().time() + 5
                while asyncio.get_running_loop().time() < deadline:
                    current = await memory.get_conversation(conversation_id)
                    if current["title"] == "Generated session title" and runtime_events:
                        break
                    await asyncio.sleep(0.03)
            return events, fake, await memory.get_conversation(conversation_id), memory
        finally:
            if delayed_title:
                title_gate.set()
            await local.shutdown()
            await memory.close()


@pytest.mark.asyncio
async def test_real_atlas_title_callback_updates_atlas_and_exposes_upgrade(tmp_path, monkeypatch):
    events, fake, conversation, _memory = await _run_title_turn(tmp_path, monkeypatch)

    title_events = [event for event in events if event.get("type") == "session.title"]
    assert any(event["title_source"] == "derived" and event["accepted"] for event in title_events)
    assert any(event["title_source"] == "llm" and event["accepted"] for event in title_events)
    assert fake.main_requests() and fake.aux_requests()
    assert conversation["title"] == title_events[-1]["title"]


@pytest.mark.asyncio
async def test_real_atlas_title_callback_preserves_manual_atlas_title(tmp_path, monkeypatch):
    events, _fake, conversation, _memory = await _run_title_turn(
        tmp_path, monkeypatch, starting_title="User chosen title",
    )

    title_events = [event for event in events if event.get("type") == "session.title"]
    assert title_events
    assert not any(event["accepted"] for event in title_events)
    assert conversation["title"] == "User chosen title"


@pytest.mark.asyncio
async def test_late_aux_title_updates_atlas_and_publishes_after_main_run(tmp_path, monkeypatch):
    published = []
    events, fake, conversation, _memory = await _run_title_turn(
        tmp_path, monkeypatch, delayed_title=True, runtime_events=published,
    )

    assert any(event.get("type") == "done" for event in events)
    assert fake.main_requests() and fake.aux_requests()
    assert conversation["title"] == "Generated session title"
    assert any(
        event.get("type") == "session.title" and event.get("accepted") is True
        and event.get("after_run") is True
        for event in published
    )


@pytest.mark.asyncio
async def test_late_aux_title_does_not_overwrite_manual_rename(tmp_path, monkeypatch):
    published = []
    _events, fake, conversation, _memory = await _run_title_turn(
        tmp_path, monkeypatch, delayed_title=True, runtime_events=published,
        rename_after_run=True,
    )

    assert fake.main_requests() and fake.aux_requests()
    assert conversation["title"] == "User chosen during title upgrade"
    assert any(
        event.get("type") == "session.title" and event.get("title_source") == "llm"
        and event.get("accepted") is False and event.get("after_run") is True
        for event in published
    )
