"""Literal-evidence probes for escape-drift correction and gutter stripping (E-12).

The anchors are built from real file text that contains a literal ``\\n`` and a
literal ``C:\\temp\\new``; a correction is only accepted when the corrected anchor
occurs verbatim in that text, and a replacement that itself contains backslashes
is refused before any match can run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.fs.escape_drift import (
    AmbiguousEscapeDriftError,
    maybe_correct_escape_drift,
    strip_line_number_gutter,
)

pytestmark = pytest.mark.unit

BACKSLASH = "\\"
LITERAL_N_LINE = 'regex = r"' + BACKSLASH + 'n"'
LITERAL_PATH_LINE = 'path = r"C:' + BACKSLASH + "temp" + BACKSLASH + 'new"'
DOUBLED_N_LINE = 'regex = r"' + BACKSLASH + BACKSLASH + 'n"'
DOUBLED_PATH_LINE = 'path = r"C:' + BACKSLASH * 2 + "temp" + BACKSLASH * 2 + 'new"'
CONTENT = "\n".join((LITERAL_N_LINE, "counter = 1", LITERAL_PATH_LINE)) + "\n"


def test_content_fixture_really_holds_literal_backslashes() -> None:
    assert LITERAL_N_LINE in CONTENT
    assert LITERAL_PATH_LINE in CONTENT
    assert DOUBLED_N_LINE not in CONTENT
    assert DOUBLED_PATH_LINE not in CONTENT


def test_doubled_anchor_is_corrected_only_with_verbatim_evidence() -> None:
    corrected_old, corrected_new, note = maybe_correct_escape_drift(
        DOUBLED_PATH_LINE,
        "path = 'C:elsewhere'",
        CONTENT,
    )
    assert corrected_old == LITERAL_PATH_LINE
    assert CONTENT.count(corrected_old) == 1
    assert corrected_new == "path = 'C:elsewhere'"
    assert note is not None and "halved" in note

    unproven_old = 'path = r"C:' + BACKSLASH * 2 + "missing" + BACKSLASH * 2 + 'new"'
    unchanged_old, unchanged_new, unchanged_note = maybe_correct_escape_drift(
        unproven_old,
        "path = 'C:elsewhere'",
        CONTENT,
    )
    assert unchanged_old == unproven_old
    assert unchanged_new == "path = 'C:elsewhere'"
    assert unchanged_note is None
    # No evidence means no match against the file, never a nearby same-shape line.
    assert CONTENT.count(unchanged_old) == 0


def test_drifted_anchor_with_backslashes_in_replacement_is_refused(tmp_path: Path) -> None:
    real_file = tmp_path / "literals.txt"
    real_file.write_text(CONTENT, encoding="utf-8")
    content = real_file.read_bytes().decode("utf-8")
    assert LITERAL_N_LINE in content and LITERAL_PATH_LINE in content

    with pytest.raises(AmbiguousEscapeDriftError):
        maybe_correct_escape_drift(
            DOUBLED_PATH_LINE,
            'path = r"C:' + BACKSLASH + 'other"',
            content,
        )
    with pytest.raises(AmbiguousEscapeDriftError):
        maybe_correct_escape_drift(DOUBLED_N_LINE, 'regex = r"' + BACKSLASH + 't"', content)

    # The literal-regex anchor still cannot be reached through a replacement that
    # would need unescaping: refusing beats silently rewriting the wrong line.
    assert LITERAL_N_LINE in CONTENT
    assert 'regex = r"' + BACKSLASH + 't"' not in CONTENT


def test_quote_forgery_must_escape_every_occurrence_exactly_once() -> None:
    content = "label = 'it's fine'\n"
    escaped_old = "label = \\'it\\'s fine\\'"
    escaped_new = "label = \\'it\\'s ok\\'"
    corrected_old, corrected_new, note = maybe_correct_escape_drift(
        escaped_old, escaped_new, content
    )
    assert corrected_old == "label = 'it's fine'"
    assert corrected_old in content
    assert corrected_new == "label = 'it's ok'"
    assert note is not None and "quote" in note

    mixed_old = "label = \\'it's fine\\'"
    with pytest.raises(AmbiguousEscapeDriftError):
        maybe_correct_escape_drift(mixed_old, escaped_new, content)

    unproven_new = "label = \\'it\\'s fine\\' and \\\"x\\\""
    with pytest.raises(AmbiguousEscapeDriftError):
        maybe_correct_escape_drift(escaped_old, unproven_new, content)


def test_exact_anchor_is_never_touched() -> None:
    corrected_old, corrected_new, note = maybe_correct_escape_drift(
        LITERAL_PATH_LINE,
        'path = r"C:' + BACKSLASH + 'new"',
        CONTENT,
    )
    assert (corrected_old, corrected_new, note) == (
        LITERAL_PATH_LINE,
        'path = r"C:' + BACKSLASH + 'new"',
        None,
    )


def test_gutter_strips_consecutive_prefixes_only_when_file_has_none() -> None:
    content = "alpha\nbeta\ngamma\n"
    assert strip_line_number_gutter("41|alpha\n42|beta", content) == ("alpha\nbeta", True)
    assert strip_line_number_gutter("41|alpha", content) == ("alpha", True)
    assert strip_line_number_gutter("1|alpha\n\n3|gamma", content) == ("alpha\n\ngamma", True)

    assert strip_line_number_gutter("41|alpha\n42|beta", "12|real gutter\n") == (
        "41|alpha\n42|beta",
        False,
    )
    assert strip_line_number_gutter("1|alpha\n3|beta", content) == ("1|alpha\n3|beta", False)
    assert strip_line_number_gutter("1|alpha\nbeta", content) == ("1|alpha\nbeta", False)
    assert strip_line_number_gutter("41|", content) == ("41|", False)


def test_real_edit_flow_strips_gutter_and_refuses_when_file_has_gutter() -> None:
    content = "alpha\nbeta\ngamma\n"
    stripped, applied = strip_line_number_gutter("41|alpha\n42|beta", content)
    assert applied is True
    assert stripped in content

    file_with_gutter = "41|alpha\n42|beta\n"
    refused, refused_applied = strip_line_number_gutter("41|alpha\n42|beta", file_with_gutter)
    assert refused_applied is False
    assert refused in file_with_gutter
