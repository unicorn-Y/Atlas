"""Microsoft Teams chat adapter over plain HTTP (no SDK required).

Inbound
    :meth:`TeamsAdapter.handle_activity` validates the Bot Framework bearer
    token (lightweight JWT claim checks: configurable ``iss``/``aud``, ``exp``/
    ``nbf`` window; ``allow_unsigned`` is the explicit opt-out), then
    normalizes an Activity into a :class:`MessageEvent`:
    ``conversation.id`` → ``chat_id``, ``from.id`` → ``sender_id``,
    ``channelData.tenant.id`` → tenant gate, ``replyToId`` →
    ``thread_id``/``reply_to_event_id``, ``entities[type=mention]`` →
    ``is_mention``.

Outbound (two deliveries, no SDK)
    1. ``incoming_webhook_url`` — ``POST {"type": "message", "text": ...}``.
    2. Graph — ``POST {graph_base}/v1.0/chats/{chat_id}/messages`` or
       ``/teams/{team}/channels/{channel}/messages`` with an HTML body and
       ``Authorization: Bearer {graph_token}``.

Both paths redact, plan and chunk Markdown to ``max_message_length`` (Teams
caps a message near 28 KB; the default is 20 000) and read ``Retry-After`` on
429.  ``send_summary`` (the meeting-pipeline delivery seam) forces either mode
through the same configuration.

The ``microsoft_teams`` SDK is optional and never imported by this module; see
:mod:`~atlas.channels.adapters.teams.sdk_guard` for the isolated import path.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from atlas.channels.adapters.teams.graph import (
    GRAPH_BASE,
    graph_url,
    message_body,
    parse_retry_after,
    resolve_graph_target,
)
from atlas.channels.chunking import plan_long_reply
from atlas.channels.contract import (
    Attachment,
    ChannelAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

DEFAULT_MAX_MESSAGE_LENGTH = 20_000
MAX_REPLY_MESSAGES = 6
MESSAGE_DEDUP_TTL_SECONDS = 900
DEFAULT_CLOCK_SKEW_SECONDS = 300.0
DEFAULT_ISSUERS: tuple[str, ...] = ("https://api.botframework.com",)

_AT_TAG_RE = re.compile(r"<at[^>]*>[^<]*</at>\s*", re.IGNORECASE)
_ATTACHMENT_KINDS = (
    ("image/", MessageType.IMAGE),
    ("video/", MessageType.VIDEO),
    ("audio/", MessageType.AUDIO),
)


def _header_value(headers: Mapping[str, str], name: str) -> str:
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def _as_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _decode_jwt_payload(token: str) -> dict[str, Any] | None:
    """Claims of a compact JWT without verifying its signature.

    The signature check is the Bot Framework service's job; Atlas validates the
    claims that matter to it (issuer, audience, lifetime).  A token without
    three segments is treated as opaque and rejected.
    """
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return None
    segment = parts[1]
    padding = "=" * (-len(segment) % 4)
    try:
        raw = base64.urlsafe_b64decode(segment + padding)
        claims = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None
    return claims if isinstance(claims, dict) else None


class _ActivityDedup:
    """Bounded TTL guard for duplicate Activity ids (per process only)."""

    def __init__(self, *, max_entries: int = 4_096, ttl_seconds: float = 900.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.ttl_seconds = float(ttl_seconds)
        self._seen: OrderedDict[str, float] = OrderedDict()

    def claim(self, event_id: str) -> bool:
        key = str(event_id or "").strip()
        if not key:
            return False
        now = time.monotonic()
        while self._seen:
            _, oldest = next(iter(self._seen.items()))
            if now - oldest <= self.ttl_seconds:
                break
            self._seen.popitem(last=False)
        if key in self._seen:
            return False
        self._seen[key] = now
        while len(self._seen) > self.max_entries:
            self._seen.popitem(last=False)
        return True


def _attachment_kind(content_type: str) -> MessageType:
    lowered = str(content_type or "").lower()
    for prefix, kind in _ATTACHMENT_KINDS:
        if lowered.startswith(prefix):
            return kind
    return MessageType.FILE


class TeamsAdapter(ChannelAdapter):
    """Teams chat adapter: inbound Activity normalization + webhook/Graph sends."""

    name = "teams"
    max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.app_id = str(config.get("app_id") or "")
        self.app_password = str(config.get("app_password") or "")
        self.tenant_id = str(config.get("tenant_id") or "")
        self.account = str(config.get("account") or "")
        self.incoming_webhook_url = str(config.get("incoming_webhook_url") or "")
        self.graph_token = str(config.get("graph_token") or "")
        self.graph_base = str(config.get("graph_base") or GRAPH_BASE).rstrip("/")
        self.service_url = str(config.get("service_url") or "")
        self.allowed_tenants = _as_list(config.get("allowed_tenants"))
        self.allowed_issuers = _as_list(config.get("allowed_issuers")) or list(DEFAULT_ISSUERS)
        self.validate_audience = bool(config.get("validate_audience", True))
        self.allow_unsigned = bool(config.get("allow_unsigned", False))
        try:
            self.clock_skew = float(config.get("clock_skew_seconds", DEFAULT_CLOCK_SKEW_SECONDS))
        except (TypeError, ValueError):
            self.clock_skew = DEFAULT_CLOCK_SKEW_SECONDS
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
        self._client_factory = config.get("client_factory")
        self.trust_env = bool(config.get("trust_env", False))
        self._client: Any = None
        self._running = False
        self._dedup = _ActivityDedup(ttl_seconds=MESSAGE_DEDUP_TTL_SECONDS)
        #: ``Retry-After`` of the last 429 (seconds), for the delivery queue's backoff.
        self.last_retry_after: float = 0.0

    # -- availability / lifecycle --------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        """HTTP delivery needs no SDK; the optional SDK is imported elsewhere."""
        return True

    def account_id(self) -> str:
        return self.account

    async def start(self) -> None:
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
        logger.info(
            "[teams] started (account=%s, webhook=%s, graph=%s)",
            self.account, bool(self.incoming_webhook_url), bool(self.graph_token),
        )

    async def stop(self) -> None:
        self._running = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    # -- inbound -------------------------------------------------------------

    def verify_activity_auth(
        self, authorization: str, *, now: float | None = None
    ) -> tuple[bool, str]:
        """Lightweight Bot Framework JWT validation → ``(allowed, reason)``."""
        header = str(authorization or "").strip()
        if not header:
            if self.allow_unsigned:
                return True, "unsigned allowed"
            return False, "missing bearer token"
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            if self.allow_unsigned:
                return True, "unsigned allowed"
            return False, "malformed Authorization header"
        claims = _decode_jwt_payload(token.strip())
        if claims is None:
            if self.allow_unsigned:
                return True, "unsigned allowed"
            return False, "token is not a JWT"
        if self.allowed_issuers and str(claims.get("iss") or "") not in self.allowed_issuers:
            return False, f"issuer not allowed: {claims.get('iss')!r}"
        if self.validate_audience:
            audience = claims.get("aud")
            audiences = audience if isinstance(audience, list) else [audience]
            if self.app_id:
                if self.app_id not in {str(item) for item in audiences if item}:
                    return False, "audience does not match app_id"
            elif not any(audiences):
                return False, "token has no audience"
        current = time.time() if now is None else float(now)
        expiry = claims.get("exp")
        if expiry is not None:
            try:
                if float(expiry) + self.clock_skew < current:
                    return False, "token expired"
            except (TypeError, ValueError):
                return False, "invalid exp claim"
        not_before = claims.get("nbf")
        if not_before is not None:
            try:
                if float(not_before) - self.clock_skew > current:
                    return False, "token not yet valid"
            except (TypeError, ValueError):
                return False, "invalid nbf claim"
        return True, "ok"

    def activity_tenant(self, activity: dict[str, Any]) -> str:
        channel_data = activity.get("channelData")
        if isinstance(channel_data, dict):
            tenant = channel_data.get("tenant")
            if isinstance(tenant, dict) and tenant.get("id"):
                return str(tenant["id"])
            if channel_data.get("tenantId"):
                return str(channel_data["tenantId"])
        conversation = activity.get("conversation")
        if isinstance(conversation, dict) and conversation.get("tenantId"):
            return str(conversation["tenantId"])
        return ""

    async def handle_activity(
        self, headers: Mapping[str, str], body: bytes | str | dict[str, Any]
    ) -> dict[str, Any]:
        """Validate + normalize one Teams Activity; dispatch ``type=message`` only."""
        allowed, reason = self.verify_activity_auth(_header_value(headers, "authorization"))
        if not allowed:
            logger.warning("[teams] rejected activity: %s", reason)
            return {"status": 401, "dispatched": False, "error": reason}
        activity = self._activity_payload(body)
        if activity is None:
            return {"status": 400, "dispatched": False, "error": "invalid activity payload"}
        tenant = self.activity_tenant(activity)
        if self.allowed_tenants and tenant not in self.allowed_tenants:
            logger.warning("[teams] activity tenant %r not in allowed_tenants", tenant)
            return {"status": 403, "dispatched": False, "error": "tenant not allowed"}
        if str(activity.get("type") or "") != "message":
            return {"status": 200, "dispatched": False, "event_id": ""}
        event = self.parse_activity(activity)
        if event is None:
            return {"status": 200, "dispatched": False, "event_id": ""}
        if not self._dedup.claim(event.event_id):
            logger.debug("[teams] duplicate activity %s ignored", event.event_id)
            return {"status": 200, "dispatched": False, "event_id": event.event_id}
        try:
            await self._dispatch(event)
        except Exception:  # a gateway failure must not turn into a Teams retry storm
            logger.exception("[teams] dispatcher failed for activity %s", event.event_id)
            return {"status": 500, "dispatched": False, "event_id": event.event_id}
        return {"status": 200, "dispatched": True, "event_id": event.event_id}

    @staticmethod
    def _activity_payload(body: bytes | str | dict[str, Any]) -> dict[str, Any] | None:
        if isinstance(body, dict):
            return dict(body)
        try:
            value = json.loads(body.decode("utf-8") if isinstance(body, bytes) else str(body))
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def parse_activity(self, activity: dict[str, Any]) -> MessageEvent | None:
        """Normalize one Bot Framework message Activity."""
        conversation = activity.get("conversation")
        conversation = conversation if isinstance(conversation, dict) else {}
        chat_id = str(conversation.get("id") or "")
        if not chat_id:
            return None
        sender = activity.get("from")
        sender = sender if isinstance(sender, dict) else {}
        recipient = activity.get("recipient")
        recipient = recipient if isinstance(recipient, dict) else {}
        conversation_type = str(conversation.get("conversationType") or "")
        original_text = str(activity.get("text") or "")
        bot_ids = {
            value
            for value in (
                self.app_id,
                f"28:{self.app_id}" if self.app_id else "",
                str(recipient.get("id") or ""),
            )
            if value
        }
        mention_entities = [
            entity
            for entity in activity.get("entities") or []
            if isinstance(entity, dict) and entity.get("type") == "mention"
        ]
        mentions: list[str] = []
        mention_ids: list[str] = []
        for entity in mention_entities:
            mentioned = entity.get("mentioned")
            mentioned = mentioned if isinstance(mentioned, dict) else {}
            name = str(mentioned.get("name") or mentioned.get("id") or "")
            if name:
                mentions.append(name)
            mention_ids.append(str(mentioned.get("id") or ""))
        is_mention = bool(bot_ids & set(mention_ids)) or "<at" in original_text.lower()
        text = _AT_TAG_RE.sub("", original_text).strip()
        attachments = self._parse_attachments(activity.get("attachments"))
        if not text and not attachments:
            return None
        event_id = str(activity.get("id") or "")
        if not event_id:
            return None
        reply_to = str(activity.get("replyToId") or "")
        return MessageEvent(
            channel=self.name,
            account=self.account,
            event_id=event_id,
            chat_id=chat_id,
            sender_id=str(sender.get("id") or ""),
            kind=attachments[0].kind if attachments else MessageType.TEXT,
            text=text,
            thread_id=reply_to,
            sender_name=str(sender.get("name") or ""),
            sender_is_bot=str(sender.get("role") or "").lower() == "bot",
            is_group=conversation_type in {"groupChat", "channel"},
            is_mention=is_mention,
            mentions=list(dict.fromkeys(mentions)),
            reply_to_event_id=reply_to,
            ts=self._activity_ts(activity.get("timestamp")),
            raw={"activity": dict(activity), "tenant_id": self.activity_tenant(activity)},
        )

    @staticmethod
    def _activity_ts(value: Any) -> float:
        if not value:
            return time.time()
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(text).timestamp()
        except ValueError:
            return time.time()

    @staticmethod
    def _parse_attachments(raw: Any) -> list[Attachment]:
        attachments: list[Attachment] = []
        for item in raw or []:
            if not isinstance(item, dict):
                continue
            content_type = str(item.get("contentType") or "")
            attachments.append(
                Attachment(
                    kind=_attachment_kind(content_type),
                    url=str(item.get("contentUrl") or item.get("content") or ""),
                    filename=str(item.get("name") or ""),
                    mime_type=content_type,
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
        """Redact → plan → chunk → webhook first, Graph on failure/unconfigured."""
        if self._client is None:
            return SendResult(ok=False, error="teams: not connected")
        if attachments:
            logger.debug("[teams] text-only send; %d attachment(s) ignored", len(attachments))
        body = redact_for_egress(str(content or ""))
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        mode = str((metadata or {}).get("delivery") or "auto").strip().lower()
        message_id = ""
        for index, piece in enumerate(plan.messages):
            result = await self._deliver(
                str(chat_id),
                piece,
                mode=mode,
                reply_to=reply_to if index == 0 else "",
                metadata=dict(metadata or {}),
            )
            if not result.ok:
                return result
            message_id = result.message_id or message_id
        return SendResult(ok=True, message_id=message_id)

    async def send_summary(self, chat_id: str, text: str, mode: str = "webhook") -> SendResult:
        """Deliver a pipeline summary through one forced mode (webhook|graph)."""
        normalized = str(mode or "webhook").strip().lower()
        if normalized not in {"webhook", "graph"}:
            return SendResult(ok=False, error=f"teams: unsupported summary mode {mode!r}")
        return await self.send(str(chat_id), text, metadata={"delivery": normalized})

    async def _deliver(
        self,
        chat_id: str,
        text: str,
        *,
        mode: str,
        reply_to: str,
        metadata: dict[str, Any],
    ) -> SendResult:
        webhook_result: SendResult | None = None
        if mode in {"auto", "webhook"} and self.incoming_webhook_url:
            webhook_result = await self._post_webhook(text)
            if webhook_result.ok or mode == "webhook":
                return webhook_result
            logger.warning("[teams] incoming webhook failed (%s); falling back to Graph",
                           webhook_result.error)
        if mode == "webhook" and not self.incoming_webhook_url:
            return SendResult(ok=False, error="teams: incoming_webhook_url is not configured")
        if mode in {"auto", "graph"} and (mode == "graph" or self.graph_token):
            return await self._post_graph(chat_id, text, reply_to=reply_to, metadata=metadata)
        if webhook_result is not None:
            return webhook_result
        return SendResult(
            ok=False, error="teams: no delivery path configured (webhook or Graph)"
        )

    async def _post_webhook(self, text: str) -> SendResult:
        try:
            response = await self._client.post(
                self.incoming_webhook_url, json={"type": "message", "text": text}
            )
        except Exception as exc:
            logger.exception("[teams] incoming webhook request failed")
            return SendResult(ok=False, error=f"teams: {exc}", retryable=True)
        status = int(response.status_code)
        if 200 <= status < 300:
            return SendResult(ok=True)
        if status == 429:
            self.last_retry_after = parse_retry_after(response.headers)
            return SendResult(
                ok=False,
                error=f"teams: webhook rate limited (Retry-After {self.last_retry_after:.0f}s)",
                retryable=True,
            )
        return SendResult(
            ok=False, error=f"teams: webhook returned HTTP {status}", retryable=status >= 500
        )

    async def _post_graph(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str = "",
        metadata: dict[str, Any],
    ) -> SendResult:
        if not self.graph_token:
            return SendResult(ok=False, error="teams: graph_token is not configured")
        try:
            path, _target = resolve_graph_target(chat_id, metadata)
        except ValueError as exc:
            return SendResult(ok=False, error=str(exc))
        headers = {
            "authorization": f"Bearer {self.graph_token}",
            "content-type": "application/json",
        }
        try:
            response = await self._client.post(
                graph_url(self.graph_base, path), json=message_body(text), headers=headers
            )
        except Exception as exc:
            logger.exception("[teams] Graph message request failed")
            return SendResult(ok=False, error=f"teams: {exc}", retryable=True)
        status = int(response.status_code)
        if 200 <= status < 300:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            return SendResult(ok=True, message_id=str((payload or {}).get("id") or ""))
        if status == 429:
            self.last_retry_after = parse_retry_after(response.headers)
            return SendResult(
                ok=False,
                error=f"teams: Graph rate limited (Retry-After {self.last_retry_after:.0f}s)",
                retryable=True,
            )
        return SendResult(
            ok=False, error=f"teams: Graph returned HTTP {status}", retryable=status >= 500
        )

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": str(chat_id), "type": "unknown", "chat_id": str(chat_id)}


__all__ = [
    "DEFAULT_CLOCK_SKEW_SECONDS",
    "DEFAULT_ISSUERS",
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "MAX_REPLY_MESSAGES",
    "TeamsAdapter",
    "_decode_jwt_payload",
]
