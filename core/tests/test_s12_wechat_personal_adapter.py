from __future__ import annotations

import asyncio

import pytest

from atlas.channels.adapters import register_builtin_channels
from atlas.channels.adapters.wechat_personal import WeChatPersonalAdapter
from atlas.channels.contract import Attachment, MessageType


class FakeTransport:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.online = True

    async def begin_login(self):
        return {"state": "pending", "qr": "data:image/png;base64,qr", "expires_at": 9_999_999_999}

    async def heartbeat(self):
        return self.online

    async def poll_updates(self, cursor):
        await asyncio.sleep(0.01)
        return {"updates": [], "cursor": cursor}

    async def send(self, chat_id, content, *, attachments=None, reply_to=""):
        self.sent.append((chat_id, content, attachments, reply_to))
        return "out-1"

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_qr_lifecycle_and_transport_are_injected():
    transport = FakeTransport()
    adapter = WeChatPersonalAdapter({"account": "acct", "_transport": transport}, lambda _event: asyncio.sleep(0))
    await adapter.start()
    assert adapter.login_status()["state"] == "pending"
    assert "base64" in adapter.login_status()["qr"]
    await adapter.stop()
    assert transport.closed
    assert adapter.login_status()["state"] == "stopped"
    assert adapter.login_status()["qr"] == ""


@pytest.mark.asyncio
async def test_private_allowlist_dedupe_and_normalized_media():
    received = []

    async def dispatch(event):
        received.append(event)

    adapter = WeChatPersonalAdapter({"_transport": FakeTransport(), "allowed_contacts": ["alice"]}, dispatch)
    message = {"event_id": "e1", "chat_id": "alice", "sender_id": "alice", "text": "hi",
               "attachments": [{"kind": "image", "media_id": "m1", "url": "https://media.invalid/a.png",
                                "filename": "a.png", "mime_type": "image/png", "size": 12}]}
    assert await adapter.handle_update(message)
    assert not await adapter.handle_update(message)
    assert len(received) == 1
    event = received[0]
    assert event.channel == "wechat_personal" and event.account == "default"
    assert event.attachments[0].kind is MessageType.IMAGE
    assert event.attachments[0].meta["provider_media_id"] == "m1"
    assert not await adapter.handle_update({**message, "event_id": "blocked", "sender_id": "mallory"})


@pytest.mark.asyncio
async def test_group_requires_mention_and_send_uses_transport():
    received = []
    transport = FakeTransport()
    adapter = WeChatPersonalAdapter({"_transport": transport, "allowed_groups": ["room"],
                                     "group_requires_mention": True},
                                    lambda event: _append(received, event))
    base = {"chat_id": "room", "sender_id": "alice", "is_group": True, "text": "hello"}
    assert not await adapter.handle_update({**base, "event_id": "g1", "is_mention": False})
    assert await adapter.handle_update({**base, "event_id": "g2", "is_mention": True, "mentions": ["bot"]})
    result = await adapter.send("room", "reply", reply_to="g2", attachments=[Attachment(MessageType.FILE)])
    assert result.ok and result.message_id == "out-1"
    assert transport.sent[0][3] == "g2"


async def _append(items, value):
    items.append(value)


def test_builtin_channel_registry_includes_personal_wechat():
    registered = {}
    register_builtin_channels(lambda name, factory: registered.__setitem__(name, factory))
    assert registered["wechat_personal"] is WeChatPersonalAdapter
