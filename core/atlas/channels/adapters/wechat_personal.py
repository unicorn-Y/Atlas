"""Pluggable personal WeChat (iLink-style) adapter contract.

The transport is injected so the lifecycle, routing and normalization can be
used and tested without a logged-in desktop session or third-party SDK.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, Protocol

from atlas.channels.chunking import plan_long_reply
from atlas.channels.contract import (
    Attachment,
    ChannelAdapter,
    ChannelAdapterError,
    MessageEvent,
    MessageType,
    SendResult,
    causality_fields,
)
from atlas.channels.credentials import channel_credentials

#: Process-wide iLink transport factory: ``factory(config) -> transport``.
#: A deployment injects this at startup (server lifespan/tests) instead of
#: teaching this module about a concrete iLink SDK.
_ILINK_TRANSPORT_FACTORY: Callable[[dict[str, Any]], Any] | None = None
ILINK_TRANSPORT_ENV = "ATLAS_WECHAT_ILINK_TRANSPORT"


def set_ilink_transport_factory(factory: Callable[[dict[str, Any]], Any] | None) -> None:
    """Install the process-wide iLink transport factory (``None`` clears it)."""
    global _ILINK_TRANSPORT_FACTORY
    _ILINK_TRANSPORT_FACTORY = factory


def get_ilink_transport_factory() -> Callable[[dict[str, Any]], Any] | None:
    return _ILINK_TRANSPORT_FACTORY


def _load_callable(spec: str) -> Callable[[dict[str, Any]], Any]:
    module_name, _, attribute = str(spec).partition(":")
    if not module_name or not attribute:
        raise ValueError("transport 必须写成 module:attr")
    target: Any = importlib.import_module(module_name)
    for part in attribute.split("."):
        target = getattr(target, part)
    if not callable(target):
        raise TypeError("transport 工厂不可调用")
    return target


def resolve_ilink_transport(config: dict[str, Any]) -> tuple[Any | None, str, str]:
    """Pick the injected iLink transport: ``(transport, source, error)``.

    Order: explicit ``_transport`` object → ``ilink_transport`` (callable or
    ``module:attr``) → process factory → ``ATLAS_WECHAT_ILINK_TRANSPORT`` env.
    Nothing is loaded implicitly: absent all of these the adapter stays on the
    labeled stub instead of silently pretending to be connected.
    """
    explicit = config.get("_transport")
    if explicit is not None:
        return explicit, "config", ""
    candidate = config.get("ilink_transport")
    source = "config:ilink_transport"
    if candidate is None:
        candidate = _ILINK_TRANSPORT_FACTORY
        source = "injected"
    if candidate is None:
        candidate = str(os.environ.get(ILINK_TRANSPORT_ENV) or "").strip() or None
        source = "env"
        if candidate is not None and not callable(candidate):
            try:
                candidate = _load_callable(candidate)
            except (ImportError, AttributeError, TypeError, ValueError) as exc:
                return None, source, f"{type(exc).__name__}: {str(exc)[:300]}"
    if candidate is None:
        return None, "unavailable", ""
    if not callable(candidate):
        return None, source, "transport 工厂不可调用"
    try:
        transport = candidate(dict(config))
    except Exception as exc:  # noqa: BLE001 — a broken plugin is a labeled state
        return None, source, f"{type(exc).__name__}: {str(exc)[:300]}"
    if transport is None:
        return None, source, "transport 工厂返回空"
    return transport, source, ""


class PersonalWeChatTransport(Protocol):
    async def begin_login(self) -> dict[str, Any]: ...
    async def poll_updates(self, cursor: str) -> dict[str, Any]: ...
    async def heartbeat(self) -> bool: ...
    async def send(self, chat_id: str, content: str, *, attachments: list[Attachment] | None = None,
                   reply_to: str = "") -> str: ...
    async def close(self) -> None: ...


class _UnavailableTransport:
    """Safe default until an iLink-compatible transport is installed."""
    def __init__(self, reason: str = "") -> None:
        self.reason = reason or "个人微信传输客户端未配置"

    async def begin_login(self) -> dict[str, Any]:
        raise ChannelAdapterError(self.reason)
    async def poll_updates(self, cursor: str) -> dict[str, Any]:
        await asyncio.sleep(2)
        return {"updates": [], "cursor": cursor}
    async def heartbeat(self) -> bool:
        return False
    async def send(self, chat_id: str, content: str, *, attachments=None, reply_to="") -> str:
        raise ChannelAdapterError(self.reason)
    async def close(self) -> None:
        return None


def _allow_match(value: str, allowed: set[str]) -> bool:
    value = value.strip().lower()
    return bool(value and ("*" in allowed or value in allowed))


def _normalize_message(raw: dict[str, Any], account: str) -> MessageEvent:
    event_id = str(raw.get("event_id") or raw.get("message_id") or "").strip()
    chat_id = str(raw.get("chat_id") or "").strip()
    sender_id = str(raw.get("sender_id") or "").strip()
    if not event_id or not chat_id or not sender_id:
        raise ValueError("微信消息缺少 event_id、chat_id 或 sender_id")
    attachments: list[Attachment] = []
    for item in raw.get("attachments") or []:
        if not isinstance(item, dict):
            continue
        kind = MessageType.IMAGE if str(item.get("kind", "")).lower() == "image" else MessageType.FILE
        # Media content is handed off as opaque provider metadata. Never write
        # arbitrary transport paths to disk in the adapter.
        attachments.append(Attachment(kind=kind, url=str(item.get("url") or "")[:2048],
            filename=str(item.get("filename") or "attachment")[:255],
            mime_type=str(item.get("mime_type") or "application/octet-stream")[:160],
            size=max(0, int(item["size"])) if str(item.get("size", "")).isdigit() else None,
            meta={"provider_media_id": str(item.get("media_id") or "")[:256]}))
    is_group = bool(raw.get("is_group"))
    mentions = [str(m)[:128] for m in raw.get("mentions", []) if m]
    kind = attachments[0].kind if attachments else MessageType.TEXT
    marker = dict(raw)
    return MessageEvent(channel="wechat_personal", account=account, event_id=event_id,
        chat_id=chat_id, sender_id=sender_id, kind=kind, text=str(raw.get("text") or "")[:100_000],
        sender_name=str(raw.get("sender_name") or "")[:256], is_group=is_group,
        is_mention=bool(mentions or raw.get("is_mention")), mentions=mentions,
        reply_to_event_id=str(raw.get("reply_to_event_id") or "")[:256], attachments=attachments,
        ts=float(raw.get("timestamp") or time.time()), raw=marker,
        **causality_fields(marker, "wechat_personal", event_id))


class WeChatPersonalAdapter(ChannelAdapter):
    """QR login, reconnect and message router over an injected transport."""
    name = "wechat_personal"
    MAX_SEEN = 4096
    max_message_length = 2_000
    max_reply_messages = 6

    @classmethod
    def capabilities(cls) -> dict[str, Any]:
        return {
            "inbound": True, "outbound": True, "attachments": True,
            "groups": True, "mentions": True,
            "reply_granularity": ["assistantChanges", "assistantToolcallsChanges", "summaryChanges"],
            "threads": False, "streaming_cards": False,
            "registration": "weixin_qr",
            "transport": "ilink", "transport_injectable": True,
            "chunking": "markdown_plan",
            "max_message_length": 2_000,
        }

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.account = str(config.get("account") or "default")[:128]
        self._credentials = config.get("credentials") or channel_credentials
        self.bot_token = str(config.get("bot_token") or self._stored_token() or "")
        transport_config = dict(config)
        if self.bot_token and not transport_config.get("bot_token"):
            # A QR login stores the iLink bot_token; hand it to the injected
            # transport factory so it can authenticate without another scan.
            transport_config["bot_token"] = self.bot_token
        resolved, self.transport_source, self.transport_error = resolve_ilink_transport(transport_config)
        self.transport: PersonalWeChatTransport = resolved or _UnavailableTransport(self.transport_error)
        self.allowed_contacts = {str(v).strip().lower() for v in config.get("allowed_contacts", []) if str(v).strip()}
        self.allowed_groups = {str(v).strip().lower() for v in config.get("allowed_groups", []) if str(v).strip()}
        self.group_requires_mention = bool(config.get("group_requires_mention", True))
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._cursor = ""
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._state = "not_started"
        self._qr = ""
        self._login_expires_at = 0.0
        self.last_error = ""

    def _stored_token(self) -> str:
        try:
            value = self._credentials.get("wechat_personal", "bot_token")
            if not value:
                value = self._credentials.get("weixin", "bot_token")
            return str(value or "")
        except Exception:  # noqa: BLE001 — a missing keyring is not a startup failure
            return ""

    def transport_configured(self) -> bool:
        return not isinstance(self.transport, _UnavailableTransport)

    def health(self) -> dict[str, Any]:
        """Adapter health for the provider catalog (no transport secrets)."""
        return {
            "state": self._state,
            "transport": self.transport_source,
            "transport_configured": self.transport_configured(),
            "transport_error": self.transport_error,
            "bot_token_configured": bool(self.bot_token),
            "last_error": self.last_error,
            "cursor": self._cursor,
            "seen": len(self._seen),
        }

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._state = "pending"
        try:
            login = await self.transport.begin_login()
            self._qr = str(login.get("qr") or "")[:8192]
            self._state = str(login.get("state") or ("pending" if self._qr else "disconnected"))
            self._login_expires_at = float(login.get("expires_at") or 0)
            self._task = asyncio.create_task(self._run(), name=f"wechat-personal:{self.account}")
        except Exception as exc:
            self.last_error = str(exc)[:500]
            self._state = "error"
            raise

    async def _run(self) -> None:
        delay = 1.0
        while not self._stopping:
            try:
                if self._login_expires_at and time.time() >= self._login_expires_at and self._state != "connected":
                    self._state, self._qr = "expired", ""
                    await asyncio.sleep(1)
                    continue
                if not await self.transport.heartbeat():
                    self._state = "reconnecting" if self._state == "connected" else self._state
                    await asyncio.sleep(delay)
                    delay = min(30.0, delay * 2)
                    continue
                delay = 1.0
                self._state = "connected"
                batch = await self.transport.poll_updates(self._cursor)
                login_state = str(batch.get("login_state") or "").lower()
                if login_state in {"pending", "scanned", "connected", "expired", "error"}:
                    self._state = login_state
                    if login_state in {"connected", "expired", "error"}:
                        self._qr = ""
                if batch.get("qr") and self._state in {"pending", "scanned"}:
                    self._qr = str(batch["qr"])[:8192]
                if batch.get("expires_at") is not None:
                    try:
                        self._login_expires_at = float(batch["expires_at"])
                    except (TypeError, ValueError):
                        pass
                for raw in batch.get("updates", []):
                    await self.handle_update(raw)
                if batch.get("cursor") is not None:
                    self._cursor = str(batch["cursor"])
                # Always yield: a transport that resolves immediately (fake or
                # in-process iLink) must not starve cancellation/shutdown.
                await asyncio.sleep(0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = str(exc)[:500]
                self._state = "reconnecting"
                await asyncio.sleep(delay)
                delay = min(30.0, delay * 2)

    async def handle_update(self, raw: dict[str, Any]) -> bool:
        event = _normalize_message(raw, self.account)
        key = hashlib.sha256(f"{event.account}\0{event.chat_id}\0{event.event_id}".encode()).hexdigest()
        if key in self._seen:
            return False
        allowed = self.allowed_groups if event.is_group else self.allowed_contacts
        if not _allow_match(event.chat_id if event.is_group else event.sender_id, allowed):
            return False
        if event.is_group and self.group_requires_mention and not event.is_mention:
            return False
        # Claim only after successful dispatch, allowing retry after transient failure.
        await self._dispatch(event)
        self._seen[key] = None
        while len(self._seen) > self.MAX_SEEN:
            self._seen.popitem(last=False)
        return True

    def login_status(self) -> dict[str, Any]:
        qr = self._qr if self._state in {"pending", "scanned"} else ""
        return {"state": self._state, "qr": qr, "expires_at": self._login_expires_at or None,
                "error": self.last_error or self.transport_error,
                "transport": self.transport_source,
                "transport_configured": self.transport_configured(),
                "external_blocked": not self.transport_configured()}

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.transport.close()
        self._state = "stopped"
        self._qr = ""

    async def send(self, chat_id: str, content: str, *, reply_to: str = "",
                   attachments: list[Attachment] | None = None,
                   metadata: dict[str, Any] | None = None) -> SendResult:
        try:
            if attachments:
                message_id = await self.transport.send(
                    chat_id, content, attachments=attachments, reply_to=reply_to)
                return SendResult(ok=True, message_id=str(message_id or ""))
            plan = plan_long_reply(
                str(content or ""), self.max_message_length, self.max_reply_messages)
            first_id = ""
            for index, piece in enumerate(plan.messages or [""]):
                message_id = await self.transport.send(
                    chat_id, piece, attachments=None,
                    reply_to=reply_to if index == 0 else "")
                if index == 0:
                    first_id = str(message_id or "")
            return SendResult(ok=True, message_id=first_id)
        except Exception as exc:
            return SendResult(ok=False, error=str(exc)[:500], retryable=True)


__all__ = [
    "ILINK_TRANSPORT_ENV",
    "PersonalWeChatTransport",
    "WeChatPersonalAdapter",
    "get_ilink_transport_factory",
    "resolve_ilink_transport",
    "set_ilink_transport_factory",
]
