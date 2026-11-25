"""Byte-exact text round-tripping for file mutations (BOM, codec and newlines).

Edited files must keep every byte the edit did not touch: a UTF-16LE file with
a BOM and CRLF endings stays UTF-16LE with that BOM and CRLF after a one-line
change.  :func:`decode_exact` proves the round trip at decode time (an encoder
that would not reproduce the original bytes is refused) and
:func:`encode_exact` restores the original codec, BOM and newline style for the
whole document.

The in-memory form used for matching is LF-normalised because Atlas matches
``old_string`` values written with bare LFs.  ``DecodedFile.raw_text`` keeps the
file's actual newlines for callers that report or diff the original.

Failure policy: a mixed-newline document, an invalid byte sequence, a BOM-less
UTF-16 document or an unknown codec raises an explicit
:class:`EncodingPreservationError`.  Nothing is silently re-encoded as UTF-8 or
rewritten with different newlines.
"""

from __future__ import annotations

import codecs
import re
from dataclasses import dataclass

__all__ = [
    "DecodedFile",
    "DetectionResult",
    "EncodingPreservationError",
    "MixedNewlineError",
    "BomlessUtf16Error",
    "UndecodableTextError",
    "UnsupportedEncodingError",
    "decode_exact",
    "detect_bom",
    "detect_newline_style",
    "encode_exact",
    "normalize_to_lf",
    "restore_newlines",
]

_NEWLINE_RE = re.compile(r"\r\n|\r|\n")

#: BOM -> explicit-endian codec, longest first so the UTF-32LE BOM is not read
#: as a UTF-16LE BOM followed by two NUL bytes.
_BOM_CODECS: tuple[tuple[bytes, str], ...] = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)

_UTF8_ALIASES = frozenset({"utf-8", "utf8", "u8", "utf_8"})
_UTF8_SIG_ALIASES = frozenset({"utf-8-sig", "utf_8_sig"})
_UTF16_IMPLICIT = frozenset({"utf-16", "utf16", "utf_16", "unicode"})
_UTF32_IMPLICIT = frozenset({"utf-32", "utf32", "utf_32"})
NEWLINE_CRLF = "\r\n"
NEWLINE_LF = "\n"
NEWLINE_CR = "\r"


class EncodingPreservationError(ValueError):
    """The file cannot be decoded and re-encoded without changing untouched bytes."""


class MixedNewlineError(EncodingPreservationError):
    """The document mixes newline styles, so one style cannot be restored safely."""

    def __init__(self, styles: frozenset[str]) -> None:
        self.styles = styles
        shown = ", ".join(sorted(repr(style) for style in styles))
        super().__init__(
            f"file mixes newline styles ({shown}); refusing to rewrite it under a single style"
        )


class UndecodableTextError(EncodingPreservationError):
    """The bytes are not valid text for the selected codec."""


class BomlessUtf16Error(UndecodableTextError):
    """NUL parity says UTF-16, but without a BOM the endianness is a guess."""


class UnsupportedEncodingError(EncodingPreservationError):
    """The requested codec is unknown or cannot round-trip this document."""


@dataclass(frozen=True)
class DetectionResult:
    """What the leading bytes and newline scan say about a file."""

    encoding: str
    bom: bytes
    newline: str | None


@dataclass(frozen=True)
class DecodedFile:
    """One file decoded for editing.

    ``text`` is the LF-normalised matching form; ``raw_text`` is the decoded
    document exactly as stored.  ``encoding`` is always an explicit-endian codec
    (``utf-16-le`` rather than ``utf-16``) so :func:`encode_exact` never has to
    guess again; ``bom`` is the exact BOM bytes that were stripped.
    """

    text: str
    raw_text: str
    encoding: str
    bom: bytes
    newline: str | None

    @property
    def newline_style(self) -> str:
        """``CRLF``/``LF``/``CR`` (``LF`` for a document without line breaks)."""
        if self.newline == NEWLINE_CRLF:
            return "CRLF"
        if self.newline == NEWLINE_CR:
            return "CR"
        return "LF"


def detect_bom(raw: bytes) -> tuple[bytes, str | None]:
    """Return ``(bom_bytes, explicit-endian codec)``; ``(b"", None)`` without a BOM."""
    for bom, codec in _BOM_CODECS:
        if raw.startswith(bom):
            return bom, codec
    return b"", None


def _newline_styles(text: str) -> frozenset[str]:
    return frozenset(match.group(0) for match in _NEWLINE_RE.finditer(text))


