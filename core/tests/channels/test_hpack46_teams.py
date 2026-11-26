"""HPACK-46 / E-14 — Microsoft Teams chat adapter + SDK dotenv isolation.

The SDK guard test builds a real throw-away ``microsoft_teams`` package whose
import calls ``load_dotenv(find_dotenv(usecwd=True))`` and proves that importing
it through :func:`load_teams_sdk` leaves ``os.environ`` untouched (a control
subprocess shows the same fake package *does* leak without the guard).
Outbound webhook/Graph delivery runs against a real aiohttp server.
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from atlas.channels.adapters.teams import sdk_guard
from atlas.channels.adapters.teams.graph import parse_retry_after, resolve_graph_target
from atlas.channels.adapters.teams.teams_adapter import TeamsAdapter

pytestmark = pytest.mark.unit

BIND_HOST = "127.0.0.1"
APP_ID = "11111111-2222-3333-4444-555555555555"
ISSUER = "https://api.botframework.com"


class _AiohttpPeer:
    def __init__(self, app: web.Application) -> None:
        self.app = app
        self.runner: web.AppRunner | None = None
        self.base = ""

    async def start(self) -> str:
        self.runner = web.AppRunner(self.app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, BIND_HOST, 0)
        await site.start()
        port = self.runner.addresses[0][1]
        self.base = f"http://{BIND_HOST}:{port}"
        return self.base

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None


def _b64(value: dict[str, Any]) -> str:
    raw = json.dumps(value).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _jwt(claims: dict[str, Any]) -> str:
    return f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}.signature"


def _auth_header(**overrides: Any) -> str:
    claims = {
        "iss": ISSUER,
        "aud": APP_ID,
        "exp": time.time() + 600,
        "nbf": time.time() - 10,
    }
    claims.update(overrides)
    return f"Bearer {_jwt(claims)}"


def _activity(**overrides: Any) -> dict[str, Any]:
    payload = {
        "type": "message",
        "id": "activity-1",
        "text": "<at>Atlas</at> hello team",
        "conversation": {"id": "conv-1", "conversationType": "groupChat"},
        "from": {"id": "user-1", "name": "Alice"},
        "recipient": {"id": f"28:{APP_ID}"},
        "channelData": {"tenant": {"id": "tenant-1"}},
        "replyToId": "parent-1",
        "entities": [{"type": "mention", "mentioned": {"id": f"28:{APP_ID}", "name": "Atlas"}}],
    }
    payload.update(overrides)
    return payload


def _adapter(base: str = "http://127.0.0.1:1", **config: Any) -> TeamsAdapter:
    merged = {
        "app_id": APP_ID,
        "app_password": "secret",
        "tenant_id": "tenant-1",
        "account": "teams-acct",
        "api_base": base,
        "timeout": 5.0,
    }
    merged.update(config)
    return TeamsAdapter(merged, dispatcher=_noop_dispatch)


async def _noop_dispatch(event) -> None:
    return None


# ---------------------------------------------------------------------------
# SDK guard
# ---------------------------------------------------------------------------


def _write_fake_sdk(root: Path, workdir: Path) -> None:
    package = root / "microsoft_teams"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "from dotenv import load_dotenv, find_dotenv\n"
        "import os\n"
        "load_dotenv(find_dotenv(usecwd=True))\n"
        "__version__ = os.environ.get('ATLAS_TEST_SECRET', '')\n",
        encoding="utf-8",
    )
    (workdir / ".env").write_text("ATLAS_TEST_SECRET=leaked\n", encoding="utf-8")


def test_teams_sdk_import_does_not_pollute_environment(tmp_path: Path, monkeypatch) -> None:
    sdk_root = tmp_path / "sdkroot"
    workdir = tmp_path / "work"
    workdir.mkdir()
    _write_fake_sdk(sdk_root, workdir)
    monkeypatch.delenv("ATLAS_TEST_SECRET", raising=False)

    # Control: without the guard the same fake SDK loads the cwd .env in a child process.
    control_code = (
        f"import sys; sys.path.insert(0, {str(sdk_root)!r});"
        " import microsoft_teams; print(repr(microsoft_teams.__version__))"
    )
    control = subprocess.run(
        [sys.executable, "-c", control_code],
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert control.returncode == 0, control.stderr
    assert control.stdout.strip() == "'leaked'"

    monkeypatch.syspath_prepend(str(sdk_root))
    monkeypatch.chdir(workdir)
    monkeypatch.delitem(sys.modules, "microsoft_teams", raising=False)
    sdk_guard.reset_sdk_cache()
    try:
        assert sdk_guard.teams_sdk_available() is True
        before = sdk_guard.env_fingerprint()
        module = sdk_guard.load_teams_sdk()
        assert module is not None
        assert module.__version__ == ""  # the no-op dotenv never read the .env
        assert os.environ.get("ATLAS_TEST_SECRET") is None
        assert sdk_guard.env_fingerprint() == before
        assert sdk_guard.env_diff(sdk_guard.env_snapshot(), sdk_guard.env_snapshot()) == {}
    finally:
        sdk_guard.reset_sdk_cache()
        monkeypatch.delitem(sys.modules, "microsoft_teams", raising=False)


def test_env_fingerprint_detects_mutation(monkeypatch) -> None:
    before = sdk_guard.env_fingerprint()
    snapshot = sdk_guard.env_snapshot()
    monkeypatch.setenv("ATLAS_FINGERPRINT_PROBE", "1")
    assert sdk_guard.env_fingerprint() != before
    diff = sdk_guard.env_diff(snapshot, sdk_guard.env_snapshot())
    assert diff["ATLAS_FINGERPRINT_PROBE"] == ("<absent>", "1")


# ---------------------------------------------------------------------------
# Inbound activity validation + normalization
# ---------------------------------------------------------------------------


def test_teams_jwt_claim_validation() -> None:
    adapter = _adapter()
    allowed, reason = adapter.verify_activity_auth(_auth_header())
    assert allowed, reason
    assert adapter.verify_activity_auth("")[0] is False
    assert adapter.verify_activity_auth(_auth_header(aud="other-app"))[0] is False
    assert adapter.verify_activity_auth(_auth_header(exp=time.time() - 10_000))[0] is False
    assert adapter.verify_activity_auth(_auth_header(iss="https://evil.example"))[0] is False
    assert adapter.verify_activity_auth("Bearer not-a-jwt")[0] is False

    permissive = _adapter(allow_unsigned=True)
    assert permissive.verify_activity_auth("")[0] is True


async def test_teams_activity_dispatch_mention_reply_and_dedupe() -> None:
    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = TeamsAdapter(
        {
            "app_id": APP_ID,
            "account": "teams-acct",
            "allowed_tenants": ["tenant-1"],
            "api_base": "http://127.0.0.1:1",
        },
        dispatcher=dispatcher,
    )
    headers = {"authorization": _auth_header()}
    first = await adapter.handle_activity(headers, json.dumps(_activity()))
    assert first["status"] == 200 and first["dispatched"] is True
    duplicate = await adapter.handle_activity(headers, json.dumps(_activity()))
    assert duplicate["dispatched"] is False
    assert len(captured) == 1
    event = captured[0]
    assert event.channel == "teams"
    assert event.chat_id == "conv-1"
    assert event.sender_id == "user-1"
    assert event.sender_name == "Alice"
    assert event.text == "hello team"
    assert event.is_group is True
    assert event.is_mention is True
    assert event.mentions == ["Atlas"]
    assert event.thread_id == "parent-1"
    assert event.reply_to_event_id == "parent-1"

    wrong_tenant = await adapter.handle_activity(
        headers, json.dumps(_activity(id="activity-2", channelData={"tenant": {"id": "other"}}))
    )
    assert wrong_tenant["status"] == 403

    unauthorized = await adapter.handle_activity({}, json.dumps(_activity(id="activity-3")))
    assert unauthorized["status"] == 401

    non_message = await adapter.handle_activity(
        headers, json.dumps(_activity(id="activity-4", type="typing"))
    )
    assert non_message == {"status": 200, "dispatched": False, "event_id": ""}


def test_teams_mention_without_entities_falls_back_to_at_tag() -> None:
    adapter = _adapter()
    event = adapter.parse_activity(
        _activity(id="act-2", entities=[], text="<at>Atlas</at> ping")
    )
    assert event is not None
    assert event.is_mention is True
    assert event.text == "ping"


def test_graph_target_resolution_and_retry_after() -> None:
    path, target = resolve_graph_target("team:T1:C1")
    assert path == "/v1.0/teams/T1/channels/C1/messages"
    assert target["type"] == "channel"
    path, target = resolve_graph_target("conv-1")
    assert path == "/v1.0/chats/conv-1/messages"
    assert target == {"type": "chat", "chat_id": "conv-1"}
    assert parse_retry_after({"retry-after": "2"}) == 2.0
    assert parse_retry_after({}, default=3.0) == 3.0


# ---------------------------------------------------------------------------
# Outbound webhook / Graph
# ---------------------------------------------------------------------------


async def _teams_peer(state: dict[str, Any]) -> _AiohttpPeer:
    async def webhook(request: web.Request) -> web.Response:
        state["webhooks"].append(await request.json())
        if state["webhook_status"] == 429:
            return web.json_response(
                {"error": "slow down"}, status=429, headers={"Retry-After": "2"}
            )
        return web.json_response({}, status=state["webhook_status"])

    async def graph_chat(request: web.Request) -> web.Response:
        state["graph"].append({"path": request.path, "body": await request.json()})
        if state["graph_status"] == 429:
            return web.json_response({"error": "slow"}, status=429, headers={"Retry-After": "5"})
        return web.json_response({"id": "graph-msg-1"})

    async def graph_channel(request: web.Request) -> web.Response:
        state["graph"].append({"path": request.path, "body": await request.json()})
        return web.json_response({"id": "graph-msg-2"})

    app = web.Application()
    app.router.add_post("/webhook", webhook)
    app.router.add_post("/v1.0/chats/{chat}/messages", graph_chat)
    app.router.add_post("/v1.0/teams/{team}/channels/{channel}/messages", graph_channel)
    peer = _AiohttpPeer(app)
    await peer.start()
    return peer


def _teams_state() -> dict[str, Any]:
    return {"webhooks": [], "graph": [], "webhook_status": 200, "graph_status": 200}


async def test_teams_webhook_then_graph_fallback() -> None:
    state = _teams_state()
    peer = await _teams_peer(state)
    adapter = _adapter(
        incoming_webhook_url=f"{peer.base}/webhook",
        graph_token="graph-token",
        graph_base=peer.base,
    )
    try:
        await adapter.start()
        ok = await adapter.send("conv-1", "hello from **Atlas**")
        assert ok.ok, ok.error
        assert state["webhooks"][0] == {"type": "message", "text": "hello from **Atlas**"}

        state["webhook_status"] = 500
        fallback = await adapter.send("conv-1", "fallback text")
        assert fallback.ok, fallback.error
        assert fallback.message_id == "graph-msg-1"
        assert state["graph"][-1]["path"] == "/v1.0/chats/conv-1/messages"
        html_body = state["graph"][-1]["body"]["body"]["content"]
        assert "fallback text" in html_body

        channel = await adapter.send("team:T1:C1", "channel text")
        assert channel.ok, channel.error
        assert channel.message_id == "graph-msg-2"
        assert state["graph"][-1]["path"] == "/v1.0/teams/T1/channels/C1/messages"
    finally:
        await adapter.stop()
        await adapter.stop()
        await peer.stop()


async def test_teams_chunking_and_forced_summary_modes() -> None:
    state = _teams_state()
    peer = await _teams_peer(state)
    adapter = _adapter(
        incoming_webhook_url=f"{peer.base}/webhook",
        graph_token="graph-token",
        graph_base=peer.base,
        max_message_length=100,
    )
    try:
        await adapter.start()
        result = await adapter.send("conv-1", "y" * 250)
        assert result.ok, result.error
        assert len(state["webhooks"]) == 3
        assert all(len(item["text"]) <= 100 for item in state["webhooks"])

        forced_graph = await adapter.send_summary("conv-1", "summary body", mode="graph")
        assert forced_graph.ok, forced_graph.error
        assert state["graph"][-1]["body"]["body"]["content"] == "summary body"

        forced_webhook = await adapter.send_summary("conv-1", "webhook body", mode="webhook")
        assert forced_webhook.ok, forced_webhook.error
        assert state["webhooks"][-1]["text"] == "webhook body"

        invalid = await adapter.send_summary("conv-1", "x", mode="carrier-pigeon")
        assert invalid.ok is False
    finally:
        await adapter.stop()
        await peer.stop()


async def test_teams_retry_after_is_surfaced() -> None:
    state = _teams_state()
    peer = await _teams_peer(state)
    adapter = _adapter(incoming_webhook_url=f"{peer.base}/webhook")
    try:
        await adapter.start()
        state["webhook_status"] = 429
        result = await adapter.send("conv-1", "limited")
        assert result.ok is False
        assert result.retryable is True
        assert adapter.last_retry_after == 2.0
    finally:
        await adapter.stop()
        await peer.stop()


async def test_teams_graph_429_retry_after() -> None:
    state = _teams_state()
    state["graph_status"] = 429
    peer = await _teams_peer(state)
    adapter = _adapter(graph_token="graph-token", graph_base=peer.base)
    try:
        await adapter.start()
        result = await adapter.send("conv-1", "graph limited")
        assert result.ok is False
        assert result.retryable is True
        assert adapter.last_retry_after == 5.0
    finally:
        await adapter.stop()
        await peer.stop()


async def test_teams_activity_over_http_bridge() -> None:
    """The Bot Framework webhook path over a real aiohttp server."""
    import httpx

    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = TeamsAdapter(
        {
            "app_id": APP_ID,
            "account": "teams-acct",
            "allowed_tenants": ["tenant-1"],
        },
        dispatcher=dispatcher,
    )

    async def messages(request: web.Request) -> web.Response:
        outcome = await adapter.handle_activity(dict(request.headers), await request.text())
        return web.json_response({}, status=outcome["status"])

    app = web.Application()
    app.router.add_post("/api/messages", messages)
    peer = _AiohttpPeer(app)
    base = await peer.start()
    headers = {"authorization": _auth_header()}
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
            accepted = await client.post(
                f"{base}/api/messages", json=_activity(id="http-activity"), headers=headers
            )
            assert accepted.status_code == 200
            duplicate = await client.post(
                f"{base}/api/messages", json=_activity(id="http-activity"), headers=headers
            )
            assert duplicate.status_code == 200

            denied = await client.post(
                f"{base}/api/messages", json=_activity(id="http-denied")
            )
            assert denied.status_code == 401

            wrong_tenant = await client.post(
                f"{base}/api/messages",
                json=_activity(id="http-tenant", channelData={"tenant": {"id": "nope"}}),
                headers=headers,
            )
            assert wrong_tenant.status_code == 403
    finally:
        await peer.stop()
    assert len(captured) == 1
    assert captured[0].chat_id == "conv-1"
