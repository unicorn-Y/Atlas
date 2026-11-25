"""Literal-evidence escape-drift correction and ``N|`` gutter stripping.

Wire serialization sometimes doubles the backslashes of ``old_string`` (or adds
a spurious backslash before a quote) before an edit reaches the filesystem.  A
correction is only ever applied when the corrected anchor occurs **verbatim** in
the file, which is proof that the correction matches the author's text rather
than a guess about escaping.

The replacement text is never re-escaped or un-escaped by evidence from the
anchor: deliberate double backslashes in newly added code look identical to an
artifact, so a verified anchor correction whose replacement contains any
backslash raises :class:`AmbiguousEscapeDriftError`.  The caller must re-read the
file and resend both strings.

Line-number gutters: readers prefix output with ``12|text``.  An anchor carrying
such a gutter may be stripped, but only when the file itself has no gutter-shaped
lines (there the pipes may be real content).
"""

from __future__ import annotations

import re

__all__ = [
    "AmbiguousEscapeDriftError",
    "maybe_correct_backslash_doubling",
    "maybe_correct_escape_drift",
    "maybe_correct_quote_escaping",
    "strip_line_number_gutter",
]

_BACKSLASH_RUN_RE = re.compile(r"\\+")
_GUTTER_LINE_RE = re.compile(r"^(\d+)\|")
_QUOTE_PATTERNS = {quote: re.compile(r"(\\*)" + quote) for quote in ("'", '"')}


class AmbiguousEscapeDriftError(ValueError):
    """A verified anchor correction cannot establish the replacement's escaping."""


