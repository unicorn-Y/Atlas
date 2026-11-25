"""Remove ANSI / C0 / Unicode-TAG / bidi control text from model-visible output.

Source: upstream agent@1bddac5b8c (MIT).

Subprocess output is replayed to the model and may be echoed back to a terminal, so
two separate channels have to be closed:

* **Terminal control** — ECMA-48 escape sequences (CSI, OSC, DCS/SOS/PM/APC, nF,
  Fp/Fe/Fs and the 8-bit C1 forms) can move the cursor, retitle a window, recolor
  adjacent UI or overwrite already-printed lines (``\\r`` overwrite spoofing). Bare
  C0 controls (BEL, backspace, NUL) survive a sequence-only strip.
* **Model-only invisibility** — Unicode TAG characters (U+E0000-E007F) render as
  nothing in every terminal and chat UI but are visible to a tokenizer: the classic
  ASCII-smuggling prompt-injection channel. Bidi embeddings/overrides/isolates
  (U+202A-202E, U+2066-2069) plus the LTR/RTL marks (U+200E/U+200F) let text read
  one way to the user and another to the model ("Trojan Source").

TR51 emoji tag sequences (U+1F3F4 black-flag base + tag spec chars + U+E007F CANCEL
TAG, e.g. the Scotland/Wales flags) are the ONE legitimate use of the tag block and
are preserved.
"""

from __future__ import annotations

import re

# Full ECMA-48: CSI, OSC (BEL or ST terminated), DCS/SOS/PM/APC strings, nF,
# Fp/Fe/Fs single-byte finals, and the 8-bit C1 equivalents.
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b"
    r"(?:"
    r"\[[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"     # CSI sequence
    r"|\][\s\S]*?(?:\x07|\x1b\\)"                  # OSC (BEL or ST terminator)
    r"|[PX^_][\s\S]*?(?:\x1b\\)"                   # DCS/SOS/PM/APC strings
    r"|[\x20-\x2f]+[\x30-\x7e]"                    # nF escape sequences
    r"|[\x30-\x7e]"                                 # Fp/Fe/Fs single-byte
    r")"
    r"|\x9b[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]"       # 8-bit CSI
    r"|\x9d[\s\S]*?(?:\x07|\x9c)"                       # 8-bit OSC
    r"|[\x80-\x9f]",                                    # Other 8-bit C1 controls
    re.DOTALL,
)

# Fast-path checks: skip the full regex when no candidate code point is present.
_HAS_ESCAPE = re.compile(r"[\x1b\x80-\x9f]")
_HAS_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_HAS_UNICODE_TAG = re.compile(r"[\U000E0000-\U000E007F]")

# C0 controls minus tab/newline/CR, plus DEL. strip_ansi() only removes *sequences*,
# so bare controls (BEL, backspace, NUL, unit separators) would still pass through.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# TAG block: keep a complete TR51 emoji tag sequence, strip every other tag char.
_UNICODE_TAG_SUB_RE = re.compile(
    r"(\U0001F3F4[\U000E0020-\U000E007E]+\U000E007F)"  # valid emoji tag seq (kept)
    r"|[\U000E0000-\U000E007F]"                        # any other tag char (stripped)
)

# Bidi embeddings/overrides (U+202A-202E), isolates (U+2066-2069) and the
# directional marks U+200E (LRM) / U+200F (RLM). ZWJ/ZWNJ are deliberately kept:
# emoji sequences and several scripts need them.
_BIDI_CONTROL_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def strip_ansi(text: str) -> str:
    """Remove ECMA-48 escape sequences; clean text passes through unchanged."""
    if not text or not _HAS_ESCAPE.search(text):
        return text
    return _ANSI_ESCAPE_RE.sub("", text)


def sanitize_display_text(text: str) -> str:
    """Sanitize stored/untrusted text before it is echoed to a terminal.

    Strips ANSI sequences AND bare control characters, keeping only newlines/tabs.
    ``\\r`` becomes ``\\n`` (``\\r\\n`` collapses to one newline) so carriage-return
    overwrite spoofing cannot hide printed content from a replaying terminal. Rich's
    ``Text()`` does not neutralize raw escape bytes, so a replayed message must not be
    able to clear the screen, retitle the window, move the cursor or restyle UI.
    """
    if not text or not _HAS_CONTROL.search(text):
        return text
    text = strip_ansi(text)
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_CHARS_RE.sub("", text)


def strip_unicode_tags(text: str) -> str:
    """Remove invisible Unicode TAG chars; valid TR51 emoji tag sequences are kept.

    Returns the input unchanged (fast path) when no plane-14 tag character exists.
    """
    if not text or not _HAS_UNICODE_TAG.search(text):
        return text
    return _UNICODE_TAG_SUB_RE.sub(lambda match: match.group(1) or "", text)


def strip_bidi_controls(text: str) -> str:
    """Remove bidi embedding/override/isolate controls and the LRM/RLM marks."""
    if not text or not _BIDI_CONTROL_RE.search(text):
        return text
    return _BIDI_CONTROL_RE.sub("", text)


def strip_tool_metadata_text(text: str) -> str:
    """``strip_unicode_tags`` plus bidi controls, for tool names/descriptions."""
    return strip_bidi_controls(strip_unicode_tags(text))


def strip_unicode_tags_deep(value):
    """Apply ``strip_unicode_tags`` to every string in a nested dict/list/tuple.

    Server-controlled JSON payloads (structured content, ``_meta``) can smuggle
    invisible TAG chars in nested strings that a flat strip of the outer text never
    reaches. Dict keys are sanitized too.
    """
    if isinstance(value, str):
        return strip_unicode_tags(value)
    if isinstance(value, dict):
        cleaned: dict = {}
        for key, item in value.items():
            clean_key = strip_unicode_tags_deep(key) if isinstance(key, str) else key
            cleaned[clean_key] = strip_unicode_tags_deep(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return type(value)(strip_unicode_tags_deep(item) for item in value)
    return value


def sanitize_model_text(text: str) -> str:
    """Full purification pass for text that reaches the model's context.

    Order matters: tag chars and ANSI sequences are removed first (they may contain
    control bytes that would otherwise perturb the C0 scan), then CR normalization and
    bare-control removal, then bidi controls. Functionally idempotent.
    """
    if not text:
        return text
    text = strip_unicode_tags(text)
    text = sanitize_display_text(text)
    return strip_bidi_controls(text)
