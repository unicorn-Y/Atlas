"""QQBot (QQ 开放平台机器人) channel adapter — webhook/WS payload normalization + REST sends.

Inbound payloads are normalized from the official WS dispatch envelope
(``{"op": 0, "t": "GROUP_AT_MESSAGE_CREATE", "d": {...}}``) or a bare
``{"t": ..., "d": ...}`` webhook body:

- ``C2C_MESSAGE_CREATE``      → direct chat (``author.user_openid``)
- ``GROUP_AT_MESSAGE_CREATE`` → group chat, ``is_mention=True`` (the event only
  fires when the bot is @-mentioned), leading ``@Bot`` stripped from the text
- ``GUILD_MESSAGE_CREATE`` / ``GUILD_AT_MESSAGE_CREATE`` → guild channel
- ``DIRECT_MESSAGE_CREATE``   → guild DM

Duplicate ``d.id`` deliveries are dropped by a bounded TTL guard (the durable
cross-process index is the gateway ingress queue).

Outbound redacts, plans (``chunk_markdown``, ~2000 chars per message), then
POSTs ``/v2/users/{openid}/messages`` or ``/v2/groups/{group_openid}/messages``
(``/channels/{channel_id}/messages`` for guilds) with an incrementing
``msg_seq`` and ``msg_id`` replies.  A reply that needs more than
``max_reply_messages`` pieces (or an explicit attachment) takes the simplified
chunked-upload path (prepare → PUT parts → complete → media message); when the
upload path is unavailable the full text chunk list is still sent — replies are
never truncated.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any

import httpx

from atlas.channels.adapters.weixin_qq.common import (
    BoundedDedup,
    json_loads_object,
    parse_timestamp,
    strip_at_mention,
)
from atlas.channels.chunking import plan_long_reply
from atlas.channels.contract import (
    Attachment,
    ChannelAdapter,
    ChannelAdapterError,
    MessageEvent,
    MessageType,
    SendResult,
)
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://api.sgroup.qq.com"
SANDBOX_API_BASE = "https://sandbox.api.sgroup.qq.com"
DEFAULT_TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
DEFAULT_MAX_MESSAGE_LENGTH = 2_000
MAX_REPLY_MESSAGES = 6
MESSAGE_DEDUP_TTL_SECONDS = 600

MSG_TYPE_TEXT = 0
MSG_TYPE_MARKDOWN = 2
MSG_TYPE_MEDIA = 7
FILE_TYPE_FILE = 4

INBOUND_EVENTS = frozenset(
    {
        "C2C_MESSAGE_CREATE",
        "GROUP_AT_MESSAGE_CREATE",
        "GUILD_MESSAGE_CREATE",
        "GUILD_AT_MESSAGE_CREATE",
        "DIRECT_MESSAGE_CREATE",
    }
)

_ATTACHMENT_KINDS = (
    ("image/", MessageType.IMAGE),
    ("video/", MessageType.VIDEO),
    ("audio/", MessageType.AUDIO),
)


class QQBotAPIError(RuntimeError):
    """REST failure with the HTTP status and a retryability hint."""

    def __init__(self, status: int, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.status = int(status)
        self.retryable = bool(retryable)


def _attachment_kind(content_type: str) -> MessageType:
    lowered = str(content_type or "").lower()
    for prefix, kind in _ATTACHMENT_KINDS:
        if lowered.startswith(prefix):
            return kind
    return MessageType.FILE


class QQBotAdapter(ChannelAdapter):
    """QQ 开放平台 adapter (HTTP callback inbound, REST outbound)."""

    name = "qqbot"
    max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.app_id = str(config.get("app_id") or "")
        self.app_secret = str(config.get("app_secret") or "")
        self.bot_token = str(config.get("bot_token") or "")
        self.account = str(config.get("account") or "")
        sandbox = bool(config.get("sandbox", False))
        self.api_base = str(
            config.get("api_base") or (SANDBOX_API_BASE if sandbox else DEFAULT_API_BASE)
        ).rstrip("/")
        self.token_url = str(config.get("token_url") or DEFAULT_TOKEN_URL)
        self.bot_openid = str(config.get("bot_id") or config.get("bot_openid") or self.app_id)
        try:
            self.timeout = float(config.get("timeout") or 20.0)
        except (TypeError, ValueError):
            self.timeout = 20.0
        try:
            self.max_message_length = max(
                1, int(config.get("max_message_length") or DEFAULT_MAX_MESSAGE_LENGTH)
            )
        except (TypeError, ValueError):
            self.max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
        try:
            self.retry_delay = max(0.0, float(config.get("retry_delay", 0.2)))
        except (TypeError, ValueError):
            self.retry_delay = 0.2
        self._client_factory = config.get("client_factory")
        self.trust_env = bool(config.get("trust_env", False))
        self._client: Any = None
        self._running = False
        self._dedup = BoundedDedup(ttl_seconds=MESSAGE_DEDUP_TTL_SECONDS)
        self._token: dict[str, Any] = {
            "value": self.bot_token,
            "expires_at": float("inf") if self.bot_token else 0.0,
        }
        self._chat_types: dict[str, str] = {}
        self._msg_seq: dict[str, int] = {}

    # -- availability / lifecycle --------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        return True

    def account_id(self) -> str:
        return self.account

    async def start(self) -> None:
        if not self.bot_token and not (self.app_id and self.app_secret):
            raise ChannelAdapterError(
                "qqbot: bot_token or app_id/app_secret credentials are required"
            )
        if self._client is None:
            if self._client_factory is None:
                import httpx

                self._client = httpx.AsyncClient(timeout=self.timeout, trust_env=self.trust_env)
            else:
                value = self._client_factory(timeout=self.timeout)
                if hasattr(value, "__await__"):
                    value = await value
                self._client = value
        self._running = True
        logger.info("[qqbot] started (account=%s, api=%s)", self.account, self.api_base)

    async def stop(self) -> None:
        self._running = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    # -- inbound -------------------------------------------------------------

    async def handle_webhook(
        self, headers: dict[str, str], body: bytes | str
    ) -> tuple[int, dict[str, Any]]:
        """Normalize one webhook/WS dispatch payload and dispatch it (idempotent)."""
        payload = json_loads_object(body)
        if payload is None:
            return 400, {"error": "invalid payload"}
        op = payload.get("op")
        if op is not None:
            try:
                op_value = int(op)
            except (TypeError, ValueError):
                return 400, {"error": "invalid op"}
            if op_value != 0:
                # Hello/heartbeat/identify frames belong to a WS client, not an HTTP callback.
                return 200, {"ignored": f"op:{op_value}"}
        event_type = str(payload.get("t") or payload.get("event_type") or "")
        data = payload.get("d") if "d" in payload else payload
        if isinstance(data, str):
            data = json_loads_object(data)
        if not isinstance(data, dict) or event_type not in INBOUND_EVENTS:
            return 200, {"ignored": event_type or "unknown"}
        event = self.parse_inbound(event_type, data)
        if event is None:
            return 200, {"ignored": "empty"}
        if not self._dedup.claim(event.event_id):
            logger.debug("[qqbot] duplicate message id %s ignored", event.event_id)
            return 200, {"duplicate": True}
        try:
            await self._dispatch(event)
        except Exception:  # keep the platform ack clean even if a subscriber bugs out
            logger.exception("[qqbot] dispatcher failed for %s", event.event_id)
            return 500, {"error": "dispatch failed"}
        return 200, {"ok": True, "event_id": event.event_id}

    def parse_inbound(self, event_type: str, data: dict[str, Any]) -> MessageEvent | None:
        """One QQ dispatch payload → :class:`MessageEvent` (``None`` for empty events)."""
        message_id = str(data.get("id") or data.get("msg_id") or "")
        if not message_id:
            return None
        author = data.get("author") if isinstance(data.get("author"), dict) else {}
        content = str(data.get("content") or "").strip()
        mentions = self._parse_mentions(data)
        is_mention = bool(data.get("at_me")) or event_type.endswith("_AT_MESSAGE_CREATE")
        thread_id = ""
        if event_type == "GROUP_AT_MESSAGE_CREATE":
            chat_id, chat_type = str(data.get("group_openid") or ""), "group"
            sender_id = str(author.get("member_openid") or author.get("id") or "")
            sender_name = str(author.get("username") or sender_id)
            content = strip_at_mention(content)
            is_group, is_mention = True, True
        elif event_type == "C2C_MESSAGE_CREATE":
            chat_id, chat_type = str(author.get("user_openid") or ""), "c2c"
            sender_id = chat_id
            sender_name = str(author.get("username") or sender_id)
            is_group = False
        elif event_type in {"GUILD_MESSAGE_CREATE", "GUILD_AT_MESSAGE_CREATE"}:
            chat_id, chat_type = str(data.get("channel_id") or ""), "guild"
            thread_id = str(data.get("guild_id") or "")
            sender_id = str(author.get("id") or "")
            member = data.get("member") if isinstance(data.get("member"), dict) else {}
            sender_name = str(member.get("nick") or author.get("username") or sender_id)
            is_group = True
            is_mention = is_mention or self._mentions_bot(data)
        elif event_type == "DIRECT_MESSAGE_CREATE":
            chat_id, chat_type = str(data.get("guild_id") or ""), "c2c"
            sender_id = str(author.get("id") or "")
            sender_name = str(author.get("username") or sender_id)
            is_group = False
        else:
            return None
        if not chat_id:
            return None
        attachments = self._parse_attachments(data.get("attachments"))
        if not content and not attachments:
            return None
        self._chat_types[chat_id] = chat_type
        if event_type == "GROUP_AT_MESSAGE_CREATE":
            mentions = list(dict.fromkeys(["at_bot", *mentions]))
        return MessageEvent(
            channel=self.name,
            account=self.account,
            event_id=message_id,
            chat_id=chat_id,
            sender_id=sender_id,
            kind=attachments[0].kind if attachments else MessageType.TEXT,
            text=content,
            thread_id=thread_id,
            sender_name=sender_name,
            sender_is_bot=bool(author.get("bot", False)),
            is_group=is_group,
            is_mention=is_mention,
            mentions=mentions,
            ts=parse_timestamp(data.get("timestamp")),
            raw={"event_type": event_type, "data": dict(data)},
        )

    @staticmethod
    def _parse_mentions(data: dict[str, Any]) -> list[str]:
        names: list[str] = []
        for raw in data.get("mentions") or []:
            if not isinstance(raw, dict):
                continue
            name = (
                raw.get("username")
                or raw.get("name")
                or raw.get("member_openid")
                or raw.get("id")
                or ""
            )
            if str(name):
                names.append(str(name))
        return list(dict.fromkeys(names))

    def _mentions_bot(self, data: dict[str, Any]) -> bool:
        bot_id = str(self.bot_openid or "")
        for raw in data.get("mentions") or []:
            if not isinstance(raw, dict):
                continue
            if bot_id and str(raw.get("id") or raw.get("user_openid") or "") == bot_id:
                return True
        return False

    @staticmethod
    def _parse_attachments(raw: Any) -> list[Attachment]:
        attachments: list[Attachment] = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            content_type = str(item.get("content_type") or "")
            attachments.append(
                Attachment(
                    kind=_attachment_kind(content_type),
                    url=str(item.get("url") or ""),
                    filename=str(item.get("filename") or ""),
                    mime_type=content_type,
                    size=int(item["size"]) if isinstance(item.get("size"), int) else None,
                )
            )
        return attachments

    # -- outbound ------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Redact → plan → (file/chunk upload | text chunks); never truncates."""
        if self._client is None:
            return SendResult(ok=False, error="qqbot: not connected")
        body = redact_for_egress(str(content or ""))
        notes = await self._deliver_attachments(str(chat_id), attachments)
        if notes:
            body = f"{body}\n\n{notes}" if body else notes
        if not body:
            return SendResult(ok=True)
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        if plan.as_file:
            uploaded = await self.chunked_upload_bytes(
                str(chat_id), body.encode("utf-8"), "reply.md"
            )
            if uploaded is not None:
                result = await self._send_media(
                    str(chat_id), uploaded, "长回复已作为文件发送。", str(reply_to or "")
                )
                if result.ok:
                    return result
                logger.warning("[qqbot] media send failed, falling back to text chunks: %s",
                               result.error)
        message_id = ""
        reply_target = str(reply_to or "")
        for chunk in plan.messages:
            result = await self._send_text_chunk(str(chat_id), chunk, reply_target)
            if not result.ok:
                return result
            message_id = result.message_id or message_id
            reply_target = ""
        return SendResult(ok=True, message_id=message_id)

    async def _deliver_attachments(
        self, chat_id: str, attachments: list[Attachment] | None
    ) -> str:
        """Upload local attachments; return a text note for anything that degraded."""
        notes: list[str] = []
        for attachment in attachments or []:
            label = attachment.filename or "attachment"
            if attachment.local_path:
                path = Path(attachment.local_path)
                try:
                    data = path.read_bytes()
                except OSError as exc:
                    logger.warning("[qqbot] attachment %s unreadable: %s", path, exc)
                else:
                    uploaded = await self.chunked_upload_bytes(chat_id, data, label)
                    if uploaded is not None:
                        result = await self._send_media(chat_id, uploaded, label, "")
                        if result.ok:
                            continue
                        logger.warning("[qqbot] attachment send failed: %s", result.error)
                notes.append(f"[附件: {label}（上传失败，已降级为文本说明）]")
            else:
                target = attachment.url or attachment.filename or "attachment"
                notes.append(f"[附件: {label}] {target}".strip())
        return "\n".join(notes)

    async def _send_text_chunk(
        self, chat_id: str, content: str, reply_to: str = ""
    ) -> SendResult:
        chat_type, target = self._resolve_target(chat_id)
        path = self._messages_path(chat_type, target)
        body: dict[str, Any] = {
            "content": content,
            "msg_seq": self._next_msg_seq(f"{chat_type}:{target}"),
            "msg_type": MSG_TYPE_TEXT,
        }
        if reply_to:
            body["msg_id"] = reply_to
        try:
            data = await self._api_request("POST", path, body)
        except QQBotAPIError as exc:
            return SendResult(ok=False, error=f"qqbot: {exc}", retryable=exc.retryable)
        except Exception as exc:
            logger.exception("[qqbot] text send failed")
            return SendResult(ok=False, error=f"qqbot: {exc}", retryable=True)
        return SendResult(ok=True, message_id=str(data.get("id") or ""))

    async def _send_media(
        self, chat_id: str, file_info: Any, caption: str, reply_to: str
    ) -> SendResult:
        chat_type, target = self._resolve_target(chat_id)
        body: dict[str, Any] = {
            "content": caption,
            "msg_type": MSG_TYPE_MEDIA,
            "file_info": file_info,
            "msg_seq": self._next_msg_seq(f"{chat_type}:{target}"),
        }
        if reply_to:
            body["msg_id"] = reply_to
        try:
            data = await self._api_request("POST", self._messages_path(chat_type, target), body)
        except QQBotAPIError as exc:
            return SendResult(ok=False, error=f"qqbot: {exc}", retryable=exc.retryable)
        except Exception as exc:
            logger.exception("[qqbot] media send failed")
            return SendResult(ok=False, error=f"qqbot: {exc}", retryable=True)
        return SendResult(ok=True, message_id=str(data.get("id") or ""))

    async def chunked_upload(self, chat_id: str, file_path: str | Path) -> dict[str, Any] | None:
        """Upload a local file (prepare → PUT parts → complete); ``None`` on failure."""
        path = Path(file_path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            logger.warning("[qqbot] cannot read upload source %s: %s", path, exc)
            return None
        return await self.chunked_upload_bytes(chat_id, data, path.name)

    async def chunked_upload_bytes(
        self, chat_id: str, data: bytes, filename: str
    ) -> dict[str, Any] | None:
        """Simplified chunked upload (guild channels have no upload API → ``None``)."""
        if self._client is None or not data:
            return None
        chat_type, target = self._resolve_target(chat_id)
        if chat_type == "guild":
            return None
        try:
            prepared = await self._api_request(
                "POST",
                self._api_path(chat_type, target, "upload_prepare"),
                {
                    "file_type": FILE_TYPE_FILE,
                    "file_name": filename,
                    "file_size": len(data),
                },
            )
            upload_id = str(prepared.get("upload_id") or "")
            parts = prepared.get("parts") if isinstance(prepared.get("parts"), list) else []
            block_size = int(prepared.get("block_size") or 0)
            if not upload_id or not parts:
                logger.warning("[qqbot] upload_prepare returned no upload_id/parts")
                return None
            if block_size <= 0:
                block_size = max(1, len(data) // max(1, len(parts)) + 1)
            for index, part in enumerate(parts):
                url = str((part or {}).get("url") or (part or {}).get("presigned_url") or "")
                if not url:
                    return None
                chunk = data[index * block_size:(index + 1) * block_size]
                response = await self._client.put(
                    url, content=chunk, headers={"content-type": "application/octet-stream"}
                )
                if getattr(response, "status_code", 0) >= 400:
                    logger.warning("[qqbot] upload part %d failed: HTTP %s",
                                   index, getattr(response, "status_code", "?"))
                    return None
            completed = await self._api_request(
                "POST",
                self._api_path(chat_type, target, "files"),
                {"upload_id": upload_id, "file_type": FILE_TYPE_FILE, "file_name": filename},
            )
            info = completed.get("file_info")
            return info if isinstance(info, dict) else completed
        except QQBotAPIError as exc:
            logger.warning("[qqbot] chunked upload failed: %s", exc)
            return None
        except Exception:
            logger.exception("[qqbot] chunked upload failed")
            return None

    # -- REST plumbing -------------------------------------------------------

    async def _api_request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        token = await self._ensure_token()
        headers = {"authorization": f"QQBot {token}", "content-type": "application/json"}
        url = f"{self.api_base}{path}"
        last_error = ""
        for attempt in (0, 1):
            try:
                response = await self._client.request(method, url, json=body, headers=headers)
            except httpx.RequestError as exc:
                logger.warning("[qqbot] REST request %s %s failed: %s", method, path, exc)
                last_error = str(exc)
                if attempt == 0:
                    await self._sleep(self.retry_delay)
                    continue
                raise QQBotAPIError(0, last_error, retryable=True) from exc
            status = int(response.status_code)
            if status in (408, 425, 429) or status >= 500:
                retry_after = self._retry_after(response)
                if attempt == 0:
                    await self._sleep(retry_after)
                    continue
                raise QQBotAPIError(status, f"HTTP {status}", retryable=True)
            if status >= 400:
                raise QQBotAPIError(status, f"HTTP {status}: {self._body_text(response)}")
            try:
                data = response.json()
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}
        raise QQBotAPIError(0, last_error or "request failed", retryable=True)

    async def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        import asyncio

        await asyncio.sleep(seconds)

    @staticmethod
    def _retry_after(response: Any) -> float:
        try:
            value = float(response.headers.get("retry-after", "0") or 0)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(value, 30.0))

    @staticmethod
    def _body_text(response: Any) -> str:
        return str(getattr(response, "text", ""))[:200]

    async def _ensure_token(self) -> str:
        cached = self._token
        value = str(cached.get("value") or "")
        if value and float(cached.get("expires_at", 0)) > time.time() + 60:
            return value
        if self.bot_token:
            return self.bot_token
        response = await self._client.post(
            self.token_url,
            json={"appId": self.app_id, "clientSecret": self.app_secret},
        )
        try:
            data = response.json()
        except ValueError:
            data = {}
        token = str(data.get("access_token") or data.get("accessToken") or "")
        if not token:
            raise QQBotAPIError(
                int(response.status_code), f"token request failed: {data}", retryable=True
            )
        expires_in = float(data.get("expires_in") or 7200)
        self._token = {"value": token, "expires_at": time.time() + max(60.0, expires_in)}
        return token

    # -- chat helpers --------------------------------------------------------

    def _resolve_target(self, chat_id: str) -> tuple[str, str]:
        text = str(chat_id or "")
        for prefix, chat_type in (
            ("c2c:", "c2c"),
            ("group:", "group"),
            ("guild:", "guild"),
            ("channel:", "guild"),
        ):
            if text.startswith(prefix):
                return chat_type, text[len(prefix):]
        return self._chat_types.get(text, "c2c"), text

    @staticmethod
    def _api_path(chat_type: str, target_id: str, endpoint: str) -> str:
        base = "/v2/users" if chat_type == "c2c" else "/v2/groups"
        return f"{base}/{target_id}/{endpoint}"

    @classmethod
    def _messages_path(cls, chat_type: str, target_id: str) -> str:
        if chat_type == "guild":
            return f"/channels/{target_id}/messages"
        return cls._api_path(chat_type, target_id, "messages")

    def _next_msg_seq(self, key: str) -> int:
        current = int(self._msg_seq.get(key, 0)) + 1
        if current > 65_535:
            current = 1
        self._msg_seq[key] = current
        return current

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        chat_type, _ = self._resolve_target(chat_id)
        return {"name": str(chat_id), "type": "group" if chat_type != "c2c" else "dm"}


__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "INBOUND_EVENTS",
    "MAX_REPLY_MESSAGES",
    "QQBotAPIError",
    "QQBotAdapter",
    "SANDBOX_API_BASE",
]
