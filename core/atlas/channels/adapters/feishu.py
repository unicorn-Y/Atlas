"""Feishu / Lark channel adapter — lark-oapi (lazy-loaded), WebSocket default.

Receive modes (``config["mode"]``):
* ``websocket`` (default): ``lark.ws.Client`` long connection with an
  ``EventDispatcherHandler`` registered for ``im.message.receive_v1`` — mirrors the
  hermes WS distribution path.
* ``webhook``: the gateway HTTP route hands payloads to :meth:`handle_webhook`
  (URL-verification challenge echo + optional ``encrypt`` decryption via
  ``encrypt_key``; requires ``verification_token`` or ``encrypt_key``, as in hermes).

Inbound ``im.message.receive_v1`` normalizes into :class:`MessageEvent`: text and
``post``/rich-text bodies flatten to plain text, images/files/audio/media become
:class:`Attachment` entries (media stays key-referenced; resource download is a
gateway-side concern), mention keys (``@_user_1``) resolve against the event's
mention list, ``root_id`` maps to ``reply_to_event_id`` and group chats set
``is_group``.

Outbound uses ``im/v1/messages`` (receive_id_type ``chat_id``) or the reply API when
``reply_to`` carries a message id. Content prefixes switch the msg_type:
``interactive:`` / ``post:`` / ``image:`` expect a JSON body after the prefix;
anything else sends as ``text``.

Credentials (config key first, then ``atlas.channel.feishu.*`` / env): ``app_id``,
``app_secret``; webhook mode adds ``verification_token`` / ``encrypt_key``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import time
import uuid
from collections.abc import Mapping
from typing import Any

from atlas.channels.adapters._vendor.credentials_bridge import get_channel_secret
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
from atlas.channels.topic_collaboration import get_topic_collaboration_engine, topic_key
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

_MAX_MESSAGE_LENGTH = 15_000
MAX_REPLY_MESSAGES = 6
DEFAULT_DOMAIN = "feishu"
LARK_DOMAIN = "lark"
FEISHU_API_BASE = "https://open.feishu.cn"
LARK_API_BASE = "https://open.larksuite.com"
PROVIDER_DOMAIN = {DEFAULT_DOMAIN: DEFAULT_DOMAIN, LARK_DOMAIN: LARK_DOMAIN}
STREAMING_CARD_TITLE = "Atlas"
_OUTBOUND_PREFIXES = {"interactive": "interactive:", "post": "post:", "image": "image:"}
# Feishu error codes the delivery queue may retry (transient server-side conditions).
_RETRYABLE_CODES = {99991400, 99991401, 99991402}

#: Event-callback signature headers (``X-Lark-Signature`` etc.).
LARK_SIGNATURE_HEADER = "x-lark-signature"
LARK_TIMESTAMP_HEADER = "x-lark-request-timestamp"
LARK_NONCE_HEADER = "x-lark-request-nonce"
LARK_SIGNATURE_TOLERANCE_SECONDS = 300.0


def verify_lark_signature(
    encrypt_key: str,
    timestamp: str,
    nonce: str,
    body: bytes | str,
    signature: str,
    *,
    now: float | None = None,
    tolerance: float = LARK_SIGNATURE_TOLERANCE_SECONDS,
) -> bool:
    """Validate Feishu/Lark's HTTP event signature.

    ``signature = sha256(timestamp + nonce + encrypt_key + raw_body)`` (hex).
    The request timestamp must be inside *tolerance* so a captured delivery
    cannot be replayed.  Webhook mode is the only HTTP-shaped Feishu ingress in
    this adapter; the default WebSocket mode is authenticated by the SDK.
    """
    if not encrypt_key or not timestamp or not signature:
        return False
    try:
        stamp = float(str(timestamp).strip())
    except (TypeError, ValueError):
        return False
    if stamp > 10_000_000_000:  # milliseconds
        stamp /= 1000.0
    current = time.time() if now is None else float(now)
    if abs(current - stamp) > float(tolerance):
        return False
    raw = body if isinstance(body, bytes) else str(body).encode("utf-8")
    expected = hashlib.sha256(
        str(timestamp).encode("utf-8")
        + str(nonce or "").encode("utf-8")
        + str(encrypt_key).encode("utf-8")
        + raw
    ).hexdigest()
    try:
        return hmac.compare_digest(expected, str(signature).strip().lower())
    except (TypeError, ValueError):
        return False


def _get(obj: Any, *path: str) -> Any:
    """Defensive attribute/item traversal (SDK objects and webhook dicts both work)."""
    current = obj
    for key in path:
        if current is None:
            return None
        if isinstance(current, dict):
            current = current.get(key)
        else:
            current = getattr(current, key, None)
    return current


def _flatten_post(content: dict[str, Any]) -> str:
    """Feishu ``post``/``rich_text`` JSON → plain text (hermes parity: paragraphs join
    text/a/at runs with newlines; ``@_user_i`` placeholders resolve later)."""
    lines: list[str] = []
    for block in content.get("content") or []:
        if not isinstance(block, list):
            continue
        parts: list[str] = []
        for el in block:
            if not isinstance(el, dict):
                continue
            tag = el.get("tag")
            if tag == "text":
                parts.append(str(el.get("text") or ""))
            elif tag == "a":
                parts.append(str(el.get("text") or el.get("href") or ""))
            elif tag == "at":
                parts.append(f"@{el.get('user_name') or el.get('user_id') or ''}".strip())
        lines.append("".join(parts))
    text = "\n".join(line for line in lines)
    title = str(content.get("title") or "")
    if title and text:
        return f"{title}\n{text}"
    return text or title


def _post_attachments(content: dict[str, Any]) -> list[Attachment]:
    """Extract files and media embedded in Feishu post/rich_text bodies."""
    found: list[Attachment] = []
    for value in content.get("files") or []:
        if not isinstance(value, dict):
            continue
        found.append(Attachment(kind=MessageType.FILE,
            filename=str(value.get("name") or value.get("file_name") or ""),
            meta={key: value.get(key) for key in ("file_key", "image_key", "media_key", "file_token") if value.get(key)}))
    for block in content.get("content") or []:
        if not isinstance(block, list):
            continue
        for element in block:
            if not isinstance(element, dict):
                continue
            tag = str(element.get("tag") or "")
            if tag not in {"img", "image", "file", "media", "audio", "video"}:
                continue
            raw = element.get(tag) if isinstance(element.get(tag), dict) else element
            kind = MessageType.IMAGE if tag in {"img", "image"} else (
                MessageType.AUDIO if tag == "audio" else MessageType.VIDEO if tag in {"media", "video"} else MessageType.FILE)
            metadata = {key: raw.get(key) for key in ("file_key", "image_key", "media_key", "file_token", "token") if raw.get(key)}
            if metadata:
                found.append(Attachment(kind=kind,
                    filename=str(raw.get("file_name") or raw.get("name") or ""), meta=metadata))
    return found


def build_streaming_card(
    text: str, *, sequence: int = 1, done: bool = False, title: str = STREAMING_CARD_TITLE,
) -> dict[str, Any]:
    """Feishu/Lark Card JSON 2.0 streaming card body (ZCode parity).

    ``config.streaming_mode`` makes the client animate updates; the status
    element tells the reader whether the run is still producing output.  Tool
    calls are folded into a summary line by the reply controller, never listed
    individually here.
    """
    body = str(text or "")
    status = "✅ 已完成" if done else "⏳ 生成中…"
    return {
        "schema": "2.0",
        "config": {
            "streaming_mode": True,
            "update_multi": True,
        },
        "header": {
            "title": {"tag": "plain_text", "content": str(title or STREAMING_CARD_TITLE)},
        },
        "body": {
            "elements": [
                {"tag": "markdown", "content": body or " "},
                {"tag": "markdown", "content": status},
            ],
        },
        "_atlas": {"sequence": int(sequence), "done": bool(done)},
    }


def provider_domain(provider: str, domain: str = "") -> str:
    """``feishu``/``lark`` provider → API domain (invalid combinations rejected)."""
    name = str(provider or "").strip().lower()
    wanted = str(domain or "").strip().lower()
    if name == LARK_DOMAIN:
        if wanted and wanted != LARK_DOMAIN:
            raise ValueError("lark provider 只支持 lark 域名")
        return LARK_DOMAIN
    if name == DEFAULT_DOMAIN:
        if wanted and wanted not in (DEFAULT_DOMAIN, LARK_DOMAIN):
            raise ValueError(f"未知飞书域名: {wanted}")
        return wanted or DEFAULT_DOMAIN
    if wanted in (DEFAULT_DOMAIN, LARK_DOMAIN):
        return wanted
    return DEFAULT_DOMAIN


class FeishuAdapter(ChannelAdapter):
    """lark-oapi adapter. SDK imported lazily; see :meth:`is_available`."""

    name = "feishu"
    default_domain = DEFAULT_DOMAIN
    max_message_length = _MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    @classmethod
    def capabilities(cls) -> dict[str, Any]:
        return {
            "inbound": True, "outbound": True, "attachments": True,
            "groups": True, "mentions": True,
            "reply_granularity": [
                "assistantChanges", "assistantToolcallsChanges",
                "summaryChanges", "streamingCard",
            ],
            "threads": True,
            "streaming_cards": True, "registration": "feishu_app_qr",
            "domains": [DEFAULT_DOMAIN, LARK_DOMAIN],
            "streaming": "card_2_0",
            "chunking": "markdown_plan",
            "max_message_length": _MAX_MESSAGE_LENGTH,
            "max_reply_messages": MAX_REPLY_MESSAGES,
        }

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self._credentials = config.get("credentials")
        self._mode = str(config.get("mode") or "websocket").strip().lower()
        self.domain = provider_domain(self.name, config.get("domain"))
        self._app_id = str(config.get("app_id") or self._secret("app_id") or "")
        self._app_secret = str(config.get("app_secret") or self._secret("app_secret") or "")
        self._verification_token = str(
            config.get("verification_token") or self._secret("verification_token") or "")
        self._encrypt_key = str(config.get("encrypt_key") or self._secret("encrypt_key") or "")
        self._bot_open_id = str(config.get("bot_open_id") or self._secret("bot_open_id") or "")
        self._topic_collaboration = bool(config.get("topic_collaboration", False))
        self._client: Any = None
        self._lark: Any = None
        self._ws_client: Any = None
        self._ws_task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._running = False
        self._stream_sequence = 0

    def _secret(self, field: str) -> str | None:
        store = self.config.get("credentials")
        if store is not None and hasattr(store, "get"):
            try:
                value = store.get(self.name, field)
                if value:
                    return value
            except Exception:
                logger.exception("Feishu credential lookup failed")
        return get_channel_secret(self.name, field)

    def _apply_domain(self, lark: Any, builder: Any) -> Any:
        """Apply the Feishu vs Lark tenant domain when the SDK supports it.

        lark-oapi versions differ: newer builders accept ``.domain(...)`` with a
        ``Domain`` enum, older ones default to Feishu.  A missing setter is not
        fatal — the adapter still constructs the client.
        """
        setter = getattr(builder, "domain", None)
        if not callable(setter):
            return builder
        if self.domain == DEFAULT_DOMAIN:
            candidates = [getattr(getattr(lark, "Domain", None), "Feishu", None),
                          getattr(getattr(lark, "Domain", None), "FEISHU", None),
                          FEISHU_API_BASE]
        else:
            candidates = [getattr(getattr(lark, "Domain", None), "Lark", None),
                          getattr(getattr(lark, "Domain", None), "LARK", None),
                          LARK_API_BASE]
        value = next((candidate for candidate in candidates if candidate), None)
        if value is None:
            return builder
        try:
            return setter(value)
        except (TypeError, ValueError):
            logger.debug("[%s] SDK rejected domain %r", self.name, value, exc_info=True)
            return builder

    # -- availability / lifecycle ------------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        try:
            import lark_oapi as _lark_oapi  # noqa: F401
        except ImportError:
            return False
        return _lark_oapi.__name__ == "lark_oapi"

    async def start(self) -> None:
        if not self.is_available():
            raise ChannelAdapterError("sdk not installed: lark-oapi")
        if not self._app_id or not self._app_secret:
            raise ChannelAdapterError(f"{self.name}: app_id and app_secret are required")
        if self._mode not in ("websocket", "webhook"):
            raise ChannelAdapterError(
                f"{self.name}: unsupported mode {self._mode!r} (websocket|webhook)")
        if self._mode == "webhook" and not (self._verification_token or self._encrypt_key):
            raise ChannelAdapterError(
                f"{self.name}: webhook mode requires verification_token or encrypt_key")
        import lark_oapi as lark

        self._lark = lark
        self._loop = asyncio.get_running_loop()
        builder = lark.Client.builder().app_id(self._app_id).app_secret(self._app_secret)
        self._client = self._apply_domain(lark, builder).build()
        self._running = True
        if self._mode == "websocket":
            handler = self._build_event_handler(lark)
            self._ws_client = lark.ws.Client(
                self._app_id, self._app_secret, event_handler=handler,
                log_level=getattr(lark, "LogLevel", None) and lark.LogLevel.INFO)
            self._ws_task = asyncio.create_task(self._run_websocket())
        # webhook mode: ingress flows through handle_webhook() from the gateway route.
        logger.info("[feishu] started in %s mode (account=%s)", self._mode, self.account_id())

    async def stop(self) -> None:
        self._running = False
        ws, self._ws_client = self._ws_client, None
        # Best-effort close for SDKs exposing one; real lark ws threads are torn down by
        # the integration wave's supervisor (hermes parity: send a CLOSE frame first).
        if ws is not None and callable(getattr(ws, "close", None)):
            try:
                await asyncio.to_thread(ws.close)
            except Exception:
                logger.debug("[feishu] ws close failed", exc_info=True)
        task, self._ws_task = self._ws_task, None
        if task is not None:
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                logger.debug("[feishu] ws task did not exit cleanly")
        self._client = None

    async def _run_websocket(self) -> None:
        """Drive the SDK's blocking ``start()`` off-loop; restart with a short backoff
        (the SDK auto-reconnects internally; this guards a dead ``start()`` return)."""
        while self._running and self._ws_client is not None:
            try:
                await asyncio.to_thread(self._ws_client.start)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[feishu] websocket client error: %s", exc, exc_info=True)
            if not self._running:
                return
            await asyncio.sleep(5)

    def _build_event_handler(self, lark: Any) -> Any:
        builder = lark.EventDispatcherHandler.builder(self._encrypt_key, self._verification_token)
        builder.register_p2_im_message_receive_v1(self._on_message_event)
        return builder.build()

    # -- inbound ------------------------------------------------------------------

    def _on_message_event(self, data: Any) -> None:
        """WS-thread callback: normalize then marshal onto the adapter loop."""
        event = self._normalize_event(data)
        if event is None or self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._safe_dispatch(event), self._loop)

    async def _safe_dispatch(self, event: MessageEvent) -> None:
        try:
            await self._dispatch(event)
        except Exception:
            logger.exception("[feishu] dispatcher failed for event %s", event.event_id)

    async def handle_webhook(
        self,
        payload: dict[str, Any],
        headers: Mapping[str, Any] | None = None,
        *,
        raw_body: bytes | str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Webhook-mode ingress for the gateway route (``/api/channels/feishu/inbound``).

        Answers Feishu's ``url_verification`` handshake (``{"challenge": ...}``; the
        encrypted variant is decrypted with ``encrypt_key``), otherwise normalizes the
        event and dispatches it. Returns the JSON response body (or ``None``).

        When *headers* are supplied (an HTTP route), the Lark signature headers and the
        raw request body are required and verified against the request timestamp; a
        stale, unsigned or unverifiable delivery raises :class:`ChannelAdapterError`
        so the route answers 401.
        """
        if not isinstance(payload, dict):
            return None
        if headers is not None:
            self._verify_request_signature(headers, raw_body, now=now)
        if payload.get("type") == "url_verification":
            challenge = str(payload.get("challenge") or "")
            encrypt = payload.get("encrypt")
            if encrypt and self._encrypt_key:
                try:
                    decrypted = json.loads(self._decrypt_event(str(encrypt)))
                    challenge = str(decrypted.get("challenge") or challenge)
                except Exception:
                    logger.warning("[feishu] url_verification decrypt failed", exc_info=True)
                    return {"challenge": ""}
            return {"challenge": challenge}
        if payload.get("encrypt") and self._encrypt_key:
            try:
                payload = json.loads(self._decrypt_event(str(payload["encrypt"])))
            except Exception:
                logger.warning("[feishu] event decrypt failed", exc_info=True)
                return None
        event = self._normalize_event(payload)
        if event is not None:
            await self._safe_dispatch(event)
        return None

    def _verify_request_signature(
        self,
        headers: Mapping[str, Any],
        raw_body: bytes | str | None,
        *,
        now: float | None = None,
    ) -> None:
        """Fail-closed signature check for an HTTP event delivery."""
        values: dict[str, str] = {}
        for key, value in headers.items():
            values[str(key).lower()] = str(value)
        if not self._encrypt_key:
            raise ChannelAdapterError(
                "feishu: webhook signature validation requires encrypt_key")
        if raw_body is None:
            raise ChannelAdapterError(
                "feishu: raw request body is required for signature validation")
        if not verify_lark_signature(
            self._encrypt_key,
            values.get(LARK_TIMESTAMP_HEADER, ""),
            values.get(LARK_NONCE_HEADER, ""),
            raw_body,
            values.get(LARK_SIGNATURE_HEADER, ""),
            now=now,
        ):
            raise ChannelAdapterError("feishu: webhook signature invalid or expired")

    def _decrypt_event(self, encrypt: str) -> str:
        """Feishu event decryption: AES-256-CBC, key = SHA-256(encrypt_key), base64 body,
        16-byte random IV prefix, PKCS7 padding (documented Feishu event scheme)."""
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        key = hashlib.sha256(self._encrypt_key.encode("utf-8")).digest()
        raw = base64.b64decode(encrypt)
        cipher = Cipher(algorithms.AES(key), modes.CBC(raw[:16]), backend=default_backend())
        decryptor = cipher.decryptor()
        padded = decryptor.update(raw[16:]) + decryptor.finalize()
        pad = padded[-1]
        if pad < 1 or pad > 32 or padded[-pad:] != bytes([pad]) * pad:
            raise ChannelAdapterError("feishu: invalid event padding")
        return padded[:-pad].decode("utf-8")

    def _normalize_event(self, data: Any) -> MessageEvent | None:
        message = _get(data, "event", "message")
        if message is None:
            return None
        header = _get(data, "header") or {}
        sender = _get(data, "event", "sender") or {}
        sender_type = str(_get(sender, "sender_type") or "user")

        try:
            content = json.loads(str(_get(message, "content") or "{}"))
            if not isinstance(content, dict):
                content = {"text": str(_get(message, "content") or "")}
        except (TypeError, ValueError):
            content = {"text": str(_get(message, "content") or "")}
        mtype = str(_get(message, "message_type") or "text")

        mentions = [m for m in (_get(message, "mentions") or []) if isinstance(m, dict)]
        chat_type = str(_get(message, "chat_type") or "p2p")
        native_thread_id = str(_get(message, "thread_id") or _get(message, "root_id") or "")
        sender_open_id = str(_get(sender, "sender_id", "open_id") or _get(sender, "sender_id", "user_id") or "")
        # Accept collaborator bots in an explicit group topic, while still suppressing
        # this adapter's own echoes so one bot cannot loop on its reply.
        if sender_type != "user" and not (
            chat_type == "group" and (native_thread_id or mentions)
            and not (self._bot_open_id and sender_open_id == self._bot_open_id)
        ):
            return None
        mention_map: dict[str, str] = {}
        for mention in mentions:
            key = str(mention.get("key") or "")
            if key:
                mention_map[key] = str(
                    mention.get("name") or mention.get("id", {}).get("user_id") or key)

        text = ""
        kind = MessageType.TEXT
        attachments: list[Attachment] = []
        if mtype in ("text", "post", "rich_text"):
            text = str(content.get("text") or "") if mtype == "text" else _flatten_post(content)
            if mtype in ("post", "rich_text"):
                attachments.extend(_post_attachments(content))
        elif mtype == "image":
            kind = MessageType.IMAGE
            attachments.append(Attachment(
                kind=kind, meta={"image_key": str(content.get("image_key") or "")}))
        elif mtype == "file":
            kind = MessageType.FILE
            attachments.append(Attachment(
                kind=kind,
                filename=str(content.get("file_name") or ""),
                meta={"file_key": str(content.get("file_key") or "")}))
        elif mtype == "audio":
            kind = MessageType.AUDIO
            attachments.append(Attachment(
                kind=kind, meta={"file_key": str(content.get("file_key") or ""),
                                 "duration_ms": content.get("duration")}))
        elif mtype == "media":
            kind = MessageType.VIDEO
            attachments.append(Attachment(
                kind=kind, filename=str(content.get("file_name") or ""),
                meta={"file_key": str(content.get("file_key") or ""),
                      "image_key": str(content.get("image_key") or "")}))
        elif mtype == "sticker":
            kind = MessageType.STICKER
            attachments.append(Attachment(
                kind=kind, meta={"file_key": str(content.get("file_key") or "")}))
        else:
            text = str(content.get("text") or json.dumps(content, ensure_ascii=False))

        for key, name in mention_map.items():
            if key in text:
                text = text.replace(key, f"@{name}")
        # Mention gating info only — the gateway's gating module owns policy.
        if self._bot_open_id:
            is_mention = any(
                self._bot_open_id in json.dumps(m.get("id") or {}, ensure_ascii=False)
                for m in mentions)
        else:
            is_mention = bool(mentions)

        root_id = str(_get(message, "root_id") or "")
        event_id = str(_get(header, "event_id") or _get(message, "message_id") or "")
        create_time = str(_get(header, "create_time") or "0")
        try:
            ts = float(create_time) / 1000.0 if create_time else 0.0
        except ValueError:
            ts = 0.0
        sender_id = sender_open_id
        event_raw = {"message": message if isinstance(message, dict) else str(message)}
        event_id_value = event_id or str(_get(message, "message_id") or "")
        event = MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id_value,
            chat_id=str(_get(message, "chat_id") or ""),
            sender_id=sender_id,
            sender_is_bot=sender_type in {"app", "bot"},
            kind=kind if (attachments or not text) else MessageType.TEXT,
            text=text,
            thread_id=native_thread_id,
            sender_name=str(_get(sender, "name") or _get(sender, "sender_name") or ""),
            is_group=chat_type == "group",
            is_mention=is_mention,
            mentions=list(dict.fromkeys(
                value for mention in mentions for value in (
                    str((mention.get("id") or {}).get("user_id") or ""),
                    str((mention.get("id") or {}).get("open_id") or ""),
                    str(mention.get("name") or "").lstrip("@"),
                ) if value
            )),
            reply_to_event_id=root_id,
            attachments=attachments,
            ts=ts,
            raw=event_raw,
            **causality_fields(event_raw, self.name, event_id_value),
        )
        if event.is_group and self._topic_collaboration:
            key = topic_key(event.channel, event.account, event.chat_id, event.thread_id)
            collaboration = get_topic_collaboration_engine()
            collaboration.record_message(key, {
                "event_id": event.event_id, "ts": event.ts, "sender_id": event.sender_id,
                "sender_name": event.sender_name, "text": event.text,
                "reply_to_event_id": event.reply_to_event_id,
                "attachments": [{"kind": item.kind.value, "filename": item.filename,
                                 "meta": dict(item.meta)} for item in event.attachments],
            })
            for attachment in event.attachments:
                resource_id = str(attachment.meta.get("file_key") or attachment.meta.get("image_key") or
                                  attachment.meta.get("media_key") or attachment.meta.get("file_token") or "")
                if resource_id:
                    collaboration.index_resource(key, resource_id, {
                        "message_id": event.event_id, "resource_id": resource_id,
                        "kind": attachment.kind.value, "filename": attachment.filename,
                        "meta": dict(attachment.meta),
                    })
        return event

    async def download_inbound_audio(self, event: MessageEvent, attachment: Attachment) -> bytes:
        """Download one received voice resource through Feishu's authenticated SDK."""
        if self._client is None:
            raise ValueError("飞书客户端尚未连接")
        message_id = str(_get(event.raw.get("message") or {}, "message_id") or event.event_id)
        file_key = str(attachment.meta.get("file_key") or "")
        if not message_id or not file_key:
            raise ValueError("飞书语音缺少 message_id 或 file_key")

        def _download() -> bytes:
            from lark_oapi.api.im.v1 import GetMessageResourceRequest

            request = (GetMessageResourceRequest.builder().message_id(message_id)
                       .file_key(file_key).type("file").build())
            response = self._client.im.v1.message_resource.get(request)
            if not response.success():
                raise ValueError(f"飞书资源下载失败，API code={response.code}")
            data = response.file
            if hasattr(data, "read"):
                data = data.read(25 * 1024 * 1024 + 1)
            if not isinstance(data, bytes):
                data = bytes(data or b"")
            if len(data) > 25 * 1024 * 1024:
                raise ValueError("飞书音频附件超过 25 MiB 限制")
            return data

        try:
            return await asyncio.to_thread(_download)
        except ValueError:
            raise
        except Exception as exc:
            # SDK exceptions may include request headers or signed URL details.
            raise ValueError(f"飞书音频下载失败：{type(exc).__name__}") from exc

    # -- outbound -----------------------------------------------------------------

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str = "",
        attachments: list[Attachment] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        if self._client is None or self._lark is None:
            return SendResult(ok=False, error="not connected")
        body = redact_for_egress(str(content or ""))
        if body.startswith(tuple(_OUTBOUND_PREFIXES.values())) \
                and len(body) <= self.max_message_length:
            # Enhanced (interactive/post/image) bodies are structured JSON: valid
            # only whole, so an oversized one is delivered as plain text instead.
            msg_type, body_obj = self._build_outbound(body)
            return await self._post_message(
                chat_id, msg_type, body_obj, reply_to=reply_to)
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        if plan.as_file:
            uploaded = await self.send_text_as_file(chat_id, body, reply_to=reply_to)
            if uploaded is not None:
                return uploaded
        first_id = ""
        pieces = plan.messages or [""]
        for index, piece in enumerate(pieces):
            result = await self._post_message(
                chat_id, "text", {"text": piece},
                reply_to=reply_to if index == 0 else "")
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
        """lark-oapi's bundled ``im.v1`` client exposes no file-upload resource in
        this tree, so an over-cap reply is delivered as the complete chunk list;
        nothing is ever truncated."""
        return None

    async def _post_message(
        self,
        chat_id: str,
        msg_type: str,
        body_obj: dict[str, Any],
        *,
        reply_to: str = "",
    ) -> SendResult:
        content_json = json.dumps(body_obj, ensure_ascii=False)
        lark = self._lark
        try:
            if reply_to:
                body = lark.im.v1.ReplyMessageRequestBody.builder() \
                    .content(content_json).msg_type(msg_type).build()
                request = lark.im.v1.ReplyMessageRequest.builder() \
                    .message_id(reply_to).request_body(body).build()
                response = await asyncio.to_thread(self._client.im.v1.message.reply, request)
            else:
                body = lark.im.v1.CreateMessageRequestBody.builder() \
                    .receive_id(chat_id).msg_type(msg_type).content(content_json) \
                    .uuid(uuid.uuid4().hex).build()
                request = lark.im.v1.CreateMessageRequest.builder() \
                    .receive_id_type("chat_id").request_body(body).build()
                response = await asyncio.to_thread(self._client.im.v1.message.create, request)
        except Exception as exc:
            logger.exception("Feishu message send failed")
            return SendResult(ok=False, error=str(exc), retryable=True)
        if not self._response_succeeded(response):
            code = int(getattr(response, "code", 0) or 0)
            return SendResult(
                ok=False, error=f"feishu api error {code}: {getattr(response, 'msg', '')}",
                retryable=code in _RETRYABLE_CODES)
        message_id = str(_get(getattr(response, "data", None), "message_id") or "")
        return SendResult(ok=True, message_id=message_id)

    def _next_sequence(self) -> int:
        self._stream_sequence += 1
        return self._stream_sequence

    async def send_streaming_card(
        self,
        chat_id: str,
        text: str,
        *,
        reply_to: str = "",
        title: str = STREAMING_CARD_TITLE,
        done: bool = False,
    ) -> SendResult:
        """Create one Card JSON 2.0 streaming card (Feishu/Lark only)."""
        if self._client is None or self._lark is None:
            return SendResult(ok=False, error="not connected")
        card = build_streaming_card(
            redact_for_egress(str(text or "")),
            sequence=self._next_sequence(), done=done, title=title,
        )
        return await self._post_message(chat_id, "interactive", card, reply_to=reply_to)

    async def update_streaming_card(
        self,
        chat_id: str,
        message_id: str,
        text: str,
        *,
        reply_to: str = "",
        title: str = STREAMING_CARD_TITLE,
        done: bool = False,
    ) -> SendResult:
        """Patch an existing streaming card; a SDK without patch support sends a
        fresh complete card so the reply is never lost."""
        if self._client is None or self._lark is None:
            return SendResult(ok=False, error="not connected")
        card = build_streaming_card(
            redact_for_egress(str(text or "")),
            sequence=self._next_sequence(), done=done, title=title,
        )
        content_json = json.dumps(card, ensure_ascii=False)
        try:
            response = await asyncio.to_thread(
                self._patch_card_message, self._lark, str(message_id), content_json,
            )
        except Exception as exc:  # noqa: BLE001 — fall back to a fresh card
            logger.warning("[%s] streaming card patch failed: %s", self.name, exc)
            response = None
        if response is None:
            return await self.send_streaming_card(
                chat_id, text, reply_to=reply_to, title=title, done=done)
        if not self._response_succeeded(response):
            code = int(getattr(response, "code", 0) or 0)
            return SendResult(
                ok=False, error=f"{self.name} card patch error {code}: {getattr(response, 'msg', '')}",
                retryable=code in _RETRYABLE_CODES,
            )
        return SendResult(ok=True, message_id=str(message_id))

    def _patch_card_message(self, lark: Any, message_id: str, content_json: str) -> Any:
        """Patch a card message across lark-oapi versions (``None`` = unsupported)."""
        message = self._client.im.v1.message
        patch = getattr(message, "patch", None)
        request_cls = getattr(lark.im.v1, "PatchMessageRequest", None)
        body_cls = getattr(lark.im.v1, "PatchMessageRequestBody", None)
        if callable(patch) and request_cls is not None and body_cls is not None:
            body = body_cls.builder().content(content_json).build()
            request = request_cls.builder().message_id(message_id).request_body(body).build()
            return patch(request)
        update = getattr(message, "update", None)
        update_request_cls = getattr(lark.im.v1, "UpdateMessageRequest", None)
        if callable(update) and update_request_cls is not None:
            body_cls = getattr(lark.im.v1, "UpdateMessageRequestBody", None)
            request = update_request_cls.builder().message_id(message_id)
            if body_cls is not None:
                request = request.request_body(body_cls.builder().content(content_json).build())
            return update(request.build())
        return None

    def _build_outbound(self, content: str) -> tuple[str, dict[str, Any]]:
        """``interactive:/post:/image:`` prefixes carry a JSON body; plain content sends
        as text. A malformed enhanced body falls back to text (never lose a message)."""
        for msg_type, prefix in _OUTBOUND_PREFIXES.items():
            if content.startswith(prefix):
                try:
                    parsed = json.loads(content[len(prefix):])
                    if isinstance(parsed, dict):
                        if msg_type == "image":
                            return msg_type, {"image_key": str(parsed.get("image_key") or "")}
                        return msg_type, parsed
                except (TypeError, ValueError):
                    break
        return "text", {"text": content}

    @staticmethod
    def _response_succeeded(response: Any) -> bool:
        success = getattr(response, "success", None)
        if callable(success):
            try:
                return bool(success())
            except Exception:
                logger.exception("Feishu response status check failed")
                return False
        return bool(response)

    # -- metadata -----------------------------------------------------------------

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        if self._client is None or self._lark is None:
            return {}
        try:
            request = self._lark.im.v1.GetChatRequest.builder().chat_id(chat_id).build()
            response = await asyncio.to_thread(self._client.im.v1.chat.get, request)
            if not self._response_succeeded(response):
                return {}
            data = getattr(response, "data", None)
            return {"name": str(_get(data, "name") or chat_id), "type": "group"}
        except Exception:
            logger.debug("[feishu] get_chat_info failed for %s", chat_id, exc_info=True)
            return {}


class LarkAdapter(FeishuAdapter):
    """Lark international tenant adapter (independent provider + credentials).

    Feishu and Lark share the lark-oapi wire protocol but use different tenant
    domains and independent credentials.  ZCode registers them as separate
    providers (``feishu`` / ``lark``); Atlas mirrors that split while sharing
    the transport implementation.
    """

    name = "lark"
    default_domain = LARK_DOMAIN

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        merged = dict(config or {})
        merged.setdefault("domain", LARK_DOMAIN)
        merged.setdefault("provider", LARK_DOMAIN)
        super().__init__(merged, dispatcher)


__all__ = [
    "DEFAULT_DOMAIN",
    "FEISHU_API_BASE",
    "LARK_API_BASE",
    "LARK_DOMAIN",
    "LARK_SIGNATURE_HEADER",
    "LARK_SIGNATURE_TOLERANCE_SECONDS",
    "LarkAdapter",
    "FeishuAdapter",
    "MAX_REPLY_MESSAGES",
    "STREAMING_CARD_TITLE",
    "build_streaming_card",
    "provider_domain",
    "verify_lark_signature",
]
