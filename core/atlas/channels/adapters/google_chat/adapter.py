"""Google Chat channel adapter — inbound webhook/event JSON, outbound Chat REST.

Inbound: :meth:`GoogleChatAdapter.handle_webhook` verifies the optional shared
``Authorization: Bearer`` token, then normalizes a Chat ``MESSAGE`` event
(``space.name``/``message.name``/``message.thread.name``/``sender``/``text``/
``annotations``/``attachment``) into a :class:`MessageEvent`.  A persistent
:class:`~atlas.channels.adapters.google_chat.thread_store.ThreadStore` resolves
whether the message opened a thread (first inbound, main flow) or a user
replied inside one (side thread).

Outbound: replies are redacted, converted to Chat's Markdown dialect, chunked
markdown-aware, then posted to ``spaces.messages.create``.  A ``thread.name``
reply must carry ``messageReplyOption=REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD`` —
without it Chat silently drops the thread and the reply lands top-level; the
fallback mode also delivers when the thread has been deleted.  The Batch-10
contract spells the option ``REPLY_MESSAGE_FALLBACK_REPLY``; that literal is
not a Chat wire value, so it is normalized to the real enum (see
:func:`_normalize_reply_option`).

Cards v2 are built only from the restricted schema in :mod:`.cards`.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from atlas.channels.adapters.google_chat.cards import (
    build_cards_v2,
    markdown_to_chat_dialect,
    validate_cards_v2,
)
from atlas.channels.adapters.google_chat.thread_store import ThreadStore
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
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = 4000
MAX_REPLY_MESSAGES = 6
DEFAULT_API_BASE = "https://chat.googleapis.com/v1"
CHAT_SCOPES = ("https://www.googleapis.com/auth/chat.bot",)

#: Chat's thread fallback reply mode: deliver into ``thread.name`` or, when the
#: thread no longer exists, create a new thread instead of failing the send.
REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
#: The Batch-10 contract spells the option ``REPLY_MESSAGE_FALLBACK_REPLY``.
#: Chat REST only accepts ``REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD``, so the
#: historical spelling is normalized to the wire enum instead of being sent
#: verbatim (an unknown enum would fail every threaded reply with HTTP 400).
REPLY_MESSAGE_FALLBACK_REPLY = REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD


def _normalize_reply_option(value: object) -> str:
    """Map a configured ``messageReplyOption`` to the Chat REST wire enum."""
    text = str(value or "").strip()
    if not text or text in {"REPLY_MESSAGE_FALLBACK_REPLY", "MESSAGE_REPLY_OPTION_UNSPECIFIED"}:
        return REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    return text


def _as_set(value: object) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return {part.strip() for part in value.split(",") if part.strip()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip() for item in value if str(item).strip()}
    return {str(value).strip()}


def _default_state_path() -> Path:
    root = os.environ.get("ATLAS_DATA_DIR")
    base = Path(root) if root else Path.home() / ".atlas"
    return base / "channels" / "google_chat" / "threads.sqlite3"


def _header(headers: Mapping[str, Any] | None, name: str) -> str:
    if not headers:
        return ""
    wanted = name.lower()
    for key, value in headers.items():
        if str(key).lower() == wanted:
            return str(value)
    return ""


def _parse_body(body: Any) -> dict[str, Any]:
    if isinstance(body, Mapping):
        return dict(body)
    if isinstance(body, (bytes, bytearray)):
        try:
            return json.loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ChannelAdapterError("google_chat: request body is not JSON") from exc
    if isinstance(body, str):
        try:
            return json.loads(body)
        except ValueError as exc:
            raise ChannelAdapterError("google_chat: request body is not JSON") from exc
    raise ChannelAdapterError("google_chat: unsupported webhook body")


def _attachment_kind(content_type: str) -> MessageType:
    lowered = str(content_type or "").lower()
    if lowered.startswith("image/"):
        return MessageType.IMAGE
    if lowered.startswith("audio/"):
        return MessageType.AUDIO
    if lowered.startswith("video/"):
        return MessageType.VIDEO
    return MessageType.FILE


def _parse_chat_time(value: str) -> float:
    """RFC-3339 ``createTime`` → epoch seconds (0.0 when unparseable)."""
    raw = str(value or "").strip()
    if not raw:
        return 0.0
    try:
        from datetime import datetime

        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw).timestamp()
    except (TypeError, ValueError):
        return 0.0


class GoogleChatAdapter(ChannelAdapter):
    """Google Chat bot adapter (HTTP events inbound, Chat REST outbound)."""

    name = "google_chat"
    max_message_length = MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.project_id = str(config.get("project_id") or "")
        self.credentials_path = str(config.get("credentials_path") or "")
        self.verification_token = str(config.get("webhook_verification_token") or "")
        self.space_allowlist = _as_set(config.get("space_allowlist"))
        self.max_message_length = max(
            1, int(config.get("max_message_length") or MAX_MESSAGE_LENGTH)
        )
        self.max_reply_messages = max(
            1, int(config.get("max_reply_messages") or MAX_REPLY_MESSAGES)
        )
        self.oauth_client_id = str(config.get("oauth_client_id") or "")
        self.oauth_client_secret = str(config.get("oauth_client_secret") or "")
        self.api_base = str(config.get("api_base") or DEFAULT_API_BASE).rstrip("/")
        self.reply_option = _normalize_reply_option(
            config.get("message_reply_option")
        )
        self.state_path = Path(config.get("state_path") or _default_state_path())
        self._injected_client = config.get("http_client")
        self._client: httpx.AsyncClient | None = None
        self._store: ThreadStore | None = None
        self._last_thread_by_space: dict[str, str] = {}
        self._token_cache: tuple[str, float] = ("", 0.0)
        self._running = False
        self.stats: dict[str, int] = {
            "inbound": 0,
            "bot_echo": 0,
            "event_ignored": 0,
            "space_denied": 0,
            "side_thread": 0,
            "send_failed": 0,
        }

    # -- availability / lifecycle -------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        return True

    async def start(self) -> None:
        if self._running:
            return
        if self._injected_client is not None:
            self._client = self._injected_client
        else:
            self._client = httpx.AsyncClient()
        self._ensure_store()
        self._running = True
        logger.info("[google_chat] started (project=%s)", self.project_id or "unset")

    async def stop(self) -> None:
        self._running = False
        store, self._store = self._store, None
        if store is not None:
            store.close()
        if self._injected_client is None and self._client is not None:
            await self._client.aclose()
        self._client = None
        logger.info("[google_chat] stopped")

    def _ensure_store(self) -> ThreadStore:
        if self._store is None:
            self._store = ThreadStore(self.state_path)
        return self._store

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            if self._injected_client is not None:
                self._client = self._injected_client
            else:
                self._client = httpx.AsyncClient()
        return self._client

    # -- credentials ---------------------------------------------------------

    async def _access_token(self) -> str:
        """Static token, or a refreshed service-account token (lazy google-auth)."""
        static = str(self.config.get("access_token") or "")
        if static:
            return static
        cached, expires_at = self._token_cache
        if cached and expires_at > time.time() + 60:
            return cached
        if not self.credentials_path:
            return ""

        def _refresh() -> tuple[str, float]:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account

            credentials = service_account.Credentials.from_service_account_file(
                self.credentials_path, scopes=list(CHAT_SCOPES)
            )
            credentials.refresh(Request())
            expiry = credentials.expiry.timestamp() if credentials.expiry else 0.0
            return str(credentials.token or ""), expiry

        try:
            token, expiry = await asyncio.to_thread(_refresh)
        except ImportError as exc:
            raise ChannelAdapterError(
                "google_chat: google-auth is not installed for service-account tokens"
            ) from exc
        except Exception as exc:
            logger.warning("[google_chat] service-account token refresh failed")
            raise ChannelAdapterError(
                f"google_chat: token refresh failed ({type(exc).__name__})"
            ) from exc
        self._token_cache = (token, expiry)
        return token

    # -- inbound -------------------------------------------------------------

    def verify_request(self, headers: Mapping[str, Any] | None) -> None:
        """Fail closed on the optional shared bearer token."""
        if not self.verification_token:
            return
        header = _header(headers, "authorization")
        expected = f"Bearer {self.verification_token}"
        if not header or not hmac.compare_digest(header, expected):
            raise ChannelAdapterError("google_chat: webhook bearer token mismatch")

    async def handle_webhook(
        self, headers: Mapping[str, Any] | None, body: Any
    ) -> dict[str, Any] | None:
        """Verify and dispatch one Chat event; returns a JSON-safe receipt or ``None``."""
        self.verify_request(headers)
        payload = _parse_body(body)
        event_type = str(payload.get("type") or "").upper()
        chat = payload.get("chat") if isinstance(payload.get("chat"), Mapping) else {}
        message_payload = (
            chat.get("messagePayload") if isinstance(chat.get("messagePayload"), Mapping) else {}
        )
        message = message_payload.get("message") or payload.get("message")
        space = (
            message_payload.get("space")
            or payload.get("space")
            or (message.get("space") if isinstance(message, Mapping) else None)
            or {}
        )
        if event_type and event_type != "MESSAGE":
            self.stats["event_ignored"] += 1
            logger.debug("[google_chat] ignoring non-message event %s", event_type)
            return None
        if not isinstance(message, Mapping) or not isinstance(space, Mapping):
            self.stats["event_ignored"] += 1
            return None
        space_name = str(space.get("name") or "")
        if not space_name:
            self.stats["event_ignored"] += 1
            return None
        if self.space_allowlist and "*" not in self.space_allowlist:
            if space_name not in self.space_allowlist:
                self.stats["space_denied"] += 1
                logger.warning("[google_chat] dropping message from non-allowlisted space")
                return None
        sender = message.get("sender") if isinstance(message.get("sender"), Mapping) else {}
        if str(sender.get("type") or "").upper() == "BOT":
            self.stats["bot_echo"] += 1
            logger.debug("[google_chat] ignoring bot-authored message")
            return None

        thread_name = ""
        thread = message.get("thread")
        if isinstance(thread, Mapping):
            thread_name = str(thread.get("name") or "")
        store = self._ensure_store()
        side_thread = False
        if thread_name:
            store.record_inbound(space_name, thread_name)
            side_thread = store.is_side_thread(space_name, thread_name)
        if side_thread:
            self.stats["side_thread"] += 1
            self._last_thread_by_space[space_name] = thread_name
        else:
            self._last_thread_by_space.pop(space_name, None)

        text = str(message.get("argumentText") or message.get("text") or "")
        annotations = [
            item for item in (message.get("annotations") or []) if isinstance(item, Mapping)
        ]
        mentioned_users: list[str] = []
        for item in annotations:
            mention = item.get("userMention")
            if not isinstance(mention, Mapping):
                continue
            user = mention.get("user")
            if isinstance(user, Mapping):
                value = str(user.get("name") or user.get("displayName") or "")
            else:
                value = str(user or "")
            if value:
                mentioned_users.append(value)
        is_mention = bool(mentioned_users)
        attachments: list[Attachment] = []
        raw_attachments = [
            item for item in (message.get("attachment") or []) if isinstance(item, Mapping)
        ]
        for item in raw_attachments:
            content_type = str(item.get("contentType") or "")
            attachments.append(
                Attachment(
                    kind=_attachment_kind(content_type),
                    url=str(item.get("downloadUri") or ""),
                    filename=str(item.get("name") or ""),
                    mime_type=content_type,
                    size=item.get("size") if isinstance(item.get("size"), int) else None,
                    meta={
                        "resourceName": (item.get("attachmentDataRef") or {}).get(
                            "resourceName"
                        ),
                        "source": item.get("source"),
                    },
                )
            )
        if not text.strip() and not attachments:
            self.stats["event_ignored"] += 1
            return None

        message_name = str(message.get("name") or "")
        event_id = message_name or uuid.uuid4().hex
        sender_name = str(sender.get("name") or "")
        event_raw: dict[str, Any] = {
            "event": payload,
            "is_side_thread": side_thread,
            "thread_count": store.get_count(space_name, thread_name) if thread_name else 0,
        }
        event = MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id,
            chat_id=space_name,
            sender_id=sender_name,
            kind=attachments[0].kind if attachments else MessageType.TEXT,
            text=text,
            thread_id=thread_name,
            sender_name=str(sender.get("displayName") or sender_name),
            sender_is_bot=False,
            is_group=True,
            is_mention=is_mention,
            mentions=list(dict.fromkeys(value for value in mentioned_users if value)),
            attachments=attachments,
            ts=_parse_chat_time(str(message.get("createTime") or "")),
            raw=event_raw,
            **causality_fields(event_raw, self.name, event_id),
        )
        self.stats["inbound"] += 1
        await self._dispatch(event)
        return {"ok": True, "event_id": event_id, "is_side_thread": side_thread}

    # -- outbound ------------------------------------------------------------

    def _space_path(self, chat_id: str) -> str:
        value = str(chat_id or "").strip().strip("/")
        return value if value.startswith("spaces/") else f"spaces/{value}"

    def _resolve_thread(
        self,
        chat_id: str,
        reply_to: str,
        metadata: Mapping[str, Any] | None,
    ) -> str:
        """Thread to reply under, or ``""`` for a top-level message."""
        metadata = metadata or {}
        for key in ("thread_id", "thread_name", "thread_ts"):
            candidate = str(metadata.get(key) or "")
            if candidate and "/threads/" in candidate:
                return candidate
        if reply_to and "/threads/" in str(reply_to):
            return str(reply_to)
        return self._last_thread_by_space.get(self._space_path(chat_id), "")

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        body_text = redact_for_egress(str(content or ""))
        if not body_text.strip():
            return SendResult(ok=True)
        if attachments:
            logger.info(
                "[google_chat] outbound attachments are not uploaded; sending text only"
            )
        rendered = markdown_to_chat_dialect(body_text)
        plan = plan_long_reply(rendered, self.max_message_length, self.max_reply_messages)
        thread_name = self._resolve_thread(chat_id, reply_to, metadata)
        try:
            token = await self._access_token()
        except ChannelAdapterError as exc:
            return SendResult(ok=False, error=str(exc), retryable=False)
        if not token and not self._auth_is_optional():
            return SendResult(
                ok=False,
                error="google_chat: no credentials (access_token or credentials_path)",
                retryable=False,
            )
        pieces = plan.messages or [rendered]
        first_id = ""
        for piece in pieces:
            result = await self._post_message(chat_id, {"text": piece}, thread_name, token)
            if not result.ok:
                self.stats["send_failed"] += 1
                return result
            if not first_id:
                first_id = result.message_id
        return SendResult(ok=True, message_id=first_id)

    async def send_card(
        self,
        space: str,
        text: str = "",
        card_sections: list[dict[str, Any]] | None = None,
        *,
        title: str = "",
        subtitle: str = "",
        card_id: str = "atlas-card",
    ) -> SendResult:
        """Post one Cards v2 message; oversized text degrades to text chunks."""
        if text and len(markdown_to_chat_dialect(text)) > self.max_message_length:
            logger.info("[google_chat] card text over limit; degrading to text chunks")
            return await self.send(space, text)
        try:
            cards = build_cards_v2(
                card_id=card_id,
                title=title,
                subtitle=subtitle,
                text=text,
                sections=card_sections,
            )
        except ValueError as exc:
            return SendResult(ok=False, error=f"google_chat: invalid card: {exc}")
        if not validate_cards_v2(cards):
            return SendResult(ok=False, error="google_chat: invalid cardsV2 payload")
        try:
            token = await self._access_token()
        except ChannelAdapterError as exc:
            return SendResult(ok=False, error=str(exc), retryable=False)
        if not token and not self._auth_is_optional():
            return SendResult(
                ok=False,
                error="google_chat: no credentials (access_token or credentials_path)",
                retryable=False,
            )
        thread_name = self._last_thread_by_space.get(self._space_path(space), "")
        return await self._post_message(space, {"cardsV2": cards}, thread_name, token)

    def _auth_is_optional(self) -> bool:
        """Loopback/mock endpoints may run without a bearer token.

        Production Google endpoints always require one; a local HTTP stand-in
        (or an explicitly injected client) is a development seam, not a way to
        reach chat.googleapis.com unauthenticated.
        """
        if self._injected_client is not None:
            return True
        from urllib.parse import urlsplit

        host = (urlsplit(self.api_base).hostname or "").lower()
        return host in {"127.0.0.1", "localhost", "::1"}

    async def _post_message(
        self,
        chat_id: str,
        body: dict[str, Any],
        thread_name: str,
        token: str,
    ) -> SendResult:
        client = self._ensure_client()
        if thread_name:
            body["thread"] = {"name": thread_name}
        url = f"{self.api_base}/{self._space_path(chat_id)}/messages"
        params = {"messageReplyOption": self.reply_option}
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            response = await client.post(url, params=params, json=body, headers=headers)
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            logger.warning("[google_chat] send transport error: %s", type(exc).__name__)
            return SendResult(
                ok=False,
                error=f"transport error: {type(exc).__name__}",
                retryable=True,
            )
        if response.status_code == 429 or response.status_code >= 500:
            return SendResult(
                ok=False,
                error=f"google_chat: retryable HTTP {response.status_code}",
                retryable=True,
            )
        if response.status_code >= 400:
            return SendResult(
                ok=False,
                error=f"google_chat: HTTP {response.status_code}",
                retryable=False,
            )
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        message_id = str((payload or {}).get("name") or "")
        return SendResult(ok=True, message_id=message_id)

    @classmethod
    def format_message(cls, content: str) -> str:
        """Convert standard Markdown to the subset Google Chat renders."""
        return markdown_to_chat_dialect(content)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": self._space_path(chat_id), "kind": "space"}


__all__ = [
    "CHAT_SCOPES",
    "DEFAULT_API_BASE",
    "GoogleChatAdapter",
    "MAX_MESSAGE_LENGTH",
    "REPLY_MESSAGE_FALLBACK_REPLY",
    "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD",
]
