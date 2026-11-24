"""DSH SDK parity: user-question cancellation closure over Atlas' app-server.

The runtime-side contract under test:

* a cancelled pending ``ask_user`` emits exactly one
  ``user-question.cancelled`` notification with the original ``requestId`` and
  ``sessionId``;
* the tool never receives an empty answer as a cancellation substitute;
* the durable ``appserver.request`` row ends ``invalidated`` (never ``resolved``);
* late answers are rejected with JSON-RPC -32602 and never delivered;
* graceful shutdown and reconnect/restart close leftover pending questions.

Server tests drive the real ``serve_stdio`` JSON-RPC loop through the existing
in-process harness. The final test drives the real Python SDK subprocess path
against the scripted model stack.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import queue
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.tools import app_server
from tests.fakes.fake_llm_provider import FakeLLMServer, Text, ToolCall, write_atlas_home

SDK_ROOT = Path(__file__).resolve().parents[2] / "sdk" / "python"
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from atlas_sdk.app_server import AppServer, AppServerError  # noqa: E402

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# In-process real JSON-RPC harness
# ---------------------------------------------------------------------------


class _Memory:
    def __init__(self):
        self.rows = {}

    async def init(self):
        pass

    async def close(self):
        pass

    async def save_conversation_metadata(self, conversation_id, *, title_hint=""):
        self.rows.setdefault(conversation_id, {
            "id": conversation_id, "title": title_hint, "workspace": None,
            "metadata": "{}", "updated_at": "2026-11-18T00:00:00Z",
        })

    async def get_conversation(self, conversation_id):
        return self.rows.get(conversation_id)

    async def update_conversation(self, conversation_id, **values):
        row = self.rows[conversation_id]
        for key, value in values.items():
            if key == "metadata":
                value = json.dumps(value)
            row[key] = value
        return True

    async def list_conversations(self, limit=50):
        rows = list(self.rows.values())
        return rows if limit is None else rows[:limit]


class _AskOrchestrator:
    """The run asks the host one question, then finishes or is cancelled."""

    answers: list[str] = []
    cancellations: int = 0

    def __init__(self, **_kwargs):
        pass

    async def run(self, _prompt, _conversation_id, **kwargs):
        type(self).answers = []
        try:
            answer = await kwargs["input_callback"]("call-1", "Proceed?", ["yes", "no"])
            type(self).answers.append(answer)
        except asyncio.CancelledError:
            type(self).cancellations += 1
            raise
        yield {"type": "chunk", "content": "finished"}


class _ModelManager:
    pass


class _LocalExecution:
    """Harness stand-in for the app-server's local execution runtime."""

    def __init__(self, *_args, **_kwargs):
        pass

    async def shutdown(self):
        pass


class _PresetStore:
    def __init__(self, _path):
        pass

    def resolve(self, preset_id):
        return {"preset": preset_id}


class _QueueInput:
    """Blocking stdin replacement: the test pushes frames when it wants them."""

    def __init__(self, lines=()):
        self.lines: queue.Queue[str] = queue.Queue()
        for line in lines:
            self.push(line)

    def push(self, line: str = "") -> None:
        self.lines.put(line + "\n" if line else "")

    def readline(self):
        return self.lines.get()


class _CollectingOutput:
    def __init__(self):
        self.lines: list[str] = []

    def write(self, line):
        self.lines.append(line)
        return len(line)

    def flush(self):
        pass


def _frame(**payload) -> str:
    return json.dumps({"jsonrpc": "2.0", **payload})


async def _messages(stdout: _CollectingOutput) -> list[dict]:
    return [json.loads(line) for line in list(stdout.lines) if line.strip()]


async def _wait_for(stdout: _CollectingOutput, predicate, timeout: float = 8.0) -> list[dict]:
    async def poll():
        while True:
            messages = await _messages(stdout)
            if predicate(messages):
                return messages
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(poll(), timeout)


def _by_id(messages: list[dict]) -> dict:
    return {item.get("id"): item for item in messages if "id" in item}


async def _migration_ready(*_args):
    return SimpleNamespace(status="ready", error=None)


