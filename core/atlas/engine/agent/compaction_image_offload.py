"""Offload images from old conversation turns before history compaction.

Long sessions accumulate base64 image blocks. A ``data:image/png;base64,``
block of one screenshot can be several hundred KB of text that the model pays
for on every request, even when the image belongs to a turn the user has long
moved past. This pass replaces old, large inline images with a text block naming
a content-addressed file on disk and carrying a durable *attachment reference*
(``attachment_id``, path, media type, byte length, digest). The bytes are not
lost: the file is written under
``<data>/engine/offloaded-images/<aa>/<sha256><ext>`` and a JSON sidecar
``<sha256>.json`` records the same metadata, so a later process can resolve the
image from the placeholder alone.

PACK-22 fixes the "next loop silently erases the newest screenshot" failure:

* the tail is protected by **user turn**, not only by message count. A turn with
  many tool results used to push the user's own screenshot past a fixed
  ``keep_recent_messages`` window while the turn was still active, so the next
  request no longer saw the image. Everything from the last
  ``keep_recent_turns`` user message onward is now kept verbatim, and the
  message-count window is combined with it (the earlier start wins).
* an already-offloaded placeholder is left untouched (idempotent), and the
  content-addressed target is written once even when several passes see it.

Both OpenAI-style ``image_url`` blocks and Anthropic-style
``image/source/base64`` blocks are recognised; anything else is left
byte-identical.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_KEEP_RECENT_MESSAGES",
    "DEFAULT_KEEP_RECENT_TURNS",
    "DEFAULT_MIN_BYTES",
    "ImageAttachmentRef",
    "attachment_from_placeholder",
    "offload_compaction_images",
    "resolve_image_attachment",
    "resolve_offloaded_image",
]

DEFAULT_MIN_BYTES = 64 * 1024
DEFAULT_KEEP_RECENT_MESSAGES = 6
#: The current user turn always stays verbatim (its screenshots are the subject
#: of the request). Older turns offload once they fall out of this window.
DEFAULT_KEEP_RECENT_TURNS = 1

_DATA_URL = re.compile(
    r"^data:(?P<media>image/[A-Za-z0-9.+-]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)$"
)
_PLACEHOLDER_PATH = re.compile(r"本地文件 (?P<path>.+?)；sha256 (?P<digest>[0-9a-f]{64})")
_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
}
_REVERSE_EXTENSIONS = {value: key for key, value in _EXTENSIONS.items()}


@dataclass(frozen=True, slots=True)
class ImageAttachmentRef:
    """Durable reference to one offloaded image attachment."""

    attachment_id: str
    path: str
    media_type: str
    bytes: int
    sha256: str
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attachment_id": self.attachment_id,
            "path": self.path,
            "media_type": self.media_type,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "width": self.width,
            "height": self.height,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "ImageAttachmentRef | None":
        path = payload.get("path")
        digest = payload.get("sha256")
        if not isinstance(path, str) or not path or not isinstance(digest, str):
            return None
        return cls(
            attachment_id=str(payload.get("attachment_id") or "img_" + digest[:32]),
            path=path,
            media_type=str(payload.get("media_type") or "application/octet-stream"),
            bytes=int(payload.get("bytes") or 0),
            sha256=digest,
            width=payload.get("width") if isinstance(payload.get("width"), int) else None,
            height=payload.get("height") if isinstance(payload.get("height"), int) else None,
        )


def _store_dir(store_dir: str | Path | None) -> Path:
    if store_dir is not None:
        return Path(store_dir)
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "engine" / "offloaded-images"


def _probe_dimensions(payload: bytes, media: str) -> tuple[int | None, int | None]:
    """Best-effort intrinsic size for the formats a screenshot usually takes."""
    try:
        if media == "image/png" and payload[:8] == b"\x89PNG\r\n\x1a\n" and len(payload) >= 24:
            width, height = struct.unpack(">II", payload[16:24])
            return int(width), int(height)
        if media == "image/gif" and payload[:6] in (b"GIF87a", b"GIF89a") and len(payload) >= 10:
            width, height = struct.unpack("<HH", payload[6:10])
            return int(width), int(height)
        if media in ("image/jpeg", "image/jpg") and payload[:2] == b"\xff\xd8":
            index = 2
            limit = min(len(payload), 64 * 1024)
            while index + 9 < limit:
                if payload[index] != 0xFF:
                    index += 1
                    continue
                marker = payload[index + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3):
                    height, width = struct.unpack(">HH", payload[index + 5:index + 9])
                    return int(width), int(height)
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    index += 2
                    continue
                length = struct.unpack(">H", payload[index + 2:index + 4])[0]
                index += 2 + max(2, length)
    except (struct.error, IndexError, ValueError):
        return None, None
    return None, None


def _metadata_path(content_path: Path) -> Path:
    return content_path.with_name(content_path.stem + ".json")


def _write_image(payload: bytes, media: str, store_dir: Path) -> ImageAttachmentRef:
    """Write the image and its metadata sidecar once; content-addressed."""
    digest = hashlib.sha256(payload).hexdigest()
    extension = _EXTENSIONS.get(media, ".bin")
    target = store_dir / digest[:2] / (digest + extension)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise OSError(f"refusing to reuse a symlinked attachment path: {target}")
    if not target.exists():
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(payload)
        temporary.replace(target)
    width, height = _probe_dimensions(payload, media)
    reference = ImageAttachmentRef(
        attachment_id="img_" + digest[:32], path=str(target.resolve()),
        media_type=media, bytes=len(payload), sha256=digest, width=width, height=height,
    )
    sidecar = _metadata_path(target)
    if not sidecar.exists():
        sidecar.write_text(json.dumps(reference.to_dict(), ensure_ascii=False, sort_keys=True),
                           encoding="utf-8")
    return reference


def _placeholder(reference: ImageAttachmentRef) -> dict[str, Any]:
    summary = f"{reference.media_type}, {reference.bytes / 1024:.0f} KiB"
    return {
        "type": "text",
        "text": (
            f"[已卸载的图片：{summary}；本地文件 {reference.path}；sha256 {reference.sha256}。"
            "如需查看，可读取该文件（view_image 支持本地路径）。]"
        ),
        "attachment": reference.to_dict(),
        "offloaded_image": True,
    }


def _decode_part(part: dict[str, Any]) -> tuple[bytes, str] | None:
    """Return ``(bytes, media_type)`` for one recognised image block."""
    kind = str(part.get("type") or "")
    if kind == "image_url":
        inner = part.get("image_url")
        url = inner.get("url") if isinstance(inner, dict) else inner
        match = _DATA_URL.match(str(url or "").strip())
        if not match:
            return None
        try:
            payload = base64.b64decode(match.group("data"), validate=False)
        except (binascii.Error, ValueError):
            return None
        return payload, match.group("media")
    if kind == "image":
        source = part.get("source")
        if not isinstance(source, dict) or source.get("type") != "base64":
            return None
        media = str(source.get("media_type") or "image/png")
        try:
            payload = base64.b64decode(str(source.get("data") or ""), validate=False)
        except (binascii.Error, ValueError):
            return None
        return payload, media
    return None


def _is_placeholder(part: dict[str, Any]) -> bool:
    if part.get("offloaded_image") is True:
        return True
    if isinstance(part.get("attachment"), dict):
        return True
    text = part.get("text")
    return isinstance(text, str) and "已卸载的图片" in text


def _offload_content(
    content: list[Any], store_dir: Path, min_bytes: int,
) -> tuple[list[Any], int, int, int]:
    changed = 0
    saved = 0
    reused = 0
    output: list[Any] = []
    for part in content:
        if not isinstance(part, dict):
            output.append(part)
            continue
        if _is_placeholder(part):
            reused += 1
            output.append(part)
            continue
        decoded = _decode_part(part)
        if decoded is None:
            output.append(part)
            continue
        payload, media = decoded
        if len(payload) < min_bytes:
            output.append(part)
            continue
        reference = _write_image(payload, media, store_dir)
        output.append(_placeholder(reference))
        changed += 1
        saved += max(0, len(str(part.get("image_url") or part.get("source") or "")) - 160)
    return output, changed, saved, reused


def _protected_tail_start(
    messages: list[Any], keep_recent_messages: int, keep_recent_turns: int,
) -> int:
    """First index that must stay verbatim.

    The message-count window and the user-turn window are combined by taking the
    earlier start, so a turn with many tool results can never push its own user
    screenshot out of protection. ``keep_recent_messages <= 0`` alone would
    disable the message window, but the current user turn is still protected.
    """
    count = len(messages)
    message_start = count if keep_recent_messages <= 0 else max(0, count - keep_recent_messages)
    turns = max(0, int(keep_recent_turns))
    if turns == 0:
        return message_start
    user_indices = [index for index, message in enumerate(messages)
                    if isinstance(message, dict) and message.get("role") == "user"]
    if len(user_indices) < turns:
        return 0
    return min(message_start, user_indices[-turns])


def offload_compaction_images(
    messages: list[dict[str, Any]],
    *,
    store_dir: str | Path | None = None,
    min_bytes: int = DEFAULT_MIN_BYTES,
    keep_recent_messages: int = DEFAULT_KEEP_RECENT_MESSAGES,
    keep_recent_turns: int = DEFAULT_KEEP_RECENT_TURNS,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return ``(messages, stats)`` with old large inline images replaced.

    ``stats`` keys: ``offloaded_images``, ``estimated_bytes_saved``,
    ``scanned_images``, ``reused_attachments``. The input list is not mutated.
    """
    limit = max(0, int(keep_recent_messages))
    cutoff = _protected_tail_start(list(messages), limit, max(0, int(keep_recent_turns)))
    target_dir = _store_dir(store_dir)
    stats = {"offloaded_images": 0, "estimated_bytes_saved": 0,
             "scanned_images": 0, "reused_attachments": 0}
    output: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        if index >= cutoff or not isinstance(message, dict):
            output.append(message)
            continue
        content = message.get("content")
        if not isinstance(content, list) or not content:
            output.append(message)
            continue
        has_image = any(
            isinstance(part, dict) and str(part.get("type") or "") in {"image_url", "image"}
            for part in content
        ) or any(isinstance(part, dict) and _is_placeholder(part) for part in content)
        if not has_image:
            output.append(message)
            continue
        stats["scanned_images"] += 1
        replaced, changed, saved, reused = _offload_content(
            content, target_dir, max(0, int(min_bytes)),
        )
        stats["reused_attachments"] += reused
        if not changed:
            output.append(message)
            continue
        cloned = dict(message)
        cloned["content"] = replaced
        output.append(cloned)
        stats["offloaded_images"] += changed
        stats["estimated_bytes_saved"] += saved
    return output, stats


