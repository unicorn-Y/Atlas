"""Per-provider projection of tool-result media onto model content parts.

Atlas had one narrow path: ``read_file`` turned an image into an
``image_url`` block, and every other tool result stayed text. ZCode separates
this concern — tool results are normalized into media parts first, then
projected per model: supported images become image parts, chat-completions
providers get video/PDF textified with metadata, unsupported media becomes a
visible notice, and an ``image_ref`` is also printed as text so a text-only
model can still cite the artifact.

This module owns both halves so every consumer shares one policy:

* :func:`extract_tool_result_media` reads known result shapes
  (``data._image_data_url``, ``content`` blocks, ``data.video_url``/``pdf_url``,
  ``data.media``) without mutating the caller's object.
* :func:`project_tool_result_content` turns a text payload plus media parts
  into the content list for the current route.
* :func:`project_tool_result_message` is the request-side fix-up applied to
  already-built tool messages (``role == "tool"``) inside ``model_call``.

PDF follows ZCode's per-provider rule: an Anthropic Messages route that
declares PDF input receives a native ``document`` block (base64 data URL or a
remote URL); chat-completions style routes still get a visible text notice
because their wire has no portable document part.
"""

from __future__ import annotations

import base64
import copy
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "MediaPart",
    "extract_tool_result_media",
    "pdf_media_part",
    "pdf_media_result",
    "project_tool_result_content",
    "project_tool_result_message",
    "project_tool_result_messages",
]

MAX_TOOL_PDF_BYTES = 20 * 1024 * 1024

#: Wires whose function/tool output is text-only, so media must follow as a
#: provider user part instead of riding inside the tool result.
_USER_PART_MEDIA_WIRES = frozenset({
    "codex_responses", "responses", "gemini_native", "generate_content",
})

_IMAGE_KEYS = ("image_url", "image")
_VIDEO_KEYS = ("video_url", "video")
_PDF_KEYS = ("pdf_url", "pdf", "document", "file")


@dataclass(frozen=True, slots=True)
class MediaPart:
    """One media reference extracted from a tool result."""

    kind: str  # image | video | pdf
    block: dict[str, Any]
    ref: str = ""
    name: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "block": copy.deepcopy(self.block),
                "ref": self.ref, "name": self.name}


