"""Multimedia durable attachments: image/video/PDF persistence and reopen resolution."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest

from atlas.engine.session_sync import (
    SessionAttachmentIntegrityError,
    append_session_message,
    persist_session_attachments,
    read_session_model_messages,
    resolve_session_attachments,
)

pytestmark = pytest.mark.unit


def _data_url(media_type: str, payload: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(payload).decode('ascii')}"


def _stored_path(home: Path, payload: bytes) -> Path:
    digest = hashlib.sha256(payload).hexdigest()
    return home / "attachments" / digest[:2] / digest


def test_persists_image_video_and_pdf_blocks_content_addressed(tmp_path: Path) -> None:
    image = b"\x89PNG\r\n\x1a\nimage"
    video = b"\x00\x00\x00\x18ftypmp42video"
    pdf = b"%PDF-1.7\npdf"
    stored = persist_session_attachments(
        tmp_path,
        "conv",
        [
            {"type": "text", "text": "look"},
            {
                "type": "image_url",
                "image_url": {"url": _data_url("image/png", image), "detail": "high"},
            },
            {"type": "video_url", "video_url": {"url": _data_url("video/mp4", video)}},
            {"type": "input_video", "video_url": _data_url("video/webm", b"webm")},
            {
                "type": "input_file",
                "file_data": _data_url("application/pdf", pdf),
                "filename": "brief.pdf",
                "size": len(pdf),
            },
            {
                "type": "file",
                "file": {
                    "filename": "blob.bin",
                    "file_data": _data_url("application/octet-stream", b"bin"),
                },
            },
        ],
    )

    assert stored[0] == {"type": "text", "text": "look"}
    assert (
        stored[1]["image_url"]["url"] == "atlas-attachment://" + hashlib.sha256(image).hexdigest()
    )
    assert stored[1]["image_url"]["detail"] == "high"
    assert stored[2]["video_url"]["media_type"] == "video/mp4"
    assert stored[3]["video_url"]["media_type"] == "video/webm"
    assert stored[4]["file_data"]["media_type"] == "application/pdf"
    assert stored[4]["file_data"]["name"] == "brief.pdf"
    assert stored[4]["file_data"]["size"] == len(pdf)
    assert stored[5]["file"]["file_data"]["media_type"] == "application/octet-stream"
    for payload in (image, video, pdf):
        assert _stored_path(tmp_path, payload).read_bytes() == payload


def test_resolves_multimedia_refs_back_to_data_urls(tmp_path: Path) -> None:
    records = {
        "image": ("image/png", b"img"),
        "video": ("video/mp4", b"vid"),
        "pdf": ("application/pdf", b"%PDF-1.4"),
    }
    stored = persist_session_attachments(
        tmp_path,
        "conv",
        [
            {
                "type": "image_url",
                "image_url": {"url": _data_url("image/png", records["image"][1])},
            },
            {
                "type": "video_url",
                "video_url": {"url": _data_url("video/mp4", records["video"][1])},
            },
            {
                "type": "file",
                "file": {
                    "filename": "x.pdf",
                    "file_data": _data_url("application/pdf", records["pdf"][1]),
                },
            },
        ],
    )
    resolved = resolve_session_attachments(tmp_path, "conv", [{"content": stored}])[0]["content"]
    assert resolved[0]["image_url"]["url"] == _data_url("image/png", records["image"][1])
    assert resolved[1]["video_url"]["url"] == _data_url("video/mp4", records["video"][1])
    assert resolved[2]["file"]["file_data"] == _data_url("application/pdf", records["pdf"][1])


def test_reuses_existing_blob_and_fails_closed_on_tampering(tmp_path: Path) -> None:
    payload = b"same-video"
    block = {"type": "video_url", "video_url": {"url": _data_url("video/mp4", payload)}}
    first = persist_session_attachments(tmp_path, "conv", [block])
    second = persist_session_attachments(tmp_path, "conv", [block])
    assert first == second

    path = _stored_path(tmp_path, payload)
    path.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="integrity"):
        persist_session_attachments(tmp_path, "conv", [block])

    stored = persist_session_attachments(
        tmp_path,
        "conv",
        [{"type": "video_url", "video_url": {"url": _data_url("video/quicktime", b"other-video")}}],
    )
    digest = stored[0]["video_url"]["url"].removeprefix("atlas-attachment://")
    path = tmp_path / "attachments" / digest[:2] / digest
    path.write_bytes(b"tampered")
    with pytest.raises(SessionAttachmentIntegrityError, match="integrity"):
        resolve_session_attachments(tmp_path, "conv", [{"content": stored}])


@pytest.mark.parametrize(
    ("block", "message"),
    [
        (
            {"type": "image_url", "image_url": {"url": _data_url("image/svg+xml", b"<svg/>")}},
            "mime type",
        ),
        (
            {"type": "video_url", "video_url": {"url": _data_url("video/x-flv", b"flv")}},
            "mime type",
        ),
        ({"type": "file", "file_data": _data_url("text/plain", b"hi")}, "mime type"),
        ({"type": "input_file", "file_data": "data:application/pdf;base64,not base64!"}, "base64"),
        ({"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}, None),
    ],
)
def test_rejects_unknown_mime_or_malformed_payload(
    tmp_path: Path, block: dict, message: str | None
) -> None:
    if message is None:
        # Remote URLs are provider references, not inline payloads: untouched.
        assert persist_session_attachments(tmp_path, "conv", [block]) == [block]
        return
    with pytest.raises(ValueError, match=message):
        persist_session_attachments(tmp_path, "conv", [block])


def test_rejects_payloads_over_the_kind_limit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="8 MiB"):
        persist_session_attachments(
            tmp_path,
            "conv",
            [
                {
                    "type": "image_url",
                    "image_url": {"url": _data_url("image/png", b"x" * (8 * 1024 * 1024 + 1))},
                },
            ],
        )
    with pytest.raises(ValueError, match="32 MiB"):
        persist_session_attachments(
            tmp_path,
            "conv",
            [
                {
                    "type": "video_url",
                    "video_url": {"url": _data_url("video/mp4", b"x" * (32 * 1024 * 1024 + 1))},
                },
            ],
        )
    with pytest.raises(ValueError, match="32 MiB"):
        persist_session_attachments(
            tmp_path,
            "conv",
            [
                {
                    "type": "input_file",
                    "file_data": _data_url("application/pdf", b"x" * (32 * 1024 * 1024 + 1)),
                },
            ],
        )
    assert not (tmp_path / "attachments").exists()


def test_transcript_row_reopens_video_and_pdf_refs(tmp_path: Path) -> None:
    home = tmp_path / "engine"
    home.mkdir()
    video = b"video-bytes"
    pdf = b"%PDF-1.4 pdf-bytes"
    content = persist_session_attachments(
        home,
        "reopen",
        [
            {"type": "text", "text": "see attached"},
            {"type": "video_url", "video_url": {"url": _data_url("video/mp4", video)}},
            {
                "type": "input_file",
                "file_data": _data_url("application/pdf", pdf),
                "filename": "doc.pdf",
            },
        ],
    )
    append_session_message(home, "reopen", "user", content)

    resolved = read_session_model_messages(home, "reopen")[0]["content"]
    assert resolved[0]["text"] == "see attached"
    assert resolved[1]["video_url"]["url"] == _data_url("video/mp4", video)
    assert resolved[2]["file_data"] == _data_url("application/pdf", pdf)


def test_multimodal_content_carries_video_and_pdf_blocks_unchanged_images() -> None:
    from langchain_core.messages import HumanMessage

    from atlas.agent import AgentOrchestrator

    image = _data_url("image/png", b"img")
    video = _data_url("video/mp4", b"vid")
    pdf = _data_url("application/pdf", b"%PDF-1.4")
    content = AgentOrchestrator._multimodal_content("look", [image], [video], [pdf])
    assert [block["type"] for block in content] == [
        "text", "image_url", "video_url", "input_file",
    ]
    assert content[1]["image_url"] == {"url": image}
    assert content[2]["video_url"] == {"url": video}
    assert content[3]["file_data"] == pdf
    assert content[3]["filename"] == "attachment-1.pdf"
    # The provider request keeps every typed block instead of flattening to text.
    converted = AgentOrchestrator._to_litellm_messages([HumanMessage(content=content)])
    assert converted == [{"role": "user", "content": content}]


def test_multimodal_content_without_attachments_stays_text_only() -> None:
    from atlas.agent import AgentOrchestrator

    assert AgentOrchestrator._multimodal_content("plain", [], None, None) == [
        {"type": "text", "text": "plain"},
    ]
    assert AgentOrchestrator._multimodal_content("", [], None, None) == [
        {"type": "text", "text": "Please describe these images."},
    ]


def test_sent_video_and_pdf_survive_transcript_reopen_with_model_blocks(
    tmp_path: Path,
) -> None:
    """Kernel flow: multimodal user_content -> persist -> transcript -> reopened request."""
    from langchain_core.messages import HumanMessage

    from atlas.agent import AgentOrchestrator

    home = tmp_path / "engine"
    home.mkdir()
    video = _data_url("video/mp4", b"video-payload")
    pdf = _data_url("application/pdf", b"%PDF-1.7\npayload")
    user_content = AgentOrchestrator._multimodal_content("summarize", [], [video], [pdf])

    stored = persist_session_attachments(home, "sent-media", user_content)
    # Stored rows carry refs, not the original base64 payloads.
    assert stored[1]["video_url"]["url"].startswith("atlas-attachment://")
    assert stored[2]["file_data"]["url"].startswith("atlas-attachment://")
    append_session_message(home, "sent-media", "user", stored)

    reopened = read_session_model_messages(home, "sent-media")[0]["content"]
    converted = AgentOrchestrator._to_litellm_messages([HumanMessage(content=reopened)])
    blocks = converted[0]["content"]
    assert [block["type"] for block in blocks] == ["text", "video_url", "input_file"]
    assert blocks[1]["video_url"]["url"] == video
    assert blocks[2]["file_data"] == pdf
    assert blocks[2]["filename"] == "attachment-1.pdf"
