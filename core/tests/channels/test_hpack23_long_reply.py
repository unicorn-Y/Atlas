"""HPACK-23 / E-23 — long replies are chunked or filed, never truncated."""

from __future__ import annotations

import json
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from atlas.channels import adapters as adapters_package
from atlas.channels.adapters import dingtalk, email as email_module, slack, telegram, webhook, wecom, whatsapp
from atlas.channels.chunking import (
    DEFAULT_MAX_REPLY_MESSAGES,
    chunk_markdown,
    fence_state_after,
    plan_long_reply,
)
from atlas.channels.contract import MessageEvent

pytestmark = pytest.mark.unit

TAIL_MARKER = "结尾标记 END-OF-REPLY-42"


def build_long_text() -> str:
    """>40k chars: fenced code, pipe table, a long URL, Chinese prose."""
    code_lines = "\n".join(
        f"print('代码行 {index} — 中文说明 with unicode ✓')" for index in range(560)
    )
    code = "```python\n" + code_lines + "\n```"
    table = (
        "| 名称 | 数值 | 说明 |\n| --- | --- | --- |\n"
        + "\n".join(
            f"| 项目{index} | {index * 13} | 中文表格说明 {index} |" for index in range(160)
        )
    )
    link = "https://example.com/atlas/" + ("segment-" * 40) + "?q=中文查询&x=1"
    paragraphs = "\n\n".join(
        f"第 {index} 段：" + "这是用于验证长回复分块的中文正文。" * 8
        for index in range(100)
    )
    return (
        "长回复开场白：以下内容必须完整送达，不允许任何截断。\n\n"
        + code
        + "\n\n## 表格\n\n"
        + table
        + "\n\n## 链接\n\n"
        + link
        + "\n\n## 正文\n\n"
        + paragraphs
        + "\n\n"
        + TAIL_MARKER
    )


LONG_TEXT = build_long_text()


def is_subsequence(needle: str, haystack: str) -> bool:
    iterator = iter(haystack)
    return all(char in iterator for char in needle)


async def _noop(_event: MessageEvent) -> None:
    return None


# ---------------------------------------------------------------------------
# chunk planner
# ---------------------------------------------------------------------------


def test_long_text_fixture_is_actually_long() -> None:
    assert len(LONG_TEXT) >= 40_000


def test_plan_long_reply_is_complete_and_bounded() -> None:
    plan = plan_long_reply(LONG_TEXT, 4096, DEFAULT_MAX_REPLY_MESSAGES)
    assert plan.as_file is True, "40k chars at 4096/6 messages must become a file"
    assert plan.count > DEFAULT_MAX_REPLY_MESSAGES
    assert max(len(piece) for piece in plan.messages) <= 4096
    joined = "".join(plan.messages)
    assert is_subsequence(LONG_TEXT, joined)
    assert all(not fence_state_after(piece)[0] for piece in plan.messages)
    assert TAIL_MARKER in joined


def test_chunk_markdown_repeats_table_header_and_closes_fences() -> None:
    table = "| a | b |\n| --- | --- |\n" + "\n".join(
        f"| v{index} | 中文 {index} |" for index in range(120)
    )
    pieces = chunk_markdown(table, 240)
    assert len(pieces) > 1
    assert all(len(piece) <= 240 for piece in pieces)
    assert all(piece.startswith("| a | b |") for piece in pieces)
    assert is_subsequence(table, "".join(pieces))

    fenced = "```js\n" + "\n".join(f"const v{index} = {index};" for index in range(120)) + "\n```"
    pieces = chunk_markdown(fenced, 200)
    assert len(pieces) > 1
    assert all(not fence_state_after(piece)[0] for piece in pieces)
    assert all(piece.startswith("```js") for piece in pieces)
    assert is_subsequence(fenced, "".join(pieces))


def test_chunk_markdown_never_cuts_a_url_under_the_limit() -> None:
    url = "https://example.com/" + "a" * 200 + "/tail?q=1"
    text = ("开头 " * 200) + url + (" 结尾" * 200)
    pieces = chunk_markdown(text, 300)
    for piece in pieces:
        assert not ("https://example.com/" in piece and url not in piece)


