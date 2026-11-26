"""W9-1: MCP OAuth management, stream degradation frame, completion message id."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from atlas.api import event_names
from atlas.mcp import oauth_service
from atlas.mcp.oauth import InMemoryCredentialSource, OAuthGrant, OAuthTokens
from atlas.models.stream_degradation_bridge import install_stream_degradation_bridge
from atlas.models.stream_resilience import (
    StreamDegradation,
    StreamResilienceManager,
)


async def _async_noop(*_args, **_kwargs):
    return {}


class _FakeMemory:
    async def save_conversation_metadata(self, *_args, **_kwargs):
        return None

    async def update_conversation_title(self, *_args, **_kwargs):
        return None

    async def get_conversation(self, *_args, **_kwargs):
        return {}


@pytest.fixture(autouse=True)
def _reset_oauth_module_state():
    oauth_service._TASKS.clear()
    oauth_service._RESULTS.clear()
    oauth_service._URLS.clear()
    yield
    oauth_service._TASKS.clear()
    oauth_service._RESULTS.clear()
    oauth_service._URLS.clear()


def _grant_payload(*, expires_at: float | None, refresh: bool) -> dict[str, object]:
    tokens: dict[str, object] = {
        "access_token": "super-secret-access",
        "token_type": "Bearer",
        "scope": "read",
    }
    if expires_at is not None:
        tokens["expires_at"] = expires_at
    if refresh:
        tokens["refresh_token"] = "super-secret-refresh"
    return {
        "version": 1,
        "type": "mcp-oauth-grant",
        "server_url": "https://mcp.example.com/mcp",
        "tokens": tokens,
    }


@pytest.mark.unit
def test_oauth_status_reports_state_without_token_material(monkeypatch) -> None:
    now = time.time()
    source = InMemoryCredentialSource(records={
        oauth_service.default_record_key("srv"): _grant_payload(
            expires_at=now + 600, refresh=True,
        ),
    })
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: source)
    status = oauth_service.oauth_status("srv", now=now)
    assert status["authorized"] is True
    assert status["has_access_token"] is True
    assert status["has_refresh_token"] is True
    assert status["needs_reauth"] is False
    assert status["expires_in_seconds"] > 0
    serialized = json.dumps(status)
    assert "super-secret" not in serialized


@pytest.mark.unit
def test_oauth_status_expired_grant_without_refresh_needs_reauth(monkeypatch) -> None:
    now = time.time()
    source = InMemoryCredentialSource(records={
        oauth_service.default_record_key("srv"): _grant_payload(
            expires_at=now - 10, refresh=False,
        ),
    })
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: source)
    status = oauth_service.oauth_status("srv", now=now)
    assert status["authorized"] is True
    assert status["needs_reauth"] is True
    assert status["expires_in_seconds"] == 0
    assert "super-secret" not in json.dumps(status)


@pytest.mark.unit
def test_oauth_status_missing_grant_and_invalid_record(monkeypatch) -> None:
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: InMemoryCredentialSource())
    missing = oauth_service.oauth_status("srv")
    assert missing["authorized"] is False
    assert missing["needs_reauth"] is False
    malformed = InMemoryCredentialSource(records={
        oauth_service.default_record_key("srv"): {"type": "not-a-grant"},
    })
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: malformed)
    broken = oauth_service.oauth_status("srv")
    assert broken["authorized"] is False
    assert broken["invalid_reason"]


@pytest.mark.unit
async def test_authorize_server_returns_url_and_never_tokens(monkeypatch) -> None:
    opened: list[str] = []

    async def fake_authorize(**kwargs):
        opener = kwargs["opener"]
        await opener("https://auth.example.com/authorize?state=x")
        return OAuthGrant(
            server_url="https://mcp.example.com/mcp",
            tokens=OAuthTokens(
                access_token="secret-access", refresh_token="secret-refresh",
                scope="read", expires_at=time.time() + 600,
            ),
        )

    monkeypatch.setattr(oauth_service, "authorize_mcp_server", fake_authorize)
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: InMemoryCredentialSource())
    outcome = await oauth_service.authorize_server(
        "srv", "https://mcp.example.com/mcp",
        store=SimpleNamespace(delete_record=lambda key: None),
        open_browser=False,
        opener=opened.append,
        timeout=30,
    )
    assert outcome["status"] in {"pending", "authorized"}
    assert outcome["authorization_url"].startswith("https://auth.example.com/authorize")
    assert "secret-access" not in json.dumps(outcome)
    assert "secret-refresh" not in json.dumps(outcome)
    status = oauth_service.oauth_status("srv")
    assert status["authorization_url"] == ""
    assert status["flow_status"] == "authorized"


@pytest.mark.unit
async def test_cancel_pending_preserves_existing_grant(monkeypatch) -> None:
    async def authorize(**kwargs):
        await kwargs["opener"]("https://auth.example.com/authorize?state=initial")
        await asyncio.Future()

    source = InMemoryCredentialSource(records={
        oauth_service.default_record_key("pending"): _grant_payload(expires_at=None, refresh=False),
    })
    monkeypatch.setattr(oauth_service, "authorize_mcp_server", authorize)
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: source)
    outcome = await oauth_service.authorize_server(
        "pending", "https://mcp.example.com/mcp", store=object(), open_browser=False,
    )
    assert outcome["status"] == "pending"
    assert await oauth_service.cancel_pending("pending") is True
    assert await oauth_service.cancel_pending("pending") is False
    status = oauth_service.oauth_status("pending")
    assert status["authorization_url"] == ""
    assert status["flow_status"] == "cancelled"
    assert status["authorized"] is True


@pytest.mark.unit
async def test_authorize_server_rejects_non_http_url() -> None:
    with pytest.raises(oauth_service.McpOAuthError) as excinfo:
        await oauth_service.authorize_server("srv", "")
    assert excinfo.value.code == "server_has_no_url"


@pytest.mark.unit
def test_revoke_tokens_deletes_record(monkeypatch) -> None:
    deleted: list[str] = []
    source = InMemoryCredentialSource(records={
        oauth_service.default_record_key("srv"): _grant_payload(expires_at=None, refresh=False),
    })
    monkeypatch.setattr(oauth_service, "_source", lambda name, store: source)
    def delete(key: str) -> None:
        deleted.append(key)
        source.records.clear()

    store = SimpleNamespace(delete_record=delete)
    assert oauth_service.revoke_tokens("srv", store=store) is True
    assert deleted == [oauth_service.default_record_key("srv")]
    assert oauth_service.revoke_tokens("srv", store=store) is False


@pytest.mark.unit
async def test_legacy_file_token_storage_reads_but_never_writes_plaintext(
    tmp_path: Path, monkeypatch,
) -> None:
    from atlas.mcp.oauth.sdk_bridge import FileTokenStorage

    legacy = tmp_path / "srv.json"
    legacy.write_text(json.dumps({
        "tokens": {"access_token": "legacy-access", "token_type": "Bearer"},
    }), encoding="utf-8")
    before = legacy.read_text(encoding="utf-8")
    captured: list[tuple[str, str]] = []
    import atlas.secrets_store as secrets_store

    monkeypatch.setattr(secrets_store, "resolve_secret", lambda name: None)
    monkeypatch.setattr(
        secrets_store, "set_secret",
        lambda name, value, description="": captured.append((name, value)),
    )
    storage = FileTokenStorage(legacy)
    token = await storage.get_tokens()
    assert token is not None and token.access_token == "legacy-access"
    await storage.set_tokens(token)
    assert legacy.read_text(encoding="utf-8") == before
    assert captured and captured[0][0].endswith("_TOKENS")
    assert "legacy-access" in captured[0][1]


@pytest.mark.unit
async def test_stream_degradation_bridge_broadcasts_scrubbed_event() -> None:
    class FakeRun:
        run_id = "run-1"
        conversation_id = "conv-1"
        ephemeral = False

        def __init__(self) -> None:
            self.sequence = 0
            self.events: list[dict] = []

        def next_envelope(self, event: str, data: dict) -> dict:
            self.sequence += 1
            envelope = {
                "type": "agent_event", "run_id": self.run_id, "event": event,
                "event_id": f"{self.run_id}:{self.sequence}", "sequence": self.sequence,
                "data": data, "timestamp": "2026-01-01T00:00:00Z",
            }
            self.events.append(envelope)
            return envelope

    class FakeRuntime:
        def __init__(self) -> None:
            self.run = FakeRun()
            self.runs = {self.run.run_id: self.run}
            self.sent: list[dict] = []

        async def send_run(self, run, data, fallback_conn_id: str = "") -> None:
            self.sent.append(data)

    runtime = FakeRuntime()
    services = SimpleNamespace(runtime_mgr=runtime)
    manager = StreamResilienceManager()
    remove = install_stream_degradation_bridge(services, manager=manager)
    try:
        manager._record(StreamDegradation(
            reason="tls_unexpected_eof", attempts=2, fallback_used=True,
            elapsed_ms=120, provider="relay", model="model-x",
            transport_failures=2, error="SSL: UNEXPECTED_EOF_WHILE_READING",
            circuit_state="closed",
        ))
        await asyncio.sleep(0.05)
    finally:
        remove()
    assert runtime.sent, "degradation frame was not broadcast"
    frame = runtime.sent[-1]
    assert frame["event"] == "model.stream.degraded"
    assert frame["data"]["fallback_used"] is True
    assert frame["data"]["provider"] == "relay"
    assert frame["data"]["model"] == "model-x"
    assert "model.stream.degraded" in event_names.DESKTOP_EVENTS


@pytest.mark.unit
def test_new_event_names_are_desktop_events() -> None:
    for name in ("mcp.oauth.required", "model.stream.degraded",
                 "deliverable.presented", "team.updated"):
        assert name in event_names.DESKTOP_EVENTS
        assert name in event_names.RENDERER_EVENTS


class _OAuthRuntime:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        run = SimpleNamespace(
            run_id="run-1", conversation_id="conv-1", ephemeral=False,
            sequence=0, events=[],
        )

        def next_envelope(event: str, data: dict) -> dict:
            run.sequence += 1
            return {"event": event, "data": data, "event_id": f"run-1:{run.sequence}"}

        run.next_envelope = next_envelope
        self.runs = {"run-1": run}

    async def send_run(self, run, data, fallback_conn_id: str = "") -> None:
        self.sent.append(data)


@pytest.mark.unit
async def test_mcp_start_failure_broadcasts_oauth_required(monkeypatch) -> None:
    from fastapi import HTTPException

    from atlas.api import mcp_router
    from atlas.api.app_services import AppServices
    from atlas.mcp.manager_errors import McpServerStartError

    class FakeManager:
        async def start_server(self, name: str):
            raise McpServerStartError("MCP authorization required (401)", server=name)

    runtime = _OAuthRuntime()
    services = AppServices(mcp_manager=FakeManager(), runtime_mgr=runtime)
    with pytest.raises(HTTPException) as excinfo:
        await mcp_router.start_mcp_server(services, "srv")
    assert excinfo.value.status_code == 502
    assert runtime.sent
    assert runtime.sent[-1]["event"] == "mcp.oauth.required"
    assert runtime.sent[-1]["data"]["server"] == "srv"
    assert runtime.sent[-1]["data"]["authorize_path"].endswith("/oauth/authorize")


@pytest.mark.unit
async def test_mcp_oauth_routes_delegate_to_service(monkeypatch) -> None:
    from atlas.api import mcp_router
    from atlas.api.app_services import AppServices

    class FakeManager:
        def get_server(self, name: str):
            return SimpleNamespace(url="https://mcp.example.com/mcp", oauth_scope="read")

    calls: list[dict] = []

    async def fake_authorize(name, url, **kwargs):
        calls.append({"name": name, "url": url, **kwargs})
        return {"server": name, "status": "pending", "authorization_url": "https://auth/x"}

    monkeypatch.setattr(oauth_service, "authorize_server", fake_authorize)
    monkeypatch.setattr(
        oauth_service, "oauth_status",
        lambda name: {"server": name, "authorized": False, "has_access_token": False},
    )
    monkeypatch.setattr(oauth_service, "revoke_tokens", lambda name: True)
    services = AppServices(mcp_manager=FakeManager())
    authorized = await mcp_router.authorize_mcp_server_route(
        services, "srv", mcp_router.McpOAuthAuthorizeBody(open_browser=False),
    )
    assert authorized["status"] == "pending"
    assert calls and calls[0]["url"] == "https://mcp.example.com/mcp"
    status = await mcp_router.mcp_oauth_status_route(services, "srv")
    assert "has_access_token" in status and "access_token" not in status
    revoked = await mcp_router.revoke_mcp_oauth_token_route(services, "srv")
    assert revoked["revoked"] is True


@pytest.mark.unit
async def test_mcp_oauth_route_404_for_unknown_server() -> None:
    from fastapi import HTTPException

    from atlas.api import mcp_router
    from atlas.api.app_services import AppServices

    class FakeManager:
        def get_server(self, name: str):
            return None

    with pytest.raises(HTTPException) as excinfo:
        await mcp_router.mcp_oauth_status_route(
            AppServices(mcp_manager=FakeManager()), "missing",
        )
    assert excinfo.value.status_code == 404


@pytest.mark.unit
async def test_completion_frames_carry_persisted_message_id(monkeypatch) -> None:
    from atlas.api import run_drive
    from atlas.api.runtime import RunState

    frames: list[dict] = []

    class FakeManager:
        def __init__(self) -> None:
            self.services = SimpleNamespace()
            self.runs: dict[str, object] = {}
            self.conn_runs: dict[str, str] = {}

        async def send_run(self, run, data, fallback_conn_id: str = "") -> None:
            frames.append(data)

        async def persist_run(self, run) -> None:
            return None

    class FakeOrchestrator:
        async def run(self, **kwargs):
            yield {"type": "chunk", "content": "hello"}
            yield {"type": "done", "message_id": "msg-42"}

    fake_server = SimpleNamespace(
        orchestrator=FakeOrchestrator(),
        _sum_usage=lambda usage: {},
        _run_change_summary=lambda run_id: {},
        _workspace_trust=lambda: {},
        _map_tool_runtime_event=lambda event: None,
        _hook_store=lambda: SimpleNamespace(execute=_async_noop),
        memory=_FakeMemory(),
        scheduler=None,
    )
    monkeypatch.setattr(run_drive, "_server", lambda: fake_server)
    monkeypatch.setattr(run_drive, "_spawn_background", lambda coro: coro.close())
    run = RunState("run-1", "conv-1", "model-x")
    run.ephemeral = True
    manager = FakeManager()
    await run_drive._execute_run("conn-1", run, "hi", "model-x", manager=manager)
    completed = [frame for frame in frames if frame.get("event") == "message.completed"]
    assert completed and completed[-1]["data"]["message_id"] == "msg-42"
    terminal = [frame for frame in frames if frame.get("event") == "run.completed"]
    assert terminal and terminal[-1]["data"]["message_id"] == "msg-42"

@pytest.mark.unit
async def test_completion_message_id_matches_the_persisted_session_row(monkeypatch) -> None:
    """The id on the wire must be the id the transcript actually stored."""
    from atlas.api import run_drive
    from atlas.api.runtime import RunState
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import append_session_message, latest_session_message_id

    frames: list[dict] = []
    persisted: list[str] = []

    class FakeManager:
        def __init__(self) -> None:
            self.services = SimpleNamespace()
            self.runs: dict[str, object] = {}
            self.conn_runs: dict[str, str] = {}

        async def send_run(self, run, data, fallback_conn_id: str = "") -> None:
            frames.append(data)

        async def persist_run(self, run) -> None:
            return None

    class FakeOrchestrator:
        async def run(self, **kwargs):
            message_id = append_session_message(
                DATA_ROOT / "engine", "conv-db", "assistant", "hello from model",
                {"kernel_run_id": "run-db"},
            )
            persisted.append(message_id)
            yield {"type": "chunk", "content": "hello from model"}
            yield {"type": "done", "message_id": message_id}

    fake_server = SimpleNamespace(
        orchestrator=FakeOrchestrator(),
        _sum_usage=lambda usage: {},
        _run_change_summary=lambda run_id: {},
        _workspace_trust=lambda: {},
        _map_tool_runtime_event=lambda event: None,
        _hook_store=lambda: SimpleNamespace(execute=_async_noop),
        memory=_FakeMemory(),
        scheduler=None,
    )
    monkeypatch.setattr(run_drive, "_server", lambda: fake_server)
    monkeypatch.setattr(run_drive, "_spawn_background", lambda coro: coro.close())
    run = RunState("run-db", "conv-db", "model-x")
    manager = FakeManager()
    await run_drive._execute_run("conn-1", run, "hi", "model-x", manager=manager)
    stored = latest_session_message_id(
        DATA_ROOT / "engine", "conv-db", role="assistant", run_id="run-db",
    )
    assert stored and persisted and stored == persisted[0]
    completed = [frame for frame in frames if frame.get("event") == "message.completed"]
    assert completed and completed[-1]["data"]["message_id"] == stored
    terminal = [frame for frame in frames if frame.get("event") == "run.completed"]
    assert terminal and terminal[-1]["data"]["message_id"] == stored


@pytest.mark.unit
def test_auth_hint_status_matching_uses_word_boundaries() -> None:
    from atlas.mcp.auth_hints import looks_like_auth_failure

    assert looks_like_auth_failure("server returned HTTP 401 Unauthorized")
    assert looks_like_auth_failure("upstream status 403")
    assert not looks_like_auth_failure("connected on 127.0.0.1:4010")
    assert not looks_like_auth_failure("request id req_40301 failed")
    assert not looks_like_auth_failure("port 8403 refused")


@pytest.mark.unit
def test_auth_hint_detail_is_scrubbed_and_paths_are_quoted(monkeypatch) -> None:
    from atlas.mcp import auth_hints

    monkeypatch.setattr(
        "atlas.secrets_store.scrub",
        lambda value, key="": str(value).replace("sk-live-123", "[masked]"),
    )
    detail = auth_hints.scrubbed_detail(
        "Authorization: Bearer sk-live-123 failed with 401",
    )
    assert "sk-live-123" not in detail
    assert "[masked]" in detail
    authorize_path, status_path = auth_hints.oauth_paths("my server/β")
    assert authorize_path == "/api/mcp/servers/my%20server%2F%CE%B2/oauth/authorize"
    assert status_path == "/api/mcp/servers/my%20server%2F%CE%B2/oauth/status"
