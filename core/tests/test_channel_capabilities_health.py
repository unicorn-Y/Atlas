"""Adapter capability advertisement + registry health surface."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from atlas.channels import ChannelManager
from atlas.channels.adapters.feishu import FeishuAdapter
from atlas.channels.adapters.telegram import TelegramAdapter
from atlas.channels.adapters.weixin_qq import WeixinAdapter
from atlas.channels.catalog import channels_with_registry
from atlas.channels.contract import ChannelAdapter, MessageEvent, SendResult


class HealthAdapter(ChannelAdapter):
    name = "health"

    @classmethod
    def capabilities(cls) -> dict:
        return {"inbound": True, "outbound": True, "attachments": True,
                "groups": True, "mentions": True,
                "reply_granularity": ["final"], "threads": True,
                "streaming_cards": False, "registration": "manual"}

    def __init__(self, config, dispatcher):
        super().__init__(config, dispatcher)
        self.sent = []

    async def start(self):
        self.worker = asyncio.create_task(asyncio.Event().wait())

    async def stop(self):
        worker, self.worker = getattr(self, "worker", None), None
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def send(self, chat_id, content, *, reply_to="", attachments=None, metadata=None):
        self.sent.append((chat_id, content))
        return SendResult(ok=True, message_id="m")

    async def emit(self, event):
        await self._dispatch(event)


def test_builtin_adapters_advertise_real_capabilities() -> None:
    telegram = TelegramAdapter.capabilities()
    assert telegram["registration"] == "botfather_qr"
    assert "assistantChanges" in telegram["reply_granularity"]
    assert telegram["streaming"] == "edit_message" and telegram["typing"] is True
    feishu = FeishuAdapter.capabilities()
    assert feishu["threads"] is True and feishu["streaming_cards"] is True
    assert feishu["registration"] == "feishu_app_qr" and "lark" in feishu["domains"]
    weixin = WeixinAdapter.capabilities()
    assert weixin["registration"] == "weixin_qr" and weixin["groups"] is False


def test_catalog_includes_registered_capabilities_and_stub_state() -> None:
    rows = {row["id"]: row for row in channels_with_registry({
        "feishu": FeishuAdapter, "weixin": WeixinAdapter,
    })}
    assert rows["feishu"]["capabilities"]["threads"] is True
    assert rows["weixin"]["capabilities"]["registration"] == "weixin_qr"
    assert rows["wechat_personal"]["status"] == "stub"
    assert "capabilities" not in rows["wechat_personal"]


@pytest.mark.asyncio
async def test_manager_status_reports_lifecycle_health_and_capabilities(tmp_path: Path) -> None:
    events: list[MessageEvent] = []

    async def dispatcher(event: MessageEvent) -> None:
        events.append(event)

    manager = ChannelManager(
        db_path=tmp_path / "channels.db", dispatcher=dispatcher,
        delivery_interval=0.02,
    )
    manager.register_channel("health", HealthAdapter)
    manager.configure("health", {"enabled": True}, persist=False)
    await manager.start()
    for _ in range(200):
        if manager.status()["channels"][0]["running"]:
            break
        await asyncio.sleep(0.01)
    try:
        status = manager.status()["channels"][0]
        assert status["name"] == "health"
        assert status["enabled"] is True and status["running"] is True
        assert status["available"] is True
        assert status["capabilities"]["threads"] is True
        assert status["health"] == {
            "running": True, "paused": False, "last_error": "",
            "dead_targets": {"entries": 0, "chat": 0, "thread": 0},
        }
        await manager.stop()
        # stop is idempotent and status keeps the registered row queryable
        assert manager.status()["channels"][0]["running"] is False
    finally:
        manager.close()
    _ = events


@pytest.mark.asyncio
async def test_unavailable_adapter_is_reported_in_status(tmp_path: Path) -> None:
    class Unavailable(HealthAdapter):
        name = "unavailable"

        @classmethod
        def is_available(cls) -> bool:
            return False

    manager = ChannelManager(db_path=tmp_path / "channels.db", delivery_interval=0.02)
    manager.register_channel("unavailable", Unavailable)
    manager.configure("unavailable", {"enabled": True}, persist=False)
    try:
        row = manager.status()["channels"][0]
        assert row["available"] is False
        assert row["running"] is False
    finally:
        manager.close()