def attachment_from_placeholder(value: str | dict[str, Any]) -> ImageAttachmentRef | None:
    """Recover the attachment reference from a placeholder block or its text."""
    if isinstance(value, dict):
        for key in ("attachment", "offloaded_image_ref", "ref"):
            candidate = value.get(key)
            if isinstance(candidate, dict):
                reference = ImageAttachmentRef.from_dict(candidate)
                if reference is not None:
                    return reference
        if isinstance(value.get("text"), str):
            return attachment_from_placeholder(value["text"])
    if isinstance(value, str):
        match = _PLACEHOLDER_PATH.search(value)
        if match:
            path = Path(match.group("path"))
            digest = match.group("digest")
            sidecar = _metadata_path(path)
            media = _REVERSE_EXTENSIONS.get(path.suffix.lower(), "application/octet-stream")
            width = height = None
            try:
                if sidecar.exists():
                    payload = json.loads(sidecar.read_text(encoding="utf-8"))
                    media = str(payload.get("media_type") or media)
                    width = payload.get("width") if isinstance(payload.get("width"), int) else None
                    height = payload.get("height") if isinstance(payload.get("height"), int) else None
            except (OSError, ValueError, TypeError):
                pass
            return ImageAttachmentRef(
                attachment_id="img_" + digest[:32], path=str(path), media_type=media,
                bytes=0, sha256=digest, width=width, height=height,
            )
    return None


