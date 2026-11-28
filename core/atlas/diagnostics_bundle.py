"""Local diagnostic bundle: report + redacted logs + device snapshot.

ZCode's Host assembles a diagnostic bundle for feedback tickets; Atlas keeps the
same shape but everything stays on this machine. The bundle is a zip written
under ``DATA_ROOT/data/diagnostics`` and referenced by path from feedback
tickets — nothing is uploaded by this module.

Contents
--------
``bundle.json``
    The diagnostics report plus a device snapshot (platform, Python, CPU count,
    memory/disk totals, Atlas version). No hostname, username, credentials or
    absolute paths.
``logs/<name>``
    Tail of the newest backend log files (``backend.log`` and its rotations),
    capped per file and in total, with credential patterns and the Atlas data
    root / user home replaced by placeholders.
``manifest.json``
    File names, sizes, SHA-256 digests and the redaction notes, so a reader can
    verify what the archive contains before sharing it.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas import __version__
from atlas.atomic_io import atomic_replace, fsync_directory
from atlas import config as atlas_config
BUNDLE_KIND = "atlas-diagnostics-bundle"
SCHEMA_VERSION = 1
#: One log file contributes at most this much; the whole archive stays below
#: MAX_BUNDLE_BYTES after compression. Feedback uploads carry the path, not the
#: bytes, so the cap protects the local data root as much as the archive.
MAX_LOG_BYTES = 2 * 1024 * 1024
MAX_LOG_FILES = 3
MAX_BUNDLE_BYTES = 8 * 1024 * 1024

_SECRET_TEXT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|password|secret)"
    r"(\s*[:=]\s*)([^\s,;]+)"
)
_BEARER_TEXT = re.compile(r"(?i)\bBearer\s+[^\s,;]+")


def _redact(text: str) -> str:
    """Remove credential-shaped text and this machine's private roots."""
    # Redact Bearer tokens before the generic key/value rule: that rule would
    # otherwise consume the word "Bearer" and leave the token behind.
    text = _BEARER_TEXT.sub("Bearer [redacted]", text)
    text = _SECRET_TEXT.sub(r"\1\2[redacted]", text)
    for root, placeholder in (
        (str(atlas_config.DATA_ROOT), "<ATLAS_DATA>"),
        (str(Path.home()), "<HOME>"),
        (str(Path.home()).replace("\\", "/"), "<HOME>"),
    ):
        if root and root not in {"/", "\\"}:
            text = text.replace(root, placeholder)
    return text


def _tail_text(path: Path, limit: int) -> str:
    """Read at most ``limit`` bytes from the end of ``path`` and redact it."""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > limit:
                stream.seek(size - limit)
            raw = stream.read(limit)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace")
    if size > limit:
        text = "[… truncated to the most recent bytes …]\n" + text
    return _redact(text)


def _log_files() -> list[Path]:
    """Newest backend logs, newest first, bounded by MAX_LOG_FILES."""
    candidates: list[tuple[float, Path]] = []
    try:
        for path in atlas_config.DATA_ROOT.joinpath("data", "logs").glob("backend.log*"):
            try:
                if path.is_file():
                    candidates.append((path.stat().st_mtime, path))
            except OSError:
                continue
    except OSError:
        return []
    candidates.sort(key=lambda item: item[0], reverse=True)
    return [path for _, path in candidates[:MAX_LOG_FILES]]


