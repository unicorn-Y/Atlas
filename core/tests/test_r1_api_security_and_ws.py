"""R1-1 hardening acceptance tests.

Covers the API security surface (dashboard token issuance, origin guard,
config/secrets redaction), run_id path confinement, ephemeral isolation, the
runtime WebSocket protocol, lifespan-owned background teardown, and the Windows
hardline floor. Every test is unit-marked because ``pyproject.toml`` defaults to
``-m unit``; an unmarked test would be silently deselected.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import secrets_store
from atlas.api import config_editor_router
from atlas.api import runtime_ws_router
from atlas.api import secrets_router
from atlas.api.app_services import AppServices
from atlas.api.dashboard_router import router as dashboard_router
from atlas.api.runtime import RunState, RuntimeManager
from atlas.api.ws_protocol import validate
from atlas.config import AtlasConfig
from atlas.memory import MemoryStore
from atlas.origin_guard import NullOriginTokenCors, OriginGuard
from atlas.task_artifacts import TomlRecordStore
from tests.conftest import API_TOKEN

pytestmark = pytest.mark.unit


@pytest.fixture
def dashboard_client(monkeypatch, tmp_path):
    from atlas import dashboard_access

    monkeypatch.setattr(dashboard_access, "control_path", lambda: tmp_path / "dashboard.json")
    app = FastAPI()
    app.add_middleware(OriginGuard)
    app.include_router(dashboard_router)
    app.state.services = AppServices(
        runtime_mgr=SimpleNamespace(runs={}),
        startup=SimpleNamespace(snapshot=lambda: {"api": "ready"}),
    )
    return TestClient(app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1:8765")


# ---------------------------------------------------------------------------
# 1. Dashboard token issuance cannot be reached cross-site
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_dashboard_access_rejects_null_and_cross_site_origins(dashboard_client):
    null_origin = dashboard_client.post("/api/dashboard/access", headers={"Origin": "null"})
    assert null_origin.status_code == 403
    cross_site = dashboard_client.post(
        "/api/dashboard/access",
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert cross_site.status_code == 403
    assert dashboard_client.post("/api/dashboard/access").status_code == 401
    assert dashboard_client.post(
        "/api/dashboard/access", headers={"X-Atlas-Api-Token": API_TOKEN},
    ).status_code == 200


@pytest.mark.unit
def test_dashboard_reads_reject_null_and_cross_site_even_with_token(dashboard_client):
    from atlas import dashboard_access

    token, _ = dashboard_access.create_access(port=8765, pid=42, owns_server=False)
    headers = {"X-Atlas-Dashboard-Token": token}
    assert dashboard_client.get(
        "/api/dashboard/status", headers={**headers, "Origin": "null"},
    ).status_code == 403
    assert dashboard_client.get(
        "/api/dashboard/status",
        headers={**headers, "Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    ).status_code == 403
    # Same-origin navigation/API reads still work.
    assert dashboard_client.get("/api/dashboard/status", headers=headers).status_code == 200


# ---------------------------------------------------------------------------
# 2. Redaction: full dotted paths, config editor never echoes plaintext
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_scrub_keeps_full_dotted_path_through_dicts_and_lists():
    scrubbed = secrets_store.scrub({
        "web": {"keys": {"bocha": "secret123"}},
        "tokens": ["tok_abc"],
        "max_output_tokens": "8192",
    })
    dumped = json.dumps(scrubbed, ensure_ascii=False)
    assert "secret123" not in dumped
    assert "tok_abc" not in dumped
    assert scrubbed["max_output_tokens"] == "8192"
    assert scrubbed["web"]["keys"]["bocha"] != "secret123"
    assert scrubbed["tokens"][0] != "tok_abc"


@pytest.mark.unit
async def test_config_editor_masks_config_and_settings(monkeypatch, tmp_path):
    config_path = tmp_path / "config" / "atlas.toml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(
        "# keep this comment\n"
        "[web.keys]\n"
        'bocha = "secret123"  # search key\n'
        "[models]\n"
        'gateway_key = "secret456"\n'
        "max_output_tokens = 8192\n"
        "[tokens]\n"
        'items = ["tok_abc"]\n',
        encoding="utf-8",
    )
    settings_path = tmp_path / "user-settings.json"
    settings_path.write_text(
        json.dumps({"tokens": ["tok_abc"], "custom_models": [{"api_key": "secret789"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config_editor_router.config_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(config_editor_router.config_module, "USER_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(
        config_editor_router.config_module, "get_config",
        lambda: SimpleNamespace(raw={
            "web": {"keys": {"bocha": "secret123"}}, "tokens": ["tok_abc"],
        }),
    )

    state = await config_editor_router.get_main_config()
    combined = json.dumps(state, ensure_ascii=False)
    for secret in ("secret123", "secret456", "secret789", "tok_abc"):
        assert secret not in combined
    # The non-secret part of the document survives, formatting comment included.
    assert "# keep this comment" in state["config_text"]
    assert "max_output_tokens = 8192" in state["config_text"]


@pytest.mark.unit
async def test_config_editor_save_restores_masked_placeholders(monkeypatch, tmp_path):
    config_path = tmp_path / "atlas.toml"
    config_path.write_text(
        "[web.keys]\nbocha = \"secret123\"\n[models]\ngateway_key = \"secret456\"\n",
        encoding="utf-8",
    )
    settings_path = tmp_path / "user-settings.json"
    settings_path.write_text(json.dumps({"tokens": ["tok_abc"]}), encoding="utf-8")
    monkeypatch.setattr(config_editor_router.config_module, "CONFIG_PATH", config_path)
    monkeypatch.setattr(config_editor_router.config_module, "USER_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(
        config_editor_router.config_module, "get_config",
        lambda: SimpleNamespace(raw={"web": {"keys": {"bocha": "secret123"}}}),
    )
    monkeypatch.setattr(config_editor_router.config_module, "reload_config", lambda: None)

    state = await config_editor_router.get_main_config()
    assert "***" in state["config_text"]
    await config_editor_router.save_main_config(
        config_editor_router.TextBody(text=state["config_text"]),
    )
    assert 'bocha = "secret123"' in config_path.read_text(encoding="utf-8")
    assert 'gateway_key = "secret456"' in config_path.read_text(encoding="utf-8")

    await config_editor_router.save_user_settings(
        config_editor_router.TextBody(text=state["settings_text"]),
    )
    saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved_settings["tokens"] == ["tok_abc"]


@pytest.mark.unit
def test_secrets_reveal_requires_local_confirmation(monkeypatch, tmp_path):
    monkeypatch.setattr(secrets_store, "reveal_secret", lambda name: "secret123")
    app = FastAPI()
    app.include_router(secrets_router.router)
    client = TestClient(app, client=("127.0.0.1", 50000))

    assert client.post("/api/secrets/TEST/reveal").status_code == 403
    confirmed = client.post(
        "/api/secrets/TEST/reveal", headers={"X-Atlas-Local-Confirm": "true"},
    )
    assert confirmed.status_code == 200
    tokened = client.post(
        "/api/secrets/TEST/reveal", headers={"X-Atlas-Api-Token": API_TOKEN},
    )
    assert tokened.status_code == 200
    # A remote client cannot reveal even with the marker.
    remote = TestClient(app, client=("192.0.2.9", 50000))
    assert remote.post(
        "/api/secrets/TEST/reveal", headers={"X-Atlas-Local-Confirm": "true"},
    ).status_code == 403


@pytest.mark.unit
def test_null_origin_cors_is_scoped_to_token_bearing_requests():
    app = FastAPI()

    @app.post("/api/ping")
    async def ping():
        return {"ok": True}

    app.add_middleware(OriginGuard)
    app.add_middleware(NullOriginTokenCors)
    client = TestClient(app, client=("127.0.0.1", 50000))

    preflight = client.options("/api/ping", headers={
        "Origin": "null",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "null"
    assert "access-control-allow-credentials" not in preflight.headers

    unauthenticated = client.post("/api/ping", headers={"Origin": "null"})
    assert unauthenticated.status_code == 403
    authenticated = client.post(
        "/api/ping", headers={"Origin": "null", "X-Atlas-Api-Token": API_TOKEN},
    )
    assert authenticated.status_code == 200
    assert authenticated.headers["access-control-allow-origin"] == "null"
    assert "access-control-allow-credentials" not in authenticated.headers


# ---------------------------------------------------------------------------
# 3. run_id is a token, not a path
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_attachment_paths_reject_traversal_and_absolute_run_ids(monkeypatch, tmp_path):
    from atlas.api.run_drive import _validated_file_attachments

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    files = [{
        "name": "blob.bin",
        "mime": "application/octet-stream",
        "data_base64": base64.b64encode(b"not text").decode("ascii"),
    }]
    for bad_run_id in ("../escape", "C:/temp/x", "..\\escape", "/absolute", "a/b"):
        with pytest.raises(ValueError):
            _validated_file_attachments(files, bad_run_id, "content")
    assert not (tmp_path / "escape").exists()
    assert not (tmp_path / ".atlas" / "escape").exists()

    _content, stored = _validated_file_attachments(files, "run-safe_1", "content")
    root = (tmp_path / ".atlas" / "attachments").resolve()
    assert stored and Path(stored[0]).is_relative_to(root)

    bad_name = [{**files[0], "name": "bad\x00.bin"}]
    with pytest.raises(ValueError):
        _validated_file_attachments(bad_name, "run-safe_1", "content")


@pytest.mark.unit
async def test_run_start_rejects_unsafe_run_id(monkeypatch, tmp_path):
    from atlas import server

    runtime, sent = _run_env(monkeypatch, tmp_path)
    for bad_run_id in ("../escape", "C:/temp/x"):
        await server._handle_run_start(
            "conn", {"run_id": bad_run_id, "content": "hello"},
        )
        assert bad_run_id not in runtime.runs
    failed = [env for env in sent if env.get("event") == "run.failed"]
    assert len(failed) == 2
    assert all(env["data"]["category"] == "validation" for env in failed)


@pytest.mark.unit
async def test_duplicate_run_start_is_single_flight(monkeypatch, tmp_path):
    from atlas import server
    from atlas.api import run_drive

    store = MemoryStore(tmp_path / "memory.db")
    await store.init()
    conversation = await store.create_conversation("source")
    runtime, sent = _run_env(monkeypatch, tmp_path, memory=store)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_scope(*args, **kwargs):
        entered.set()
        await release.wait()
        return (None, [])

    monkeypatch.setattr(run_drive, "_resolve_project_skill_scope", blocked_scope)
    payload = {
        "run_id": "duplicate-run", "conversation_id": conversation, "content": "hello",
    }
    first = asyncio.create_task(server._handle_run_start("conn-1", dict(payload)))
    await asyncio.wait_for(entered.wait(), 2)
    await server._handle_run_start("conn-2", dict(payload))

    failed = [env for env in sent if env.get("event") == "run.failed"]
    assert failed and "already starting" in failed[-1]["data"]["detail"]
    release.set()
    await first
    await runtime.runs["duplicate-run"].task
    await store.close()


# ---------------------------------------------------------------------------
# 4. Ephemeral isolation and read-only monotonicity in run_drive
# ---------------------------------------------------------------------------

def _run_env(monkeypatch, tmp_path, memory=None):
    from atlas import server

    runtime = RuntimeManager()
    sent: list[dict] = []

    async def spy_send(conn_id: str, envelope: dict) -> None:
        sent.append(envelope)

    async def spy_send_run(run, envelope: dict, fallback_conn_id: str) -> None:
        sent.append(envelope)

    async def no_run(conn_id, run, content, model_id, **kwargs) -> None:
        return None

    monkeypatch.setattr(runtime, "send", spy_send)
    monkeypatch.setattr(runtime, "send_run", spy_send_run)
    monkeypatch.setattr(server, "runtime_mgr", runtime)
    monkeypatch.setattr(server, "memory", memory)
    monkeypatch.setattr(server, "model_mgr", SimpleNamespace(current_model="model"))
    monkeypatch.setattr(server, "_task_store", lambda kind: TomlRecordStore(tmp_path / "data", kind))
    monkeypatch.setattr(server, "_execute_run", no_run)
    return runtime, sent


@pytest.mark.unit
async def test_ephemeral_run_without_workspace_is_read_only(monkeypatch, tmp_path):
    from atlas import server

    store = MemoryStore(tmp_path / "memory.db")
    await store.init()
    conversation = await store.create_conversation("source")
    runtime, sent = _run_env(monkeypatch, tmp_path, memory=store)

    await server._handle_run_start("conn", {
        "run_id": "ephemeral-noworkspace",
        "conversation_id": conversation,
        "content": "side question",
        "ephemeral": True,
        "ephemeral_blank": True,
    })
    run = runtime.runs["ephemeral-noworkspace"]
    await run.task

    assert run.ephemeral is True
    assert run.read_only is True
    assert run.conversation_id == "ephemeral-ephemeral-noworkspace"
    assert run.ephemeral_source == run.conversation_id
    assert await store.get_conversation(run.conversation_id) is None
    assert any(env.get("event") == "rules.loaded" for env in sent)
    assert not any(env.get("event") == "rules.trust_required" for env in sent)
    await store.close()


@pytest.mark.unit
async def test_ephemeral_run_with_ssh_workspace_is_read_only(monkeypatch, tmp_path):
    from atlas import server
    from atlas.api import workspace_router

    async def no_rules(root: str):
        return {"root": root, "files": []}

    monkeypatch.setattr(workspace_router, "collect_workspace_rules", no_rules)
    store = MemoryStore(tmp_path / "memory.db")
    await store.init()
    conversation = await store.create_conversation("source")
    runtime, sent = _run_env(monkeypatch, tmp_path, memory=store)

    await server._handle_run_start("conn", {
        "run_id": "ephemeral-ssh",
        "conversation_id": conversation,
        "content": "side question",
        "workspace": "ssh://host/srv/app",
        "ephemeral": True,
        "ephemeral_blank": True,
    })
    run = runtime.runs["ephemeral-ssh"]
    await run.task

    assert run.ephemeral is True
    assert run.read_only is True
    assert run.workspace == "ssh://host/srv/app"
    assert run.conversation_id == "ephemeral-ephemeral-ssh"
    stored = await store.get_conversation(conversation)
    assert stored is not None and stored["workspace"] is None
    assert any(env.get("event") == "rules.loaded" for env in sent)
    await store.close()


@pytest.mark.unit
async def test_read_only_permission_mode_survives_a_normal_profile(monkeypatch, tmp_path):
    from atlas import server

    store = MemoryStore(tmp_path / "memory.db")
    await store.init()
    conversation = await store.create_conversation("source")
    runtime, _sent = _run_env(monkeypatch, tmp_path, memory=store)

    await server._handle_run_start("conn", {
        "run_id": "read-only-profile",
        "conversation_id": conversation,
        "content": "inspect only",
        "permission_mode": "read_only",
        "profile_id": "default",
    })
    run = runtime.runs["read-only-profile"]
    await run.task

    assert run.profile_id == "default"
    assert run.permission_mode == "read_only"
    assert run.read_only is True
    await store.close()


# ---------------------------------------------------------------------------
# 5. /ws/chat stays open across approval and dead routes now dispatch
# ---------------------------------------------------------------------------

def _ws_app(services: AppServices) -> FastAPI:
    app = FastAPI()
    app.include_router(runtime_ws_router.router)
    app.state.services = services
    services.runtime_mgr.services = services
    return app


def _ws_services() -> AppServices:
    return AppServices(runtime_mgr=RuntimeManager())


@pytest.mark.unit
def test_ws_approval_response_keeps_connection_open():
    services = _ws_services()
    run = RunState("run-approval", "conversation", "model")
    run.approval_contexts["approval-1"] = {}
    services.runtime_mgr.runs[run.run_id] = run

    with TestClient(_ws_app(services)) as client:
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_text(json.dumps({
                "type": "approval.response", "event_id": "approval-1", "choice": "allow",
            }))
            answered = ws.receive_json()
            assert answered["event"] == "approval.responded"
            # The old handler ended with ``break`` and closed the loop. A second
            # round trip on the same socket proves it now stays open.
            ws.send_text(json.dumps({"type": "run.pause", "run_id": run.run_id}))
            paused = ws.receive_json()
            assert paused["event"] == "run.paused"
            assert run.status == "paused"


@pytest.mark.unit
def test_ws_dead_run_lifecycle_routes_dispatch():
    services = _ws_services()
    run = RunState("run-lifecycle", "conversation", "model")
    services.runtime_mgr.runs[run.run_id] = run

    with TestClient(_ws_app(services)) as client:
        with client.websocket_connect("/ws/chat") as ws:
            for message, expected in (
                ({"type": "run.pause", "run_id": run.run_id}, "run.paused"),
                ({"type": "run.resume", "run_id": run.run_id}, "run.resumed"),
                ({"type": "run.background", "run_id": run.run_id}, "run.background"),
                ({"type": "run.foreground", "run_id": run.run_id}, "run.background"),
            ):
                ws.send_text(json.dumps(message))
                frame = ws.receive_json()
                assert frame["type"] == "agent_event"
                assert frame["event"] == expected
                assert frame.get("event") != "protocol.error"
            assert run.background is False


@pytest.mark.unit
def test_ws_bad_json_and_run_start_errors_keep_socket_open():
    services = _ws_services()
    run = RunState("run-alive", "conversation", "model")
    services.runtime_mgr.runs[run.run_id] = run

    async def broken_start(conn_id, data, manager):
        raise ValueError("bad config override")

    services.runtime_start_handler = broken_start

    with TestClient(_ws_app(services)) as client:
        with client.websocket_connect("/ws/chat") as ws:
            ws.send_text("{not json")
            assert ws.receive_json()["type"] == "protocol.error"
            ws.send_text(json.dumps({
                "type": "run.start", "run_id": "run-broken",
                "conversation_id": "conversation", "content": "hello",
            }))
            failed = ws.receive_json()
            assert failed["event"] == "run.failed"
            assert "bad config override" in failed["data"]["detail"]
            ws.send_text(json.dumps({"type": "run.pause", "run_id": run.run_id}))
            assert ws.receive_json()["event"] == "run.paused"
            # An unsafe run_id is a protocol error, not a dropped connection.
            ws.send_text(json.dumps({
                "type": "run.start", "run_id": "C:/temp/x",
                "conversation_id": "conversation", "content": "hello",
            }))
            assert ws.receive_json()["type"] == "protocol.error"


@pytest.mark.unit
def test_protocol_accepts_aliases_and_dead_routes():
    payload, error = validate({"type": "subtask.message", "subtask_id": "s", "text": "more"})
    assert error is None and payload["content"] == "more"

    payload, error = validate({"type": "input.response", "event_id": "e", "text": "answer"})
    assert error is None and payload["value"] == "answer"
    payload, error = validate({"type": "input.response", "event_id": "e", "answers": ["a"]})
    assert error is None and payload["value"] == ["a"]

    payload, error = validate({
        "type": "run.plan.approve", "run_id": "r", "event_id": "plan:r", "edits": "x",
    })
    assert error is None and payload["run_id"] == "r"

    payload, error = validate({"type": "rules.trust", "run_id": "r", "event_id": "e", "trust": True})
    assert error is None and payload["trust"] is True

    for dead in ("run.pause", "run.resume", "run.background", "run.foreground"):
        assert validate({"type": dead, "run_id": "r"})[1] is None
    assert validate({"type": "run.pause", "run_id": "../x"})[1] is not None


# ---------------------------------------------------------------------------
# 6. Lifespan owns dream scheduler + PTY teardown; no dead on_event handlers
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_lifespan_starts_and_stops_owned_background_services(monkeypatch):
    from atlas.api import application, memory_library_router

    calls: list[str] = []

    async def fake_start() -> None:
        calls.append("dream.start")

    async def fake_stop() -> None:
        calls.append("dream.stop")

    class Pty:
        async def close_all(self):
            calls.append("pty.close_all")
            return []

    monkeypatch.setattr(memory_library_router, "start_memory_services", fake_start)
    monkeypatch.setattr(memory_library_router, "stop_memory_services", fake_stop)

    services = AppServices()
    services.terminal_pty_manager = Pty()

    @asynccontextmanager
    async def base_lifespan(app):
        yield

    app = application.create_app(lifespan=base_lifespan, services=services)
    assert app.router.on_startup == []
    assert app.router.on_shutdown == []
    with TestClient(app):
        assert calls == ["dream.start"]
    assert calls == ["dream.start", "dream.stop", "pty.close_all"]


# ---------------------------------------------------------------------------
# 7. AST guard: the ephemeral block belongs to the handler body, not an If
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_run_drive_ephemeral_block_is_at_handler_level():
    from atlas.api import run_drive

    source = Path(run_drive.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node

    wanted = {
        'data.get("ephemeral") is True': ast.If,
        "context_files and not run.workspace": ast.If,
        "rule_roots = list(dict.fromkeys([*([run.workspace]": ast.Assign,
    }
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.Assign)):
            segment = ast.get_source_segment(source, node) or ""
            for marker, node_type in wanted.items():
                if not isinstance(node, node_type) or marker not in segment:
                    continue
                if node_type is ast.If and marker not in (ast.get_source_segment(source, node.test) or ""):
                    continue
                found.add(marker)
                parent = parents[node]
                assert isinstance(parent, ast.AsyncFunctionDef), (
                    f"{marker} at line {node.lineno} is nested inside "
                    f"{type(parent).__name__}, not the handler body"
                )
                assert parent.name == "_handle_run_start_inner"
    assert found == set(wanted)


# ---------------------------------------------------------------------------
# 8. Default bind address + Windows hardline floor
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_server_host_defaults_to_loopback():
    assert AtlasConfig({}).server_host == "127.0.0.1"


@pytest.mark.unit
def test_windows_irreversible_commands_hit_the_hardline_floor():
    from atlas.safety.detection import assess

    for command in (
        "Format-Volume -DriveLetter D",
        "Clear-Disk -Number 0 -RemoveData",
        "diskpart /s wipe.txt",
        "format d: /fs:ntfs",
        "vssadmin delete shadows /all",
        "bcdedit /set recoveryenabled no",
        r"rd /s /q C:\Windows",
        r"rd /s /q C:\\",
    ):
        result = assess("local_shell", {"command": command}, workspace=None)
        assert result.floor, f"should be a non-overridable floor: {command}"

    from atlas.safety.atlas_detection import detect_dangerous_command

    for command in ("powershell -ec ZQBjAGgAbwA=", "Remove-Item -rec C:\\data", "Remove-Item -fo C:\\x"):
        assert detect_dangerous_command(command)[0], command


@pytest.mark.unit
def test_atlas_credential_paths_are_sensitive_write_targets():
    from atlas.safety.detection import assess

    for command in (
        "echo x > data/secrets.key",
        "echo x > data/secrets.enc",
        "echo x > data/runtime/api-token",
        "echo x > data/trusted-workspaces.json",
    ):
        assert assess("local_shell", {"command": command}, workspace=None).dangerous, command