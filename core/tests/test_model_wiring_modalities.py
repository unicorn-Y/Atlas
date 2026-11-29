"""Main-turn modality preflight/projection wiring (model-modalities)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from atlas.agent.run_phases import _projected_media_content
from atlas.engine.kernel.model_call import _project_messages_for_modalities, complete_stream

pytestmark = pytest.mark.unit


def _chunk(text: str, *, finish_reason=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish_reason}]}


class _RecordingRouter:
    def __init__(self, route):
        self.route = route
        self.messages = None
        self.resolve = AsyncMock(return_value=route)
        self.stream = self._stream

    def _stream(self, route, messages, **kwargs):
        self.messages = messages
        return iter([_chunk("ok", finish_reason="stop")])


def _route(**overrides):
    values = {
        "provider": "deepseek", "wire_model": "deepseek-v4", "model": "deepseek-v4",
        "key": "k", "base_url": "https://api.deepseek.com/v1",
        "api_mode": "chat_completions", "model_id": "deepseek-v4",
        "capabilities": {"input_modalities": ["text", "image"]},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_project_messages_replaces_each_unsupported_media_kind() -> None:
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AA"}},
            {"type": "input_audio", "input_audio": {"data": "AA", "format": "wav"}},
            {"type": "video_url", "video_url": {"url": "https://example/v.mp4"}},
        ]},
    ]

    projected, omitted = _project_messages_for_modalities(
        messages, {"input_modalities": ["text", "image"]},
    )

    assert messages[1]["content"][2]["type"] == "document"  # source message untouched
    blocks = projected[1]["content"]
    assert blocks[1]["type"] == "image_url"
    assert blocks[2]["type"] == "text" and "PDF" in blocks[2]["text"]
    assert blocks[3]["type"] == "text" and "audio" in blocks[3]["text"]
    assert blocks[4]["type"] == "text" and "视频" in blocks[4]["text"]
    assert omitted == {"pdf": 1, "audio": 1, "video": 1}


def test_projection_fails_open_without_declared_modalities() -> None:
    messages = [{"role": "user", "content": [{"type": "document", "source": {}}]}]
    projected, omitted = _project_messages_for_modalities(messages, {})
    assert projected[0]["content"][0]["type"] == "document"
    assert omitted == {}


@pytest.mark.asyncio
async def test_complete_stream_projects_attachments_before_the_provider_wire() -> None:
    router = _RecordingRouter(_route())
    events: list[dict] = []
    agent = SimpleNamespace(_model_router=router)

    await complete_stream(
        agent, "deepseek-v4",
        [{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}},
            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AA"}},
            {"type": "video_url", "video_url": {"url": "https://example/v.mp4"}},
        ]}],
        [],
        on_event=events.append,
    )

    wire_blocks = router.messages[0]["content"]
    assert [block["type"] for block in wire_blocks] == ["text", "image_url", "text", "text"]
    projected = [event for event in events if event.get("type") == "media_projected"]
    assert projected and projected[0]["omitted"] == {"pdf": 1, "video": 1}


def test_run_phase_projection_builds_all_media_then_omits_unsupported() -> None:
    class _Agent:
        @staticmethod
        def _multimodal_content(message, images, videos=None, files=None):
            blocks = [{"type": "text", "text": message}]
            blocks.extend({"type": "image_url", "image_url": {"url": item}} for item in images)
            blocks.extend({"type": "video_url", "video_url": {"url": item}} for item in videos or [])
            blocks.extend(
                {"type": "input_file", "file_data": item, "filename": "a.pdf"}
                for item in files or []
            )
            return blocks

    blocks, omitted = _projected_media_content(
        _Agent(), "hello", ["data:image/png;base64,AA"], ["data:video/mp4;base64,AA"],
        ["data:application/pdf;base64,AA"], {"input_modalities": ["text", "image", "pdf"]},
    )

    assert omitted == {"video": 1}
    assert [block["type"] for block in blocks] == ["text", "image_url", "text", "input_file"]
    assert "视频" in blocks[2]["text"]
