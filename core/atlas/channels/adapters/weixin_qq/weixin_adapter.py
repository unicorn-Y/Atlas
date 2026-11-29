"""Weixin (WeChat official-account / customer-service) channel adapter.

The transport is the most portable WeChat surface: HTTP callbacks for inbound
and the ``message/custom/send`` customer-service API for outbound.

Inbound
    ``GET``  URL verification (``signature``/``timestamp``/``nonce``; the
             ``echostr`` is echoed, decrypted first when
             ``encoding_aes_key`` is configured) — :meth:`WeixinAdapter.handle_verify`.
    ``POST`` callback XML or JSON (``MsgId`` dedupe, ``MsgType``
             text/image/voice/file, group + ``@`` mention detection) —
             :meth:`WeixinAdapter.handle_webhook`, which acks ``success``
             immediately because the actual reply is a proactive send.

Outbound
    ``redact_for_egress`` → plan → **UTF-8 byte** chunks (each ≤
    ``max_message_length`` bytes, usually 2048, never split inside a
    multi-byte character — WeChat silently drops everything past the cap) →
    ``POST {api_base}/cgi-bin/message/custom/send`` with a cached
    ``access_token`` that is refreshed once when WeChat rejects it.

Dependencies: ``httpx``; the optional AES envelope uses the vendored
``WXBizMsgCrypt`` (``cryptography``).  ``access_token`` never leaves the
process (only the query string of the proxied request).
"""

from __future__ import annotations

import hmac
import logging
import time
from typing import Any
from xml.etree import ElementTree as ET

