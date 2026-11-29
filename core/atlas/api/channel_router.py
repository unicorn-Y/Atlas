"""REST surface for the channel gateway (``/api/channels/*``, integration-map §5).

- ``GET  /api/channels``            — per-channel status (enabled/running/errors/counts)
- ``PUT  /api/channels/accounts``   — write non-secret channel config (persisted JSON;
                                       secrets never appear here — use ``POST /credential``)
- ``POST /api/channels/credential`` — store one channel credential via the OS keyring
- ``POST /api/channels/test``       — enqueue a test message through the delivery queue
- ``POST /api/channels/{channel}/inbound`` — webhook ingress (HMAC verified by the manager)

The manager instance is injected at startup by the integration owner via
:func:`set_channel_manager`; until then the router reports a 503 degraded state.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import secrets
import shutil
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from structlog import get_logger

from atlas.channels import ChannelManager, WebhookError
from atlas.channels.bots import BotError, BotNotFoundError, BotStore
from atlas.channels.registrations import (
    RegistrationError,
    RegistrationNotFoundError,
    RegistrationService,
)
from atlas.origin_guard import TOKEN_HEADER, is_trusted

router = APIRouter(prefix="/api/channels", tags=["channels"])
log = get_logger()

_manager: ChannelManager | None = None
_bot_store: BotStore | None = None
_registration_service: RegistrationService | None = None
_SECRET_FIELDS = {
    "secret", "password", "bot_token", "app_token", "app_secret", "client_secret",
    "corp_secret", "webhook_secret", "encoding_aes_key", "token",
}
_CHANNEL_INSTALL_PACKAGES = {
    "slack": ("slack-sdk>=3.33.0", "slack-bolt>=1.18.0", "aiohttp>=3.9.0", "cryptography>=41.0.0"),
    "feishu": ("lark-oapi>=1.3.0", "cryptography>=41.0.0"),
    "lark": ("lark-oapi>=1.3.0", "cryptography>=41.0.0"),
    "dingtalk": ("dingtalk-stream>=0.24.0", "aiohttp>=3.9.0", "cryptography>=41.0.0", "defusedxml>=0.7.0"),
}
_install_state: dict[str, Any] = {"status": "idle", "channel": None, "message": ""}
_install_lock = asyncio.Lock()
_slack_oauth_states: dict[str, dict[str, Any]] = {}
_SLACK_BOT_SCOPES = frozenset({
    "app_mentions:read", "channels:history", "channels:read", "chat:write",
    "files:read", "groups:history", "groups:read", "im:history", "im:read",
    "im:write", "mpim:history", "mpim:read", "users:read",
})


def set_channel_manager(manager: ChannelManager | None) -> None:
    """Wire the gateway instance (called once from the server lifespan)."""
    global _manager
    _manager = manager
    if manager is not None:
        # Topic history survives restarts: the same channels.sqlite directory
        # gets a dedicated topic-history database.
        from atlas.channels.topic_collaboration import configure_topic_history

        configure_topic_history(Path(manager.db_path).with_name("channel-topic-history.sqlite"))


def get_channel_manager() -> ChannelManager:
    if _manager is None:
        raise HTTPException(status_code=503, detail="渠道网关尚未启动")
    return _manager


def set_bot_store(store: BotStore | None) -> None:
    """Wire the bot store (server lifespan or tests)."""
    global _bot_store
    _bot_store = store


def get_bot_store() -> BotStore:
    global _bot_store
    if _bot_store is None:
        _bot_store = BotStore()
    return _bot_store


def set_registration_service(service: RegistrationService | None) -> None:
    """Wire the provider registration service (server lifespan or tests)."""
    global _registration_service
    _registration_service = service


def get_registration_service() -> RegistrationService:
    global _registration_service
    if _registration_service is None:
        _registration_service = RegistrationService(feishu_client=_default_feishu_client())
    return _registration_service


def _default_feishu_client() -> Any:
    """Real Feishu/Lark registration broker only when explicitly configured."""
    import os

    endpoint = str(os.environ.get("ATLAS_FEISHU_REGISTRATION_ENDPOINT") or "").strip()
    if not endpoint:
        return None
    try:
        from atlas.channels.registrations import HttpFeishuRegistrationClient

        return HttpFeishuRegistrationClient(endpoint)
    except RegistrationError:
        return None


def _require_trusted_origin(request: Request) -> None:
    """Mirror of the app-level OriginGuard rule for standalone mounts."""
    trusted = is_trusted(
        request.headers.get("origin"),
        request.headers.get(TOKEN_HEADER),
        fetch_site=request.headers.get("sec-fetch-site"),
    )
    if not trusted:
        raise HTTPException(status_code=403, detail="Requests from this origin are not allowed")


@router.get("")
@router.get("/status")
async def channel_status() -> dict[str, Any]:
    """Aggregate channel gateway status."""
    return get_channel_manager().status()


@router.get("/catalog")
async def channel_catalog() -> dict[str, Any]:
    """Return shared capabilities plus the live adapter registration state."""
    from atlas.channels.catalog import channels_with_registry

    return {"channels": channels_with_registry(_manager.registry if _manager else {})}


@router.get("/whatsapp/pairing", dependencies=[Depends(_require_trusted_origin)])
async def whatsapp_pairing_status() -> dict[str, Any]:
    """Expose only the current local QR and transport state to the trusted UI."""
    manager = get_channel_manager()
    adapter = manager.adapters.get("whatsapp")
    status = getattr(adapter, "pairing_status", None)
    if not callable(status):
        return {"state": "not_running", "qr": "", "error": "请先启用 WhatsApp 渠道"}
    return status()


@router.post("/whatsapp/pairing/reset", dependencies=[Depends(_require_trusted_origin)])
async def whatsapp_pairing_reset() -> dict[str, Any]:
    """Forget the local WhatsApp Web session and restart pairing with a fresh QR."""
    manager = get_channel_manager()
    adapter = manager.adapters.get("whatsapp")
    state_directory = getattr(adapter, "state_directory", None)
    if not isinstance(state_directory, Path):
        raise HTTPException(status_code=409, detail="WhatsApp 适配器尚未启动")
    session = state_directory / "session"
    if session.is_symlink():
        raise HTTPException(status_code=409, detail="WhatsApp 会话目录不能是符号链接")
    resolved_parent = state_directory.resolve()
    resolved_session = session.resolve(strict=False)
    if resolved_session.parent != resolved_parent or resolved_session.name != "session":
        raise HTTPException(status_code=409, detail="WhatsApp 会话目录超出了本机渠道数据目录")
    config = dict(manager.configs.get("whatsapp") or {})
    manager.configure("whatsapp", {"enabled": False})
    await manager._reconcile_channel("whatsapp", force=True)
    if session.exists():
        shutil.rmtree(session)
    manager.configure("whatsapp", {**config, "enabled": True})
    await manager._reconcile_channel("whatsapp", force=True)
    await asyncio.sleep(0)
    return {"ok": True, "state": "pairing", "message": "已解除本机设备会话，正在生成新的配对码"}


@router.get("/wechat-personal/login", dependencies=[Depends(_require_trusted_origin)])
async def wechat_personal_login_status() -> dict[str, Any]:
    """Return the local QR login state without exposing transport credentials."""
    manager = get_channel_manager()
    adapter = manager.adapters.get("wechat_personal")
    status = getattr(adapter, "login_status", None)
    if callable(status):
        return status()
    enabled = bool((manager.configs.get("wechat_personal") or {}).get("enabled"))
    return {"state": "starting" if enabled else "not_running", "qr": "", "expires_at": None,
            "error": "个人微信渠道尚未启动" if enabled else "请先启用个人微信渠道"}


@router.post("/wechat-personal/start", dependencies=[Depends(_require_trusted_origin)])
async def wechat_personal_start() -> dict[str, Any]:
    """Enable the configured personal WeChat adapter and begin QR login."""
    manager = get_channel_manager()
    if "wechat_personal" not in manager.registry:
        raise HTTPException(status_code=404, detail="个人微信适配器尚未注册")
    config = dict(manager.configs.get("wechat_personal") or {})
    manager.configure("wechat_personal", {**config, "enabled": True})
    await manager._reconcile_channel("wechat_personal", force=True)
    await asyncio.sleep(0)
    return {"ok": True, **await wechat_personal_login_status()}


@router.post("/wechat-personal/stop", dependencies=[Depends(_require_trusted_origin)])
async def wechat_personal_stop() -> dict[str, Any]:
    """Disable the personal WeChat adapter and close its local transport."""
    manager = get_channel_manager()
    if "wechat_personal" not in manager.registry:
        raise HTTPException(status_code=404, detail="个人微信适配器尚未注册")
    config = dict(manager.configs.get("wechat_personal") or {})
    manager.configure("wechat_personal", {**config, "enabled": False})
    await manager._reconcile_channel("wechat_personal", force=True)
    return {"ok": True, "state": "stopped", "qr": "", "expires_at": None, "error": ""}


@router.get("/dependencies/status", dependencies=[Depends(_require_trusted_origin)])
async def channel_dependency_install_status() -> dict[str, Any]:
    """Return progress for the optional SDK installer without exposing credentials."""
    return dict(_install_state)


@router.post("/dependencies/{channel}/install", dependencies=[Depends(_require_trusted_origin)])
async def install_channel_dependencies(channel: str) -> dict[str, Any]:
    """Install one adapter's pinned Python or local Node bridge dependencies."""
    channel = channel.strip().lower()
    packages = _CHANNEL_INSTALL_PACKAGES.get(channel)
    if packages is None and channel != "whatsapp":
        raise HTTPException(status_code=404, detail="该渠道没有可安装的可选依赖")
    if _install_lock.locked():
        raise HTTPException(status_code=409, detail="另一个渠道依赖安装正在进行")
    async with _install_lock:
        _install_state.update(status="installing", channel=channel, message="正在安装渠道依赖…")
        output_lines: list[str] = []
        try:
            command: list[str]
            if channel == "whatsapp":
                from atlas.tools.node_runtime import resolve_node_runtime

                bridge = Path(__file__).resolve().parents[1] / "channels" / "whatsapp_bridge"
                runtime = resolve_node_runtime()
                node = runtime.executable
                npm_cli = runtime.npm_script
                if node is None:
                    raise RuntimeError("Atlas bundled Node.js is unavailable")
                if npm_cli is None:
                    npm = shutil.which("npm")
                    npm_cli = Path(npm).parent / "node_modules" / "npm" / "bin" / "npm-cli.js" if npm else None
                if not npm_cli or not npm_cli.is_file():
                    raise RuntimeError("npm is unavailable; install Atlas bundled Node.js runtime first")
                command = [str(node), str(npm_cli), "ci", "--omit=dev", "--no-audit", "--no-fund", "--prefix", str(bridge)]
            else:
                command = [sys.executable, "-m", "pip", "install", *packages]
            process = await asyncio.create_subprocess_exec(
                *command,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            assert process.stdout is not None
            deadline = asyncio.get_running_loop().time() + 900
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError("渠道依赖安装超过 15 分钟")
                raw_line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
                if not raw_line:
                    break
                output_lines.append(raw_line.decode("utf-8", errors="replace").rstrip())
                del output_lines[:-40]
                _install_state.update(message="\n".join(output_lines)[-6000:])
            return_code = await asyncio.wait_for(process.wait(), timeout=max(0.1, deadline - asyncio.get_running_loop().time()))
        except (OSError, TimeoutError, asyncio.TimeoutError) as exc:
            if "process" in locals() and process.returncode is None:
                process.kill()
                await process.wait()
            message = f"依赖安装失败：{type(exc).__name__}: {str(exc)[:400]}"
            _install_state.update(status="failed", message=message)
            raise HTTPException(status_code=500, detail=message) from exc
        output = "\n".join(output_lines)
        output = output[-6000:]
        if return_code != 0:
            message = f"依赖安装退出码 {return_code}\n{output}"[:6500]
            _install_state.update(status="failed", message=message)
            raise HTTPException(status_code=500, detail=message)
        if _manager is not None:
            from atlas.channels.adapters import register_builtin_channels
            register_builtin_channels(_manager.register_channel)
        _install_state.update(status="complete", message=output or "依赖安装成功")
        return {"ok": True, "channel": channel, "python": sys.executable if channel != "whatsapp" else None, "output": output[-3000:]}


class SessionLinkPayload(BaseModel):
    agent_id: str = Field(min_length=1, max_length=120)
    channel: str = Field(min_length=1, max_length=80)
    account: str = Field(default="", max_length=120)
    peer: str = Field(min_length=1, max_length=240)
    conversation_id: str = Field(min_length=1, max_length=120)
    linked_by: str = Field(default="local-user", min_length=1, max_length=120)


class HandoffStatePayload(BaseModel):
    state: Literal["agent", "human", "paused"]


@router.get("/session-links", dependencies=[Depends(_require_trusted_origin)])
async def list_session_links() -> dict[str, Any]:
    """List explicit cross-channel aliases (identity keys only)."""
    from atlas import server as atlas_server

    bridge = getattr(atlas_server, "gateway_bridge", None)
    if bridge is None:
        raise HTTPException(status_code=503, detail="渠道会话服务尚未启动")
    return {"links": bridge.sessions.links()}


@router.put("/session-links", dependencies=[Depends(_require_trusted_origin)])
async def put_session_link(payload: SessionLinkPayload, request: Request) -> dict[str, Any]:
    """Bind one channel identity to an existing conversation explicitly."""
    from atlas import server as atlas_server
    from atlas.persistent_agents import session_key

    bridge = getattr(atlas_server, "gateway_bridge", None)
    if bridge is None:
        raise HTTPException(status_code=503, detail="渠道会话服务尚未启动")
    if payload.channel not in bridge.manager.registry:
        raise HTTPException(status_code=404, detail="渠道尚未注册")
    memory = getattr(atlas_server, "memory", None)
    conversation = await memory.get_conversation(payload.conversation_id) if memory else None
    if not conversation:
        raise HTTPException(status_code=404, detail="目标会话不存在")
    key = session_key(payload.agent_id.strip(), channel=payload.channel.strip(),
                      account=payload.account.strip(), peer=payload.peer.strip())
    try:
        bridge.sessions.link(key, payload.conversation_id.strip(), linked_by=payload.linked_by.strip())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    log.info("channels.session_link_created", actor=payload.linked_by, channel=payload.channel,
             account=payload.account or "default", peer=payload.peer,
             conversation_id=payload.conversation_id, origin=request.headers.get("origin", ""))
    return {"ok": True, "session_key": key, "conversation_id": payload.conversation_id}


@router.delete("/session-links", dependencies=[Depends(_require_trusted_origin)])
async def delete_session_link(session_key: str) -> dict[str, Any]:
    """Remove an explicit alias so the channel identity creates a fresh session."""
    from atlas import server as atlas_server

    bridge = getattr(atlas_server, "gateway_bridge", None)
    if bridge is None:
        raise HTTPException(status_code=503, detail="渠道会话服务尚未启动")
    return {"ok": True, "removed": bridge.sessions.unlink(session_key)}


@router.get("/handoffs", dependencies=[Depends(_require_trusted_origin)])
async def list_handoffs() -> dict[str, Any]:
    """List active human takeovers and their auditable state events."""
    from atlas import server as atlas_server

    bridge = getattr(atlas_server, "gateway_bridge", None)
    if bridge is None:
        raise HTTPException(status_code=503, detail="渠道会话服务尚未启动")
    handoffs = bridge.sessions.handoffs(active_only=False)
    for item in handoffs:
        item["events"] = bridge.sessions.handoff_events(item["handoff_id"])
    return {"handoffs": handoffs}


@router.put("/handoffs/{handoff_id}", dependencies=[Depends(_require_trusted_origin)])
async def set_handoff_state(handoff_id: str, payload: HandoffStatePayload) -> dict[str, Any]:
    """Resume bot ownership or leave an ended handoff paused from local settings."""
    from atlas import server as atlas_server

    bridge = getattr(atlas_server, "gateway_bridge", None)
    if bridge is None:
        raise HTTPException(status_code=503, detail="渠道会话服务尚未启动")
    current = bridge.sessions.get_handoff(handoff_id)
    if current is None:
        raise HTTPException(status_code=404, detail="接管记录不存在")
    saved = bridge.sessions.update_handoff(handoff_id, payload.state, "local-user")
    for channel, chat, account in ((current["source_channel"], current["source_chat"], current["source_account"]),
                                   (current["human_channel"], current["human_chat"], current["human_account"])):
        with suppress(Exception):
            await bridge.manager.send(channel, chat,
                                      "bot 自动回复已恢复。" if payload.state == "agent" else "接管已结束；bot 保持暂停。",
                                      account=account)
    return {"handoff": saved, "events": bridge.sessions.handoff_events(handoff_id)}


class ChannelPolicyPayload(BaseModel):
    """Runtime DM/group admission policy; fields mirror ChannelManager._admit."""

    dm_policy: Literal["disabled", "pairing", "open", "allowlist"]
    dm_allowlist: list[str]
    allow_when_empty: bool
    group_policy: Literal["disabled", "open", "allowlist"]
    group_allowlist: list[str]
    require_mention: bool


class AccountsPayload(BaseModel):
    configs: dict[str, dict[str, Any]]


def _resolve_legacy_telegram_service() -> Any:
    """Return the legacy ``TelegramService`` singleton held by ``atlas.server``.

    Local import on purpose: ``atlas.server`` imports this router at boot, so a
    module-level import would be circular. Returns None when the server module
    is unavailable (standalone router mounts) or the service was never built.
    """
    try:
        from atlas import server as atlas_server  # noqa: PLC0415 — 避免循环导入
    except Exception:  # pragma: no cover - server module not importable here
        log.debug("channels.legacy_telegram_probe_failed", exc_info=True)
        return None
    return getattr(atlas_server, "telegram_service", None)


async def _stop_legacy_telegram_poller() -> bool:
    """Best-effort stop of the legacy ``TelegramService`` getUpdates poller.

    The gateway telegram adapter and the legacy poller drive the same bot
    token with competing update offsets, so enabling the gateway at runtime
    must retire the poller immediately (server.py only decides at boot).
    Never raises: the service may be None / already stopped, and channel
    configuration must not fail because of the legacy half. Returns whether a
    stop was actually invoked.
    """
    service = _resolve_legacy_telegram_service()
    if service is None:
        return False
    stop = getattr(service, "stop", None)
    if not callable(stop):
        return False
    try:
        result = stop()
        if inspect.isawaitable(result):
            await result
    except Exception as exc:
        # H6: blind catch must at least log with the traceback (BLE001).
        log.exception("channels.legacy_telegram_stop_failed", error=str(exc))
        return False
    log.info("channels.legacy_telegram_poller_stopped")
    return True


@router.put("/accounts", dependencies=[Depends(_require_trusted_origin)])
async def put_accounts(payload: AccountsPayload) -> dict[str, Any]:
    """Persist non-secret channel configuration (enabled/account/settings)."""
    manager = get_channel_manager()
    saved: dict[str, dict[str, Any]] = {}
    for name, config in (payload.configs or {}).items():
        if name not in manager.registry:
            raise HTTPException(status_code=404, detail=f"未注册的渠道：{name}")
        cleaned = {k: v for k, v in config.items() if k not in _SECRET_FIELDS}
        saved[name] = manager.configure(name, cleaned)
        if name == "telegram" and cleaned.get("enabled"):
            # P10: enabling the gateway telegram adapter at runtime must stop
            # the legacy getUpdates poller — otherwise both poll one bot token.
            await _stop_legacy_telegram_poller()
    return {"ok": True, "configs": saved, **_without_channels(manager.status())}


@router.put("/{channel}/policy", dependencies=[Depends(_require_trusted_origin)])
async def put_channel_policy(channel: str, payload: ChannelPolicyPayload) -> dict[str, Any]:
    """Persist and apply a channel's real DM/group admission policy."""
    manager = get_channel_manager()
    if channel not in manager.registry:
        raise HTTPException(status_code=404, detail=f"未注册的渠道：{channel}")
    policy = payload.model_dump()
    for key in ("dm_allowlist", "group_allowlist"):
        policy[key] = list(dict.fromkeys(entry.strip() for entry in policy[key] if entry.strip()))
    manager.set_policy(channel, policy)
    return {"ok": True, "channel": channel, "policy": dict(manager.policies[channel])}


class CredentialPayload(BaseModel):
    channel: str
    field: str
    value: str = ""


@router.post("/credential", dependencies=[Depends(_require_trusted_origin)])
async def set_credential(payload: CredentialPayload) -> dict[str, Any]:
    """Store (or clear, when ``value`` is empty) one channel credential."""
    manager = get_channel_manager()
    channel, field_name = payload.channel.strip(), payload.field.strip()
    if not channel or not field_name:
        raise HTTPException(status_code=422, detail="channel/field 不能为空")
    store = manager.credentials
    try:
        if payload.value.strip():
            store.set(channel, field_name, payload.value.strip())
        else:
            store.delete(channel, field_name)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    restarted = await manager.restart_channel(channel)
    return {
        "ok": True,
        "channel": channel,
        "field": field_name,
        "set": bool(payload.value.strip()),
        "restarted": restarted,
    }


class SlackOAuthStart(BaseModel):
    client_id: str
    redirect_uri: str


@router.post("/slack/oauth/start", dependencies=[Depends(_require_trusted_origin)])
async def slack_oauth_start(payload: SlackOAuthStart) -> dict[str, str]:
    """Create a one-use OAuth state and Slack app install link."""
    from atlas.channels.adapters._vendor.credentials_bridge import get_channel_secret

    client_id = payload.client_id.strip()
    redirect_uri = payload.redirect_uri.strip()
    if not client_id or len(client_id) > 200:
        raise HTTPException(422, "请先填写 Slack OAuth Client ID")
    try:
        from urllib.parse import urlparse
        parsed = urlparse(redirect_uri)
        if parsed.scheme != "http" or not parsed.hostname or parsed.path != "/api/channels/slack/oauth/callback" or parsed.query or parsed.fragment:
            raise ValueError
        if not ipaddress.ip_address(parsed.hostname).is_loopback and parsed.hostname != "localhost":
            raise ValueError
    except ValueError as exc:
        raise HTTPException(422, "OAuth 回调地址必须是本机 /api/channels/slack/oauth/callback") from exc
    if not get_channel_secret("slack", "oauth_client_secret"):
        raise HTTPException(422, "请先在 Slack 设置中保存 OAuth Client Secret")
    now = time.monotonic()
    for key, entry in list(_slack_oauth_states.items()):
        if entry["expires"] <= now:
            _slack_oauth_states.pop(key, None)
    state = secrets.token_urlsafe(32)
    _slack_oauth_states[state] = {"client_id": client_id, "redirect_uri": redirect_uri, "expires": now + 600}
    query = urlencode({
        "client_id": client_id, "scope": ",".join(sorted(_SLACK_BOT_SCOPES)),
        "redirect_uri": redirect_uri, "state": state,
    })
    return {"url": f"https://slack.com/oauth/v2/authorize?{query}", "redirect_uri": redirect_uri}


class SlackOAuthConfig(BaseModel):
    client_id: str
    client_secret: str = ""


@router.post("/slack/oauth/config", dependencies=[Depends(_require_trusted_origin)])
async def slack_oauth_save_config(payload: SlackOAuthConfig) -> dict[str, Any]:
    """Persist public app id and write-only app secret in the channel credential vault."""
    client_id = payload.client_id.strip()
    if not client_id or len(client_id) > 200:
        raise HTTPException(422, "Slack OAuth Client ID 不能为空")
    manager = get_channel_manager()
    manager.configure("slack", {"oauth_client_id": client_id})
    if payload.client_secret.strip():
        try:
            manager.credentials.set("slack", "oauth_client_secret", payload.client_secret.strip())
        except RuntimeError as exc:
            raise HTTPException(503, "无法把 OAuth Client Secret 保存到系统凭据库") from exc
    from atlas.channels.adapters._vendor.credentials_bridge import get_channel_secret

    return {"ok": True, "client_id": client_id,
            "client_secret_configured": bool(get_channel_secret("slack", "oauth_client_secret"))}


@router.get("/slack/oauth/config")
async def slack_oauth_get_config(request: Request) -> dict[str, Any]:
    from atlas.channels.adapters._vendor.credentials_bridge import get_channel_secret

    manager = get_channel_manager()
    host = request.url.hostname or "127.0.0.1"
    port = request.url.port
    authority = f"{host}:{port}" if port else host
    return {
        "client_id": str((manager.configs.get("slack") or {}).get("oauth_client_id") or ""),
        "client_secret_configured": bool(get_channel_secret("slack", "oauth_client_secret")),
        "redirect_uri": f"http://{authority}/api/channels/slack/oauth/callback",
    }


@router.get("/slack/oauth/callback")
async def slack_oauth_callback(code: str = "", state: str = "", error: str = "") -> dict[str, Any]:
    """Exchange a one-use Slack OAuth code, persist bot token, enable and check Slack."""
    from atlas.channels.adapters._vendor.credentials_bridge import get_channel_secret
    grant = _slack_oauth_states.pop(state, None)
    if not state or grant is None or grant["expires"] < time.monotonic():
        raise HTTPException(400, "Slack 授权状态无效或已过期，请重新开始安装")
    if error:
        raise HTTPException(400, f"Slack 安装未完成：{error[:100]}")
    if not code:
        raise HTTPException(400, "Slack 未返回授权码")
    client_secret = get_channel_secret("slack", "oauth_client_secret")
    if not client_secret:
        raise HTTPException(422, "本机没有 Slack OAuth Client Secret")
    import httpx

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post("https://slack.com/api/oauth.v2.access", data={
                "client_id": grant["client_id"], "client_secret": client_secret,
                "code": code, "redirect_uri": grant["redirect_uri"],
            })
            response.raise_for_status()
            result = response.json()
    except Exception as exc:
        log.warning("slack.oauth_exchange_failed", error_type=type(exc).__name__)
        raise HTTPException(502, "Slack 授权码交换失败，请检查网络和 Redirect URL") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        reason = str(result.get("error") or "响应无效") if isinstance(result, dict) else "响应无效"
        raise HTTPException(502, f"Slack 授权失败：{reason[:100]}")
    scopes = {item.strip() for item in str(result.get("scope") or "").split(",") if item.strip()}
    missing = sorted(_SLACK_BOT_SCOPES - scopes)
    if missing:
        raise HTTPException(422, "Slack 授权缺少所需 scope：" + ", ".join(missing))
    bot_token = str(result.get("access_token") or "")
    if not bot_token.startswith("xoxb-"):
        raise HTTPException(502, "Slack 没有返回有效的 Bot Token")
    manager = get_channel_manager()
    try:
        manager.credentials.set("slack", "bot_token", bot_token)
        manager.configure("slack", {"enabled": True})
        await manager.restart_channel("slack")
    except Exception as exc:
        log.warning("slack.oauth_install_apply_failed", error_type=type(exc).__name__)
        raise HTTPException(503, "授权成功，但本机无法保存凭据或启用 Slack 渠道") from exc
    team = result.get("team") if isinstance(result.get("team"), dict) else {}
    status = next((row for row in manager.status().get("channels", []) if row.get("name") == "slack"), {})
    return {
        "ok": True, "team": str(team.get("name") or "Slack 工作区"),
        "enabled": bool(status.get("enabled")), "running": bool(status.get("running")),
        "connection": "connected" if status.get("running") else str(status.get("last_error") or "等待 Socket Mode App Token（xapp-）"),
        "app_token_configured": bool(get_channel_secret("slack", "app_token")),
    }


class TestPayload(BaseModel):
    channel: str
    chat_id: str
    text: str = ""


class SendMessagePayload(BaseModel):
    channel: str = Field(min_length=1, max_length=80)
    target: str = Field(min_length=1, max_length=512)
    text: str = Field(min_length=1, max_length=10000)


@router.post("/send", dependencies=[Depends(_require_trusted_origin)])
async def send_to_channel(payload: SendMessagePayload) -> dict[str, Any]:
    """Queue a user-directed message through the same durable channel delivery path."""
    manager = get_channel_manager()
    try:
        channel, target = manager.validate_target(payload.channel, payload.target)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    text = payload.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="消息内容不能为空")
    key = await manager.send(channel, target, text, metadata={"source": "manual"})
    record = manager.delivery.get(key)
    return {"ok": True, "idempotency_key": key, "status": record.status if record else "pending"}


