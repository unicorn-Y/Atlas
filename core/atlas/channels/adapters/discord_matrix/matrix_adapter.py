"""Matrix channel adapter — HTTP ``/sync`` long-poll, REST send, media endpoints.

The transport is deliberately SDK-free (httpx only) and mirrors the gateway
contract:

* :meth:`MatrixAdapter.start` launches one background sync task.  The loop
  resumes from the persisted ``since`` token (:class:`SyncStore`), long-polls
  ``GET /_matrix/client/v3/sync`` and retries transport errors / 5xx / 429 with
  exponential backoff (1s ×2 capped at 30s plus jitter).  The sleep callable is
  injectable so tests observe the exact delay sequence without waiting.
* Inbound ``m.room.message`` events normalize into :class:`MessageEvent`:
  ``m.relates_to`` thread relations become ``thread_id``, ``m.in_reply_to``
  becomes ``reply_to_event_id`` (the Matrix quoted fallback is stripped),
  ``m.mentions.user_ids`` / display-name text set ``is_mention``, direct rooms
  are detected from ``m.direct`` account data or an explicit ``is_direct``
  flag, and this bot's own messages are filtered.  ``m.room.encrypted`` is
  counted as unsupported (no E2EE decryptor here) and never crashes the loop.
* Outbound text runs ``redact_for_egress`` → :func:`plan_long_reply`; each
  piece is a ``PUT .../send/m.room.message/{txn_id}`` with a deterministic
  transaction id derived from :func:`atlas.channels.delivery.idempotency_key`
  so a delivery-queue retry cannot duplicate a message.  Replies use
  ``m.relates_to.m.in_reply_to``; threads use ``rel_type: m.thread`` with
  ``is_falling_back``.  429 ``retry_after_ms`` is reported as retryable.
* Attachments are downloaded from ``mxc://`` URIs through
  ``/_matrix/media/v3/download`` (size capped, temp file) and uploaded through
  ``/_matrix/media/v3/upload`` before the ``m.file``/``m.image`` event.

``sync_enabled=False`` keeps the same REST path for environments that only
send (the sync task is then not started); tests use it for send/media cases.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import random
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from atlas.channels.adapters.discord_matrix.sync_store import SyncState, SyncStore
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
from atlas.channels.delivery import idempotency_key
from atlas.engine.agent.redact import redact_for_egress

logger = logging.getLogger(__name__)

DEFAULT_MAX_MESSAGE_LENGTH = 16_000
MAX_REPLY_MESSAGES = 6
DEFAULT_SYNC_TIMEOUT_MS = 30_000
DEFAULT_MEDIA_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_MEDIA_TIMEOUT_SECONDS = 60.0
BACKOFF_INITIAL_SECONDS = 1.0
BACKOFF_CAP_SECONDS = 30.0
BACKOFF_JITTER = 0.25
#: HTTP statuses that are transient for sync and send.
RETRYABLE_STATUS = frozenset({408, 425, 429})
_SYNC_PATH = "/_matrix/client/v3/sync"
_MEDIA_DOWNLOAD_PATH = "/_matrix/media/v3/download"
_MEDIA_UPLOAD_PATH = "/_matrix/media/v3/upload"

_MSGTYPE_KIND = {
    "m.text": MessageType.TEXT,
    "m.emote": MessageType.TEXT,
    "m.notice": MessageType.SYSTEM,
    "m.image": MessageType.IMAGE,
    "m.file": MessageType.FILE,
    "m.audio": MessageType.AUDIO,
    "m.video": MessageType.VIDEO,
}


def _as_id_set(value: Any) -> set[str]:
    if value is None or value == "":
        return set()
    if isinstance(value, str):
        raw = value.replace(",", " ").split()
    elif isinstance(value, (list, tuple, set, frozenset)):
        raw = list(value)
    else:
        raw = [value]
    return {str(item).strip() for item in raw if str(item).strip()}


def default_state_path(account: str = "") -> Path:
    """Default SQLite location for Matrix sync state (per account)."""
    base = Path(os.environ.get("ATLAS_DATA_DIR") or "data") / "channels"
    safe = "".join(char if char.isalnum() or char in "-_" else "_" for char in account)
    return base / (f"matrix_state_{safe}.db" if safe else "matrix_state.db")


def _strip_reply_fallback(body: str) -> str:
    """Drop the leading ``> ...`` quote Matrix adds for replies."""
    lines = str(body or "").split("\n")
    index = 0
    while index < len(lines) and lines[index].startswith(">"):
        index += 1
    if index == 0:
        return str(body or "")
    while index < len(lines) and not lines[index].strip():
        index += 1
    return "\n".join(lines[index:])


def _event_timestamp(event: Mapping[str, Any]) -> float:
    raw = event.get("origin_server_ts")
    if isinstance(raw, (int, float)):
        return float(raw) / 1000.0
    try:
        return float(str(raw or 0)) / 1000.0
    except (TypeError, ValueError):
        return 0.0


class MatrixAdapter(ChannelAdapter):
    """Matrix homeserver adapter (HTTP API, no E2EE)."""

    name = "matrix"
    max_message_length = DEFAULT_MAX_MESSAGE_LENGTH
    max_reply_messages = MAX_REPLY_MESSAGES

    def __init__(self, config: dict[str, Any], dispatcher) -> None:
        super().__init__(config, dispatcher)
        self.account = str(config.get("account") or "")
        self.homeserver = str(config.get("homeserver") or "").rstrip("/")
        self.access_token = str(
            config.get("access_token")
            or channel_credentials.get("matrix", "access_token")
            or ""
        )
        self.user_id = str(
            config.get("user_id") or channel_credentials.get("matrix", "user_id") or ""
        )
        self.display_name = str(config.get("display_name") or "")
        self.allowed_rooms = _as_id_set(config.get("allowed_rooms"))
        self.sync_timeout_ms = int(
            config.get("sync_timeout_ms") or DEFAULT_SYNC_TIMEOUT_MS
        )
        self.max_message_length = int(
            config.get("max_message_length") or DEFAULT_MAX_MESSAGE_LENGTH
        )
        self.max_reply_messages = int(
            config.get("max_reply_messages") or MAX_REPLY_MESSAGES
        )
        self.max_media_bytes = int(
            config.get("max_media_bytes") or DEFAULT_MEDIA_MAX_BYTES
        )
        self.media_timeout = float(
            config.get("media_timeout") or DEFAULT_MEDIA_TIMEOUT_SECONDS
        )
        self.state_path = Path(
            config.get("state_path") or default_state_path(self.account)
        )
        self.max_seen_per_room = int(config.get("max_seen_per_room") or 2_048)
        self.sync_enabled = bool(config.get("sync_enabled", True))
        self.backoff_initial = float(
            config.get("backoff_initial") or BACKOFF_INITIAL_SECONDS
        )
        self.backoff_cap = float(config.get("backoff_cap") or BACKOFF_CAP_SECONDS)
        jitter = config.get("backoff_jitter")
        self.backoff_jitter = (
            BACKOFF_JITTER if jitter is None else float(jitter)
        )
        self._rng = config.get("rng") or random.Random()
        sleep_fn = config.get("sleep_fn") or asyncio.sleep
        self._sleep = sleep_fn
        self._client_factory = config.get("client_factory") or httpx.AsyncClient
        self._client: httpx.AsyncClient | None = None
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self.sync_store: SyncStore | None = None
        self.next_batch = ""
        self.sync_ready = asyncio.Event()
        self._direct_rooms: set[str] = set()
        self._encrypted_warned: set[str] = set()
        self._stats: dict[str, int] = {
            "received": 0,
            "dispatched": 0,
            "dropped_self": 0,
            "dropped_duplicate": 0,
            "dropped_encrypted": 0,
            "dropped_unauthorized": 0,
            "dropped_invalid": 0,
            "sync_errors": 0,
        }

    # -- lifecycle -------------------------------------------------------------

    def account_id(self) -> str:
        return self.account

    @property
    def worker_task(self) -> asyncio.Task[None] | None:
        return self._task

    @classmethod
    def is_available(cls) -> bool:
        try:
            import httpx as _httpx  # noqa: F401
        except ImportError:
            return False
        return True

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not self.homeserver:
            raise ChannelAdapterError("matrix: homeserver is required")
        if not self.access_token:
            raise ChannelAdapterError("matrix: access_token is required")
        if not self.user_id:
            raise ChannelAdapterError("matrix: user_id is required to filter self echoes")
        self._closing = False
        self.sync_ready.clear()
        if self._client is None:
            self._client = self._make_client()
        self.sync_store = SyncStore(
            self.state_path,
            account=self.account,
            max_events_per_room=self.max_seen_per_room,
        )
        state = self.sync_store.load()
        self.next_batch = state.next_batch
        self._direct_rooms = {
            room_id
            for room_id, room_state in state.rooms.items()
            if room_state.get("is_direct")
        }
        if self.sync_enabled:
            self._task = asyncio.create_task(
                self._sync_loop(), name=f"atlas-channel-matrix-{self.account}"
            )
        else:
            self.sync_ready.set()
        logger.info(
            "[matrix] started (account=%s, since=%s)", self.account_id(),
            self.next_batch or "<initial>",
        )

    def _make_client(self) -> httpx.AsyncClient:
        from atlas.engine.agent.proxy_bypass import loopback_request_kwargs

        timeout = max(5.0, self.sync_timeout_ms / 1000.0 + 20.0)
        kwargs = loopback_request_kwargs(self.homeserver)
        if self._client_factory is httpx.AsyncClient:
            return httpx.AsyncClient(timeout=timeout, **kwargs)
        return self._client_factory(timeout=timeout, **kwargs)

    async def stop(self) -> None:
        self._closing = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._persist_token()
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        store, self.sync_store = self.sync_store, None
        if store is not None:
            store.close()

    def _persist_token(self) -> None:
        store = self.sync_store
        if store is None or not self.next_batch:
            return
        try:
            store.save_token(self.next_batch)
        except Exception as exc:
            logger.warning("[matrix] token persistence failed: %s", exc, exc_info=True)

    def stats(self) -> dict[str, int]:
        return dict(self._stats)

    def _bump(self, key: str) -> None:
        self._stats[key] = self._stats.get(key, 0) + 1

    # -- sync loop -------------------------------------------------------------

    def _backoff_delay(self, attempt: int) -> float:
        exponent = max(0, int(attempt) - 1)
        base = min(self.backoff_cap, self.backoff_initial * (2.0 ** exponent))
        if self.backoff_jitter > 0:
            base *= 1.0 + self.backoff_jitter * self._rng.random()
        return base

    async def _fetch_sync(
        self, since: str
    ) -> tuple[int, dict[str, Any] | None, str, float]:
        """One ``/sync`` request → ``(status, data, error, retry_after_seconds)``.

        Status ``0`` means a transport failure (no HTTP response).
        """
        client = self._client
        if client is None:
            return 0, None, "not started", 0.0
        params: dict[str, Any] = {"timeout": self.sync_timeout_ms}
        if since:
            params["since"] = since
        try:
            response = await client.get(
                f"{self.homeserver}{_SYNC_PATH}",
                params=params,
                headers={"authorization": f"Bearer {self.access_token}"},
                timeout=max(5.0, self.sync_timeout_ms / 1000.0 + 20.0),
            )
        except asyncio.CancelledError:
            raise
        except (httpx.RequestError, TimeoutError) as exc:
            return 0, None, f"{type(exc).__name__}", 0.0
        retry_after = 0.0
        data: Any = None
        try:
            data = response.json()
        except ValueError:
            data = None
        if isinstance(data, dict):
            candidate = data.get("retry_after_ms")
            if isinstance(candidate, (int, float)) and candidate > 0:
                retry_after = float(candidate) / 1000.0
        if response.status_code == 200 and isinstance(data, dict):
            return 200, data, "", 0.0
        return response.status_code, data if isinstance(data, dict) else None, "", retry_after

    async def _sync_loop(self) -> None:
        attempt = 0
        try:
            while not self._closing:
                status, data, error, retry_after = await self._fetch_sync(self.next_batch)
                if status == 200 and data is not None:
                    batch = str(data.get("next_batch") or "")
                    attempt = 0
                    # Persist the token only after this batch was absorbed: a
                    # crash mid-batch replays it, and SyncStore.seen() filters
                    # events already dispatched (no duplicate, no silent loss).
                    await self._absorb_sync(data)
                    if batch:
                        self.next_batch = batch
                        store = self.sync_store
                        if store is not None:
                            store.save_token(batch)
                    self.sync_ready.set()
                    continue
                if status in (401, 403):
                    # Lazy import: atlas.channels loads adapters through its
                    # registry, so a module-level import would be circular.
                    from atlas.channels import AdapterAuthError

                    raise AdapterAuthError(f"Matrix 鉴权失败（HTTP {status}）")
                attempt += 1
                self._bump("sync_errors")
                delay = self._backoff_delay(attempt)
                if retry_after > 0:
                    delay = max(delay, retry_after)
                logger.warning(
                    "[matrix] sync failed (status=%s error=%s); retrying in %.2fs",
                    status, error or "http", delay,
                )
                await self._sleep(delay)
        except asyncio.CancelledError:
            raise
        finally:
            self._persist_token()

    async def _absorb_sync(self, payload: dict[str, Any]) -> None:
        self._absorb_account_data(payload.get("account_data"))
        rooms = payload.get("rooms") or {}
        if not isinstance(rooms, dict):
            return
        joined = rooms.get("join") or {}
        if not isinstance(joined, dict):
            return
        for room_id, room_data in joined.items():
            if not isinstance(room_data, dict):
                continue
            if self.allowed_rooms and str(room_id) not in self.allowed_rooms:
                self._bump("dropped_unauthorized")
                continue
            is_direct = self._resolve_is_direct(str(room_id), room_data)
            timeline = room_data.get("timeline") or {}
            events = timeline.get("events") if isinstance(timeline, dict) else None
            if not isinstance(events, list):
                continue
            for event in events:
                await self._handle_room_event(str(room_id), event, is_direct)

    def _absorb_account_data(self, account_data: Any) -> None:
        if not isinstance(account_data, dict):
            return
        events = account_data.get("events")
        if not isinstance(events, list):
            return
        for event in events:
            if not isinstance(event, dict) or event.get("type") != "m.direct":
                continue
            content = event.get("content")
            if not isinstance(content, dict):
                continue
            for rooms in content.values():
                if not isinstance(rooms, list):
                    continue
                for room_id in rooms:
                    if not room_id:
                        continue
                    identifier = str(room_id)
                    self._direct_rooms.add(identifier)
                    store = self.sync_store
                    if store is not None:
                        state = store.load_room_state(identifier)
                        if state.get("is_direct") is not True:
                            state["is_direct"] = True
                            store.save_room_state(identifier, state)

    def _resolve_is_direct(self, room_id: str, room_data: Mapping[str, Any]) -> bool:
        explicit = room_data.get("is_direct")
        if isinstance(explicit, bool):
            is_direct = explicit
        else:
            is_direct = room_id in self._direct_rooms
        store = self.sync_store
        if store is not None:
            previous = store.load_room_state(room_id)
            if previous.get("is_direct") != is_direct:
                previous["is_direct"] = is_direct
                store.save_room_state(room_id, previous)
        return is_direct

    async def _handle_room_event(
        self, room_id: str, event: Any, is_direct: bool
    ) -> None:
        if not isinstance(event, dict):
            self._bump("dropped_invalid")
            return
        event_type = str(event.get("type") or "")
        if event_type == "m.room.encrypted":
            self._bump("dropped_encrypted")
            if room_id not in self._encrypted_warned:
                self._encrypted_warned.add(room_id)
                logger.warning(
                    "[matrix] dropping encrypted events in %s: this adapter has no "
                    "E2EE decryptor",
                    room_id,
                )
            return
        if event_type != "m.room.message":
            return
        event_id = str(event.get("event_id") or "")
        sender = str(event.get("sender") or "")
        if not event_id:
            self._bump("dropped_invalid")
            return
        if self.user_id and sender == self.user_id:
            self._bump("dropped_self")
            return
        store = self.sync_store
        if store is not None and store.seen(event_id):
            self._bump("dropped_duplicate")
            return
        content = event.get("content")
        if not isinstance(content, dict):
            self._bump("dropped_invalid")
            return
        if str(content.get("msgtype") or "") not in _MSGTYPE_KIND:
            self._bump("dropped_invalid")
            return
        normalized = self._matrix_event(room_id, event, content, is_direct)
        if normalized is None:
            self._bump("dropped_invalid")
            return
        if store is not None:
            # Mark before dispatch: a crash after the agent saw it must not
            # replay the same room event on the next sync.
            store.mark_seen(event_id, room_id)
        self._bump("received")
        await self._safe_dispatch(normalized)

    def _matrix_event(
        self,
        room_id: str,
        event: Mapping[str, Any],
        content: Mapping[str, Any],
        is_direct: bool,
    ) -> MessageEvent | None:
        event_id = str(event.get("event_id") or "")
        if not event_id:
            return None
        msgtype = str(content.get("msgtype") or "m.text")
        kind = _MSGTYPE_KIND.get(msgtype, MessageType.TEXT)
        body = str(content.get("body") or "")
        relates_to = content.get("m.relates_to")
        if not isinstance(relates_to, dict):
            relates_to = {}
        thread_id = ""
        if relates_to.get("rel_type") == "m.thread":
            thread_id = str(relates_to.get("event_id") or "")
        reply_nested = relates_to.get("m.in_reply_to")
        reply_to = ""
        if isinstance(reply_nested, dict):
            reply_to = str(reply_nested.get("event_id") or "")
        if reply_to:
            body = _strip_reply_fallback(body)

        text = body if kind in (MessageType.TEXT, MessageType.SYSTEM) else ""
        attachments: list[Attachment] = []
        info = content.get("info")
        if not isinstance(info, dict):
            info = {}
        media_url = str(content.get("url") or "")
        if not media_url and isinstance(content.get("file"), dict):
            media_url = str((content.get("file") or {}).get("url") or "")
        if kind not in (MessageType.TEXT, MessageType.SYSTEM) and media_url:
            attachments.append(
                Attachment(
                    kind=kind,
                    url=media_url,
                    filename=body,
                    mime_type=str(info.get("mimetype") or ""),
                    size=int(info["size"]) if isinstance(info.get("size"), int) else None,
                    meta={"msgtype": msgtype, "event_id": event_id},
                )
            )
        mention_block = content.get("m.mentions")
        mention_ids: list[str] = []
        room_mention = False
        if isinstance(mention_block, dict):
            room_mention = bool(mention_block.get("room"))
            for user_id in mention_block.get("user_ids") or []:
                text_value = str(user_id or "")
                if text_value:
                    mention_ids.append(text_value)
        is_mention = self._is_mentioned(body, mention_ids, room_mention)
        return MessageEvent(
            channel=self.name,
            account=self.account_id(),
            event_id=event_id,
            chat_id=room_id,
            sender_id=str(event.get("sender") or ""),
            kind=kind,
            text=text,
            thread_id=thread_id,
            sender_is_bot=False,
            is_group=not is_direct,
            is_mention=is_mention,
            mentions=list(dict.fromkeys(mention_ids)),
            reply_to_event_id=reply_to,
            attachments=attachments,
            ts=_event_timestamp(event),
            raw=dict(event),
            **causality_fields(dict(event), self.name, event_id),
        )

    def _is_mentioned(
        self, body: str, mention_ids: list[str], room_mention: bool
    ) -> bool:
        if self.user_id and self.user_id in mention_ids:
            return True
        if room_mention:
            return True
        if self.display_name and self.display_name in body:
            return True
        if self.user_id:
            localpart = self.user_id.split(":", 1)[0].lstrip("@")
            if localpart and f"@{localpart}" in body:
                return True
        return False

    async def _safe_dispatch(self, event: MessageEvent) -> None:
        try:
            await self._dispatch(event)
            self._bump("dispatched")
        except Exception as exc:
            logger.warning(
                "[matrix] dispatcher failed for event %s: %s",
                event.event_id, exc, exc_info=True,
            )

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
        thread_id = str((metadata or {}).get("thread_id") or "")
        plan = plan_long_reply(body, self.max_message_length, self.max_reply_messages)
        if plan.as_file and not attachments:
            uploaded = await self.send_text_as_file(
                chat_id, body, reply_to=reply_to, metadata=metadata
            )
            if uploaded is not None:
                return uploaded
        pieces = plan.messages or ([] if attachments else [""])
        first_id = ""
        for index, piece in enumerate(pieces):
            message: dict[str, Any] = {"msgtype": "m.text", "body": piece}
            relation = self._relation(
                thread_id, reply_to if index == 0 else ""
            )
            if relation:
                message["m.relates_to"] = relation
            txn_id = idempotency_key(
                self.name,
                chat_id,
                piece,
                account=self.account,
                reply_to=reply_to if index == 0 else "",
                extra=f"matrix:{index}",
            )
            result = await self._send_event(chat_id, message, txn_id)
            if not result.ok:
                return result
            if index == 0:
                first_id = result.message_id
        for index, attachment in enumerate(attachments or []):
            result = await self._send_attachment(chat_id, attachment, thread_id=thread_id,
                                                 index=index)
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
        """Upload an over-cap reply as ``atlas-reply.md``; ``None`` falls back
        to the complete chunk list (never truncated)."""
        thread_id = str((metadata or {}).get("thread_id") or "")
        uploaded = await self._upload_bytes(
            str(content).encode("utf-8"), "atlas-reply.md", "text/markdown; charset=utf-8"
        )
        if not uploaded[0]:
            logger.warning(
                "[matrix] long reply upload failed (%s); falling back to complete chunks",
                uploaded[3],
            )
            return None
        mxc_url = uploaded[1]
        filename = "atlas-reply.md"
        message: dict[str, Any] = {
            "msgtype": "m.file",
            "body": filename,
            "filename": filename,
            "url": mxc_url,
            "info": {
                "mimetype": "text/markdown",
                "size": len(str(content).encode("utf-8")),
            },
        }
        relation = self._relation(thread_id, reply_to)
        if relation:
            message["m.relates_to"] = relation
        txn_id = idempotency_key(
            self.name,
            chat_id,
            str(content),
            account=self.account,
            reply_to=reply_to,
            extra="matrix:file",
        )
        result = await self._send_event(chat_id, message, txn_id)
        return result if result.ok else None

    @staticmethod
    def _relation(thread_id: str, reply_to: str) -> dict[str, Any]:
        if thread_id:
            relation: dict[str, Any] = {
                "rel_type": "m.thread",
                "event_id": thread_id,
                "is_falling_back": True,
            }
            fallback = reply_to or thread_id
            if fallback:
                relation["m.in_reply_to"] = {"event_id": fallback}
            return relation
        if reply_to:
            return {"m.in_reply_to": {"event_id": reply_to}}
        return {}

    async def _send_event(
        self, room_id: str, content: Mapping[str, Any], txn_id: str
    ) -> SendResult:
        client = self._client
        if client is None:
            return SendResult(ok=False, error="matrix: adapter is not started")
        url = (
            f"{self.homeserver}/_matrix/client/v3/rooms/"
            f"{quote(str(room_id), safe='')}/send/m.room.message/"
            f"{quote(str(txn_id), safe='')}"
        )
        headers = {
            "authorization": f"Bearer {self.access_token}",
            "content-type": "application/json",
        }
        try:
            response = await client.put(
                url, content=json.dumps(dict(content), ensure_ascii=False).encode("utf-8"),
                headers=headers, timeout=self.media_timeout,
            )
        except asyncio.CancelledError:
            raise
        except httpx.RequestError as exc:
            return SendResult(
                ok=False, error=f"matrix request failed: {type(exc).__name__}",
                retryable=True,
            )
        if 200 <= response.status_code < 300:
            try:
                data = response.json()
            except ValueError:
                data = {}
            event_id = str((data or {}).get("event_id") or "") if isinstance(data, dict) else ""
            return SendResult(ok=True, message_id=event_id)
        retryable = response.status_code in RETRYABLE_STATUS or response.status_code >= 500
        detail = ""
        if response.status_code == 429:
            try:
                retry_after = response.json().get("retry_after_ms")
            except (ValueError, AttributeError):
                retry_after = None
            if retry_after is not None:
                detail = f", retry_after_ms={retry_after}"
        return SendResult(
            ok=False,
            error=f"matrix: HTTP {response.status_code}{detail}",
            retryable=retryable,
        )

    async def _upload_bytes(
        self, data: bytes, filename: str, mime_type: str
    ) -> tuple[bool, str, bool, str]:
        """Upload bytes → ``(ok, mxc_url_or_error, retryable, message)``."""
        client = self._client
        if client is None:
            return False, "", False, "matrix: adapter is not started"
        if len(data) > self.max_media_bytes:
            return False, "", False, "matrix: media exceeds the size limit"
        headers = {
            "authorization": f"Bearer {self.access_token}",
            "content-type": mime_type or "application/octet-stream",
        }
        try:
            response = await client.post(
                f"{self.homeserver}{_MEDIA_UPLOAD_PATH}",
                params={"filename": filename},
                content=data,
                headers=headers,
                timeout=self.media_timeout,
            )
        except asyncio.CancelledError:
            raise
        except httpx.RequestError as exc:
            return False, "", True, f"matrix upload failed: {type(exc).__name__}"
        if 200 <= response.status_code < 300:
            try:
                payload = response.json()
            except ValueError:
                payload = {}
            content_uri = str(
                (payload or {}).get("content_uri") or ""
            ) if isinstance(payload, dict) else ""
            if content_uri:
                return True, content_uri, False, ""
            return False, "", False, "matrix upload response has no content_uri"
        retryable = response.status_code in RETRYABLE_STATUS or response.status_code >= 500
        return (
            False,
            "",
            retryable,
            f"matrix upload failed: HTTP {response.status_code}",
        )

    async def _send_attachment(
        self,
        room_id: str,
        attachment: Attachment,
        *,
        thread_id: str,
        index: int,
    ) -> SendResult:
        loaded = await self._attachment_bytes(attachment)
        if loaded is None:
            return SendResult(
                ok=False,
                error=f"matrix: attachment {attachment.filename or index} unavailable",
                retryable=False,
            )
        data, filename, mime_type = loaded
        uploaded = await self._upload_bytes(data, filename, mime_type)
        if not uploaded[0]:
            _, _, retryable, error = uploaded
            return SendResult(ok=False, error=error, retryable=retryable)
        mxc_url = uploaded[1]
        msgtype = "m.image" if attachment.kind == MessageType.IMAGE else "m.file"
        message: dict[str, Any] = {
            "msgtype": msgtype,
            "body": filename,
            "filename": filename,
            "url": mxc_url,
            "info": {"mimetype": mime_type, "size": len(data)},
        }
        relation = self._relation(thread_id, "")
        if relation:
            message["m.relates_to"] = relation
        txn_id = idempotency_key(
            self.name,
            room_id,
            mxc_url,
            account=self.account,
            extra=f"matrix:attachment:{index}",
        )
        return await self._send_event(room_id, message, txn_id)

    async def _attachment_bytes(
        self, attachment: Attachment
    ) -> tuple[bytes, str, str] | None:
        filename = str(attachment.filename or "")
        mime_type = str(attachment.mime_type or "")
        data: bytes | None = None
        if attachment.local_path:
            try:
                data = await asyncio.to_thread(Path(attachment.local_path).read_bytes)
                filename = filename or Path(attachment.local_path).name
            except OSError as exc:
                logger.warning(
                    "[matrix] outbound attachment unreadable %s: %s",
                    attachment.local_path, exc, exc_info=True,
                )
                return None
        elif attachment.url.startswith("mxc://"):
            try:
                path = await self.download_inbound_attachment(attachment)
            except ValueError:
                logger.warning("[matrix] mxc attachment download failed", exc_info=True)
                return None
            try:
                data = await asyncio.to_thread(Path(path).read_bytes)
            finally:
                self._remove_partial_download(path)
        elif attachment.url and self._client is not None:
            from atlas.engine.tools.url_safety import async_is_safe_url

            if not await async_is_safe_url(attachment.url):
                logger.warning(
                    "[matrix] outbound attachment URL rejected by SSRF policy: %s",
                    attachment.filename,
                )
                return None
            try:
                response = await self._client.get(
                    attachment.url, timeout=self.media_timeout
                )
                if 200 <= response.status_code < 300:
                    data = response.content
            except httpx.RequestError as exc:
                logger.warning(
                    "[matrix] outbound attachment fetch failed: %s", exc, exc_info=True
                )
                return None
        if data is None:
            return None
        name = filename or "attachment"
        mime = mime_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
        if len(data) > self.max_media_bytes:
            return None
        return data, name, mime

    # -- media download -----------------------------------------------------------

    async def download_inbound_attachment(
        self,
        attachment: Attachment,
        *,
        max_bytes: int | None = None,
        timeout: float | None = None,
    ) -> str:
        """Download a ``mxc://`` attachment to a temporary file (size-capped)."""
        url = str(attachment.url or "")
        parsed = urlsplit(url)
        if parsed.scheme != "mxc" or not parsed.netloc or not parsed.path.strip("/"):
            raise ValueError("matrix: attachment URL is not an mxc:// URI")
        limit = int(max_bytes or self.max_media_bytes)
        request_timeout = float(timeout or self.media_timeout)
        media_path = (
            f"{_MEDIA_DOWNLOAD_PATH}/{quote(parsed.netloc, safe='')}/"
            f"{quote(parsed.path.lstrip('/'), safe='')}"
        )
        client = self._client
        if client is None:
            raise ValueError("matrix: adapter is not started")
        path = ""
        try:
            async with client.stream(
                "GET",
                f"{self.homeserver}{media_path}",
                headers={"authorization": f"Bearer {self.access_token}"},
                timeout=request_timeout,
            ) as response:
                if response.status_code >= 400:
                    raise ValueError(
                        f"matrix: media download failed (HTTP {response.status_code})"
                    )
                declared = int(response.headers.get("content-length") or 0)
                if declared > limit:
                    raise ValueError("matrix: media exceeds the size limit")
                suffix = Path(str(attachment.filename or "")).suffix[:16]
                handle, path = tempfile.mkstemp(prefix="atlas-matrix-", suffix=suffix)
                total = 0
                with os.fdopen(handle, "wb") as stream:
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > limit:
                            raise ValueError("matrix: media exceeds the size limit")
                        stream.write(chunk)
            return path
        except asyncio.CancelledError:
            self._remove_partial_download(path)
            raise
        except Exception:
            self._remove_partial_download(path)
            raise

    @staticmethod
    def _remove_partial_download(path: str) -> None:
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            logger.warning("[matrix] failed to remove partial media", exc_info=True)

    async def get_chat_info(self, chat_id: str) -> dict[str, Any]:
        client = self._client
        if client is None:
            return {}
        url = (
            f"{self.homeserver}/_matrix/client/v3/rooms/"
            f"{quote(str(chat_id), safe='')}/state/m.room.name"
        )
        try:
            response = await client.get(
                url, headers={"authorization": f"Bearer {self.access_token}"},
                timeout=15.0,
            )
        except httpx.RequestError:
            logger.debug("[matrix] get_chat_info request failed", exc_info=True)
            return {}
        if response.status_code >= 400:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {"name": str(data.get("name") or chat_id), "type": "group"}


__all__ = [
    "BACKOFF_CAP_SECONDS",
    "BACKOFF_INITIAL_SECONDS",
    "DEFAULT_MAX_MESSAGE_LENGTH",
    "DEFAULT_MEDIA_MAX_BYTES",
    "DEFAULT_SYNC_TIMEOUT_MS",
    "MatrixAdapter",
    "SyncState",
    "default_state_path",
]