from atlas.channels.adapters._vendor.wecom_crypto import WeComCryptoError, WXBizMsgCrypt
from atlas.channels.adapters.weixin_qq.common import (
    BoundedDedup,
    extract_mentions,
    header_value,
    json_loads_object,
    parse_timestamp,
    sha1_signature,
    split_utf8_chunks,
    utf8_len,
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

DEFAULT_API_BASE = "https://api.weixin.qq.com"
DEFAULT_MAX_MESSAGE_LENGTH = 2_048  # bytes (customer-service text cap)
MAX_REPLY_MESSAGES = 6
ACCESS_TOKEN_TTL_SECONDS = 7200
MESSAGE_DEDUP_TTL_SECONDS = 300
_TOKEN_RETRY_CODES = frozenset({40001, 40014, 42001})
_RETRYABLE_ERRCODES = frozenset({-1, 45009})
_SEND_PATH = "/cgi-bin/message/custom/send"
_TOKEN_PATH = "/cgi-bin/token"

_MSG_TYPES = {
    "text": MessageType.TEXT,
    "image": MessageType.IMAGE,
    "voice": MessageType.AUDIO,
    "video": MessageType.VIDEO,
    "file": MessageType.FILE,
    "link": MessageType.TEXT,
    "location": MessageType.TEXT,
    "event": MessageType.SYSTEM,
}


def _parse_xml(xml_text: str) -> ET.Element:
    """Untrusted pre-auth XML: defusedxml when present, stdlib otherwise."""
    try:
        import defusedxml.ElementTree

        return defusedxml.ElementTree.fromstring(xml_text)
    except ImportError:
        return ET.fromstring(xml_text)


def _case_get(data: dict[str, Any], key: str) -> str:
    """Case-insensitive field lookup for JSON payloads that mirror XML tags."""
    if key in data:
        return str(data[key] or "")
    lowered = key.lower()
    for name, value in data.items():
        if str(name).lower() == lowered:
            return "" if value is None else str(value)
    return ""


class WeixinAdapter(ChannelAdapter):
    """Callback-mode WeChat adapter (inbound HTTP + customer-service sends)."""

    name = "weixin"
    max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    @classmethod
    def capabilities(cls) -> dict[str, Any]:
        return {
            "inbound": True, "outbound": True, "attachments": False,
            "groups": False, "mentions": False,
            "reply_granularity": [
                "assistantChanges", "assistantToolcallsChanges", "summaryChanges",
            ],
            "threads": False, "streaming_cards": False,
            "registration": "weixin_qr",
            "chunking": "utf8_bytes",
            "max_message_length": DEFAULT_MAX_MESSAGE_LENGTH,
            "delivery": "customer_service_api",
        }

    def health(self) -> dict[str, Any]:
        """Adapter health for the provider catalog (no secret values)."""
        return {
            "state": "running" if self._running else "stopped",
            "running": self._running,
            "aes": self._crypt is not None,
            "access_tokens_cached": len(self._access_tokens),
            "callback": "mode=callback",
        }

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.app_id = str(config.get("app_id") or "")
        self.app_secret = str(config.get("app_secret") or "")
        self.token = str(config.get("token") or "")
        self.encoding_aes_key = str(config.get("encoding_aes_key") or "")
        self.account = str(config.get("account") or "")
        self.api_base = str(config.get("api_base") or DEFAULT_API_BASE).rstrip("/")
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
        self._dedup = BoundedDedup(ttl_seconds=MESSAGE_DEDUP_TTL_SECONDS)
        self._access_tokens: dict[str, dict[str, Any]] = {}
        self._crypt: WXBizMsgCrypt | None = None
        if self.token and self.encoding_aes_key:
            if not self.app_id:
                logger.warning(
                    "[weixin] encoding_aes_key without app_id — encrypted callbacks cannot decrypt"
                )
            else:
                try:
                    self._crypt = WXBizMsgCrypt(self.token, self.encoding_aes_key, self.app_id)
                except ValueError as exc:
                    raise ChannelAdapterError(f"weixin: invalid AES configuration: {exc}") from exc

    # -- availability / lifecycle --------------------------------------------

    @classmethod
    def is_available(cls) -> bool:
        return True

    def account_id(self) -> str:
        return self.account

    async def start(self) -> None:
        if not self.token and not (self.app_id and self.app_secret):
            raise ChannelAdapterError(
                "weixin: callback token or app_id/app_secret credentials are required"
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
        logger.info("[weixin] started (account=%s, aes=%s)", self.account, bool(self._crypt))

    async def stop(self) -> None:
        self._running = False
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    # -- inbound -------------------------------------------------------------

    def callback_signature(self, timestamp: str, nonce: str, *, encrypted: str = "") -> str:
        return sha1_signature(self.token, timestamp, nonce, encrypted)

    def verify_callback(
        self, timestamp: str, nonce: str, signature: str, *, encrypted: str = ""
    ) -> bool:
        if not self.token:
            return True
        expected = self.callback_signature(timestamp, nonce, encrypted=encrypted)
        return hmac.compare_digest(expected, str(signature or ""))

    async def handle_verify(self, query: dict[str, str]) -> tuple[int, str]:
        """``GET`` URL verification: return the plain ``echostr`` (decrypted if needed)."""
        timestamp = str(query.get("timestamp") or "")
        nonce = str(query.get("nonce") or "")
        echostr = str(query.get("echostr") or "")
        signature = str(query.get("signature") or "")
        if not self.verify_callback(timestamp, nonce, signature):
            logger.warning("[weixin] url verification signature mismatch")
            return 403, "signature verification failed"
        if not echostr:
            return 400, "missing echostr"
        if self._crypt is not None:
            msg_signature = str(query.get("msg_signature") or signature)
            try:
                return 200, self._crypt.verify_url(msg_signature, timestamp, nonce, echostr)
            except WeComCryptoError:
                logger.warning("[weixin] encrypted echostr could not be decrypted", exc_info=True)
                return 403, "signature verification failed"
        return 200, echostr

    async def handle_webhook(
        self,
        headers: dict[str, str],
        body: bytes | str,
        query: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        """``POST`` callback: verify → parse → dedupe → dispatch → ack ``success``."""
        params = dict(query or {})
        # Signature parameters may arrive as headers when the gateway route
        # forwards a normalized request; accept both spellings.
        for key, header in (
            ("signature", "x-wx-signature"),
            ("timestamp", "x-wx-timestamp"),
            ("nonce", "x-wx-nonce"),
            ("msg_signature", "x-wx-msg-signature"),
        ):
            if not params.get(key):
                value = header_value(headers, header)
                if value:
                    params[key] = value
        timestamp = str(params.get("timestamp") or "")
        nonce = str(params.get("nonce") or "")
        payload, cipher = self._decode_body(headers, body)
        if cipher:
            if self._crypt is None:
                logger.warning("[weixin] encrypted callback received without encoding_aes_key")
                return 400, "encrypted callbacks are not configured"
            msg_signature = str(
                params.get("msg_signature") or header_value(headers, "x-wx-msg-signature")
            )
            payload = self._decrypt_payload(msg_signature, timestamp, nonce, cipher)
            if payload is None:
                return 403, "signature verification failed"
        elif params.get("signature"):
            if not self.verify_callback(timestamp, nonce, str(params["signature"])):
                logger.warning("[weixin] callback signature mismatch")
                return 403, "signature verification failed"
        if payload is None:
            return 400, "invalid payload"
        event = self.parse_inbound(payload)
        if event is None:
            return 200, "success"
        if not self._dedup.claim(event.event_id):
            logger.debug("[weixin] duplicate MsgId %s ignored", event.event_id)
            return 200, "success"
        try:
            await self._dispatch(event)
        except Exception:  # a dispatcher bug must not make WeChat retry forever
            logger.exception("[weixin] dispatcher failed for MsgId %s", event.event_id)
            return 500, "dispatch failed"
        return 200, "success"

    def _decode_body(
        self, headers: dict[str, str], body: bytes | str
    ) -> tuple[dict[str, Any] | None, str]:
        """``(payload, cipher)``: plain fields, or the encrypted envelope body text."""
        raw = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else str(body)
        content_type = header_value(headers, "content-type").lower()
        if "json" in content_type:
            return json_loads_object(raw), ""
        try:
            root = _parse_xml(raw)
        except ET.ParseError:
            return json_loads_object(raw), ""
        encrypted = root.findtext("Encrypt", default="") or ""
        if encrypted:
            return None, encrypted
        return {child.tag: child.text or "" for child in root}, ""

    def _decrypt_payload(
        self, msg_signature: str, timestamp: str, nonce: str, encrypted: str
    ) -> dict[str, Any] | None:
        if self._crypt is None:
            return None
        try:
            plain = self._crypt.decrypt(msg_signature, timestamp, nonce, encrypted).decode("utf-8")
            root = _parse_xml(plain)
        except (WeComCryptoError, UnicodeDecodeError, ET.ParseError):
            logger.warning("[weixin] encrypted callback could not be decrypted", exc_info=True)
            return None
        return {child.tag: child.text or "" for child in root}

    def parse_inbound(self, payload: dict[str, Any]) -> MessageEvent | None:
        """Normalize one WeChat message dict into a :class:`MessageEvent`."""
        msg_type = _case_get(payload, "MsgType").lower()
        if not msg_type or msg_type == "event":
            return None
        kind = _MSG_TYPES.get(msg_type, MessageType.UNKNOWN)
        sender = _case_get(payload, "FromUserName")
        receiver = _case_get(payload, "ToUserName")
        if not sender:
            return None
        text = _case_get(payload, "Content").strip()
        if msg_type != "text" and not text:
            text = ""
        chat_id = _case_get(payload, "ChatId") or sender
        group_flag = bool(payload.get("is_group")) or bool(_case_get(payload, "ChatId"))
        mentions = extract_mentions(text)
        attachments: list[Attachment] = []
        media_id = _case_get(payload, "MediaId")
        if kind is not MessageType.TEXT:
            attachments.append(
                Attachment(
                    kind=kind,
                    url=_case_get(payload, "PicUrl") or _case_get(payload, "Url"),
                    filename=_case_get(payload, "FileName"),
                    mime_type=_case_get(payload, "Format"),
                    meta={"media_id": media_id} if media_id else {},
                )
            )
        msg_id = _case_get(payload, "MsgId")
        if not msg_id:
            msg_id = f"{sender}:{_case_get(payload, 'CreateTime') or '0'}"
        if not text and not attachments:
            return None
        return MessageEvent(
            channel=self.name,
            account=self.account,
            event_id=str(msg_id),
            chat_id=str(chat_id),
            sender_id=sender,
            kind=kind,
            text=text,
            sender_name=_case_get(payload, "FromUserName"),
            sender_is_bot=bool(payload.get("sender_is_bot", False)),
            is_group=group_flag,
            is_mention=bool(mentions),
            mentions=mentions,
            reply_to_event_id="",
            ts=parse_timestamp(_case_get(payload, "CreateTime")),
            attachments=attachments,
            raw={
                "payload": dict(payload),
                "to_user": receiver,
                "msg_type": msg_type,
            },
        )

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
        """Redact → character plan → byte-safe chunks → customer-service sends."""
        if self._client is None:
            return SendResult(ok=False, error="weixin: not connected")
        if attachments:
            logger.debug("[weixin] custom/send is text-only; %d attachment(s) skipped",
                         len(attachments))
        body = redact_for_egress(str(content or ""))
        # Character plan sizes the as_file decision; the byte splitter below is
        # the hard cap (WeChat keeps only the first 2048 bytes of text.content).
        plan = plan_long_reply(
            body, max(1, self.max_message_length // 4), self.max_reply_messages
        )
        if plan.as_file:
            logger.info("[weixin] long reply (%d chars) sent as %d byte chunks (no upload path)",
                        len(body), len(plan.messages))
        message_id = ""
        for chunk in split_utf8_chunks(body, self.max_message_length):
            result = await self._send_text(str(chat_id), chunk)
            if not result.ok:
                return result
            message_id = result.message_id or message_id
        return SendResult(ok=True, message_id=message_id)

    async def _send_text(self, chat_id: str, content: str) -> SendResult:
        payload = {"touser": chat_id, "msgtype": "text", "text": {"content": content}}
        try:
            for attempt in (0, 1):
                token = await self._get_access_token()
                response = await self._client.post(
                    f"{self.api_base}{_SEND_PATH}",
                    params={"access_token": token},
                    json=payload,
                )
                try:
                    data = response.json()
                except ValueError:
                    data = {}
                errcode = data.get("errcode")
                token_rejected = (
                    errcode in _TOKEN_RETRY_CODES
                    or response.status_code in (401, 403)
                )
                if token_rejected:
                    if attempt == 0:
                        logger.warning("[weixin] access token rejected (errcode=%s), refreshing",
                                       errcode)
                        self._access_tokens.pop(self.app_id or "default", None)
                        continue
                    return SendResult(
                        ok=False,
                        error=(
                            f"weixin: token rejected (HTTP {response.status_code}, "
                            f"errcode={errcode})"
                        ),
                    )
                if response.status_code >= 400:
                    retryable = (
                        response.status_code in (408, 425, 429)
                        or response.status_code >= 500
                    )
                    return SendResult(
                        ok=False,
                        error=f"weixin: HTTP {response.status_code}",
                        retryable=retryable,
                    )
                if errcode == 0:
                    return SendResult(ok=True, message_id=str(data.get("msgid") or ""))
                return SendResult(
                    ok=False,
                    error=f"weixin: send failed ({data})",
                    retryable=errcode in _RETRYABLE_ERRCODES,
                )
        except Exception as exc:
            logger.exception("[weixin] message send failed")
            return SendResult(ok=False, error=f"weixin: {exc}", retryable=True)
        return SendResult(ok=False, error="weixin: send failed after token refresh")

    async def _get_access_token(self) -> str:
        key = self.app_id or "default"
        cached = self._access_tokens.get(key)
        if cached and float(cached.get("expires_at", 0)) > time.time() + 60:
            return str(cached["token"])
        if not (self.app_id and self.app_secret):
            raise RuntimeError("weixin: app_id/app_secret are required to fetch an access token")
        response = await self._client.get(
            f"{self.api_base}{_TOKEN_PATH}",
            params={
                "grant_type": "client_credential",
                "appid": self.app_id,
                "secret": self.app_secret,
            },
        )
        data = response.json()
        token = str(data.get("access_token") or "")
        if not token:
            raise RuntimeError(f"weixin: token refresh failed ({data})")
        expires_in = int(data.get("expires_in") or ACCESS_TOKEN_TTL_SECONDS)
        self._access_tokens[key] = {
            "token": token,
            "expires_at": time.time() + max(60, expires_in),
        }
        return token

    # -- introspection -------------------------------------------------------

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        return {"name": str(chat_id), "type": "dm"}


__all__ = [
    "DEFAULT_API_BASE",
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "MAX_REPLY_MESSAGES",
    "WeixinAdapter",
    "utf8_len",
]