@router.get("/delivery/{key}", dependencies=[Depends(_require_trusted_origin)])
async def channel_delivery_status(key: str) -> dict[str, Any]:
    """Return a safe delivery outcome without exposing adapter errors or message text."""
    if len(key) != 64 or any(char not in "0123456789abcdef" for char in key.lower()):
        raise HTTPException(status_code=422, detail="幂等键格式无效")
    record = get_channel_manager().delivery.get(key)
    if record is None:
        raise HTTPException(status_code=404, detail="没有找到对应的投递记录")
    status_message = {
        "pending": "消息已排队，等待投递" if record.attempts == 0 else "投递失败，已安排重试",
        "sending": "正在投递",
        "delivered": "已送达",
        "dead": "投递失败，已停止重试",
    }.get(record.status, record.status)
    return {
        "idempotency_key": record.idempotency_key, "channel": record.channel,
        "target": record.chat_id, "status": record.status, "attempts": record.attempts,
        "next_retry_at": record.next_retry_at or None, "message": status_message,
    }


@router.post("/test", dependencies=[Depends(_require_trusted_origin)])
async def send_test(payload: TestPayload) -> dict[str, Any]:
    """Send a test message through the durable delivery queue."""
    manager = get_channel_manager()
    if payload.channel not in manager.registry:
        raise HTTPException(status_code=404, detail=f"未注册的渠道：{payload.channel}")
    key = await manager.send_test(payload.channel, payload.chat_id, payload.text)
    return {"ok": True, "idempotency_key": key}