def _install_harness(monkeypatch, tmp_path, stdin, stdout, orchestrator):
    memory = _Memory()
    monkeypatch.setattr(app_server, "_claim_stdio_channel", lambda: (stdin, stdout))
    monkeypatch.setattr("atlas.memory.MemoryStore", lambda: memory)
    monkeypatch.setattr("atlas.agent.AgentOrchestrator", orchestrator)
    monkeypatch.setattr("atlas.models.ModelManager", _ModelManager)
    monkeypatch.setattr(
        "atlas.tools.local_execution.LocalExecutionRuntime", _LocalExecution,
    )
    monkeypatch.setattr("atlas.task_artifacts.AgentPresetStore", _PresetStore)
    monkeypatch.setattr(
        "atlas.config.get_config",
        lambda: SimpleNamespace(db_path=tmp_path / "atlas.db"),
    )
    monkeypatch.setattr(
        "atlas.engine.session_migration.migrate_legacy_sessions", _migration_ready,
    )
    return memory


def _audit_rows(conversation_id: str, request_id: str) -> list[dict]:
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import read_session_events

    rows = read_session_events(DATA_ROOT / "engine", conversation_id)
    return [
        row["payload"] for row in rows
        if row.get("event_type") == "appserver.request"
        and isinstance(row.get("payload"), dict)
        and row["payload"].get("request_id") == request_id
    ]


async def _start_session(stdin, stdout, tmp_path) -> tuple[str, str]:
    stdin.push(_frame(id=1, method="initialize", params={"protocolVersion": 1}))
    stdin.push(_frame(id=2, method="session/start", params={"workspace": str(tmp_path)}))
    await _wait_for(stdout, lambda items: any(item.get("id") == 2 for item in items))
    result = _by_id(await _messages(stdout))[2]["result"]
    return str(result["session_id"]), str(result["conversation_id"])


# ---------------------------------------------------------------------------
# Server channel tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ask_cancel_notifies_once_before_terminal_and_rejects_late_answer(
    tmp_path, monkeypatch,
):
    stdin, stdout = _QueueInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _AskOrchestrator)
    _AskOrchestrator.answers = []
    _AskOrchestrator.cancellations = 0
    server = asyncio.create_task(app_server.serve_stdio(protocol="app-server"))

    session_id, conversation_id = await _start_session(stdin, stdout, tmp_path)
    stdin.push(_frame(id=3, method="session/prompt",
                      params={"session_id": session_id, "prompt": "need input"}))
    await _wait_for(stdout, lambda items: any(
        item.get("method") == "input/request" for item in items
    ))
    requested = next(
        item["params"] for item in await _messages(stdout)
        if item.get("method") == "input/request"
    )
    request_id = str(requested["request_id"])
    assert request_id
    assert requested["session_id"] == session_id
    assert requested["call_id"] == "call-1"

    stdin.push(_frame(id=4, method="session/cancel", params={"session_id": session_id}))
    messages = await _wait_for(stdout, lambda items: {
        item.get("id") for item in items
    } >= {3, 4})

    cancelled = [item for item in messages if item.get("method") == "user-question.cancelled"]
    assert len(cancelled) == 1, "cancellation must notify the client exactly once"
    assert cancelled[0]["params"] == {"requestId": request_id, "sessionId": session_id}
    # The question's cancellation frame precedes the run's terminal frame.
    frame_index = {id(item): index for index, item in enumerate(messages)}
    assert frame_index[id(cancelled[0])] < frame_index[id(_by_id(messages)[3])]

    assert _by_id(messages)[3]["result"]["status"] == "cancelled"
    assert _by_id(messages)[4]["result"] == {"cancelled": True}
    assert _AskOrchestrator.answers == [], "cancellation must not become an empty answer"
    assert _AskOrchestrator.cancellations == 1

    # Late answers are rejected by durable identity and by legacy call id.
    stdin.push(_frame(id=5, method="input/response",
                      params={"request_id": request_id, "value": "late"}))
    stdin.push(_frame(id=6, method="input/response",
                      params={"call_id": "call-1", "value": "late"}))
    messages = await _wait_for(stdout, lambda items: {
        item.get("id") for item in items
    } >= {5, 6})
    assert _by_id(messages)[5]["error"]["code"] == -32602
    assert _by_id(messages)[6]["error"]["code"] == -32602

    audit = _audit_rows(conversation_id, request_id)
    assert [row["state"] for row in audit] == ["pending", "invalidated"]
    assert all(set(row) == {"request_id", "session_id", "kind", "state", "instance_id"}
               for row in audit)

    stdin.push("")
    await asyncio.wait_for(server, 10)
    final = await _messages(stdout)
    assert len([item for item in final
                if item.get("method") == "user-question.cancelled"]) == 1


