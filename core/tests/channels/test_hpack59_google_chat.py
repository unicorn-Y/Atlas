"""HPACK-59 — Google Chat adapter: webhook ingress, thread counters, Cards v2."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp import web

from atlas.channels.adapters.google_chat.adapter import (
    REPLY_MESSAGE_FALLBACK_REPLY,
    REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD,
    GoogleChatAdapter,
    _normalize_reply_option,
)
from atlas.channels.adapters.google_chat.cards import (
    build_cards_v2,
    markdown_to_chat_dialect,
    validate_cards_v2,
)
from atlas.channels.adapters.google_chat.thread_store import ThreadStore
from atlas.channels.contract import ChannelAdapterError, MessageType

pytestmark = pytest.mark.unit

SPACE = "spaces/AAA"
THREAD = "spaces/AAA/threads/T1"
VERIFY_TOKEN = "verify-me"


class ChatServer:
    """Loopback Chat REST endpoint plus a real webhook receiver."""

    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []
        self.adapter: GoogleChatAdapter | None = None
        self.fail_status = 0
        self._runner: web.AppRunner | None = None
        self.base = ""

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/webhook", self._webhook)
        app.router.add_post("/v1/{tail:.*}", self._messages)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        server = site._server
        assert server is not None
        self.base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        return self.base

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def _webhook(self, request: web.Request) -> web.Response:
        assert self.adapter is not None
        body = await request.json()
        try:
            result = await self.adapter.handle_webhook(dict(request.headers), body)
        except ChannelAdapterError as exc:
            return web.json_response({"error": str(exc)}, status=401)
        return web.json_response(result or {"ok": False})

    async def _messages(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.posts.append(
            {
                "path": request.path,
                "query": dict(request.query),
                "body": body,
                "authorization": request.headers.get("Authorization", ""),
            }
        )
        if self.fail_status:
            status = self.fail_status
            self.fail_status = 0
            return web.json_response({"error": "unavailable"}, status=status)
        prefix = request.path.rsplit("/messages", 1)[0]
        return web.json_response({"name": f"{prefix}/messages/{len(self.posts)}"})


def _event(
    *,
    name: str = "spaces/AAA/messages/1",
    thread: str = THREAD,
    text: str = "hello",
    sender_type: str = "HUMAN",
    space: str = SPACE,
    annotations: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "name": name,
        "thread": {"name": thread},
        "sender": {"name": "users/42", "displayName": "Ada", "type": sender_type},
        "text": text,
        "createTime": "2026-01-01T00:00:00Z",
    }
    if annotations:
        message["annotations"] = annotations
    if attachments:
        message["attachment"] = attachments
    return {"type": "MESSAGE", "space": {"name": space}, "message": message}


def _adapter(
    server: ChatServer,
    tmp_path: Path,
    *,
    client: httpx.AsyncClient,
    **overrides: Any,
) -> GoogleChatAdapter:
    collected: list[Any] = []

    async def dispatcher(event: Any) -> None:
        collected.append(event)

    config: dict[str, Any] = {
        "project_id": "atlas-test",
        "access_token": "test-token",
        "webhook_verification_token": VERIFY_TOKEN,
        "account": "bot@example.com",
        "space_allowlist": [SPACE],
        "state_path": str(tmp_path / "threads.sqlite3"),
        "api_base": f"{server.base}/v1",
        "http_client": client,
        "max_message_length": 4000,
    }
    config.update(overrides)
    adapter = GoogleChatAdapter(config, dispatcher)
    adapter.collected = collected  # type: ignore[attr-defined]
    return adapter


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {VERIFY_TOKEN}", "Content-Type": "application/json"}


# -- thread store ------------------------------------------------------------


def test_thread_store_survives_reopen(tmp_path: Path) -> None:
    path = tmp_path / "threads.sqlite3"
    store = ThreadStore(path)
    assert store.record_inbound(SPACE, THREAD) == 1
    assert store.is_side_thread(SPACE, THREAD) is False
    assert store.record_inbound(SPACE, THREAD) == 2
    assert store.is_side_thread(SPACE, THREAD) is True
    store.close()

    reopened = ThreadStore(path)
    try:
        assert reopened.get_count(SPACE, THREAD) == 2
        assert reopened.is_side_thread(SPACE, THREAD) is True
        assert reopened.record_inbound(SPACE, THREAD) == 3
        assert reopened.list_counts() == {SPACE: {THREAD: 3}}
    finally:
        reopened.close()


# -- webhook ingress ---------------------------------------------------------


async def test_webhook_thread_counts_side_threads_and_restart(tmp_path: Path) -> None:
    server = ChatServer()
    base = await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(server, tmp_path, client=client)
    server.adapter = adapter
    try:
        await adapter.start()
        first = await client.post(
            f"{base}/webhook", headers=_auth_headers(), json=_event(text="first")
        )
        assert first.status_code == 200
        assert first.json()["is_side_thread"] is False
        event = adapter.collected[0]  # type: ignore[attr-defined]
        assert event.chat_id == SPACE
        assert event.thread_id == THREAD
        assert event.raw["is_side_thread"] is False
        assert event.raw["thread_count"] == 1
        assert event.sender_is_bot is False
        assert event.ts > 0

        second = await client.post(
            f"{base}/webhook", headers=_auth_headers(), json=_event(text="second")
        )
        assert second.json()["is_side_thread"] is True
        assert adapter.collected[1].raw["thread_count"] == 2  # type: ignore[attr-defined]
        assert adapter.stats["side_thread"] == 1

        # Mentions and attachments normalize onto the event.
        third = await client.post(
            f"{base}/webhook",
            headers=_auth_headers(),
            json=_event(
                name="spaces/AAA/messages/3",
                text="",
                annotations=[
                    {
                        "type": "USER_MENTION",
                        "userMention": {"user": {"name": "users/999"}},
                    }
                ],
                attachments=[{"contentType": "image/png", "name": "p.png"}],
            ),
        )
        assert third.status_code == 200
        assert adapter.collected[2].is_mention is True  # type: ignore[attr-defined]
        assert adapter.collected[2].mentions == ["users/999"]  # type: ignore[attr-defined]
        assert adapter.collected[2].kind is MessageType.IMAGE  # type: ignore[attr-defined]

        # A forged bearer token is rejected before any normalization.
        forged = await client.post(
            f"{base}/webhook",
            headers={"Authorization": "Bearer wrong"},
            json=_event(name="spaces/AAA/messages/4"),
        )
        assert forged.status_code == 401

        # Bot echoes and non-allowlisted spaces never reach the dispatcher.
        bot_echo = await client.post(
            f"{base}/webhook",
            headers=_auth_headers(),
            json=_event(name="spaces/AAA/messages/5", sender_type="BOT"),
        )
        assert bot_echo.status_code == 200
        assert bot_echo.json() == {"ok": False}
        other_space = await client.post(
            f"{base}/webhook",
            headers=_auth_headers(),
            json=_event(name="spaces/AAA/messages/6", space="spaces/ZZZ"),
        )
        assert other_space.json() == {"ok": False}
        assert adapter.stats["space_denied"] == 1
        assert len(adapter.collected) == 3  # type: ignore[attr-defined]

        # Simulated restart: a new adapter with the same state file must read the
        # same counts, so an engaged third message is still a side thread.
        await adapter.stop()
        restarted = _adapter(server, tmp_path, client=client)
        server.adapter = restarted
        await restarted.start()
        fourth = await client.post(
            f"{base}/webhook",
            headers=_auth_headers(),
            json=_event(name="spaces/AAA/messages/7", text="after restart"),
        )
        assert fourth.json()["is_side_thread"] is True
        assert restarted.collected[0].raw["thread_count"] == 4  # type: ignore[attr-defined]
        await restarted.stop()
    finally:
        await client.aclose()
        await server.stop()


# -- outbound ----------------------------------------------------------------


async def test_send_uses_fallback_reply_option_thread_and_dialect(tmp_path: Path) -> None:
    server = ChatServer()
    await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(server, tmp_path, client=client, max_message_length=30)
    try:
        await adapter.start()
        result = await adapter.send(
            SPACE,
            "**bold** and [x](https://e.co)",
            reply_to=THREAD,
        )
        assert result.ok is True
        post = server.posts[-1]
        assert post["path"] == f"/v1/{SPACE}/messages"
        assert (
            post["query"]["messageReplyOption"]
            == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
        )
        assert post["body"]["thread"]["name"] == THREAD
        assert post["body"]["text"] == "*bold* and <https://e.co|x>"
        assert post["authorization"] == "Bearer test-token"
        assert result.message_id.endswith("/messages/1")

        # Long replies are chunked markdown-aware, never truncated.
        long_text = "word " * 20
        long_result = await adapter.send(SPACE, long_text)
        assert long_result.ok is True
        long_posts = server.posts[-len(split_piece_count(long_text, 30)) :]
        assert "".join(post["body"]["text"] for post in long_posts) == long_text
        assert all(len(post["body"]["text"]) <= 30 for post in long_posts)

        # 5xx is retryable for the delivery ledger.
        server.fail_status = 503
        retryable = await adapter.send(SPACE, "retry me")
        assert retryable.ok is False
        assert retryable.retryable is True
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


def split_piece_count(text: str, limit: int) -> list[str]:
    from atlas.channels.chunking import chunk_markdown

    return chunk_markdown(markdown_to_chat_dialect(text), limit)


async def test_send_card_schema_and_long_text_degradation(tmp_path: Path) -> None:
    server = ChatServer()
    await server.start()
    client = httpx.AsyncClient(trust_env=False, timeout=10.0)
    adapter = _adapter(server, tmp_path, client=client, max_message_length=12)
    try:
        await adapter.start()
        card_result = await adapter.send_card(
            SPACE,
            text="**hi**",
            title="Title",
            subtitle="Sub",
            card_id="card-1",
            card_sections=[
                {
                    "header": "Section",
                    "widgets": [
                        {"type": "text", "text": "line **x**"},
                        {"type": "decorated_text", "text": "decor", "top_label": "Top"},
                        {
                            "type": "buttons",
                            "buttons": [
                                {
                                    "text": "Go",
                                    "action": "atlas_go",
                                    "parameters": {"b": "2", "a": "1"},
                                }
                            ],
                        },
                    ],
                }
            ],
        )
        assert card_result.ok is True
        body = server.posts[-1]["body"]
        cards = body["cardsV2"]
        assert validate_cards_v2(cards) is True
        card = cards[0]["card"]
        assert cards[0]["cardId"] == "card-1"
        assert card["header"] == {"title": "Title", "subtitle": "Sub"}
        assert card["sections"][0]["widgets"][0]["textParagraph"]["text"] == "*hi*"
        section = card["sections"][1]
        assert section["header"] == "Section"
        assert set(section["widgets"][0]) == {"textParagraph"}
        assert set(section["widgets"][1]) == {"decoratedText"}
        assert section["widgets"][1]["decoratedText"]["topLabel"] == "Top"
        button = section["widgets"][2]["buttonList"]["buttons"][0]
        assert button["text"] == "Go"
        assert button["onClick"]["action"]["function"] == "atlas_go"
        assert button["onClick"]["action"]["parameters"] == [
            {"key": "a", "value": "1"},
            {"key": "b", "value": "2"},
        ]
        assert (
            server.posts[-1]["query"]["messageReplyOption"]
            == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
        )

        # Text over the platform ceiling degrades to complete text chunks.
        oversized = "x" * 40
        degraded = await adapter.send_card(
            SPACE,
            text=oversized,
            card_sections=[{"widgets": [{"type": "text", "text": "ignored"}]}],
        )
        assert degraded.ok is True
        degraded_posts = server.posts[-len(split_piece_count(oversized, 12)) :]
        assert all("cardsV2" not in post["body"] for post in degraded_posts)
        assert "".join(post["body"]["text"] for post in degraded_posts) == oversized
    finally:
        await adapter.stop()
        await client.aclose()
        await server.stop()


# -- dialect / cards units ---------------------------------------------------


def test_dialect_conversion_and_invisible_stripping() -> None:
    assert markdown_to_chat_dialect("**bold**") == "*bold*"
    assert markdown_to_chat_dialect("## 标题") == "*标题*"
    assert markdown_to_chat_dialect("[text](https://example.com)") == (
        "<https://example.com|text>"
    )
    assert markdown_to_chat_dialect("a\u200bb\u200dc\ufe0f") == "abc"
    assert markdown_to_chat_dialect("`**literal**`") == "`**literal**`"
    fenced = "```python\n**kept**\n```"
    assert markdown_to_chat_dialect(fenced) == fenced


def test_reply_option_alias_maps_to_wire_enum() -> None:
    """The contract literal is accepted but never sent verbatim to Chat REST."""
    assert REPLY_MESSAGE_FALLBACK_REPLY == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    assert _normalize_reply_option(None) == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    assert (
        _normalize_reply_option("REPLY_MESSAGE_FALLBACK_REPLY")
        == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    )
    assert _normalize_reply_option("MESSAGE_REPLY_OPTION_UNSPECIFIED") == (
        REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD
    )
    assert _normalize_reply_option("REPLY_MESSAGE_OR_FAIL") == "REPLY_MESSAGE_OR_FAIL"
    async def noop(_event: Any) -> None:
        return None

    adapter = GoogleChatAdapter(
        {"message_reply_option": "REPLY_MESSAGE_FALLBACK_REPLY"}, noop
    )
    assert adapter.reply_option == REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD


def test_build_cards_v2_rejects_unrestricted_widgets() -> None:
    cards = build_cards_v2(title="T", text="hello")
    assert validate_cards_v2(cards) is True
    with pytest.raises(ValueError):
        build_cards_v2(text="", sections=[{"widgets": [{"image": {"imageUrl": "x"}}]}])
    with pytest.raises(ValueError):
        build_cards_v2(text="", sections=[])