@router.post("/{channel}/inbound")
async def channel_inbound(channel: str, request: Request) -> dict[str, Any]:
    """Webhook ingress — HMAC verified and queued by the gateway."""
    manager = get_channel_manager()
    body = await request.body()
    try:
        return await manager.handle_webhook(channel, dict(request.headers), body)
    except WebhookError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Bot management (ZCode BotConfig/BotState parity)
# ---------------------------------------------------------------------------


_BOT_PROVIDER_MODULES: dict[str, tuple[str, str]] = {
    "telegram": ("atlas.channels.adapters.telegram", "TelegramAdapter"),
    "feishu": ("atlas.channels.adapters.feishu", "FeishuAdapter"),
    "lark": ("atlas.channels.adapters.feishu", "LarkAdapter"),
    "weixin": ("atlas.channels.adapters.weixin_qq", "WeixinAdapter"),
    "wechat_personal": ("atlas.channels.adapters.wechat_personal", "WeChatPersonalAdapter"),
    "webhook": ("atlas.channels.adapters.webhook", "WebhookAdapter"),
    "qqbot": ("atlas.channels.adapters.weixin_qq", "QQBotAdapter"),
}
_PROVIDER_ORDER = (
    "telegram", "feishu", "lark", "weixin", "wechat_personal", "webhook", "qqbot",
    "slack", "dingtalk", "wecom", "whatsapp", "discord",
)


