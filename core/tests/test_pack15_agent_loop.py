"""PACK-15: agent-loop turn/step lifecycle, durable inbox, cancel and errors.

Every test drives a production entry point. The kernel tests replace only the
model boundary (``complete_stream``), so the real turn/step journal, inbox
claims, assistant-attempt settlement and cancellation cleanup run.
"""

from __future__ import annotations

import asyncio
import base64
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import run_drive
from atlas.api.runtime import RuntimeManager
from atlas.engine.kernel.agent_loop.turn_journal import TurnJournal
from atlas.engine.kernel.inbox import DurableInbox
from atlas.engine.kernel.loop import AtlasKernel, KernelRequest
from atlas.engine.kernel.model_call import ModelCallResult
from atlas.engine.kernel.state import StepEndReason, TurnEndReason
from atlas.engine.session_sync import read_session_events
from atlas.engine.state.atlas_state import SessionDB

pytestmark = pytest.mark.unit

SESSION = "pack15-session"


# --------------------------------------------------------------------------- #
# production-shaped kernel harness; only the model boundary is fake
# --------------------------------------------------------------------------- #
def _schema(name: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name,
        "description": name,
        "parameters": {
            "type": "object",
            "properties": properties or {},
            "required": required or [],
            "additionalProperties": False,
        },
    }}


def _result(text: str, tool_calls: list[dict] | None = None) -> ModelCallResult:
    return ModelCallResult(
        text=text, tool_calls=tool_calls or [], usage={}, attempts=1,
        duration_ms=1, model="test-model", provider="test", finish_reason="stop",
    )


def _call(call_id: str, name: str, arguments: dict) -> dict:
    return {"id": call_id, "name": name, "args": arguments}


class _ModelMgr:
    current_model = "test-model"

    def _find_model(self, model_id: str) -> dict:
        return {
            "id": model_id, "model": "test-model", "litellm_model": "test-model",
            "provider": "test", "context_window": 100_000, "max_output_tokens": 4096,
        }

    def context_window_for_model(self, *_args) -> int:
        return 100_000


class _FakeAgent:
    def __init__(self, tools: list[dict]) -> None:
        self._tools = tools
        self._model_mgr = _ModelMgr()
        self._model_router = None
        self._mcp = None
        self._skills = None
        self._web = None
        self._delegation = None
        self._local_execution = SimpleNamespace()
        self.executed: list[tuple[str, dict]] = []

    def _model_facing_tools(self) -> list[dict]:
        return list(self._tools)

    async def _emit_hook(self, _ctx, _point, **_payload) -> None:
        return None

    async def _execute_tools_node(self, state):
        message = state["messages"][-1]
        call = message.tool_calls[0]
        self.executed.append((call["name"], dict(call["args"])))
        return {"pending_events": [{
            "type": "tool_result", "id": call["id"], "name": call["name"],
            "content": [{"type": "text", "text": f"{call['name']} ran"}],
            "data": {"ok": True}, "is_error": False,
        }], "messages": []}


