"""HPACK-21 — Discord interactions, MESSAGE_CREATE normalization and REST send.

Every transport test runs against a real aiohttp listener on ``127.0.0.1:0``;
the adapter uses its real httpx client over the loopback network.  Dispatchers
run inline inside the adapter call, so events are asserted immediately after the
awaited ingress method — no polling sleeps anywhere.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from atlas.channels.adapters.discord_matrix import DiscordAdapter
from atlas.channels.adapters.discord_matrix.discord_adapter import (
    ALLOWED_CDN_HOSTS,
    MAX_MESSAGE_LENGTH,
)
from atlas.channels.contract import Attachment, ChannelAdapterError, MessageType

pytestmark = pytest.mark.unit

NOW = 1_700_000_000.0
CHANNEL_ID = "chan-1"
GUILD_ID = "guild-1"


def _keypair() -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    public_hex = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    ).hex()
    return private, public_hex


def _signed_headers(
    private: Ed25519PrivateKey, body: bytes, timestamp: str | None = None
) -> dict[str, str]:
    stamp = timestamp if timestamp is not None else str(int(NOW))
    signature = private.sign(stamp.encode("utf-8") + body).hex()
    return {
        "X-Signature-Ed25519": signature,
        "X-Signature-Timestamp": stamp,
    }


def _adapter(
    base_url: str = "https://discord.com/api/v10",
    *,
    dispatcher=None,
    **overrides: Any,
) -> tuple[DiscordAdapter, list, Ed25519PrivateKey]:
    private, public_hex = _keypair()
    events: list = []

    async def default_dispatcher(event) -> None:
        events.append(event)

    config: dict[str, Any] = {
        "account": "primary",
        "bot_token": "test-bot-token",
        "public_key": public_hex,
        "application_id": "app-9",
        "bot_user_id": "bot-9",
        "api_base": f"{base_url}/api/v10" if base_url.startswith("http") else base_url,
    }
    config.update(overrides)
    adapter = DiscordAdapter(config, dispatcher or default_dispatcher)
    return adapter, events, private


class _DiscordServer:
    """Loopback Discord REST recorder."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.status_sequence: list[int] = []
        self.error_body: dict[str, Any] | None = None
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> _DiscordServer:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        files: dict[str, tuple[str, bytes]] = {}
        payload: dict[str, Any] = {}
        if (request.content_type or "").startswith("multipart/"):
            form = await request.post()
            raw_payload = form.get("payload_json")
            if isinstance(raw_payload, str):
                payload = json.loads(raw_payload)
            for key, value in form.items():
                if key.startswith("files[") and hasattr(value, "filename"):
                    files[key] = (str(value.filename), value.file.read())
        else:
            try:
                decoded = await request.json()
            except ValueError:
                decoded = {}
            payload = decoded if isinstance(decoded, dict) else {}
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "query": dict(request.query),
                "content_type": request.content_type,
                "payload": payload,
                "files": files,
            }
        )
        status = self.status_sequence.pop(0) if self.status_sequence else self.status
        if status == 429:
            body = self.error_body or {"retry_after": 1.25, "message": "rate limited"}
            return web.json_response(body, status=429)
        if status >= 400:
            return web.json_response(self.error_body or {"message": "error"}, status=status)
        return web.json_response({"id": f"msg-{len(self.requests)}"})


def _command_payload(
    interaction_id: str = "int-1", guild_id: str = GUILD_ID
) -> dict[str, Any]:
    return {
        "id": interaction_id,
        "type": 2,
        "guild_id": guild_id,
        "channel_id": CHANNEL_ID,
        "member": {"user": {"id": "user-1", "username": "alice", "global_name": "Alice"}},
        "data": {
            "name": "ask",
            "options": [
                {"name": "prompt", "type": 3, "value": "hello world"},
                {"name": "count", "type": 4, "value": 3},
            ],
        },
    }


# ---------------------------------------------------------------------------
# Interaction ingress
# ---------------------------------------------------------------------------


async def test_ping_answers_pong_without_dispatch() -> None:
    adapter, events, private = _adapter()
    body = json.dumps({"id": "ping-1", "type": 1}).encode("utf-8")
    response = await adapter.handle_webhook(_signed_headers(private, body), body, now=NOW)
    assert response == {"type": 1}
    assert events == []


