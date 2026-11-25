"""Persistent spill storage and retention for oversized tool output.

Oversized tool results are written once to a content-addressed file and the
model gets a small preview plus a durable reference instead of the text
(``ContextManager.clip_tool_result`` /
``atlas.compaction.spill_policy``). Command output does the same through
``_BoundedOutputCollector``.

PACK-22 turns that write path into a *handle*: every artifact carries its exact
byte length, line count, content hash, and bounded head/tail previews in a
sidecar ``<sha256>.handle.json``. Consumers page the artifact back by line
range or byte range without loading it whole, and the handle survives a
process/instance rebuild because it is plain JSON next to the bytes. The
content-addressed name means the same output is written once even when several
passes (clip, mask, microcompact) see it; an existing file is verified by
symlink check + byte length instead of re-reading the whole payload.

Two retention rules remain load-bearing:

* **Age comes first.** A file may still be the ``output_ref`` of a message in a
  live session, and rewriting history to drop the reference is not this module's
  job. So nothing younger than ``min_age_hours`` is ever touched, and expiry is
  by age before size.
* **Never raise.** This runs during maintenance on a machine that is otherwise
  busy; a locked file is skipped and reported, not fatal. Same contract as
  ``log_rotation``.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import structlog

log = structlog.get_logger(__name__)

#: Sidecar suffix holding the durable handle next to ``<sha256>.txt``.
HANDLE_SUFFIX = ".handle.json"
#: Default bounded preview persisted with a handle (UTF-8 bytes per side).
DEFAULT_PREVIEW_BYTES = 8192
#: Page sizes are clamped to this so a single read never materialises a run away
#: command's entire output in the caller's memory.
MAX_PAGE_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class SpillHandle:
    """Durable, process-independent description of one spilled artifact.

    ``handle_id`` is the content digest; the locator is an absolute local file
    URI (model-facing) while ``path`` is the native path tools accept. Preview
    text is persisted at save time, so a later pass can build a smaller preview
    without re-reading or re-hashing the artifact.
    """

    handle_id: str
    path: str
    directory: str
    locator: str
    bytes: int
    lines: int
    sha256: str
    head_preview: str
    tail_preview: str
    preview_bytes: int
    media_type: str = "text/plain"
    session_id: str = ""
    tool_name: str = ""
    call_id: str = ""
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle_id": self.handle_id,
            "path": self.path,
            "directory": self.directory,
            "locator": self.locator,
            "bytes": self.bytes,
            "lines": self.lines,
            "sha256": self.sha256,
            "head_preview": self.head_preview,
            "tail_preview": self.tail_preview,
            "preview_bytes": self.preview_bytes,
            "media_type": self.media_type,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "call_id": self.call_id,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "SpillHandle":
        """Rebuild a handle from its persisted JSON, rejecting an incomplete record."""
        required = ("handle_id", "path", "directory", "locator", "bytes", "lines",
                    "sha256", "head_preview", "tail_preview", "preview_bytes")
        missing = [name for name in required if name not in payload]
        if missing:
            raise ValueError(f"spill handle is missing fields: {', '.join(missing)}")
        for name in ("bytes", "lines", "preview_bytes"):
            if type(payload[name]) is not int or payload[name] < 0:
                raise ValueError(f"spill handle field {name!r} must be a non-negative integer")
        return cls(
            handle_id=str(payload["handle_id"]),
            path=str(payload["path"]),
            directory=str(payload["directory"]),
            locator=str(payload["locator"]),
            bytes=int(payload["bytes"]),
            lines=int(payload["lines"]),
            sha256=str(payload["sha256"]),
            head_preview=str(payload["head_preview"]),
            tail_preview=str(payload["tail_preview"]),
            preview_bytes=int(payload["preview_bytes"]),
            media_type=str(payload.get("media_type") or "text/plain"),
            session_id=str(payload.get("session_id") or ""),
            tool_name=str(payload.get("tool_name") or ""),
            call_id=str(payload.get("call_id") or ""),
            label=str(payload.get("label") or ""),
        )


@dataclass(frozen=True, slots=True)
class SpillPage:
    """One bounded read-back of a spilled artifact."""

    text: str
    start_line: int
    end_line: int
    byte_start: int
    byte_end: int
    total_lines: int
    total_bytes: int
    page_sha256: str
    eof: bool


def _trim_partial_prefix(payload: bytes) -> bytes:
    """Drop a trailing incomplete UTF-8 sequence from a prefix cut."""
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
    """Drop leading continuation bytes so a suffix cut starts on a lead byte."""
    index = 0
    while index < len(payload) and (payload[index] & 0xC0) == 0x80:
        index += 1
    return payload[index:]


def _decode_prefix(payload: bytes) -> str:
    return _trim_partial_prefix(payload).decode("utf-8", errors="replace")


def _decode_suffix(payload: bytes) -> str:
    return _trim_partial_suffix(payload).decode("utf-8", errors="replace")


def count_lines(payload: bytes) -> int:
    """Line count with ``readlines`` semantics: a trailing newline adds no empty line."""
    if not payload:
        return 0
    newlines = payload.count(b"\n")
    return newlines + (0 if payload.endswith(b"\n") else 1)


def _handle_path(content_path: Path) -> Path:
    return content_path.with_name(content_path.stem + HANDLE_SUFFIX)


def _write_bytes_exclusive(path: Path, payload: bytes) -> None:
    """Create *path* with exact bytes, refusing an existing path or symlink.

    A text-mode write would translate ``\\n`` to ``\\r\\n`` on Windows and make the
    byte length disagree with the content hash; the store is byte-exact so a
    size check can stand in for re-reading a large artifact.
    """
    import os

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise


def _write_handle(handle: SpillHandle) -> Path:
    target = _handle_path(Path(handle.path))
    if target.exists():
        return target
    payload = json.dumps(handle.to_dict(), ensure_ascii=False, sort_keys=True).encode("utf-8")
    try:
        _write_bytes_exclusive(target, payload)
    except FileExistsError:
        pass
    return target


def _existing_content_is_trustworthy(path: Path, payload: bytes) -> bool:
    """Verify a content-addressed file cheaply; never trust a symlink.

    Size equality is sufficient for a content-addressed name (a same-size digest
    collision is not a threat model here, and the path is our own store). The
    legacy full byte comparison only runs when the size differs, so repeated
    passes no longer re-read a 190 MB artifact just to re-derive a digest.
    """
    if path.is_symlink():
        return False
    try:
        if path.stat().st_size == len(payload):
            return True
        return path.read_bytes() == payload
    except OSError:
        return False


def save_payload(
    payload: bytes,
    *,
    directory: Path,
    media_type: str = "text/plain",
    preview_bytes: int = DEFAULT_PREVIEW_BYTES,
    session_id: str = "",
    tool_name: str = "",
    call_id: str = "",
    label: str = "",
) -> dict[str, Any] | None:
    """Persist UTF-8 *payload* once and return its durable handle.

    ``None`` means no durable destination exists (a real storage failure); the
    caller must keep the inline content. The returned mapping is a superset of
    the legacy ``save_text`` contract (``locator``/``bytes``/``hint``), so
    existing callers keep working, plus the fields of :class:`SpillHandle` and
    ``handle_path``.
    """
    from atlas.engine.tools.spill_safety import ensure_spill_dir

    preview = max(0, int(preview_bytes))
    payload = bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    path = Path(directory) / (digest + ".txt")
    try:
        ensure_spill_dir(path.parent)
        if not path.exists():
            try:
                _write_bytes_exclusive(path, payload)
            except FileExistsError:
                pass
        if not _existing_content_is_trustworthy(path, payload):
            return None
        resolved = path.resolve()
        handle = SpillHandle(
            handle_id=digest,
            path=str(resolved),
            directory=str(Path(directory).resolve()),
            locator=resolved.as_uri(),
            bytes=len(payload),
            lines=count_lines(payload),
            sha256=digest,
            head_preview=_decode_prefix(payload[:preview]),
            tail_preview=_decode_suffix(payload[-preview:]) if preview else "",
            preview_bytes=preview,
            media_type=media_type or "text/plain",
            session_id=str(session_id or ""),
            tool_name=str(tool_name or ""),
            call_id=str(call_id or ""),
            label=str(label or ""),
        )
        handle_path = _write_handle(handle)
        saved = handle.to_dict()
        saved.update({"locator": handle.locator, "bytes": handle.bytes,
                      "hint": handle.path, "handle_path": str(handle_path)})
        return saved
    except (OSError, UnicodeError, ValueError):
        return None


def save_text(
    text: str,
    *,
    directory: Path,
    media_type: str = "text/plain",
    preview_bytes: int = DEFAULT_PREVIEW_BYTES,
    session_id: str = "",
    tool_name: str = "",
    call_id: str = "",
    label: str = "",
) -> dict[str, Any] | None:
    """Persist UTF-8 text before replacement; None requires the caller to retain it.

    A locator is an absolute local file URI. The hint remains a native path for
    tools that accept filesystem paths. Failed writes never return a locator.
    """
    try:
        payload = text.encode("utf-8")
    except UnicodeError:
        return None
    return save_payload(
        payload, directory=directory, media_type=media_type, preview_bytes=preview_bytes,
        session_id=session_id, tool_name=tool_name, call_id=call_id, label=label,
    )


def handle_for_path(path: str | Path, *, preview_bytes: int = DEFAULT_PREVIEW_BYTES) -> SpillHandle | None:
    """Rebuild a handle from an artifact written before handles existed.

    The sidecar is preferred (cheap); otherwise the content file is hashed once
    and a handle is derived. ``None`` when the path is gone or unreadable.
    """
    content = Path(path)
    sidecar = _handle_path(content)
    if sidecar.exists():
        try:
            return SpillHandle.from_dict(json.loads(sidecar.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            pass
    try:
        if content.is_symlink():
            return None
        payload = content.read_bytes()
    except OSError:
        return None
    digest = hashlib.sha256(payload).hexdigest()
    resolved = content.resolve()
    return SpillHandle(
        handle_id=digest,
        path=str(resolved),
        directory=str(resolved.parent),
        locator=resolved.as_uri(),
        bytes=len(payload),
        lines=count_lines(payload),
        sha256=digest,
        head_preview=_decode_prefix(payload[:preview_bytes]),
        tail_preview=_decode_suffix(payload[-preview_bytes:]) if preview_bytes else "",
        preview_bytes=preview_bytes,
    )


def load_handle(source: "SpillHandle | dict[str, Any] | str | Path") -> SpillHandle:
    """Load a persisted handle by dictionary, sidecar/content path, or handle id.

    A bare ``handle_id`` is resolved relative to *directory* when supplied.
    Raises ``ValueError``/``FileNotFoundError`` when the handle is unreadable so
    a caller can fall back without guessing.
    """
    if isinstance(source, SpillHandle):
        return source
    if isinstance(source, dict):
        return SpillHandle.from_dict(source)
    path = Path(source)
    if path.suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("spill handle JSON must be an object")
        return SpillHandle.from_dict(payload)
    sidecar = _handle_path(path)
    if sidecar.exists():
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("spill handle JSON must be an object")
        return SpillHandle.from_dict(payload)
    rebuilt = handle_for_path(path)
    if rebuilt is None:
        raise FileNotFoundError(f"no spill artifact or handle at {path}")
    return rebuilt


def load_handle_by_id(handle_id: str, *, directory: Path) -> SpillHandle:
    """Load a persisted handle from its content digest (survives process rebuild)."""
    return load_handle(Path(directory) / (str(handle_id) + HANDLE_SUFFIX))


def _clamped_page_size(value: int | None) -> int:
    if value is None:
        return MAX_PAGE_BYTES
    return max(0, min(int(value), MAX_PAGE_BYTES))


def _read_line_range(path: Path, start_line: int, end_line: int) -> tuple[bytes, int, int]:
    """Read lines ``[start_line, end_line)`` without loading the artifact whole."""
    collected: list[bytes] = []
    first = start_line
    last = start_line
    with open(path, "rb") as stream:
        index = 0
        for raw in stream:
            if index >= end_line:
                break
            if index >= start_line:
                collected.append(raw)
                last = index + 1
            index += 1
    return b"".join(collected), first, last


def read_page(
    handle: "SpillHandle | dict[str, Any] | str | Path",
    *,
    line_start: int | None = None,
    line_end: int | None = None,
    byte_start: int | None = None,
    byte_end: int | None = None,
    max_bytes: int | None = None,
) -> SpillPage:
    """Page a spilled artifact back by line range or byte range.

    Line ranges are 0-based and half-open (``line_end`` exclusive); byte ranges
    are absolute file offsets, also half-open. Supplying both modes is an error:
    a line page and a byte page have different character-boundary guarantees.
    ``max_bytes`` clamps the returned payload (default 1 MiB).
    """
    if line_start is not None or line_end is not None:
        if byte_start is not None or byte_end is not None:
            raise ValueError("page by either line range or byte range, not both")
        resolved = load_handle(handle)
        start = max(0, int(line_start or 0))
        end = resolved.lines if line_end is None else max(start, int(line_end))
        end = min(end, resolved.lines)
        path = Path(resolved.path)
        _assert_handle_path(resolved, path)
        try:
            raw, first, last = _read_line_range(path, start, end)
        except OSError as exc:
            raise FileNotFoundError(f"spilled artifact is unreadable: {path}") from exc
        if len(raw) > _clamped_page_size(max_bytes):
            raw = raw[: _clamped_page_size(max_bytes)]
        text = raw.decode("utf-8", errors="replace")
        byte_start_value = _line_offset(path, first)
        return SpillPage(
            text=text, start_line=first, end_line=last,
            byte_start=byte_start_value, byte_end=byte_start_value + len(raw),
            total_lines=resolved.lines, total_bytes=resolved.bytes,
            page_sha256=hashlib.sha256(raw).hexdigest(),
            eof=last >= resolved.lines,
        )
    resolved = load_handle(handle)
    start = max(0, int(byte_start or 0))
    end = resolved.bytes if byte_end is None else max(start, int(byte_end))
    end = min(end, resolved.bytes)
    path = Path(resolved.path)
    _assert_handle_path(resolved, path)
    try:
        with open(path, "rb") as stream:
            stream.seek(start)
            raw = stream.read(min(end - start, _clamped_page_size(max_bytes)))
    except OSError as exc:
        raise FileNotFoundError(f"spilled artifact is unreadable: {path}") from exc
    text = raw.decode("utf-8", errors="replace")
    return SpillPage(
        text=text, start_line=_line_index_at(path, start), end_line=_line_index_at(path, start + len(raw)),
        byte_start=start, byte_end=start + len(raw),
        total_lines=resolved.lines, total_bytes=resolved.bytes,
        page_sha256=hashlib.sha256(raw).hexdigest(),
        eof=start + len(raw) >= resolved.bytes,
    )


def read_lines(handle: "SpillHandle | dict[str, Any] | str | Path", start_line: int = 0,
               count: int | None = None) -> SpillPage:
    """Convenience line page: ``count`` lines starting at ``start_line``."""
    resolved = load_handle(handle)
    if count is None:
        end = None
    else:
        end = max(0, int(start_line)) + max(0, int(count))
    return read_page(resolved, line_start=max(0, int(start_line)), line_end=end)


def read_bytes(handle: "SpillHandle | dict[str, Any] | str | Path", byte_start: int = 0,
               length: int | None = None) -> SpillPage:
    """Convenience byte page: *length* bytes starting at *byte_start*."""
    return read_page(handle, byte_start=max(0, int(byte_start)), byte_end=None
                     if length is None else max(0, int(byte_start)) + max(0, int(length)))


def _assert_handle_path(handle: SpillHandle, path: Path) -> None:
    """Refuse a handle pointing outside its recorded store (tampered sidecar)."""
    try:
        real = path.resolve(strict=True)
    except OSError as exc:
        raise FileNotFoundError(f"spilled artifact is missing: {path}") from exc
    if real.parent != Path(handle.directory).resolve():
        raise ValueError("spill handle path escapes its recorded directory")
    if path.is_symlink():
        raise ValueError("refusing to read a symlinked spill artifact")


def _line_offset(path: Path, line: int) -> int:
    """Byte offset of *line* (0-based), scanning only up to it."""
    if line <= 0:
        return 0
    offset = 0
    with open(path, "rb") as stream:
        for index, raw in enumerate(stream):
            offset += len(raw)
            if index + 1 >= line:
                break
    return offset


def _line_index_at(path: Path, offset: int) -> int:
    """0-based line index containing byte *offset* (bounded scan)."""
    if offset <= 0:
        return 0
    seen = 0
    line = 0
    with open(path, "rb") as stream:
        while seen < offset:
            raw = stream.readline()
            if not raw:
                break
            seen += len(raw)
            line += 1
    return max(0, line - 1) if seen >= offset else line


#: Subdirectory names the kernel writes spilled text into.
SPILL_DIR_NAMES = ("tool-output", "compact-output")

DEFAULT_KEEP_DAYS = 14
DEFAULT_KEEP_TOTAL = 512 * 1024 * 1024
#: A file this young may still be referenced by an in-flight run.
DEFAULT_MIN_AGE_HOURS = 24


def _logs_root() -> Path:
    from atlas.logs import LOG_DIR

    return Path(LOG_DIR)


def spill_dirs(root: Path | None = None) -> list[Path]:
    """Every existing spill directory under ``<logs>/runs/*/``."""
    base = Path(root) if root is not None else _logs_root()
    runs = base / "runs"
    if not runs.is_dir():
        return []
    found: list[Path] = []
    for name in SPILL_DIR_NAMES:
        found.extend(sorted(path for path in runs.glob(f"*/{name}") if path.is_dir()))
    return found


