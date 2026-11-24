"""PACK-45 lifecycle contract: ACP/SDK resume, cancel, restart and streams.

Every case is a unit test: ACP peers and app-server children are generated
fakes (stdlib/ACP only), real model traffic is never used. The suite pins the
contracts this package must keep:

* ``ACPBackend.resume`` addresses prompts/cancels at the persisted ACP session,
  reuses an open peer without moving its cwd, and reaps a rejected restore.
* The SDK drains child stderr without deadlock, starts a clean transport after
  a child dies, and rejects/resumes with the durable conversation identity.
* ``initialize -> session/start|resume -> prompt -> cancel -> restart`` keeps
  late answers rejected and durable event cursors replayable.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import queue
import sys
import threading
import time
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

from atlas.tools import app_server  # noqa: E402  (pin before config monkeypatches)
import atlas.tools.local_execution as _local_execution  # noqa: E402,F401

from atlas.runtime.backends import ACPBackend  # noqa: E402

SDK_ROOT = Path(__file__).resolve().parents[2] / "sdk" / "python"
if str(SDK_ROOT) not in sys.path:
    sys.path.insert(0, str(SDK_ROOT))

from atlas_sdk.app_server import AppServer  # noqa: E402
from atlas_sdk.errors import (  # noqa: E402
    AppServerError, SdkProtocolError, TransportClosedError,
)
from atlas_sdk.harness import (  # noqa: E402
    AtlasHarness, AtlasHarnessConfig, finish_reason,
)


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _write_script(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


ACP_AGENT_SCRIPT = r'''
import asyncio
import json
import os
import sys

from acp import Agent, run_agent
from acp.schema import (
    AgentCapabilities, Implementation, InitializeResponse, LoadSessionResponse,
    NewSessionResponse, PromptResponse,
)


class FakeAgent(Agent):
    def __init__(self) -> None:
        self.log_path = sys.argv[1]
        self.minted = 0

    def _rec(self, kind, **fields):
        with open(self.log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": kind, **fields}) + "\n")
            handle.flush()

    async def initialize(self, protocol_version, **kwargs):
        self._rec("initialize", protocol_version=protocol_version)
        return InitializeResponse(
            protocol_version=protocol_version,
            agent_capabilities=AgentCapabilities(load_session=True),
            agent_info=Implementation(name="fake-acp", version="1.0.0"),
        )

    async def new_session(self, cwd, **kwargs):
        self.minted += 1
        session_id = "minted-%d" % self.minted
        self._rec("new_session", cwd=str(cwd), session_id=session_id)
        return NewSessionResponse(session_id=session_id)

    async def load_session(self, cwd, session_id, **kwargs):
        self._rec("load_session", cwd=str(cwd), session_id=session_id)
        if session_id.startswith("missing"):
            raise ValueError("unknown persisted session")
        return LoadSessionResponse()

    async def prompt(self, session_id, prompt, **kwargs):
        text = "".join(getattr(block, "text", "") for block in prompt)
        self._rec("prompt", session_id=session_id, text=text, cwd=os.getcwd())
        await asyncio.sleep(0.01)
        return PromptResponse(stop_reason="end_turn")

    async def cancel(self, session_id, **kwargs):
        self._rec("cancel", session_id=session_id)

    async def close_session(self, session_id, **kwargs):
        self._rec("close_session", session_id=session_id)


if __name__ == "__main__":
    asyncio.run(run_agent(FakeAgent()))
'''


FAKE_APP_SERVER_SCRIPT = r'''
import json
import os
import sys

LOG = os.environ.get("FAKE_APP_SERVER_LOG")


def log(entry):
    if not LOG:
        return
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
        handle.flush()


def emit(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def reply(rid, result=None, error=None):
    frame = {"jsonrpc": "2.0", "id": rid}
    if error is not None:
        frame["error"] = error
    else:
        frame["result"] = result
    emit(frame)


def notify(method, params):
    emit({"jsonrpc": "2.0", "method": method, "params": params})


# More than a 32 KiB pipe buffer before the first read: an undrained stderr
# pipe must deadlock here instead of reaching the initialize request.
sys.stderr.write("FAKE_APP_SERVER_BANNER\n")
for index in range(240):
    sys.stderr.write("stderr-line-%04d-%s\n" % (index, "x" * 1000))
sys.stderr.write("FAKE_APP_SERVER_TAIL\n")
sys.stderr.flush()

sessions = {}
pending_prompts = {}
pending_inputs = {}
next_id = 0

for line in sys.stdin:
    if not line.strip():
        continue
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        continue
    log({"direction": "in", "frame": message})
    method = message.get("method")
    rid = message.get("id")
    params = message.get("params") or {}
    if method == "initialize":
        reply(rid, {"protocolVersion": 1, "serverInfo": {"name": "fake", "version": "1"}})
    elif method == "session/start":
        next_id += 1
        sid = "fake-sid-%d" % next_id
        conversation = params.get("conversation_id") or ("fake-conv-%d" % next_id)
        sessions[sid] = {"conversation_id": conversation,
                         "workspace": params.get("workspace") or os.getcwd()}
        reply(rid, {"session_id": sid, "conversation_id": conversation,
                    "workspace": sessions[sid]["workspace"]})
    elif method == "session/resume":
        conversation = str(params.get("session_id"))
        if conversation == "missing":
            reply(rid, error={"code": -32002, "message": "unknown session"})
            continue
        if conversation == "wrong-echo":
            reply(rid, {"session_id": "fake-resumed-bad", "conversation_id": "other",
                        "workspace": params.get("workspace") or os.getcwd()})
            continue
        next_id += 1
        sid = "fake-resumed-%d" % next_id
        sessions[sid] = {"conversation_id": conversation,
                         "workspace": params.get("workspace") or os.getcwd()}
        reply(rid, {"session_id": sid, "conversation_id": conversation,
                    "workspace": sessions[sid]["workspace"]})
    elif method == "session/prompt":
        sid = params.get("session_id")
        text = params.get("prompt")
        if text == "HOLD":
            pending_prompts[sid] = rid
            notify("session/status", {"session_id": sid, "status": "running"})
            continue
        if text == "BREAK_READER":
            # Kill only the protocol reader (the child stays alive) so the
            # client must replace the unusable transport before restarting.
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
            continue
        if text == "ASK":
            notify("input/request", {
                "session_id": sid, "call_id": "legacy-call",
                "request_id": "durable-req", "prompt": "Continue?",
            })
            pending_inputs["durable-req"] = (rid, sid)
            continue
        for chunk in ("hello ", "from fake"):
            notify("session/event", {"session_id": sid,
                                     "event": {"type": "chunk", "content": chunk}})
        notify("session/event", {"session_id": sid, "event": {
            "type": "message.completed", "content": "hello from fake",
        }})
        reply(rid, {"session_id": sid, "text": "hello from fake", "status": "completed"})
    elif method == "session/cancel":
        sid = params.get("session_id")
        held = pending_prompts.pop(sid, None)
        if held is not None:
            reply(held, {"session_id": sid, "text": "", "status": "cancelled"})
        if rid is not None:
            reply(rid, {"cancelled": held is not None})
    elif method == "input/response":
        request_key = params.get("request_id") or params.get("call_id")
        held = pending_inputs.pop(request_key, None)
        if held is None:
            reply(rid, error={"code": -32602, "message": "input request is no longer pending"})
            continue
        log({"direction": "input-response", "frame": message})
        reply(rid, {"accepted": True})
        prompt_rid, sid = held
        for chunk in ("hello ", "from fake"):
            notify("session/event", {"session_id": sid,
                                     "event": {"type": "chunk", "content": chunk}})
        notify("session/event", {"session_id": sid, "event": {
            "type": "message.completed", "content": "hello from fake",
        }})
        reply(prompt_rid, {"session_id": sid, "text": "hello from fake",
                           "status": "completed"})
    elif method == "session/events":
        sid = params.get("session_id")
        if sid not in sessions:
            reply(rid, error={"code": -32002, "message": "unknown session"})
            continue
        after = int(params.get("after_seq", 0))
        limit = int(params.get("limit", 100))
        events = [{"seq": after + offset + 1, "event_type": "appserver.task",
                   "payload": {"request_id": "cursor-%d" % (after + offset + 1)}}
                  for offset in range(limit)]
        reply(rid, {"session_id": sid,
                    "conversation_id": sessions[sid]["conversation_id"],
                    "after_seq": after, "events": events,
                    "next_cursor": events[-1]["seq"] if events else None})
    elif method == "session/wait":
        reply(rid, {})
    elif method == "session/close":
        sessions.pop(params.get("session_id"), None)
        reply(rid, {"closed": True})
    elif method == "shutdown":
        sys.stderr.write("FAKE_APP_SERVER_SHUTDOWN\n")
        sys.stderr.flush()
        reply(rid, {})
        break
    else:
        reply(rid, error={"code": -32601, "message": "method not found: %s" % method})
'''


def _write_acp_agent(tmp_path: Path) -> tuple[Path, Path]:
    script = _write_script(tmp_path / "fake_acp_agent.py", ACP_AGENT_SCRIPT)
    return script, tmp_path / "acp-peer.jsonl"


def _write_fake_app_server(tmp_path: Path) -> tuple[Path, Path]:
    script = _write_script(tmp_path / "fake_app_server.py", FAKE_APP_SERVER_SCRIPT)
    return script, tmp_path / "app-server-frames.jsonl"


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _processes_running_script(script: Path) -> list:
    import psutil

    target = str(Path(script).resolve()).lower()
    found = []
    for proc in psutil.process_iter(["pid", "cmdline"]):
        try:
            cmdline = [str(part) for part in (proc.info.get("cmdline") or [])]
        except (psutil.Error, OSError):
            continue
        if any(target in part.lower() for part in cmdline):
            found.append(proc)
    return found


async def _wait_no_script_process(script: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _processes_running_script(script):
            return
        await asyncio.sleep(0.1)
    leftover = _processes_running_script(script)
    for proc in leftover:
        try:
            proc.kill()
        except Exception:
            pass
    assert not leftover, f"orphan fake peer(s) survived: {[proc.pid for proc in leftover]}"


async def _drain_until_done(backend: ACPBackend, session) -> list:
    seen = []
    async for event in backend.stream_events(session):
        if event is None:
            break
        seen.append(event.type)
    return seen


async def _close_ack_states(backend: ACPBackend) -> None:
    for session_id in list(backend._states):
        state = backend._states.pop(session_id)
        try:
            await state["manager"].__aexit__(None, None, None)
        except BaseException:
            pass


# ---------------------------------------------------------------------------
# ACPBackend resume contract (real ACP peer over stdio)
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
async def test_acp_resume_binds_prompt_and_cancel_to_persisted_session(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    script, log = _write_acp_agent(tmp_path)
    backend = ACPBackend("fake", sys.executable, [str(script), str(log)])
    try:
        first = await backend.start_session(str(workspace))
        assert first.metadata["acp_session_id"] == first.id
        await backend.send(first, "hello-1")
        assert await _drain_until_done(backend, first) == ["done"]
        await backend.cancel(first)
        await backend.close(first)

        resumed = await backend.resume("persisted-42", str(workspace))
        assert resumed.id == "persisted-42"
        assert resumed.metadata["acp_session_id"] == "persisted-42"
        assert Path(resumed.cwd).resolve() == workspace.resolve()
        await backend.send(resumed, "hello-2")
        assert await _drain_until_done(backend, resumed) == ["done"]
        await backend.cancel(resumed)

        # Re-resuming the open peer must reuse it, not mint another load.
        again = await backend.resume("persisted-42", str(workspace))
        await backend.send(again, "hello-3")
        assert await _drain_until_done(backend, again) == ["done"]
        await backend.cancel(again)

        # A different cwd cannot be silently reported for the live peer.
        with pytest.raises(ValueError, match="already open"):
            await backend.resume("persisted-42", str(other))

        await backend.close(again)
        assert backend._states == {}

        # Reconnect after close restores the persisted id again.
        fourth = await backend.resume("persisted-42", str(workspace))
        await backend.send(fourth, "hello-4")
        assert await _drain_until_done(backend, fourth) == ["done"]
        await backend.close(fourth)
    finally:
        await _close_ack_states(backend)

    rows = _read_jsonl(log)
    loads = [row for row in rows if row["kind"] == "load_session"]
    assert [row["session_id"] for row in loads] == ["persisted-42", "persisted-42"]
    prompts = [row for row in rows if row["kind"] == "prompt"]
    assert [row["session_id"] for row in prompts] == [
        "minted-1", "persisted-42", "persisted-42", "persisted-42",
    ]
    cancels = [row["session_id"] for row in rows if row["kind"] == "cancel"]
    assert cancels == ["minted-1", "persisted-42", "persisted-42"]
    await _wait_no_script_process(script)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_acp_resume_load_failure_cleans_peer_and_stays_usable(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script, log = _write_acp_agent(tmp_path)
    backend = ACPBackend("fake", sys.executable, [str(script), str(log)])
    try:
        with pytest.raises(Exception):
            await backend.resume("missing-7", str(workspace))
        assert backend._states == {}
        await _wait_no_script_process(script, timeout=10)

        resumed = await backend.resume("persisted-7", str(workspace))
        await backend.send(resumed, "after-failure")
        assert await _drain_until_done(backend, resumed) == ["done"]
        await backend.cancel(resumed)
        await backend.close(resumed)
    finally:
        await _close_ack_states(backend)

    rows = _read_jsonl(log)
    loads = [row["session_id"] for row in rows if row["kind"] == "load_session"]
    assert loads == ["missing-7", "persisted-7"]
    assert [row["session_id"] for row in rows if row["kind"] == "prompt"] == ["persisted-7"]
    await _wait_no_script_process(script)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_acp_close_cancels_active_prompt_and_reaps_peer(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script, log = _write_acp_agent(tmp_path)
    backend = ACPBackend("fake", sys.executable, [str(script), str(log)])
    try:
        session = await backend.start_session(str(workspace))
        await backend.send(session, "close while the prompt is in flight")
        # No stream consumption: close must reap the cancelled submit task and
        # the peer instead of leaving either behind.
        await backend.close(session)
        assert backend._states == {}
    finally:
        await _close_ack_states(backend)
    await _wait_no_script_process(script)


# ---------------------------------------------------------------------------
# In-process app-server / ACP lifecycle harness
# ---------------------------------------------------------------------------


class _Memory:
    def __init__(self, rows: dict | None = None, fail_next_update: bool = False):
        self.rows = rows or {}
        self.fail_next_update = fail_next_update

    async def init(self):
        pass

    async def close(self):
        pass

    async def save_conversation_metadata(self, conversation_id, *, title_hint=""):
        self.rows.setdefault(conversation_id, {
            "id": conversation_id, "title": title_hint, "workspace": None,
            "metadata": "{}", "updated_at": "2026-11-14T00:00:00Z",
        })

    async def get_conversation(self, conversation_id):
        return self.rows.get(conversation_id)

    async def update_conversation(self, conversation_id, **values):
        if self.fail_next_update:
            self.fail_next_update = False
            return False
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


class _InstantOrchestrator:
    def __init__(self, **_kwargs):
        pass

    async def run(self, _prompt, _conversation_id, **_kwargs):
        yield {"type": "chunk", "content": "ok"}


class _HoldOrchestrator:
    def __init__(self, **_kwargs):
        pass

    async def run(self, prompt, _conversation_id, **kwargs):
        cancel = kwargs.get("cancel_event")
        if prompt == "HOLD":
            await cancel.wait()
            yield {"type": "chunk", "content": "cancelled"}
            return
        yield {"type": "chunk", "content": "ok"}


class _ApprovalOrchestrator:
    def __init__(self, **_kwargs):
        pass

    async def run(self, _prompt, _conversation_id, **kwargs):
        approval = kwargs.get("approval_callback")
        if approval is None:
            yield {"type": "chunk", "content": "no-approver"}
            return
        decision = await approval("approval-1", "write_file", {"path": "x"})
        yield {"type": "chunk", "content": str(decision)}


class _LineInput:
    def __init__(self):
        self.lines: queue.Queue[str] = queue.Queue()

    def push(self, line: str) -> None:
        self.lines.put(line + "\n" if line else "")

    def readline(self):
        return self.lines.get()


class _CollectingOutput:
    def __init__(self):
        self.items: list[dict] = []
        self._condition = threading.Condition()

    def write(self, line):
        item = json.loads(line)
        with self._condition:
            self.items.append(item)
            self._condition.notify_all()
        return len(line)

    def flush(self):
        pass


class _FixedUuid:
    def __init__(self, value: str):
        self.hex = value.replace("-", "")
        self._value = value

    def __str__(self):
        return self._value


def _install_harness(monkeypatch, tmp_path, stdin, stdout, orchestrator, memory=None):
    memory = memory or _Memory()
    config = SimpleNamespace(
        db_path=tmp_path / "atlas.db", local_execution_permission_mode="full_access",
    )
    monkeypatch.setattr(app_server, "_claim_stdio_channel", lambda: (stdin, stdout))
    monkeypatch.setattr("atlas.memory.MemoryStore", lambda: memory)
    monkeypatch.setattr("atlas.agent.AgentOrchestrator", orchestrator)
    monkeypatch.setattr("atlas.models.ModelManager", lambda: SimpleNamespace())
    monkeypatch.setattr("atlas.task_artifacts.AgentPresetStore", _PresetStore)
    monkeypatch.setattr("atlas.config.get_config", lambda: config)

    async def ready(*_args):
        return SimpleNamespace(status="ready", error=None)

    monkeypatch.setattr("atlas.engine.session_migration.migrate_legacy_sessions", ready)
    return memory


async def _wait_frame(output: _CollectingOutput, predicate, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        with output._condition:
            for item in output.items:
                if predicate(item):
                    return item
        if time.monotonic() >= deadline:
            with output._condition:
                recent = output.items[-20:]
            raise AssertionError(f"timed out waiting for a frame; recent={recent}")
        await asyncio.sleep(0.02)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_acp_lifecycle_cancels_active_prompt_and_then_resumes(tmp_path, monkeypatch):
    cwd = str((tmp_path / "workspace").resolve())
    Path(cwd).mkdir()
    session_id = "pack45-acp-live"
    monkeypatch.setattr(app_server.uuid, "uuid4", lambda: _FixedUuid(session_id))
    stdin, stdout = _LineInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _HoldOrchestrator)
    server = asyncio.create_task(app_server.serve_stdio(protocol="acp"))
    try:
        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": 1}}))
        await _wait_frame(stdout, lambda item: item.get("id") == 1)

        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/new",
                               "params": {"cwd": cwd}}))
        created = await _wait_frame(stdout, lambda item: item.get("id") == 2)
        assert created["result"]["sessionId"] == session_id

        stdin.push(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "session/prompt",
            "params": {"sessionId": session_id,
                       "prompt": [{"type": "text", "text": "HOLD"}]},
        }))
        stdin.push(json.dumps({
            "jsonrpc": "2.0", "method": "session/cancel",
            "params": {"sessionId": session_id},
        }))
        cancelled = await _wait_frame(stdout, lambda item: item.get("id") == 3)
        assert cancelled["result"] == {"stopReason": "cancelled"}

        stdin.push(json.dumps({
            "jsonrpc": "2.0", "id": 6, "method": "session/resume",
            "params": {"sessionId": session_id, "cwd": cwd},
        }))
        resumed = await _wait_frame(stdout, lambda item: item.get("id") == 6)
        assert "result" in resumed, resumed
        assert resumed["result"]["configOptions"][0]["configId"] == "permissionPreset"

        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 7, "method": "session/close",
                               "params": {"sessionId": session_id}}))
        closed = await _wait_frame(stdout, lambda item: item.get("id") == 7)
        assert closed["result"] == {}
        # ACP shuts down on stdin EOF (the `shutdown` method is app-server only).
        stdin.push("")
        await asyncio.wait_for(server, 10)
    finally:
        # Release the in-process reader before the loop's executor shutdown:
        # a blocked to_thread(readline) would otherwise keep pytest alive.
        stdin.push("")
        if not server.done():
            try:
                await asyncio.wait_for(server, 10)
            except BaseException:
                if not server.done():
                    server.cancel()
                    try:
                        await server
                    except BaseException:
                        pass


@pytest.mark.unit
@pytest.mark.asyncio
async def test_app_server_cancel_rejects_late_approval_response(tmp_path, monkeypatch):
    cwd = str((tmp_path / "workspace").resolve())
    Path(cwd).mkdir()
    session_id = "pack45-approval"
    monkeypatch.setattr(app_server.uuid, "uuid4", lambda: _FixedUuid(session_id))
    stdin, stdout = _LineInput(), _CollectingOutput()
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _ApprovalOrchestrator)
    server = asyncio.create_task(app_server.serve_stdio(protocol="app-server"))
    try:
        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                               "params": {"protocolVersion": 1}}))
        await _wait_frame(stdout, lambda item: item.get("id") == 1)
        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/start",
                               "params": {"workspace": cwd}}))
        await _wait_frame(stdout, lambda item: item.get("id") == 2)
        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                               "params": {"session_id": session_id, "prompt": "approve"}}))
        request = await _wait_frame(
            stdout, lambda item: item.get("method") == "approval/request",
        )
        params = request["params"]
        assert params["session_id"] == session_id
        assert params["event_id"] == "approval-1"
        assert params["tool_name"] == "write_file"
        assert params["arguments"] == {"path": "x"}
        request_id = params["request_id"]
        assert request_id

        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 4, "method": "session/cancel",
                               "params": {"session_id": session_id}}))
        await _wait_frame(stdout, lambda item: item.get("id") == 4)
        prompt_response = await _wait_frame(stdout, lambda item: item.get("id") == 3)
        assert prompt_response["result"]["status"] == "cancelled"

        stdin.push(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "approval/response",
            "params": {"request_id": request_id, "choice": "allow"},
        }))
        late = await _wait_frame(stdout, lambda item: item.get("id") == 5)
        assert late["error"]["code"] == -32602
        assert "no longer pending" in late["error"]["message"]

        stdin.push(json.dumps({"jsonrpc": "2.0", "id": 6, "method": "shutdown"}))
        await asyncio.wait_for(server, 10)
    finally:
        # Release the in-process reader before the loop's executor shutdown:
        # a blocked to_thread(readline) would otherwise keep pytest alive.
        stdin.push("")
        if not server.done():
            try:
                await asyncio.wait_for(server, 10)
            except BaseException:
                if not server.done():
                    server.cancel()
                    try:
                        await server
                    except BaseException:
                        pass


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sdk_resume_persist_failure_registers_no_phantom_session(tmp_path, monkeypatch):
    cwd = str((tmp_path / "workspace").resolve())
    Path(cwd).mkdir()
    conversation_id = "pack45-resume-failure"
    monkeypatch.setattr(app_server.uuid, "uuid4", lambda: _FixedUuid(conversation_id))
    memory = _Memory({
        conversation_id: {
            "id": conversation_id, "title": "existing", "workspace": cwd,
            "metadata": "{}", "updated_at": "2026-11-14T00:00:00Z",
        },
    }, fail_next_update=True)
    wire = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": 1}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "session/resume",
                    "params": {"session_id": conversation_id}}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "session/prompt",
                    "params": {"session_id": conversation_id, "prompt": "phantom probe"}}),
        json.dumps({"jsonrpc": "2.0", "id": 4, "method": "session/resume",
                    "params": {"session_id": conversation_id}}),
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "shutdown"}),
    ]
    stdin, stdout = _LineInput(), _CollectingOutput()
    for line in wire:
        stdin.push(line)
    stdin.push("")
    _install_harness(monkeypatch, tmp_path, stdin, stdout, _InstantOrchestrator, memory)
    await asyncio.wait_for(app_server.serve_stdio(protocol="app-server"), 10)

    by_id = {item["id"]: item for item in stdout.items if "id" in item}
    assert by_id[2]["error"]["code"] == -32603
    assert by_id[3]["error"]["code"] == -32602, (
        "a failed resume must not leave a promptable session handle"
    )
    assert by_id[4]["result"]["conversation_id"] == conversation_id


# ---------------------------------------------------------------------------
# Python SDK transport, restart and durable cursor
# ---------------------------------------------------------------------------


def _app_server_env(log: Path) -> dict[str, str]:
    return {**os.environ, "FAKE_APP_SERVER_LOG": str(log), "NO_PROXY": "127.0.0.1,localhost"}


@pytest.mark.unit
def test_sdk_stderr_flood_drains_before_initialize_and_close_reaps_child(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    server = AppServer(
        [sys.executable, str(script)], workspace=tmp_path, env=_app_server_env(log),
        request_timeout=20, shutdown_timeout=1.5,
    ).start()
    process = server._process
    try:
        session = server.new_session()
        result = server.prompt(session.session_id, "hi")
        assert (result.status, result.text) == ("completed", "hello from fake")
    finally:
        started = time.monotonic()
        server.close()
        elapsed = time.monotonic() - started
    assert elapsed < 20, "stderr drain or shutdown deadlocked"
    assert process is not None
    assert process.wait(timeout=0) == 0
    tail = "\n".join(server._stderr_tail)
    assert "FAKE_APP_SERVER_TAIL" in tail or "FAKE_APP_SERVER_SHUTDOWN" in tail
    assert process.poll() is not None
    assert not _processes_running_script(script)


@pytest.mark.unit
def test_sdk_restart_replaces_live_child_whose_reader_died(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    server = AppServer(
        [sys.executable, str(script)], workspace=tmp_path, env=_app_server_env(log),
        request_timeout=20, shutdown_timeout=1.0,
    ).start()
    first_process = server._process
    try:
        session = server.new_session()
        with pytest.raises(TransportClosedError):
            server.prompt(session.session_id, "BREAK_READER")
        assert first_process.poll() is None, "the fake child must still be alive"
        deadline = time.monotonic() + 10
        while server._reader_error is None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server._reader_error is not None

        server.start()
        second_process = server._process
        assert second_process is not None and second_process is not first_process
        with pytest.raises(TimeoutError):
            server.next_notification(timeout_seconds=0.1)
        new_session = server.new_session()
        result = server.prompt(new_session.session_id, "hi")
        assert (result.status, result.text) == ("completed", "hello from fake")
    finally:
        server.close()
    assert first_process.poll() is not None
    assert second_process is not None and second_process.wait(timeout=0) == 0
    assert not _processes_running_script(script)


@pytest.mark.unit
def test_sdk_restart_clears_stale_failure_and_replays_cursor(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    server = AppServer(
        [sys.executable, str(script)], workspace=tmp_path, env=_app_server_env(log),
        request_timeout=20, shutdown_timeout=1.0,
    ).start()
    first_process = server._process
    try:
        session = server.new_session()
        server.prompt(session.session_id, "before restart")
        first_process.kill()
        first_process.wait(timeout=10)
        deadline = time.monotonic() + 10
        while server._reader_error is None and time.monotonic() < deadline:
            time.sleep(0.02)
        with pytest.raises(TransportClosedError):
            while True:
                server.next_notification(timeout_seconds=0.5)

        server.start()
        second_process = server._process
        assert second_process is not None and second_process is not first_process
        # The old child's failure frame must not poison the new transport.
        with pytest.raises(TimeoutError):
            server.next_notification(timeout_seconds=0.1)

        resumed = server.resume_session("conv-after-restart", workspace=tmp_path)
        assert (resumed.conversation_id, resumed.session_id) == (
            "conv-after-restart", "fake-resumed-1",
        )
        page = server.session_events(resumed.session_id, after_seq=7, limit=2)
        assert [event.seq for event in page.events] == [8, 9]
        assert page.next_cursor == 9
        result = server.prompt(resumed.session_id, "after restart")
        assert (result.status, result.text) == ("completed", "hello from fake")
    finally:
        server.close()
    assert second_process is not None
    assert second_process.wait(timeout=0) == 0
    assert first_process.poll() is not None
    assert not _processes_running_script(script)


@pytest.mark.unit
def test_sdk_input_response_uses_request_id_without_legacy_duplicate(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    server = AppServer(
        [sys.executable, str(script)], workspace=tmp_path, env=_app_server_env(log),
        request_timeout=20,
    ).start()
    try:
        session = server.new_session()
        result = server.prompt(session.session_id, "ASK", answer=lambda _params: "yes")
        assert result.status == "completed"
    finally:
        server.close()
    rows = _read_jsonl(log)
    replies = [row["frame"] for row in rows if row["direction"] == "input-response"]
    assert len(replies) == 1
    assert replies[0]["params"] == {"value": "yes", "request_id": "durable-req"}
    assert "call_id" not in replies[0]["params"]


@pytest.mark.unit
def test_sdk_resume_rejects_server_echoing_a_different_conversation(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    server = AppServer(
        [sys.executable, str(script)], workspace=tmp_path, env=_app_server_env(log),
        request_timeout=20,
    ).start()
    try:
        with pytest.raises(RuntimeError, match="different conversation"):
            server.resume_session("wrong-echo")
    finally:
        server.close()


@pytest.mark.unit
def test_harness_resume_reads_durable_cursor_and_final_events(tmp_path):
    script, log = _write_fake_app_server(tmp_path)
    harness = AtlasHarness(AtlasHarnessConfig(
        executable=[sys.executable, str(script)], workspace=str(tmp_path),
        request_timeout_seconds=20, env={"FAKE_APP_SERVER_LOG": str(log)},
    ))
    try:
        session = harness.resume_session("conv-harness")
        page = session.events(after_seq=5, limit=2)
        assert page.conversation_id == "conv-harness"
        assert [event.seq for event in page.events] == [6, 7]
        assert page.next_cursor == 7
        result = session.run("hi")
        assert result.final_response == "hello from fake"
        assert result.finish_reason == "completed"
        assert any(event.get("type") == "message.completed" for event in result.events)
        assert any(notification.method == "session/event"
                   for notification in result.notifications)
    finally:
        harness.close()
    resume_rows = [
        row for row in _read_jsonl(log)
        if row["direction"] == "in"
        and row["frame"].get("method") == "session/resume"
    ]
    assert resume_rows[0]["frame"]["params"]["session_id"] == "conv-harness"


@pytest.mark.unit
def test_finish_reason_accepts_atlas_durable_turn_end_reason():
    assert finish_reason([{
        "event_type": "turn/end", "payload": {"reason": "completed"},
    }]) == "completed"
    assert finish_reason([{
        "event_type": "turn/end", "payload": {"reason": "user_interrupted"},
    }]) == "cancelled"
    assert finish_reason([{
        "event_type": "turn/end", "payload": {"reason": "failed"},
    }]) == "error"
    assert finish_reason([{
        "event_type": "turn/end", "payload": {"reason": "timeout"},
    }]) == "timeout"
    assert finish_reason([{
        "type": "turn/end", "data": {"reason": {"kind": "stop"}},
    }]) == "stop"
    with pytest.raises(SdkProtocolError):
        finish_reason([{"type": "turn/end", "data": {"reason": {}}}])