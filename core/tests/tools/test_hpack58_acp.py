"""HPACK-58: ACP fork/set_mode, edit guard, usage_update and elicitation.

Probes: a real ACP stdio subprocess (``python -m atlas.cli acp``) driving the
fake LLM provider through prompt -> set_mode -> fork, with the fork read back
from the real SessionDB; a real thread for ContextVar isolation; real-function
checks for the wire helpers.
"""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.tools import acp_extensions as acp_ext
from atlas.tools import app_server
from tests.fakes.fake_llm_provider import FakeLLMServer, Text

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# Edit guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["default", "accept_edits", "dont_ask"])
def test_sensitive_paths_always_reach_the_requester(tmp_path: Path, mode: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    asked: list[str] = []
    guard = acp_ext.EditApprovalGuard(
        str(workspace), mode, requester=lambda proposal: asked.append(proposal.path) or True,
    )
    proposal = acp_ext.EditProposal(
        "write_file", str(workspace / ".env"), None, "TOKEN=1", {}, (str(workspace / ".env"),),
    )
    assert guard.approve(proposal) is True
    assert asked == [str(workspace / ".env")]


def test_guard_auto_allow_scope_by_mode(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = acp_ext.EditProposal(
        "write_file", str(tmp_path / "outside.py"), None, "print(1)", {},
        (str(tmp_path / "outside.py"),),
    )
    inside = acp_ext.EditProposal(
        "write_file", str(workspace / "pkg" / "app.py"), None, "print(1)", {},
        (str(workspace / "pkg" / "app.py"),),
    )
    assert acp_ext.EditApprovalGuard(str(workspace), "default").approve(inside) is None
    assert acp_ext.EditApprovalGuard(str(workspace), "accept_edits").approve(inside) is True
    assert acp_ext.EditApprovalGuard(str(workspace), "accept_edits").approve(outside) is None
    assert acp_ext.EditApprovalGuard(str(workspace), "dont_ask").approve(outside) is True
    asked: list[str] = []
    guard = acp_ext.EditApprovalGuard(
        str(workspace), "accept_edits",
        requester=lambda proposal: asked.append(proposal.path) or False,
    )
    assert guard.approve(outside) is False
    assert asked == [str(tmp_path / "outside.py")]


def test_guard_without_requester_fails_closed_on_sensitive_and_defers_asks(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sensitive = acp_ext.EditProposal(
        "write_file", str(workspace / "id_rsa"), None, "KEY", {}, (str(workspace / "id_rsa"),),
    )
    plain = acp_ext.EditProposal(
        "write_file", str(workspace / "app.py"), None, "print(1)", {}, (str(workspace / "app.py"),),
    )
    assert acp_ext.EditApprovalGuard(str(workspace), "dont_ask").approve(sensitive) is False
    assert acp_ext.EditApprovalGuard(str(workspace), "default").approve(plain) is None
    # The app-server adapter declares its own ask channel: None means "ask the
    # client", and sensitive paths are never auto-allowed.
    deferring = acp_ext.EditApprovalGuard(str(workspace), "accept_edits", defer_ask=True)
    assert deferring.approve(sensitive) is None
    assert deferring.approve(plain) is True


@pytest.mark.parametrize("name", [
    ".env", ".env.local", ".env.production", ".npmrc", ".pypirc", "credentials.json",
    "id_rsa", "id_ed25519",
])
def test_is_sensitive_path_names(tmp_path: Path, name: str) -> None:
    assert acp_ext.is_sensitive_path(str(tmp_path / name)) is True


@pytest.mark.parametrize("relative", [
    ".ssh/config", ".aws/credentials", ".gnupg/pubring.kbx", ".git/config",
])
def test_is_sensitive_path_directories(tmp_path: Path, relative: str) -> None:
    assert acp_ext.is_sensitive_path(str(tmp_path / relative)) is True


@pytest.mark.parametrize("relative", ["app.py", "README.md", "src/environment.ts", "notes.txt"])
def test_is_sensitive_path_plain_files(tmp_path: Path, relative: str) -> None:
    assert acp_ext.is_sensitive_path(str(tmp_path / relative)) is False


def test_contextvar_requester_does_not_leak_into_a_new_thread(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    seen: dict[str, object] = {}

    def worker() -> None:
        seen["requester"] = acp_ext.current_edit_approval_requester()
        guard = acp_ext.EditApprovalGuard(str(workspace), "dont_ask")
        proposal = acp_ext.EditProposal(
            "write_file", str(workspace / ".env"), None, "TOKEN=1", {}, (str(workspace / ".env"),),
        )
        seen["decision"] = guard.approve(proposal)

    token = acp_ext.set_edit_approval_requester(lambda _proposal: True)
    try:
        thread = threading.Thread(target=worker, name="guard-isolation-probe")
        thread.start()
        thread.join(15)
        assert not thread.is_alive()
    finally:
        acp_ext.reset_edit_approval_requester(token)
    assert seen == {"requester": None, "decision": False}
    assert acp_ext.current_edit_approval_requester() is None


def test_guard_contextvar_set_and_reset() -> None:
    guard = acp_ext.EditApprovalGuard(".", "default")
    token = acp_ext.set_edit_guard(guard)
    try:
        assert acp_ext.current_edit_guard() is guard
    finally:
        acp_ext.reset_edit_guard(token)
    assert acp_ext.current_edit_guard() is None


# ---------------------------------------------------------------------------
# Proposals and wire helpers
# ---------------------------------------------------------------------------


def test_build_edit_proposal_for_supported_tools(tmp_path: Path) -> None:
    workspace = str(tmp_path)
    write = acp_ext.build_edit_proposal(
        "write_file", {"path": "app.py", "content": "print(1)"}, workspace,
    )
    assert write is not None and write.path == str(tmp_path / "app.py")
    assert write.new_text == "print(1)" and write.paths == (str(tmp_path / "app.py"),)

    patch = acp_ext.build_edit_proposal(
        "patch", {"path": str(tmp_path / "app.py"), "new_string": "print(2)"}, workspace,
    )
    assert patch is not None and patch.new_text == "print(2)"

    append = acp_ext.build_edit_proposal(
        "local_file", {"action": "append", "path": "log.txt", "content": "line\n"}, workspace,
    )
    assert append is not None and append.paths == (str(tmp_path / "log.txt"),)
    assert acp_ext.build_edit_proposal(
        "local_file", {"action": "read", "path": "log.txt"}, workspace,
    ) is None
    assert acp_ext.build_edit_proposal("write_file", {"path": "x.py"}, workspace) is None
    assert acp_ext.build_edit_proposal("terminal", {"command": "true"}, workspace) is None


def test_build_edit_proposal_extracts_multi_file_patch_paths(tmp_path: Path) -> None:
    body = (
        "*** Begin Patch\n"
        "*** Update File: a.py\n@@\n-x\n+y\n"
        "*** Add File: b.py\n+print(1)\n"
        "*** Move File: c.py -> d.py\n"
        "*** End Patch\n"
    )
    proposal = acp_ext.build_edit_proposal("apply_patch", {"patch": body}, str(tmp_path))
    assert proposal is not None
    assert proposal.paths == (
        str(tmp_path / "a.py"), str(tmp_path / "b.py"),
        str(tmp_path / "c.py"), str(tmp_path / "d.py"),
    )
    assert proposal.new_text == body


def test_build_usage_update() -> None:
    assert acp_ext.build_usage_update(128000, 150) == {
        "sessionUpdate": "usage_update", "size": 128000, "used": 150,
    }
    assert acp_ext.build_usage_update(4096, -3)["used"] == 0
    assert acp_ext.build_usage_update(0, 10) is None
    assert acp_ext.build_usage_update(-1, 10) is None
    assert acp_ext.build_usage_update(None, 10) is None
    assert acp_ext.build_usage_update("nope", 10) is None


def test_client_supports_form_elicitation_reads_raw_params() -> None:
    assert acp_ext.client_supports_form_elicitation(
        {"clientCapabilities": {"elicitation": {"form": {}}}},
    ) is True
    assert acp_ext.client_supports_form_elicitation(
        {"capabilities": {"elicitation": {"form": {"schema": {}}}}},
    ) is True
    assert acp_ext.client_supports_form_elicitation(
        {"clientCapabilities": {"elicitation": {}}},
    ) is False
    assert acp_ext.client_supports_form_elicitation({"clientCapabilities": {}}) is False
    assert acp_ext.client_supports_form_elicitation({}) is False
    assert acp_ext.client_supports_form_elicitation(None) is False


def test_elicitation_form_and_answer_shapes() -> None:
    form = acp_ext.build_elicitation_form("s1", "Pick", ["one", "two"], multi_select=False)
    assert form["mode"] == "form" and form["message"] == "Pick"
    answer_schema = form["requestedSchema"]["properties"]["answer"]
    assert answer_schema == {"type": "string", "enum": ["one", "two"]}
    multi = acp_ext.build_elicitation_form("s1", "Pick many", ["one", "two"], multi_select=True)
    assert multi["requestedSchema"]["properties"]["answer"]["type"] == "array"
    assert acp_ext.build_elicitation_form("s1", "Free")["requestedSchema"][
        "properties"]["answer"] == {"type": "string"}

    assert acp_ext.elicited_answer(
        {"action": "accept", "content": {"answer": "two"}},
    ) == "two"
    assert json.loads(acp_ext.elicited_answer(
        {"action": "accept", "content": {"answer": ["one", "two"]}},
    )) == ["one", "two"]
    assert acp_ext.elicited_answer({"action": "decline"}) == ""
    assert acp_ext.elicited_answer({"action": "cancel"}) == ""
    assert acp_ext.elicited_answer({"action": "accept", "content": {}}) is None
    assert acp_ext.elicited_answer({"action": "mystery"}) is None
    assert acp_ext.elicited_answer(None) is None


def test_permission_fallback_maps_each_choice_plus_skip() -> None:
    params, answers = acp_ext.build_permission_fallback("s1", "Pick", ["one", "two"])
    options = params["options"]
    assert [item["optionId"] for item in options] == ["choice-0", "choice-1", "skip"]
    assert options[-1]["name"] == "Skip" and options[-1]["kind"] == "reject_once"
    assert answers == {"choice-0": "one", "choice-1": "two", "skip": ""}
    assert params["sessionId"] == "s1"
    assert params["toolCall"]["rawInput"] == {"question": "Pick", "choices": ["one", "two"]}
    assert params["toolCall"]["content"][0]["content"]["text"] == "Pick"


# ---------------------------------------------------------------------------
# In-process ACP wire: elicitation and the protocol gate
# ---------------------------------------------------------------------------


class _Memory:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def init(self) -> None:
        pass

    async def close(self) -> None:
        pass

    async def save_conversation_metadata(self, conversation_id, *, title_hint=""):
        self.rows.setdefault(conversation_id, {
            "id": conversation_id, "title": title_hint, "workspace": None,
            "metadata": "{}", "updated_at": "2026-11-14T00:00:00Z",
        })

    async def get_conversation(self, conversation_id):
        return self.rows.get(conversation_id)

    async def update_conversation(self, conversation_id, **values):
        row = self.rows[conversation_id]
        for key, value in values.items():
            row[key] = json.dumps(value) if key == "metadata" else value
        return True

    async def list_conversations(self, limit=50):
        rows = list(self.rows.values())
        return rows if limit is None else rows[:limit]


class _PresetStore:
    def __init__(self, _path):
        pass

    def resolve(self, preset_id):
        return {"preset": preset_id}


class _ModelManager:
    pass


class _QuestionOrchestrator:
    last_answer = None

    def __init__(self, **_kwargs) -> None:
        pass

    async def run(self, _prompt, _conversation_id, **kwargs):
        type(self).last_answer = await kwargs["input_callback"](
            "input:tool-1", "Pick a value", ["one", "two"],
        )
        yield {"type": "chunk", "content": type(self).last_answer}


class _FakeUuid:
    hex = "0123456789abcdef0123456789abcdef"

    def __str__(self) -> str:
        return "conv-acp-test"


class _WindowModelManager:
    current_model = "current-window-model"

    def context_window_for_model(self, model_id: str):
        return {"row-window-model": 8192, "current-window-model": 4096}.get(model_id)


class _UsageOrchestrator:
    """Emits a provider usage row without ``context_limit`` (agent-package shape)."""

    def __init__(self, **_kwargs) -> None:
        self._model_mgr = _WindowModelManager()

    async def run(self, _prompt, _conversation_id, **_kwargs):
        yield {"type": "run_usage", "usage": {
            "purpose": "conversation", "model": "unknown-window-model",
            "input_tokens": 40, "output_tokens": 2,
        }}
        yield {"type": "chunk", "content": "done"}


class _QueueInput:
    def __init__(self, lines: list[str]) -> None:
        self.lines: queue.Queue[str] = queue.Queue()
        for line in lines:
            self.lines.put(line + "\n")

    def readline(self) -> str:
        return self.lines.get()


class _QuestionOutput:
    """Answers whichever question channel the server chose, then ends the run."""

    def __init__(self, input_stream: _QueueInput, *, elicit: bool,
                 selected: str = "choice-1", answer: str = "two") -> None:
        self.input = input_stream
        self.elicit = elicit
        self.selected = selected
        self.answer = answer
        self.lines: list[str] = []

    def write(self, line: str) -> int:
        self.lines.append(line)
        message = json.loads(line)
        if message.get("method") == "elicitation/create":
            self.input.lines.put(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {"action": "accept", "content": {"answer": self.answer}},
            }) + "\n")
        elif message.get("method") == "session/request_permission":
            self.input.lines.put(json.dumps({
                "jsonrpc": "2.0", "id": message["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": self.selected}},
            }) + "\n")
        elif message.get("id") == 3:
            self.input.lines.put("")
        return len(line)

    def flush(self) -> None:
        pass


def _run_in_process_acp(monkeypatch, tmp_path: Path, *,
                        elicit: bool, orchestrator=_QuestionOrchestrator) -> list[dict]:
    cwd = str(tmp_path.resolve())
    initialize_params = {"protocolVersion": 1}
    if elicit:
        initialize_params["clientCapabilities"] = {"elicitation": {"form": {}}}
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": initialize_params},
        {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": cwd}},
        {"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
         "params": {"sessionId": "conv-acp-test",
                    "prompt": [{"type": "text", "text": "ask me"}]}},
    ]
    rpc_in = _QueueInput([json.dumps(item) for item in lines])
    rpc_out = _QuestionOutput(rpc_in, elicit=elicit)
    memory = _Memory()
    monkeypatch.setattr(app_server.uuid, "uuid4", _FakeUuid)
    monkeypatch.setattr(app_server, "_claim_stdio_channel", lambda: (rpc_in, rpc_out))
    monkeypatch.setattr("atlas.memory.MemoryStore", lambda: memory)
    monkeypatch.setattr("atlas.agent.AgentOrchestrator", orchestrator)
    monkeypatch.setattr("atlas.models.ModelManager", _ModelManager)
    monkeypatch.setattr("atlas.task_artifacts.AgentPresetStore", _PresetStore)
    monkeypatch.setattr("atlas.config.get_config", lambda: SimpleNamespace(
        db_path=tmp_path / "atlas.db", local_execution_permission_mode="full_access",
    ))

    async def migrate(*_args):
        return SimpleNamespace(status="ready", error=None)

    monkeypatch.setattr("atlas.engine.session_migration.migrate_legacy_sessions", migrate)
    if hasattr(orchestrator, "last_answer"):
        orchestrator.last_answer = None
    import asyncio

    asyncio.run(app_server.serve_stdio(protocol="acp"))
    return [json.loads(line) for line in rpc_out.lines if line.strip()]


def test_acp_ask_user_uses_elicitation_form_when_advertised(monkeypatch, tmp_path):
    messages = _run_in_process_acp(monkeypatch, tmp_path, elicit=True)
    elicitation = next(item for item in messages if item.get("method") == "elicitation/create")
    assert elicitation["params"]["mode"] == "form"
    assert elicitation["params"]["requestedSchema"]["properties"]["answer"]["enum"] == [
        "one", "two",
    ]
    assert _QuestionOrchestrator.last_answer == "two"
    assert not any(item.get("method") == "session/request_permission" for item in messages)
    assert next(
        item for item in messages if item.get("id") == 3
    )["result"]["stopReason"] == "end_turn"


def test_acp_ask_user_falls_back_to_a_permission_card(monkeypatch, tmp_path):
    messages = _run_in_process_acp(monkeypatch, tmp_path, elicit=False)
    permission = next(
        item for item in messages if item.get("method") == "session/request_permission"
    )
    assert [item["optionId"] for item in permission["params"]["options"]] == [
        "choice-0", "choice-1", "skip",
    ]
    assert permission["params"]["options"][-1]["name"] == "Skip"
    assert _QuestionOrchestrator.last_answer == "two"
    assert "does not support free-text elicitation" not in json.dumps(messages)
    assert not any(item.get("method") == "elicitation/create" for item in messages)


def test_usage_context_window_fallback_helper(tmp_path: Path) -> None:
    row = {"model": "row-window-model", "input_tokens": 40, "output_tokens": 2}
    assert app_server._usage_context_window(_UsageOrchestrator(), row) == 8192
    # Unknown row model falls back to the manager's current model.
    assert app_server._usage_context_window(
        _UsageOrchestrator(), {"model": "unknown-window-model"},
    ) == 4096
    assert app_server._usage_context_window(SimpleNamespace(), row) == 0
    assert app_server._usage_context_window(
        SimpleNamespace(_model_mgr=SimpleNamespace(current_model="x")), row,
    ) == 0

    class _Broken:
        current_model = "x"

        def context_window_for_model(self, _model_id):
            raise RuntimeError("capability lookup failed")

    assert app_server._usage_context_window(SimpleNamespace(_model_mgr=_Broken()), row) == 0
    update = acp_ext.build_usage_update(
        app_server._usage_context_window(_UsageOrchestrator(), row), 42,
    )
    assert update == {"sessionUpdate": "usage_update", "size": 8192, "used": 42}


def test_acp_usage_update_falls_back_to_the_model_manager(monkeypatch, tmp_path):
    messages = _run_in_process_acp(
        monkeypatch, tmp_path, elicit=False, orchestrator=_UsageOrchestrator,
    )
    updates = [
        item["params"]["update"] for item in messages
        if item.get("method") == "session/update"
        and item["params"]["update"].get("sessionUpdate") == "usage_update"
    ]
    assert updates == [{"sessionUpdate": "usage_update", "size": 4096, "used": 42}]
    assert next(
        item for item in messages if item.get("id") == 3
    )["result"]["stopReason"] == "end_turn"


def test_app_server_protocol_still_rejects_acp_fork(monkeypatch, tmp_path):
    lines = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1}},
        {"jsonrpc": "2.0", "id": 2, "method": "session/fork",
         "params": {"sessionId": "conv-acp-test", "cwd": str(tmp_path)}},
    ]
    rpc_in = io.StringIO("\n".join(json.dumps(item) for item in lines) + "\n")
    rpc_out = io.StringIO()
    monkeypatch.setattr(app_server, "_claim_stdio_channel", lambda: (rpc_in, rpc_out))
    monkeypatch.setattr("atlas.memory.MemoryStore", lambda: _Memory())
    monkeypatch.setattr("atlas.agent.AgentOrchestrator", _QuestionOrchestrator)
    monkeypatch.setattr("atlas.models.ModelManager", _ModelManager)

    async def migrate(*_args):
        return SimpleNamespace(status="ready", error=None)

    monkeypatch.setattr("atlas.engine.session_migration.migrate_legacy_sessions", migrate)
    import asyncio

    asyncio.run(app_server.serve_stdio(protocol="app-server"))
    responses = [json.loads(line) for line in rpc_out.getvalue().splitlines()]
    by_id = {item["id"]: item for item in responses if "id" in item}
    assert by_id[2]["error"]["code"] == -32601