async def test_signed_command_dispatches_once_and_acknowledges_retry() -> None:
    adapter, events, private = _adapter()
    body = json.dumps(_command_payload()).encode("utf-8")
    headers = _signed_headers(private, body)

    response = await adapter.handle_webhook(headers, body, now=NOW)
    assert response == {"type": 5}
    assert len(events) == 1
    event = events[0]
    assert event.channel == "discord"
    assert event.account == "primary"
    assert event.event_id == "int-1"
    assert event.chat_id == CHANNEL_ID
    assert event.sender_id == "user-1"
    assert event.text == "/ask hello world 3"
    assert event.is_group is True
    assert event.is_mention is True

    # Discord retries the same interaction id: ack again, do not dispatch again.
    replay = await adapter.handle_webhook(headers, body, now=NOW)
    assert replay == {"type": 5}
    assert len(events) == 1
    assert adapter.stats()["dropped_duplicate"] == 1


async def test_component_interaction_uses_custom_id_and_values() -> None:
    adapter, events, private = _adapter()
    payload = {
        "id": "int-comp",
        "type": 3,
        "channel_id": CHANNEL_ID,
        "guild_id": GUILD_ID,
        "user": {"id": "user-2", "username": "bob"},
        "data": {"custom_id": "approve", "values": ["yes"]},
    }
    body = json.dumps(payload).encode("utf-8")
    response = await adapter.handle_webhook(_signed_headers(private, body), body, now=NOW)
    assert response == {"type": 5}
    assert events[0].text == "approve yes"
    assert events[0].is_group is True


async def test_invalid_expired_and_malformed_interactions_fail_closed() -> None:
    adapter, events, private = _adapter()
    other_private, _other_public = _keypair()
    body = json.dumps(_command_payload()).encode("utf-8")

    with pytest.raises(ChannelAdapterError):
        await adapter.handle_webhook(_signed_headers(other_private, body), body, now=NOW)

    valid_adapter, valid_events, valid_private = _adapter()
    with pytest.raises(ChannelAdapterError):
        await valid_adapter.handle_webhook(
            _signed_headers(valid_private, body), body, now=NOW + 301
        )
    with pytest.raises(ChannelAdapterError):
        await valid_adapter.handle_webhook(_signed_headers(valid_private, b"{"), b"{", now=NOW)
    assert valid_events == []
    assert events == []


async def test_webhook_without_public_key_fails_closed() -> None:
    adapter, events, private = _adapter()
    adapter.public_key = ""
    body = json.dumps({"id": "ping", "type": 1}).encode("utf-8")
    with pytest.raises(ChannelAdapterError):
        await adapter.handle_webhook(_signed_headers(private, body), body, now=NOW)
    assert events == []


async def test_unauthorized_guild_is_dropped() -> None:
    adapter, events, private = _adapter(allowed_guilds=["guild-ok"])
    body = json.dumps(_command_payload(guild_id="guild-no")).encode("utf-8")
    response = await adapter.handle_webhook(_signed_headers(private, body), body, now=NOW)
    assert response == {"type": 5}
    assert events == []
    assert adapter.stats()["dropped_unauthorized"] == 1


# ---------------------------------------------------------------------------
# MESSAGE_CREATE normalization
# ---------------------------------------------------------------------------


async def test_message_create_thread_reply_mentions_and_attachment() -> None:
    adapter, events, _private = _adapter()
    payload = {
        "id": "msg-1",
        "channel_id": "thread-1",
        "guild_id": GUILD_ID,
        "author": {"id": "user-7", "username": "carol", "global_name": "Carol"},
        "member": {"nick": "CC"},
        "content": "hello <@bot-9>",
        "timestamp": "2024-01-01T00:00:00Z",
        "mentions": [{"id": "bot-9", "username": "atlas"}],
        "message_reference": {"message_id": "msg-0"},
        "channel": {"type": 11, "parent_id": "forum-1"},
        "thread": {"id": "thread-1"},
        "attachments": [
            {
                "id": "att-1",
                "filename": "picture.png",
                "content_type": "image/png",
                "url": "https://cdn.discordapp.com/attachments/1/2/picture.png",
                "size": 42,
            }
        ],
    }
    event = await adapter.handle_message_create(payload)
    assert event is not None and event is events[0]
    assert event.chat_id == "thread-1"
    assert event.thread_id == "thread-1"
    assert event.reply_to_event_id == "msg-0"
    assert event.text == "hello <@bot-9>"
    assert event.is_group is True
    assert event.is_mention is True
    assert "bot-9" in event.mentions
    assert event.sender_name == "Carol"
    assert event.attachments[0].kind == MessageType.IMAGE
    assert event.attachments[0].mime_type == "image/png"
    assert event.ts > 0


