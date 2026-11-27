"""PDF page reads and unchanged-read context de-duplication."""

from pathlib import Path

import pytest
from pypdf import PdfWriter

from atlas.tools.local_execution import LocalExecutionRuntime


@pytest.mark.unit
def test_unchanged_complete_file_read_can_return_a_fingerprint_hint(tmp_path: Path) -> None:
    target = tmp_path / "large.txt"
    target.write_text("stable contents\n", encoding="utf-8")
    runtime = LocalExecutionRuntime()
    args = {"action": "read", "path": str(target), "dedupe_unchanged": True,
            "_atlas_conversation_id": "conversation-1"}

    first = runtime._file_operation(args)
    second = runtime._file_operation(args)

    assert first["sha256"]
    assert first["content"].startswith("stable contents")
    assert first["already_read_unchanged"] is False
    assert second["already_read_unchanged"] is True
    assert second["content"] == ""
    assert "already read" in second["dedup_hint"]


@pytest.mark.unit
def test_pdf_page_selection_is_validated_and_returns_text_fallback(tmp_path: Path) -> None:
    target = tmp_path / "sample.pdf"
    writer = PdfWriter()
    writer.add_blank_page(width=300, height=400)
    writer.add_blank_page(width=300, height=400)
    with target.open("wb") as stream:
        writer.write(stream)
    runtime = LocalExecutionRuntime()

    page = runtime._file_operation({"action": "read", "path": str(target), "pdf_pages": [2]})
    assert page["page_numbers"] == [2]
    assert page["total_pages"] == 2
    assert page["pages"] == [{"page": 2, "text": ""}]
    assert page["content"] == "[PDF page 2]\n"
    assert "_multimodal" not in page  # image-free PDFs retain the readable text response.

    with pytest.raises(ValueError, match="unique 1-based"):
        runtime._file_operation({"action": "read", "path": str(target), "pdf_pages": [0]})
    with pytest.raises(ValueError, match="out of range"):
        runtime._file_operation({"action": "read", "path": str(target), "pdf_pages": [3]})


@pytest.mark.unit
def test_pdf_can_return_native_image_blocks_with_text_summary_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "embedded.pdf"
    target.write_bytes(b"pdf placeholder for the mocked parser")

    class EmbeddedImage:
        name = "chart.png"
        data = b"png bytes"

    class Page:
        images = [EmbeddedImage()]

        @staticmethod
        def extract_text() -> str:
            return "chart caption"

    class Reader:
        pages = [Page()]

        def __init__(self, _path: str, strict: bool = False) -> None:
            del _path, strict

    monkeypatch.setattr("pypdf.PdfReader", Reader)
    result = LocalExecutionRuntime()._file_operation({
        "action": "read", "path": str(target), "pdf_pages": [1], "pdf_multimodal": True,
    })

    assert result["_multimodal"] is True
    assert result["content"][0]["type"] == "text"
    assert "chart caption" in result["content"][0]["text"]
    assert result["content"][1]["image_url"]["url"] == "data:image/png;base64,cG5nIGJ5dGVz"
