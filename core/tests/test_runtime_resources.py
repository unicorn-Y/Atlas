"""H3 concurrency & resource governance on the current AtlasKernel contract.

What remains testable (and still meaningful) after the engine port:

- os.environ is not mutated by running turns, and a turn never rewrites
  HERMES_HOME (the runtime no longer registers MCP or stamps env per turn);
- one long-lived AgentOrchestrator serves a session across turns; a per-turn
  model override changes only that turn's wire model and never mutates the
  user's selected model;
- an abandoned event stream is closed without corrupting the durable session;
- the retained agent-cache seam bounds its size (LRU) and reclaims idle agents;
- a notification published mid-turn reaches the running Atlas turn through the
  event-driven steer queue with no polling timer;
- waiting on a real model HTTP response keeps the event loop idle.

MCP registration moved to Atlas' deferred MCPClient startup; that capability is
covered by tests/test_mcp_client.py + tests/test_mcp_startup_diagnostics.py and
the old runtime-fingerprint tests were retired (see R3-RETIRED-TESTS.md).
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from collections.abc import MutableMapping
from unittest.mock import MagicMock

import pytest

from atlas.agent import AgentOrchestrator
from atlas.config import AtlasConfig
from atlas.engine.atlas_runtime import AtlasRuntime
from atlas.engine.state.atlas_state import SessionDB
from atlas.memory import MemoryStore
from atlas.tools.local_execution import LocalExecutionRuntime
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, write_atlas_home
from tests.test_engine_model_wiring import _ProviderKeyManager


class FakeAtlasAgent:
    """Minimal agent double used by the retained agent-cache seam tests."""

    def __init__(self, *, registry: list | None = None, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        if registry is not None:
            registry.append(self)

    def close(self) -> None:
        self.closed = True


class _CountingEnviron(MutableMapping):
    """os.environ spy counting key writes during a run."""

    def __init__(self, inner):
        self._inner = inner
        self.writes: list[str] = []

    def __getitem__(self, key):
        return self._inner[key]

    def __setitem__(self, key, value):
        self.writes.append(key)
        self._inner[key] = value

    def __delitem__(self, key):
        del self._inner[key]

    def __iter__(self):
        return iter(self._inner)

    def __len__(self):
        return len(self._inner)

    def copy(self):
        return dict(self._inner)


def _empty_mcp() -> MagicMock:
    mcp = MagicMock()
    mcp.get_tools_for_llm.return_value = []
    mcp.list_tools.return_value = []
    mcp.tool_count = 0
    return mcp


def _row(model_id: str, **overrides) -> dict:
    row = {
        "id": model_id, "provider": "atlas-fixture", "atlas_provider": "atlas-fixture",
        "litellm_model": f"openai/{model_id}", "native_model": model_id,
        "max_output_tokens": 256, "context_window": 128000,
    }
    row.update(overrides)
    return row


def _isolate_config(tmp_path, monkeypatch, *, agent_config: dict | None = None):
    data_root = tmp_path / "atlas-data"
    monkeypatch.setenv("ATLAS_DATA_DIR", str(data_root))
    monkeypatch.setattr("atlas.config.DATA_ROOT", data_root)
    monkeypatch.setattr("atlas.config.load_user_settings", lambda: {})
    monkeypatch.setattr("atlas.config._config", AtlasConfig({
        "tools": {"servers": {}, "auto_start": []},
        "agent": {"verify_before_stop": False, **(agent_config or {})},
        "memory": {"db_path": str(tmp_path / "store.db")},
    }))
    return data_root


async def _agent(fake, memory, rows, current="main-model"):
    manager = _ProviderKeyManager(fake.base_url, current=current, rows=rows)
    local = LocalExecutionRuntime()
    agent = AgentOrchestrator(manager, memory, mcp_client=_empty_mcp(), local_execution=local)
    return agent, local, manager


@pytest.mark.asyncio
async def test_os_environ_stable_during_runs(tmp_path, monkeypatch):
    data_root = _isolate_config(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_HOME", str(data_root / "engine"))
    with FakeLLMServer(default_text="env answer") as fake:
        home = data_root / "engine"
        write_atlas_home(home, fake.base_url)
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])
        spy = _CountingEnviron(os.environ)
        monkeypatch.setattr(os, "environ", spy)
        snapshot = dict(os.environ)
        try:
            for index in range(3):
                events = [event async for event in agent.run(
                    f"turn {index}", "env-stable", model="main-model",
                    workspace=str(tmp_path),
                )]
                assert any(event.get("type") == "done" for event in events)
        finally:
            await local.shutdown()
            await memory.close()

        assert dict(os.environ) == snapshot
        # The engine turn never rewrites HERMES_HOME (the runtime facade no
        # longer stamps it; session paths are resolved from DATA_ROOT).
        assert spy.writes.count("HERMES_HOME") == 0


@pytest.mark.asyncio
async def test_same_session_reuses_one_orchestrator_and_model_switch_does_not_mutate_selection(
    tmp_path, monkeypatch,
):
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer(default_text="cache answer") as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, manager = await _agent(
            fake, memory, [_row("main-model"), _row("other-model")],
        )
        try:
            for index in range(5):
                events = [event async for event in agent.run(
                    f"turn {index}", "reuse-session", model="main-model",
                    workspace=str(tmp_path),
                )]
                assert any(event.get("type") == "done" for event in events)
            assert len(fake.main_requests()) == 5
            assert {request["model"] for request in fake.main_requests()} == {"main-model"}

            # A per-turn model switch changes the wire model for that turn only.
            events = [event async for event in agent.run(
                "after switch", "reuse-session", model="other-model",
                workspace=str(tmp_path),
            )]
            assert any(event.get("type") == "done" for event in events)
            assert fake.main_requests()[-1]["model"] == "other-model"
            assert manager.current_model == "main-model"

            events = [event async for event in agent.run(
                "back again", "reuse-session", model="main-model",
                workspace=str(tmp_path),
            )]
            assert any(event.get("type") == "done" for event in events)
            assert fake.main_requests()[-1]["model"] == "main-model"
        finally:
            await local.shutdown()
            await memory.close()

        with SessionDB(db_path=home / "state.db") as db:
            transcript = db.get_messages_as_conversation("reuse-session")
        user_turns = [
            str(item.get("content")) for item in transcript if item.get("role") == "user"
        ]
        assert "turn 0" in " ".join(user_turns)
        assert "back again" in user_turns
        assert manager.current_model == "main-model"


@pytest.mark.asyncio
async def test_abandoned_stream_closes_without_corrupting_the_session(tmp_path, monkeypatch):
    """An abandoned event stream must not leave a half-turn or poison the next turn."""
    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer([
        Text("slow first answer", chunk_chars=2, delay_per_chunk=0.1),
        Text("second answer"),
    ]) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])
        try:
            stream = agent.run(
                "abandon me", "abandoned-session", model="main-model",
                workspace=str(tmp_path),
            )
            async for event in stream:
                if event.get("type") == "chunk":
                    break  # the request is in flight; abandon mid-stream
            await stream.aclose()
            await asyncio.sleep(0.3)  # let the abandoned kernel turn unwind

            events = [event async for event in agent.run(
                "try again", "abandoned-session", model="main-model",
                workspace=str(tmp_path),
            )]
            assert any(event.get("type") == "done" for event in events)
            chunks = "".join(
                str(event.get("content") or "")
                for event in events if event.get("type") == "chunk"
            )
            assert chunks == "second answer"
        finally:
            await local.shutdown()
            await memory.close()

        with SessionDB(db_path=home / "state.db") as db:
            transcript = db.get_messages_as_conversation("abandoned-session")
        assistant_text = [
            str(item.get("content")) for item in transcript if item.get("role") == "assistant"
        ]
        assert assistant_text[-1] == "second answer"


@pytest.mark.asyncio
async def test_lru_overflow_closes_oldest_agent(tmp_path, monkeypatch):
    _isolate_config(
        tmp_path, monkeypatch,
        agent_config={"agent_cache_size": 2, "agent_cache_idle_seconds": 1800.0},
    )
    agents: list[FakeAtlasAgent] = []
    models = MagicMock()
    runtime = AtlasRuntime(
        data_dir=tmp_path / "data", model_manager=models,
        agent_factory=lambda **kwargs: FakeAtlasAgent(registry=agents, **kwargs),
    )
    for conversation in ("c1", "c2", "c3"):
        await runtime._store_session_agent(conversation, FakeAtlasAgent(registry=agents), "fp")

    assert set(runtime._agent_cache) == {"c2", "c3"}
    assert [agent.closed for agent in agents] == [True, False, False]
    await runtime.aclose()
    assert all(agent.closed for agent in agents)


@pytest.mark.asyncio
async def test_idle_timeout_reclaims_agents(tmp_path, monkeypatch):
    _isolate_config(
        tmp_path, monkeypatch,
        agent_config={"agent_cache_size": 16, "agent_cache_idle_seconds": 0.05},
    )
    agents: list[FakeAtlasAgent] = []
    models = MagicMock()
    runtime = AtlasRuntime(
        data_dir=tmp_path / "data", model_manager=models,
        agent_factory=lambda **kwargs: FakeAtlasAgent(registry=agents, **kwargs),
    )
    await runtime._store_session_agent("idle-1", FakeAtlasAgent(registry=agents), "fp")
    await asyncio.sleep(0.15)
    await runtime._store_session_agent("idle-2", FakeAtlasAgent(registry=agents), "fp")

    deadline = time.monotonic() + 5
    while agents[0].closed is False and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert agents[0].closed is True
    assert set(runtime._agent_cache) == {"idle-2"}
    await runtime.aclose()


@pytest.mark.asyncio
async def test_event_driven_notifications_reach_running_turn(tmp_path, monkeypatch):
    """A notification published mid-run steers the agent without any polling timer."""
    from atlas.engine.notifications import publish_notification

    _isolate_config(tmp_path, monkeypatch)
    started, release = threading.Event(), threading.Event()
    calls = {"count": 0}
    lock = threading.Lock()

    def responder(_request):
        with lock:
            calls["count"] += 1
            first = calls["count"] == 1
        if first:
            started.set()
            release.wait(timeout=10)
        return Text("done after notice")

    with FakeLLMServer(responder) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])

        async def consume():
            return [event async for event in agent.run(
                "long turn", "notify-session", model="main-model",
                workspace=str(tmp_path),
            )]

        try:
            pending = asyncio.create_task(consume())
            await asyncio.to_thread(started.wait, 5)
            publish_notification(
                "notify-session", kind="process.completed",
                content="process exit=0; output READY", source_id="s1",
            )
            release.set()
            events = await asyncio.wait_for(pending, timeout=20)
        finally:
            await local.shutdown()
            await memory.close()

        steered = [event for event in events if event.get("type") == "run_steered"]
        assert steered, [event.get("type") for event in events]
        assert steered[0]["content"] == (
            "后台通知（process.completed）：\nprocess exit=0; output READY"
        )
        assert any(event.get("type") == "done" for event in events)


@pytest.mark.asyncio
async def test_waiting_on_model_no_longer_polls_event_loop(tmp_path, monkeypatch):
    """A 5s real model HTTP wait must cut loop wakeups >=90% vs the H0 baseline (197)."""
    def slow_responder(_request):
        started.set()
        time.sleep(5.0)
        finished.set()
        return Text("slow model answered")

    started, finished = threading.Event(), threading.Event()

    _isolate_config(tmp_path, monkeypatch)
    with FakeLLMServer(slow_responder) as fake:
        home = tmp_path / "atlas-data" / "engine"
        write_atlas_home(home, fake.base_url)
        monkeypatch.setenv("HERMES_HOME", str(home))
        memory = MemoryStore(db_path=tmp_path / "memory.sqlite3")
        await memory.init()
        agent, local, _manager = await _agent(fake, memory, [_row("main-model")])

        loop = asyncio.get_running_loop()
        iterations = 0
        original_run_once = loop._run_once

        def counted_run_once() -> None:
            nonlocal iterations
            original_run_once()
            iterations += 1

        loop._run_once = counted_run_once
        try:
            async def consume():
                async for event in agent.run(
                    "wait on the model", "wait-session", model="main-model",
                    workspace=str(tmp_path),
                ):
                    if event.get("type") == "chunk":
                        return True
                return False

            pending = asyncio.create_task(consume())
            # Measure only the model wait: start counting once the fake
            # provider has received the request, stop when it has answered
            # (post-response event processing is not a "wait" wakeup).
            await asyncio.to_thread(started.wait, 10)
            iterations_before = iterations
            await asyncio.to_thread(finished.wait, 10)
            waited = iterations - iterations_before
            assert await asyncio.wait_for(pending, timeout=30) is True
        finally:
            loop._run_once = original_run_once
            await local.shutdown()
            await memory.close()

        # H0 baseline: 197 iterations for a 5s wait (50ms queue poll + 250ms DB poll).
        # Event-driven consumption: the consumer blocks on queue.get() with no timers.
        assert waited < 20, waited