def resolve_image_attachment(
    reference: str | dict[str, Any] | ImageAttachmentRef,
) -> tuple[bytes, str]:
    """Read an offloaded image back from its durable reference; ``(bytes, media_type)``.

    Works after a process/instance rebuild: the sidecar (written at offload
    time) supplies the media type and the digest is verified against the bytes.
    """
    if isinstance(reference, ImageAttachmentRef):
        resolved = reference
    elif isinstance(reference, dict):
        resolved = ImageAttachmentRef.from_dict(reference) or attachment_from_placeholder(reference)
    else:
        resolved = attachment_from_placeholder(reference)
        if resolved is None and Path(str(reference)).exists():
            resolved = ImageAttachmentRef(
                attachment_id="", path=str(reference), media_type="", bytes=0, sha256="",
            )
    if resolved is None:
        raise ValueError("no image attachment reference in value")
    target = Path(resolved.path)
    if target.is_symlink():
        raise ValueError(f"refusing to read a symlinked attachment: {target}")
    payload = target.read_bytes()
    media = resolved.media_type
    sidecar = _metadata_path(target)
    if sidecar.exists():
        try:
            metadata = json.loads(sidecar.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            metadata = {}
        if isinstance(metadata, dict):
            media = str(metadata.get("media_type") or media)
            digest = str(metadata.get("sha256") or "")
            if digest and hashlib.sha256(payload).hexdigest() != digest:
                raise ValueError(f"attachment digest mismatch for {target}")
    if not media:
        media = _REVERSE_EXTENSIONS.get(target.suffix.lower(), "application/octet-stream")
    return payload, media


def resolve_offloaded_image(path: str | Path | dict[str, Any]) -> tuple[bytes, str]:
    """Read one offloaded image back; returns ``(bytes, media_type)``.

    Accepts the legacy native path, a placeholder block, or an attachment
    reference mapping.
    """
    return resolve_image_attachment(path)