def _runtime(*, run_id: str = "pack15-run", inbox: DurableInbox | None = None, **overrides):
    fields = {
        "tool_mode": "native", "run_id": run_id, "model": "test-model",
        "conversation_id": SESSION, "workspace": None,
        "cancel_event": None, "pause_event": None, "inbox": inbox,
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


def _ensure_session(tmp_path: Path) -> Path:
    home = tmp_path / "engine"
    home.mkdir(exist_ok=True)
    with SessionDB(db_path=home / "state.db") as db:
        db.ensure_session(SESSION, "api_server")
    return home


class ScriptedModel:
    """Deterministic model boundary that also publishes attempt lifecycle."""

    def __init__(self, script: list, *, on_call=None) -> None:
        self.script = list(script)
        self.calls: list[list[dict]] = []
        self.on_call = on_call

    async def __call__(self, _agent, _model, messages, _tools, **kwargs):
        index = len(self.calls) + 1
        self.calls.append([dict(item) for item in messages])
        if self.on_call is not None:
            await self.on_call(index, messages)
        on_event = kwargs.get("on_event")
        on_text = kwargs.get("on_text")
        attempt_id = f"attempt-{index}"
        if on_event is not None:
            await on_event({
                "type": "attempt_started", "attempt": index,
                "attempt_id": attempt_id, "model": "test-model",
            })
        item = self.script.pop(0) if self.script else _result("Finished.")
        if isinstance(item, BaseException):
            if on_event is not None:
                await on_event({
                    "type": "attempt_discarded", "attempt": index,
                    "attempt_id": attempt_id, "category": "runtime",
                })
            raise item
        chunks: list[str] = []
        if isinstance(item, tuple):
            item, chunks = item
        for chunk in chunks:
            if on_text is not None:
                await on_text(chunk)
        if on_event is not None:
            await on_event({
                "type": "attempt_committed", "attempt": index,
                "attempt_id": attempt_id, "model": "test-model",
            })
        return item


async def _run_kernel(
    monkeypatch, tmp_path, *, model, runtime, tools: list[dict] | None = None,
    message: str = "pack15 task", conversation_id: str = SESSION,
    ephemeral: bool = False,
):
    import atlas.engine.kernel.loop as loop_module

    monkeypatch.setattr(loop_module, "complete_stream", model)
    if not ephemeral:
        _ensure_session(tmp_path)
    agent = _FakeAgent(tools or [])
    kernel = AtlasKernel(data_dir=tmp_path)
    request = KernelRequest(
        agent=agent, runtime=runtime, message=message,
        conversation_id=conversation_id, ephemeral=ephemeral,
        workspace=runtime.workspace, history=[],
    )
    events = [event async for event in kernel.run(request)]
    return events, agent


def _lifecycle(rows: list[dict]) -> list[tuple[str, str | None]]:
    wanted = {"turn/start", "step/start", "step/end", "turn/end"}
    return [
        (row["event_type"], (row.get("payload") or {}).get("reason"))
        for row in rows if row["event_type"] in wanted
    ]


# --------------------------------------------------------------------------- #
# 1. turn start → multiple steps → turn end, with typed reasons
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_two_step_turn_records_durable_step_boundaries_and_typed_reasons(
    monkeypatch, tmp_path,
):
    home = _ensure_session(tmp_path)
    model = ScriptedModel([
        (_result("step one", [_call("call-1", "read_file", {"path": "a.txt"})]), ["step ", "one"]),
        (_result("final answer"), ["final ", "answer"]),
    ])
    tools = [_schema("read_file", {"path": {"type": "string"}}, ["path"])]

    events, agent = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(), tools=tools,
    )

    result = next(event["result"] for event in events if event["type"] == "atlas.result")
    assert result["terminal_status"] == "completed"
    assert result["turn_end_reason"] == "completed"

    rows = read_session_events(home, SESSION)
    assert _lifecycle(rows) == [
        ("turn/start", None),
        ("step/start", None),
        ("step/end", "tool_calls"),
        ("step/start", None),
        ("step/end", "response"),
        ("turn/end", "completed"),
    ]
    endings = [row for row in rows if row["event_type"] == "turn/end"]
    assert len(endings) == 1, _lifecycle(rows)
    assert endings[0]["payload"]["turn"] == 1
    assert endings[0]["payload"]["steps"] == 2

    # Codex's AssistantAttemptFrames is settled by the kernel: exactly one
    # durable assistant/attempt per committed model attempt, with the stream.
    attempts = [row for row in rows if row["event_type"] == "assistant/attempt"]
    assert len(attempts) == 2
    streams = [
        "".join(
            str(chunk["chunk"].get("text") or "")
            for chunk in row["payload"]["stream"]["records"]
        )
        for row in attempts
    ]
    assert streams == ["step one", "final answer"]
    assert all(
        isinstance(row["payload"]["stream"]["firstTokenTime"], int)
        for row in attempts
    ), attempts


