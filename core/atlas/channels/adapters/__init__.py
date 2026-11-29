"""Built-in channel adapters with optional SDKs registered only when usable."""

from __future__ import annotations


def register_builtin_channels(register) -> None:
    """Register built-ins and each usable optional SDK adapter independently."""
    from atlas.channels.adapters.email import EmailAdapter
    from atlas.channels.adapters.telegram import TelegramAdapter
    from atlas.channels.adapters.webhook import WebhookAdapter
    from atlas.channels.adapters.wechat_personal import WeChatPersonalAdapter
    from atlas.channels.adapters.weixin_qq import QQBotAdapter, WeixinAdapter

    register("telegram", TelegramAdapter)
    register("webhook", WebhookAdapter)
    register("email", EmailAdapter)
    # Official WeChat account (customer-service callback) is a real HTTP
    # adapter and is registered by default. Personal WeChat stays registered
    # but its default transport is an explicit stub until an iLink transport
    # is installed — the catalog labels that state instead of pretending it
    # is usable.
    register("weixin", WeixinAdapter)
    register("qqbot", QQBotAdapter)
    register("wechat_personal", WeChatPersonalAdapter)

    # Optional adapters are independent: a missing SDK must not hide later
    # adapters from the registry (a previous early return skipped all of them).
    optional = (
        ("slack", "atlas.channels.adapters.slack", "SlackAdapter"),
        ("feishu", "atlas.channels.adapters.feishu", "FeishuAdapter"),
        ("lark", "atlas.channels.adapters.feishu", "LarkAdapter"),
        ("dingtalk", "atlas.channels.adapters.dingtalk", "DingTalkAdapter"),
        ("wecom", "atlas.channels.adapters.wecom", "WeComAdapter"),
        ("whatsapp", "atlas.channels.adapters.whatsapp", "WhatsAppAdapter"),
    )
    import importlib

    for channel, module_name, class_name in optional:
        try:
            adapter = getattr(importlib.import_module(module_name), class_name)
            if adapter.is_available() and channel == "slack":
                importlib.import_module("slack_sdk.socket_mode.aiohttp")
                importlib.import_module("slack_sdk.web.async_client")
            if adapter.is_available():
                register(channel, adapter)
        except ImportError:
            continue


__all__ = ["register_builtin_channels"]