def _url_of(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        return str(
            value.get("url") or value.get("data") or value.get("path") or value.get("file_url")
            or ""
        )
    return ""


def _block_kind(block: Mapping[str, Any]) -> str | None:
    kind = str(block.get("type") or "").lower()
    if kind in {"image_url", "image", "input_image"}:
        return "image"
    if kind in {"video_url", "video", "input_video"}:
        return "video"
    if kind in {"document", "file", "input_file", "pdf"}:
        return "pdf"
    return None


def _normalize_block(kind: str, block: Mapping[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(dict(block))
    normalized["type"] = {
        "image": "image_url", "video": "video_url", "pdf": "file",
    }[kind]
    if kind == "image" and "image_url" not in normalized:
        normalized["image_url"] = {"url": _url_of(normalized.get("image") or block)}
    elif kind == "video" and "video_url" not in normalized:
        normalized["video_url"] = {"url": _url_of(normalized.get("video") or block)}
    elif kind == "pdf" and "file" not in normalized:
        normalized["file"] = {
            "url": _url_of(normalized.get("document") or block),
            "mime_type": str(normalized.get("mime_type") or "application/pdf"),
        }
    return normalized


def extract_tool_result_media(output: Any) -> list[MediaPart]:
    """Extract image/video/PDF parts from a tool's structured result.

    The walk is deliberately shallow and schema-tolerant: it looks at
    ``content`` blocks, ``data._image_data_url`` and ``data.media`` (or explicit
    ``video_url`` / ``pdf_url``). No binary payload is decoded here.
    """
    if not isinstance(output, Mapping):
        return []
    parts: list[MediaPart] = []
    content = output.get("content")
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        for raw in content:
            if not isinstance(raw, Mapping):
                continue
            kind = _block_kind(raw)
            if kind is None:
                continue
            parts.append(MediaPart(
                kind=kind,
                block=_normalize_block(kind, raw),
                ref=str(raw.get("ref") or raw.get("image_ref") or raw.get("artifact_ref") or ""),
                name=str(raw.get("name") or raw.get("path") or ""),
            ))
    data = output.get("data") if isinstance(output.get("data"), Mapping) else {}
    image_url = data.get("_image_data_url")
    if isinstance(image_url, str) and image_url:
        parts.append(MediaPart(
            kind="image",
            block={"type": "image_url", "image_url": {"url": image_url}},
            ref=str(data.get("image_ref") or data.get("artifact_ref") or ""),
            name=str(data.get("path") or ""),
        ))
    if not parts and isinstance(data.get("media"), Sequence) and not isinstance(data.get("media"), str):
        for raw in data["media"]:
            if not isinstance(raw, Mapping):
                continue
            kind = _block_kind(raw)
            if kind is not None:
                parts.append(MediaPart(kind=kind, block=_normalize_block(kind, raw),
                                       ref=str(raw.get("ref") or ""),
                                       name=str(raw.get("name") or "")))
    for kind, keys in (("video", _VIDEO_KEYS), ("pdf", _PDF_KEYS)):
        if any(part.kind == kind for part in parts):
            continue
        for key in keys:
            url = _url_of(data.get(key))
            if not url:
                continue
            if kind == "video":
                block = {"type": "video_url", "video_url": {"url": url}}
            else:
                block = {
                    "type": "file",
                    "file": {"url": url, "mime_type": str(data.get("mime_type") or "application/pdf")},
                }
            parts.append(MediaPart(kind=kind, block=block,
                                   ref=str(data.get("ref") or ""), name=url))
            break
    return parts


def _modalities(capabilities: Any) -> set[str] | None:
    from atlas.models.modalities import declared_input_modalities

    return declared_input_modalities(capabilities if isinstance(capabilities, Mapping) else None)


def _video_text(part: MediaPart) -> str:
    ref = f" ref={part.ref}" if part.ref else ""
    name = f" name={part.name}" if part.name else ""
    return (
        f"[video tool result deferred: provider receives a text description only;"
        f"{ref}{name}; url={_url_of(part.block.get('video_url'))}]"
    )


def _pdf_text(part: MediaPart) -> str:
    ref = f" ref={part.ref}" if part.ref else ""
    return (
        f"[PDF tool result omitted: this route has no native PDF block;"
        f"{ref}; url={_url_of(part.block.get('file'))}]"
    )


_PDF_MEDIA_TYPE = "application/pdf"


def _pdf_source(part: MediaPart) -> dict[str, Any] | None:
    """Anthropic ``document.source`` for one PDF part, or ``None`` if unusable.

    Accepts the two shapes a tool can produce: a ``data:application/pdf`` URL
    (or OpenAI ``file_data`` data URL) becomes a base64 source, and an absolute
    http(s) URL becomes a URL source. Anything else is left to the text notice
    instead of sending a block the wire would reject.
    """
    file = part.block.get("file")
    raw = file if isinstance(file, Mapping) else part.block
    url = _url_of(raw)
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0].strip().lower()
        if ";base64" not in header.lower() or not data:
            return None
        if media_type not in {_PDF_MEDIA_TYPE, "application/x-pdf"}:
            return None
        return {"type": "base64", "media_type": _PDF_MEDIA_TYPE, "data": data}
    if url.startswith(("https://", "http://")):
        return {"type": "url", "url": url}
    return None


def _pdf_wire(api_mode: str, declared: set[str] | None) -> str | None:
    """Native PDF carrier for a route: ``anthropic``, ``responses``, ``gemini``.

    The OpenAI *chat* wire has no portable document part, so it keeps the text
    notice. Responses and Gemini each have a native PDF block and accept the
    same base64 payload; a route that explicitly declares no PDF input stays
    textified.
    """
    if declared is not None and "pdf" not in declared:
        return None
    mode = str(api_mode or "").strip().lower()
    if mode == "anthropic_messages":
        return "anthropic"
    if mode in {"codex_responses", "responses"}:
        return "responses"
    if mode in {"gemini_native", "generate_content"}:
        return "gemini"
    return None


def _pdf_url(part: MediaPart) -> str:
    file = part.block.get("file")
    raw = file if isinstance(file, Mapping) else part.block
    return _url_of(raw)


def _pdf_filename(part: MediaPart) -> str:
    name = str(part.name or "").strip()
    if name and "/" not in name and "\\" not in name:
        return name
    return "document.pdf"


def _pdf_projection(part: MediaPart, wire: str) -> dict[str, Any] | None:
    """One provider-native PDF block, or ``None`` when the payload is unusable.

    Responses takes ``input_file`` (``file_data`` for a data URL, ``file_url``
    for an http(s) URL). Gemini's inlineData only accepts the bytes, so a remote
    URL has no native carrier and falls back to the text notice.
    """
    url = _pdf_url(part)
    if wire == "anthropic":
        source = _pdf_source(part)
        return (
            {"type": "document", "source": source}
            if source is not None else None
        )
    if url.startswith("data:"):
        header, _, data = url.partition(",")
        media_type = header[5:].split(";", 1)[0].strip().lower()
        if ";base64" not in header.lower() or not data:
            return None
        if media_type not in {_PDF_MEDIA_TYPE, "application/x-pdf"}:
            return None
        if wire == "responses":
            return {
                "type": "input_file",
                "filename": _pdf_filename(part),
                "file_data": url,
            }
        return {
            "type": "inline_data",
            "mime_type": _PDF_MEDIA_TYPE,
            "data": data,
        }
    if wire == "responses" and url.startswith(("https://", "http://")):
        return {
            "type": "input_file",
            "filename": _pdf_filename(part),
            "file_url": url,
        }
    return None


def _image_text(part: MediaPart) -> str:
    ref = f" ref={part.ref}" if part.ref else ""
    return (
        f"[image tool result omitted: this model does not accept image input;"
        f"{ref}; name={part.name}]"
    )


def project_tool_result_content(
    text: str,
    media: Iterable[MediaPart],
    *,
    capabilities: Any = None,
    api_mode: str = "",
) -> list[dict[str, Any]]:
    """Build the provider-visible content list for one tool result.

    Video is always textified (no provider wire Atlas targets accepts a video
    part). PDF is native on an Anthropic Messages route, an OpenAI Responses
    route (``input_file``) or a Gemini-native route (``inlineData``) when the
    route declares PDF input; chat-completions style routes get the text notice
    because their wire has no portable document part. Images stay native when
    the route declares image input.
    """
    declared = _modalities(capabilities)
    blocks: list[dict[str, Any]] = [{"type": "text", "text": str(text or "")}]
    for part in media:
        if part.kind == "image":
            supported = declared is None or "image" in declared
            if supported:
                blocks.append(copy.deepcopy(part.block))
            else:
                blocks.append({"type": "text", "text": _image_text(part)})
            if part.ref:
                blocks.append({"type": "text", "text": f"[image_ref] {part.ref}"})
        elif part.kind == "video":
            blocks.append({"type": "text", "text": _video_text(part)})
        elif part.kind == "pdf":
            wire = _pdf_wire(api_mode, declared)
            projected = _pdf_projection(part, wire) if wire is not None else None
            if projected is not None:
                blocks.append(projected)
            else:
                blocks.append({"type": "text", "text": _pdf_text(part)})
    return blocks


def project_tool_result_message(
    message: Mapping[str, Any],
    *,
    capabilities: Any = None,
    api_mode: str = "",
) -> dict[str, Any]:
    """Request-side projection for one ``role == "tool"`` message.

    Text-only messages are returned unchanged. A content list is normalized:
    unsupported/unsafe media blocks become text notices, and a reference text is
    appended for paired image refs so the model can cite what it cannot see.
    """
    if str(message.get("role") or "") != "tool":
        return dict(message)
    content = message.get("content")
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes)):
        return dict(message)
    media: list[MediaPart] = []
    text_parts: list[str] = []
    for raw in content:
        if isinstance(raw, str):
            text_parts.append(raw)
            continue
        if not isinstance(raw, Mapping):
            continue
        kind = _block_kind(raw)
        if kind is None:
            text_parts.append(str(raw.get("text") or ""))
            continue
        media.append(MediaPart(
            kind=kind,
            block=_normalize_block(kind, raw),
            ref=str(raw.get("ref") or raw.get("image_ref") or ""),
            name=str(raw.get("name") or ""),
        ))
    if not media:
        return dict(message)
    projected = project_tool_result_content(
        "\n".join(part for part in text_parts if part),
        media, capabilities=capabilities, api_mode=api_mode,
    )
    return {**dict(message), "content": projected}


