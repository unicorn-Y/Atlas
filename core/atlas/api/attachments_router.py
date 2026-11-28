"""Read-only HTTP access to durable conversation attachments.

``atlas.engine.session_sync.persist_session_attachments`` writes every stored
image as ``<DATA_ROOT>/engine/attachments/<sha[:2]>/<sha256>``: content
addressed, sharded by the first two hex digits and stored without an extension.
The conversation row itself only keeps an ``atlas-attachment://<sha256>``
reference. A renderer that lost its IndexedDB staging copy (application restart,
another device) can therefore only recover the bytes from the Host, which is
what this route provides.

The surface is deliberately narrow: GET only, no writes, no directory creation,
no listing and no metadata. The caller names exactly one SHA-256 digest; the
handler rejects anything that is not 64 hexadecimal characters, resolves the
file only below the engine attachments directory (itself below ``DATA_ROOT``),
refuses symlinks and non-regular files, and caps each response at 32 MiB.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter()

#: Largest attachment this endpoint will serve. Staged images are capped far
#: lower on the request path; this is the durable-store ceiling.
MAX_ATTACHMENT_BYTES = 32 * 1024 * 1024

CACHE_CONTROL = "private, max-age=86400"

_HEX_DIGEST = re.compile(r"[0-9a-fA-F]{64}")

_RESPONSE_HEADERS = {
    "Cache-Control": CACHE_CONTROL,
    "X-Content-Type-Options": "nosniff",
    "Content-Disposition": "inline",
}

_EXTENSION_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".pdf": "application/pdf",
}

_ISO_BMFF_IMAGE_BRANDS = frozenset({b"avif", b"avis"})
_ISO_BMFF_HEIF_BRANDS = frozenset({b"heic", b"heix", b"mif1", b"msf1"})
_ISO_BMFF_VIDEO_BRANDS = frozenset(
    {
        b"isom",
        b"iso2",
        b"iso5",
        b"iso6",
        b"mp41",
        b"mp42",
        b"avc1",
        b"dash",
        b"M4V ",
        b"m4v ",
    }
)


def _attachments_root() -> Path:
    """The engine attachment store, resolved under the live ``DATA_ROOT``.

    Imported per request (rather than bound at module import) so a test or a
    launcher that changes ``atlas.config.DATA_ROOT`` is observed without
    reloading this module.
    """
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT).expanduser().resolve() / "engine" / "attachments"


def _normalized(value: Path) -> str:
    return os.path.normcase(os.path.abspath(str(value)))


def _within(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_normalized(root), _normalized(candidate)]) == _normalized(root)
    except ValueError:
        # Different Windows drives (or otherwise incomparable paths).
        return False


def _same_file_path(left: Path, right: Path) -> bool:
    return _normalized(left) == _normalized(right)


def _content_type(header: bytes, name: str) -> str:
    """Classify stored bytes from magic first, then a whitelisted extension.

    Only image/video/PDF are ever claimed; everything else stays
    ``application/octet-stream``. SVG is intentionally not sniffed or guessed:
    it is scriptable markup, not an image format for an inline response.
    """
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith(b"BM"):
        return "image/bmp"
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if len(header) >= 12 and header[4:8] == b"ftyp":
        brand = header[8:12]
        if brand in _ISO_BMFF_IMAGE_BRANDS:
            return "image/avif"
        if brand in _ISO_BMFF_HEIF_BRANDS:
            return "image/heic"
        if brand == b"qt  ":
            return "video/quicktime"
        if brand in _ISO_BMFF_VIDEO_BRANDS:
            return "video/mp4"
        return "application/octet-stream"
    if header.startswith(b"\x1aE\xdf\xa3"):
        # EBML container: WebM and Matroska are both video containers.
        return "video/webm"
    return _EXTENSION_CONTENT_TYPES.get(Path(name).suffix.casefold(), "application/octet-stream")


def _probe_attachment(digest: str) -> tuple[Path, str, int]:
    """Validate one sharded content-addressed file and probe its type/size.

    Runs on a worker thread (filesystem probes are synchronous). Every failure
    to find a regular, non-symlinked file below the root is a 404 so the route
    never distinguishes "missing" from "forbidden"; only an oversized file gets
    413.
    """
    root = _attachments_root()
    try:
        if not root.is_dir():
            raise FileNotFoundError(root)
        root = root.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="找不到该附件") from exc

    target = root / digest[:2] / digest
    try:
        info = target.lstat()
    except OSError as exc:
        raise HTTPException(status_code=404, detail="找不到该附件") from exc

    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise HTTPException(status_code=404, detail="找不到该附件")
    if info.st_size > MAX_ATTACHMENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"附件超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MiB 限制",
        )

    try:
        resolved = target.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="找不到该附件") from exc
    # Resolving through a symlinked shard/parent or a reparse point would move
    # the real path; reject it instead of following it. The containment check
    # then keeps the response inside the attachment store (and DATA_ROOT).
    if not _same_file_path(resolved, target) or not _within(resolved, root):
        raise HTTPException(status_code=404, detail="找不到该附件")

    try:
        with resolved.open("rb") as stream:
            header = stream.read(64)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="找不到该附件") from exc

    return resolved, _content_type(header, resolved.name), info.st_size


@router.get("/api/attachments/{sha256}")
async def get_attachment(sha256: str) -> FileResponse:
    """Serve one durable attachment by its SHA-256; read-only and stateless."""
    if _HEX_DIGEST.fullmatch(sha256) is None:
        raise HTTPException(status_code=404, detail="附件地址无效")
    target, media_type, _size = await asyncio.to_thread(_probe_attachment, sha256.lower())
    return FileResponse(target, media_type=media_type, headers=_RESPONSE_HEADERS)
