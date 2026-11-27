"""Pluggable personal WeChat (iLink-style) adapter contract.

The transport is injected so the lifecycle, routing and normalization can be
used and tested without a logged-in desktop session or third-party SDK.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from typing import Any, Protocol

from atlas.channels.contract import (
    Attachment, ChannelAdapter, ChannelAdapterError, MessageEvent, MessageType,
    SendResult, causality_fields,
)


class PersonalWeChatTransport(Protocol):
    async def begin_login(self) -> dict[str, Any]: ...
    async def poll_updates(self, cursor: str) -> dict[str, Any]: ...
    async def heartbeat(self) -> bool: ...
    async def send(self, chat_id: str, content: str, *, attachments: list[Attachment] | None = None,
                   reply_to: str = "") -> str: ...
    async def close(self) -> None: ...


class _UnavailableTransport:
    """Safe default until an iLink-compatible transport is installed."""
    async def begin_login(self) -> dict[str, Any]:
        raise ChannelAdapterError("个人微信传输客户端未配置")
    async def poll_updates(self, cursor: str) -> dict[str, Any]:
        await asyncio.sleep(2)
        return {"updates": [], "cursor": cursor}
    async def heartbeat(self) -> bool:
        return False
    async def send(self, chat_id: str, content: str, *, attachments=None, reply_to="") -> str:
        raise ChannelAdapterError("个人微信传输客户端未配置")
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

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.account = str(config.get("account") or "default")[:128]
        self.transport: PersonalWeChatTransport = config.get("_transport") or _UnavailableTransport()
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
                "error": self.last_error}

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
            message_id = await self.transport.send(chat_id, content, attachments=attachments, reply_to=reply_to)
            return SendResult(ok=True, message_id=str(message_id or ""))
        except Exception as exc:
            return SendResult(ok=False, error=str(exc)[:500], retryable=True)


__all__ = ["PersonalWeChatTransport", "WeChatPersonalAdapter"]
