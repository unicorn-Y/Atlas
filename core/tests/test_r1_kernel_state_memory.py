"""R1-2 hardening: kernel failure repair, transient tool images, session
migration backups, MemoryIndex concurrency, and the F821/ACP regressions.

Every test drives a production entry point; only the model boundary and the
tool scheduler are stubbed where the test needs to force an ordering.
"""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

import atlas.agent.run_phases as run_phases
from atlas.engine.kernel import loop as loop_module
from atlas.engine.kernel.loop import AtlasKernel, KernelRequest
from atlas.engine.kernel.model_call import ModelCallResult
from atlas.engine.session_sync import (
    append_session_message,
    latest_session_message_id,
    migrate_legacy_sessions,
    read_session_model_messages,
    restore_session,
)
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# shared kernel harness
# --------------------------------------------------------------------------- #
def _model_result(text: str, tool_calls: list[dict] | None = None) -> ModelCallResult:
    return ModelCallResult(
        text=text, tool_calls=tool_calls or [], usage={}, attempts=1,
        duration_ms=1, model="test-model", provider="test", finish_reason="stop",
    )


def _call(call_id: str, name: str, arguments: dict | None = None) -> dict:
    return {"id": call_id, "name": name, "args": arguments or {}}


class _ModelMgr:
    current_model = "test-model"

    def _find_model(self, model_id: str) -> dict:
        return {
            "id": model_id, "model": "test-model", "litellm_model": "test-model",
            "provider": "test", "context_window": 100_000, "max_output_tokens": 4096,
        }

    def context_window_for_model(self, *_args) -> int:
        return 100_000

    def list_models(self) -> list[dict]:
        return [self._find_model(self.current_model)]


class _FakeAgent:
    APPROVAL_REQUIRED_TOOLS: set[str] = set()

    def __init__(self, screenshot_data_url: str = "") -> None:
        self._model_mgr = _ModelMgr()
        self._model_router = None
        self._mcp = None
        self._skills = None
        self._web = None
        self._delegation = None
        self._local_execution = None
        self.screenshot_data_url = screenshot_data_url
        self.executed: list[tuple[str, dict]] = []
        # serialises tool calls when a Python 3.11 loop runs them concurrently
        self._tool_lock = asyncio.Lock()

    def _model_facing_tools(self) -> list[dict]:
        return []

    async def _emit_hook(self, _ctx, _point, **_payload) -> None:
        return None

    async def _execute_tools_node(self, state):
        message = state["messages"][-1]
        call = message.tool_calls[0]
        self.executed.append((call["name"], dict(call["args"])))
        data = {"ok": True}
        if self.screenshot_data_url and call["name"] == "snapshot":
            data["_image_data_url"] = self.screenshot_data_url
        return {"pending_events": [{
            "type": "tool_result", "id": call["id"], "name": call["name"],
            "content": [{"type": "text", "text": f"{call['name']} ran"}],
            "data": data, "is_error": False,
        }], "messages": []}