def detect_newline_style(text: str, *, strict: bool = True) -> str | None:
    """The document's single newline style, ``None`` without line breaks.

    :raises MixedNewlineError: when ``strict`` and more than one style occurs.
    """
    styles = _newline_styles(text)
    if not styles:
        return None
    if len(styles) > 1:
        if strict:
            raise MixedNewlineError(styles)
        return None
    return next(iter(styles))


def normalize_to_lf(text: str) -> str:
    """Collapse CRLF and lone CR to LF (the form every matcher compares)."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def restore_newlines(text: str, newline: str | None) -> str:
    """Convert LF-normalised ``text`` to ``newline``; unknown style keeps LF."""
    if newline is None or newline == NEWLINE_LF:
        return text
    return normalize_to_lf(text).replace("\n", newline)


def _normalize_codec(encoding: str) -> str:
    codec = str(encoding or "utf-8").strip().lower()
    if codec in _UTF8_ALIASES:
        return "utf-8"
    if codec in _UTF8_SIG_ALIASES:
        # Without a BOM in the bytes the sig codec would add one that was never
        # there; the BOM (when present) is handled before the codec is chosen.
        return "utf-8"
    try:
        return codecs.lookup(codec).name
    except LookupError as exc:
        raise UnsupportedEncodingError(f"unknown text encoding: {encoding!r}") from exc


def _looks_like_bomless_utf16(raw: bytes) -> bool:
    """Zero-byte parity: ASCII text encodes with NUL in every other byte."""
    head = raw[:4096]
    if len(head) < 4 or b"\x00" not in head:
        return False
    even_nuls = head[0::2].count(0)
    odd_nuls = head[1::2].count(0)
    half = len(head) // 2
    return (even_nuls > half * 0.6) != (odd_nuls > half * 0.6)


def decode_exact(raw: bytes, *, encoding: str | None = None) -> DecodedFile:
    """Decode ``raw`` without losing the information a faithful rewrite needs.

    A BOM in the bytes wins over ``encoding`` (it is the file's own statement of
    its codec).  Without a BOM, ``encoding`` selects the codec and defaults to
    UTF-8.  The result is verified by re-encoding the untouched document: any
    document that cannot reproduce its own bytes is refused here, before an
    editor can publish a silently altered file.
    """
    if not isinstance(raw, (bytes, bytearray)):
        raise TypeError("decode_exact expects bytes")
    data = bytes(raw)
    bom, bom_codec = detect_bom(data)
    if bom_codec is not None:
        codec = bom_codec
        body = data[len(bom):]
    else:
        codec = _normalize_codec(encoding or "utf-8")
        body = data
        if codec in _UTF16_IMPLICIT or codec in _UTF32_IMPLICIT:
            raise UndecodableTextError(
                f"file has no BOM but declares {codec}; use an explicit-endian codec or a BOM"
            )
        if not body:
            return DecodedFile(text="", raw_text="", encoding=codec, bom=b"", newline=None)
        if b"\x00" in body and codec == "utf-8" and _looks_like_bomless_utf16(body):
            raise BomlessUtf16Error(
                "binary-looking NUL pattern indicates BOM-less UTF-16; supply its explicit encoding"
            )
    try:
        raw_text = body.decode(codec, errors="strict")
    except UnicodeDecodeError as exc:
        raise UndecodableTextError(
            f"file is not valid {codec} text at byte {exc.start}: {exc.reason}"
        ) from exc
    newline = detect_newline_style(raw_text, strict=True)
    text = normalize_to_lf(raw_text)
    decoded = DecodedFile(text=text, raw_text=raw_text, encoding=codec, bom=bom, newline=newline)
    # Proof, not hope: re-encode the unchanged document and compare bytes.
    proof = encode_exact(decoded, text)
    if proof != data:
        raise UnsupportedEncodingError(
            f"{codec} text cannot round-trip this file byte-for-byte; refusing a lossy rewrite"
        )
    return decoded


def encode_exact(decoded: DecodedFile, new_text: str) -> bytes:
    """Encode LF-normalised ``new_text`` with the file's codec, BOM and newlines."""
    if not isinstance(new_text, str):
        raise TypeError("encode_exact expects the replacement text as str")
    styled = restore_newlines(new_text, decoded.newline)
    try:
        body = styled.encode(decoded.encoding, errors="strict")
    except UnicodeEncodeError as exc:
        raise UndecodableTextError(
            f"replacement text cannot be encoded as {decoded.encoding}: {exc.reason}"
        ) from exc
    return decoded.bom + body
