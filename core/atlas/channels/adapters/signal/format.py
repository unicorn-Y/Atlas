"""Signal text formatting and UTF-16 aware chunking.

Signal carries rich text as ``bodyRanges`` (signal-cli ``textStyle`` /
``textStyles``), a ``start:length:STYLE`` string whose offsets are **UTF-16 code
units**, not Python characters.  A message longer than Signal's 8000-unit cap
must be split at Python character boundaries (never inside a surrogate pair),
and every style range must be translated into the chunk's local coordinate
space so a bold run that crosses the boundary stays bold on both sides.

:func:`markdown_to_signal` converts Markdown into plain text plus full-message
styles; :func:`split_signal_formatted` performs the boundary work.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

SIGNAL_DEFAULT_LIMIT = 8000

STYLE_BOLD = "BOLD"
STYLE_ITALIC = "ITALIC"
STYLE_STRIKETHROUGH = "STRIKETHROUGH"
STYLE_MONOSPACE = "MONOSPACE"

_CODE_BLOCK_RE = re.compile(r"(?P<fence>`{3,})[a-zA-Z0-9_+-]*\n?(?P<body>.*?)(?P=fence)", re.DOTALL)
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+")
_INLINE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"`(.+?)`"), STYLE_MONOSPACE),
    (re.compile(r"\*\*(.+?)\*\*", re.DOTALL), STYLE_BOLD),
    (re.compile(r"__(.+?)__", re.DOTALL), STYLE_BOLD),
    (re.compile(r"~~(.+?)~~", re.DOTALL), STYLE_STRIKETHROUGH),
    (re.compile(r"(?<!\*)\*(?!\*| )(.+?)(?<!\*)\*(?!\*)"), STYLE_ITALIC),
    (re.compile(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)"), STYLE_ITALIC),
)


def utf16_len(text: str) -> int:
    """Length of *text* in UTF-16 code units."""
    return len(str(text).encode("utf-16-le")) // 2


def _utf16_prefix(text: str, end: int) -> int:
    """UTF-16 offset of Python character index *end*."""
    if end <= 0:
        return 0
    return utf16_len(text[:end])


@dataclass(slots=True)
class SignalStyle:
    """One ``textStyle`` range in UTF-16 code units."""

    start: int
    length: int
    style: str

    @property
    def end(self) -> int:
        return self.start + self.length

    def as_param(self) -> str:
        return f"{self.start}:{self.length}:{self.style}"


@dataclass(slots=True)
class SignalChunk:
    """One outbound Signal message body plus its block-local style ranges."""

    text: str
    styles: list[SignalStyle] = field(default_factory=list)
    index: int = 0
    total: int = 1

    @property
    def utf16_length(self) -> int:
        return utf16_len(self.text)

    def style_params(self) -> list[str]:
        return [style.as_param() for style in self.styles]


class _Builder:
    """Accumulates output text while recording character-based style ranges."""

    __slots__ = ("parts", "length", "styles")

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.length = 0
        self.styles: list[tuple[int, int, str]] = []

    def append(self, value: str) -> None:
        if not value:
            return
        self.parts.append(value)
        self.length += len(value)

    def append_styled(self, value: str, style: str) -> None:
        if not value:
            return
        start = self.length
        self.parts.append(value)
        self.length += len(value)
        self.styles.append((start, len(value), style))

    def text(self) -> str:
        return "".join(self.parts)


def _consume_inline(prose: str, builder: _Builder) -> None:
    """Emit *prose* with the first (leftmost, non-nested) inline style removed."""
    cursor = 0
    while cursor < len(prose):
        best: tuple[re.Match[str], str] | None = None
        for pattern, style in _INLINE_PATTERNS:
            match = pattern.search(prose, cursor)
            if match is None:
                continue
            if best is None or match.start() < best[0].start():
                best = (match, style)
        if best is None:
            builder.append(prose[cursor:])
            return
        match, style = best
        builder.append(prose[cursor : match.start()])
        builder.append_styled(match.group(1), style)
        cursor = match.end()


def _consume_prose(segment: str, builder: _Builder) -> None:
    """Convert headings and inline markers in one unfenced prose run."""
    for line in segment.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        heading = _HEADING_RE.match(body)
        if heading is not None:
            title_start = builder.length
            _consume_inline(body[heading.end() :], builder)
            if builder.length > title_start:
                # The ``#`` marker is dropped; the rendered title becomes bold.
                builder.styles.append(
                    (title_start, builder.length - title_start, STYLE_BOLD)
                )
        else:
            _consume_inline(body, builder)
        builder.append(ending)


def markdown_to_signal(text: str) -> tuple[str, list[SignalStyle]]:
    """Markdown → Signal plain text with full-message UTF-16 style ranges.

    Fenced code blocks keep their contents verbatim and become one MONOSPACE
    range; headings lose their ``#`` markers and become BOLD; inline code,
    bold, strikethrough and italic markers are consumed and recorded as styles.
    """
    source = str(text or "")
    builder = _Builder()
    cursor = 0
    for match in _CODE_BLOCK_RE.finditer(source):
        _consume_prose(source[cursor : match.start()], builder)
        body = match.group("body")
        if body.endswith("\n"):
            body = body[:-1]
        builder.append_styled(body, STYLE_MONOSPACE)
        cursor = match.end()
    _consume_prose(source[cursor:], builder)
    rendered = builder.text()
    styles = [
        SignalStyle(
            start=_utf16_prefix(rendered, start),
            length=utf16_len(rendered[start : start + length]),
            style=style,
        )
        for start, length, style in builder.styles
        if length > 0
    ]
    styles.sort(key=lambda item: (item.start, item.length))
    return rendered, styles


def _normalize_styles(styles: object) -> list[tuple[int, int, str]]:
    """Accept ``SignalStyle`` objects, ``"start:len:STYLE"`` strings or triples."""
    normalized: list[tuple[int, int, str]] = []
    for item in styles if isinstance(styles, (list, tuple)) else ():
        start = length = 0
        style = ""
        if isinstance(item, SignalStyle):
            start, length, style = item.start, item.length, item.style
        elif isinstance(item, str):
            parts = item.split(":", 2)
            if len(parts) != 3:
                continue
            try:
                start, length = int(parts[0]), int(parts[1])
            except ValueError:
                continue
            style = parts[2]
        elif isinstance(item, (tuple, list)) and len(item) == 3:
            try:
                start, length = int(item[0]), int(item[1])
            except (TypeError, ValueError):
                continue
            style = str(item[2])
        else:
            continue
        if start < 0 or length <= 0 or not style:
            continue
        normalized.append((start, length, style.upper()))
    normalized.sort(key=lambda value: (value[0], value[1]))
    return normalized


def _localize_styles(
    styles: list[tuple[int, int, str]], chunk_start: int, chunk_end: int
) -> list[SignalStyle]:
    """Translate full-message UTF-16 ranges into a chunk-local range list."""
    localized: list[SignalStyle] = []
    for start, length, style in styles:
        end = start + length
        overlap_start = max(start, chunk_start)
        overlap_end = min(end, chunk_end)
        if overlap_start < overlap_end:
            localized.append(
                SignalStyle(
                    start=overlap_start - chunk_start,
                    length=overlap_end - overlap_start,
                    style=style,
                )
            )
    return localized


def _utf16_offsets(text: str) -> list[int]:
    """Cumulative UTF-16 offset at every Python character boundary."""
    offsets = [0]
    total = 0
    for char in text:
        total += 2 if ord(char) > 0xFFFF else 1
        offsets.append(total)
    return offsets


def split_signal_formatted(
    text: str,
    limit: int = SIGNAL_DEFAULT_LIMIT,
    styles: object = None,
    *,
    text_styles: object = None,
) -> list[SignalChunk]:
    """Split *text* into chunks of at most *limit* UTF-16 code units.

    ``styles`` are full-message ranges (``SignalStyle``/``"s:l:STYLE"``); each
    returned chunk carries the ranges clipped to that chunk with offsets
    relative to the chunk start.  Every chunk's UTF-16 length is <= *limit* and
    the chunks concatenate back to the original text (no truncation).

    ``text_styles`` is an alias for ``styles`` (signal-cli's parameter name).
    The ``(text, styles, limit)`` calling order from older call sites is also
    accepted when the second positional argument is not an integer limit.
    """
    if not isinstance(limit, int) and styles is None:
        styles, limit = limit, SIGNAL_DEFAULT_LIMIT
    if styles is None and text_styles is not None:
        styles = text_styles
    source = str(text or "")
    if not source:
        return []
    limit = max(1, int(limit))
    normalized = _normalize_styles(styles)
    offsets = _utf16_offsets(source)
    total = offsets[-1]
    if total <= limit:
        return [
            SignalChunk(
                text=source,
                styles=_localize_styles(normalized, 0, total),
                index=1,
                total=1,
            )
        ]
    chunks: list[SignalChunk] = []
    start = 0
    length = len(source)
    while start < length:
        end = start + 1
        while end <= length and offsets[end] - offsets[start] <= limit:
            end += 1
        end -= 1
        if end <= start:
            # A single character wider than the cap cannot be split; emit it
            # whole rather than dropping it (never a truncation).
            end = start + 1
        chunk_styles = _localize_styles(normalized, offsets[start], offsets[end])
        chunks.append(SignalChunk(text=source[start:end], styles=chunk_styles))
        start = end
    total_chunks = len(chunks)
    for index, chunk in enumerate(chunks, start=1):
        chunk.index = index
        chunk.total = total_chunks
    return chunks


__all__ = [
    "SIGNAL_DEFAULT_LIMIT",
    "STYLE_BOLD",
    "STYLE_ITALIC",
    "STYLE_MONOSPACE",
    "STYLE_STRIKETHROUGH",
    "SignalChunk",
    "SignalStyle",
    "markdown_to_signal",
    "split_signal_formatted",
    "utf16_len",
]