def _channel_rows_by_name() -> dict[str, dict[str, Any]]:
    if _manager is None:
        return {}
    try:
        return {str(row.get("name")): row for row in _manager.status().get("channels", [])}
    except Exception:  # noqa: BLE001 — a degraded gateway must not hide catalogs
        log.warning("channel status unavailable for provider catalog", exc_info=True)
        return {}


def _provider_capabilities(provider: str) -> dict[str, Any]:
    """Adapter capabilities even when the optional SDK is not installed."""
    if _manager is not None:
        adapter = _manager.adapters.get(provider)
        if adapter is not None:
            try:
                return dict(adapter.capabilities())
            except (AttributeError, TypeError, ValueError):
                pass
        factory = _manager.registry.get(provider)
        if factory is not None:
            try:
                return dict(factory.capabilities())
            except (AttributeError, TypeError, ValueError):
                pass
    target = _BOT_PROVIDER_MODULES.get(provider)
    if target is not None:
        import importlib

        try:
            adapter = getattr(importlib.import_module(target[0]), target[1])
            return dict(adapter.capabilities())
        except (ImportError, AttributeError, TypeError, ValueError):
            return {}
    return {}


def _provider_adapter_health(provider: str) -> dict[str, Any]:
    if _manager is None:
        return {}
    adapter = _manager.adapters.get(provider)
    health = getattr(adapter, "health", None) if adapter is not None else None
    if not callable(health):
        return {}
    try:
        return dict(health())
    except Exception:  # noqa: BLE001 — health is advisory
        return {}


