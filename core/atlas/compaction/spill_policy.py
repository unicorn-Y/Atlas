"""Token/byte-budgeted tool content with one durable write and a reusable handle.

This is the Atlas counterpart of DSH ``spill-policy``: retain a bounded
head/tail preview of an oversized tool result, persist the complete text once,
and hand the model a durable reference plus exact omission metadata.

The PACK-22 change is that every preview is derived from the payload already in
memory (or from the persisted handle previews), so a single tool result is
encoded and written once. Earlier code re-encoded the whole string for the byte
cap, hashed it again inside the spill store, and re-read the full artifact to
verify it; a message-level pass then did the same work again. ``output_ref`` /
``output_handle`` reuse removes those duplicate branches.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.spill_store import (
    DEFAULT_PREVIEW_BYTES,
    MAX_PAGE_BYTES,
    SpillHandle,
    load_handle,
    read_bytes,
    save_payload,
)

_TRUNCATION_NOTICE = "\n[Tool output truncated; source is {bytes} UTF-8 bytes; full output saved at {ref}]\n"
_MASK_NOTICE = "\n[Old tool output masked; full output: {ref}]\n"


@dataclass(frozen=True, slots=True)
class ClipResult:
    """One model-facing replacement plus the durable reference that backs it."""

    content: str
    output_ref: str | None
    original_bytes: int
    clipped_bytes: int
    handle: dict[str, Any] | None = None


def _trim_partial_prefix(payload: bytes) -> bytes:
    index = len(payload) - 1
    while index >= 0 and (payload[index] & 0xC0) == 0x80 and len(payload) - index <= 3:
        index -= 1
    if index < 0:
        return payload
    lead = payload[index]
    expected = 1 if lead < 0x80 else 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4 if lead < 0xF8 else 0
    if expected == 0:
        return payload
    return payload[:index] if len(payload) - index < expected else payload


def _trim_partial_suffix(payload: bytes) -> bytes:
    index = 0
    while index < len(payload) and (payload[index] & 0xC0) == 0x80:
        index += 1
    return payload[index:]


def retain_head_tail(
    payload: bytes,
    *,
    char_budget: int,
    byte_budget: int,
    head_share: float = 0.75,
) -> tuple[str, str]:
    """Retain UTF-8-safe head and tail slices within both budgets.

    *head_share* splits the character budget (matching the historical 3/4 head,
    1/4 tail shape); the byte budget splits the same way. Each cut decodes only
    at a complete code point boundary.
    """
    total_chars = max(0, int(char_budget))
    total_bytes = max(0, int(byte_budget))
    share = min(max(float(head_share), 0.0), 1.0)
    head_chars = int(total_chars * share)
    tail_chars = total_chars - head_chars
    head_bytes = int(total_bytes * share)
    tail_bytes = total_bytes - head_bytes
    if head_bytes + tail_bytes > len(payload):
        # Never emit the same bytes twice when the budgets overlap a short payload.
        overlap = head_bytes + tail_bytes - len(payload)
        if overlap > 0:
            tail_bytes = max(0, tail_bytes - overlap)
    head = _trim_partial_prefix(payload[:head_bytes]).decode("utf-8", errors="replace")[:head_chars]
    tail = _trim_partial_suffix(payload[-tail_bytes:] if tail_bytes else b"").decode(
        "utf-8", errors="replace",
    )
    if tail_chars:
        tail = tail[-tail_chars:]
    else:
        tail = ""
    return head, tail


def preview_from_handle(
    handle: SpillHandle | dict[str, Any] | str | Path,
    *,
    head_chars: int,
    tail_chars: int,
) -> tuple[str, str]:
    """Build a preview from a persisted handle, reading only what the previews lack.

    The sidecar previews cover ordinary mask/microcompact budgets without any
    file read. Larger heads fall back to one bounded byte page at each end.
    """
    resolved = handle if isinstance(handle, SpillHandle) else load_handle(handle)
    head = resolved.head_preview
    if len(head) < head_chars and head_chars > 0:
        needed = min(MAX_PAGE_BYTES, max(int(head_chars) * 4, resolved.preview_bytes))
        try:
            page = read_bytes(resolved, 0, needed)
        except (OSError, ValueError):
            page = None
        if page is not None:
            head = page.text
    tail = resolved.tail_preview
    if len(tail) < tail_chars and tail_chars > 0 and resolved.bytes:
        needed = min(MAX_PAGE_BYTES, max(int(tail_chars) * 4, resolved.preview_bytes))
        try:
            page = read_bytes(resolved, max(0, resolved.bytes - needed), needed)
        except (OSError, ValueError):
            page = None
        if page is not None:
            tail = page.text
    return head[:head_chars], tail[-tail_chars:] if tail_chars else ""


def _unchanged(text: str, payload: bytes) -> ClipResult:
    size = len(payload)
    return ClipResult(text, None, size, size)


def render_clip_preview(
    text: str,
    payload: bytes,
    ref: str,
    *,
    tool_name: str = "",
    max_chars: int = 50_000,
    max_bytes: int = 400_000,
) -> ClipResult:
    """Build the bounded truncation preview from an already-encoded payload.

    Separated from persistence so the kernel can keep its ``_output_ref``
    evidence seam and still encode the result exactly once.
    """
    max_chars = max(0, int(max_chars))
    max_bytes = max(0, int(max_bytes))
    preview_budget = max(256, min(max_chars, max_bytes))
    tool_prefix = f"[Tool: {tool_name}]\n" if tool_name else ""
    notice = _TRUNCATION_NOTICE.format(bytes=len(payload), ref=ref)
    char_budget = max(0, preview_budget - len(tool_prefix) - len(notice))
    byte_budget = max(0, max_bytes - len(tool_prefix.encode("utf-8")) - len(notice.encode("utf-8")))
    head, tail = retain_head_tail(payload, char_budget=char_budget, byte_budget=byte_budget)
    preview = tool_prefix + head + notice + tail
    return ClipResult(preview, ref, len(payload), len(preview.encode("utf-8")))


def spill_clip_tool_output(
    text: str,
    *,
    directory: str | Path | None,
    tool_name: str = "",
    max_chars: int = 50_000,
    max_bytes: int = 400_000,
    preview_bytes: int = DEFAULT_PREVIEW_BYTES,
    session_id: str = "",
    call_id: str = "",
) -> ClipResult:
    """Persist an over-cap tool result once and return a bounded preview.

    Under both caps nothing is written and the original text is returned. With
    no durable destination the full evidence requirement keeps the original.
    """
    try:
        payload = text.encode("utf-8")
    except UnicodeError:
        return ClipResult(text, None, len(text), len(text))
    max_chars = max(0, int(max_chars))
    max_bytes = max(0, int(max_bytes))
    if len(text) <= max_chars and len(payload) <= max_bytes:
        return _unchanged(text, payload)
    if directory is None:
        return _unchanged(text, payload)
    saved = save_payload(
        payload, directory=Path(directory), preview_bytes=preview_bytes,
        session_id=session_id, tool_name=tool_name, call_id=call_id, label="result",
    )
    if saved is None:
        return _unchanged(text, payload)
    rendered = render_clip_preview(
        text, payload, str(saved["hint"]), tool_name=tool_name,
        max_chars=max_chars, max_bytes=max_bytes,
    )
    return ClipResult(rendered.content, rendered.output_ref, rendered.original_bytes,
                      rendered.clipped_bytes, saved)


def render_mask_preview(
    text: str,
    payload: bytes,
    ref: str,
    *,
    head_chars: int = 4096,
    tail_chars: int = 1024,
    tool_name: str = "",
) -> ClipResult:
    """Build the old-output mask preview (head + notice + tail) from one payload."""
    head_chars = max(0, int(head_chars))
    tail_chars = max(0, int(tail_chars))
    notice = _MASK_NOTICE.format(ref=ref)
    prefix = f"[Tool: {tool_name}]\n" if tool_name else ""
    head = text[:head_chars]
    tail = text[-tail_chars:] if tail_chars else ""
    preview = prefix + head + notice + tail
    return ClipResult(preview, ref, len(payload), len(preview.encode("utf-8")))


def mask_tool_output(
    text: str,
    *,
    directory: str | Path | None,
    threshold_chars: int = 8192,
    head_chars: int = 4096,
    tail_chars: int = 1024,
    tool_name: str = "",
    preview_bytes: int = DEFAULT_PREVIEW_BYTES,
    session_id: str = "",
    call_id: str = "",
) -> ClipResult:
    """Replace an old oversized result with head + notice + tail, persisting it once.

    This is the shared implementation behind ``mask_persisted_tool_result`` and
    ``microcompact`` (both historically built the same preview independently).
    """
    try:
        payload = text.encode("utf-8")
    except UnicodeError:
        return ClipResult(text, None, len(text), len(text))
    threshold = max(0, int(threshold_chars))
    head_chars = max(0, int(head_chars))
    tail_chars = max(0, int(tail_chars))
    if len(text) <= threshold:
        return _unchanged(text, payload)
    if directory is None:
        return _unchanged(text, payload)
    saved = save_payload(
        payload, directory=Path(directory),
        preview_bytes=max(int(preview_bytes), head_chars, tail_chars),
        session_id=session_id, tool_name=tool_name, call_id=call_id, label="result",
    )
    if saved is None:
        return _unchanged(text, payload)
    rendered = render_mask_preview(
        text, payload, str(saved["hint"]), head_chars=head_chars, tail_chars=tail_chars,
        tool_name=tool_name,
    )
    return ClipResult(rendered.content, rendered.output_ref, rendered.original_bytes,
                      rendered.clipped_bytes, saved)


__all__ = [
    "ClipResult",
    "mask_tool_output",
    "preview_from_handle",
    "render_clip_preview",
    "render_mask_preview",
    "retain_head_tail",
    "spill_clip_tool_output",
]