async def test_message_create_dm_and_unmentioned_group() -> None:
    adapter, events, _private = _adapter()
    dm = await adapter.handle_message_create(
        {
            "id": "dm-1",
            "channel_id": "dm-chan",
            "author": {"id": "user-8", "username": "dave"},
            "content": "hi there",
        }
    )
    dm_group = await adapter.handle_message_create(
        {
            "id": "grp-1",
            "channel_id": "grp-chan",
            "guild_id": GUILD_ID,
            "author": {"id": "user-9", "username": "erin"},
            "content": "no mention here",
        }
    )
    group_dm = await adapter.handle_message_create(
        {
            "id": "gdm-1",
            "channel_id": "gdm-chan",
            "channel": {"type": 3},
            "author": {"id": "user-10", "username": "frank"},
            "content": "group dm",
        }
    )
    assert len(events) == 3
    assert dm is not None and dm.is_group is False and dm.is_mention is False
    assert dm_group is not None and dm_group.is_group is True
    assert dm_group.is_mention is False
    assert group_dm is not None and group_dm.is_group is True


async def test_message_create_self_and_unauthorized_are_dropped() -> None:
    adapter, events, _private = _adapter(allowed_channels=["chan-ok"])
    self_echo = await adapter.handle_message_create(
        {
            "id": "self-1",
            "channel_id": "chan-ok",
            "author": {"id": "bot-9", "bot": True},
            "content": "echo",
        }
    )
    blocked = await adapter.handle_message_create(
        {
            "id": "blocked-1",
            "channel_id": "chan-no",
            "author": {"id": "user-3"},
            "content": "nope",
        }
    )
    assert self_echo is None and blocked is None
    assert events == []
    assert adapter.stats()["dropped_duplicate"] == 1
    assert adapter.stats()["dropped_unauthorized"] == 1


# ---------------------------------------------------------------------------
# Outbound send over real loopback HTTP
# ---------------------------------------------------------------------------


def _long_reply() -> tuple[str, str]:
    code_lines = "\n".join(
        f"print('row {index:03d} value')" for index in range(120)
    )
    table_rows = "\n".join(f"| {index} | row-{index} |" for index in range(30))
    url = "https://example.com/" + "segment/" * 15 + "final-page"
    text = (
        "HEAD_MARKER\n"
        f"```python\n{code_lines}\n```\n"
        "| name | value |\n|---|---|\n"
        f"{table_rows}\n"
        f"{url}\n"
        "TAIL_MARKER_END"
    )
    return text, url


async def test_send_chunks_long_reply_without_cutting_structure() -> None:
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(
            server.base_url, max_reply_messages=99
        )
        await adapter.start()
        try:
            text, url = _long_reply()
            assert len(text) > MAX_MESSAGE_LENGTH
            result = await adapter.send(CHANNEL_ID, text)
        finally:
            await adapter.stop()
    assert result.ok
    assert len(server.requests) >= 2
    contents = [request["payload"].get("content", "") for request in server.requests]
    assert all(len(content) <= MAX_MESSAGE_LENGTH for content in contents)
    assert all(content.count("```") % 2 == 0 for content in contents)
    assert any(url in content for content in contents)
    assert "TAIL_MARKER_END" in contents[-1]
    assert all(request["path"] == f"/api/v10/channels/{CHANNEL_ID}/messages"
               for request in server.requests)
    # The chunker's union is the whole reply: no line vanished.
    joined = "\n".join(contents)
    assert "print('row 000 value')" in joined
    assert "print('row 119 value')" in joined
    assert "| 29 | row-29 |" in joined


async def test_send_repeats_table_header_on_split_rows() -> None:
    prefix = ("word " * 300).strip()
    table = "| name | value |\n|---|---|\n" + "\n".join(
        f"| row-{index} | value-{index} |" for index in range(40)
    )
    url = "https://example.com/" + "part/" * 10 + "table-end"
    text = f"{prefix}\n\n{table}\n{url}\nTAIL_MARKER_END"
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(
            server.base_url, max_reply_messages=99
        )
        await adapter.start()
        try:
            result = await adapter.send(CHANNEL_ID, text)
        finally:
            await adapter.stop()
    assert result.ok
    contents = [request["payload"].get("content", "") for request in server.requests]
    assert len(contents) == 2
    assert all(len(content) <= MAX_MESSAGE_LENGTH for content in contents)
    assert contents[0].count("| name | value |") == 1
    assert contents[1].count("| name | value |") == 1  # header repeated
    assert "| row-0 | value-0 |" in contents[0]
    assert "| row-39 | value-39 |" in contents[1]
    assert any(url in content for content in contents)
    assert contents[-1].endswith("TAIL_MARKER_END")