def _provider_rows() -> list[dict[str, Any]]:
    service = get_registration_service()
    specs = {str(row["id"]): row for row in service.provider_infos()}
    bots = get_bot_store().list_bots()
    bot_counts: dict[str, int] = {}
    for bot in bots:
        bot_counts[str(bot.get("provider"))] = bot_counts.get(str(bot.get("provider")), 0) + 1
    registry = dict(_manager.registry) if _manager is not None else {}
    status_rows = _channel_rows_by_name()
    known = set(specs) | set(registry) | set(bot_counts)
    ordered = [name for name in _PROVIDER_ORDER if name in known]
    ordered += sorted(known - set(ordered))
    result = []
    for provider in ordered:
        spec = dict(specs.get(provider) or {
            "id": provider, "label": provider, "registration": "manual",
            "description": "", "setup": "", "docs": "", "domains": [],
            "external_blocked": False, "available": provider in registry,
        })
        row = status_rows.get(provider) or {}
        registered = provider in registry
        spec.update({
            "registered": registered,
            "capabilities": _provider_capabilities(provider),
            "enabled": bool(row.get("enabled")),
            "running": bool(row.get("running")),
            "paused": bool(row.get("paused")),
            "last_error": str(row.get("last_error") or ""),
            "health": _provider_adapter_health(provider) or row.get("health") or {},
            "bot_count": bot_counts.get(provider, 0),
        })
        result.append(spec)
    return result