def _entry(path: Path) -> tuple[float, int, Path] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime, st.st_size, path)


def inventory(root: Path | None = None) -> dict[str, Any]:
    """What is on disk right now, per directory and in total."""
    directories = spill_dirs(root)
    rows: list[dict[str, Any]] = []
    total_files = 0
    total_bytes = 0
    largest: tuple[int, str] | None = None
    for directory in directories:
        files = 0
        size = 0
        for item in directory.iterdir():
            entry = _entry(item) if item.is_file() else None
            if entry is None:
                continue
            files += 1
            size += entry[1]
            if largest is None or entry[1] > largest[0]:
                largest = (entry[1], str(item))
        total_files += files
        total_bytes += size
        rows.append(
            {
                "path": str(directory),
                "files": files,
                "bytes": size,
            }
        )
    return {
        "directories": rows,
        "directory_count": len(rows),
        "files": total_files,
        "bytes": total_bytes,
        "largest_bytes": largest[0] if largest else 0,
        "largest_path": largest[1] if largest else None,
    }


def _candidates(directories: Iterable[Path]) -> list[tuple[float, int, Path]]:
    out: list[tuple[float, int, Path]] = []
    for directory in directories:
        try:
            items = list(directory.iterdir())
        except OSError:
            continue
        for item in items:
            try:
                if not item.is_file():
                    continue
            except OSError:
                continue
            entry = _entry(item)
            if entry is not None:
                out.append(entry)
    out.sort()
    return out