def _device_snapshot() -> dict[str, Any]:
    """Small, private environment facts. Never includes hostname or username."""
    snapshot: dict[str, Any] = {
        "atlas_version": __version__,
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "processor_count": os.cpu_count(),
        "locale": (os.environ.get("LANG") or os.environ.get("LC_ALL") or "")[:64],
    }
    try:
        memory = shutil.disk_usage(atlas_config.DATA_ROOT)
        snapshot["data_root_disk"] = {"total_bytes": memory.total, "free_bytes": memory.free}
    except OSError:
        snapshot["data_root_disk"] = None
    try:
        import psutil  # type: ignore[import-not-found]

        snapshot["memory_total_bytes"] = int(psutil.virtual_memory().total)
        snapshot["memory_available_bytes"] = int(psutil.virtual_memory().available)
    except (ImportError, OSError, ValueError, AttributeError):
        snapshot["memory_total_bytes"] = None
        snapshot["memory_available_bytes"] = None
    return snapshot


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _safe_destination(destination: Path | None) -> Path:
    if destination is None:
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        return atlas_config.DATA_ROOT / "data" / "diagnostics" / f"atlas-diagnostics-{stamp}.zip"
    target = Path(destination)
    if target.suffix.lower() != ".zip":
        raise ValueError("diagnostics bundle destination must end with .zip")
    return target


def create_diagnostics_bundle(
    report: dict[str, Any],
    *,
    destination: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write one redacted diagnostics zip and return its path and contents.

    ``report`` is the output of ``GET /api/diagnostics`` (a plain dict); it is
    embedded as-is under ``bundle.json``. The caller owns the destination
    directory contract: the default is ``DATA_ROOT/data/diagnostics``.
    """
    if not isinstance(report, dict):
        raise ValueError("diagnostics report must be a JSON object")
    created = (now or datetime.now(UTC)).astimezone(UTC)
    target = _safe_destination(destination)
    target = target.expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)

    logs: list[dict[str, Any]] = []
    for path in _log_files():
        text = _tail_text(path, MAX_LOG_BYTES)
        if not text:
            continue
        logs.append({
            "name": path.name,
            "bytes": len(text.encode("utf-8")),
            "sha256": _sha256(text.encode("utf-8")),
            "text": text,
        })

    device = _device_snapshot()
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "app": {"version": __version__, "platform": device["platform"], "python": device["python"]},
        "device": device,
        "diagnostics": report,
        "logs": [{"name": row["name"], "bytes": row["bytes"]} for row in logs],
        "privacy": {
            "local_only": True,
            "uploaded": False,
            "secrets_included": False,
            "paths_included": False,
            "note": "日志已脱敏并把数据目录/用户主目录替换为占位符；分享前仍请自行检查。",
        },
    }
    bundle_bytes = (json.dumps(bundle, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "created_at": bundle["created_at"],
        "files": [
            {"path": "bundle.json", "size": len(bundle_bytes), "sha256": _sha256(bundle_bytes)},
            *[
                {"path": f"logs/{row['name']}", "size": row["bytes"], "sha256": row["sha256"]}
                for row in logs
            ],
        ],
        "redaction": {
            "credential_patterns": True,
            "data_root_placeholder": "<ATLAS_DATA>",
            "home_placeholder": "<HOME>",
            "max_log_bytes_per_file": MAX_LOG_BYTES,
        },
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    descriptor, temp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".partial", dir=str(target.parent)
    )
    os.close(descriptor)
    temp_path = Path(temp_name)
    try:
        with zipfile.ZipFile(
            temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
        ) as archive:
            info = zipfile.ZipInfo("manifest.json", date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o600 << 16
            archive.writestr(info, manifest_bytes)
            archive.writestr("bundle.json", bundle_bytes)
            for row in logs:
                archive.writestr(f"logs/{row['name']}", row["text"].encode("utf-8"))
        size = temp_path.stat().st_size
        if size > MAX_BUNDLE_BYTES:
            raise ValueError(
                f"diagnostics bundle is too large: {size} bytes (limit {MAX_BUNDLE_BYTES})"
            )
        atomic_replace(temp_path, target)
        fsync_directory(target.parent)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise

    return {
        "path": str(target),
        "filename": target.name,
        "bytes": int(target.stat().st_size),
        "created_at": bundle["created_at"],
        "logs": [row["name"] for row in logs],
        "kind": BUNDLE_KIND,
    }


__all__ = [
    "BUNDLE_KIND",
    "MAX_BUNDLE_BYTES",
    "MAX_LOG_BYTES",
    "create_diagnostics_bundle",
]