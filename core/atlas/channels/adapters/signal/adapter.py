"""Signal channel adapter — signal-cli daemon over JSON-RPC + SSE.

Transport: ``POST {rpc_url}`` for every outbound call and ``GET {events_url}``
for the inbound SSE stream.  Everything is local to the daemon; the adapter
never talks to Signal's servers directly.

Inbound normalization follows signal-cli's envelope shape: ``dataMessage`` (text,
group, quote, mentions, attachments, sticker), ``syncMessage.sentMessage`` for
Note-to-Self and group sync sends (allowed, but an echo of our own outbound
message is filtered by timestamp), ``editMessage`` (normalized to TEXT and
flagged in ``raw``) and ``storyMessage`` (ignored).  Group traffic is gated by
``group_allowlist``; attachments are downloaded only for authorized senders.

Outbound text is redacted, converted to Signal's native styles, split on UTF-16
boundaries (:mod:`atlas.channels.adapters.signal.format`) and sent as one or more
``send`` RPCs.  A reply that would exceed ``max_reply_messages`` is uploaded once
as a ``.txt`` attachment instead of being truncated; attachments are paced by
:class:`~atlas.channels.adapters.signal.rate_limit.AttachmentTokenBucket`, which
recalibrates from the server's ``retryAfterSeconds`` on a 429.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import uuid
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from atlas.atomic_io import atomic_write_bytes
from atlas.channels.adapters.signal.format import (
    SIGNAL_DEFAULT_LIMIT,
    markdown_to_signal,
    split_signal_formatted,
)
from atlas.channels.adapters.signal.jsonrpc import SignalRpcClient, SignalRpcError
from atlas.channels.adapters.signal.rate_limit import (
    DEFAULT_CAPACITY,
    DEFAULT_REFILL_INTERVAL,
    AttachmentTokenBucket,
    is_rate_limit_error,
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
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

MAX_MESSAGE_LENGTH = SIGNAL_DEFAULT_LIMIT
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
MAX_REPLY_MESSAGES = 6
MAX_SENT_TIMESTAMPS = 512

_RETRYABLE_RESULT_TYPES = {"RATE_LIMIT_FAILURE", "NETWORK_FAILURE", "TIMEOUT"}
_MENTION_PLACEHOLDER = "\uFFFC"
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _as_set(value: object) -> set[str]:
    """Coerce a list/comma string/set config value into a set of stripped strings."""
    if value is None:
        return set()
    if isinstance(value, str):
        return {part.strip() for part in value.split(",") if part.strip()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return {str(item).strip() for item in value if str(item).strip()}
    return {str(value).strip()}


def _default_attachment_dir() -> Path:
    root = os.environ.get("ATLAS_DATA_DIR")
    base = Path(root) if root else Path.home() / ".atlas"
    return base / "channels" / "signal" / "attachments"


def _render_mentions(text: str, mentions: list[Any]) -> str:
    """Replace ``\\uFFFC`` mention placeholders with readable ``@who`` tokens."""
    if not text or _MENTION_PLACEHOLDER not in text or not mentions:
        return text
    ordered = sorted(
        (item for item in mentions if isinstance(item, dict)),
        key=lambda item: int(item.get("start") or 0),
        reverse=True,
    )
    for mention in ordered:
        start = int(mention.get("start") or 0)
        length = max(1, int(mention.get("length") or 1))
        identifier = mention.get("number") or mention.get("uuid") or "user"
        text = text[:start] + f"@{identifier}" + text[start + length :]
    return text


def _message_kind(attachments: list[Attachment]) -> MessageType:
    if not attachments:
        return MessageType.TEXT
    return attachments[0].kind


def _content_type_kind(content_type: str) -> MessageType:
    lowered = str(content_type or "").lower()
    if lowered.startswith("image/"):
        return MessageType.IMAGE
    if lowered.startswith("audio/"):
        return MessageType.AUDIO
    if lowered.startswith("video/"):
        return MessageType.VIDEO
    return MessageType.FILE


def _extension_for(content_type: str, filename: str) -> str:
    suffix = Path(str(filename or "")).suffix
    if suffix:
        return suffix
    mapping = {
        "image/jpeg": ".jpg",
        "image/png": ".png",
        "image/gif": ".gif",
        "image/webp": ".webp",
        "audio/mpeg": ".mp3",
        "audio/ogg": ".ogg",
        "audio/wav": ".wav",
        "audio/aac": ".aac",
        "video/mp4": ".mp4",
        "application/pdf": ".pdf",
    }
    return mapping.get(str(content_type or "").lower(), ".bin")


def _send_timeout(attachment_count: int) -> float:
    """signal-cli uploads attachments serially inside the RPC; scale the timeout."""
    if attachment_count <= 0:
        return 30.0
    return max(60.0, 5.0 * attachment_count)


class SignalAdapter(ChannelAdapter):
    """signal-cli HTTP daemon adapter (SSE inbound, JSON-RPC outbound)."""

    name = "signal"
    max_message_length = MAX_MESSAGE_LENGTH
    max_attachment_bytes = MAX_ATTACHMENT_BYTES
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.rpc_url = str(config.get("rpc_url") or config.get("http_url") or "").rstrip("/")
        self.events_url = str(config.get("events_url") or "")
        self.account = str(config.get("account") or "")
        self.account_uuid = str(config.get("account_uuid") or "")
        self.group_allowlist = _as_set(config.get("group_allowlist"))
        self.allowed_senders = _as_set(config.get("allowed_senders"))
        self.group_authorized_senders = _as_set(
            config.get("group_authorized_senders")
            or config.get("authorized_group_members")
            or config.get("authorized_members")
        )
        self.attachment_dir = Path(config.get("attachment_dir") or _default_attachment_dir())
        self.max_message_length = max(
            1, int(config.get("max_message_length") or MAX_MESSAGE_LENGTH)
        )
        self.max_attachment_bytes = max(
            1, int(config.get("max_attachment_bytes") or MAX_ATTACHMENT_BYTES)
        )
        self.max_reply_messages = max(
            1, int(config.get("max_reply_messages") or MAX_REPLY_MESSAGES)
        )
        self._enable_events = bool(config.get("enable_events", True))
        self._injected_client = config.get("http_client")
        self._rpc: SignalRpcClient | None = None
        self._client: httpx.AsyncClient | None = None
        self._sse_task: asyncio.Task | None = None
        self._running = False
        self._sent_timestamps: OrderedDict[str, float] = OrderedDict()
        self._bucket = AttachmentTokenBucket(
            capacity=float(config.get("attachment_bucket_capacity") or DEFAULT_CAPACITY),
            refill_interval=float(
                config.get("attachment_refill_interval") or DEFAULT_REFILL_INTERVAL
            ),
        )
        self.stats: dict[str, int] = {
            "ignored_story": 0,
            "group_denied": 0,
            "self_echo": 0,
            "empty": 0,
            "attachment_denied": 0,
            "attachment_too_large": 0,
            "attachment_failed": 0,
            "inbound": 0,
        }

    # -- availability / lifecycle -------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        return True

    async def start(self) -> None:
        if not self.rpc_url:
            raise ChannelAdapterError("signal: rpc_url is required")
        if not self.account:
            raise ChannelAdapterError("signal: account is required")
        if self._running:
            return
        if self._injected_client is not None:
            self._client = self._injected_client
        else:
            self._client = httpx.AsyncClient()
        self._rpc = SignalRpcClient(
            self.rpc_url,
            events_url=self.events_url,
            account=self.account,
            client=self._client,
            timeout=float(self.config.get("rpc_timeout") or 30.0),
        )
        self._running = True
        if self._enable_events:
            self._sse_task = asyncio.create_task(self._sse_loop())
        logger.info("[signal] started (account=%s)", self.account)

    async def stop(self) -> None:
        self._running = False
        task, self._sse_task = self._sse_task, None
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True), timeout=5.0
                )
            except (TimeoutError, asyncio.CancelledError):
                logger.warning("[signal] SSE task did not stop cleanly")
        rpc, self._rpc = self._rpc, None
        if rpc is not None:
            await rpc.close()
        if self._injected_client is None and self._client is not None:
            await self._client.aclose()
        self._client = None
        logger.info("[signal] stopped")

    async def _sse_loop(self) -> None:
        assert self._rpc is not None
        try:
            async for envelope in self._rpc.events():
                if not self._running:
                    break
                try:
                    await self._handle_envelope(envelope)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("[signal] envelope handling failed", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("[signal] SSE loop stopped unexpectedly", exc_info=True)

    # -- inbound -------------------------------------------------------------

    @staticmethod
    def _envelope_body(raw: Mapping[str, Any]) -> dict[str, Any]:
        inner = raw.get("envelope")
        return dict(inner) if isinstance(inner, Mapping) else dict(raw)

    def _remember_sent_timestamp(self, timestamp: Any) -> None:
        key = str(timestamp or "")
        if not key:
            return
        self._sent_timestamps.pop(key, None)
        self._sent_timestamps[key] = 0.0
        while len(self._sent_timestamps) > MAX_SENT_TIMESTAMPS:
            self._sent_timestamps.popitem(last=False)

    def _consume_sent_timestamp(self, timestamp: Any) -> bool:
        """Pop a timestamp recorded for one of our sends (True = it is an echo)."""
        key = str(timestamp or "")
        if not key:
            return False
        return self._sent_timestamps.pop(key, None) is not None

    def _unwrap_sync_message(self, body: dict[str, Any]) -> dict[str, Any] | None:
        """Promote ``syncMessage.sentMessage`` to ``dataMessage`` (Note to Self too)."""
        sync = body.get("syncMessage")
        sent = sync.get("sentMessage") if isinstance(sync, Mapping) else None
        if not isinstance(sent, Mapping):
            return None
        destination = sent.get("destinationNumber") or sent.get("destination")
        group_id = (sent.get("groupInfo") or {}).get("groupId") if isinstance(
            sent.get("groupInfo"), Mapping
        ) else None
        # Timestamp identity is checked first: a sync echo can name any
        # destination, and a timestamp we recorded for our own send is
        # authoritative evidence that this is the same message coming back.
        if self._consume_sent_timestamp(sent.get("timestamp")):
            self.stats["self_echo"] += 1
            logger.debug("[signal] dropping echo of our own outbound message")
            return None
        if destination != self.account and not group_id:
            return None
        promoted = dict(body)
        promoted["dataMessage"] = dict(sent)
        promoted["_sync"] = True
        return promoted

    def _group_allowed(self, group_id: str) -> bool:
        if not group_id:
            return False
        if not self.group_allowlist:
            return False
        return "*" in self.group_allowlist or group_id in self.group_allowlist

    def _sender_authorized(self, sender: str) -> bool:
        """Attachment downloads are limited to explicitly authorized senders."""
        if sender and sender in self.group_authorized_senders:
            return True
        if not self.allowed_senders:
            return False
        return "*" in self.allowed_senders or sender in self.allowed_senders

    def _is_mentioned(self, text: str, mentions: list[Any]) -> bool:
        for mention in mentions:
            if not isinstance(mention, Mapping):
                continue
            if self.account and str(mention.get("number") or "") == self.account:
                return True
            if self.account_uuid and str(mention.get("uuid") or "") == self.account_uuid:
                return True
        if self.account and f"@{self.account}" in text:
            return True
        return False

    async def _handle_envelope(self, raw: Mapping[str, Any]) -> MessageEvent | None:
        """Normalize one signal-cli envelope and dispatch it (or drop it)."""
        if not isinstance(raw, Mapping):
            return None
        body = self._envelope_body(raw)
        # Stories are never conversation messages; drop them before any sync
        # promotion so a story can never be normalized into a dataMessage.
        if body.get("storyMessage"):
            self.stats["ignored_story"] += 1
            logger.debug("[signal] ignoring storyMessage")
            return None
        is_sync = "syncMessage" in body
        if is_sync:
            promoted = self._unwrap_sync_message(body)
            if promoted is None:
                return None
            body = promoted
        sender = (
            body.get("sourceNumber")
            or body.get("sourceUuid")
            or body.get("source")
            or ""
        )
        if not sender:
            self.stats["empty"] += 1
            return None
        if self.account and sender == self.account and not is_sync:
            self.stats["self_echo"] += 1
            logger.debug("[signal] dropping self-authored message")
            return None
        edits = body.get("editMessage")
        data = body.get("dataMessage")
        edited = False
        if not isinstance(data, Mapping):
            data = edits.get("dataMessage") if isinstance(edits, Mapping) else None
            edited = isinstance(data, Mapping)
        if not isinstance(data, Mapping):
            return None
        group_info = data.get("groupInfo") if isinstance(data.get("groupInfo"), Mapping) else {}
        group_id = str(group_info.get("groupId") or "")
        is_group = bool(group_id)
        if is_group and not self._group_allowed(group_id):
            self.stats["group_denied"] += 1
            logger.debug("[signal] group not in allowlist; dropping message")
            return None

        text = str(data.get("message") or "")
        mentions_raw = [item for item in (data.get("mentions") or []) if isinstance(item, Mapping)]
        if mentions_raw:
            text = _render_mentions(text, mentions_raw)
        is_mention = self._is_mentioned(text, mentions_raw)
        quote = data.get("quote") if isinstance(data.get("quote"), Mapping) else {}
        reply_to = str(quote.get("id") or "")

        chat_id = f"group:{group_id}" if is_group else sender
        timestamp = body.get("timestamp") or data.get("timestamp") or 0
        event_id = str(timestamp) or uuid.uuid4().hex
        attachments = await self._collect_attachments(
            data.get("attachments") or [], sender=sender, event_id=event_id
        )
        sticker = data.get("sticker")
        if isinstance(sticker, Mapping) and not attachments:
            attachments = [
                Attachment(
                    kind=MessageType.STICKER,
                    meta={"stickerId": sticker.get("stickerId"), "packId": sticker.get("packId")},
                )
            ]
        if not text.strip() and not attachments:
            self.stats["empty"] += 1
            return None

        try:
            ts_seconds = float(timestamp) / 1000.0 if timestamp else 0.0
        except (TypeError, ValueError):
            ts_seconds = 0.0
        event_raw: dict[str, Any] = {
            "envelope": body,
            "edited": edited,
            "quote": dict(quote) if quote else None,
            "timestamp_ms": timestamp,
        }
        event = MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id,
            chat_id=chat_id,
            sender_id=sender,
            kind=_message_kind(attachments),
            text=text,
            thread_id=reply_to if reply_to else "",
            sender_name=str(body.get("sourceName") or sender),
            is_group=is_group,
            is_mention=is_mention,
            mentions=list(
                dict.fromkeys(
                    str(item.get("number") or item.get("uuid") or "")
                    for item in mentions_raw
                    if item.get("number") or item.get("uuid")
                )
            ),
            reply_to_event_id=reply_to,
            attachments=attachments,
            ts=ts_seconds,
            raw=event_raw,
            **causality_fields(event_raw, self.name, event_id),
        )
        self.stats["inbound"] += 1
        logger.debug("[signal] inbound message in %s", chat_id)
        await self._dispatch(event)
        return event

    async def _collect_attachments(
        self, raw_attachments: Any, *, sender: str, event_id: str
    ) -> list[Attachment]:
        """Download attachments for an authorized sender; unsupported ones are skipped."""
        items = [item for item in (raw_attachments or []) if isinstance(item, Mapping)]
        if not items:
            return []
        if not self._sender_authorized(sender):
            self.stats["attachment_denied"] += 1
            logger.debug("[signal] attachments skipped for unauthorized sender")
            return []
        collected: list[Attachment] = []
        for item in items:
            attachment_id = str(item.get("id") or "")
            if not attachment_id:
                continue
            declared = item.get("size")
            try:
                declared_size = int(declared) if declared is not None else None
            except (TypeError, ValueError):
                declared_size = None
            if declared_size is not None and declared_size > self.max_attachment_bytes:
                self.stats["attachment_too_large"] += 1
                logger.warning(
                    "[signal] attachment %s exceeds %d bytes; skipping",
                    attachment_id,
                    self.max_attachment_bytes,
                )
                continue
            content_type = str(item.get("contentType") or "")
            filename = str(item.get("fileName") or "")
            try:
                payload = await self._fetch_attachment(attachment_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.stats["attachment_failed"] += 1
                logger.warning("[signal] attachment download failed", exc_info=True)
                continue
            if payload is None:
                continue
            if len(payload) > self.max_attachment_bytes:
                self.stats["attachment_too_large"] += 1
                logger.warning(
                    "[signal] attachment %s exceeded %d bytes while streaming; dropping",
                    attachment_id,
                    self.max_attachment_bytes,
                )
                continue
            extension = _extension_for(content_type, filename)
            safe_stem = _SAFE_NAME_RE.sub("_", attachment_id) or uuid.uuid4().hex
            self.attachment_dir.mkdir(parents=True, exist_ok=True)
            safe_event = _SAFE_NAME_RE.sub("_", event_id)
            target = self.attachment_dir / f"{safe_event}-{safe_stem}{extension}"
            atomic_write_bytes(target, payload)
            collected.append(
                Attachment(
                    kind=_content_type_kind(content_type),
                    url=(
                        f"{self._attachment_base()}/api/v1/attachments/"
                        f"{quote(attachment_id, safe='')}"
                    ),
                    local_path=str(target),
                    filename=filename or target.name,
                    mime_type=content_type,
                    size=len(payload),
                    meta={
                        "id": attachment_id,
                        "width": item.get("width"),
                        "height": item.get("height"),
                    },
                )
            )
        return collected

    def _attachment_base(self) -> str:
        if self._rpc is not None:
            return self._rpc.base_url
        base = self.rpc_url
        for suffix in ("/api/v1/rpc", "/api/v1/json-rpc", "/rpc"):
            if base.endswith(suffix):
                return base[: -len(suffix)]
        return base

    async def _fetch_attachment(self, attachment_id: str) -> bytes | None:
        """Stream one attachment from signal-cli, enforcing the size cap mid-stream."""
        client = self._client or (self._rpc.client if self._rpc is not None else None)
        if client is None:
            # Attachment retrieval may be exercised before start(); a lazily
            # created client keeps that path working and stop() closes it.
            self._client = httpx.AsyncClient(trust_env=False)
            client = self._client
        url = f"{self._attachment_base()}/api/v1/attachments/{quote(attachment_id, safe='')}"
        params = {"account": self.account} if self.account else None
        async with client.stream("GET", url, params=params, timeout=60.0) as response:
            response.raise_for_status()
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self.max_attachment_bytes:
                    return None
                chunks.append(chunk)
        return b"".join(chunks)

    # -- outbound ------------------------------------------------------------

    @classmethod
    def _split_signal_formatted_message(
        cls, plain_text: str, text_styles: object, max_length: int
    ) -> list[Any]:
        """Compatibility helper: ``(text, styles, limit)`` → localized chunks."""
        return split_signal_formatted(plain_text, max_length, text_styles)

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if self._rpc is None:
            return SendResult(ok=False, error="signal: transport not started")
        metadata = metadata or {}
        body = redact_for_egress(str(content or ""))
        if not body.strip():
            return SendResult(ok=True)
        plain, styles = markdown_to_signal(body)
        plan = plan_long_reply(plain, self.max_message_length, self.max_reply_messages)
        if plan.as_file and attachments is None:
            uploaded = await self.send_text_as_file(chat_id, body, reply_to=reply_to)
            if uploaded is not None:
                return uploaded
        chunks = split_signal_formatted(plain, self.max_message_length, styles)
        if not chunks:
            return SendResult(ok=True)
        attachment_paths = [
            str(item.local_path)
            for item in (attachments or [])
            if str(item.local_path or "")
        ]
        quote = self._quote_param(reply_to, metadata)
        first_id = ""
        for chunk in chunks:
            params = self._target_params(chat_id)
            params["message"] = chunk.text
            style_params = chunk.style_params()
            if len(style_params) == 1:
                params["textStyle"] = style_params[0]
            elif style_params:
                params["textStyles"] = style_params
            if quote and chunk.index == 1:
                params["quote"] = quote
            send_attachments = 0
            if attachment_paths and chunk.index == 1:
                params["attachments"] = attachment_paths
                send_attachments = len(attachment_paths)
            result = await self._send_once(params, attachment_count=send_attachments)
            if not result.ok:
                return result
            if not first_id:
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
        """Send the complete reply as one ``.txt`` attachment (None = fall back to chunks)."""
        payload = str(content or "").encode("utf-8")
        if len(payload) > self.max_attachment_bytes:
            logger.warning("[signal] reply too large for an attachment; using chunk list")
            return None
        self.attachment_dir.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            mode="wb", suffix=".txt", dir=self.attachment_dir, delete=False
        )
        path = Path(handle.name)
        try:
            handle.write(payload)
            handle.close()
            params = self._target_params(chat_id)
            params["message"] = "完整回复见附件（为避免截断，内容以文件发送）。"
            params["attachments"] = [str(path)]
            quote = self._quote_param(reply_to, metadata or {})
            if quote:
                params["quote"] = quote
            result = await self._send_once(params, attachment_count=1)
            return result if result.ok else None
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.debug("[signal] could not remove temporary reply file", exc_info=True)

    def _target_params(self, chat_id: str) -> dict[str, Any]:
        params: dict[str, Any] = {"account": self.account}
        if chat_id.startswith("group:"):
            params["groupId"] = chat_id[len("group:") :]
        else:
            params["recipient"] = [chat_id]
        return params

    @staticmethod
    def _quote_param(reply_to: str, metadata: Mapping[str, Any]) -> dict[str, Any] | None:
        if not reply_to:
            return None
        try:
            quote_id = int(str(reply_to).strip())
        except (TypeError, ValueError):
            return None
        quote: dict[str, Any] = {"id": quote_id}
        author = metadata.get("quote_author") or metadata.get("author")
        if author:
            quote["author"] = str(author)
        message = metadata.get("quote_message") or metadata.get("quoted_text")
        if message:
            quote["message"] = str(message)
        return quote

    async def _send_once(
        self, params: dict[str, Any], *, attachment_count: int
    ) -> SendResult:
        """One ``send`` RPC with attachment pacing and 429 recalibration."""
        assert self._rpc is not None
        if attachment_count > 0:
            try:
                await self._bucket.acquire(attachment_count)
            except ValueError as exc:
                return SendResult(ok=False, error=str(exc), retryable=False)
        try:
            result = await self._rpc.call(
                "send", params, timeout=_send_timeout(attachment_count)
            )
        except asyncio.CancelledError:
            raise
        except SignalRpcError as exc:
            error_payload = {
                "code": exc.code,
                "message": exc.message,
                "data": exc.data,
            }
            if exc.retry_after is not None or is_rate_limit_error(error_payload):
                self._bucket.feedback(exc.retry_after, attachment_count)
                logger.warning("[signal] send rate-limited; bucket recalibrated")
                return SendResult(ok=False, error=str(exc), retryable=True)
            logger.warning("[signal] send failed: %s", exc)
            retryable = exc.code in (-32000, 429) or exc.code == "NETWORK_FAILURE"
            return SendResult(ok=False, error=str(exc), retryable=bool(retryable))
        return self._validate_send_result(result)

    def _validate_send_result(self, result: Any) -> SendResult:
        entries = result.get("results") if isinstance(result, Mapping) else None
        for entry in entries if isinstance(entries, list) else ():
            if not isinstance(entry, Mapping):
                continue
            entry_type = str(entry.get("type") or "")
            if entry_type and entry_type != "SUCCESS":
                return SendResult(
                    ok=False,
                    error=f"signal send result: {entry_type}",
                    retryable=entry_type in _RETRYABLE_RESULT_TYPES,
                )
            if "success" in entry and not entry.get("success"):
                return SendResult(
                    ok=False,
                    error=str(entry.get("failure") or "recipient delivery failed"),
                    retryable=False,
                )
        timestamp = ""
        if isinstance(result, Mapping):
            timestamp = str(result.get("timestamp") or "")
            if not timestamp and isinstance(entries, list) and entries:
                first = entries[0]
                if isinstance(first, Mapping):
                    timestamp = str(first.get("timestamp") or "")
        if timestamp:
            self._remember_sent_timestamp(timestamp)
        return SendResult(ok=True, message_id=timestamp)


__all__ = [
    "MAX_ATTACHMENT_BYTES",
    "MAX_MESSAGE_LENGTH",
    "MAX_REPLY_MESSAGES",
    "SignalAdapter",
]