def prune(
    root: Path | None = None,
    *,
    keep_days: int = DEFAULT_KEEP_DAYS,
    keep_total_bytes: int = DEFAULT_KEEP_TOTAL,
    min_age_hours: int = DEFAULT_MIN_AGE_HOURS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Delete spilled output by age, then oldest-first until under the size cap.

    ``dry_run`` returns the same shape with ``removed`` populated and nothing
    deleted, so a caller can show the user what a run would cost before it runs.
    """
    directories = spill_dirs(root)
    now = time.time()
    age_cutoff = now - max(0, int(keep_days)) * 86400
    # The younger of the two floors wins: a generous ``keep_days`` must not
    # undermine the in-flight protection, and a long ``min_age_hours`` must not
    # keep files the age policy already expired.
    protected = now - max(0, int(min_age_hours)) * 3600

    removed: list[str] = []
    freed = 0
    skipped = 0
    kept_bytes = 0
    survivors: list[tuple[float, int, Path]] = []

    for mtime, size, path in _candidates(directories):
        if mtime >= protected:
            skipped += 1
            survivors.append((mtime, size, path))
            continue
        if mtime < age_cutoff:
            if dry_run:
                removed.append(str(path))
                freed += size
                continue
            try:
                path.unlink()
                removed.append(str(path))
                freed += size
            except OSError:
                skipped += 1
                survivors.append((mtime, size, path))
            continue
        survivors.append((mtime, size, path))

    total = sum(size for _, size, _ in survivors)
    for mtime, size, path in sorted(survivors):
        if total <= keep_total_bytes:
            break
        if mtime >= protected:
            # Never trade an in-flight run's evidence for a size target.
            continue
        if dry_run:
            removed.append(str(path))
            freed += size
            total -= size
            continue
        try:
            path.unlink()
            removed.append(str(path))
            freed += size
            total -= size
        except OSError:
            skipped += 1
    kept_bytes = total

    return {
        "directories": [str(d) for d in directories],
        "removed": removed,
        "removed_count": len(removed),
        "freed_bytes": freed,
        "kept_bytes": kept_bytes,
        "skipped": skipped,
        "dry_run": dry_run,
        "keep_days": keep_days,
        "keep_total_bytes": keep_total_bytes,
        "min_age_hours": min_age_hours,
    }


def describe(root: Path | None = None) -> str:
    """One sentence for the UI."""
    state = inventory(root)
    if not state["files"]:
        return "没有溢出的工具输出需要清理。"
    mb = state["bytes"] / 1024 / 1024
    largest = state["largest_bytes"] / 1024 / 1024
    return (
        f"溢出的工具输出共 {state['files']} 个文件、{mb:.1f} MB，"
        f"分布在 {state['directory_count']} 个目录，最大单个 {largest:.1f} MB。"
    )


__all__ = [
    "DEFAULT_KEEP_DAYS",
    "DEFAULT_KEEP_TOTAL",
    "DEFAULT_MIN_AGE_HOURS",
    "DEFAULT_PREVIEW_BYTES",
    "HANDLE_SUFFIX",
    "MAX_PAGE_BYTES",
    "SPILL_DIR_NAMES",
    "SpillHandle",
    "SpillPage",
    "count_lines",
    "describe",
    "handle_for_path",
    "inventory",
    "load_handle",
    "load_handle_by_id",
    "prune",
    "read_bytes",
    "read_lines",
    "read_page",
    "save_payload",
    "save_text",
    "spill_dirs",
]