@router.get("/bot-providers")
async def list_bot_providers() -> dict[str, Any]:
    """Provider catalog for the Bot dialog: registration kind, capabilities, health."""
    return {"providers": _provider_rows()}


@router.get("/bot-providers/{provider}/health")
async def bot_provider_health(provider: str) -> dict[str, Any]:
    wanted = provider.strip().lower()
    rows = {row["id"]: row for row in _provider_rows()}
    row = rows.get(wanted)
    if row is None:
        raise HTTPException(status_code=404, detail=f"未知 bot provider: {provider}")
    return {"provider": wanted, **row, "bots": [
        bot for bot in get_bot_store().list_bots()
        if str(bot.get("provider")) == wanted
    ]}


class ProviderRegistrationPayload(BaseModel):
    domain: str = Field(default="", max_length=40)
    bot_id: str = Field(default="", max_length=100)
    account: str = Field(default="", max_length=120)


async def _activate_registered_provider(provider: str) -> dict[str, Any]:
    """Enable the freshly registered channel and restart it when running."""
    if _manager is None:
        return {"enabled": False, "restarted": False, "target": ""}
    target = provider
    if provider == "weixin":
        # An iLink login only helps the personal adapter, and only once a
        # transport is injected; never enable the official callback adapter
        # with an iLink token it cannot use.
        adapter = _manager.adapters.get("wechat_personal")
        configured = bool(adapter is not None and callable(
            getattr(adapter, "transport_configured", None)
        ) and adapter.transport_configured())
        if not configured:
            return {"enabled": False, "restarted": False, "target": "wechat_personal"}
        target = "wechat_personal"
    if target not in _manager.registry:
        return {"enabled": False, "restarted": False, "target": target}
    config = dict(_manager.configs.get(target) or {})
    _manager.configure(target, {**config, "enabled": True})
    restarted = False
    try:
        restarted = await _manager.restart_channel(target)
    except Exception:  # noqa: BLE001 — credentials are saved; startup retries later
        log.warning("registered channel restart failed", channel=target, exc_info=True)
    return {"enabled": True, "restarted": bool(restarted), "target": target}


@router.post("/bot-providers/{provider}/registration",
             dependencies=[Depends(_require_trusted_origin)])
async def begin_provider_registration(
    provider: str, payload: ProviderRegistrationPayload | None = None,
) -> dict[str, Any]:
    """Start a provider QR registration/login (fake providers are injected in tests)."""
    body = payload or ProviderRegistrationPayload()
    try:
        # Provider registration clients are synchronous HTTP/device flows;
        # keep the event loop free for other requests.
        registration = await asyncio.to_thread(
            get_registration_service().begin,
            provider, domain=body.domain, bot_id=body.bot_id, account=body.account,
        )
        return {"registration": registration}
    except RegistrationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/bot-providers/registration/{session_id}",
            dependencies=[Depends(_require_trusted_origin)])
async def poll_provider_registration(session_id: str) -> dict[str, Any]:
    """Poll one registration session; terminal success saves credentials server-side."""
    try:
        registration = await asyncio.to_thread(
            get_registration_service().poll, session_id,
        )
        if registration.get("state") == "success":
            registration["activation"] = await _activate_registered_provider(
                str(registration.get("provider") or ""),
            )
        return {"registration": registration}
    except RegistrationNotFoundError as exc:
        raise HTTPException(status_code=404, detail="注册会话不存在") from exc


@router.delete("/bot-providers/registration/{session_id}",
               dependencies=[Depends(_require_trusted_origin)])
async def cancel_provider_registration(session_id: str) -> dict[str, Any]:
    try:
        registration = await asyncio.to_thread(
            get_registration_service().cancel, session_id,
        )
        return {"registration": registration}
    except RegistrationNotFoundError as exc:
        raise HTTPException(status_code=404, detail="注册会话不存在") from exc


class BotCreatePayload(BaseModel):
    id: str = ""
    name: str = Field(min_length=1, max_length=120)
    provider: str = Field(min_length=1, max_length=40)
    account: str = ""
    enabled: bool = True
    reply_mode: Literal["final", "stream"] = "final"
    reply_granularity: Literal[
        "assistantChanges", "assistantToolcallsChanges", "summaryChanges", "streamingCard",
    ] = "assistantChanges"
    allowed_commands: list[str] = Field(default_factory=list)
    allowed_workspaces: dict[str, Any] = Field(default_factory=dict)


class BotPatchPayload(BaseModel):
    name: str | None = None
    provider: str | None = None
    account: str | None = None
    enabled: bool | None = None
    reply_mode: Literal["final", "stream"] | None = None
    reply_granularity: Literal[
        "assistantChanges", "assistantToolcallsChanges", "summaryChanges", "streamingCard",
    ] | None = None
    allowed_commands: list[str] | None = None
    allowed_workspaces: dict[str, Any] | None = None


class BindCodePayload(BaseModel):
    ttl_seconds: int = Field(default=30, ge=5, le=600)


class BotBindPayload(BaseModel):
    code: str = Field(min_length=1, max_length=16)
    provider_user_id: str = Field(min_length=1, max_length=200)
    chat_id: str = ""


class BotCommandPayload(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    provider_user_id: str = ""
    chat_id: str = ""


class BotTaskPayload(BaseModel):
    task_id: str = Field(min_length=1, max_length=200)
    provider_user_id: str = ""
    workspace: str = ""


class BotGroupPayload(BaseModel):
    chat_id: str = Field(min_length=1, max_length=200)
    thread_id: str = ""
    task_id: str = ""
    workspace: str = ""
    authorization_id: str = ""


class BotPendingPayload(BaseModel):
    kind: Literal["permission", "elicitation"] = "permission"
    request_id: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: float = Field(default=300.0, ge=5, le=86400)


class BotPendingResolvePayload(BaseModel):
    decision: Literal["approved", "denied"] = "approved"
    resolved_by: str = ""
    response: dict[str, Any] = Field(default_factory=dict)


class BotInboundPayload(BaseModel):
    text: str = ""
    provider_user_id: str = ""
    chat_id: str = ""
    thread_id: str = ""
    is_group: bool = False


@router.get("/bot-inbound/resolve")
async def resolve_bot_inbound(provider: str, account: str = "", chat_id: str = "") -> dict[str, Any]:
    """Resolve provider/account traffic to one enabled bot (or report ambiguity)."""
    return get_bot_store().resolve_inbound(provider, account=account, chat_id=chat_id)


@router.get("/bots")
async def list_bots() -> dict[str, Any]:
    store = get_bot_store()
    bots = store.list_bots()
    return {"bots": [{**bot, "state": store.state(str(bot["id"]))} for bot in bots]}


@router.post("/bots", status_code=201, dependencies=[Depends(_require_trusted_origin)])
async def create_bot(payload: BotCreatePayload) -> dict[str, Any]:
    try:
        return {"bot": get_bot_store().create_bot(payload.model_dump())}
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/bots/{bot_id}")
async def get_bot(bot_id: str) -> dict[str, Any]:
    store = get_bot_store()
    bot = store.get_bot(bot_id)
    if bot is None:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}")
    return {"bot": bot, "state": store.state(bot_id)}


