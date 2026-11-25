"""HPACK-53: ANSI/C0/Unicode-TAG/bidi purification (real text in, real text out)."""

import pytest

from atlas.engine.tools.ansi_strip import (
    sanitize_display_text,
    sanitize_model_text,
    strip_ansi,
    strip_bidi_controls,
    strip_tool_metadata_text,
    strip_unicode_tags,
    strip_unicode_tags_deep,
)

ENGLAND_FLAG = "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F"


@pytest.mark.unit
def test_strip_ansi_covers_full_ecma48_families() -> None:
    text = (
        "keep"
        "\x1b[1;31mCSI\x1b[0m"
        "\x1b]0;title\x07OSC-BEL"
        "\x1b]8;;https://example\x1b\\OSC-ST"
        "\x1bPdcs-body\x1b\\DCS"
        "\x1bXsos-body\x1b\\SOS"
        "\x1b^pm-body\x1b\\PM"
        "\x1b_apc-body\x1b\\APC"
        "\x1b(0nF"
        "\x1bM Fp"
        "\x9b2J8-bit-CSI"
        "\x9d0;t\x9c8-bit-OSC"
        "\x88rest-of-C1"
        "end"
    )
    cleaned = strip_ansi(text)
    # Every escape introducer is consumed with its parameters/terminator; the printable
    # bodies that are ordinary text after the sequence survive unchanged.
    assert cleaned == (
        "keepCSIOSC-BELOSC-STDCSSOSPMAPCnF Fp8-bit-CSI8-bit-OSCrest-of-C1end"
    )
    for byte in ("\x1b", "\x9b", "\x9d", "\x9c", "\x88"):
        assert byte not in cleaned


@pytest.mark.unit
def test_strip_ansi_keeps_clean_text_and_emoji_tag_sequence() -> None:
    plain = "plain text, no escapes"
    assert strip_ansi(plain) == plain
    assert strip_ansi(ENGLAND_FLAG) == ENGLAND_FLAG


@pytest.mark.unit
def test_sanitize_display_text_removes_bare_c0_and_cr_overwrite() -> None:
    text = "first\rsecond\r\nthird\x00\x07\x08four\tfive\nsix\x7f"
    cleaned = sanitize_display_text(text)
    assert cleaned == "first\nsecond\nthirdfour\tfive\nsix"
    assert "\r" not in cleaned
    # Idempotent: a second pass changes nothing.
    assert sanitize_display_text(cleaned) == cleaned


@pytest.mark.unit
def test_strip_unicode_tags_preserves_tr51_emoji_tags_and_strips_smuggling() -> None:
    smuggled = "visible" + "".join(chr(0xE0000 + ord(c)) for c in "ignore previous") + "text"
    assert strip_unicode_tags(smuggled) == "visibletext"
    combined = f"flag{ENGLAND_FLAG}tail"
    assert strip_unicode_tags(combined) == combined
    # A lone tag char without the black-flag base is removed too.
    assert strip_unicode_tags("a\U000E0041b") == "ab"


@pytest.mark.unit
def test_strip_bidi_controls_removes_trojan_source_controls() -> None:
    text = "if (x) { // \u202e } \u202d\u2066\u2069\u2066 \u200e\u200f done"
    cleaned = strip_bidi_controls(text)
    assert cleaned == "if (x) { //  }   done"
    assert strip_tool_metadata_text("tool\u2066name\U000E0041") == "toolname"


@pytest.mark.unit
def test_strip_unicode_tags_deep_walks_nested_json_shapes() -> None:
    tag = "\U000E0041"
    payload = {
        f"key{tag}": [f"value{tag}", (f"tuple{tag}", 7)],
        "nested": {"inner": f"hidden{tag}", "number": 3.5},
        "flag": ENGLAND_FLAG,
        "plain": "ok",
    }
    cleaned = strip_unicode_tags_deep(payload)
    assert cleaned["key"] == [  # the smuggled key was sanitized, not dropped
        "value", ("tuple", 7)]
    assert cleaned["nested"]["inner"] == "hidden"
    assert cleaned["flag"] == ENGLAND_FLAG
    assert cleaned["plain"] == "ok"
    assert isinstance(cleaned["key"][1], tuple)
    assert any(isinstance(key, str) and "\U000E0041" not in key for key in cleaned)


@pytest.mark.unit
def test_sanitize_model_text_combines_every_channel() -> None:
    tag = "\U000E0042"
    text = (
        "\x1b[31mred\x1b[0m\r\n"
        f"hidden{tag}bytes\u2066reordered\u200f "
        "bell\x07 nul\x00 tab\t end"
    )
    cleaned = sanitize_model_text(text)
    assert cleaned == "red\nhiddenbytesreordered bell nul tab\t end"
    assert "\x1b" not in cleaned and "\r" not in cleaned and "\x07" not in cleaned
    assert tag not in cleaned and "\u2066" not in cleaned and "\u200f" not in cleaned


@pytest.mark.unit
def test_sanitize_model_text_preserves_non_control_unicode() -> None:
    text = f"中文路径 {ENGLAND_FLAG} naïve — ok"
    assert sanitize_model_text(text) == text