def project_tool_result_messages(
    message: Mapping[str, Any],
    *,
    capabilities: Any = None,
    api_mode: str = "",
) -> list[dict[str, Any]]:
    """Request-side projection returning one or two messages.

    Anthropic Messages accepts media inside a ``tool_result`` block, so that
    wire keeps the single projected message. Responses and Gemini tool output is
    a text-only function result; for those wires the native media blocks are
    emitted as a following user message, which is where both APIs accept
    ``input_file`` / ``inlineData`` parts. A message without native media stays
    exactly one message.
    """
    projected = project_tool_result_message(
        message, capabilities=capabilities, api_mode=api_mode,
    )
    if str(api_mode or "").strip().lower() not in _USER_PART_MEDIA_WIRES:
        return [projected]
    content = projected.get("content")
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes)):
        return [projected]
    media_types = {"image_url", "file", "document", "input_file", "inline_data"}
    media = [
        copy.deepcopy(block) for block in content
        if isinstance(block, Mapping) and str(block.get("type") or "") in media_types
    ]
    if not media:
        return [projected]
    text_blocks = [
        copy.deepcopy(block) for block in content
        if isinstance(block, Mapping) and str(block.get("type") or "") not in media_types
    ]
    tool_message = {
        **projected,
        "content": text_blocks or [{"type": "text", "text": ""}],
    }
    return [
        tool_message,
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Tool result media (from the preceding tool call):"},
                *media,
            ],
        },
    ]


