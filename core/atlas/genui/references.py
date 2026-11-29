"""Projection of ``::visualize`` references out of assistant Markdown.

The assistant writes a normal reply and, where the visual belongs, one line:

    ::visualize{"path":"C:/work/.atlas/visualize/flow.html","title":"Flow"}

The message renderer must not show that line as prose, and a partially streamed
directive must never flash raw JSON.  This module owns that projection on the
server side so non-desktop clients (sharing, exports, tests) can reuse the exact
same rules as the renderer.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal

from .contract import GenUiError, GenUiReference, validate_reference_payload

DIRECTIVE_NAME = "visualize"
_DIRECTIVE_RE = re.compile(r"::visualize(?=[\s{])", re.IGNORECASE)


@dataclass(frozen=True)
class GenUiPart:
    """One projected piece of assistant content."""

    kind: Literal["text", "ui", "pending", "invalid"]
    text: str = ""
    reference: GenUiReference | None = None
    offset: int = 0

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {"kind": self.kind}
        if self.kind == "text":
            payload["text"] = self.text
        elif self.kind == "ui" and self.reference is not None:
            payload["reference"] = self.reference.as_dict()
        if self.kind != "text":
            payload["offset"] = self.offset
        return payload


@dataclass(frozen=True)
class _Directive:
    start: int
    end: int
    raw: str
    decoded: dict[str, object] | None


def _markdown_code_ranges(text: str) -> list[tuple[int, int]]:
    """Ranges covered by fenced blocks and inline code spans.

    References inside examples must stay literal text; this intentionally
    covers the common Markdown shapes without a full parser.
    """

    ranges: list[tuple[int, int]] = []
    fence_start: int | None = None
    fence_char = ""
    line_start = 0
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        fence = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence_start is None:
            if fence:
                fence_start = line_start
                fence_char = fence.group(1)[0]
        elif fence and stripped.startswith(fence_char * 3):
            ranges.append((fence_start, line_start + len(line)))
            fence_start = None
            fence_char = ""
        line_start += len(line)
    if fence_start is not None:
        ranges.append((fence_start, len(text)))

    # Inline code spans, skipping anything already inside a fenced block.
    for match in re.finditer(r"`+[^\n`]*`+", text):
        start, end = match.span()
        if any(start >= left and start < right for left, right in ranges):
            continue
        ranges.append((start, end))
    return sorted(ranges)


def _inside(ranges: list[tuple[int, int]], index: int) -> bool:
    return any(left <= index < right for left, right in ranges)


def _scan_json_object(text: str, start: int) -> int | None:
    """Return the end index (exclusive) of a balanced JSON object at ``start``.

    Strings and escapes are respected; comments and trailing prose are not
    accepted.  Returns ``None`` when the object is not closed yet.
    """

    if start >= len(text) or text[start] != "{":
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index + 1
    return None


def _directives(text: str) -> tuple[list[_Directive], int | None]:
    """Collect complete directives and an unterminated-tail start offset."""

    code_ranges = _markdown_code_ranges(text)
    directives: list[_Directive] = []
    pending_tail: int | None = None
    for match in _DIRECTIVE_RE.finditer(text):
        start = match.start()
        if _inside(code_ranges, start):
            continue
        cursor = match.end()
        while cursor < len(text) and text[cursor] in " \t\r\n":
            cursor += 1
        if cursor >= len(text) or text[cursor] != "{":
            # A bare directive prefix at the tail is a streaming artifact.
            pending_tail = start
            continue
        end = _scan_json_object(text, cursor)
        if end is None:
            pending_tail = start
            continue
        raw = text[cursor:end]
        try:
            decoded = json.loads(raw)
        except (ValueError, TypeError):
            directives.append(_Directive(start=start, end=end, raw=raw, decoded=None))
            continue
        directives.append(
            _Directive(
                start=start,
                end=end,
                raw=raw,
                decoded=decoded if isinstance(decoded, dict) else None,
            )
        )
    return directives, pending_tail


def project_gen_ui_references(text: str, completed: bool = True) -> list[GenUiPart]:
    """Split assistant content into text, UI, pending and invalid parts.

    While a message is streaming every recognised directive becomes
    ``pending`` (rendered as a compact placeholder, never raw JSON).  Once the
    message settles, valid directives become ``ui`` and malformed ones become
    ``invalid`` so failures stay visible instead of silently disappearing.
    """

    directives, pending_tail = _directives(text)
    parts: list[GenUiPart] = []
    cursor = 0
    for directive in directives:
        if directive.start < cursor:
            continue
        if directive.start > cursor:
            parts.append(GenUiPart(kind="text", text=text[cursor:directive.start]))
        cursor = directive.end
        if not completed:
            parts.append(GenUiPart(kind="pending", offset=directive.start))
            continue
        if directive.decoded is None:
            parts.append(GenUiPart(kind="invalid", offset=directive.start))
            continue
        try:
            reference = validate_reference_payload(directive.decoded)
        except GenUiError:
            parts.append(GenUiPart(kind="invalid", offset=directive.start))
        else:
            parts.append(GenUiPart(kind="ui", reference=reference, offset=directive.start))

    tail_end = len(text)
    pending_at_tail = not completed and pending_tail is not None and pending_tail >= cursor
    if pending_at_tail:
        tail_end = pending_tail  # type: ignore[assignment]
    tail = text[cursor:tail_end]
    if tail:
        parts.append(GenUiPart(kind="text", text=tail))
    elif not parts:
        parts.append(GenUiPart(kind="text", text=""))
    if pending_at_tail:
        parts.append(GenUiPart(kind="pending", offset=pending_tail))  # type: ignore[arg-type]
    return parts


def strip_gen_ui_references(text: str, completed: bool = True) -> str:
    """Remove complete references for compact previews and notifications."""

    pieces = [
        part.text
        for part in project_gen_ui_references(text, completed)
        if part.kind == "text"
    ]
    return "".join(pieces).strip()


def has_gen_ui_reference(text: str) -> bool:
    """Fast check used by the renderer before paying for projection."""

    return "::visualize" in text.lower()


def collect_gen_ui_references(text: str, completed: bool = True) -> list[GenUiReference]:
    """Unique references by source path, in first-appearance order.

    A reply may repeat the same file reference while revising a visual; the
    conversation should still show one card per source file.
    """

    seen: set[str] = set()
    references: list[GenUiReference] = []
    for part in project_gen_ui_references(text, completed):
        if part.kind != "ui" or part.reference is None or part.reference.path in seen:
            continue
        seen.add(part.reference.path)
        references.append(part.reference)
    return references


def project_to_dicts(text: str, completed: bool = True) -> list[dict[str, object]]:
    return [part.as_dict() for part in project_gen_ui_references(text, completed)]