@router.patch("/bots/{bot_id}", dependencies=[Depends(_require_trusted_origin)])
async def patch_bot(bot_id: str, payload: BotPatchPayload) -> dict[str, Any]:
    try:
        return {"bot": get_bot_store().update_bot(bot_id, payload.model_dump(exclude_none=True))}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/bots/{bot_id}", dependencies=[Depends(_require_trusted_origin)])
async def delete_bot(bot_id: str) -> dict[str, Any]:
    return {"deleted": get_bot_store().delete_bot(bot_id), "id": bot_id}


@router.post("/bots/{bot_id}/bind-code", dependencies=[Depends(_require_trusted_origin)])
async def create_bot_bind_code(bot_id: str, payload: BindCodePayload | None = None) -> dict[str, Any]:
    try:
        return get_bot_store().issue_bind_code(bot_id, payload.ttl_seconds if payload else 30)
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/bots/{bot_id}/bind", dependencies=[Depends(_require_trusted_origin)])
async def bind_bot(bot_id: str, payload: BotBindPayload) -> dict[str, Any]:
    try:
        return {"state": get_bot_store().bind(
            bot_id, payload.code, provider_user_id=payload.provider_user_id,
            chat_id=payload.chat_id,
        )}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/bots/{bot_id}/state")
async def get_bot_state(bot_id: str) -> dict[str, Any]:
    try:
        return {"state": get_bot_store().state(bot_id)}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc


@router.post("/bots/{bot_id}/commands", dependencies=[Depends(_require_trusted_origin)])
async def run_bot_command(bot_id: str, payload: BotCommandPayload) -> dict[str, Any]:
    try:
        return get_bot_store().handle_command(
            bot_id, payload.text,
            provider_user_id=payload.provider_user_id, chat_id=payload.chat_id,
        )
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/bots/{bot_id}/task", dependencies=[Depends(_require_trusted_origin)])
async def set_bot_task(bot_id: str, payload: BotTaskPayload) -> dict[str, Any]:
    try:
        return {"state": get_bot_store().set_active_task(
            bot_id, payload.task_id,
            provider_user_id=payload.provider_user_id, workspace=payload.workspace,
        )}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/bots/{bot_id}/groups")
async def list_bot_groups(bot_id: str, active_only: bool = True) -> dict[str, Any]:
    try:
        rows = get_bot_store().group_sessions(bot_id, active_only=active_only)
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    return {"groups": rows, "count": len(rows)}


@router.post("/bots/{bot_id}/groups", status_code=201, dependencies=[Depends(_require_trusted_origin)])
async def bind_bot_group(bot_id: str, payload: BotGroupPayload) -> dict[str, Any]:
    try:
        return {"group": get_bot_store().bind_group(bot_id, **payload.model_dump())}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/bots/{bot_id}/groups", dependencies=[Depends(_require_trusted_origin)])
async def unbind_bot_group(bot_id: str, chat_id: str, thread_id: str = "") -> dict[str, Any]:
    try:
        deleted = get_bot_store().unbind_group(bot_id, chat_id, thread_id=thread_id)
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    return {"deleted": deleted, "chat_id": chat_id, "thread_id": thread_id}


@router.get("/bots/{bot_id}/pending")
async def list_bot_pending(bot_id: str, include_resolved: bool = False) -> dict[str, Any]:
    store = get_bot_store()
    if store.get_bot(bot_id) is None:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}")
    store.expire_pending(bot_id)
    rows = store.list_pending(bot_id, include_resolved=include_resolved)
    return {"requests": rows, "count": len(rows)}


@router.post("/bots/{bot_id}/pending", status_code=201, dependencies=[Depends(_require_trusted_origin)])
async def create_bot_pending(bot_id: str, payload: BotPendingPayload) -> dict[str, Any]:
    try:
        return {"request": get_bot_store().create_pending(
            bot_id, kind=payload.kind, request_id=payload.request_id,
            payload=payload.payload, ttl_seconds=payload.ttl_seconds,
        )}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc
    except BotError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/bots/{bot_id}/pending/{request_id}/resolve",
             dependencies=[Depends(_require_trusted_origin)])
async def resolve_bot_pending(
    bot_id: str, request_id: str, payload: BotPendingResolvePayload,
) -> dict[str, Any]:
    try:
        return {"request": get_bot_store().resolve_pending(
            bot_id, request_id, decision=payload.decision,
            resolved_by=payload.resolved_by, response=payload.response,
        )}
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail="pending 请求不存在") from exc
    except BotError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/bots/{bot_id}/inbound", dependencies=[Depends(_require_trusted_origin)])
async def route_bot_inbound(bot_id: str, payload: BotInboundPayload) -> dict[str, Any]:
    """Handle one bot-scoped inbound message (commands + task/workspace mapping)."""
    try:
        return get_bot_store().route_inbound(
            bot_id, payload.text, provider_user_id=payload.provider_user_id,
            chat_id=payload.chat_id, thread_id=payload.thread_id, is_group=payload.is_group,
        )
    except BotNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"bot 不存在: {bot_id}") from exc


# ---------------------------------------------------------------------------
# Bot group-result delivery ledger + durable topic history
# ---------------------------------------------------------------------------

_group_ledger: Any = None
_topic_history_store: Any = None


def _channels_data_dir() -> Path:
    if _manager is not None:
        return Path(_manager.db_path).parent
    from atlas.config import get_config

    return get_config().db_path.parent


def set_group_result_ledger(ledger: Any) -> None:
    global _group_ledger
    _group_ledger = ledger


def get_group_result_ledger() -> Any:
    global _group_ledger
    if _group_ledger is None:
        from atlas.channels.group_delivery import GroupResultLedger

        _group_ledger = GroupResultLedger(_channels_data_dir() / "group-results.sqlite")
    return _group_ledger