def pdf_media_part(
    source: str | Path,
    *,
    name: str = "",
    ref: str = "",
) -> dict[str, Any] | None:
    """Build the canonical tool-result ``file`` part for one PDF.

    Tools can hand over an http(s) URL or a local path. A local file is read
    (bounded by :data:`MAX_TOOL_PDF_BYTES`) and encoded as a base64 data URL so
    the projection layer has one portable shape; nothing is decoded or OCR'd
    here. ``None`` means the source is not usable and the caller should keep its
    text result instead of inventing a document block.
    """
    raw = str(source or "").strip()
    if not raw:
        return None
    if raw.startswith("data:"):
        header = raw[5:].split(",", 1)[0].lower()
        if "application/pdf" not in header or not raw.partition(",")[2]:
            return None
        url = raw
    elif raw.startswith(("https://", "http://")):
        url = raw
    else:
        path = Path(raw).expanduser()
        try:
            if not path.is_file() or path.stat().st_size > MAX_TOOL_PDF_BYTES:
                return None
            payload = path.read_bytes()
        except OSError:
            return None
        if not payload.startswith(b"%PDF"):
            return None
        mime = mimetypes.guess_type(path.name)[0] or _PDF_MEDIA_TYPE
        if mime not in {_PDF_MEDIA_TYPE, "application/x-pdf"}:
            return None
        url = (
            f"data:{_PDF_MEDIA_TYPE};base64,"
            + base64.b64encode(payload).decode("ascii")
        )
        name = name or path.name
    return {
        "type": "file",
        "file": {"url": url, "mime_type": _PDF_MEDIA_TYPE},
        "name": str(name or ""),
        "ref": str(ref or ""),
    }


def pdf_media_result(
    text: str,
    source: str | Path,
    *,
    name: str = "",
    ref: str = "",
    is_error: bool = False,
) -> dict[str, Any]:
    """Tool-side wrapper: a text summary plus one canonical PDF media part.

    This is the seam a document/PDF tool uses instead of hand-building
    ``{"content": [...]}``. The result is ordinary tool-output shape, so
    :func:`extract_tool_result_media` sees the PDF and each provider route
    projects it natively (Anthropic ``document`` / Responses ``input_file`` /
    Gemini ``inlineData``) or textifies it with a visible notice.
    """
    blocks: list[dict[str, Any]] = [{"type": "text", "text": str(text or "")}]
    part = pdf_media_part(source, name=name, ref=ref)
    if part is not None:
        blocks.append(part)
    return {
        "_multimodal": part is not None,
        "content": blocks,
        "text_summary": str(text or ""),
        "is_error": bool(is_error),
    }