@pytest.mark.asyncio
async def test_accepted_answer_wins_late_cancel_and_is_not_invalidated(tmp_path, monkeypatch):
    stdin, stdout = _QueueInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _AskOrchestrator)
    _AskOrchestrator.answers = []
    _AskOrchestrator.cancellations = 0
    server = asyncio.create_task(app_server.serve_stdio(protocol="app-server"))

    session_id, conversation_id = await _start_session(stdin, stdout, tmp_path)
    stdin.push(_frame(id=3, method="session/prompt",
                      params={"session_id": session_id, "prompt": "need input"}))
    await _wait_for(stdout, lambda items: any(
        item.get("method") == "input/request" for item in items
    ))
    requested = next(
        item["params"] for item in await _messages(stdout)
        if item.get("method") == "input/request"
    )
    request_id = str(requested["request_id"])

    stdin.push(_frame(id=4, method="input/response",
                      params={"request_id": request_id, "call_id": "call-1", "value": "yes"}))
    await _wait_for(stdout, lambda items: any(item.get("id") == 3 for item in items))
    # A duplicate/late answer for the same request is rejected, never applied.
    stdin.push(_frame(id=5, method="input/response",
                      params={"request_id": request_id, "value": "second"}))
    await _wait_for(stdout, lambda items: any(item.get("id") == 5 for item in items))
    # A cancellation arriving after the answer was accepted is a no-op.
    stdin.push(_frame(id=6, method="session/cancel", params={"session_id": session_id}))
    messages = await _wait_for(stdout, lambda items: any(item.get("id") == 6 for item in items))

    assert _by_id(messages)[3]["result"]["status"] == "completed"
    assert _by_id(messages)[4]["result"] == {"accepted": True}
    assert _by_id(messages)[5]["error"]["code"] == -32602
    assert _by_id(messages)[6]["result"] == {"cancelled": False}
    assert _AskOrchestrator.answers == ["yes"]
    assert not [item for item in messages
                if item.get("method") == "user-question.cancelled"]
    audit = _audit_rows(conversation_id, request_id)
    assert [row["state"] for row in audit] == ["pending", "resolved"]

    stdin.push("")
    await asyncio.wait_for(server, 10)


@pytest.mark.asyncio
async def test_legacy_call_id_only_answer_still_resolves(tmp_path, monkeypatch):
    """Pre-request_id clients keep working: call_id alone is still accepted."""
    stdin, stdout = _QueueInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _AskOrchestrator)
    _AskOrchestrator.answers = []
    _AskOrchestrator.cancellations = 0
    server = asyncio.create_task(app_server.serve_stdio(protocol="app-server"))

    session_id, conversation_id = await _start_session(stdin, stdout, tmp_path)
    stdin.push(_frame(id=3, method="session/prompt",
                      params={"session_id": session_id, "prompt": "need input"}))
    await _wait_for(stdout, lambda items: any(
        item.get("method") == "input/request" for item in items
    ))
    requested = next(
        item["params"] for item in await _messages(stdout)
        if item.get("method") == "input/request"
    )
    request_id = str(requested["request_id"])

    stdin.push(_frame(id=4, method="input/response",
                      params={"call_id": "call-1", "value": "yes"}))
    await _wait_for(stdout, lambda items: any(item.get("id") == 3 for item in items))
    messages = await _messages(stdout)

    assert _by_id(messages)[4]["result"] == {"accepted": True}
    assert _by_id(messages)[3]["result"]["status"] == "completed"
    assert _AskOrchestrator.answers == ["yes"]
    audit = _audit_rows(conversation_id, request_id)
    assert [row["state"] for row in audit] == ["pending", "resolved"]

    stdin.push("")
    await asyncio.wait_for(server, 10)


