"""Channel adapter defaults: official WeChat is real, personal WeChat is a labeled stub."""

from __future__ import annotations

from atlas.channels.adapters import register_builtin_channels
from atlas.channels.adapters.weixin_qq import QQBotAdapter, WeixinAdapter
from atlas.channels.catalog import channels_with_registry


def test_builtin_registry_contains_official_wechat_and_qqbot() -> None:
    registered: dict[str, object] = {}
    register_builtin_channels(lambda name, factory: registered.__setitem__(name, factory))
    assert registered["weixin"] is WeixinAdapter
    assert registered["qqbot"] is QQBotAdapter
    assert registered["wechat_personal"] is not None


def test_catalog_labels_personal_wechat_stub_even_when_registered() -> None:
    registered = {"weixin": WeixinAdapter, "qqbot": QQBotAdapter, "wechat_personal": object()}
    rows = {row["id"]: row for row in channels_with_registry(registered)}
    assert rows["weixin"]["status"] == "available"
    assert rows["weixin"]["registered"] is True
    assert rows["qqbot"]["status"] == "available"
    assert rows["wechat_personal"]["status"] == "stub"
    assert rows["wechat_personal"]["stub"] is True
    assert rows["wechat_personal"]["inbound"] is False
    assert "骨架" in str(rows["wechat_personal"]["setup"])