def _halve_backslash_runs(value: str) -> str:
    """Replace every maximal run of backslashes with half its length."""
    return _BACKSLASH_RUN_RE.sub(lambda match: "\\" * (len(match.group(0)) // 2), value)


def _all_backslash_runs_even(value: str) -> bool:
    return all(len(run) % 2 == 0 for run in _BACKSLASH_RUN_RE.findall(value))


def maybe_correct_backslash_doubling(
    old_string: str, new_string: str, content: str,
) -> tuple[str, str]:
    """Halve a *verified* doubled anchor; refuse a replacement that has backslashes.

    Every run in ``old_string`` must be even and the halved anchor must occur
    verbatim in ``content``.  Anything else is left untouched (no correction, no
    error) so a genuine file literal is never rewritten.
    """
    if "\\" not in old_string or old_string in content:
        return old_string, new_string
    if not _all_backslash_runs_even(old_string):
        return old_string, new_string
    halved = _halve_backslash_runs(old_string)
    if halved == old_string or halved not in content:
        return old_string, new_string
    if "\\" in new_string:
        raise AmbiguousEscapeDriftError(
            "escape-drift evidence matches the file after halving old_string's backslashes, "
            "but new_string contains backslashes whose intent cannot be proven; "
            "re-read the file and resend old_string/new_string with their literal escaping"
        )
    return halved, new_string


def _quote_escapes_consistent(*strings: str) -> bool:
    """Every occurrence of a drifted quote kind carries exactly one backslash.

    The artifact escapes quotes mechanically, so a quote kind it touched is
    escaped at *every* occurrence in the whole call, by exactly one backslash.  A
    bare quote beside an escaped one, or a longer run, cannot be attributed to the
    artifact and is refused.
    """
    for quote, pattern in _QUOTE_PATTERNS.items():
        escaped = "\\" + quote
        if not any(escaped in value for value in strings):
            continue
        for value in strings:
            for match in pattern.finditer(value):
                if len(match.group(1)) != 1:
                    return False
    return True


def _strip_one_quote_backslash(value: str) -> str:
    return value.replace("\\'", "'").replace('\\"', '"')


def maybe_correct_quote_escaping(
    old_string: str, new_string: str, content: str,
) -> tuple[str, str]:
    """Strip a spurious backslash before a quote when the stripped anchor is verbatim.

    Detection is a ``\\'``/``\\"`` in ``old_string`` (the anchor the model copied
    from the file).  The whole call must then satisfy :func:`_quote_escapes_consistent`;
    a violation raises :class:`AmbiguousEscapeDriftError`.  A quote kind escaped
    only in ``new_string`` is unproven by the anchor and also raises.  When the
    stripped anchor is not in the file, nothing is corrected.
    """
    suspect = any("\\" + quote in old_string for quote in ("'", '"'))
    if not suspect or old_string in content:
        return old_string, new_string
    if not _quote_escapes_consistent(old_string, new_string):
        raise AmbiguousEscapeDriftError(
            "old_string escapes a quote, but not every occurrence of that quote in this call "
            "carries exactly one backslash; the intended escaping is ambiguous — re-read the "
            "file and resend both strings"
        )
    stripped_old = _strip_one_quote_backslash(old_string)
    if not stripped_old or stripped_old not in content:
        return old_string, new_string
    unproven = [
        quote for quote in ("'", '"')
        if "\\" + quote in new_string and "\\" + quote not in old_string
    ]
    if unproven:
        shown = " and ".join("\\" + quote for quote in unproven)
        raise AmbiguousEscapeDriftError(
            "the stripped old_string matches the file, but new_string also escapes "
            f"{shown}, which old_string gives no evidence for; re-read the file and resend "
            "old_string/new_string with their intended escaping"
        )
    return stripped_old, _strip_one_quote_backslash(new_string)


def maybe_correct_escape_drift(
    old_string: str, new_string: str, content: str,
) -> tuple[str, str, str | None]:
    """Apply the verified escape-drift correction, if any.

    Returns ``(old_string, new_string, note)``.  ``note`` is a human-readable
    description when a correction changed the anchor, else ``None``.  Raises
    :class:`AmbiguousEscapeDriftError` when evidence proves the anchor drift but
    the replacement's escaping cannot be established; the caller must reject the
    call without matching.
    """
    corrected_old, corrected_new = maybe_correct_quote_escaping(old_string, new_string, content)
    if corrected_old != old_string:
        return corrected_old, corrected_new, (
            "escape-drift auto-corrected: stripped a spurious backslash before a quote in "
            "old_string/new_string (a serialization artifact) before matching"
        )
    corrected_old, corrected_new = maybe_correct_backslash_doubling(
        old_string, new_string, content,
    )
    if corrected_old != old_string:
        return corrected_old, corrected_new, (
            "escape-drift auto-corrected: halved doubled backslash runs in old_string after "
            "the halved anchor matched the file verbatim; new_string was left untouched"
        )
    return old_string, new_string, None


def _strip_gutter(text: str) -> str | None:
    """``text`` minus a whole consecutive ``N|`` gutter, or ``None`` if it is not one."""
    stripped: list[str] = []
    expected: int | None = None
    numbered = 0
    for line in text.split("\n"):
        match = _GUTTER_LINE_RE.match(line)
        if match is None and line.strip():
            return None
        if match is not None:
            number = int(match.group(1))
            if expected is not None and number != expected:
                return None
            expected = number
            numbered += 1
            line = line[match.end():]
        if expected is not None:
            expected += 1
        stripped.append(line)
    if not numbered:
        return None
    return "\n".join(stripped)


def strip_line_number_gutter(old_string: str, content: str) -> tuple[str, bool]:
    """Strip a read_file ``N|`` gutter from ``old_string``; refuses on a gutter file.

    The file's own text decides: when ``content`` contains a line matching
    ``^(\\d+)\\|`` the pipes may be real content, so the anchor is returned
    unchanged with ``applied=False``.  Otherwise a complete, consecutive gutter on
    every non-blank line is removed and ``applied=True`` is returned.  The stripped
    anchor must still be non-blank; a gutter-only anchor strips to whitespace and
    would match at any line break, so it is refused.
    """
    if _GUTTER_LINE_RE.search(content):
        return old_string, False
    stripped = _strip_gutter(old_string)
    if stripped is None or not stripped.strip() or stripped == old_string:
        return old_string, False
    return stripped, True
