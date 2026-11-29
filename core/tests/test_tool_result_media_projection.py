"""Tool-result media projection: images, video textification, PDF and image refs."""

from __future__ import annotations

import pytest

from atlas.models.tool_result_media_projection import (
    extract_tool_result_media,
    project_tool_result_content,
    project_tool_result_message,
)

pytestmark = pytest.mark.unit

_IMAGE = "data:image/png;base64,AAAA"
_VIDEO = "https://example.invalid/clip.mp4"
_PDF = "https://example.invalid/doc.pdf"


def test_extracts_image_video_and_pdf_from_tool_output():
    parts = extract_tool_result_media({
        "data": {"_image_data_url": _IMAGE, "video_url": _VIDEO, "pdf_url": _PDF},
    })
    assert [part.kind for part in parts] == ["image", "video", "pdf"]
    assert parts[0].block["image_url"]["url"] == _IMAGE


def test_supported_image_is_native_and_ref_is_also_text():
    parts = extract_tool_result_media({
        "content": [{
            "type": "image_url", "image_url": {"url": _IMAGE},
            "image_ref": "artifact://img-1",
        }],
    })
    content = project_tool_result_content(
        "image read", parts,
        capabilities={"input_modalities": ["text", "image"]}, api_mode="chat_completions",
    )
    assert content[0] == {"type": "text", "text": "image read"}
    assert content[1]["type"] == "image_url"
    assert content[2] == {"type": "text", "text": "[image_ref] artifact://img-1"}


def test_unsupported_image_becomes_visible_notice_not_a_block():
    parts = extract_tool_result_media({"data": {"_image_data_url": _IMAGE}})
    content = project_tool_result_content(
        "shot", parts, capabilities={"input_modalities": ["text"]}, api_mode="chat_completions",
    )
    assert not any(block.get("type") == "image_url" for block in content)
    assert "image tool result omitted" in content[1]["text"]


def test_video_is_textified_for_chat_wire_even_if_declared_supported():
    parts = extract_tool_result_media({"data": {"video_url": _VIDEO}})
    content = project_tool_result_content(
        "clip", parts,
        capabilities={"input_modalities": ["text", "video"]}, api_mode="chat_completions",
    )
    assert not any(block.get("type") == "video_url" for block in content)
    assert "video tool result deferred" in content[1]["text"]
    assert _VIDEO in content[1]["text"]


def test_pdf_is_native_on_anthropic_and_textified_on_chat_style_routes():
    parts = extract_tool_result_media({"data": {"pdf_url": _PDF}})
    anthropic = project_tool_result_content(
        "doc", parts,
        capabilities={"input_modalities": ["text", "pdf"]}, api_mode="anthropic_messages",
    )
    assert anthropic[1] == {
        "type": "document",
        "source": {"type": "url", "url": _PDF},
    }
    chat = project_tool_result_content(
        "doc", parts,
        capabilities={"input_modalities": ["text", "pdf"]}, api_mode="chat_completions",
    )
    assert not any(block.get("type") == "document" for block in chat)
    assert "PDF tool result omitted" in chat[1]["text"]


def test_pdf_data_url_becomes_a_native_base64_document():
    data_url = "data:application/pdf;base64,JVBERi0xLjQ="
    parts = extract_tool_result_media({"data": {"pdf_url": data_url}})
    content = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="anthropic_messages",
    )
    assert content[1] == {
        "type": "document",
        "source": {
            "type": "base64", "media_type": "application/pdf", "data": "JVBERi0xLjQ=",
        },
    }


def test_pdf_stays_text_when_route_declares_no_pdf_input():
    parts = extract_tool_result_media({"data": {"pdf_url": _PDF}})
    content = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text"]},
        api_mode="anthropic_messages",
    )
    assert not any(block.get("type") == "document" for block in content)
    assert "PDF tool result omitted" in content[1]["text"]


def test_pdf_with_a_plain_path_is_not_sent_as_a_document_block():
    parts = extract_tool_result_media({"data": {"pdf_url": "/tmp/local.pdf"}})
    content = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="anthropic_messages",
    )
    assert not any(block.get("type") == "document" for block in content)
    assert "PDF tool result omitted" in content[1]["text"]


def test_request_side_projection_keeps_text_and_drops_unsafe_video_block():
    message = {
        "role": "tool", "tool_call_id": "call-1", "content": [
            {"type": "text", "text": "tool output"},
            {"type": "video_url", "video_url": {"url": _VIDEO}},
        ],
    }
    projected = project_tool_result_message(
        message, capabilities={"input_modalities": ["text"]}, api_mode="chat_completions",
    )
    assert projected["role"] == "tool"
    assert [block["type"] for block in projected["content"]] == ["text", "text"]
    assert "tool output" in projected["content"][0]["text"]
    assert message["content"][1]["type"] == "video_url"  # input not mutated

