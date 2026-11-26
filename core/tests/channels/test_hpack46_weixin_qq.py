"""HPACK-46 / E-14 — Weixin + QQBot adapters.

Outbound HTTP is exercised against a real aiohttp server on ``127.0.0.1:0``;
inbound handlers are called with the exact signature/query shape the platforms
deliver.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from atlas.channels.adapters.weixin_qq.common import (
    BoundedDedup,
    split_utf8_chunks,
    strip_at_mention,
)
from atlas.channels.adapters.weixin_qq.qqbot_adapter import QQBotAdapter
from atlas.channels.adapters.weixin_qq.weixin_adapter import WeixinAdapter

pytestmark = pytest.mark.unit

BIND_HOST = "127.0.0.1"
TOKEN = "wx-callback-token"


class _AiohttpPeer:
    """Real aiohttp loopback server."""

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


def _signature(token: str, timestamp: str, nonce: str) -> str:
    return hashlib.sha1("".join(sorted([token, timestamp, nonce])).encode()).hexdigest()


def _xml(fields: dict[str, str]) -> str:
    body = "".join(f"<{key}><![CDATA[{value}]]></{key}>" for key, value in fields.items())
    return f"<xml>{body}</xml>"


async def _weixin_peer(state: dict[str, Any]) -> _AiohttpPeer:
    async def token_handler(request: web.Request) -> web.Response:
        state["token_calls"] += 1
        return web.json_response({"access_token": f"tok{state['token_calls']}", "expires_in": 7200})

    async def send_handler(request: web.Request) -> web.Response:
        if state["reject_token_once"]:
            state["reject_token_once"] = False
            return web.json_response({"errcode": 40001, "errmsg": "invalid credential"})
        if state["force_429"]:
            return web.json_response({"errcode": 45009}, status=429)
        payload = await request.json()
        state["sends"].append(payload)
        return web.json_response({"errcode": 0, "errmsg": "ok", "msgid": f"m{len(state['sends'])}"})

    app = web.Application()
    app.router.add_get("/cgi-bin/token", token_handler)
    app.router.add_post("/cgi-bin/message/custom/send", send_handler)
    peer = _AiohttpPeer(app)
    await peer.start()
    return peer


def _weixin_state() -> dict[str, Any]:
    return {
        "token_calls": 0,
        "sends": [],
        "reject_token_once": False,
        "force_429": False,
    }


def _weixin_adapter(base: str) -> WeixinAdapter:
    return WeixinAdapter(
        {
            "app_id": "wx-app",
            "app_secret": "wx-secret",
            "token": TOKEN,
            "account": "wx-account",
            "api_base": base,
            "timeout": 5.0,
        },
        dispatcher=_noop_dispatch,
    )


async def _noop_dispatch(event) -> None:
    return None


# ---------------------------------------------------------------------------
# Weixin inbound
# ---------------------------------------------------------------------------


async def test_weixin_url_verification() -> None:
    adapter = _weixin_adapter("http://127.0.0.1:1")
    timestamp, nonce = "1700000000", "nonce1"
    status, body = await adapter.handle_verify(
        {
            "timestamp": timestamp,
            "nonce": nonce,
            "signature": _signature(TOKEN, timestamp, nonce),
            "echostr": "echo-123",
        }
    )
    assert (status, body) == (200, "echo-123")
    bad = await adapter.handle_verify(
        {"timestamp": timestamp, "nonce": nonce, "signature": "deadbeef", "echostr": "x"}
    )
    assert bad[0] == 403


async def test_weixin_text_callback_dedupe_and_mentions() -> None:
    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = WeixinAdapter(
        {"token": TOKEN, "account": "wx", "api_base": "http://127.0.0.1:1"},
        dispatcher=dispatcher,
    )
    timestamp, nonce = "1700000000", "nonce2"
    fields = {
        "ToUserName": "gh_account",
        "FromUserName": "user-openid",
        "CreateTime": "1700000000",
        "MsgType": "text",
        "Content": "@atlas hello @alice",
        "MsgId": "1001",
    }
    query = {
        "timestamp": timestamp,
        "nonce": nonce,
        "signature": _signature(TOKEN, timestamp, nonce),
    }
    status, body = await adapter.handle_webhook(
        {"content-type": "text/xml"}, _xml(fields), query=query
    )
    assert (status, body) == (200, "success")
    retry = await adapter.handle_webhook(
        {"content-type": "text/xml"}, _xml(fields), query=query
    )
    assert retry == (200, "success")
    assert len(captured) == 1  # MsgId dedupe
    event = captured[0]
    assert event.channel == "weixin"
    assert event.chat_id == "user-openid"
    assert event.sender_id == "user-openid"
    assert event.event_id == "1001"
    assert event.text == "@atlas hello @alice"
    assert event.is_mention is True
    assert event.mentions == ["atlas", "alice"]
    assert event.ts == 1_700_000_000.0

    stale = await adapter.handle_webhook(
        {"content-type": "text/xml"},
        _xml({**fields, "MsgId": "1002"}),
        query={**query, "signature": "nope"},
    )
    assert stale[0] == 403


async def test_weixin_json_group_mention_and_image() -> None:
    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = WeixinAdapter({"token": TOKEN}, dispatcher=dispatcher)
    payload = {
        "MsgType": "text",
        "FromUserName": "u-1",
        "ToUserName": "bot",
        "ChatId": "group-9",
        "Content": "hi @bot",
        "MsgId": "2001",
        "CreateTime": "1700000001",
    }
    status, _ = await adapter.handle_webhook(
        {"content-type": "application/json"}, json.dumps(payload)
    )
    assert status == 200
    event = captured[0]
    assert event.is_group is True
    assert event.is_mention is True
    assert event.mentions == ["bot"]

    image = adapter.parse_inbound(
        {
            "MsgType": "image",
            "FromUserName": "u-2",
            "ToUserName": "bot",
            "PicUrl": "https://cdn.example/p.jpg",
            "MediaId": "media-1",
            "MsgId": "2002",
            "CreateTime": "1700000002",
        }
    )
    assert image is not None
    assert image.kind.value == "image"
    assert image.attachments[0].url == "https://cdn.example/p.jpg"


# ---------------------------------------------------------------------------
# Weixin outbound (real HTTP)
# ---------------------------------------------------------------------------


async def test_weixin_send_splits_utf8_bytes_and_redacts() -> None:
    state = _weixin_state()
    peer = await _weixin_peer(state)
    adapter = _weixin_adapter(peer.base)
    try:
        await adapter.start()
        chinese = "汉字" * 1_200  # 7 200 UTF-8 bytes
        secret = "sk-abcdefghijklmnopqrstuvwx"
        result = await adapter.send("user-openid", f"{chinese} key={secret}")
        assert result.ok, result.error
        assert len(state["sends"]) == 4
        for payload in state["sends"]:
            content = payload["text"]["content"]
            assert len(content.encode("utf-8")) <= 2048
            content.encode("utf-8").decode("utf-8")  # never cut inside a character
        joined = "".join(payload["text"]["content"] for payload in state["sends"])
        assert joined.startswith(chinese)
        assert secret not in joined
        assert "sk-abc..." in joined

        # Token cache: a second reply does not re-fetch the token.
        assert state["token_calls"] == 1
        assert (await adapter.send("user-openid", "short")).ok
        assert state["token_calls"] == 1
    finally:
        await adapter.stop()
        await adapter.stop()
        await peer.stop()


async def test_weixin_send_refreshes_token_once_and_marks_429_retryable() -> None:
    state = _weixin_state()
    peer = await _weixin_peer(state)
    adapter = _weixin_adapter(peer.base)
    try:
        await adapter.start()
        state["reject_token_once"] = True
        first = await adapter.send("user-openid", "hello")
        assert first.ok
        assert state["token_calls"] == 2  # initial fetch + refresh after 40001

        state["force_429"] = True
        limited = await adapter.send("user-openid", "again")
        assert limited.ok is False
        assert limited.retryable is True
    finally:
        await adapter.stop()
        await peer.stop()


# ---------------------------------------------------------------------------
# QQBot
# ---------------------------------------------------------------------------


def _qq_adapter(base: str = "http://127.0.0.1:1") -> QQBotAdapter:
    return QQBotAdapter(
        {
            "app_id": "qq-app",
            "bot_token": "qq-bot-token",
            "account": "qq",
            "api_base": base,
            "retry_delay": 0.0,
            "timeout": 5.0,
        },
        dispatcher=_noop_dispatch,
    )


async def test_qqbot_group_at_normalization_and_dedupe() -> None:
    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = QQBotAdapter({"bot_token": "t", "account": "qq"}, dispatcher=dispatcher)
    payload = {
        "op": 0,
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": "qq-msg-1",
            "content": "@AtlasBot hello team",
            "group_openid": "group-openid",
            "author": {"member_openid": "member-1", "username": "Alice"},
            "timestamp": "2024-01-02T03:04:05Z",
            "mentions": [{"id": "atlas-bot", "username": "AtlasBot"}],
        },
    }
    status, body = await adapter.handle_webhook({}, json.dumps(payload))
    assert status == 200
    assert body["ok"] is True
    duplicate = await adapter.handle_webhook({}, json.dumps(payload))
    assert duplicate[1]["duplicate"] is True
    assert len(captured) == 1
    event = captured[0]
    assert event.chat_id == "group-openid"
    assert event.sender_id == "member-1"
    assert event.is_group is True
    assert event.is_mention is True
    assert "at_bot" in event.mentions
    assert event.text == "hello team"

    ignored = await adapter.handle_webhook({}, json.dumps({"op": 10}))
    assert ignored == (200, {"ignored": "op:10"})


async def test_qqbot_guild_mention_detection() -> None:
    adapter = QQBotAdapter({"bot_token": "t", "app_id": "bot-id"}, dispatcher=_noop_dispatch)
    event = adapter.parse_inbound(
        "GUILD_AT_MESSAGE_CREATE",
        {
            "id": "g-1",
            "content": "status?",
            "channel_id": "chan-1",
            "guild_id": "guild-1",
            "author": {"id": "user-1", "username": "Bob"},
            "mentions": [{"id": "bot-id", "username": "Atlas"}],
            "timestamp": "1700000000000",
        },
    )
    assert event is not None
    assert event.chat_id == "chan-1"
    assert event.thread_id == "guild-1"
    assert event.is_group is True
    assert event.is_mention is True
    assert event.mentions == ["Atlas"]


def test_helpers_utf8_and_at_stripping() -> None:
    chunks = split_utf8_chunks("汉" * 1_000, 2_048)
    assert len(chunks) == 2
    assert all(len(chunk.encode("utf-8")) <= 2_048 for chunk in chunks)
    assert "".join(chunks) == "汉" * 1_000
    assert strip_at_mention("@AtlasBot   hi there") == "hi there"

    clock = {"now": 100.0}
    dedup = BoundedDedup(ttl_seconds=10, clock=lambda: clock["now"])
    assert dedup.claim("a")
    assert not dedup.claim("a")
    clock["now"] = 200.0
    assert dedup.claim("a")


async def _qq_peer(state: dict[str, Any], base_holder: dict[str, str]) -> _AiohttpPeer:
    async def messages(request: web.Request) -> web.Response:
        if state["force_429"] and state["seen"] == 0:
            state["seen"] += 1
            return web.json_response({"message": "rate limited"}, status=429)
        body = await request.json()
        state["posts"].append({"path": request.path, "body": body})
        return web.json_response({"id": f"msg{len(state['posts'])}"})

    async def upload_prepare(request: web.Request) -> web.Response:
        base = base_holder["base"]
        if state["upload_broken"]:
            return web.json_response({"message": "no upload"}, status=500)
        return web.json_response(
            {
                "upload_id": "upload-1",
                "block_size": 16,
                "parts": [
                    {"index": 0, "url": f"{base}/put/0"},
                    {"index": 1, "url": f"{base}/put/1"},
                ],
            }
        )

    async def upload_part(request: web.Request) -> web.Response:
        state["parts"].append(len(await request.read()))
        return web.Response(text="ok")

    async def upload_complete(request: web.Request) -> web.Response:
        body = await request.json()
        state["completed"].append(body)
        return web.json_response({"file_info": {"file_uuid": "file-1"}})

    app = web.Application()
    app.router.add_post("/v2/users/{openid}/messages", messages)
    app.router.add_post("/v2/groups/{openid}/messages", messages)
    app.router.add_post("/channels/{channel}/messages", messages)
    app.router.add_post("/v2/users/{openid}/upload_prepare", upload_prepare)
    app.router.add_post("/v2/users/{openid}/files", upload_complete)
    app.router.add_put("/put/{part}", upload_part)
    peer = _AiohttpPeer(app)
    await peer.start()
    base_holder["base"] = peer.base
    return peer


async def test_qqbot_send_chunks_and_msg_seq(tmp_path: Path) -> None:
    state: dict[str, Any] = {"posts": [], "seen": 0, "force_429": False, "upload_broken": False,
                             "parts": [], "completed": []}
    holder = {"base": ""}
    peer = await _qq_peer(state, holder)
    adapter = _qq_adapter(peer.base)
    try:
        await adapter.start()
        text = "x" * 5_000
        result = await adapter.send("openid-1", text, reply_to="orig-1")
        assert result.ok, result.error
        assert len(state["posts"]) == 3
        contents = [post["body"]["content"] for post in state["posts"]]
        assert all(len(content) <= 2_000 for content in contents)
        assert sum(len(content) for content in contents) >= 5_000
        assert state["posts"][0]["body"]["msg_id"] == "orig-1"
        assert state["posts"][1]["body"].get("msg_id") is None
        sequences = [post["body"]["msg_seq"] for post in state["posts"]]
        assert sequences[0] == 1 and sequences[1] == 2 and sequences[2] == 3
    finally:
        await adapter.stop()
        await peer.stop()


async def test_qqbot_429_retry_then_success() -> None:
    state: dict[str, Any] = {"posts": [], "seen": 0, "force_429": True, "upload_broken": False,
                             "parts": [], "completed": []}
    holder = {"base": ""}
    peer = await _qq_peer(state, holder)
    adapter = _qq_adapter(peer.base)
    try:
        await adapter.start()
        result = await adapter.send("openid-1", "retry me")
        assert result.ok, result.error
        assert len(state["posts"]) == 1
    finally:
        await adapter.stop()
        await peer.stop()


async def test_qqbot_chunked_upload_and_text_fallback(tmp_path: Path) -> None:
    state: dict[str, Any] = {"posts": [], "seen": 0, "force_429": False, "upload_broken": False,
                             "parts": [], "completed": []}
    holder = {"base": ""}
    peer = await _qq_peer(state, holder)
    adapter = _qq_adapter(peer.base)
    path = tmp_path / "note.txt"
    path.write_text("attachment body", encoding="utf-8")
    try:
        await adapter.start()
        from atlas.channels.contract import Attachment, MessageType

        attachment = Attachment(kind=MessageType.FILE, local_path=str(path), filename="note.txt")
        uploaded = await adapter.chunked_upload("openid-1", path)
        assert uploaded is not None
        assert uploaded["file_uuid"] == "file-1"
        assert sum(state["parts"]) == len(b"attachment body")
        assert state["completed"][0]["upload_id"] == "upload-1"

        result = await adapter.send(
            "openid-1", "see attachment", attachments=[attachment]
        )
        assert result.ok, result.error
        kinds = [post["body"].get("msg_type") for post in state["posts"]]
        assert 7 in kinds  # the uploaded attachment went out as a media message

        state["upload_broken"] = True
        state["posts"].clear()
        fallback = await adapter.send("openid-1", "fallback body", attachments=[attachment])
        assert fallback.ok, fallback.error
        joined = "\n".join(post["body"].get("content") or "" for post in state["posts"])
        assert "fallback body" in joined
        assert "上传失败" in joined
        assert "note.txt" in joined
    finally:
        await adapter.stop()
        await peer.stop()


async def test_weixin_inbound_over_http_gateway() -> None:
    """Signature verification + MsgId dedupe through a real aiohttp gateway route."""
    import httpx

    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = WeixinAdapter({"token": TOKEN, "account": "wx"}, dispatcher=dispatcher)

    async def verify(request: web.Request) -> web.Response:
        status, text = await adapter.handle_verify(dict(request.query))
        return web.Response(status=status, text=text, content_type="text/plain")

    async def callback(request: web.Request) -> web.Response:
        status, text = await adapter.handle_webhook(
            dict(request.headers), await request.text(), query=dict(request.query)
        )
        return web.Response(status=status, text=text, content_type="text/plain")

    app = web.Application()
    app.router.add_get("/weixin/callback", verify)
    app.router.add_post("/weixin/callback", callback)
    peer = _AiohttpPeer(app)
    base = await peer.start()
    timestamp, nonce = "1700000000", "http-nonce"
    query = {
        "timestamp": timestamp,
        "nonce": nonce,
        "signature": _signature(TOKEN, timestamp, nonce),
    }
    fields = {
        "ToUserName": "gh_account",
        "FromUserName": "http-user",
        "CreateTime": "1700000000",
        "MsgType": "text",
        "Content": "hello over http",
        "MsgId": "http-1",
    }
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
            verified = await client.get(
                f"{base}/weixin/callback", params={**query, "echostr": "echo-http"}
            )
            assert verified.status_code == 200
            assert verified.text == "echo-http"

            posted = await client.post(
                f"{base}/weixin/callback",
                params=query,
                headers={"content-type": "text/xml"},
                content=_xml(fields),
            )
            assert posted.status_code == 200
            assert posted.text == "success"

            repeated = await client.post(
                f"{base}/weixin/callback",
                params=query,
                headers={"content-type": "text/xml"},
                content=_xml(fields),
            )
            assert repeated.status_code == 200
            assert repeated.text == "success"
    finally:
        await peer.stop()
    assert len(captured) == 1
    assert captured[0].text == "hello over http"


async def test_qqbot_inbound_over_http_webhook() -> None:
    import httpx

    captured: list[Any] = []

    async def dispatcher(event) -> None:
        captured.append(event)

    adapter = QQBotAdapter({"bot_token": "t", "account": "qq"}, dispatcher=dispatcher)

    async def webhook(request: web.Request) -> web.Response:
        status, body = await adapter.handle_webhook(dict(request.headers), await request.text())
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_post("/qq/webhook", webhook)
    peer = _AiohttpPeer(app)
    base = await peer.start()
    payload = {
        "op": 0,
        "t": "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": "qq-http-1",
            "content": "@AtlasBot hi",
            "group_openid": "group-http",
            "author": {"member_openid": "member-http"},
            "timestamp": "2024-01-02T03:04:05Z",
        },
    }
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
            first = await client.post(f"{base}/qq/webhook", json=payload)
            assert first.status_code == 200
            assert first.json()["ok"] is True
            second = await client.post(f"{base}/qq/webhook", json=payload)
            assert second.status_code == 200
            assert second.json()["duplicate"] is True
    finally:
        await peer.stop()
    assert len(captured) == 1
    assert captured[0].is_mention is True
    assert captured[0].text == "hi"


async def test_qqbot_long_reply_as_file_and_text_fallback() -> None:
    state: dict[str, Any] = {"posts": [], "seen": 0, "force_429": False, "upload_broken": False,
                             "parts": [], "completed": []}
    holder = {"base": ""}
    peer = await _qq_peer(state, holder)
    adapter = _qq_adapter(peer.base)
    try:
        await adapter.start()
        long_text = "z" * 13_000  # > 6 pieces → as_file
        result = await adapter.send("openid-1", long_text)
        assert result.ok, result.error
        assert len(state["posts"]) == 1
        assert state["posts"][0]["body"]["msg_type"] == 7
        assert state["posts"][0]["body"]["file_info"] == {"file_uuid": "file-1"}

        state["upload_broken"] = True
        state["posts"].clear()
        fallback = await adapter.send("openid-1", long_text)
        assert fallback.ok, fallback.error
        assert len(state["posts"]) == 7
        assert all(len(post["body"]["content"]) <= 2_000 for post in state["posts"])
        assert sum(len(post["body"]["content"]) for post in state["posts"]) == len(long_text)
    finally:
        await adapter.stop()
        await peer.stop()