async def test_send_over_cap_reply_uploads_one_markdown_file() -> None:
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(
            server.base_url, max_reply_messages=1
        )
        await adapter.start()
        try:
            text, _url = _long_reply()
            result = await adapter.send(CHANNEL_ID, text)
        finally:
            await adapter.stop()
    assert result.ok
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["content_type"].startswith("multipart/")
    assert "files[0]" in request["files"]
    filename, data = request["files"]["files[0]"]
    assert filename == "atlas-reply.md"
    assert b"TAIL_MARKER_END" in data
    assert "完整回复见附件" in request["payload"]["content"]


async def test_send_over_cap_upload_failure_falls_back_to_full_chunks() -> None:
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(
            server.base_url, max_reply_messages=1
        )
        await adapter.start()
        server.status_sequence = [500]  # the file upload is rejected once
        try:
            text, _url = _long_reply()
            result = await adapter.send(CHANNEL_ID, text)
        finally:
            await adapter.stop()
    assert result.ok
    assert len(server.requests) >= 2
    assert server.requests[0]["content_type"].startswith("multipart/")
    contents = [request["payload"].get("content", "") for request in server.requests[1:]]
    assert all(len(content) <= MAX_MESSAGE_LENGTH for content in contents)
    assert "TAIL_MARKER_END" in contents[-1]
    assert all(content.count("```") % 2 == 0 for content in contents)


async def test_send_redacts_secrets_before_delivery() -> None:
    secret_key = "sk-abcdefghijklmnopqrstuvwxyz1234567890"
    bearer = "Bearer abcdefghijklmnopqrstuvwxyz1234567890"
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(server.base_url)
        await adapter.start()
        try:
            result = await adapter.send(
                CHANNEL_ID, f"key {secret_key}\nAuthorization: {bearer}"
            )
        finally:
            await adapter.stop()
    assert result.ok
    content = server.requests[0]["payload"]["content"]
    assert "abcdefghijklmnopqrstuvwxyz1234567890" not in content
    assert "sk-abc" in content
    assert "***" in content or "..." in content


async def test_send_maps_rate_limit_and_client_errors() -> None:
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(server.base_url)
        await adapter.start()
        try:
            server.status = 429
            server.error_body = {"retry_after": 1.5, "message": "rate limited"}
            limited = await adapter.send(CHANNEL_ID, "hello")
            server.status = 500
            failed = await adapter.send(CHANNEL_ID, "hello")
            server.status = 400
            rejected = await adapter.send(CHANNEL_ID, "hello")
        finally:
            await adapter.stop()
    assert limited.ok is False and limited.retryable is True
    assert "429" in limited.error and "retry_after" in limited.error
    assert failed.retryable is True
    assert rejected.retryable is False


async def test_send_uploads_local_attachment_multipart(tmp_path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("attachment body", encoding="utf-8")
    async with _DiscordServer() as server:
        adapter, _events, _private = _adapter(server.base_url)
        await adapter.start()
        try:
            result = await adapter.send(
                CHANNEL_ID,
                "see attached",
                attachments=[
                    Attachment(
                        kind=MessageType.FILE,
                        local_path=str(path),
                        filename="notes.txt",
                        mime_type="text/plain",
                    )
                ],
            )
        finally:
            await adapter.stop()
    assert result.ok
    request = server.requests[0]
    assert request["content_type"].startswith("multipart/")
    filename, data = request["files"]["files[0]"]
    assert filename == "notes.txt"
    assert data == b"attachment body"
    assert request["payload"]["content"] == "see attached"


async def test_inbound_attachment_rejects_non_cdn_hosts() -> None:
    adapter, _events, _private = _adapter()
    assert "cdn.discordapp.com" in ALLOWED_CDN_HOSTS
    for url in (
        "http://cdn.discordapp.com/attachments/1/2/file.png",
        "https://example.com/file.png",
        "https://cdn.discordapp.com.evil.example/file.png",
        "",
    ):
        with pytest.raises(ValueError):
            await adapter.download_inbound_attachment(
                Attachment(kind=MessageType.FILE, url=url)
            )


async def test_start_requires_credentials() -> None:
    async def dispatcher(_event) -> None:
        return None

    adapter = DiscordAdapter({"account": "x"}, dispatcher)
    with pytest.raises(ChannelAdapterError):
        await adapter.start()
    await adapter.stop()
    await adapter.stop()  # idempotent before a successful start
    assert adapter.is_available()
