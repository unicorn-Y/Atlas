"""Markdown-aware reply chunking and long-reply planning (HPACK-23 / E-23).

No channel may hard-truncate a reply.  :func:`chunk_markdown` splits text into
platform-sized pieces that still render: it never cuts inside a fenced code
block (a split closes the fence and reopens it with the same language tag),
never cuts a Markdown link or URL in the middle, and splits pipe tables between
rows while repeating the header + separator on every continuation piece.

:func:`plan_long_reply` adds the delivery decision: a reply that would need
more than ``max_messages`` pieces is sent as one file (``as_file=True``) when
the adapter has an upload path, and falls back to the (still complete) piece
list when it does not.  ``text`` is always preserved verbatim — only structural
fence/table markers may be inserted, and they never replace original content.

Limits are measured in characters (what every adapter in this tree enforces),
not bytes.  WeCom keeps its own UTF-8 byte splitter for its 2048-byte wire cap.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Per-reply message ceiling before a reply is uploaded as one file.
DEFAULT_MAX_REPLY_MESSAGES = 6
#: Slack tolerates slightly longer bursts before a file upload is preferable.
SLACK_MAX_REPLY_MESSAGES = 8
#: Email is one long body by nature; the cap only stops absurd multi-mail loops.
EMAIL_MAX_REPLY_MESSAGES = 20
#: Historical name kept for callers that import the constant.
MAX_SPLIT_MESSAGES = DEFAULT_MAX_REPLY_MESSAGES

FENCE_CLOSE = "\n```"

_FENCE_RE = re.compile(r"^( {0,3})(`{3,})([^`]*)$")
_TABLE_ROW_RE = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$")
_SENTENCE_END_RE = re.compile(r"[。！？；…](?=\s|$)|[.!?](?=\s|$)")
_URL_TOKEN_RE = re.compile(r"^(?:https?://|www\.|mailto:)|://")


@dataclass(slots=True)
class ChunkPlan:
    """The outbound plan for one complete reply.

    ``messages`` always holds every piece of ``text`` (never truncated);
    ``as_file`` tells an adapter with an upload path to send ``text`` whole
    instead, and adapters without one fall back to ``messages`` unchanged.
    """

    text: str
    limit: int
    messages: list[str] = field(default_factory=list)
    as_file: bool = False
    max_messages: int = DEFAULT_MAX_REPLY_MESSAGES

    @property
    def count(self) -> int:
        return len(self.messages)

    @property
    def total_chars(self) -> int:
        return len(self.text)


@dataclass(slots=True)
class _TableBlock:
    start: int
    first_row: int
    end: int
    header: str


def fence_state_after(
    text: str, in_code: bool = False, lang: str = ""
) -> tuple[bool, str]:
    """``(in_fence, language)`` after scanning *text* line by line.

    A fence opens on a line starting with up to three spaces and three or more
    backticks; the remainder of that line is the info/language string.  While
    inside a fence, a bare/annotated backtick line of at least the opening
    length closes it.
    """
    open_len = 3
    for line in str(text).split("\n"):
        match = _FENCE_RE.match(line)
        if not match:
            continue
        ticks = match.group(2)
        if not in_code:
            in_code = True
            lang = match.group(3).strip()
            open_len = len(ticks)
        elif not match.group(3).strip() and len(ticks) >= open_len:
            in_code = False
            lang = ""
    return in_code, lang


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    for index, char in enumerate(text):
        if char == "\n":
            offsets.append(index + 1)
    return offsets


def _table_blocks(text: str) -> list[_TableBlock]:
    """Pipe tables (header row + ``|---|`` separator + body rows) in *text*."""
    lines = text.splitlines(keepends=True)
    if len(lines) < 3:
        return []
    offsets = _line_offsets(text)
    blocks: list[_TableBlock] = []
    index = 0
    while index < len(lines) - 1:
        line = lines[index]
        separator = lines[index + 1]
        if not _TABLE_ROW_RE.match(line) or not _TABLE_SEP_RE.match(separator):
            index += 1
            continue
        first_row_index = index + 2
        end_index = first_row_index
        while end_index < len(lines) and _TABLE_ROW_RE.match(lines[end_index]):
            end_index += 1
        if first_row_index >= len(lines):
            index += 1
            continue
        start = offsets[index]
        first_row = offsets[first_row_index]
        blocks.append(
            _TableBlock(
                start=start,
                first_row=first_row,
                end=offsets[end_index] if end_index < len(lines) else len(text),
                header=text[start:first_row].rstrip("\n"),
            )
        )
        index = end_index
    return blocks


def _table_region_end(text: str) -> int:
    """Offset where the leading run of table rows in *text* ends."""
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not _TABLE_ROW_RE.match(line):
            return offset
        offset += len(line)
    return offset


def _open_link_bracket(text: str) -> int:
    """Index of a ``[`` whose Markdown link is still open at *text* end, else -1."""
    index, open_at, in_dest = 0, -1, False
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if in_dest:
            if char == ")":
                in_dest = False
                open_at = -1
        elif char == "[":
            if open_at < 0:
                open_at = index
        elif char == "]":
            if open_at >= 0 and text.startswith("(", index + 1):
                in_dest = True
                index += 1
            else:
                open_at = -1
        index += 1
    return open_at


def _unmatched_backtick(text: str) -> int:
    """Index of the last unescaped backtick when the span count is odd, else -1."""
    if (text.count("`") - text.count("\\`")) % 2 == 0:
        return -1
    position = text.rfind("`")
    while position > 0 and text[position - 1] == "\\":
        position = text.rfind("`", 0, position)
    return position


def _word_start(text: str, position: int) -> int:
    left = max(text.rfind("\n", 0, position), text.rfind(" ", 0, position))
    return left + 1 if left >= 0 else 0


def _url_guard(text: str, split_at: int, budget: int) -> int:
    """Retreat a split out of the middle of a URL / Markdown link destination."""
    if split_at <= 0:
        return split_at
    left = _word_start(text, split_at)
    right = split_at
    while right < len(text) and not text[right].isspace():
        right += 1
    token = text[left:right]
    # A split between "](" and the closing ")" is inside the destination.
    paren = text.rfind("](", 0, split_at)
    close = text.find(")", paren + 2) if paren >= 0 else -1
    in_destination = paren >= 0 and (close < 0 or close >= split_at)
    looks_like_url = bool(_URL_TOKEN_RE.search(token[:24])) or token.startswith("(")
    if in_destination or looks_like_url:
        target = left
        if in_destination and paren >= 0:
            bracket = text.rfind("[", 0, paren)
            if bracket >= 0:
                target = bracket
        if target >= 1 and target > budget // 4:
            return target
    return split_at


def _retreat_hazards(text: str, split_at: int, budget: int) -> int:
    """Keep a split out of inline code spans and unclosed Markdown links."""
    while True:
        candidate = text[:split_at]
        moved = False
        tick = _unmatched_backtick(candidate)
        if tick > 0:
            safe = max(candidate.rfind(" ", 0, tick), candidate.rfind("\n", 0, tick)) + 1
            if safe >= 1 and safe > budget // 4:
                split_at = safe
                moved = True
        bracket = _open_link_bracket(text[:split_at])
        if bracket > 0:
            safe = max(
                text.rfind(" ", 0, bracket), text.rfind("\n", 0, bracket)
            ) + 1
            if safe >= 1 and safe > budget // 4:
                split_at = safe
                moved = True
        if not moved:
            return split_at


def _table_adjustment(
    text: str, split_at: int, budget: int, carry_header: str | None
) -> tuple[int, str | None]:
    """Move a split to a table row boundary and compute the header to repeat."""
    if carry_header is not None:
        # ``text`` starts inside the same table: keep splitting between rows.
        region_end = _table_region_end(text)
        if 0 < split_at < region_end:
            line_start = text.rfind("\n", 0, split_at) + 1
            if line_start <= 0:
                line_start = min(split_at, budget)
            return line_start, carry_header
        return split_at, None
    for block in _table_blocks(text):
        if block.start < split_at <= block.first_row:
            return block.start, None
        if block.first_row < split_at < block.end:
            line_start = text.rfind("\n", 0, split_at) + 1
            if line_start <= block.first_row:
                line_start = block.first_row
            if line_start < 1:
                line_start = split_at
            return line_start, block.header
        if (
            block.start > 0
            and block.start < split_at < block.end
            and (block.end - block.start) <= budget
            and block.start > budget // 4
        ):
            return block.start, None
    return split_at, None


def _natural_split(text: str, budget: int) -> int:
    """Best break point at or before *budget* (newline > sentence > space > hard)."""
    if budget >= len(text):
        return len(text)
    region = text[:budget]
    newline = region.rfind("\n")
    if newline >= max(1, budget // 2):
        return newline + 1
    sentence = None
    for match in _SENTENCE_END_RE.finditer(region):
        sentence = match.end()
    if sentence is not None and sentence >= max(1, budget // 2):
        return sentence
    space = region.rfind(" ")
    if space >= 1:
        return space + 1
    return max(1, budget)


def _choose_split(
    text: str, budget: int, carry_header: str | None
) -> tuple[int, str | None]:
    split_at = _natural_split(text, budget)
    split_at = _retreat_hazards(text, split_at, budget)
    split_at = _url_guard(text, split_at, budget)
    split_at, next_header = _table_adjustment(text, split_at, budget, carry_header)
    if split_at < 1:
        split_at = max(1, budget)
        next_header = carry_header
    if split_at > len(text):
        split_at = len(text)
    return split_at, next_header


def chunk_markdown(
    text: str, limit: int, *, max_messages: int | None = None
) -> list[str]:
    """Split *text* into renderable pieces of at most *limit* characters.

    Fenced code blocks are closed and reopened around a split (the reopening
    piece repeats the language tag) and pipe tables repeat their header.  The
    union of the pieces carries every original character; inserted fence/table
    markers are additive structure only.  ``max_messages`` is advisory: the
    splitter never truncates, so callers use :func:`plan_long_reply` to turn an
    over-cap plan into a file upload.
    """
    del max_messages  # advisory only: chunking itself never truncates
    source = str(text or "")
    limit = max(1, int(limit))
    if len(source) <= limit:
        return [source] if source else []
    chunks: list[str] = []
    remaining = source
    carry_lang: str | None = None
    carry_header: str | None = None
    guard = len(source) + 16  # defensive: every iteration consumes at least one char
    while remaining and guard > 0:
        guard -= 1
        prefix = ""
        if carry_lang is not None:
            prefix = f"```{carry_lang}\n"
        elif carry_header:
            prefix = f"{carry_header}\n"
        # Reopened fence/table headers are the only fixed overhead; a closing
        # fence is reserved only when this piece actually leaves one open.
        budget = limit - len(prefix)
        if budget < 1:
            budget = max(1, limit // 2)
        tail = ""
        if carry_lang is not None:
            still_open, _ = fence_state_after(remaining, True, carry_lang)
            if still_open:
                tail = FENCE_CLOSE
        if len(prefix) + len(remaining) + len(tail) <= limit:
            chunks.append(prefix + remaining + tail)
            remaining = ""
            break
        split_at, next_header = _choose_split(
            remaining, min(budget, len(remaining) - 1), carry_header
        )
        body = remaining[:split_at]
        in_code, lang = fence_state_after(body, carry_lang is not None, carry_lang or "")
        shrink_guard = 4
        while (
            in_code
            and len(prefix) + len(body) + len(FENCE_CLOSE) > limit
            and shrink_guard > 0
        ):
            # Closing the fence this piece opened must still fit the platform cap.
            shrink_guard -= 1
            overflow = len(prefix) + len(body) + len(FENCE_CLOSE) - limit
            split_at, next_header = _choose_split(
                remaining, max(1, len(body) - max(1, overflow)), carry_header)
            body = remaining[:split_at]
            in_code, lang = fence_state_after(body, carry_lang is not None, carry_lang or "")
        remaining = remaining[split_at:]
        if in_code:
            chunks.append(prefix + body + FENCE_CLOSE)
            carry_lang = lang
            carry_header = None
        else:
            chunks.append(prefix + body)
            carry_lang = None
            carry_header = next_header
    if remaining:  # guard exhausted (pathological limit); the rest is never dropped
        chunks.append(remaining)
    return [chunk for chunk in chunks if chunk != ""] or [""]


def plan_long_reply(
    text: str, limit: int, max_messages: int = DEFAULT_MAX_REPLY_MESSAGES
) -> ChunkPlan:
    """Full delivery plan for one reply: markdown-aware pieces + file fallback."""
    source = str(text or "")
    limit = max(1, int(limit))
    cap = max(1, int(max_messages)) if max_messages and int(max_messages) > 0 else None
    messages = chunk_markdown(source, limit)
    as_file = bool(cap is not None and len(messages) > cap)
    return ChunkPlan(
        text=source,
        limit=limit,
        messages=messages,
        as_file=as_file,
        max_messages=cap or 0,
    )


__all__ = [
    "ChunkPlan",
    "DEFAULT_MAX_REPLY_MESSAGES",
    "EMAIL_MAX_REPLY_MESSAGES",
    "FENCE_CLOSE",
    "MAX_SPLIT_MESSAGES",
    "SLACK_MAX_REPLY_MESSAGES",
    "chunk_markdown",
    "fence_state_after",
    "plan_long_reply",
]