@pytest.mark.asyncio
async def test_shutdown_drain_cancels_pending_question_once(tmp_path, monkeypatch):
    stdin, stdout = _QueueInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _AskOrchestrator)
    _AskOrchestrator.answers = []
    _AskOrchestrator.cancellations = 0
    server = asyncio.create_task(app_server.serve_stdio(protocol="app-server"))

    session_id, conversation_id = await _start_session(stdin, stdout, tmp_path)
    stdin.push(_frame(id=3, method="session/prompt",
                      params={"session_id": session_id, "prompt": "need input"}))
    await _wait_for(stdout, lambda items: any(
        item.get("method") == "input/request" for item in items
    ))
    requested = next(
        item["params"] for item in await _messages(stdout)
        if item.get("method") == "input/request"
    )
    request_id = str(requested["request_id"])

    stdin.push(_frame(id=4, method="shutdown", params={}))
    await asyncio.wait_for(server, 10)
    messages = await _messages(stdout)

    cancelled = [item for item in messages if item.get("method") == "user-question.cancelled"]
    assert len(cancelled) == 1
    assert cancelled[0]["params"] == {"requestId": request_id, "sessionId": session_id}
    assert _by_id(messages)[4]["result"] == {}
    assert _by_id(messages)[3]["result"]["status"] == "cancelled"
    assert _AskOrchestrator.answers == []
    audit = _audit_rows(conversation_id, request_id)
    assert [row["state"] for row in audit] == ["pending", "invalidated"]


@pytest.mark.asyncio
async def test_reconnect_invalidates_pending_request_from_previous_process(
    tmp_path, monkeypatch,
):
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import append_session_event, read_session_events

    conversation_id = f"conv-restart-cancel-{tmp_path.name}"
    append_session_event(DATA_ROOT / "engine", conversation_id, "appserver.request", {
        "request_id": "old-request", "session_id": "old-session",
        "kind": "input", "state": "pending", "instance_id": "old-instance",
    })

    wire = [
        _frame(id=1, method="initialize", params={"protocolVersion": 1}),
        _frame(id=2, method="session/start",
               params={"workspace": str(tmp_path), "conversation_id": conversation_id}),
        _frame(id=3, method="input/response",
               params={"request_id": "old-request", "value": "late"}),
        "",
    ]
    stdin, stdout = _QueueInput(wire), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _AskOrchestrator)
    await asyncio.wait_for(app_server.serve_stdio(protocol="app-server"), 10)

    messages = await _messages(stdout)
    assert _by_id(messages)[2]["result"]["conversation_id"] == conversation_id
    assert _by_id(messages)[3]["error"]["code"] == -32602

    rows = [
        row["payload"] for row in read_session_events(DATA_ROOT / "engine", conversation_id)
        if row.get("event_type") == "appserver.request"
        and row["payload"].get("request_id") == "old-request"
    ]
    assert [row["state"] for row in rows] == ["pending", "invalidated"]
    assert rows[1]["instance_id"] == "old-instance"
    assert all(set(row) == {"request_id", "session_id", "kind", "state", "instance_id"}
               for row in rows)


# ---------------------------------------------------------------------------
# Real SDK subprocess channel test
# ---------------------------------------------------------------------------


def _isolated_app_server_env(root: Path, fake: FakeLLMServer) -> dict[str, str]:
    data = root / "atlas"
    config = data / "config"
    config.mkdir(parents=True)
    (data / "data").mkdir()
    (data / "data" / "user-settings.json").write_text(
        json.dumps({"fallback_chain": []}), encoding="utf-8",
    )
    (config / "atlas.toml").write_text(
        '[models]\ndefault="fake-model"\n'
        f'[models.gateway]\nbase_url="{fake.base_url}"\napi_key="sk-fake-e2e"\n'
        '[[models.custom]]\nid="fake-model"\nname="Fake fixture"\nprovider="openai"\n'
        f'base_url="{fake.base_url}"\nlitellm_model="openai/fake-model"\nmax_output_tokens=512\n'
        '[agent]\nengine="hermes"\nverify_before_stop=false\n'
        '[tools]\nauto_start=[]\n[tools.servers]\n[scheduler]\nenabled=false\n',
        encoding="utf-8",
    )
    write_atlas_home(data / "engine", fake.base_url, extra_config=(
        "auxiliary:\n  title_generation:\n    model_upgrade_enabled: false\n"
        "models:\n  fallback: []\n"
    ))
    for name in ("home", "userprofile", "appdata", "localappdata", "temp", "tmp", "tmpdir"):
        (root / name).mkdir()
    env = dict(os.environ)
    for key in tuple(env):
        upper = key.upper()
        if (any(marker in upper for marker in
                ("API_KEY", "ACCESS_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL"))
                or upper.startswith("HERMES_SESSION_")
                or upper.endswith("_PROXY")):
            env.pop(key, None)
    env.update(
        ATLAS_DATA_DIR=str(data), HERMES_HOME=str(data / "engine"),
        ATLAS_SCHEDULER_ENABLED="false", HERMES_TEST_MODE="1",
        HF_HUB_OFFLINE="1",
        OPENAI_API_BASE=fake.base_url, OPENAI_BASE_URL=fake.base_url,
        OPENAI_API_KEY="sk-fake-e2e",
        HOME=str(root / "home"), USERPROFILE=str(root / "userprofile"),
        APPDATA=str(root / "appdata"), LOCALAPPDATA=str(root / "localappdata"),
        TEMP=str(root / "temp"), TMP=str(root / "tmp"), TMPDIR=str(root / "tmpdir"),
        HTTP_PROXY="http://127.0.0.1:1", HTTPS_PROXY="http://127.0.0.1:1",
        ALL_PROXY="http://127.0.0.1:1", NO_PROXY="127.0.0.1,localhost",
        http_proxy="http://127.0.0.1:1", https_proxy="http://127.0.0.1:1",
        all_proxy="http://127.0.0.1:1", no_proxy="127.0.0.1,localhost",
    )
    env["PYTHONPATH"] = os.pathsep.join((
        str(Path(__file__).resolve().parents[1]), str(SDK_ROOT),
    ))
    return env