class _ScriptedModel:
    def __init__(self, script: list) -> None:
        self.script = list(script)
        self.messages_seen: list[list[dict]] = []

    async def __call__(self, _agent, _model, _messages, _tools, **_kwargs):
        self.messages_seen.append([dict(item) for item in _messages])
        if not self.script:
            return _model_result("Finished.")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _runtime(**overrides) -> SimpleNamespace:
    fields = {
        "tool_mode": "native", "run_id": "r1-run", "model": "test-model",
        "conversation_id": "r1-session", "workspace": None,
        "cancel_event": None, "pause_event": None, "inbox": None,
        "mode": "act", "permission_mode": "full_access",
        "approval_callback": None, "plan_approval_callback": None,
        "plan_state": None, "plan_update_callback": None,
        "tool_allow": None, "tool_deny": [], "allowed_paths": [],
        "fallback_models": [], "read_only": False,
        "agent_role": "general", "agent_depth": 0,
        "changed_paths": set(), "verification_passed": True,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


async def _run_kernel(
    monkeypatch, tmp_path, *, script: list, runtime, agent: _FakeAgent | None = None,
    conversation_id: str = "r1-session", ephemeral: bool = False,
) -> tuple[list[dict], _FakeAgent, _ScriptedModel]:
    model = _ScriptedModel(script)
    monkeypatch.setattr(loop_module, "complete_stream", model)
    agent = agent or _FakeAgent()
    kernel = AtlasKernel(data_dir=tmp_path, config={})
    request = KernelRequest(
        agent=agent, runtime=runtime, message="take one screenshot",
        conversation_id=conversation_id, ephemeral=ephemeral, history=[],
    )
    events = [event async for event in kernel.run(request)]
    return events, agent, model


# --------------------------------------------------------------------------- #
# 2.1 terminal engine error must not become a successful `done`
# --------------------------------------------------------------------------- #
class _FailingEngine:
    def __init__(self, **_kwargs) -> None:
        pass

    async def run_turn(self, **_kwargs):
        yield {
            "type": "error", "category": "model", "detail": "provider exploded",
            "terminal_status": "error", "turn_end_reason": "failed",
        }


class _RaisingEngine:
    def __init__(self, **_kwargs) -> None:
        pass

    async def run_turn(self, **_kwargs):
        raise RuntimeError("kernel exploded")
        yield  # pragma: no cover - makes this an async generator


async def _drive_run_phases_turn(monkeypatch, engine_class):
    import atlas.engine as engine_package

    monkeypatch.setattr(engine_package, "AtlasRuntime", engine_class)
    finalized: list[bool] = []

    async def fake_finalize(_agent, _state):
        finalized.append(True)
        yield {"type": "done", "message_id": "stale-message"}

    monkeypatch.setattr(run_phases, "_phase_finalize", fake_finalize)
    agent = SimpleNamespace(
        _model_mgr=SimpleNamespace(output_tokens_for_model=lambda *_a: 1024),
        _emit_hook=None,
        _local_execution=None,
    )

    async def noop_hook(*_args, **_kwargs):
        return None

    agent._emit_hook = noop_hook
    runtime = SimpleNamespace(
        event_queue=asyncio.Queue(), model="test-model", moa_enabled=False,
        run_id=None, working_directory=None,
    )
    request = run_phases.RunRequest(message="hello", conversation_id="r1-error")
    state = run_phases._RunState(
        request=request, callbacks=run_phases.RunCallbacks(),
        message="hello", runtime=runtime,
    )
    state.selected_config = {}
    state.history = []
    state.initial_messages = []

    events = [event async for event in run_phases._turn(agent, state)]
    return events, state, finalized


@pytest.mark.unit
async def test_terminal_engine_error_blocks_done_and_memory_write(monkeypatch):
    events, state, finalized = await _drive_run_phases_turn(monkeypatch, _FailingEngine)

    assert [event["type"] for event in events] == ["error"]
    assert not any(event["type"] == "done" for event in events)
    assert finalized == []
    assert state.turn_error.startswith("[model]")
    assert "provider exploded" in state.turn_error
    assert state.turn_error_detail["category"] == "model"
    assert state.turn_error_detail["detail"] == "provider exploded"


@pytest.mark.unit
async def test_engine_exception_blocks_done_and_memory_write(monkeypatch):
    events, state, finalized = await _drive_run_phases_turn(monkeypatch, _RaisingEngine)

    assert [event["type"] for event in events] == ["error"]
    assert "kernel exploded" in events[0]["detail"]
    assert not any(event["type"] == "done" for event in events)
    assert finalized == []


@pytest.mark.unit
def test_latest_session_message_id_never_crosses_into_previous_run(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("conversation", "api_server")

    append_session_message(
        home, "conversation", "assistant", "old reply", {"kernel_run_id": "old-run"},
    )
    current_id = append_session_message(
        home, "conversation", "assistant", "current reply", {"kernel_run_id": "current-run"},
    )

    assert latest_session_message_id(
        home, "conversation", role="assistant", run_id="current-run",
    ) == current_id
    assert latest_session_message_id(
        home, "conversation", role="assistant", run_id="failed-run",
    ) is None


# --------------------------------------------------------------------------- #
# 2.1 a generic kernel exception repairs open tool calls in SessionDB
# --------------------------------------------------------------------------- #
class _ExplodingScheduler:
    def __init__(self, *_args, **_kwargs) -> None:
        pass

    async def run(self, _calls):
        raise RuntimeError("tool scheduler exploded")


@pytest.mark.unit
async def test_kernel_exception_repairs_unpaired_tool_call(monkeypatch, tmp_path):
    monkeypatch.setattr(loop_module, "ToolScheduler", _ExplodingScheduler)
    events, _agent, _model = await _run_kernel(
        monkeypatch, tmp_path,
        script=[_model_result("", [_call("call-crash", "snapshot", {})])],
        runtime=_runtime(run_id="r1-crash"),
        conversation_id="r1-crash",
    )

    assert not [event for event in events if event.get("type") == "atlas.result"]
    errors = [event for event in events if event.get("type") == "error"]
    assert errors and "tool scheduler exploded" in errors[-1]["detail"]

    rows = read_session_model_messages(tmp_path / "engine", "r1-crash")
    tool_rows = [row for row in rows if row.get("role") == "tool"
                 and row.get("tool_call_id") == "call-crash"]
    assert tool_rows, rows
    metadata = tool_rows[0].get("display_metadata") or {}
    assert metadata.get("repair_state") == "unknown"
    assert "unknown" in str(tool_rows[0].get("content") or "").lower()


# --------------------------------------------------------------------------- #
# 2.2 tool images and repeat_notice survive the next canonical reload
# --------------------------------------------------------------------------- #
class _NoticeReminder:
    def observe(self, *_args, **_kwargs) -> str:
        return "REPEAT_NOTICE: you already took this same screenshot"

    def reset(self) -> None:
        return None


@pytest.mark.unit
async def test_tool_image_and_repeat_notice_survive_next_turn(monkeypatch, tmp_path):
    image_url = "data:image/png;base64,AAAA"
    monkeypatch.setattr(loop_module, "RepeatToolReminder", lambda: _NoticeReminder())
    events, _agent, model = await _run_kernel(
        monkeypatch, tmp_path,
        script=[
            _model_result("", [_call("shot-1", "snapshot", {})]),
            _model_result("Done."),
        ],
        runtime=_runtime(run_id="r1-image"),
        agent=_FakeAgent(screenshot_data_url=image_url),
        conversation_id="r1-image",
    )

    assert [event for event in events if event.get("type") == "atlas.result"]
    assert len(model.messages_seen) >= 2, model.messages_seen
    next_turn_messages = model.messages_seen[1]

    tool_messages = [item for item in next_turn_messages if item.get("role") == "tool"]
    assert tool_messages, next_turn_messages
    tool_content = tool_messages[-1]["content"]
    assert isinstance(tool_content, list)
    image_blocks = [block for block in tool_content
                    if isinstance(block, dict) and block.get("type") == "image_url"]
    assert image_blocks, tool_content
    assert image_blocks[0]["image_url"]["url"] == image_url

    nudges = [item for item in next_turn_messages if item.get("role") == "developer"]
    assert nudges, next_turn_messages
    assert "REPEAT_NOTICE" in str(nudges[-1]["content"])


# --------------------------------------------------------------------------- #
# 2.3 migration backs up the legacy store and the canonical state store
# --------------------------------------------------------------------------- #
class _LegacyStore:
    async def list_conversation_ids(self) -> set[str]:
        return {"legacy-conv"}

    async def list_conversations(self, limit=None) -> list[dict]:
        return [{"id": "legacy-conv", "title": "Legacy Conversation"}]

    async def get_messages_with_rowid(self, conversation_id: str) -> list[dict]:
        assert conversation_id == "legacy-conv"
        return [{
            "id": "legacy-message-1", "role": "user", "content": "legacy hello",
            "created_at": "2024-01-01T00:00:00Z", "metadata": "{}",
        }]


@pytest.mark.unit
async def test_migrate_legacy_sessions_backs_up_both_stores(monkeypatch, tmp_path):
    import atlas.config as config_module

    home = tmp_path / "engine"
    home.mkdir()
    legacy_db = tmp_path / "legacy" / "atlas.sqlite3"
    legacy_db.parent.mkdir()
    with closing(sqlite3.connect(legacy_db)) as conn:
        conn.execute("CREATE TABLE legacy_rows(value TEXT)")
        conn.execute("INSERT INTO legacy_rows VALUES ('legacy-only')")
        conn.commit()
    legacy_bytes = legacy_db.read_bytes()

    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("existing-session", "api_server")
        db.append_message("existing-session", "user", content="state-only")
    with closing(sqlite3.connect(home / "state.db")) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    class _Config:
        db_path = str(legacy_db)

    monkeypatch.setattr(config_module, "get_config", lambda: _Config())

    report = await migrate_legacy_sessions(
        home, _LegacyStore(), backup_root=tmp_path / "backups",
    )

    assert report.status == "ready", report
    assert report.imported_sessions == 1
    backup_dirs = sorted((tmp_path / "backups").iterdir())
    assert len(backup_dirs) == 1
    backup = backup_dirs[0]
    atlas_backup = backup / "atlas.sqlite3"
    state_backup = backup / "state.db"
    assert atlas_backup.is_file() and state_backup.is_file()
    assert atlas_backup.read_bytes() == legacy_bytes
    assert atlas_backup.read_bytes() != state_backup.read_bytes()
    with closing(sqlite3.connect(atlas_backup)) as conn:
        assert conn.execute("SELECT value FROM legacy_rows").fetchall() == [("legacy-only",)]
    with closing(sqlite3.connect(state_backup)) as conn:
        assert conn.execute("SELECT id FROM sessions").fetchall() == [("existing-session",)]
    # The canonical store now contains both the existing and imported sessions.
    with closing(sqlite3.connect(home / "state.db")) as conn:
        assert {row[0] for row in conn.execute("SELECT id FROM sessions")} == {
            "existing-session", "legacy-conv",
        }


@pytest.mark.unit
def test_restore_session_rejects_invalid_payload_without_deleting(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session("keep-me", "api_server")
        db.append_message("keep-me", "user", content="must survive")

    good = {
        "id": "keep-me", "title": "Keep",
        "messages": [{"role": "user", "content": "new body"}],
    }
    restore_session(home, good)
    with SessionDB(db_path=home / "state.db") as db:
        assert [row["content"] for row in db.get_messages("keep-me")] == ["new body"]

    invalid = {"id": "keep-me", "title": "Keep", "messages": "not-a-list"}
    with pytest.raises(RuntimeError, match="rejected"):
        restore_session(home, invalid)
    with SessionDB(db_path=home / "state.db") as db:
        assert [row["content"] for row in db.get_messages("keep-me")] == ["new body"]


# --------------------------------------------------------------------------- #
# 2.4 MemoryIndex: concurrent sync/embedding and rebuild vector cleanup
# --------------------------------------------------------------------------- #
def _index_with_page(tmp_path) -> tuple[object, Path]:
    from atlas.memory.library.index import MemoryIndex
    from atlas.memory.library.store import MemoryStore

    store = MemoryStore(tmp_path / "memory", vcs=False)
    store.ensure()
    page = store.root / "事" / "R1.md"
    page.parent.mkdir(parents=True, exist_ok=True)
    page.write_text("# R1\n\n## 现在\n- alpha memory fact\n", encoding="utf-8")
    return MemoryIndex(store), page


@pytest.mark.unit
def test_memory_index_embed_and_sync_concurrently(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    index, page = _index_with_page(tmp_path)
    assert index.sync() > 0

    import atlas.memory.library.embed as embed_module

    embedding_started = threading.Event()

    def fake_embed(texts: list[str]):
        embedding_started.set()
        time.sleep(0.05)
        return [[1.0, float(len(text))] for text in texts]

    monkeypatch.setattr(embed_module, "embed_texts", fake_embed)
    errors: list[BaseException] = []

    def embedding_worker() -> None:
        try:
            index.embed_missing()
        except BaseException as exc:  # pragma: no cover - assertion reports it
            errors.append(exc)

    def sync_worker() -> None:
        try:
            # Only start rewriting the index once the embedding worker is
            # between its unlocked read and locked write.
            assert embedding_started.wait(timeout=5)
            for revision in range(6):
                page.write_text(
                    f"# R1\n\n## 现在\n- alpha memory fact revision {revision}\n",
                    encoding="utf-8",
                )
                index.sync()
        except BaseException as exc:  # pragma: no cover - assertion reports it
            errors.append(exc)

    embedding = threading.Thread(target=embedding_worker, name="r1-embed")
    syncing = threading.Thread(target=sync_worker, name="r1-sync")
    embedding.start()
    syncing.start()
    embedding.join(timeout=10)
    syncing.join(timeout=10)

    assert not embedding.is_alive() and not syncing.is_alive()
    assert errors == []
    with index._lock:
        assert index._conn().execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert index._conn().execute("PRAGMA busy_timeout").fetchone()[0] == 5000


@pytest.mark.unit
def test_memory_index_rebuild_clears_forgotten_vectors(monkeypatch, tmp_path):
    monkeypatch.setenv("ATLAS_TEST_DISABLE_MEMORY_EMBEDDINGS", "1")
    index, _page = _index_with_page(tmp_path)
    index.sync()

    import atlas.memory.library.embed as embed_module

    monkeypatch.setattr(
        embed_module, "embed_texts", lambda texts: [[1.0, 0.0] for _ in texts],
    )
    assert index.embed_missing() >= 1
    with index._lock:
        assert index._conn().execute("SELECT COUNT(*) FROM vectors").fetchone()[0] >= 1

    index.rebuild()

    with index._lock:
        assert index._conn().execute("SELECT COUNT(*) FROM vectors").fetchone()[0] == 0


# --------------------------------------------------------------------------- #
# 2.5/2.6 F821 and ACP regressions
# --------------------------------------------------------------------------- #
@pytest.mark.unit
async def test_route_wire_model_uses_resolved_router_route():
    from atlas.engine.atlas_runtime import _route_wire_model

    class _Router:
        async def resolve(self, model_id: str, purpose: str):
            assert model_id == "alias-model"
            assert purpose == "conversation"
            return SimpleNamespace(wire_model="wire-model", model="alias-model")

    manager = SimpleNamespace(model_router=_Router())
    assert await _route_wire_model(manager, "alias-model", "conversation") == "wire-model"


@pytest.mark.unit
def test_context_renderers_do_not_raise_nameerror(monkeypatch):
    from atlas.engine.agent.context_breakdown import (
        render_context_breakdown_lines,
        render_context_category_lines,
        render_context_details_lines,
    )

    monkeypatch.setenv("ATLAS_LANG", "zh")
    payload = {
        "categories": [
            {"color": "var(--x)", "id": "conversation", "label": "Conversation", "tokens": 120},
        ],
        "context_max": 1000,
        "context_percent": 12,
        "context_used": 120,
        "context_source": "local_estimate",
        "context_estimated": True,
        "estimated_total": 120,
    }
    details = {
        "skills": [{"name": "skill-one", "index_tokens": 12, "skill_md_tokens": None}],
        "toolsets": [{"toolset": "local", "tool_count": 2, "schema_tokens": 34}],
    }

    category_lines = render_context_category_lines(payload)
    assert category_lines
    assert any("Conversation" in line for line in category_lines)
    assert any("120" in line for line in category_lines)

    empty_lines = render_context_category_lines({})
    assert empty_lines

    detail_lines = render_context_details_lines(details)
    assert detail_lines

    full_lines = render_context_breakdown_lines(payload, details=details)
    assert "Conversation" in "\n".join(full_lines)
    assert any("本地估算" in line for line in full_lines)
    assert any("/context all" in line for line in render_context_breakdown_lines(payload))


@pytest.mark.unit
async def test_acp_resume_updates_acp_session_id_for_followup_calls():
    from atlas.runtime.backends import ACPBackend, AgentSession

    class _Connection:
        def __init__(self) -> None:
            self.loaded: list[dict] = []
            self.prompts: list[tuple[str, object]] = []
            self.cancelled: list[str] = []

        async def load_session(self, **kwargs):
            self.loaded.append(kwargs)

        async def prompt(self, *, session_id: str, prompt):
            self.prompts.append((session_id, prompt))

        async def cancel(self, *, session_id: str):
            self.cancelled.append(session_id)

    class _Manager:
        async def __aexit__(self, *_args):
            return None

    backend = ACPBackend("acp-test", "unused", [])
    connection = _Connection()
    events: asyncio.Queue = asyncio.Queue()
    fresh = AgentSession(id="fresh-session", metadata={"acp_session_id": "fresh-session"})
    state = {
        "manager": _Manager(), "connection": connection,
        "events": events, "prompt_task": None,
    }

    async def fake_start(cwd: str | None = None) -> AgentSession:
        backend._states[fresh.id] = state
        return fresh

    backend.start_session = fake_start  # type: ignore[method-assign]

    resumed = await backend.resume("original-session")
    assert resumed.id == "original-session"
    assert resumed.metadata["acp_session_id"] == "original-session"
    assert connection.loaded[0]["session_id"] == "original-session"

    await backend.send(resumed, "hello")
    event = await asyncio.wait_for(events.get(), timeout=1)
    assert event.type == "done"
    assert await asyncio.wait_for(events.get(), timeout=1) is None
    assert connection.prompts[0][0] == "original-session"
    assert getattr(connection.prompts[0][1][0], "text", "") == "hello"

    await backend.cancel(resumed)
    assert connection.cancelled == ["original-session"]