# --------------------------------------------------------------------------- #
# 2. inbox lanes: next-step between steps, next-turn between turns, no wake
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_next_step_lands_between_steps_and_next_turn_only_on_a_new_turn(
    monkeypatch, tmp_path,
):
    home = _ensure_session(tmp_path)
    inbox = DurableInbox(home, SESSION)
    await inbox.restore()
    injected = {"step": "", "turn": ""}

    async def on_call(index: int, _messages) -> None:
        if index == 1:
            # Injected from inside the first model request: it can only land at
            # the next boundary, and it must not wake an extra model call.
            injected["step"] = await inbox.inject("STEP NOTE", lane="next-step")
            injected["turn"] = await inbox.inject("TURN NOTE", lane="next-turn")

    model = ScriptedModel([
        _result("step one", [_call("call-1", "read_file", {"path": "a.txt"})]),
        _result("final answer"),
    ], on_call=on_call)
    tools = [_schema("read_file", {"path": {"type": "string"}}, ["path"])]

    events, _agent = await _run_kernel(
        monkeypatch, tmp_path, model=model,
        runtime=_runtime(inbox=inbox), tools=tools,
    )
    assert any(event["type"] == "atlas.result" for event in events)
    assert len(model.calls) == 2

    first, second = model.calls
    assert not _contains(first, "STEP NOTE") and not _contains(first, "TURN NOTE")
    assert _contains(second, "STEP NOTE")
    assert not _contains(second, "TURN NOTE")
    # next-step was claimed and consumed at the step boundary; next-turn is
    # still queued for the *next* turn.
    assert await inbox.peek("next-step") is None
    pending_turn = await inbox.peek("next-turn")
    assert pending_turn is not None and pending_turn.event_id == injected["turn"]

    rows = read_session_events(home, SESSION)
    assert ("turn/end", "completed") in _lifecycle(rows)
    assert _lifecycle(rows).count(("turn/end", "completed")) == 1

    # A second kernel turn claims the queued next-turn prompt before its first
    # model call; that is the lane's whole reason to exist.
    next_model = ScriptedModel([_result("second turn done")])
    runtime2 = _runtime(run_id="pack15-run-2", inbox=inbox)
    await _run_kernel(monkeypatch, tmp_path, model=next_model, runtime=runtime2)
    assert _contains(next_model.calls[0], "TURN NOTE")
    assert await inbox.peek("next-turn") is None


def _contains(messages: list[dict], needle: str) -> bool:
    return any(needle in str(message.get("content") or "") for message in messages)


# --------------------------------------------------------------------------- #
# 3. cancel lands one clean terminal state, once
# --------------------------------------------------------------------------- #
class BlockingModel:
    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def __call__(self, _agent, _model, _messages, _tools, **kwargs):
        on_event = kwargs.get("on_event")
        if on_event is not None:
            await on_event({
                "type": "attempt_started", "attempt": 1,
                "attempt_id": "attempt-blocked", "model": "test-model",
            })
        self.entered.set()
        await asyncio.Event().wait()


@pytest.mark.asyncio
async def test_cancel_records_one_interrupted_terminal_and_no_assistant_events(
    monkeypatch, tmp_path,
):
    home = _ensure_session(tmp_path)
    model = BlockingModel()
    import atlas.engine.kernel.loop as loop_module

    monkeypatch.setattr(loop_module, "complete_stream", model)
    kernel = AtlasKernel(data_dir=tmp_path)
    request = KernelRequest(
        agent=_FakeAgent([]), runtime=_runtime(), message="cancel me",
        conversation_id=SESSION, history=[],
    )
    events: list[dict] = []

    async def collect() -> None:
        async for event in kernel.run(request):
            events.append(event)

    task = asyncio.create_task(collect())
    await asyncio.wait_for(model.entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # A second cancel of the finished turn must not append a second terminal.
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)

    assert [event["type"] for event in events if event["type"] in {"error", "atlas.result"}] == []
    assert not any(event["type"] == "chunk" for event in events)

    rows = read_session_events(home, SESSION)
    endings = [row for row in rows if row["event_type"] == "turn/end"]
    assert len(endings) == 1
    assert endings[0]["payload"]["reason"] == "user_interrupted"
    step_endings = [row for row in rows if row["event_type"] == "step/end"]
    assert [(row["payload"]["reason"]) for row in step_endings] == ["interrupted"]
    assert not [row for row in rows if row["event_type"] == "assistant/attempt"]


