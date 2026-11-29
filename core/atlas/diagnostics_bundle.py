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
import secrets
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas import __version__
from atlas import config as atlas_config
from atlas.atomic_io import atomic_replace, fsync_directory

BUNDLE_KIND = "atlas-diagnostics-bundle"
SCHEMA_VERSION = 1
#: ZCode's two-tier log archive policy: at most 8 MiB per file and 32 MiB of
#: log payload in total (before compression). Feedback uploads carry the path,
#: not the bytes, so the caps protect the local data root as much as the archive.
MAX_LOG_BYTES = 8 * 1024 * 1024
MAX_TOTAL_LOG_BYTES = 32 * 1024 * 1024
MAX_LOG_FILES = 8
MAX_BUNDLE_BYTES = 32 * 1024 * 1024

#: File-name shapes written by the backend (``backend.log``), the Electron host
#: (``backend-stdio.log``/``electron.log``/``renderer.log``) and CLI helpers.
#: The bundle collects whatever exists; missing sources are simply absent.
_LOG_PATTERNS = (
    "backend.log*",
    "backend-stdio.log*",
    "renderer*.log*",
    "electron*.log*",
    "desktop*.log*",
    "cli*.log*",
    "agent*.log*",
    "cua*.log*",
    "*.exit.log*",
)

_SECRET_TEXT = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|authorization|password|secret)"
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