# ---------------------------------------------------------------------------
# Telegram: file upload over the cap, chunked messages below it
# ---------------------------------------------------------------------------


class _TelegramCapture:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def transport(self) -> httpx.MockTransport:
        async def respond(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if "sendDocument" in str(request.url):
                return httpx.Response(200, json={"ok": True, "result": {"message_id": 901}})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

        return httpx.MockTransport(respond)

    def send_message_payloads(self) -> list[dict]:
        return [
            json.loads(request.content.decode("utf-8"))
            for request in self.requests
            if "/sendMessage" in str(request.url)
        ]


async def test_telegram_files_a_reply_over_the_message_cap(tmp_path) -> None:
    capture = _TelegramCapture()
    client = httpx.AsyncClient(transport=capture.transport())
    adapter = telegram.TelegramAdapter(
        {"bot_token": "123:secret", "state_path": str(tmp_path / "tg.db")},
        _noop,
    )
    adapter._client = client
    try:
        result = await adapter.send("100", LONG_TEXT, reply_to="55")
        assert result.ok and result.message_id == "901"
        document_calls = [
            request for request in capture.requests if "sendDocument" in str(request.url)
        ]
        assert len(document_calls) == 1
        assert not capture.send_message_payloads()
        assert TAIL_MARKER.encode("utf-8") in document_calls[0].content
        assert len(document_calls[0].content) >= len(LONG_TEXT.encode("utf-8"))
    finally:
        await client.aclose()


async def test_telegram_chunks_every_character_when_under_the_cap(tmp_path) -> None:
    capture = _TelegramCapture()
    client = httpx.AsyncClient(transport=capture.transport())
    adapter = telegram.TelegramAdapter(
        {"bot_token": "123:secret", "state_path": str(tmp_path / "tg.db")},
        _noop,
    )
    adapter._client = client
    adapter.max_reply_messages = 100  # keep the chunk path so every piece is observable
    try:
        result = await adapter.send("100", LONG_TEXT, reply_to="55")
        assert result.ok
        payloads = capture.send_message_payloads()
        assert len(payloads) > 6
        assert all(len(payload["text"]) <= adapter.max_message_length for payload in payloads)
        assert payloads[0].get("reply_to_message_id") == 55
        assert all("reply_to_message_id" not in payload for payload in payloads[1:])
        assert TAIL_MARKER in payloads[-1]["text"]
        assert is_subsequence(LONG_TEXT, "".join(payload["text"] for payload in payloads))
    finally:
        await client.aclose()


async def test_telegram_redacts_secrets_on_egress(tmp_path) -> None:
    capture = _TelegramCapture()
    client = httpx.AsyncClient(transport=capture.transport())
    adapter = telegram.TelegramAdapter(
        {"bot_token": "123:secret", "state_path": str(tmp_path / "tg.db")},
        _noop,
    )
    adapter._client = client
    try:
        await adapter.send("100", 'password="hunter2hunter2"')
        payload = capture.send_message_payloads()[0]
        assert "hunter2hunter2" not in payload["text"]
        assert "***" in payload["text"]
    finally:
        await client.aclose()


# ---------------------------------------------------------------------------
# Slack: uploader present / absent
# ---------------------------------------------------------------------------


class _SlackWeb:
    def __init__(self, upload: bool = True) -> None:
        self.upload = upload
        self.calls: list[dict] = []
        self.uploads: list[dict] = []

    async def chat_postMessage(self, **payload):
        self.calls.append(payload)
        return SimpleNamespace(data={"ok": True, "ts": "1770.1"})

    async def files_upload_v2(self, **payload):
        if not self.upload:
            raise RuntimeError("upload rejected")
        self.uploads.append(payload)
        return SimpleNamespace(data={"ok": True, "file": {"id": "F123"}})


async def test_slack_uploads_one_file_over_the_plan_cap() -> None:
    web = _SlackWeb(upload=True)
    adapter = slack.SlackAdapter({}, _noop)
    adapter._web = web
    adapter.max_reply_messages = 1
    result = await adapter.send("C1", LONG_TEXT)
    assert result.ok and result.message_id == "F123"
    assert len(web.uploads) == 1
    assert web.uploads[0]["content"] == LONG_TEXT.encode("utf-8")
    assert not web.calls


async def test_slack_falls_back_to_complete_chunks_when_upload_fails() -> None:
    web = _SlackWeb(upload=False)
    adapter = slack.SlackAdapter({}, _noop)
    adapter._web = web
    adapter.max_reply_messages = 1
    result = await adapter.send("C1", LONG_TEXT)
    assert result.ok
    assert is_subsequence(LONG_TEXT, "".join(call["text"] for call in web.calls))
    assert all(len(call["text"]) <= adapter.max_message_length for call in web.calls)


# ---------------------------------------------------------------------------
# Email: long body / attachment fallback
# ---------------------------------------------------------------------------


class _Smtp:
    def __init__(self) -> None:
        self.sent: list[EmailMessage] = []

    def login(self, *_args, **_kwargs) -> None:
        return None

    def send_message(self, message) -> None:
        self.sent.append(message)

    def quit(self) -> None:
        return None


def _email_adapter(tmp_path) -> tuple[object, _Smtp]:
    smtp = _Smtp()
    adapter = email_module.EmailAdapter(
        {
            "user": "atlas@example.com",
            "password": "pw",
            "smtp_factory": lambda: smtp,
            "state_path": str(tmp_path / "email.db"),
        },
        _noop,
    )
    return adapter, smtp


async def test_email_sends_full_body_when_it_fits(tmp_path) -> None:
    adapter, smtp = _email_adapter(tmp_path)
    adapter.max_message_length = 200_000
    result = await adapter.send("to@example.com", LONG_TEXT)
    assert result.ok
    assert len(smtp.sent) == 1
    assert str(smtp.sent[0].get_content()).rstrip("\n") == LONG_TEXT
    assert TAIL_MARKER in str(smtp.sent[0].get_content())


async def test_email_attaches_the_whole_reply_over_the_cap(tmp_path) -> None:
    adapter, smtp = _email_adapter(tmp_path)
    adapter.max_message_length = 10_000
    adapter.max_reply_messages = 2
    result = await adapter.send("to@example.com", LONG_TEXT)
    assert result.ok
    assert len(smtp.sent) == 1
    attachments = list(smtp.sent[0].iter_attachments())
    assert attachments and attachments[0].get_filename() == "atlas-reply.md"
    payload = attachments[0].get_payload(decode=True).decode("utf-8")
    assert payload == LONG_TEXT
    assert TAIL_MARKER in payload


# ---------------------------------------------------------------------------
# Webhook adapter: every chunk is a complete signed envelope
# ---------------------------------------------------------------------------


async def test_webhook_adapter_sends_all_chunks() -> None:
    captured: list[dict] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, headers={"x-atlas-message-id": f"m{len(captured)}"})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

    adapter = webhook.WebhookAdapter(
        {"url": "https://sink.example.com/hook", "secret": "s3cret", "client_factory": factory},
        _noop,
    )
    await adapter.start()
    try:
        adapter.max_message_length = 10_000
        adapter.max_reply_messages = 50
        result = await adapter.send("room", LONG_TEXT)
        assert result.ok and result.message_id == "m1"
        assert len(captured) > 1
        assert all(len(item["text"]) <= 10_000 for item in captured)
        assert is_subsequence(LONG_TEXT, "".join(item["text"] for item in captured))
        assert TAIL_MARKER in captured[-1]["text"]
        assert all(item.get("reply_to") == "" for item in captured[1:])
    finally:
        await adapter.stop()


