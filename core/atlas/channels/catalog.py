"""Single source of truth for channel support and feature discovery."""
from __future__ import annotations

CHANNEL_CATALOG: tuple[dict[str, object], ...] = (
    {"id": "telegram", "label": "Telegram", "status": "available", "inbound": True, "outbound": True, "attachments": True, "groups": True, "mentions": True, "dependency": None, "credentials": ["bot_token"], "setup": "在 BotFather 创建 bot，复制 token 到渠道设置；再将 bot 加入群并配置消息权限。", "docs": "https://core.telegram.org/bots"},
    {"id": "slack", "label": "Slack", "status": "optional", "inbound": True, "outbound": True, "attachments": False, "groups": True, "mentions": True, "dependency": "slack-sdk + aiohttp (channels extra)", "credentials": ["bot_token", "app_token"], "setup": "创建 Slack App、启用 Socket Mode 并配置 bot/app token；安装 core 的 channels extra。", "docs": "https://api.slack.com/apis/socket-mode"},
    {"id": "email", "label": "Email", "status": "available", "inbound": True, "outbound": True, "attachments": True, "groups": False, "mentions": False, "dependency": None, "credentials": ["account", "password"], "setup": "配置 IMAP 主机、邮箱账号和应用密码；出站 SMTP 主机按需填写。", "docs": "https://www.rfc-editor.org/rfc/rfc9051"},
    {"id": "webhook", "label": "Webhook", "status": "available", "inbound": True, "outbound": True, "attachments": False, "groups": False, "mentions": False, "dependency": None, "credentials": ["secret"], "setup": "配置 HMAC 密钥；入站请求发送到 /api/channels/webhook/inbound。", "docs": "https://www.rfc-editor.org/rfc/rfc2104"},
    {"id": "feishu", "label": "飞书", "status": "optional", "inbound": True, "outbound": True, "attachments": True, "groups": True, "mentions": True, "dependency": "lark-oapi (channels extra)", "credentials": ["app_id", "app_secret"], "registration": "feishu_app_qr", "streaming_cards": True, "setup": "创建企业自建应用并开通 im.message 权限；选择长连接或配置回调验证信息。支持 Card JSON 2.0 流式卡片回复。", "docs": "https://open.feishu.cn/document/"},
    {"id": "lark", "label": "Lark", "status": "optional", "inbound": True, "outbound": True, "attachments": True, "groups": True, "mentions": True, "dependency": "lark-oapi (channels extra)", "credentials": ["app_id", "app_secret"], "registration": "feishu_app_qr", "streaming_cards": True, "setup": "在 Lark 国际版创建自建应用并开通 im.message 权限；凭据与飞书独立保存。支持 Card JSON 2.0 流式卡片回复。", "docs": "https://open.larksuite.com/document/"},
    {"id": "dingtalk", "label": "钉钉", "status": "optional", "inbound": True, "outbound": True, "attachments": True, "groups": True, "mentions": True, "dependency": "dingtalk-stream (channels extra)", "credentials": ["client_id", "client_secret"], "setup": "创建企业内部应用，开启机器人 Stream Mode，配置 Client ID/Secret。", "docs": "https://open.dingtalk.com/document/"},
    {"id": "wecom", "label": "企业微信", "status": "optional", "inbound": True, "outbound": True, "attachments": False, "groups": True, "mentions": False, "dependency": "cryptography + httpx", "credentials": ["corp_id", "corp_secret", "agent_id", "token", "encoding_aes_key"], "setup": "创建自建应用并配置可信回调域名、Token、EncodingAESKey 与应用凭据。", "docs": "https://developer.work.weixin.qq.com/document/"},
    {"id": "whatsapp", "label": "WhatsApp", "status": "optional", "inbound": True, "outbound": True, "attachments": True, "groups": True, "mentions": True, "dependency": "Baileys 6.7.24 + bundled Node.js", "credentials": [], "setup": "安装可选 Bridge 后启用渠道，扫描 WhatsApp → 已关联设备 中显示的二维码。扫码会话只保存在本机 Atlas 数据目录。该接入通过 WhatsApp Web 多设备协议（Baileys），不是 WhatsApp Business Cloud 官方 API。", "docs": "https://github.com/WhiskeySockets/Baileys"},
    {"id": "weixin", "label": "微信公众号 / 客服", "status": "available", "inbound": True, "outbound": True, "attachments": False, "groups": False, "mentions": False, "dependency": "httpx", "credentials": ["app_id", "app_secret", "token", "encoding_aes_key"], "registration": "weixin_qr", "streaming_cards": False, "setup": "配置公众号 AppID/AppSecret 与回调 Token；入站走微信服务器回调，出站走 message/custom/send 客服消息。扫码登录同时支持 iLink bot_token。", "docs": "https://developers.weixin.qq.com/doc/offiaccount/"},
    {"id": "wechat_personal", "label": "微信（个人号 / iLink）", "status": "stub", "stub": True, "inbound": False, "outbound": False, "attachments": False, "groups": False, "mentions": False, "dependency": None, "credentials": [], "registration": "weixin_qr", "streaming_cards": False, "setup": "个人微信适配器只有接口骨架：默认传输为未配置状态，不会伪装成可用。需要自备 iLink 兼容传输并注入后才可收发；公众号渠道请选择「微信公众号 / 客服」。", "docs": "https://github.com/"},
    {"id": "qqbot", "label": "QQ 机器人", "status": "available", "inbound": True, "outbound": True, "attachments": False, "groups": True, "mentions": True, "dependency": "httpx", "credentials": ["app_id", "app_secret", "bot_token"], "setup": "在 QQ 开放平台创建机器人，配置 AppID/AppSecret 或 Bot Token，并将回调指向 Atlas。", "docs": "https://bot.q.qq.com/wiki/"},
    *({"id": key, "label": label, "status": "not_implemented", "inbound": False, "outbound": False, "attachments": False, "groups": False, "mentions": False, "dependency": None, "credentials": [], "setup": "尚未实现适配器，不会索取凭据。", "docs": url} for key, label, url in (("discord", "Discord", "https://discord.com/developers/docs/"), ("matrix", "Matrix", "https://spec.matrix.org/"), ("imessage", "iMessage", "https://support.apple.com/messages"), ("signal", "Signal", "https://signal.org/docs/"), ("sms", "SMS", "https://www.twilio.com/docs/sms/"))),
)

def list_channels() -> list[dict[str, object]]:
    """Return JSON-safe feature metadata for UI and documentation."""
    return [dict(row) for row in CHANNEL_CATALOG]


def channels_with_registry(registry: dict[str, object]) -> list[dict[str, object]]:
    """Add live adapter registration and optional-dependency state to each row."""
    rows = list_channels()
    for row in rows:
        adapter = registry.get(str(row["id"]))
        row["registered"] = adapter is not None
        if adapter is not None and hasattr(adapter, "capabilities"):
            try:
                row["capabilities"] = dict(adapter.capabilities())  # type: ignore[union-attr]
            except (TypeError, ValueError):  # a malformed advertisement never hides the row
                row["capabilities"] = {}
        if row["status"] == "optional":
            row["status"] = "available" if adapter is not None else "dependency_missing"
        # An explicit stub never becomes "available" just because a skeleton
        # factory is registered; the UI must keep saying what is missing.
        if row.get("stub"):
            row["status"] = "stub"
    return rows
