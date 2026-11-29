"""model-modalities — normalization and per-message media projection."""

from __future__ import annotations

import pytest

from atlas.models.modalities import (
    check_media_request,
    declared_input_modalities,
    modalities_for_model,
    normalize_input_modalities,
    project_content_for_modalities,
)

pytestmark = pytest.mark.unit


def test_normalize_accepts_models_dev_list_zcode_object_and_string() -> None:
    assert normalize_input_modalities(["text", "image", "pdf", "bogus"]) == frozenset({"text", "image", "pdf"})
    assert normalize_input_modalities({"supportsText": True, "supportsImage": True, "supportsPdf": False}) == frozenset({"text", "image"})
    assert normalize_input_modalities("text, audio") == frozenset({"text", "audio"})
    assert normalize_input_modalities(None) is None


def test_declared_modalities_merges_lists_and_flags_and_fails_open() -> None:
    assert declared_input_modalities({}) is None
    assert declared_input_modalities({"supports_pdf": False}) == frozenset({"text"})
    assert declared_input_modalities({"input_modalities": ["text", "video"], "supports_pdf": True}) == frozenset({"text", "video", "pdf"})


def test_projection_replaces_unsupported_media_with_visible_text() -> None:
    blocks = [
        {"type": "text", "text": "hello"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "..."}},
        {"type": "input_audio", "input_audio": {"data": "...", "format": "wav"}},
        {"type": "video_url", "video_url": {"url": "https://example/video.mp4"}},
    ]
    projection = project_content_for_modalities(blocks, {"input_modalities": ["text", "image"]})
    assert projection.changed is True
    assert projection.summary() == {"pdf": 1, "audio": 1, "video": 1}
    assert projection.blocks[0] == blocks[0]
    assert projection.blocks[1] == blocks[1]
    assert projection.blocks[2]["type"] == "text" and "PDF" in projection.blocks[2]["text"]
    assert projection.blocks[3]["type"] == "text" and "audio" in projection.blocks[3]["text"]
    assert projection.note() is not None


def test_projection_without_declared_metadata_is_unchanged() -> None:
    blocks = [{"type": "document", "source": {}}, {"type": "image_url", "image_url": {}}]
    projection = project_content_for_modalities(blocks, {})
    assert projection.blocks == blocks
    assert projection.omitted == []


def test_image_only_gate_from_supports_vision_false() -> None:
    projection = project_content_for_modalities(
        [{"type": "image_url", "image_url": {}}], {"supports_vision": False},
    )
    assert projection.summary() == {"image": 1}


def test_check_media_request_reports_unsupported_kinds() -> None:
    issues = check_media_request({"input_modalities": ["text", "image"]}, ["image", "pdf", "video"])
    assert [issue["kind"] for issue in issues] == ["pdf", "video"]
    assert check_media_request({}, ["pdf"]) == []
    assert {issue["code"] for issue in check_media_request({}, ["hologram"])} == {"unknown-media-kind"}


def test_modalities_for_model_view() -> None:
    view = modalities_for_model({"input_modalities": ["text", "image"], "output_modalities": ["text"]})
    assert view == {"input": ["text", "image"], "output": ["text"], "declared": True}
    assert modalities_for_model({}) == {"input": None, "output": None, "declared": False}