# --------------------------------------------------------------------------- #
# 4. a non-cancel exception is a failure, never a done
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_kernel_exception_emits_error_terminal_and_no_result(
    monkeypatch, tmp_path,
):
    home = _ensure_session(tmp_path)
    model = ScriptedModel([RuntimeError("kernel exploded")])

    events, _agent = await _run_kernel(
        monkeypatch, tmp_path, model=model, runtime=_runtime(),
    )

    assert not any(event["type"] == "atlas.result" for event in events)
    errors = [event for event in events if event["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["terminal_status"] == "error"
    assert errors[0]["turn_end_reason"] == "failed"

    rows = read_session_events(home, SESSION)
    endings = [row for row in rows if row["event_type"] == "turn/end"]
    assert len(endings) == 1
    assert endings[0]["payload"]["reason"] == "failed"
    assert [row["payload"]["reason"] for row in rows if row["event_type"] == "step/end"] == [
        "failed",
    ]


@pytest.mark.asyncio
async def test_outer_turn_never_finalizes_a_kernel_failure(monkeypatch, tmp_path):
    import atlas.agent.run_phases as run_phases
    import atlas.engine as engine_package

    class _FailingRuntime:
        result: dict = {}

        def __init__(self, *, data_dir, model_manager, **_kwargs) -> None:
            self.event_queue = asyncio.Queue()

        async def run_turn(self, **_kwargs):
            yield {"type": "error", "category": "runtime", "detail": "provider exploded"}

    class _Engine(_FailingRuntime):
        result = {}

    monkeypatch.setattr(engine_package, "AtlasRuntime", _Engine)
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

    async def noop_hook(*_args, **_kwargs) -> None:
        return None

    agent._emit_hook = noop_hook
    runtime = SimpleNamespace(
        event_queue=asyncio.Queue(), model="test-model", moa_enabled=False,
        run_id=None, working_directory=None,
    )
    request = run_phases.RunRequest(message="hello", conversation_id="pack15-error")
    state = run_phases._RunState(
        request=request, callbacks=run_phases.RunCallbacks(),
        message="hello", runtime=runtime,
    )
    state.selected_config = {}
    state.history = []
    state.initial_messages = []

    events = [event async for event in run_phases._turn(agent, state)]

    assert [event["type"] for event in events] == ["error"]
    assert finalized == []
    assert state.turn_error.startswith("[runtime]")
    assert "provider exploded" in state.turn_error


# --------------------------------------------------------------------------- #
# 5. run_id is a token, never a path (P0-4)
# --------------------------------------------------------------------------- #
BAD_RUN_IDS = [
    "../x", "a/b", "C:\\x", "..\\x", "/absolute", "", ".", "..",
    "a..b", "run.", "CON", "con.txt", "NUL", "COM1", "lpt9.log", "run\x00x",
]


@pytest.mark.parametrize("bad_run_id", BAD_RUN_IDS)
def test_run_id_traversal_is_rejected_before_any_attachment_write(
    monkeypatch, tmp_path, bad_run_id,
):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    files = [{
        "name": "blob.bin",
        "mime": "application/octet-stream",
        "data_base64": base64.b64encode(b"not text").decode("ascii"),
    }]

    assert run_drive.run_id_rejection_reason(bad_run_id) is not None
    with pytest.raises(ValueError):
        run_drive._validated_file_attachments(files, bad_run_id, "content")
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / ".atlas" / "escape").exists()


@pytest.mark.parametrize("good_run_id", ["run-safe_1", "abc", "A.b-c_9", "ab.cd"])
def test_safe_run_ids_stay_inside_the_attachment_root(monkeypatch, tmp_path, good_run_id):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    files = [{
        "name": "blob.bin",
        "mime": "application/octet-stream",
        "data_base64": base64.b64encode(b"not text").decode("ascii"),
    }]

    _content, stored = run_drive._validated_file_attachments(files, good_run_id, "content")

    root = (tmp_path / ".atlas" / "attachments").resolve()
    assert stored
    assert all(Path(item).resolve().is_relative_to(root) for item in stored)


@pytest.mark.parametrize("bad_name", ["CON", "con.txt", "aux.log", "name.", "bad\x00.bin"])
def test_attachment_names_reject_windows_aliases(monkeypatch, tmp_path, bad_name):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    files = [{
        "name": bad_name,
        "mime": "application/octet-stream",
        "data_base64": base64.b64encode(b"not text").decode("ascii"),
    }]

    with pytest.raises(ValueError):
        run_drive._validated_file_attachments(files, "run-safe_1", "content")


@pytest.mark.asyncio
async def test_run_start_rejects_reserved_and_traversal_run_ids(monkeypatch) -> None:
    manager = RuntimeManager()
    sent: list[dict] = []

    async def spy_send(conn_id: str, envelope: dict) -> None:
        sent.append(envelope)

    monkeypatch.setattr(manager, "send", spy_send)
    for bad_run_id in ("../escape", "C:/temp/x", "CON", "a..b"):
        await run_drive._handle_run_start(
            "conn", {"run_id": bad_run_id, "content": "hello"}, manager,
        )
        assert bad_run_id not in manager.runs
    failures = [env for env in sent if env.get("event") == "run.failed"]
    assert len(failures) == 4
    assert all(env["data"]["category"] == "validation" for env in failures)


@pytest.mark.asyncio
async def test_startup_reservation_is_released_when_assembly_fails(monkeypatch) -> None:
    manager = RuntimeManager()
    seen: list[str] = []

    async def boom(conn_id, data, manager=None):
        raise RuntimeError("assembly failed")

    monkeypatch.setattr(run_drive, "_handle_run_start_inner", boom)
    with pytest.raises(RuntimeError):
        await run_drive._handle_run_start(
            "conn", {"run_id": "release-reservation"}, manager,
        )
    assert "release-reservation" not in run_drive._STARTING_RUN_IDS

    async def record(conn_id, data, manager=None):
        seen.append(str(data.get("run_id")))
        return None

    monkeypatch.setattr(run_drive, "_handle_run_start_inner", record)
    await run_drive._handle_run_start(
        "conn", {"run_id": "release-reservation"}, manager,
    )
    assert seen == ["release-reservation"]


@pytest.mark.asyncio
async def test_checkpoint_task_is_stopped_and_joined_on_terminal_cleanup() -> None:
    cancel = threading.Event()
    started = asyncio.Event()

    async def worker() -> None:
        started.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(worker())
    await started.wait()
    await run_drive._settle_checkpoint_task(task, cancel)

    assert cancel.is_set()
    assert task.done() and task.cancelled()
    # Idempotent on success/no-task paths.
    await run_drive._settle_checkpoint_task(task, cancel)
    await run_drive._settle_checkpoint_task(None, cancel)

    worker_started = asyncio.Event()

    def to_thread_worker() -> None:
        worker_started.set()
        while not cancel.wait(0.01):
            pass

    cancel.clear()

    async def run_thread() -> None:
        await asyncio.to_thread(to_thread_worker)

    thread_task = asyncio.create_task(run_thread())
    while not worker_started.is_set():
        await asyncio.sleep(0)
    await run_drive._settle_checkpoint_task(thread_task, cancel)
    assert cancel.is_set() and thread_task.done()


# --------------------------------------------------------------------------- #
# 6. journal ordering/idempotence (unit level)
# --------------------------------------------------------------------------- #
def test_turn_journal_records_ordered_steps_and_one_terminal():
    written: list[tuple[str, dict]] = []
    journal = TurnJournal("turn-1", append=lambda kind, payload: written.append((kind, payload)))
    assert journal.start_turn({"process_id": 1}) is True
    assert journal.start_turn() is False
    assert journal.begin_step(1) is True
    assert journal.end_step(2, StepEndReason.RESPONSE) is False
    assert journal.end_step(1, StepEndReason.TOOL_CALLS) is True
    assert journal.begin_step(2) is True
    assert journal.end_step(2, StepEndReason.RESPONSE) is True
    assert journal.end_turn(TurnEndReason.COMPLETED) is True
    assert journal.end_turn(TurnEndReason.FAILED) is False

    assert [kind for kind, _payload in written] == [
        "turn/start", "step/start", "step/end", "step/start", "step/end", "turn/end",
    ]
    assert written[0][1] == {"process_id": 1, "turn_id": "turn-1", "turn": 1}
    assert written[-1][1]["reason"] == "completed"
    assert written[-1][1]["steps"] == 2
    with pytest.raises(ValueError, match="after the turn ended"):
        journal.begin_step(3)


def test_turn_journal_refuses_untyped_reasons_and_survives_append_failure():
    journal = TurnJournal("turn-2", append=lambda _kind, _payload: None)
    journal.start_turn()
    journal.begin_step(1)
    with pytest.raises(TypeError, match="StepEndReason"):
        journal.end_step(1, "response")  # type: ignore[arg-type]

    failures: list[str] = []

    def failing_append(kind: str, _payload: dict) -> None:
        failures.append(kind)
        if kind == "turn/end":
            raise OSError("disk full")

    journal = TurnJournal("turn-3", append=failing_append)
    journal.start_turn()
    journal.begin_step(1)
    journal.end_step(1, StepEndReason.RESPONSE)
    with pytest.raises(OSError, match="disk full"):
        journal.end_turn(TurnEndReason.FAILED)
    assert journal.ended is True
    assert journal.end_reason is TurnEndReason.FAILED
    assert journal.end_turn(TurnEndReason.COMPLETED) is False
    assert failures == ["turn/start", "step/start", "step/end", "turn/end"]


def test_ephemeral_journal_validates_without_writing():
    journal = TurnJournal("turn-4", append=None)
    journal.start_turn()
    journal.begin_step(1)
    journal.end_step(1, StepEndReason.INTERRUPTED)
    journal.end_turn(TurnEndReason.USER_INTERRUPTED)
    assert journal.ended is True
    assert journal.end_reason is TurnEndReason.USER_INTERRUPTED


@pytest.mark.parametrize("reason", list(StepEndReason))
def test_journal_accepts_every_typed_step_reason(reason):
    journal = TurnJournal("turn-reason", append=None)
    journal.start_turn()
    journal.begin_step(1)
    assert journal.end_step(1, reason) is True
    assert journal.step_reasons == {1: reason}