def _log_roots() -> list[tuple[str, Path]]:
    """Candidate log directories from all Atlas layers.

    * ``DATA_ROOT/data/logs`` — backend JSON logs and the Electron-captured
      ``backend-stdio.log``.
    * ``DATA_ROOT/logs`` — older/dev layouts.
    * ``ATLAS_CLI_LOG_DIR`` / ``ATLAS_ELECTRON_LOG_DIR`` /
      ``ATLAS_RENDERER_LOG_DIR`` — explicit per-layer directories.
    * ``~/.atlas/logs`` — CLI fallback location used by standalone installs.
    """
    roots: list[tuple[str, Path]] = [
        ("", atlas_config.DATA_ROOT / "data" / "logs"),
        ("", atlas_config.DATA_ROOT / "logs"),
    ]
    for env_name, prefix in (
        ("ATLAS_CLI_LOG_DIR", "cli/"),
        ("ATLAS_ELECTRON_LOG_DIR", "electron/"),
        ("ATLAS_RENDERER_LOG_DIR", "renderer/"),
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            roots.append((prefix, Path(value).expanduser()))
    try:
        roots.append(("cli/", Path.home() / ".atlas" / "logs"))
    except RuntimeError:  # pragma: no cover - no home directory in a sandbox
        pass
    return roots


def _log_files() -> list[tuple[str, Path]]:
    """Newest logs across renderer/electron/CLI/backend layers, bounded.

    Returns ``(archive_name, path)`` pairs. ``archive_name`` is a flat file name
    inside ``logs/``; external layers get a prefix (``cli/…``) and duplicate
    basenames receive a numeric suffix so the zip never collides.
    """
    candidates: dict[str, tuple[float, Path]] = {}
    for prefix, root in _log_roots():
        for pattern in _LOG_PATTERNS:
            try:
                paths = list(root.glob(pattern))
            except OSError:
                continue
            for path in paths:
                try:
                    if not path.is_file():
                        continue
                    resolved = str(path.resolve())
                    mtime = path.stat().st_mtime
                except OSError:
                    continue
                candidates.setdefault(resolved, (mtime, path))
    ordered = sorted(candidates.values(), key=lambda item: item[0], reverse=True)
    result: list[tuple[str, Path]] = []
    used: set[str] = set()
    for _mtime, path in ordered[:MAX_LOG_FILES]:
        name = f"{path.name}"
        # Identify the layer for logs outside the primary data/logs directory.
        try:
            under_primary = path.resolve().is_relative_to(
                (atlas_config.DATA_ROOT / "data" / "logs").resolve()
            )
        except (OSError, ValueError):
            under_primary = False
        if not under_primary:
            parent = path.parent.name or "external"
            if "cli" in parent.casefold() or "zcode" in parent.casefold():
                name = f"cli/{path.name}"
            elif "electron" in parent.casefold():
                name = f"electron/{path.name}"
            elif "render" in parent.casefold():
                name = f"renderer/{path.name}"
            else:
                name = f"external/{path.name}"
        base = name
        counter = 2
        while name in used:
            name = f"{base}.{counter}"
            counter += 1
        used.add(name)
        result.append((name, path))
    return result


def _device_snapshot() -> dict[str, Any]:
    """Small, private environment facts. Never includes hostname or username."""
    snapshot: dict[str, Any] = {
        "atlas_version": __version__,
        "platform": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "processor_count": os.cpu_count(),
        "locale": (os.environ.get("LANG") or os.environ.get("LC_ALL") or "")[:64],
        "process_id": os.getpid(),
        # Desktop layers can inject these at build/launch; absent values stay
        # null instead of guessing.
        "build": {
            "commit": os.environ.get("ATLAS_BUILD_COMMIT") or None,
            "electron": os.environ.get("ATLAS_ELECTRON_VERSION") or None,
            "chromium": os.environ.get("ATLAS_CHROMIUM_VERSION") or None,
            "v8": os.environ.get("ATLAS_V8_VERSION") or None,
        },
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


STARTUP_FAILURE_FILE = "startup-failures.jsonl"


def startup_failure_path() -> Path:
    """Local JSONL trail of renderer/desktop startup failures (bounded writes)."""
    return atlas_config.DATA_ROOT / "data" / "logs" / STARTUP_FAILURE_FILE


def read_startup_failures(limit: int = 20) -> list[dict[str, Any]]:
    """Newest startup-failure records, bounded and redacted; never raises."""
    path = startup_failure_path()
    try:
        if not path.is_file():
            return []
        size = path.stat().st_size
        with path.open("rb") as stream:
            if size > 256 * 1024:
                stream.seek(size - 256 * 1024)
            raw = stream.read(256 * 1024)
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines()[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        rows.append({
            "id": str(value.get("id") or ""),
            "code": str(value.get("code") or "")[:120],
            "message": _redact(str(value.get("message") or ""))[:700],
            "path": _redact(str(value.get("path") or ""))[:300],
            "hint": _redact(str(value.get("hint") or ""))[:300],
            "occurred_at": str(value.get("occurred_at") or ""),
            "source": str(value.get("source") or "renderer")[:40],
            "app": value.get("app") if isinstance(value.get("app"), dict) else {},
        })
    return rows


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
    log_budget = MAX_TOTAL_LOG_BYTES
    log_truncated = False
    for name, path in _log_files():
        if log_budget <= 0:
            log_truncated = True
            break
        text = _tail_text(path, min(MAX_LOG_BYTES, log_budget))
        if not text:
            continue
        encoded = text.encode("utf-8")
        # The UTF-8 expansion of the tail can exceed the remaining character
        # budget slightly; trim by bytes so the total cap is exact.
        if len(encoded) > log_budget:
            text = encoded[:log_budget].decode("utf-8", errors="replace")
            encoded = text.encode("utf-8")
            log_truncated = True
        elif len(encoded) >= log_budget:
            log_truncated = True
        log_budget -= len(encoded)
        logs.append({
            "name": name,
            "bytes": len(encoded),
            "sha256": _sha256(encoded),
            "text": text,
        })

    device = _device_snapshot()
    diagnostics_id = f"diag-{created.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
    startup_failures = read_startup_failures()
    bundle = {
        "schema_version": SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "diagnostics_id": diagnostics_id,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "app": {"version": __version__, "platform": device["platform"], "python": device["python"]},
        "device": device,
        "diagnostics": report,
        "logs": [{"name": row["name"], "bytes": row["bytes"]} for row in logs],
        "logs_truncated": log_truncated,
        # Startup failures recorded by the renderer/desktop before the app was
        # usable; each carries a stable diagnostic id the user can quote.
        "startup_failures": startup_failures,
        "log_sources": {
            "layers": ["backend", "electron", "renderer", "cli"],
            "note": (
                "仅打包本机已存在的日志文件；缺失的层不会伪造。"
                f"单个文件最多 {MAX_LOG_BYTES // (1024 * 1024)} MB，日志合计最多 "
                f"{MAX_TOTAL_LOG_BYTES // (1024 * 1024)} MB。"
            ),
        },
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
        "diagnostics_id": diagnostics_id,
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
            "max_log_files": MAX_LOG_FILES,
            "max_total_log_bytes": MAX_TOTAL_LOG_BYTES,
            "logs_truncated": log_truncated,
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
        "diagnostics_id": diagnostics_id,
        "logs": [row["name"] for row in logs],
        "kind": BUNDLE_KIND,
    }


__all__ = [
    "BUNDLE_KIND",
    "MAX_BUNDLE_BYTES",
    "MAX_LOG_BYTES",
    "MAX_TOTAL_LOG_BYTES",
    "create_diagnostics_bundle",
    "read_startup_failures",
    "startup_failure_path",
]