def test_pdf_is_native_on_responses_and_gemini_data_urls():
    data_url = "data:application/pdf;base64,JVBERi0xLjQ="
    parts = extract_tool_result_media({"data": {"pdf_url": data_url}})
    responses = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="codex_responses",
    )
    assert responses[1] == {
        "type": "input_file", "filename": "document.pdf", "file_data": data_url,
    }
    gemini = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="gemini_native",
    )
    assert gemini[1] == {
        "type": "inline_data", "mime_type": "application/pdf", "data": "JVBERi0xLjQ=",
    }


def test_responses_pdf_http_url_uses_file_url_and_gemini_textifies_it():
    parts = extract_tool_result_media({"data": {"pdf_url": _PDF}})
    responses = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="codex_responses",
    )
    assert responses[1] == {
        "type": "input_file", "filename": "document.pdf", "file_url": _PDF,
    }
    gemini = project_tool_result_content(
        "doc", parts, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="gemini_native",
    )
    assert gemini[1]["type"] == "text" and "PDF tool result omitted" in gemini[1]["text"]


def test_native_media_is_split_into_a_following_user_message():
    from atlas.models.tool_result_media_projection import project_tool_result_messages

    data_url = "data:application/pdf;base64,JVBERi0xLjQ="
    message = {
        "role": "tool", "tool_call_id": "call-1", "content": [
            {"type": "text", "text": "tool output"},
            {"type": "file", "file": {"url": data_url, "mime_type": "application/pdf"}},
        ],
    }
    messages = project_tool_result_messages(
        message, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="codex_responses",
    )
    assert [item["role"] for item in messages] == ["tool", "user"]
    assert messages[0]["content"] == [{"type": "text", "text": "tool output"}]
    assert messages[1]["content"][1]["type"] == "input_file"

    anthropic = project_tool_result_messages(
        message, capabilities={"input_modalities": ["text", "pdf"]},
        api_mode="anthropic_messages",
    )
    assert [item["role"] for item in anthropic] == ["tool"]
    assert anthropic[0]["content"][1]["type"] == "document"


def test_pdf_media_result_wraps_a_local_pdf_as_a_file_part(tmp_path):
    from atlas.models.tool_result_media_projection import (
        extract_tool_result_media,
        pdf_media_result,
    )

    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
    result = pdf_media_result("导出完成", pdf, ref="artifact://pdf-1")
    assert result["_multimodal"] is True
    assert result["content"][0] == {"type": "text", "text": "导出完成"}
    assert result["content"][1]["type"] == "file"
    assert result["content"][1]["file"]["url"].startswith("data:application/pdf;base64,")

    parts = extract_tool_result_media(result)
    assert [part.kind for part in parts] == ["pdf"]
    assert parts[0].ref == "artifact://pdf-1"


def test_pdf_media_wrapper_refuses_non_pdf_and_missing_sources(tmp_path):
    from atlas.models.tool_result_media_projection import pdf_media_part

    text_file = tmp_path / "note.txt"
    text_file.write_text("not a pdf", encoding="utf-8")
    assert pdf_media_part(text_file) is None
    assert pdf_media_part(tmp_path / "missing.pdf") is None
    assert pdf_media_part("data:text/plain;base64,AAAA") is None


def test_responses_wire_converts_input_file_parts():
    from atlas.models.codex_responses import content_to_parts

    parts = content_to_parts([
        {"type": "text", "text": "see the document"},
        {"type": "input_file", "filename": "a.pdf", "file_data": "data:application/pdf;base64,JVBERi0xLjQ="},
        {"type": "file", "file": {"url": "https://example.invalid/b.pdf"}},
        {"type": "file", "file": {"url": "data:text/plain;base64,AAAA"}},
    ], role="user")
    assert parts[1] == {
        "type": "input_file", "filename": "a.pdf",
        "file_data": "data:application/pdf;base64,JVBERi0xLjQ=",
    }
    assert parts[2] == {
        "type": "input_file", "filename": "document.pdf",
        "file_url": "https://example.invalid/b.pdf",
    }
    assert parts[3]["type"] == "input_text" and "unsupported data URL" in parts[3]["text"]


def test_gemini_wire_converts_inline_data_and_file_parts():
    from atlas.models.cloud_transports.gemini_native import _parts_from_content

    parts = _parts_from_content([
        {"type": "text", "text": "see the document"},
        {"type": "inline_data", "mime_type": "application/pdf", "data": "JVBERi0xLjQ="},
        {"type": "file", "file": {"url": "data:application/pdf;base64,JVBERi0xLjQ="}},
        {"type": "file", "file": {"url": "https://example.invalid/b.pdf"}},
    ])
    assert parts[1] == {"inlineData": {"mimeType": "application/pdf", "data": "JVBERi0xLjQ="}}
    assert parts[2] == {"inlineData": {"mimeType": "application/pdf", "data": "JVBERi0xLjQ="}}
    assert parts[3]["text"].startswith("[Document:")