# ---------------------------------------------------------------------------
# Real ACP subprocess: prompt -> usage_update -> set_mode -> fork
# ---------------------------------------------------------------------------


def _start_acp_subprocess(env: dict[str, str], workspace: Path):
    process = subprocess.Popen(
        [sys.executable, "-m", "atlas.cli", "acp", "--workspace", str(workspace)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", bufsize=1, env=env,
    )
    received: queue.Queue[dict | None] = queue.Queue()
    messages: list[dict] = []
    stderr_tail: list[str] = []
    lock = threading.Lock()

    def read_stdout() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            with lock:
                messages.append(message)
            received.put(message)
        received.put(None)

    def read_stderr() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            stderr_tail.append(line.rstrip())
            del stderr_tail[:-40]

    threading.Thread(target=read_stdout, name="hpack58-acp-stdout", daemon=True).start()
    threading.Thread(target=read_stderr, name="hpack58-acp-stderr", daemon=True).start()
    return process, messages, received, stderr_tail


def _send(process: subprocess.Popen, message: dict) -> None:
    assert process.stdin is not None
    process.stdin.write(json.dumps(message) + "\n")
    process.stdin.flush()


def _wait_for(
    received: queue.Queue, request_id: int, context: dict, timeout: float = 120.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            message = received.get(timeout=max(0.05, min(2.0, deadline - time.monotonic())))
        except queue.Empty:
            continue
        if message is None:
            break
        if message.get("id") == request_id:
            return message
    raise AssertionError({**context, "missing_response_id": request_id})


def test_real_acp_fork_modes_and_usage_update(tmp_path: Path) -> None:
    from tests.test_app_server_sdk_subprocess_attempts import _isolated_app_server_env

    with FakeLLMServer([Text("pong", chunk_chars=4)]) as fake:
        env = _isolated_app_server_env(tmp_path, fake)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        process, messages, received, stderr_tail = _start_acp_subprocess(env, workspace)
        context = {"stderr_tail": stderr_tail, "process_exit": None}
        source_session = ""
        fork_session = ""
        try:
            _send(process, {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": 1,
                           "clientCapabilities": {"elicitation": {"form": {}}}},
            })
            initialize = _wait_for(received, 1, context)["result"]
            capabilities = initialize["agentCapabilities"]["sessionCapabilities"]
            assert {"fork", "setMode", "usage"} <= set(capabilities)

            _send(process, {"jsonrpc": "2.0", "id": 2, "method": "session/new",
                            "params": {"cwd": str(workspace)}})
            source_session = _wait_for(received, 2, context)["result"]["sessionId"]
            assert source_session

            # Mode selection happens before any turn, exactly as a client does.
            _send(process, {"jsonrpc": "2.0", "id": 3, "method": "session/set_mode",
                            "params": {"sessionId": source_session, "modeId": "no_such_mode"}})
            assert _wait_for(received, 3, context)["error"]["code"] == -32602

            _send(process, {"jsonrpc": "2.0", "id": 4, "method": "session/set_mode",
                            "params": {"sessionId": source_session, "modeId": "accept_edits"}})
            modes = _wait_for(received, 4, context)["result"]["modes"]
            assert [item["id"] for item in modes] == ["default", "accept_edits", "dont_ask"]

            # A session with no user turn cannot be forked.
            _send(process, {"jsonrpc": "2.0", "id": 5, "method": "session/fork",
                            "params": {"sessionId": source_session, "cwd": str(workspace)}})
            assert _wait_for(received, 5, context)["error"]["code"] == -32602

            _send(process, {"jsonrpc": "2.0", "id": 6, "method": "session/prompt",
                            "params": {"sessionId": source_session,
                                       "prompt": [{"type": "text", "text": "say pong"}]}})
            prompt_result = _wait_for(received, 6, context)["result"]
            assert prompt_result["stopReason"] == "end_turn", prompt_result

            usage_updates = [
                item["params"]["update"] for item in messages
                if item.get("method") == "session/update"
                and isinstance(item.get("params"), dict)
                and isinstance(item["params"].get("update"), dict)
                and item["params"]["update"].get("sessionUpdate") == "usage_update"
            ]
            assert usage_updates, messages[-20:]
            assert usage_updates[0]["size"] > 0
            assert usage_updates[0]["used"] >= 0

            _send(process, {"jsonrpc": "2.0", "id": 7, "method": "session/fork",
                            "params": {"sessionId": source_session, "cwd": str(workspace)}})
            fork_result = _wait_for(received, 7, context)["result"]
            fork_session = fork_result["sessionId"]
            assert fork_session and fork_session != source_session
            assert fork_result["configOptions"][0]["currentValue"] == "ask"
            assert [item["id"] for item in fork_result["modes"]] == [
                "default", "accept_edits", "dont_ask",
            ]

            assert process.stdin is not None
            process.stdin.close()
            assert process.wait(timeout=30) == 0
        finally:
            if process.poll() is None:
                if process.stdin and not process.stdin.closed:
                    process.stdin.close()
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)

    # Read both transcripts back through the production reader.
    from atlas.engine.session_sync import read_session_all_messages

    engine_home = tmp_path / "atlas" / "engine"
    source_messages = read_session_all_messages(engine_home, source_session)
    forked_messages = read_session_all_messages(engine_home, fork_session)
    assert source_messages and forked_messages
    assert [item["role"] for item in forked_messages] == [item["role"] for item in source_messages]
    assert sum(1 for item in forked_messages if item["role"] == "user") == sum(
        1 for item in source_messages if item["role"] == "user"
    ) >= 1
    assert "pong" in json.dumps(forked_messages, ensure_ascii=False)
    assert any(item["role"] == "assistant" for item in forked_messages)