def test_real_sdk_subprocess_cancel_notification_and_late_answer(tmp_path):
    with FakeLLMServer([
        ToolCall("ask_user", {"question": "Continue?", "options": ["yes", "no"]}),
        Text("must not run after cancellation"),
    ]) as fake:
        env = _isolated_app_server_env(tmp_path, fake)
        # The helper strips every key containing TOKEN (including
        # TIKTOKEN_CACHE_DIR) to keep credentials out of the child. Re-add the
        # pre-cached public tokenizer, as the other real app-server probes do;
        # without it the child would try to reach the network through the
        # dead-proxy isolation and exit nonzero during shutdown.
        tokenizer_cache = Path(
            os.environ.get("TIKTOKEN_CACHE_DIR") or (Path(tempfile.gettempdir()) / "data-gym-cache")
        )
        tokenizer_asset = tokenizer_cache / hashlib.sha1(
            b"https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken",
        ).hexdigest()
        if not tokenizer_asset.is_file():
            pytest.skip("offline SDK cancellation probe requires the pre-cached public cl100k tokenizer asset")
        env["TIKTOKEN_CACHE_DIR"] = str(tokenizer_cache)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        server = AppServer(
            [sys.executable, "-m", "atlas.cli"], workspace=workspace, env=env,
        ).start()
        process = server._process
        try:
            session = server.new_session()
            inputs: list[dict] = []
            cancellations: list[dict] = []

            def answer(params: dict) -> None:
                inputs.append(params)
                server.cancel_session(session.session_id)
                return None

            result = server.prompt(
                session.session_id, "ask and cancel",
                answer=answer, on_input_cancelled=cancellations.append,
            )
            assert result.status == "cancelled"
            assert len(inputs) == 1
            request_id = str(inputs[0]["request_id"])
            assert request_id
            assert cancellations == [{
                "requestId": request_id, "sessionId": session.session_id,
            }], "the SDK must receive exactly one cancellation notification"

            with pytest.raises(AppServerError) as raised:
                server.respond_input(request_id, "late answer")
            assert raised.value.code == -32602
        finally:
            server.close()
        assert process is not None
        assert process.wait(timeout=0) == 0

        assert len(fake.main_requests()) == 1, "cancelled question must stop the run"

        from hermes_state import SessionDB

        with SessionDB(db_path=tmp_path / "atlas" / "engine" / "state.db") as db:
            rows = db.list_session_events(session.conversation_id, after_seq=0, limit=1000)
        request_rows = [
            row["payload"] for row in rows if row["event_type"] == "appserver.request"
        ]
        assert [row["state"] for row in request_rows] == ["pending", "invalidated"]
        assert all(set(row) == {"request_id", "session_id", "kind", "state", "instance_id"}
                   for row in request_rows)

        # Reconnect/restart with the same conversation: the cancelled request
        # stays closed and a fresh process still rejects the late answer.
        restarted = AppServer(
            [sys.executable, "-m", "atlas.cli"], workspace=workspace, env=env,
        ).start()
        restarted_process = restarted._process
        try:
            resumed = restarted.new_session(conversation_id=session.conversation_id)
            with pytest.raises(AppServerError) as raised:
                restarted.respond_input(request_id, "still late")
            assert raised.value.code == -32602
            assert resumed.conversation_id == session.conversation_id
        finally:
            restarted.close()
        assert restarted_process is not None
        assert restarted_process.wait(timeout=0) == 0
