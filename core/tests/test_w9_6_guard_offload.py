"""W9-6: repeat-tool reminder, image offload, outline/export/quotes."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from atlas.api import message_quotes, session_extras_router
from atlas.engine.agent.compaction_image_offload import (
    offload_compaction_images,
    resolve_offloaded_image,
)
from atlas.engine.kernel.stuck import RepeatToolReminder


@pytest.mark.unit
def test_repeat_reminder_marks_exact_repeats_and_consecutive_failures() -> None:
    guard = RepeatToolReminder(consecutive_failures=4)
    notices = [
        guard.observe("read_file", {"path": "a.txt"}, {"data": {}}, is_error=True)
        for _ in range(3)
    ]
    assert notices[0] is None and notices[1] is None
    assert notices[2] is not None and RepeatToolReminder.MARKER in notices[2]


@pytest.mark.unit
def test_repeat_reminder_flags_four_consecutive_failures_and_resets_on_success() -> None:
    guard = RepeatToolReminder(thresholds=(10,), consecutive_failures=4)
    results = [
        guard.observe("local_shell", {"command": f"cmd-{index}"}, {"error": "x"}, is_error=True)
        for index in range(4)
    ]
    assert results[:3] == [None, None, None]
    assert results[3] is not None and RepeatToolReminder.MARKER in results[3]
    assert "failed 4 times" in results[3]
    guard.observe("local_shell", {"command": "ok"}, {"data": {}}, is_error=False)
    assert guard.observe(
        "local_shell", {"command": "again"}, {"error": "x"}, is_error=True,
    ) is None
    guard.reset()
    assert guard.observe("local_shell", {"command": "x"}, {"error": "x"}, is_error=True) is None


@pytest.mark.unit
def test_image_offload_only_touches_old_large_data_urls(tmp_path: Path) -> None:
    payload = b"x" * 80_000
    data_url = "data:image/png;base64," + base64.b64encode(payload).decode("ascii")
    old_message = {
        "role": "user",
        "content": [
            {"type": "text", "text": "look at this"},
            {"type": "image_url", "image_url": {"url": data_url}},
        ],
    }
    recent_message = {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": data_url}}],
    }
    small_message = {
        "role": "user",
        "content": [{"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + base64.b64encode(b"tiny").decode("ascii"),
        }}],
    }
    messages = [old_message, small_message, recent_message]
    output, stats = offload_compaction_images(
        messages, store_dir=tmp_path / "images", keep_recent_messages=1,
    )
    assert stats["offloaded_images"] == 1
    replaced = output[0]["content"][1]
    assert replaced["type"] == "text" and "已卸载的图片" in replaced["text"]
    assert output[1]["content"][0]["type"] == "image_url"
    assert output[2]["content"][0]["type"] == "image_url"
    assert output[0] is not old_message
    path_line = replaced["text"].split("本地文件 ", 1)[1].split("；sha256", 1)[0]
    data, media = resolve_offloaded_image(path_line)
    assert data == payload and media == "image/png"


@pytest.mark.unit
def test_image_offload_accepts_anthropic_base64_blocks(tmp_path: Path) -> None:
    payload = b"y" * 70_000
    messages = [
        {"role": "user", "content": [{
            "type": "image",
            "source": {
                "type": "base64", "media_type": "image/jpeg",
                "data": base64.b64encode(payload).decode("ascii"),
            },
        }]},
        {"role": "user", "content": "recent"},
    ]
    output, stats = offload_compaction_images(
        messages, store_dir=tmp_path / "images", keep_recent_messages=1,
    )
    assert stats["offloaded_images"] == 1
    assert output[0]["content"][0]["type"] == "text"


def _transcript() -> list[dict]:
    return [
        {"id": "m1", "role": "user", "created_at": "2026-01-01T00:00:00Z",
         "content": "write a report", "metadata": {}},
        {"id": "m2", "role": "assistant", "created_at": "2026-01-01T00:00:01Z",
         "content": "working", "metadata": {"tool_calls": [
             {"function": {"name": "write_file"}},
         ]}},
        {"id": "m3", "role": "tool", "created_at": "2026-01-01T00:00:02Z",
         "content": '{"is_error": true}', "metadata": {"tool_name": "write_file"}},
        {"id": "m4", "role": "user", "created_at": "2026-01-01T00:00:03Z",
         "content": "thanks", "metadata": {}},
        {"id": "m5", "role": "assistant", "created_at": "2026-01-01T00:00:04Z",
         "content": "done", "metadata": {"artifacts": ["a.md"]}},
    ]


@pytest.mark.unit
def test_outline_groups_turns_and_flags_errors() -> None:
    outline = session_extras_router.build_outline("conv-1", _transcript())
    assert outline["turn_count"] == 2
    first = outline["turns"][0]
    assert first["turn_index"] == 1
    assert "write a report" in first["user_summary"]
    assert "write_file" in first["tools"]
    assert first["artifact_count"] >= 1
    assert first["has_error"] is True
    second = outline["turns"][1]
    assert second["has_error"] is False


def _fake_scrub(value, key=""):
    if isinstance(value, dict):
        return {item: _fake_scrub(child, str(item)) for item, child in value.items()}
    if isinstance(value, list):
        return [_fake_scrub(child, key) for child in value]
    if isinstance(value, str):
        return value.replace("TOPSECRET", "[redacted]")
    return value


@pytest.mark.unit
def test_export_scrubs_secrets(monkeypatch) -> None:
    monkeypatch.setattr("atlas.secrets_store.scrub", _fake_scrub)
    messages = _transcript()
    messages[0]["content"] = "the key is TOPSECRET"
    payload = session_extras_router._export_payload("conv-1", messages)
    assert "TOPSECRET" not in str(payload)
    markdown = session_extras_router._markdown("conv-1", messages)
    assert "TOPSECRET" not in markdown
    assert "[redacted]" in markdown


@pytest.mark.unit
def test_export_response_returns_redacted_markdown(monkeypatch) -> None:
    monkeypatch.setattr("atlas.secrets_store.scrub", _fake_scrub)
    messages = _transcript()
    messages[0]["content"] = "TOPSECRET"
    response = session_extras_router.build_export_response("conv-1", messages, "markdown")
    body = response.body.decode("utf-8")
    assert "TOPSECRET" not in body
    assert "[redacted]" in body
    assert response.headers["content-disposition"].endswith('.md"')


@pytest.mark.unit
def test_quotes_resolve_only_within_the_conversation() -> None:
    from atlas.config import DATA_ROOT
    from atlas.engine.session_sync import append_session_message

    home = DATA_ROOT / "engine"
    quoted_id = append_session_message(home, "conv-a", "user", "the quoted fact")
    assert message_quotes.resolve_quoted_messages("conv-a", [quoted_id])
    assert message_quotes.resolve_quoted_messages("conv-b", [quoted_id]) == []
    injected = message_quotes.inject_quoted_messages("conv-a", "what follows?", [quoted_id])
    assert "the quoted fact" in injected
    assert "what follows?" in injected
    cross = message_quotes.inject_quoted_messages("conv-b", "what follows?", [quoted_id])
    assert "the quoted fact" not in cross


@pytest.mark.unit
def test_quote_block_caps_count_and_scrubs(monkeypatch) -> None:
    monkeypatch.setattr("atlas.secrets_store.scrub", _fake_scrub)
    messages = [
        {"role": "user", "created_at": "t", "content": "TOPSECRET"},
    ]
    block = message_quotes.build_quote_block(messages)
    assert "TOPSECRET" not in block
    assert "[redacted]" in block
    assert message_quotes.normalize_ids(["a", "a", "b", 3]) == ["a", "b"]
    assert len(message_quotes.normalize_ids([str(index) for index in range(20)])) == 5