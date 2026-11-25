"""Discord channel adapter — webhook interactions plus REST message delivery.

Inbound has two entry points, mirroring the frozen gateway split:

* :meth:`DiscordAdapter.handle_webhook` — Discord's HTTP interactions endpoint
  (``/api/channels/discord/inbound`` in the Atlas server).  It verifies the
  Ed25519 ``X-Signature-Ed25519`` headers against the application public key
  with a freshness window, answers ``type: 1`` PING with ``{"type": 1}``,
  acknowledges application commands / message components with a deferred
  response (``type: 5``) and dispatches a normalized :class:`MessageEvent`.
  Repeated deliveries of the same interaction id are acknowledged again but
  dispatched once (the short in-process guard; the ingress queue owns durable
  dedupe).
* :meth:`DiscordAdapter.handle_message_create` — normalization of a
  ``MESSAGE_CREATE`` payload (gateway forwarder or a broker that speaks the
  plain Discord event shape).  Guild/thread routing, ``message_reference``
  replies, DM versus group classification and mention extraction live here.

Outbound uses the Discord REST API over httpx (``Bot`` authorization):
``redact_for_egress`` runs before :func:`plan_long_reply`, an over-cap reply is
uploaded whole as ``atlas-reply.md`` when the upload path works, and otherwise
every complete piece is posted (never truncated).  ``message_reference`` makes
the first piece a reply.  Attachments are uploaded as multipart ``files[0]``.

Inbound attachment download is restricted to Discord's CDN hosts over HTTPS
and capped (default 100 MiB) so a hostile payload cannot name local files or
exhaust memory.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from atlas.channels.adapters.discord_matrix.signatures import (
    DISCORD_SIGNATURE_HEADER,
    DISCORD_TIMESTAMP_HEADER,
    InteractionDedup,
    verify_interaction_signature,
)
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
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

DEFAULT_API_BASE = "https://discord.com/api/v10"
MAX_MESSAGE_LENGTH = 2_000
MAX_REPLY_MESSAGES = 6
DEFAULT_ATTACHMENT_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_ATTACHMENT_TIMEOUT_SECONDS = 30.0
MAX_OUTBOUND_FILES = 10
#: Discord's signed CDN hosts — no other origin may be fetched for an inbound file.
ALLOWED_CDN_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})

INTERACTION_PING = 1
INTERACTION_APPLICATION_COMMAND = 2
INTERACTION_MESSAGE_COMPONENT = 3
INTERACTION_RESPONSE_PONG = 1
INTERACTION_RESPONSE_MESSAGE = 4
INTERACTION_RESPONSE_DEFERRED = 5

#: Channel types that are threads (public/private/announcement thread).
_THREAD_CHANNEL_TYPES = frozenset({10, 11, 12})
_RETRYABLE_STATUS = frozenset({408, 425, 429})
_MODALITY_BY_CONTENT = (
    ("image/", MessageType.IMAGE),
    ("audio/", MessageType.AUDIO),
    ("video/", MessageType.VIDEO),
)


def _as_id_set(value: Any) -> set[str]:
    """Normalize an allowlist config value (list / tuple / comma string) to ids."""
    if value is None or value == "":
        return set()
    if isinstance(value, str):
        raw = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raw = [value]
    return {str(item).strip() for item in raw if str(item).strip()}


def _header_value(headers: Mapping[str, Any], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def _parse_event_timestamp(value: Any) -> float:
    """Discord MESSAGE_CREATE ``timestamp`` is ISO-8601; tolerate epoch numbers."""
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return 0.0
    if text.isdigit():
        stamp = float(text)
        return stamp / 1000.0 if stamp > 10_000_000_000 else stamp
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _attachment_kind(content_type: str, filename: str) -> MessageType:
    lowered = str(content_type or "").lower()
    for prefix, kind in _MODALITY_BY_CONTENT:
        if lowered.startswith(prefix):
            return kind
    guessed = mimetypes.guess_type(str(filename or ""))[0] or ""
    for prefix, kind in _MODALITY_BY_CONTENT:
        if guessed.startswith(prefix):
            return kind
    return MessageType.FILE


def _flatten_options(options: Any) -> list[str]:
    """Discord command options → positional scalar values (nested subcommands too)."""
    values: list[str] = []
    if not isinstance(options, list):
        return values
    for option in options:
        if not isinstance(option, Mapping):
            continue
        nested = option.get("options")
        if isinstance(nested, list):
            values.extend(_flatten_options(nested))
            continue
        value = option.get("value")
        if isinstance(value, (str, int, float, bool)):
            values.append(str(value))
    return values


class DiscordAdapter(ChannelAdapter):
    """Discord interactions + REST adapter.  No gateway websocket; webhook only."""

    name = "discord"
    max_message_length = MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.account = str(config.get("account") or "")
        self.bot_token = str(
            config.get("bot_token") or channel_credentials.get("discord", "bot_token") or ""
        )
        self.public_key = str(
            config.get("public_key")
            or channel_credentials.get("discord", "public_key")
            or ""
        ).strip()
        self.application_id = str(config.get("application_id") or "")
        self.bot_user_id = str(config.get("bot_user_id") or "")
        self.api_base = str(config.get("api_base") or DEFAULT_API_BASE).rstrip("/")
        self.allowed_guilds = _as_id_set(config.get("allowed_guilds"))
        self.allowed_channels = _as_id_set(config.get("allowed_channels"))
        self.max_message_length = int(config.get("max_message_length") or MAX_MESSAGE_LENGTH)
        self.max_reply_messages = int(
            config.get("max_reply_messages") or MAX_REPLY_MESSAGES
        )
        self.max_attachment_bytes = int(
            config.get("max_attachment_bytes") or DEFAULT_ATTACHMENT_MAX_BYTES
        )
        self.attachment_timeout = float(
            config.get("attachment_timeout") or DEFAULT_ATTACHMENT_TIMEOUT_SECONDS
        )
        self._client_factory = config.get("client_factory") or httpx.AsyncClient
        self._client: httpx.AsyncClient | None = None
        self._dedup = InteractionDedup()
        self._running = False
        self._stats: dict[str, int] = {
            "received": 0,
            "dispatched": 0,
            "dropped": 0,
            "dropped_unauthorized": 0,
            "dropped_duplicate": 0,
            "unsupported": 0,
        }

    # -- lifecycle -------------------------------------------------------------

    def account_id(self) -> str:
        return self.account

    @classmethod
    def is_available(cls) -> bool:
        try:
            import cryptography  # noqa: F401
            import httpx as _httpx  # noqa: F401
        except ImportError:
            return False
        return True

    async def start(self) -> None:
        if self._running and self._client is not None:
            return
        if not self.bot_token:
            raise ChannelAdapterError("discord: bot_token is required")
        if not self.public_key:
            raise ChannelAdapterError(
                "discord: public_key is required for interaction verification"
            )
        self._client = self._make_client()
        self._running = True
        logger.info("[discord] started (account=%s)", self.account_id())

    def _make_client(self) -> httpx.AsyncClient:
        from atlas.engine.agent.proxy_bypass import loopback_request_kwargs

        kwargs = loopback_request_kwargs(self.api_base)
        if self._client_factory is httpx.AsyncClient:
            return httpx.AsyncClient(timeout=30.0, **kwargs)
        return self._client_factory(timeout=30.0, **kwargs)

    async def stop(self) -> None:
        self._running = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def _bump(self, key: str) -> None:
        self._stats[key] = self._stats.get(key, 0) + 1

    # -- inbound: HTTP interactions -------------------------------------------

    async def handle_webhook(
        self,
        headers: Mapping[str, Any],
        body: bytes | str,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Verify and handle one Discord interaction delivery.

        Raises :class:`ChannelAdapterError` for an unverifiable/expired
        signature or a malformed payload so the HTTP route can fail closed.
        """
        raw = body if isinstance(body, bytes) else str(body or "").encode("utf-8")
        values = {str(key).lower(): str(value) for key, value in headers.items()}
        if not self.public_key:
            raise ChannelAdapterError(
                "discord: public_key is not configured; refusing interactions"
            )
        if not verify_interaction_signature(
            self.public_key,
            values.get(DISCORD_SIGNATURE_HEADER, ""),
            values.get(DISCORD_TIMESTAMP_HEADER, ""),
            raw,
            now=now,
        ):
            raise ChannelAdapterError("discord: interaction signature invalid or expired")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ChannelAdapterError("discord: interaction payload is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ChannelAdapterError("discord: interaction payload must be an object")

        try:
            interaction_type = int(payload.get("type") or 0)
        except (TypeError, ValueError):
            interaction_type = 0
        self._bump("received")
        if interaction_type == INTERACTION_PING:
            return {"type": INTERACTION_RESPONSE_PONG}
        if interaction_type not in (
            INTERACTION_APPLICATION_COMMAND,
            INTERACTION_MESSAGE_COMPONENT,
        ):
            self._bump("unsupported")
            return {"type": INTERACTION_RESPONSE_DEFERRED}

        interaction_id = str(payload.get("id") or "")
        if interaction_id and not self._dedup.claim(interaction_id):
            self._bump("dropped_duplicate")
            return {"type": INTERACTION_RESPONSE_DEFERRED}

        event = self._interaction_event(payload, interaction_type)
        if event is None:
            self._bump("dropped")
            return {"type": INTERACTION_RESPONSE_DEFERRED}
        if not self._is_authorized(
            guild_id=str(payload.get("guild_id") or ""),
            channel_id=event.chat_id,
        ):
            self._bump("dropped_unauthorized")
            return {"type": INTERACTION_RESPONSE_DEFERRED}
        await self._safe_dispatch(event)
        return {"type": INTERACTION_RESPONSE_DEFERRED}

    def _interaction_event(
        self, payload: dict[str, Any], interaction_type: int
    ) -> MessageEvent | None:
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        channel = payload.get("channel") or {}
        if not isinstance(channel, dict):
            channel = {}
        user = ((payload.get("member") or {}).get("user") if isinstance(
            payload.get("member"), dict) else None) or payload.get("user") or {}
        if not isinstance(user, dict):
            user = {}
        event_id = str(payload.get("id") or "")
        chat_id = str(payload.get("channel_id") or data.get("channel_id") or "")
        if not event_id or not chat_id:
            return None

        if interaction_type == INTERACTION_APPLICATION_COMMAND:
            command = str(data.get("name") or "").strip()
            arguments = _flatten_options(data.get("options"))
            text = "/" + command if command else ""
            if arguments:
                text = f"{text} {' '.join(arguments)}".strip()
        else:
            custom_id = str(data.get("custom_id") or "").strip()
            selected = [str(value) for value in (data.get("values") or []) if value]
            text = custom_id
            if selected:
                text = f"{text} {' '.join(selected)}".strip()

        thread_id = ""
        try:
            channel_type = int(channel.get("type") or 0)
        except (TypeError, ValueError):
            channel_type = 0
        if channel_type in _THREAD_CHANNEL_TYPES:
            thread_id = chat_id
        guild_id = str(payload.get("guild_id") or "")
        sender_id = str(user.get("id") or "")
        sender_name = str(
            user.get("global_name") or user.get("username") or ""
        )
        return MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id,
            chat_id=chat_id,
            sender_id=sender_id,
            kind=MessageType.TEXT,
            text=text,
            thread_id=thread_id,
            sender_name=sender_name,
            sender_is_bot=bool(user.get("bot", False)),
            is_group=bool(guild_id) or channel_type == 3,
            is_mention=True,
            ts=time.time(),
            raw=dict(payload),
            **causality_fields(dict(payload), self.name, event_id),
        )

    async def _safe_dispatch(self, event: MessageEvent) -> None:
        try:
            await self._dispatch(event)
            self._bump("dispatched")
        except Exception as exc:
            logger.warning(
                "[discord] dispatcher failed for event %s: %s",
                event.event_id, exc, exc_info=True,
            )

    # -- inbound: MESSAGE_CREATE ------------------------------------------------

    async def handle_message_create(self, payload: Mapping[str, Any]) -> MessageEvent | None:
        """Normalize one Discord ``MESSAGE_CREATE`` payload and dispatch it.

        Returns the event (``None`` for dropped payloads).  Bot echoes from this
        adapter's own account are discarded; unauthorized guilds/channels are
        dropped and counted; DM versus guild is derived from ``guild_id``.
        """
        data = dict(payload or {})
        event = self._message_create_event(data)
        if event is None:
            return None
        self._bump("received")
        if not self._is_authorized(
            guild_id=str(data.get("guild_id") or ""),
            channel_id=event.chat_id,
            parent_id=self._parent_channel_id(data),
        ):
            self._bump("dropped_unauthorized")
            return None
        await self._safe_dispatch(event)
        return event

    def _message_create_event(self, payload: dict[str, Any]) -> MessageEvent | None:
        event_id = str(payload.get("id") or "")
        chat_id = str(payload.get("channel_id") or "")
        if not event_id or not chat_id:
            return None
        author = payload.get("author") or {}
        member = payload.get("member") or {}
        if not isinstance(author, dict):
            author = {}
        sender_id = str(author.get("id") or "")
        if sender_id and sender_id in {self.bot_user_id, self.application_id}:
            self._bump("dropped_duplicate")
            return None

        guild_id = str(payload.get("guild_id") or "")
        channel = payload.get("channel") or {}
        if not isinstance(channel, dict):
            channel = {}
        thread = payload.get("thread") or {}
        if not isinstance(thread, dict):
            thread = {}
        thread_id = str(payload.get("thread_id") or thread.get("id") or "")
        if not thread_id:
            thread_id = self._thread_channel_id(payload)
        reference = payload.get("message_reference") or {}
        reply_to = ""
        if isinstance(reference, dict):
            reply_to = str(reference.get("message_id") or "")

        text = str(payload.get("content") or "")
        attachments: list[Attachment] = []
        attachment_records = payload.get("attachments") or []
        if isinstance(attachment_records, list):
            for record in attachment_records:
                if not isinstance(record, dict):
                    continue
                filename = str(record.get("filename") or "")
                content_type = str(record.get("content_type") or "")
                attachments.append(
                    Attachment(
                        kind=_attachment_kind(content_type, filename),
                        url=str(record.get("url") or ""),
                        filename=filename,
                        mime_type=content_type,
                        size=int(record["size"]) if isinstance(record.get("size"), int) else None,
                        meta={
                            "id": str(record.get("id") or ""),
                            "width": record.get("width"),
                            "height": record.get("height"),
                        },
                    )
                )
        stickers = payload.get("sticker_items") or []
        if not attachments and isinstance(stickers, list) and stickers:
            attachment = next(
                (item for item in stickers if isinstance(item, dict)), None
            )
            if attachment is not None:
                attachments.append(
                    Attachment(
                        kind=MessageType.STICKER,
                        filename=str(attachment.get("name") or ""),
                        meta={"id": str(attachment.get("id") or "")},
                    )
                )
        if not text and not attachments:
            return None

        kind = MessageType.TEXT if text or not attachments else attachments[0].kind

        mention_records = [
            item for item in (payload.get("mentions") or []) if isinstance(item, dict)
        ]
        mentions: list[str] = []
        for item in mention_records:
            for value in (item.get("id"), item.get("username"), item.get("global_name")):
                text_value = str(value or "").strip()
                if text_value:
                    mentions.append(text_value)
        is_mention = self._is_bot_mentioned(mention_records, text)
        sender_name = str(
            author.get("global_name") or member.get("nick") or author.get("username") or ""
        )
        try:
            channel_type = int(channel.get("type") or payload.get("channel_type") or 0)
        except (TypeError, ValueError):
            channel_type = 0
        return MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id,
            chat_id=chat_id,
            sender_id=sender_id,
            kind=kind,
            text=text,
            thread_id=thread_id,
            sender_name=sender_name,
            sender_is_bot=bool(author.get("bot", False)),
            is_group=bool(guild_id) or channel_type == 3,
            is_mention=is_mention,
            mentions=list(dict.fromkeys(mentions)),
            reply_to_event_id=reply_to,
            attachments=attachments,
            ts=_parse_event_timestamp(payload.get("timestamp")),
            raw=dict(payload),
            **causality_fields(dict(payload), self.name, event_id),
        )

    def _is_bot_mentioned(self, mentions: list[dict[str, Any]], text: str) -> bool:
        identities = {value for value in (self.bot_user_id, self.application_id) if value}
        if identities:
            if any(str(item.get("id") or "") in identities for item in mentions):
                return True
            return any(
                f"<@{identity}>" in text or f"<@!{identity}>" in text
                for identity in identities
            )
        return bool(mentions)

    @staticmethod
    def _parent_channel_id(payload: Mapping[str, Any]) -> str:
        channel = payload.get("channel")
        if not isinstance(channel, Mapping):
            return ""
        return str(channel.get("parent_id") or "")

    @staticmethod
    def _thread_channel_id(payload: Mapping[str, Any]) -> str:
        """Thread detection for MESSAGE_CREATE payloads.

        Discord reports a thread message's ``channel_id`` as the thread id; the
        payload may also carry the thread object or a channel type.  Without
        that marker a channel id is a normal channel.
        """
        channel = payload.get("channel")
        if isinstance(channel, Mapping):
            try:
                if int(channel.get("type") or 0) in _THREAD_CHANNEL_TYPES:
                    return str(payload.get("channel_id") or "")
            except (TypeError, ValueError):
                pass
        return ""

    def _is_authorized(
        self, *, guild_id: str = "", channel_id: str = "", parent_id: str = ""
    ) -> bool:
        if self.allowed_guilds and guild_id and guild_id not in self.allowed_guilds:
            return False
        if self.allowed_channels:
            candidates = {value for value in (channel_id, parent_id) if value}
            if not candidates & self.allowed_channels:
                return False
        return True

    # -- inbound: attachment download -------------------------------------------

    async def download_inbound_attachment(
        self,
        attachment: Attachment,
        *,
        max_bytes: int | None = None,
        timeout: float | None = None,
    ) -> str:
        """Download one CDN attachment to a temporary file and return its path.

        Only HTTPS URLs on Discord's CDN hosts are accepted; the body is capped
        (default 100 MiB) and the request has a bounded timeout.
        """
        url = str(attachment.url or attachment.meta.get("url") or "")
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or host not in ALLOWED_CDN_HOSTS
            or parsed.port not in (None, 443)
        ):
            raise ValueError("discord: attachment URL is not an allowed Discord CDN https URL")
        limit = int(max_bytes or self.max_attachment_bytes)
        request_timeout = float(timeout or self.attachment_timeout)

        client = self._client
        temporary_client = False
        if client is None:
            client = httpx.AsyncClient(timeout=request_timeout)
            temporary_client = True
        path = ""
        try:
            async with client.stream(
                "GET", url, timeout=request_timeout, follow_redirects=False
            ) as response:
                if response.status_code >= 400:
                    raise ValueError(
                        f"discord: attachment download failed (HTTP {response.status_code})"
                    )
                declared = int(response.headers.get("content-length") or 0)
                if declared > limit:
                    raise ValueError("discord: attachment exceeds the size limit")
                suffix = Path(str(attachment.filename or "")).suffix[:16]
                handle, path = tempfile.mkstemp(prefix="atlas-discord-", suffix=suffix)
                total = 0
                with os.fdopen(handle, "wb") as stream:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise ValueError("discord: attachment exceeds the size limit")
                        stream.write(chunk)
            return path
        except asyncio.CancelledError:
            self._remove_partial_download(path)
            raise
        except Exception:
            self._remove_partial_download(path)
            raise
        finally:
            if temporary_client:
                await client.aclose()

    @staticmethod
    def _remove_partial_download(path: str) -> None:
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            logger.warning("[discord] failed to remove partial attachment", exc_info=True)

    # -- outbound ----------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        body = redact_for_egress(str(content or ""))
        if not body and not attachments:
            return SendResult(ok=True)
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        if plan.as_file and not attachments:
            uploaded = await self.send_text_as_file(
                chat_id, body, reply_to=reply_to, metadata=metadata
            )
            if uploaded is not None:
                return uploaded
        files = await self._load_outbound_files(attachments or [])
        pieces = plan.messages or ([] if files else [""])
        first_id = ""
        for index, piece in enumerate(pieces):
            payload: dict[str, Any] = {"content": piece}
            if index == 0 and reply_to:
                payload["message_reference"] = {
                    "message_id": str(reply_to),
                    "fail_if_not_exists": False,
                }
            result = await self._post_message(
                chat_id, payload, files=files if index == 0 else []
            )
            if not result.ok:
                return result
            if index == 0:
                first_id = result.message_id
        return SendResult(ok=True, message_id=first_id)

    async def send_text_as_file(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> SendResult | None:
        """Upload the complete over-cap reply as one Markdown file.

        ``None`` means the upload path is unavailable; the caller then sends the
        complete chunk list unchanged (nothing is ever truncated).
        """
        del metadata
        client = self._client
        if client is None:
            return None
        payload: dict[str, Any] = {"content": "完整回复见附件 atlas-reply.md"}
        if reply_to:
            payload["message_reference"] = {
                "message_id": str(reply_to),
                "fail_if_not_exists": False,
            }
        files = {
            "files[0]": (
                "atlas-reply.md",
                str(content).encode("utf-8"),
                "text/markdown; charset=utf-8",
            )
        }
        result = await self._request_message(chat_id, payload, files=files)
        if result.ok:
            return result
        logger.warning(
            "[discord] long reply file upload failed (%s); falling back to complete chunks",
            result.error,
        )
        return None

    async def _load_outbound_files(
        self, attachments: list[Attachment]
    ) -> dict[str, tuple[str, bytes, str]]:
        files: dict[str, tuple[str, bytes, str]] = {}
        client = self._client
        for attachment in attachments[:MAX_OUTBOUND_FILES]:
            data: bytes | None = None
            filename = str(attachment.filename or "")
            if attachment.local_path:
                try:
                    data = await asyncio.to_thread(
                        Path(attachment.local_path).read_bytes
                    )
                    filename = filename or Path(attachment.local_path).name
                except OSError as exc:
                    logger.warning(
                        "[discord] outbound attachment unreadable %s: %s",
                        attachment.local_path, exc, exc_info=True,
                    )
                    continue
            elif attachment.url and client is not None:
                from atlas.engine.tools.url_safety import async_is_safe_url

                if not await async_is_safe_url(attachment.url):
                    logger.warning(
                        "[discord] outbound attachment URL rejected by SSRF policy: %s",
                        attachment.filename,
                    )
                    continue
                try:
                    response = await client.get(attachment.url, timeout=30.0)
                    if 200 <= response.status_code < 300:
                        data = response.content
                    else:
                        logger.warning(
                            "[discord] outbound attachment HTTP %s for %s",
                            response.status_code, attachment.filename,
                        )
                except httpx.RequestError as exc:
                    logger.warning(
                        "[discord] outbound attachment fetch failed: %s",
                        exc, exc_info=True,
                    )
            if data is None:
                continue
            if len(data) > self.max_attachment_bytes:
                logger.warning(
                    "[discord] outbound attachment %s exceeds the size limit",
                    filename or attachment.url,
                )
                continue
            name = filename or f"attachment-{len(files)}"
            mime = (
                attachment.mime_type
                or mimetypes.guess_type(name)[0]
                or "application/octet-stream"
            )
            files[f"files[{len(files)}]"] = (name, data, mime)
        if len(attachments) > MAX_OUTBOUND_FILES:
            logger.warning(
                "[discord] only the first %d attachments were uploaded", MAX_OUTBOUND_FILES
            )
        return files

    async def _post_message(
        self,
        chat_id: str,
        payload: dict[str, Any],
        *,
        files: dict[str, tuple[str, bytes, str]] | None = None,
    ) -> SendResult:
        return await self._request_message(chat_id, payload, files=files or {})

    async def _request_message(
        self,
        chat_id: str,
        payload: dict[str, Any],
        *,
        files: dict[str, tuple[str, bytes, str]],
    ) -> SendResult:
        client = self._client
        if client is None:
            return SendResult(ok=False, error="discord: adapter is not started")
        url = f"{self.api_base}/channels/{quote(str(chat_id), safe='')}/messages"
        headers = {"authorization": f"Bot {self.bot_token}"}
        try:
            if files:
                response = await client.post(
                    url,
                    data={"payload_json": json.dumps(payload, ensure_ascii=False)},
                    files=files,
                    headers=headers,
                    timeout=30.0,
                )
            else:
                response = await client.post(
                    url, json=payload, headers=headers, timeout=30.0
                )
        except asyncio.CancelledError:
            raise
        except httpx.RequestError as exc:
            return SendResult(
                ok=False,
                error=f"discord request failed: {type(exc).__name__}",
                retryable=True,
            )
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
            except ValueError:
                data = {}
            message_id = str((data or {}).get("id") or "") if isinstance(data, dict) else ""
            return SendResult(ok=True, message_id=message_id)
        retryable = response.status_code in _RETRYABLE_STATUS or response.status_code >= 500
        detail = ""
        if response.status_code == 429:
            try:
                retry_after = response.json().get("retry_after")
            except (ValueError, AttributeError):
                retry_after = None
            if retry_after is not None:
                detail = f", retry_after={retry_after}"
        return SendResult(
            ok=False,
            error=f"discord: HTTP {response.status_code}{detail}",
            retryable=retryable,
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        client = self._client
        if client is None:
            return {}
        url = f"{self.api_base}/channels/{quote(str(chat_id), safe='')}"
        try:
            response = await client.get(
                url,
                headers={"authorization": f"Bot {self.bot_token}"},
                timeout=15.0,
            )
        except httpx.RequestError:
            logger.debug("[discord] get_chat_info request failed", exc_info=True)
            return {}
        if response.status_code >= 400:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            "name": str(data.get("name") or chat_id),
            "type": str(data.get("type") or ""),
            "guild_id": str(data.get("guild_id") or ""),
        }


__all__ = [
    "ALLOWED_CDN_HOSTS",
    "DEFAULT_API_BASE",
    "DEFAULT_ATTACHMENT_MAX_BYTES",
    "DEFAULT_ATTACHMENT_TIMEOUT_SECONDS",
    "DiscordAdapter",
    "MAX_MESSAGE_LENGTH",
    "MAX_REPLY_MESSAGES",
]
