"""Adapter-level registration/streaming tests: Feishu/Lark split, Telegram, iLink."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from atlas.channels.adapters import register_builtin_channels
from atlas.channels.adapters.feishu import (
    LARK_DOMAIN,
    FeishuAdapter,
    LarkAdapter,
    build_streaming_card,
    provider_domain,
)
from atlas.channels.adapters.telegram import TelegramAdapter
from atlas.channels.adapters.wechat_personal import (
    ILINK_TRANSPORT_ENV,
    WeChatPersonalAdapter,
    get_ilink_transport_factory,
    resolve_ilink_transport,
    set_ilink_transport_factory,
)
from atlas.channels.catalog import channels_with_registry


async def _dispatcher(_event) -> None:  # pragma: no cover - never called
    return None


class MemoryCredentials:
    def __init__(self, values: dict[str, dict[str, str]]) -> None:
        self.values = values

    def get(self, name: str, field: str) -> str | None:
        return self.values.get(name, {}).get(field)

    def set(self, name: str, field: str, value: str) -> None:
        self.values.setdefault(name, {})[field] = value


# ---------------------------------------------------------------------------
# Feishu / Lark providers
# ---------------------------------------------------------------------------


def test_provider_domain_and_capabilities() -> None:
    assert provider_domain("feishu") == "feishu"
    assert provider_domain("feishu", "lark") == "lark"
    assert provider_domain("lark") == "lark"
    with pytest.raises(ValueError):
        provider_domain("lark", "feishu")
    caps = FeishuAdapter.capabilities()
    assert caps["streaming_cards"] is True
    assert caps["streaming"] == "card_2_0"
    assert "streamingCard" in caps["reply_granularity"]
    assert set(caps["domains"]) == {"feishu", "lark"}
    assert LarkAdapter.capabilities()["streaming_cards"] is True


def test_lark_and_feishu_use_independent_credentials() -> None:
    credentials = MemoryCredentials({
        "feishu": {"app_id": "cli_feishu", "app_secret": "feishu_secret"},
        "lark": {"app_id": "cli_lark", "app_secret": "lark_secret"},
    })
    feishu = FeishuAdapter({"credentials": credentials}, _dispatcher)
    lark = LarkAdapter({"credentials": credentials}, _dispatcher)
    assert feishu.name == "feishu" and feishu.domain == "feishu"
    assert (feishu._app_id, feishu._app_secret) == ("cli_feishu", "feishu_secret")
    assert lark.name == "lark" and lark.domain == LARK_DOMAIN
    assert (lark._app_id, lark._app_secret) == ("cli_lark", "lark_secret")


def test_lark_adapter_accepts_domain_config_but_rejects_feishu_domain() -> None:
    adapter = LarkAdapter({"domain": "lark", "app_id": "a", "app_secret": "b"}, _dispatcher)
    assert adapter.domain == "lark"
    with pytest.raises(ValueError):
        LarkAdapter({"domain": "feishu", "app_id": "a", "app_secret": "b"}, _dispatcher)


def test_build_streaming_card_is_card_json_2_0() -> None:
    card = build_streaming_card("hello", sequence=3, done=False, title="Atlas")
    assert card["schema"] == "2.0"
    assert card["config"]["streaming_mode"] is True
    assert card["header"]["title"]["content"] == "Atlas"
    assert card["body"]["elements"][0]["content"] == "hello"
    assert "生成中" in card["body"]["elements"][1]["content"]
    assert card["_atlas"] == {"sequence": 3, "done": False}
    done = build_streaming_card("", sequence=4, done=True)
    assert "已完成" in done["body"]["elements"][1]["content"]


class _Chain:
    """Any-chained-call builder returning the recorded arguments."""

    def __init__(self, record: dict[str, Any]) -> None:
        self.record = record
        self.calls: dict[str, Any] = {}

    def __getattr__(self, name: str):
        def method(*args, **kwargs):
            self.calls[name] = args[0] if len(args) == 1 else (args or kwargs)
            self.record.update(self.calls)
            return self
        return method

    def build(self) -> dict[str, Any]:
        return {"calls": dict(self.calls)}


class _PatchMessage:
    def __init__(self) -> None:
        self.requests: list[Any] = []

    def patch(self, request: Any) -> Any:
        self.requests.append(request)

        class Response:
            code = 0
            msg = ""
            data = None

            def success(self) -> bool:
                return True

        return Response()


def test_update_streaming_card_patches_content_and_sequence() -> None:
    adapter = FeishuAdapter({"app_id": "a", "app_secret": "b"}, _dispatcher)
    message = _PatchMessage()

    class Req:
        @staticmethod
        def builder() -> _Chain:
            return _Chain({})

    class Body:
        @staticmethod
        def builder() -> _Chain:
            return _Chain({})

    from types import SimpleNamespace

    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=message)))
    adapter._lark = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        PatchMessageRequest=Req, PatchMessageRequestBody=Body,
    )))
    import asyncio

    result = asyncio.run(adapter.update_streaming_card("oc_1", "om_1", "半成品", done=False))
    assert result.ok is True and result.message_id == "om_1"
    calls = message.requests[0]["calls"]
    assert calls["message_id"] == "om_1"
    body = calls["request_body"]["calls"]
    assert '"streaming_mode": true' in body["content"]
    assert '"sequence": 1' in body["content"]
    assert adapter._stream_sequence == 1


def test_update_streaming_card_falls_back_to_fresh_card_when_patch_unsupported() -> None:
    adapter = FeishuAdapter({"app_id": "a", "app_secret": "b"}, _dispatcher)
    created: list[Any] = []

    class CreateBody:
        @staticmethod
        def builder() -> _Chain:
            return _Chain({})

    class CreateRequest:
        @staticmethod
        def builder() -> _Chain:
            return _Chain({})

    class Message:
        def create(self, request: Any) -> Any:
            created.append(request)

            class Response:
                code = 0
                msg = ""
                data = {"message_id": "om_new"}

                def success(self) -> bool:
                    return True

            return Response()

    from types import SimpleNamespace

    adapter._client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=Message())))
    adapter._lark = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(
        CreateMessageRequestBody=CreateBody, CreateMessageRequest=CreateRequest,
    )))
    import asyncio

    result = asyncio.run(adapter.update_streaming_card("oc_1", "om_missing", "完整卡片"))
    assert result.ok is True and result.message_id == "om_new"
    assert created and created[0]["calls"]["request_body"]["calls"]["receive_id"] == "oc_1"


def test_feishu_streaming_requires_connection() -> None:
    adapter = FeishuAdapter({"app_id": "a", "app_secret": "b"}, _dispatcher)
    import asyncio

    result = asyncio.run(adapter.send_streaming_card("oc_1", "hi"))
    assert result.ok is False and result.error == "not connected"


# ---------------------------------------------------------------------------
# Telegram streaming / chunking
# ---------------------------------------------------------------------------


def test_telegram_capabilities_and_reply_plan() -> None:
    caps = TelegramAdapter.capabilities()
    assert caps["streaming"] == "edit_message"
    assert caps["typing"] is True
    assert caps["chunking"] == "markdown_plan"
    assert "assistantToolcallsChanges" in caps["reply_granularity"]
    assert "streamingCard" not in caps["reply_granularity"]

    adapter = TelegramAdapter({"account": "main", "bot_token": "t"}, _dispatcher)
    plan = adapter.reply_plan("段落" * 3000)
    assert plan.count > 1  # chunked, not truncated
    assert "".join(plan.messages) == "段落" * 3000


def test_telegram_send_typing_and_stream_update(monkeypatch) -> None:
    adapter = TelegramAdapter({"account": "main", "bot_token": "t"}, _dispatcher)
    calls: list[tuple[str, dict]] = []

    async def fake_request(method: str, payload: dict | None = None, **kwargs):
        calls.append((method, payload or {}))
        return {"message_id": 7}

    monkeypatch.setattr(adapter, "_request", fake_request)
    import asyncio

    assert asyncio.run(adapter.send_typing("42")) is True
    assert calls[0] == ("sendChatAction", {"chat_id": "42", "action": "typing"})

    result = asyncio.run(adapter.send_stream_update("42", "7", "更新"))
    assert result.ok is True and result.message_id == "7"
    assert calls[1][0] == "editMessageText"
    assert calls[1][1]["text"] == "更新"


# ---------------------------------------------------------------------------
# Weixin iLink transport injection
# ---------------------------------------------------------------------------


class FakeTransport:
    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed = False

    async def begin_login(self) -> dict[str, Any]:
        return {"qr": "weixin://qr/test", "state": "pending", "expires_at": 0}

    async def poll_updates(self, cursor: str) -> dict[str, Any]:
        return {"updates": [], "cursor": cursor}

    async def heartbeat(self) -> bool:
        # Login has not been confirmed yet in this fake: the adapter keeps the
        # QR visible and waits (connectivity is exercised by the send tests).
        return False

    async def send(self, chat_id: str, content: str, *, attachments=None, reply_to="") -> str:
        self.sent.append(content)
        return f"msg-{len(self.sent)}"

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _clear_factory(monkeypatch):
    set_ilink_transport_factory(None)
    monkeypatch.delenv(ILINK_TRANSPORT_ENV, raising=False)
    yield
    set_ilink_transport_factory(None)


def test_explicit_transport_wins_and_reports_health() -> None:
    transport = FakeTransport()
    adapter = WeChatPersonalAdapter({"_transport": transport}, _dispatcher)
    assert adapter.transport is transport
    assert adapter.transport_source == "config"
    assert adapter.health()["transport_configured"] is True
    assert adapter.login_status()["external_blocked"] is False


def test_global_factory_injection_and_login_qr() -> None:
    created: list[FakeTransport] = []

    def factory(config: dict[str, Any]) -> FakeTransport:
        transport = FakeTransport()
        created.append(transport)
        return transport

    set_ilink_transport_factory(factory)
    assert get_ilink_transport_factory() is factory
    adapter = WeChatPersonalAdapter({"account": "wx"}, _dispatcher)
    assert adapter.transport is created[0]
    assert adapter.transport_source == "injected"
    import asyncio

    asyncio.run(adapter.start())
    status = adapter.login_status()
    assert status["state"] == "pending" and status["qr"] == "weixin://qr/test"
    asyncio.run(adapter.stop())
    assert created[0].closed is True


def test_config_module_path_factory_and_broken_factory(tmp_path: Path) -> None:
    transport = FakeTransport()
    resolved, source, error = resolve_ilink_transport({"ilink_transport": lambda _cfg: transport})
    assert resolved is transport and source == "config:ilink_transport" and error == ""

    def broken(_cfg):
        raise RuntimeError("boom")

    missing, source, error = resolve_ilink_transport({"ilink_transport": broken})
    assert missing is None and source == "config:ilink_transport" and "boom" in error
    absent, source, error = resolve_ilink_transport({})
    assert absent is None and source == "unavailable" and error == ""


def test_personal_wechat_without_transport_is_labeled_stub() -> None:
    adapter = WeChatPersonalAdapter({}, _dispatcher)
    health = adapter.health()
    assert health["transport_configured"] is False
    assert health["transport"] == "unavailable"
    assert adapter.login_status()["external_blocked"] is True
    assert WeChatPersonalAdapter.capabilities()["transport_injectable"] is True


def test_personal_wechat_hands_stored_ilink_token_to_transport() -> None:
    credentials = MemoryCredentials({"wechat_personal": {"bot_token": "ilink-token"}})
    seen: dict[str, Any] = {}

    def factory(config: dict[str, Any]) -> FakeTransport:
        seen.update(config)
        return FakeTransport()

    set_ilink_transport_factory(factory)
    adapter = WeChatPersonalAdapter({"credentials": credentials}, _dispatcher)
    assert adapter.bot_token == "ilink-token"
    assert seen["bot_token"] == "ilink-token"
    assert adapter.health()["bot_token_configured"] is True


def test_personal_wechat_send_chunks_long_replies() -> None:
    transport = FakeTransport()
    adapter = WeChatPersonalAdapter({"_transport": transport}, _dispatcher)
    import asyncio

    long_text = "微信" * 1500  # 3000 chars > 2000 char chunk limit
    result = asyncio.run(adapter.send("wxid-1", long_text))
    assert result.ok is True
    assert len(transport.sent) > 1
    assert "".join(transport.sent) == long_text


# ---------------------------------------------------------------------------
# Catalog / builtin registration
# ---------------------------------------------------------------------------


def test_catalog_splits_feishu_and_lark_and_keeps_stub_label() -> None:
    rows = {row["id"]: row for row in channels_with_registry({})}
    assert rows["feishu"]["label"] == "飞书"
    assert rows["lark"]["label"] == "Lark"
    assert rows["lark"]["streaming_cards"] is True
    assert rows["feishu"]["registration"] == "feishu_app_qr"
    assert rows["lark"]["credentials"] == ["app_id", "app_secret"]
    assert rows["wechat_personal"]["status"] == "stub"
    assert rows["wechat_personal"]["registration"] == "weixin_qr"


def test_builtin_registration_registers_lark_when_sdk_available() -> None:
    registered: dict[str, object] = {}
    register_builtin_channels(lambda name, factory: registered.__setitem__(name, factory))
    assert registered["weixin"] is not None and registered["qqbot"] is not None
    if LarkAdapter.is_available():
        assert registered["feishu"] is FeishuAdapter
        assert registered["lark"] is LarkAdapter
