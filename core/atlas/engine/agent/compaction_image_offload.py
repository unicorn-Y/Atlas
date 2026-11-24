"""Offload images from old conversation turns before history compaction.

Long sessions accumulate base64 image blocks. A ``data:image/png;base64,``
block of one screenshot can be several hundred KB of text that the model pays
for on every request, even when the image belongs to a turn the user has long
moved past. This pass replaces old, large inline images with a short text block
naming a content-addressed file on disk. The bytes are not lost: the file is
written under ``<data>/engine/offloaded-images/<aa>/<sha256>`` and the
placeholder carries its path, media type, byte size, and digest.

Only messages outside the recent tail are touched, so the image the user just
attached stays visible to the model. Both OpenAI-style ``image_url`` blocks and
Anthropic-style ``image/source/base64`` blocks are recognised; anything else is
left byte-identical.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
from pathlib import Path
from typing import Any

__all__ = [
    "DEFAULT_KEEP_RECENT_MESSAGES",
    "DEFAULT_MIN_BYTES",
    "offload_compaction_images",
    "resolve_offloaded_image",
]

DEFAULT_MIN_BYTES = 64 * 1024
DEFAULT_KEEP_RECENT_MESSAGES = 6

_DATA_URL = re.compile(
    r"^data:(?P<media>image/[A-Za-z0-9.+-]+);base64,(?P<data>[A-Za-z0-9+/=\s]+)$"
)
_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/svg+xml": ".svg",
}


def _store_dir(store_dir: str | Path | None) -> Path:
    if store_dir is not None:
        return Path(store_dir)
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT) / "engine" / "offloaded-images"


def _write_bytes(payload: bytes, media: str, store_dir: Path) -> tuple[Path, str]:
    digest = hashlib.sha256(payload).hexdigest()
    target = store_dir / digest[:2] / (digest + _EXTENSIONS.get(media, ".bin"))
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(payload)
        temporary.replace(target)
    return target, digest


def _placeholder(path: Path, media: str, size: int, digest: str) -> dict[str, Any]:
    summary = f"{media}, {size / 1024:.0f} KiB"
    return {
        "type": "text",
        "text": (
            f"[已卸载的图片：{summary}；本地文件 {path}；sha256 {digest}。"
            "如需查看，可读取该文件（view_image 支持本地路径）。]"
        ),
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


def _offload_content(
    content: list[Any], store_dir: Path, min_bytes: int,
) -> tuple[list[Any], int, int]:
    changed = 0
    saved = 0
    output: list[Any] = []
    for part in content:
        if not isinstance(part, dict):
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
        path, digest = _write_bytes(payload, media, store_dir)
        output.append(_placeholder(path, media, len(payload), digest))
        changed += 1
        saved += max(0, len(str(part.get("image_url") or part.get("source") or "")) - 160)
    return output, changed, saved


def offload_compaction_images(
    messages: list[dict[str, Any]],
    *,
    store_dir: str | Path | None = None,
    min_bytes: int = DEFAULT_MIN_BYTES,
    keep_recent_messages: int = DEFAULT_KEEP_RECENT_MESSAGES,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Return ``(messages, stats)`` with old large inline images replaced.

    ``stats`` keys: ``offloaded_images``, ``estimated_bytes_saved``,
    ``scanned_images``. The input list is not mutated.
    """
    limit = max(0, int(keep_recent_messages))
    cutoff = max(0, len(messages) - limit)
    target_dir = _store_dir(store_dir)
    stats = {"offloaded_images": 0, "estimated_bytes_saved": 0, "scanned_images": 0}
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
        )
        if not has_image:
            output.append(message)
            continue
        stats["scanned_images"] += 1
        replaced, changed, saved = _offload_content(content, target_dir, max(0, int(min_bytes)))
        if not changed:
            output.append(message)
            continue
        cloned = dict(message)
        cloned["content"] = replaced
        output.append(cloned)
        stats["offloaded_images"] += changed
        stats["estimated_bytes_saved"] += saved
    return output, stats


def resolve_offloaded_image(path: str | Path) -> tuple[bytes, str]:
    """Read one offloaded image back; returns ``(bytes, media_type)``."""
    target = Path(str(path)).expanduser().resolve(strict=True)
    payload = target.read_bytes()
    reverse = {value: key for key, value in _EXTENSIONS.items()}
    media = reverse.get(target.suffix.lower(), "application/octet-stream")
    return payload, media