def set_topic_history_store(store: Any) -> None:
    global _topic_history_store
    _topic_history_store = store


def get_topic_history_store() -> Any:
    global _topic_history_store
    if _topic_history_store is None:
        from atlas.channels.topic_history import TopicHistoryStore

        _topic_history_store = TopicHistoryStore(
            Path(_channels_data_dir()) / "channel-topic-history.sqlite"
        )
    return _topic_history_store


class GroupResultRecordPayload(BaseModel):
    bot_id: str = Field(min_length=1, max_length=100)
    chat_id: str = Field(min_length=1, max_length=200)
    task_id: str = ""
    authorization_id: str = ""
    thread_id: str = ""
    root_message_id: str = ""
    summary: str = ""
    status: Literal["unknown", "sent", "failed", "invalidated"] = "unknown"


class GroupResultReconcilePayload(BaseModel):
    authorization_valid: bool | None = None
    delivery_status: str = ""
    error: str = ""


class TopicPreparePayload(BaseModel):
    topic_key: str = Field(min_length=1, max_length=500)
    consumer_id: str = "default"
    limit: int = Field(default=200, ge=1, le=200)


class TopicAckPayload(BaseModel):
    topic_key: str = Field(min_length=1, max_length=500)
    request_id: str = Field(min_length=1, max_length=100)
    consumer_id: str = "default"
    consumed: bool = True


class TopicResourcePayload(BaseModel):
    topic_key: str = Field(min_length=1, max_length=500)
    resource_id: str = Field(min_length=1, max_length=200)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TopicResourceReadPayload(BaseModel):
    topic_key: str = Field(min_length=1, max_length=500)
    request_id: str = Field(min_length=1, max_length=100)
    task_id: str = Field(min_length=1, max_length=200)


@router.get("/group-results")
async def list_group_results(
    bot_id: str = "", chat_id: str = "", task_id: str = "", status: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    rows = get_group_result_ledger().list(
        bot_id=bot_id, chat_id=chat_id, task_id=task_id, status=status, limit=limit,
    )
    return {"results": rows, "count": len(rows)}


@router.post("/group-results", status_code=201, dependencies=[Depends(_require_trusted_origin)])
async def record_group_result(payload: GroupResultRecordPayload) -> dict[str, Any]:
    try:
        return {"result": get_group_result_ledger().record(**payload.model_dump())}
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/group-results/{result_id}/reconcile", dependencies=[Depends(_require_trusted_origin)])
async def reconcile_group_result(result_id: str, payload: GroupResultReconcilePayload) -> dict[str, Any]:
    ledger = get_group_result_ledger()
    try:
        return {"result": ledger.reconcile(
            result_id, authorization_valid=payload.authorization_valid,
            delivery_status=payload.delivery_status, error=payload.error,
        )}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="群结果投递记录不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.post("/group-results/{result_id}/resend", dependencies=[Depends(_require_trusted_origin)])
async def resend_group_result(result_id: str) -> dict[str, Any]:
    ledger = get_group_result_ledger()
    try:
        row = ledger.resend(result_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="群结果投递记录不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    manager = _manager
    delivery: dict[str, Any] | None = None
    if manager is not None and row.get("delivery_key"):
        record = manager.delivery.get(str(row["delivery_key"]))
        if record is not None:
            delivery = {"idempotency_key": record.idempotency_key, "status": record.status}
    return {"result": row, "delivery": delivery}


@router.post("/group-results/{result_id}/invalidate", dependencies=[Depends(_require_trusted_origin)])
async def invalidate_group_result(result_id: str, payload: GroupResultReconcilePayload | None = None) -> dict[str, Any]:
    try:
        return {"result": get_group_result_ledger().invalidate(
            result_id, (payload.error if payload else "") or "invalidated by operator",
        )}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="群结果投递记录不存在") from exc


@router.post("/topic-history/prepare", dependencies=[Depends(_require_trusted_origin)])
async def prepare_topic_history(payload: TopicPreparePayload) -> dict[str, Any]:
    return get_topic_history_store().prepare_history(
        payload.topic_key, consumer_id=payload.consumer_id, limit=payload.limit,
    )


@router.post("/topic-history/ack", dependencies=[Depends(_require_trusted_origin)])
async def ack_topic_history(payload: TopicAckPayload) -> dict[str, Any]:
    try:
        cursor = get_topic_history_store().ack_history(
            payload.topic_key, payload.request_id, consumed=payload.consumed,
            consumer_id=payload.consumer_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="话题历史请求不存在或已确认") from exc
    return {"ok": True, "cursor": cursor}


@router.get("/topic-history")
async def read_topic_history(
    topic_key: str, consumer_id: str = "default", limit: int = 200,
) -> dict[str, Any]:
    store = get_topic_history_store()
    messages = store.messages(topic_key, after=store.checkpoint(topic_key, consumer_id), limit=limit)
    return {"topic_key": topic_key, "consumer_id": consumer_id,
            "cursor": store.checkpoint(topic_key, consumer_id), "messages": messages,
            "count": len(messages)}


@router.get("/topic-history/resources")
async def list_topic_resources(topic_key: str) -> dict[str, Any]:
    resources = get_topic_history_store().list_resources(topic_key)
    return {"topic_key": topic_key, "resources": resources, "count": len(resources)}


@router.post("/topic-history/resources", status_code=201,
             dependencies=[Depends(_require_trusted_origin)])
async def index_topic_resource(payload: TopicResourcePayload) -> dict[str, Any]:
    """Index one channel-authorized resource (the ingress layer already verified it)."""
    try:
        get_topic_history_store().index_resource(
            payload.topic_key, payload.resource_id, payload.metadata,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "topic_key": payload.topic_key, "resource_id": payload.resource_id,
        "resource": get_topic_history_store().resource(payload.topic_key, payload.resource_id),
    }


@router.post("/topic-history/resources/{resource_id}/read",
             dependencies=[Depends(_require_trusted_origin)])
async def read_topic_resource(resource_id: str, payload: TopicResourceReadPayload) -> dict[str, Any]:
    """ReadTopicResource equivalent: bound to request/task, topic-authorized."""
    try:
        return get_topic_history_store().read_resource(
            payload.topic_key, resource_id,
            request_id=payload.request_id, task_id=payload.task_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="资源未授权或不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/topic-history/revision")
async def topic_history_revision(topic_key: str, consumer_id: str = "default") -> dict[str, Any]:
    """Group-background history revision used to detect stale topic context."""
    return get_topic_history_store().revision(topic_key, consumer_id=consumer_id)


def _without_channels(status: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in status.items() if k != "channels"}


__all__ = [
    "router", "set_channel_manager", "get_channel_manager", "set_bot_store", "get_bot_store",
    "set_registration_service", "get_registration_service",
    "set_group_result_ledger", "get_group_result_ledger", "set_topic_history_store",
    "get_topic_history_store",
]