# ---------------------------------------------------------------------------
# DingTalk robot webhook / WeCom byte chunks / WhatsApp bridge
# ---------------------------------------------------------------------------


class _SimpleHttp:
    def __init__(self, responses=None) -> None:
        self.posts: list[dict] = []
        self.responses = list(responses or [])

    async def post(self, url, json=None, timeout=None):
        self.posts.append(json)
        payload = self.responses[min(len(self.posts) - 1, len(self.responses) - 1)] if self.responses else {"errcode": 0}
        return SimpleNamespace(status_code=200, text="", json=lambda: payload)

    async def get(self, url, params=None):
        return SimpleNamespace(json=lambda: {"errcode": 0, "access_token": "TOKEN", "expires_in": 7200})


async def test_dingtalk_sends_all_chunks_without_slicing() -> None:
    http = _SimpleHttp()
    adapter = dingtalk.DingTalkAdapter(
        {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=x"}, _noop)
    adapter._http_client = http
    adapter.max_message_length = 10_000
    adapter.max_reply_messages = 50
    result = await adapter.send("chat", LONG_TEXT)
    assert result.ok
    assert len(http.posts) > 1
    joined = "".join(post["markdown"]["text"] for post in http.posts)
    assert is_subsequence(LONG_TEXT, joined)
    assert TAIL_MARKER in joined


async def test_wecom_byte_chunks_cover_the_whole_text() -> None:
    http = _SimpleHttp()
    adapter = wecom.WeComAdapter(
        {"apps": [{"name": "default", "corp_id": "corp1", "corp_secret": "s",
                   "agent_id": "1", "token": "tok", "encoding_aes_key": "x" * 43}]},
        _noop,
    )
    adapter._http_client = http
    adapter._BUCKET_NORMAL_TOKENS = 10_000
    text = "中文长回复内容。" * 700  # 4,900 chars -> several 2048-byte chunks
    result = await adapter.send("corp1:user1", text)
    assert result.ok
    contents = [post["text"]["content"] for post in http.posts]
    assert len(contents) > 1
    assert "".join(contents) == text
    assert all(len(item.encode("utf-8")) <= 2048 for item in contents)


async def test_whatsapp_chunks_and_files_long_replies(tmp_path) -> None:
    adapter = whatsapp.WhatsAppAdapter(
        {"account": "main", "state_path": str(tmp_path / "wa")}, _noop)
    calls: list[dict] = []

    async def fake_request(payload):
        calls.append(payload)
        return {"message_id": f"wa{len(calls)}"}

    adapter._request = fake_request  # instance seam, no mock library
    adapter.max_message_length = 2_000
    adapter.max_reply_messages = 100
    result = await adapter.send("111@s.whatsapp.net", LONG_TEXT)
    assert result.ok
    texts = [call["text"] for call in calls if call.get("attachment") is None]
    assert len(texts) > 6
    assert all(len(text) <= 2_000 for text in texts)
    assert is_subsequence(LONG_TEXT, "".join(texts))
    assert calls[0]["reply_to"] == ""  # no reply anchor passed
    # Third call onwards must not re-attach anything.
    assert all(call.get("attachment") is None for call in calls[1:])

    calls.clear()
    adapter.max_reply_messages = 1
    adapter.max_message_length = 2_000
    result = await adapter.send("111@s.whatsapp.net", LONG_TEXT)
    assert result.ok
    assert len(calls) == 1
    attachment = calls[0]["attachment"]
    assert attachment["filename"] == "atlas-reply.md"
    content = Path(attachment["path"]).read_text(encoding="utf-8")
    assert content == LONG_TEXT


# ---------------------------------------------------------------------------
# Source guard: no adapter may slice reply text again
# ---------------------------------------------------------------------------


def test_no_adapter_slices_reply_content() -> None:
    directory = Path(adapters_package.__file__).parent
    names = ["dingtalk.py", "email.py", "feishu.py", "slack.py", "telegram.py",
             "webhook.py", "wecom.py", "whatsapp.py"]
    forbidden = [
        r"\[\s*:\s*MAX_TEXT_LENGTH\s*\]",
        r"\[\s*:\s*(?:self\.)?max_message_length\s*\]",
        r"\[\s*:\s*_?(?:MAX|max)_MESSAGE_LENGTH\s*\]",
    ]
    import re

    for name in names:
        source = (directory / name).read_text(encoding="utf-8")
        for pattern in forbidden:
            assert not re.search(pattern, source), f"{name} still slices reply text: {pattern}"
        assert "plan_long_reply(" in source, f"{name} does not route replies through the plan"
        assert "redact_for_egress" in source, f"{name} does not redact egress"