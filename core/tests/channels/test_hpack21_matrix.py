"""HPACK-21 — Matrix sync token persistence, routing, send and media endpoints.

The homeserver is a real aiohttp listener on ``127.0.0.1:0``; adapters use their
real httpx client over loopback.  Backoff delays are observed through an
injected ``sleep_fn`` (it records and returns immediately) so tests never wait
on a real clock, and readiness uses :class:`asyncio.Event` + ``wait_for``.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from atlas.channels.adapters.discord_matrix import MatrixAdapter, SyncStore
from atlas.channels.adapters.discord_matrix.sync_store import SyncState
from atlas.channels.contract import Attachment, ChannelAdapterError, MessageType

pytestmark = pytest.mark.unit

ROOM_ID = "!room:hs"
OTHER_ROOM = "!blocked:hs"
BOT_USER = "@bot:hs"


def _adapter(
    base_url: str,
    state_path: Path,
    events: list,
    *,
    dispatched: asyncio.Event | None = None,
    **overrides: Any,
) -> MatrixAdapter:
    async def dispatcher(event) -> None:
        events.append(event)
        if dispatched is not None:
            dispatched.set()

    config: dict[str, Any] = {
        "account": "primary",
        "homeserver": base_url,
        "access_token": "test-access-token",
        "user_id": BOT_USER,
        "display_name": "Atlas",
        "sync_timeout_ms": 200,
        "state_path": str(state_path),
        "backoff_jitter": 0.0,
        "sleep_fn": _no_wait,
    }
    config.update(overrides)
    return MatrixAdapter(config, dispatcher)


async def _no_wait(_delay: float) -> None:
    return None


def _text_event(
    event_id: str = "$e1",
    sender: str = "@alice:hs",
    body: str = "hello atlas",
    *,
    thread_root: str = "",
    reply_to: str = "",
    mention: str = "",
) -> dict[str, Any]:
    content: dict[str, Any] = {"msgtype": "m.text", "body": body}
    relations: dict[str, Any] = {}
    if thread_root:
        relations["rel_type"] = "m.thread"
        relations["event_id"] = thread_root
    if reply_to:
        relations["m.in_reply_to"] = {"event_id": reply_to}
    if relations:
        content["m.relates_to"] = relations
    if mention:
        content["m.mentions"] = {"user_ids": [mention]}
    return {
        "type": "m.room.message",
        "event_id": event_id,
        "sender": sender,
        "origin_server_ts": 1_700_000_000_123,
        "content": content,
    }


def _sync_payload(
    next_batch: str,
    events: list[dict[str, Any]],
    *,
    room_id: str = ROOM_ID,
    account_data: dict[str, Any] | None = None,
    extra_rooms: dict[str, Any] | None = None,
) -> dict[str, Any]:
    join: dict[str, Any] = {
        room_id: {"timeline": {"events": events}},
    }
    if extra_rooms:
        join.update(extra_rooms)
    payload: dict[str, Any] = {
        "next_batch": next_batch,
        "rooms": {"join": join},
    }
    if account_data:
        payload["account_data"] = account_data
    return payload


class _MatrixServer:
    """Loopback homeserver: incremental /sync, /send, /upload and /download."""

    def __init__(
        self,
        sync_responses: list[tuple[int, dict[str, Any]]] | None = None,
    ) -> None:
        self.sync_responses = list(sync_responses or [])
        self.sync_calls: list[dict[str, str]] = []
        self.sent: list[dict[str, Any]] = []
        self.uploads: list[dict[str, Any]] = []
        self.media: dict[str, bytes] = {}
        self.send_status = 200
        self.send_error_body: dict[str, Any] | None = None
        self.blocker = asyncio.Event()
        self.base_url = ""
        self._runner: web.AppRunner | None = None

    async def __aenter__(self) -> _MatrixServer:
        app = web.Application()
        app.router.add_get("/_matrix/client/v3/sync", self._sync)
        app.router.add_get(
            "/_matrix/media/v3/download/{server}/{media_id}", self._download
        )
        app.router.add_post("/_matrix/media/v3/upload", self._upload)
        app.router.add_put(
            "/_matrix/client/v3/rooms/{room}/send/m.room.message/{txn}", self._send
        )
        app.router.add_route("*", "/{tail:.*}", self._fallback)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.blocker.set()
        if self._runner is not None:
            await self._runner.cleanup()

    async def _sync(self, request: web.Request) -> web.Response:
        self.sync_calls.append(dict(request.query))
        if self.sync_responses:
            status, body = self.sync_responses.pop(0)
            return web.json_response(body, status=status)
        await self.blocker.wait()
        return web.json_response({"next_batch": "blocked", "rooms": {}})

    async def _send(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self.sent.append(
            {
                "room": request.match_info["room"],
                "txn": request.match_info["txn"],
                "content": payload,
                "path": request.path,
                "raw_path": request.raw_path,
            }
        )
        if self.send_status == 429:
            body = self.send_error_body or {
                "errcode": "M_LIMIT_EXCEEDED",
                "retry_after_ms": 700,
            }
            return web.json_response(body, status=429)
        if self.send_status >= 400:
            return web.json_response(
                self.send_error_body or {"errcode": "M_UNKNOWN"}, status=self.send_status
            )
        return web.json_response({"event_id": f"$out{len(self.sent)}"})

    async def _upload(self, request: web.Request) -> web.Response:
        body = await request.read()
        self.uploads.append(
            {
                "filename": str(request.query.get("filename") or ""),
                "content_type": request.content_type,
                "body": body,
            }
        )
        return web.json_response({"content_uri": f"mxc://hs/media-{len(self.uploads)}"})

    async def _download(self, request: web.Request) -> web.Response:
        key = f"{request.match_info['server']}/{request.match_info['media_id']}"
        data = self.media.get(key)
        if data is None:
            return web.json_response({"errcode": "M_NOT_FOUND"}, status=404)
        return web.Response(body=data, content_type="application/octet-stream")

    async def _fallback(self, _request: web.Request) -> web.Response:
        return web.json_response({"errcode": "M_UNRECOGNIZED"}, status=404)


# ---------------------------------------------------------------------------
# SyncStore
# ---------------------------------------------------------------------------


def test_sync_store_round_trips_token_seen_and_room_state(tmp_path) -> None:
    path = tmp_path / "matrix_state.db"
    store = SyncStore(path, account="primary")
    try:
        assert store.load().next_batch == ""
        store.save_token("s1")
        store.mark_seen("$e1", ROOM_ID)
        store.mark_seen("$e2", ROOM_ID)
        store.save_room_state(ROOM_ID, {"is_direct": True})
    finally:
        store.close()

    reopened = SyncStore(path, account="primary")
    try:
        state = reopened.load()
        assert isinstance(state, SyncState)
        assert state.next_batch == "s1"
        assert state.seen_event_ids == {"$e1", "$e2"}
        assert state.rooms[ROOM_ID]["is_direct"] is True
        assert reopened.seen("$e1") is True
        assert reopened.seen("$nope") is False
        assert reopened.seen_count(ROOM_ID) == 2
    finally:
        reopened.close()


def test_sync_store_is_account_isolated_and_room_bounded(tmp_path) -> None:
    path = tmp_path / "matrix_state.db"
    store = SyncStore(path, account="a", max_events_per_room=2)
    other = SyncStore(path, account="b")
    try:
        store.save_token("token-a")
        store.mark_seen("$one", ROOM_ID)
        store.mark_seen("$two", ROOM_ID)
        store.mark_seen("$three", ROOM_ID)
        assert store.seen("$three")
        assert store.seen_count(ROOM_ID) == 2
        assert other.load().next_batch == ""
        assert not other.seen("$three")
    finally:
        store.close()
        other.close()


# ---------------------------------------------------------------------------
# Sync loop / normalization
# ---------------------------------------------------------------------------


async def test_sync_normalizes_threads_mentions_encrypted_and_duplicates(tmp_path) -> None:
    text_event = _text_event(
        thread_root="$root",
        reply_to="$e0",
        body="> <@alice:hs> quoted reply\n\nhello atlas",
        mention=BOT_USER,
    )
    encrypted = {
        "type": "m.room.encrypted",
        "event_id": "$e3",
        "sender": "@alice:hs",
        "content": {"algorithm": "m.megolm.v1.aes-sha2", "ciphertext": "xx"},
    }
    own_event = _text_event("$e2", sender=BOT_USER, body="bot echo")
    blocked_event = _text_event("$e6", body="not allowed")
    payload = _sync_payload(
        "s1",
        [text_event, text_event, encrypted, own_event],
        account_data={"events": [{"type": "m.direct", "content": {"@alice:hs": [ROOM_ID]}}]},
        extra_rooms={
            OTHER_ROOM: {"timeline": {"events": [blocked_event]}},
        },
    )
    dispatched = asyncio.Event()
    events: list = []
    async with _MatrixServer([(200, payload)]) as server:
        adapter = _adapter(
            server.base_url,
            tmp_path / "sync.db",
            events,
            dispatched=dispatched,
            allowed_rooms=[ROOM_ID],
        )
        await adapter.start()
        try:
            await asyncio.wait_for(dispatched.wait(), timeout=5)
            assert adapter.next_batch == "s1"
            assert len(events) == 1
            event = events[0]
            assert event.channel == "matrix"
            assert event.account == "primary"
            assert event.event_id == "$e1"
            assert event.chat_id == ROOM_ID
            assert event.text == "hello atlas"  # quoted reply fallback removed
            assert event.thread_id == "$root"
            assert event.reply_to_event_id == "$e0"
            assert event.is_group is False  # room is listed in m.direct
            assert event.is_mention is True
            assert event.mentions == [BOT_USER]
            assert event.ts == pytest.approx(1_700_000_000.123)
            stats = adapter.stats()
            assert stats["dropped_duplicate"] == 1
            assert stats["dropped_encrypted"] == 1
            assert stats["dropped_self"] == 1
            assert stats["dropped_unauthorized"] == 1
            assert adapter.sync_store is not None
            assert adapter.sync_store.load_room_state(ROOM_ID)["is_direct"] is True
            assert "since" not in server.sync_calls[0]
        finally:
            await adapter.stop()


async def test_sync_restart_resumes_from_token_and_does_not_replay(tmp_path) -> None:
    state_path = tmp_path / "restart.db"
    first = _sync_payload("s1", [_text_event("$e1")])
    replay_and_new = _sync_payload(
        "s2",
        [_text_event("$e1"), _text_event("$e2", body="new event")],
    )
    first_dispatched = asyncio.Event()
    first_events: list = []
    async with _MatrixServer(
        [(200, first), (200, replay_and_new)]
    ) as server:
        adapter_a = _adapter(
            server.base_url, state_path, first_events, dispatched=first_dispatched
        )
        await adapter_a.start()
        await asyncio.wait_for(first_dispatched.wait(), timeout=5)
        assert [event.event_id for event in first_events] == ["$e1"]
        await adapter_a.stop()

        second_dispatched = asyncio.Event()
        second_events: list = []
        adapter_b = _adapter(
            server.base_url, state_path, second_events, dispatched=second_dispatched
        )
        await adapter_b.start()
        try:
            await asyncio.wait_for(second_dispatched.wait(), timeout=5)
            resumed = [call for call in server.sync_calls if call.get("since")]
            assert resumed and resumed[0]["since"] == "s1"
            assert [event.event_id for event in second_events] == ["$e2"]
            assert adapter_b.stats()["dropped_duplicate"] == 1
            assert adapter_b.next_batch == "s2"
        finally:
            await adapter_b.stop()


async def test_sync_backoff_sequence_and_429_retry_after(tmp_path) -> None:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    dispatched = asyncio.Event()
    events: list = []
    success = _sync_payload("s1", [_text_event("$e9")])
    responses = [
        (502, {"errcode": "M_UNKNOWN"}),
        (502, {"errcode": "M_UNKNOWN"}),
        (429, {"errcode": "M_LIMIT_EXCEEDED", "retry_after_ms": 700}),
        (200, success),
    ]
    async with _MatrixServer(responses) as server:
        adapter = _adapter(
            server.base_url,
            tmp_path / "backoff.db",
            events,
            dispatched=dispatched,
            sleep_fn=fake_sleep,
            backoff_initial=1.0,
            backoff_cap=30.0,
            backoff_jitter=0.0,
        )
        await adapter.start()
        try:
            await asyncio.wait_for(dispatched.wait(), timeout=5)
            assert delays[:3] == [1.0, 2.0, 4.0]
            assert adapter.stats()["sync_errors"] == 3
            assert [event.event_id for event in events] == ["$e9"]
        finally:
            await adapter.stop()


# ---------------------------------------------------------------------------
# Outbound send
# ---------------------------------------------------------------------------


async def test_send_uses_thread_and_reply_relations_and_stable_txn(tmp_path) -> None:
    async with _MatrixServer() as server:
        events: list = []
        adapter = _adapter(
            server.base_url, tmp_path / "send.db", events, sync_enabled=False
        )
        await adapter.start()
        try:
            result = await adapter.send(
                ROOM_ID,
                "hello matrix",
                reply_to="$e0",
                metadata={"thread_id": "$root"},
            )
            again = await adapter.send(
                ROOM_ID,
                "hello matrix",
                reply_to="$e0",
                metadata={"thread_id": "$root"},
            )
        finally:
            await adapter.stop()
            await adapter.stop()  # idempotent
    assert result.ok and again.ok
    assert len(server.sent) == 2
    first, second = server.sent
    assert first["room"] == ROOM_ID
    assert first["content"] == {
        "msgtype": "m.text",
        "body": "hello matrix",
        "m.relates_to": {
            "rel_type": "m.thread",
            "event_id": "$root",
            "is_falling_back": True,
            "m.in_reply_to": {"event_id": "$e0"},
        },
    }
    assert first["txn"] == second["txn"]  # retry-safe transaction id
    assert "%21room%3Ahs" in first["raw_path"]


async def test_send_redacts_and_maps_429_and_400(tmp_path) -> None:
    secret = "abcdefghijklmnopqrstuvwxyz1234567890"
    async with _MatrixServer() as server:
        events: list = []
        adapter = _adapter(
            server.base_url, tmp_path / "errors.db", events, sync_enabled=False
        )
        await adapter.start()
        try:
            redacted = await adapter.send(ROOM_ID, f"api_key: {secret}")
            server.send_status = 429
            server.send_error_body = {
                "errcode": "M_LIMIT_EXCEEDED",
                "retry_after_ms": 700,
            }
            limited = await adapter.send(ROOM_ID, "later")
            server.send_status = 400
            server.send_error_body = None
            rejected = await adapter.send(ROOM_ID, "bad")
        finally:
            await adapter.stop()
    assert redacted.ok
    assert secret not in server.sent[0]["content"]["body"]
    assert "..." in server.sent[0]["content"]["body"]
    assert limited.ok is False and limited.retryable is True
    assert "retry_after_ms=700" in limited.error
    assert rejected.retryable is False


async def test_send_uploads_attachment_before_media_event(tmp_path) -> None:
    file_path = tmp_path / "notes.txt"
    file_path.write_text("attachment body", encoding="utf-8")
    async with _MatrixServer() as server:
        events: list = []
        adapter = _adapter(
            server.base_url, tmp_path / "attachment.db", events, sync_enabled=False
        )
        await adapter.start()
        try:
            result = await adapter.send(
                ROOM_ID,
                "see file",
                attachments=[
                    Attachment(
                        kind=MessageType.FILE,
                        local_path=str(file_path),
                        filename="notes.txt",
                        mime_type="text/plain",
                    )
                ],
            )
        finally:
            await adapter.stop()
    assert result.ok
    assert len(server.uploads) == 1
    assert server.uploads[0]["filename"] == "notes.txt"
    assert server.uploads[0]["body"] == b"attachment body"
    assert len(server.sent) == 2
    media_event = server.sent[1]["content"]
    assert media_event["msgtype"] == "m.file"
    assert media_event["url"] == "mxc://hs/media-1"
    assert media_event["filename"] == "notes.txt"
    assert media_event["info"]["size"] == len(b"attachment body")


async def test_send_over_cap_reply_uploads_markdown_file(tmp_path) -> None:
    async with _MatrixServer() as server:
        events: list = []
        adapter = _adapter(
            server.base_url,
            tmp_path / "file_reply.db",
            events,
            sync_enabled=False,
            max_message_length=40,
            max_reply_messages=1,
        )
        await adapter.start()
        try:
            text = "A" * 30 + "\n" + "B" * 30 + "\n" + "TAIL_MARKER_END"
            result = await adapter.send(ROOM_ID, text)
        finally:
            await adapter.stop()
    assert result.ok
    assert server.uploads[0]["filename"] == "atlas-reply.md"
    assert b"TAIL_MARKER_END" in server.uploads[0]["body"]
    assert server.sent[0]["content"]["msgtype"] == "m.file"
    assert server.sent[0]["content"]["url"] == "mxc://hs/media-1"


# ---------------------------------------------------------------------------
# Media download
# ---------------------------------------------------------------------------


async def test_download_inbound_mxc_attachment(tmp_path) -> None:
    async with _MatrixServer() as server:
        server.media["hs/media-1"] = b"downloaded bytes"
        events: list = []
        adapter = _adapter(
            server.base_url, tmp_path / "media.db", events, sync_enabled=False
        )
        await adapter.start()
        try:
            path = await adapter.download_inbound_attachment(
                Attachment(
                    kind=MessageType.FILE,
                    url="mxc://hs/media-1",
                    filename="file.bin",
                )
            )
            data = Path(path).read_bytes()
            Path(path).unlink(missing_ok=True)
            with pytest.raises(ValueError):
                await adapter.download_inbound_attachment(
                    Attachment(kind=MessageType.FILE, url="https://example.com/x"),
                )
            with pytest.raises(ValueError):
                await adapter.download_inbound_attachment(
                    Attachment(kind=MessageType.FILE, url="mxc://hs/media-1"),
                    max_bytes=3,
                )
        finally:
            await adapter.stop()
    assert data == b"downloaded bytes"


async def test_matrix_start_requires_homeserver_and_user() -> None:
    async def dispatcher(_event) -> None:
        return None

    with pytest.raises(ChannelAdapterError):
        await MatrixAdapter({"account": "x"}, dispatcher).start()
    with pytest.raises(ChannelAdapterError):
        await MatrixAdapter(
            {"account": "x", "homeserver": "http://127.0.0.1:1", "access_token": "t"},
            dispatcher,
        ).start()
    assert MatrixAdapter.is_available()


def test_json_payload_shape_is_stable() -> None:
    payload = _sync_payload("s1", [_text_event("$e1")])
    assert json.loads(json.dumps(payload))["next_batch"] == "s1"
