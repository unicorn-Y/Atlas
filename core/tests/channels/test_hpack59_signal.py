"""HPACK-59 — Signal adapter: JSON-RPC, SSE, envelope rules, UTF-16 chunking."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp import web

from atlas.channels.adapters.signal.adapter import SignalAdapter
from atlas.channels.adapters.signal.format import (
    SignalStyle,
    markdown_to_signal,
    split_signal_formatted,
    utf16_len,
)
from atlas.channels.adapters.signal.jsonrpc import SignalRpcClient, SignalRpcError
from atlas.channels.adapters.signal.rate_limit import (
    AttachmentTokenBucket,
    extract_retry_after_seconds,
)
from atlas.channels.contract import MessageType
from atlas.engine.agent.redact import redact_for_egress

pytestmark = pytest.mark.unit

ACCOUNT = "+15551230000"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _envelope(
    *,
    sender: str = "+15559876543",
    timestamp: int = 1_700_000_000_000,
    message: str = "hello",
    group_id: str = "",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"message": message, "timestamp": timestamp}
    if group_id:
        data["groupInfo"] = {"groupId": group_id, "groupName": "Team"}
    data.update(extra or {})
    return {
        "envelope": {
            "sourceNumber": sender,
            "sourceName": "Ada",
            "timestamp": timestamp,
            "dataMessage": data,
        }
    }


class SignalServer:
    """Loopback signal-cli stand-in: JSON-RPC, SSE and attachment download."""

    def __init__(self) -> None:
        self.rpc_calls: list[dict[str, Any]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.uploaded_files: list[bytes] = []
        self.attachment_requests: list[str] = []
        self.sse_events: list[dict[str, Any]] = []
        self.rate_limit_next = False
        self.fail_events = False
        self._runner: web.AppRunner | None = None
        self._closing = asyncio.Event()
        self.base = ""

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/api/v1/rpc", self._rpc)
        app.router.add_get("/api/v1/events", self._events)
        app.router.add_get("/api/v1/attachments/{attachment_id}", self._attachment)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        server = site._server
        assert server is not None
        port = server.sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        return self.base

    async def stop(self) -> None:
        self._closing.set()
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _rpc(self, request: web.Request) -> web.Response:
        payload = await request.json()
        self.rpc_calls.append(payload)
        method = payload.get("method")
        rpc_id = payload.get("id")
        if method == "fail":
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {
                        "code": -5,
                        "message": "RateLimitException: Retry after 3 seconds",
                        "data": {"response": {"results": [{"retryAfterSeconds": 3}]}},
                    },
                }
            )
        if method == "badproto":
            return web.json_response({"jsonrpc": "1.0", "id": rpc_id, "result": 1})
        if self.rate_limit_next:
            self.rate_limit_next = False
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {
                        "code": -5,
                        "message": "RateLimitException",
                        "data": {"response": {"results": [{"retryAfterSeconds": 2}]}},
                    },
                }
            )
        params = payload.get("params") or {}
        self.sent_messages.append(params)
        for path in params.get("attachments") or []:
            self.uploaded_files.append(Path(path).read_bytes())
        timestamp = 1_700_000_000_000 + len(self.rpc_calls)
        return web.json_response(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "timestamp": timestamp,
                    "results": [{"type": "SUCCESS", "timestamp": timestamp}],
                },
            }
        )

    async def _events(self, request: web.Request) -> web.StreamResponse:
        if self.fail_events:
            return web.Response(status=500, text="sse unavailable")
        response = web.StreamResponse(
            headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"}
        )
        await response.prepare(request)
        for event in self.sse_events:
            await response.write(f"data: {json.dumps(event)}\n\n".encode())
        with contextlib.suppress(asyncio.CancelledError):
            while not self._closing.is_set():
                await asyncio.sleep(0.02)
        return response

    async def _attachment(self, request: web.Request) -> web.Response:
        attachment_id = request.match_info["attachment_id"]
        self.attachment_requests.append(attachment_id)
        return web.Response(body=b"\x89PNG\r\n\x1a\natlas-attachment", content_type="image/png")


def _adapter(
    base: str,
    tmp_path: Path,
    *,
    client: httpx.AsyncClient,
    **overrides: Any,
) -> SignalAdapter:
    collected: list[Any] = []

    async def dispatcher(event: Any) -> None:
        collected.append(event)

    config: dict[str, Any] = {
        "rpc_url": f"{base}/api/v1/rpc",
        "account": ACCOUNT,
        "account_uuid": "uuid-bot",
        "attachment_dir": str(tmp_path / "attachments"),
        "http_client": client,
        "allowed_senders": ["+15559876543"],
        "group_allowlist": ["g1"],
        "max_message_length": 8000,
        "max_reply_messages": 6,
    }
    config.update(overrides)
    adapter = SignalAdapter(config, dispatcher)
    adapter.collected = collected  # type: ignore[attr-defined]
    return adapter


async def _wait_events(adapter: SignalAdapter, count: int, timeout: float = 5.0) -> list[Any]:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if len(adapter.collected) >= count:  # type: ignore[attr-defined]
            return adapter.collected  # type: ignore[attr-defined]
        await asyncio.sleep(0.02)
    raise AssertionError(f"expected {count} events, got {len(adapter.collected)}")  # type: ignore[attr-defined]


# -- transport ---------------------------------------------------------------


async def test_rpc_roundtrip_ids_and_error_shapes() -> None:
    server = SignalServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    rpc = SignalRpcClient(f"{base}/api/v1/rpc", client=client)
    try:
        first = await rpc.call("send", {"account": ACCOUNT, "message": "one"})
        second = await rpc.call("send", {"account": ACCOUNT, "message": "two"})
        assert first["results"][0]["type"] == "SUCCESS"
        assert second["timestamp"] != first["timestamp"]
        assert [call["id"] for call in server.rpc_calls] == [1, 2]
        assert all(call["jsonrpc"] == "2.0" for call in server.rpc_calls)

        with pytest.raises(SignalRpcError) as rate_limited:
            await rpc.call("fail", {})
        assert rate_limited.value.code == -5
        assert rate_limited.value.retry_after == pytest.approx(3.0)

        with pytest.raises(SignalRpcError) as bad_protocol:
            await rpc.call("badproto", {})
        assert bad_protocol.value.code == -32600
    finally:
        await rpc.close()
        await client.aclose()
        await server.stop()


async def test_sse_increment_and_story_filter(tmp_path: Path) -> None:
    server = SignalServer()
    server.sse_events = [
        _envelope(timestamp=1_700_000_000_001, message="sse one"),
        {
            "envelope": {
                "sourceNumber": "+15559876543",
                "timestamp": 1_700_000_000_002,
                "storyMessage": {"message": "a story"},
            }
        },
    ]
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(base, tmp_path, client=client, enable_events=True)
    try:
        await adapter.start()
        events = await _wait_events(adapter, 1)
        assert [event.text for event in events] == ["sse one"]
        assert adapter.stats["ignored_story"] == 1
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


async def test_sse_backoff_sequence_with_injected_sleep() -> None:
    server = SignalServer()
    server.fail_events = True
    base = await server.start()
    delays: list[float] = []

    class StopBackoff(RuntimeError):  # noqa: N818 - local test sentinel
        pass

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        if len(delays) >= 6:
            raise StopBackoff

    client = httpx.AsyncClient(trust_env=False, timeout=5.0)
    rpc = SignalRpcClient(
        f"{base}/api/v1/rpc",
        events_url=f"{base}/api/v1/events",
        client=client,
        sleep_fn=fake_sleep,
        random_fn=lambda: 0.0,
    )
    try:
        with pytest.raises(StopBackoff):
            async for _event in rpc.events():
                pass
    finally:
        await rpc.close()
        await client.aclose()
        await server.stop()
    assert delays == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]


# -- inbound envelope rules --------------------------------------------------


async def test_envelope_self_echo_story_allowlist_quote_and_edit(tmp_path: Path) -> None:
    adapter = _adapter("http://127.0.0.1:1", tmp_path, client=httpx.AsyncClient(trust_env=False))
    try:
        # Self-authored message (not a sync message) is never dispatched.
        assert await adapter._handle_envelope(_envelope(sender=ACCOUNT)) is None
        assert adapter.stats["self_echo"] == 1

        # Story messages are ignored even when a dataMessage rides along.
        story = _envelope(message="story text")
        story["envelope"]["storyMessage"] = {"message": "story"}
        assert await adapter._handle_envelope(story) is None
        assert adapter.stats["ignored_story"] == 1

        # Non-allowlisted group is dropped and counted.
        assert await adapter._handle_envelope(_envelope(group_id="g2")) is None
        assert adapter.stats["group_denied"] == 1

        # Allowlisted group: group chat id, quote becomes reply_to/thread id.
        group_message = _envelope(
            timestamp=1_700_000_000_100,
            message="\uFFFC group hi",
            group_id="g1",
            extra={
                "mentions": [{"start": 0, "length": 1, "number": ACCOUNT}],
                "quote": {"id": 999, "author": "+15559876543", "text": "quoted"},
            },
        )
        event = await adapter._handle_envelope(group_message)
        assert event is not None
        assert event.chat_id == "group:g1"
        assert event.is_group is True
        assert event.is_mention is True
        assert event.text == f"@{ACCOUNT} group hi"
        assert event.reply_to_event_id == "999"
        assert event.thread_id == "999"
        assert event.mentions == [ACCOUNT]

        # Note to Self (syncMessage.sentMessage) is allowed ...
        note = {
            "envelope": {
                "sourceNumber": ACCOUNT,
                "sourceName": "Me",
                "timestamp": 1_700_000_000_200,
                "syncMessage": {
                    "sentMessage": {
                        "destinationNumber": ACCOUNT,
                        "timestamp": 1_700_000_000_201,
                        "message": "note to self",
                    }
                },
            }
        }
        note_event = await adapter._handle_envelope(note)
        assert note_event is not None
        assert note_event.text == "note to self"

        # ... but an echo of our own outbound timestamp is filtered.
        adapter._remember_sent_timestamp(1_700_000_000_301)
        echo = {
            "envelope": {
                "sourceNumber": ACCOUNT,
                "timestamp": 1_700_000_000_300,
                "syncMessage": {
                    "sentMessage": {
                        "destinationNumber": ACCOUNT,
                        "timestamp": 1_700_000_000_301,
                        "message": "our outbound",
                    }
                },
            }
        }
        assert await adapter._handle_envelope(echo) is None
        assert adapter.stats["self_echo"] == 2

        # editMessage normalizes to TEXT and flags the raw envelope.
        edit = {
            "envelope": {
                "sourceNumber": "+15559876543",
                "timestamp": 1_700_000_000_400,
                "editMessage": {
                    "targetSentTimestamp": 1_700_000_000_399,
                    "dataMessage": {"message": "edited text", "timestamp": 1_700_000_000_400},
                },
            }
        }
        edit_event = await adapter._handle_envelope(edit)
        assert edit_event is not None
        assert edit_event.kind is MessageType.TEXT
        assert edit_event.text == "edited text"
        assert edit_event.raw["edited"] is True
    finally:
        if adapter._client is not None:
            await adapter._client.aclose()


async def test_attachment_download_only_for_authorized_sender(tmp_path: Path) -> None:
    server = SignalServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(base, tmp_path, client=client, enable_events=False)
    try:
        await adapter.start()
        authorized = _envelope(
            timestamp=1_700_000_000_500,
            message="see attached",
            extra={
                "attachments": [
                    {"id": "att-1", "size": 24, "contentType": "image/png", "fileName": "p.png"}
                ]
            },
        )
        event = await adapter._handle_envelope(authorized)
        assert event is not None
        assert len(event.attachments) == 1
        attachment = event.attachments[0]
        assert attachment.kind is MessageType.IMAGE
        assert Path(attachment.local_path).is_file()
        assert Path(attachment.local_path).read_bytes().startswith(b"\x89PNG")
        assert server.attachment_requests == ["att-1"]

        unauthorized = _envelope(
            sender="+15550000000",
            timestamp=1_700_000_000_501,
            message="also attached",
            extra={"attachments": [{"id": "att-2", "size": 10, "contentType": "image/png"}]},
        )
        denied = await adapter._handle_envelope(unauthorized)
        assert denied is not None
        assert denied.attachments == []
        assert adapter.stats["attachment_denied"] == 1

        oversized = _envelope(
            timestamp=1_700_000_000_502,
            message="huge",
            extra={
                "attachments": [
                    {
                        "id": "att-3",
                        "size": 200 * 1024 * 1024,
                        "contentType": "application/zip",
                    }
                ]
            },
        )
        dropped = await adapter._handle_envelope(oversized)
        assert dropped is not None
        assert dropped.attachments == []
        assert adapter.stats["attachment_too_large"] == 1
        assert "att-3" not in server.attachment_requests
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


# -- UTF-16 formatting -------------------------------------------------------


def test_utf16_split_preserves_styles_across_chunk_boundaries() -> None:
    text = "A" + "\U0001F600" * 6 + "BCDEF"
    assert utf16_len(text) == 18
    styles = [
        SignalStyle(start=0, length=3, style="MONOSPACE"),
        SignalStyle(start=5, length=6, style="BOLD"),
    ]
    chunks = split_signal_formatted(text, 7, styles)
    assert len(chunks) > 1
    assert "".join(chunk.text for chunk in chunks) == text
    for chunk in chunks:
        assert chunk.utf16_length <= 7

    # Every localized style must describe exactly the same UTF-16 slice as the
    # full-message range it came from.
    chunk_start = 0
    for chunk in chunks:
        for style in chunk.styles:
            local = chunk.text.encode("utf-16-le")[
                style.start * 2 : (style.start + style.length) * 2
            ]
            whole = text.encode("utf-16-le")[
                (chunk_start + style.start) * 2 : (chunk_start + style.start + style.length) * 2
            ]
            assert local == whole
            assert style.start + style.length <= chunk.utf16_length
        chunk_start += chunk.utf16_length

    # The BOLD range started at full offset 5 (inside chunk 1) and must exist on
    # both sides of the 7-unit boundary: 2 units in chunk 1, 4 units later.
    bold_pieces = [
        (chunk.index, style.start, style.length)
        for chunk in chunks
        for style in chunk.styles
        if style.style == "BOLD"
    ]
    assert bold_pieces[0] == (1, 5, 2)
    assert sum(piece[2] for piece in bold_pieces) == 6

    # A single character wider than the limit is emitted whole, never dropped.
    emoji = "\U0001F600"
    single = split_signal_formatted(emoji, 1)
    assert [chunk.text for chunk in single] == [emoji]
    assert single[0].utf16_length == 2

    # The production cap: every chunk stays <= 8000 UTF-16 units even when
    # surrogate pairs straddle the boundary.
    long_text = "\U0001F600" * 3000 + "x" * 3000  # 9000 UTF-16 units
    production_chunks = split_signal_formatted(long_text, 8000)
    assert len(production_chunks) == 2
    assert all(chunk.utf16_length <= 8000 for chunk in production_chunks)
    assert "".join(chunk.text for chunk in production_chunks) == long_text


def test_markdown_to_signal_styles_and_utf16_offsets() -> None:
    text, styles = markdown_to_signal("## Title\n**bold** and `code` plus \U0001F600")
    assert text.startswith("Title\nbold and code plus")
    bold_styles = [style for style in styles if style.style == "BOLD"]
    monospace = [style for style in styles if style.style == "MONOSPACE"]
    assert bold_styles and monospace
    # The emoji follows the monospace run and shifts no earlier offset: UTF-16
    # offsets stay valid for a renderer that slices the UTF-16 string.
    encoded = text.encode("utf-16-le")
    title = min(bold_styles, key=lambda style: style.start)
    title_slice = encoded[title.start * 2 : (title.start + title.length) * 2]
    assert title_slice.decode("utf-16-le") == "Title"


# -- rate limiting -----------------------------------------------------------


async def test_attachment_token_bucket_recalibrates_from_retry_after() -> None:
    clock = {"now": 0.0}
    waits: list[float] = []

    def now() -> float:
        return clock["now"]

    async def fake_sleep(delay: float) -> None:
        waits.append(delay)
        clock["now"] += delay

    bucket = AttachmentTokenBucket(
        capacity=50, refill_interval=4.0, clock=now, sleep_fn=fake_sleep
    )
    assert await bucket.acquire(50) == pytest.approx(0.0)
    assert bucket.tokens == pytest.approx(0.0)

    waited_before = await bucket.acquire(1)
    assert waited_before == pytest.approx(4.0)

    bucket.feedback(2.0, attempted=1)
    assert bucket.refill_rate == pytest.approx(25.0)  # capacity / retry_after
    assert bucket.refill_interval == pytest.approx(0.04)
    assert bucket.paused_for == pytest.approx(2.0)

    waited_after = await bucket.acquire(1)
    assert waited_after == pytest.approx(2.0)  # the server pause window dominates
    assert waited_after != waited_before

    # The pause refilled the bucket to 50; taking 49 left one token missing.
    assert await bucket.acquire(50) == pytest.approx(0.04, abs=0.001)
    slowed = await bucket.acquire(1)
    assert slowed == pytest.approx(0.04, abs=0.001)


def test_extract_retry_after_from_error_shapes() -> None:
    structured = {
        "code": -5,
        "message": "RateLimitException",
        "data": {"response": {"results": [{"retryAfterSeconds": 2.5}]}},
    }
    assert extract_retry_after_seconds(structured) == pytest.approx(2.5)
    textual = {"code": -1, "message": "RateLimitException: Retry after 7 seconds"}
    assert extract_retry_after_seconds(textual) == pytest.approx(7.0)
    assert extract_retry_after_seconds({"message": "no hint"}) is None


# -- outbound ----------------------------------------------------------------


async def test_send_uses_utf16_chunks_styles_and_rpc_targets(tmp_path: Path) -> None:
    server = SignalServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(
        base,
        tmp_path,
        client=client,
        enable_events=False,
        max_message_length=25,
        max_reply_messages=10,
    )
    try:
        await adapter.start()
        content = "**bold** " + "word " * 12
        result = await adapter.send(
            "group:g1", content, reply_to="1700000000123", metadata={"quote_author": "+1555"}
        )
        assert result.ok is True
        expected_text, expected_styles = markdown_to_signal(redact_for_egress(content))
        expected_chunks = split_signal_formatted(expected_text, 25, expected_styles)
        assert len(server.sent_messages) == len(expected_chunks)
        for sent, chunk in zip(server.sent_messages, expected_chunks, strict=True):
            assert sent["groupId"] == "g1"
            assert utf16_len(sent["message"]) <= 25
            assert sent["message"] == chunk.text
            style_params = chunk.style_params()
            if len(style_params) == 1:
                assert [sent["textStyle"]] == style_params
            elif style_params:
                assert sent["textStyles"] == style_params
        assert server.sent_messages[0]["quote"]["id"] == 1700000000123
        assert server.sent_messages[0]["quote"]["author"] == "+1555"

        direct = await adapter.send("+15559876543", "plain")
        assert direct.ok is True
        assert server.sent_messages[-1]["recipient"] == ["+15559876543"]
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


async def test_send_falls_back_to_file_attachment(tmp_path: Path) -> None:
    server = SignalServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(
        base,
        tmp_path,
        client=client,
        enable_events=False,
        max_message_length=10,
        max_reply_messages=1,
    )
    try:
        await adapter.start()
        content = "complete reply that cannot fit in one short message"
        result = await adapter.send("+15559876543", content)
        assert result.ok is True
        assert len(server.sent_messages) == 1
        sent = server.sent_messages[0]
        assert len(sent["attachments"]) == 1
        assert server.uploaded_files == [redact_for_egress(content).encode("utf-8")]
        assert "完整回复见附件" in sent["message"]
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


async def test_send_rate_limit_marks_retryable_and_recalibrates(tmp_path: Path) -> None:
    server = SignalServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(base, tmp_path, client=client, enable_events=False)
    try:
        await adapter.start()
        server.rate_limit_next = True
        result = await adapter.send("+15559876543", "hello")
        assert result.ok is False
        assert result.retryable is True
        assert adapter._bucket.refill_rate == pytest.approx(25.0)
        assert adapter._bucket.paused_for > 0
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()
