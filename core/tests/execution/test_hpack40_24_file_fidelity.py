"""Real byte-level probes for file-write fidelity (HPACK-24 / E-12).

Files are written as real bytes (UTF-16LE with a BOM and CRLF, UTF-8 with a BOM,
lone-CR) and every assertion compares the exact bytes the editors published.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.fs import patch_engine, str_replace
from atlas.fs.encoding_preserve import (
    BomlessUtf16Error,
    MixedNewlineError,
    UndecodableTextError,
    decode_exact,
    encode_exact,
)

pytestmark = pytest.mark.unit

UTF16_BOM = b"\xff\xfe"
UTF8_BOM = b"\xef\xbb\xbf"
UTF32_BOM = b"\xff\xfe\x00\x00"


def utf16le_crlf(text: str) -> bytes:
    return UTF16_BOM + text.replace("\n", "\r\n").encode("utf-16-le")


def utf16le_text(blob: bytes) -> str:
    assert blob.startswith(UTF16_BOM)
    return blob[len(UTF16_BOM) :].decode("utf-16-le")


def test_decode_exact_round_trips_utf16_bom_crlf() -> None:
    raw = utf16le_crlf("alpha\nbeta\ngamma\n")
    decoded = decode_exact(raw)
    assert decoded.encoding == "utf-16-le"
    assert decoded.bom == UTF16_BOM
    assert decoded.newline == "\r\n"
    assert decoded.newline_style == "CRLF"
    assert decoded.text == "alpha\nbeta\ngamma\n"
    assert decoded.raw_text == "alpha\r\nbeta\r\ngamma\r\n"
    assert encode_exact(decoded, decoded.text) == raw


def test_decode_exact_supports_utf32_and_utf8_boms() -> None:
    utf32 = "one\ntwo\n".encode("utf-32-le")
    raw32 = UTF32_BOM + utf32
    decoded32 = decode_exact(raw32)
    assert decoded32.encoding == "utf-32-le"
    assert decoded32.bom == UTF32_BOM
    assert decoded32.newline == "\n"
    assert encode_exact(decoded32, "one\nTWO\n") == UTF32_BOM + "one\nTWO\n".encode("utf-32-le")

    raw8 = UTF8_BOM + b"one\ntwo\n"
    decoded8 = decode_exact(raw8)
    assert decoded8.encoding == "utf-8"
    assert decoded8.bom == UTF8_BOM
    assert encode_exact(decoded8, decoded8.text) == raw8


def test_str_replace_keeps_utf16_bom_crlf_and_untouched_bytes(tmp_path: Path) -> None:
    path = tmp_path / "windows.txt"
    original = utf16le_crlf("first line\nsecond: keep\nthird line\n")
    path.write_bytes(original)

    outcome = str_replace.edit_file(
        path,
        "second: keep\nthird line",
        "second: changed\nthird line",
    )
    assert outcome.replacements == 1

    updated = path.read_bytes()
    assert updated.startswith(UTF16_BOM)
    assert utf16le_text(updated) == "first line\r\nsecond: changed\r\nthird line\r\n"
    assert updated == utf16le_crlf("first line\nsecond: changed\nthird line\n")

    marker = "second: keep".encode("utf-16-le")
    index = original.index(marker)
    assert updated[:index] == original[:index]
    assert updated.endswith(original[index + len(marker) :])
    # Every newline is a real CRLF code unit pair; no bare LF slipped in.
    body = utf16le_text(updated)
    assert body.count("\r\n") == 3
    assert body.count("\n") == 3


def test_patch_engine_keeps_utf16_bom_crlf(tmp_path: Path) -> None:
    path = tmp_path / "windows.txt"
    original = utf16le_crlf("alpha\nbeta\ngamma\n")
    path.write_bytes(original)
    patch = (
        "*** Begin Patch\n"
        "*** Update File: windows.txt\n"
        "@@\n"
        " alpha\n"
        "-beta\n"
        "+BETA\n"
        " gamma\n"
        "*** End Patch"
    )
    patch_engine.apply_codex_patch(patch, root=tmp_path)
    updated = path.read_bytes()
    assert updated == utf16le_crlf("alpha\nBETA\ngamma\n")
    marker = "beta".encode("utf-16-le")
    index = original.index(marker)
    assert updated[:index] == original[:index]
    assert updated.endswith(original[index + len(marker) :])


def test_unified_patch_keeps_utf16_bom_crlf(tmp_path: Path) -> None:
    path = tmp_path / "windows.txt"
    path.write_bytes(utf16le_crlf("alpha\nbeta\n"))
    result = patch_engine.apply_patch_input(
        path,
        "--- a/windows.txt\n+++ b/windows.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+BETA\n",
    )
    assert result["format"] == "unified"
    assert path.read_bytes() == utf16le_crlf("alpha\nBETA\n")


def test_str_replace_keeps_utf8_bom_and_lone_cr(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.txt"
    bom_file.write_bytes(UTF8_BOM + b"alpha\nbeta\n")
    str_replace.edit_file(bom_file, "beta", "BETA")
    assert bom_file.read_bytes() == UTF8_BOM + b"alpha\nBETA\n"

    cr_file = tmp_path / "old_mac.txt"
    cr_file.write_bytes(b"alpha\rbeta\r")
    str_replace.edit_file(cr_file, "beta", "BETA")
    assert cr_file.read_bytes() == b"alpha\rBETA\r"


def test_mixed_newlines_raise_and_never_rewrite(tmp_path: Path) -> None:
    raw = b"alpha\r\nbeta\n"
    with pytest.raises(MixedNewlineError):
        decode_exact(raw)
    path = tmp_path / "mixed.txt"
    path.write_bytes(raw)
    with pytest.raises(MixedNewlineError):
        str_replace.edit_file(path, "beta", "BETA")
    assert path.read_bytes() == raw

    with pytest.raises(MixedNewlineError):
        patch_engine.apply_codex_patch(
            "*** Begin Patch\n*** Update File: mixed.txt\n@@\n-beta\n+BETA\n*** End Patch",
            root=tmp_path,
        )
    assert path.read_bytes() == raw


def test_invalid_sequences_raise_instead_of_degrading(tmp_path: Path) -> None:
    truncated = UTF16_BOM + b"a\x00b"
    with pytest.raises(UndecodableTextError):
        decode_exact(truncated)
    path = tmp_path / "bad.txt"
    path.write_bytes(truncated)
    with pytest.raises(ValueError):
        str_replace.edit_file(path, "a", "A")
    assert path.read_bytes() == truncated

    invalid_utf8 = b"alpha\n\xff\xfebeta\n"
    with pytest.raises(UndecodableTextError):
        decode_exact(invalid_utf8)


def test_bomless_utf16_needs_an_explicit_codec() -> None:
    raw = "alpha\nbeta\n".encode("utf-16-le")
    with pytest.raises(BomlessUtf16Error):
        decode_exact(raw)
    decoded = decode_exact(raw, encoding="utf-16-le")
    assert decoded.encoding == "utf-16-le"
    assert decoded.bom == b""
    assert decoded.text == "alpha\nbeta\n"
    assert encode_exact(decoded, decoded.text) == raw
