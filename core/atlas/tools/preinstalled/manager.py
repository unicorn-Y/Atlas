"""Install, upgrade, verify and remove preinstalled tools.

Layout::

    <ATLAS_DATA_DIR>/tools/preinstalled/<name>/current.json
    <ATLAS_DATA_DIR>/tools/preinstalled/<name>/<version>/manifest.json
    <ATLAS_DATA_DIR>/tools/preinstalled/<name>/<version>/<extracted files>

Every install downloads into ``.staging``, verifies the archive, extracts with
path-traversal protection, writes a manifest, and then publishes the version
directory and ``current.json`` atomically. Any failure before publication
leaves the previously installed version untouched.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import structlog

from atlas.atomic_io import atomic_write_bytes, atomic_write_text
from atlas.tools.preinstalled.catalog import (
    CatalogError,
    PreinstalledToolSpec,
    default_catalog,
    validate_catalog,
    validate_download_url,
)

log = structlog.get_logger(__name__)

__all__ = [
    "ArchiveSecurityError",
    "ChecksumMismatchError",
    "DownloadError",
    "HttpDownloader",
    "PreinstalledToolsManager",
    "ToolBusyError",
    "ToolNotFoundError",
    "UnsupportedToolError",
]

MANIFEST_FILENAME = "manifest.json"
CURRENT_FILENAME = "current.json"
SCHEMA_VERSION = 1
_MAX_OPERATIONS = 200
_CHUNK_SIZE = 1024 * 1024


class PreinstalledToolError(RuntimeError):
    """Base class for managed-tool failures shown to the API caller."""


class ToolNotFoundError(PreinstalledToolError):
    """No catalog entry has the requested name."""


class ToolBusyError(PreinstalledToolError):
    """Another install/remove operation already owns this tool."""


class UnsupportedToolError(PreinstalledToolError):
    """The catalog entry has no target for the current platform."""


class DownloadError(PreinstalledToolError):
    """Downloading the tool archive failed."""


class ChecksumMismatchError(PreinstalledToolError, ValueError):
    """The downloaded archive size or SHA-256 does not match the catalog."""


class ArchiveSecurityError(PreinstalledToolError, ValueError):
    """The archive contains an absolute path, ``..`` traversal or unsafe member."""


class Downloader(Protocol):
    def download(
        self,
        url: str,
        destination: Path,
        *,
        max_bytes: int,
        timeout: float,
        expected_sha256: str | None = None,
        progress: Callable[[int, int | None], None] | None = None,
    ) -> None:
        """Stream *url* into *destination*, enforcing the size limit."""


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rmtree(path: Path) -> None:
    """Remove a directory, tolerating the short Windows handle-release race."""
    if not path.exists():
        return
    for attempt in range(6):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except PermissionError:
            if attempt >= 5:
                raise
            time.sleep(0.1 * (attempt + 1))


def _safe_parts(raw_name: str, *, field_name: str = "archive 成员") -> tuple[str, ...]:
    normalized = str(raw_name).replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ArchiveSecurityError(f"{field_name}使用绝对路径：{raw_name!r}")
    parts = tuple(part for part in PurePosixPath(normalized).parts if part not in {"", "."})
    if not parts:
        return ()
    if any(part == ".." for part in parts):
        raise ArchiveSecurityError(f"{field_name}包含路径穿越：{raw_name!r}")
    return parts


def _join_within(root: Path, parts: Iterable[str]) -> Path:
    root_resolved = root.resolve()
    candidate = root.joinpath(*parts)
    candidate_resolved = candidate.resolve(strict=False)
    try:
        common = os.path.commonpath([str(root_resolved), str(candidate_resolved)])
    except ValueError as exc:  # different drives on Windows
        raise ArchiveSecurityError("归档成员路径逃逸出安装目录") from exc
    if os.path.normcase(common) != os.path.normcase(str(root_resolved)):
        raise ArchiveSecurityError("归档成员路径逃逸出安装目录")
    return candidate


def _strip_parts(parts: tuple[str, ...], strip_components: int) -> tuple[str, ...]:
    return parts[strip_components:] if len(parts) > strip_components else ()


class HttpDownloader:
    """Streaming HTTPS downloader with size limit, timeout and SHA-256 check."""

    def download(
        self,
        url: str,
        destination: Path,
        *,
        max_bytes: int,
        timeout: float,
        expected_sha256: str | None = None,
        progress: Callable[[int, int | None], None] | None = None,
    ) -> None:
        validate_download_url(url)
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - httpx is a core dependency
            raise DownloadError("缺少 httpx，无法下载预装工具") from exc

        destination.parent.mkdir(parents=True, exist_ok=True)
        received = 0
        digest = hashlib.sha256()
        try:
            with httpx.stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=httpx.Timeout(timeout),
                headers={"accept-encoding": "identity"},
            ) as response:
                if response.status_code != 200:
                    raise DownloadError(f"下载失败：HTTP {response.status_code}")
                if response.url.scheme.lower() != "https":
                    raise DownloadError("下载被重定向到非 HTTPS 地址，已拒绝")
                declared = response.headers.get("content-length")
                total: int | None = None
                if declared:
                    try:
                        total = int(declared)
                    except ValueError:
                        total = None
                    if total is not None and total > max_bytes:
                        raise DownloadError(f"下载大小 {total} 字节超过限制 {max_bytes} 字节")
                with destination.open("xb") as handle:
                    for chunk in response.iter_bytes(_CHUNK_SIZE):
                        if not chunk:
                            continue
                        received += len(chunk)
                        if received > max_bytes:
                            raise DownloadError(f"下载超过大小限制 {max_bytes} 字节")
                        digest.update(chunk)
                        handle.write(chunk)
                        if progress is not None:
                            progress(received, total)
        except DownloadError:
            destination.unlink(missing_ok=True)
            raise
        except httpx.TimeoutException as exc:
            destination.unlink(missing_ok=True)
            raise DownloadError(f"下载超时（{timeout:.0f} 秒）：{url}") from exc
        except httpx.HTTPError as exc:
            destination.unlink(missing_ok=True)
            raise DownloadError(f"网络不可用，无法下载 {url}：{exc}") from exc
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise DownloadError(f"写入下载文件失败：{exc}") from exc

        if received <= 0:
            destination.unlink(missing_ok=True)
            raise DownloadError("下载结果为空文件")
        if expected_sha256 and digest.hexdigest().lower() != expected_sha256.lower():
            destination.unlink(missing_ok=True)
            raise ChecksumMismatchError("下载文件 SHA-256 与 catalog 不匹配")


@dataclass(frozen=True)
class _ArchiveMember:
    name: str
    parts: tuple[str, ...]
    is_dir: bool
    size: int
    mode: int


def _zip_members(
    archive: zipfile.ZipFile,
    spec: PreinstalledToolSpec,
    *,
    max_entries: int,
    max_extract_bytes: int,
) -> list[tuple[zipfile.ZipInfo, _ArchiveMember]]:
    infos = archive.infolist()
    if len(infos) > max_entries:
        raise ArchiveSecurityError(f"归档条目数 {len(infos)} 超过限制 {max_entries}")
    total = 0
    seen: set[str] = set()
    members: list[tuple[zipfile.ZipInfo, _ArchiveMember]] = []
    for info in infos:
        if info.flag_bits & 0x1:
            raise ArchiveSecurityError(f"不支持加密归档成员：{info.filename!r}")
        mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(mode):
            raise ArchiveSecurityError(f"归档包含符号链接：{info.filename!r}")
        is_dir = info.is_dir() or stat.S_ISDIR(mode)
        raw_parts = _safe_parts(info.filename)
        parts = _strip_parts(raw_parts, spec.strip_components)
        if not parts:
            continue
        if any(part in {"..", "."} for part in parts):
            raise ArchiveSecurityError(f"归档成员路径不安全：{info.filename!r}")
        key = "/".join(parts)
        if key in seen:
            raise ArchiveSecurityError(f"归档包含重复目标路径：{key}")
        seen.add(key)
        size = 0 if is_dir else int(info.file_size)
        total += size
        if total > max_extract_bytes:
            raise ArchiveSecurityError(f"归档解压后大小超过限制 {max_extract_bytes} 字节")
        members.append(
            (
                info,
                _ArchiveMember(
                    name=key, parts=parts, is_dir=is_dir, size=size, mode=mode & 0o777 or 0o644
                ),
            )
        )
    return members


def _extract_zip(
    archive_path: Path,
    destination: Path,
    spec: PreinstalledToolSpec,
    *,
    max_entries: int,
    max_extract_bytes: int,
) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        members = _zip_members(
            archive,
            spec,
            max_entries=max_entries,
            max_extract_bytes=max_extract_bytes,
        )
        for info, member in members:
            target = _join_within(destination, member.parts)
            if member.is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with archive.open(info, "r") as source, target.open("xb") as sink:
                while True:
                    chunk = source.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_extract_bytes:
                        raise ArchiveSecurityError("归档解压超过大小限制")
                    sink.write(chunk)
            try:
                os.chmod(target, member.mode)
            except OSError:
                pass


def _tar_members(
    archive: tarfile.TarFile,
    spec: PreinstalledToolSpec,
    *,
    max_entries: int,
    max_extract_bytes: int,
) -> list[tuple[tarfile.TarInfo, _ArchiveMember]]:
    members_source = archive.getmembers()
    if len(members_source) > max_entries:
        raise ArchiveSecurityError(f"归档条目数 {len(members_source)} 超过限制 {max_entries}")
    total = 0
    seen: set[str] = set()
    members: list[tuple[tarfile.TarInfo, _ArchiveMember]] = []
    for info in members_source:
        if info.issym() or info.islnk():
            raise ArchiveSecurityError(f"归档包含链接成员：{info.name!r}")
        if info.ischr() or info.isblk() or info.isfifo() or info.isdev():
            raise ArchiveSecurityError(f"归档包含设备/特殊成员：{info.name!r}")
        raw_parts = _safe_parts(info.name)
        parts = _strip_parts(raw_parts, spec.strip_components)
        if not parts:
            continue
        if any(part in {"..", "."} for part in parts):
            raise ArchiveSecurityError(f"归档成员路径不安全：{info.name!r}")
        key = "/".join(parts)
        if key in seen:
            raise ArchiveSecurityError(f"归档包含重复目标路径：{key}")
        seen.add(key)
        is_dir = info.isdir()
        size = 0 if is_dir else int(info.size)
        total += size
        if total > max_extract_bytes:
            raise ArchiveSecurityError(f"归档解压后大小超过限制 {max_extract_bytes} 字节")
        members.append(
            (
                info,
                _ArchiveMember(
                    name=key, parts=parts, is_dir=is_dir, size=size, mode=info.mode & 0o777 or 0o644
                ),
            )
        )
    return members


def _extract_tar(
    archive_path: Path,
    destination: Path,
    spec: PreinstalledToolSpec,
    *,
    max_entries: int,
    max_extract_bytes: int,
) -> None:
    with tarfile.open(archive_path, "r:gz") as archive:
        members = _tar_members(
            archive,
            spec,
            max_entries=max_entries,
            max_extract_bytes=max_extract_bytes,
        )
        for info, member in members:
            target = _join_within(destination, member.parts)
            if member.is_dir:
                target.mkdir(parents=True, exist_ok=True)
                continue
            source = archive.extractfile(info)
            if source is None:
                raise ArchiveSecurityError(f"归档成员不可读取：{info.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            written = 0
            with source, target.open("xb") as sink:
                while True:
                    chunk = source.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > max_extract_bytes:
                        raise ArchiveSecurityError("归档解压超过大小限制")
                    sink.write(chunk)
            try:
                os.chmod(target, member.mode)
            except OSError:
                pass


def extract_archive(
    archive_path: Path,
    destination: Path,
    spec: PreinstalledToolSpec,
    *,
    max_entries: int = 100_000,
    max_extract_bytes: int = 8 * 1024 * 1024 * 1024,
) -> None:
    """Extract *archive_path* into *destination* with traversal protection."""
    destination.mkdir(parents=True, exist_ok=True)
    if spec.archive_format == "zip":
        _extract_zip(
            archive_path,
            destination,
            spec,
            max_entries=max_entries,
            max_extract_bytes=max_extract_bytes,
        )
    elif spec.archive_format == "tar.gz":
        _extract_tar(
            archive_path,
            destination,
            spec,
            max_entries=max_entries,
            max_extract_bytes=max_extract_bytes,
        )
    else:  # pragma: no cover - catalog validation prevents this
        raise CatalogError(f"不支持的归档格式：{spec.archive_format}")
    if spec.executable:
        executable = _join_within(destination, PurePosixPath(spec.executable).parts)
        if not executable.is_file():
            raise ArchiveSecurityError(f"归档缺少声明的可执行文件 {spec.executable!r}")
        if os.name != "nt":
            try:
                os.chmod(executable, os.stat(executable).st_mode | stat.S_IXUSR)
            except OSError:
                pass


def _collect_files(root: Path) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for filename in sorted(filenames):
            path = Path(current) / filename
            relative = path.relative_to(root).as_posix()
            try:
                size = path.stat().st_size
            except OSError:
                continue
            files.append({"path": relative, "size": size})
    return files


def _directory_size(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for current, _dirnames, filenames in os.walk(root, followlinks=False):
        for filename in filenames:
            try:
                total += (Path(current) / filename).stat().st_size
            except OSError:
                continue
    return total


class PreinstalledToolsManager:
    """Owns the managed tool directories and per-tool operation state."""

    def __init__(
        self,
        data_dir: str | os.PathLike[str],
        *,
        catalog: Iterable[PreinstalledToolSpec] | None = None,
        downloader: Downloader | None = None,
        platform: str | None = None,
        arch: str | None = None,
        root: str | os.PathLike[str] | None = None,
        settings_path: str | os.PathLike[str] | None = None,
        max_download_bytes: int = 2 * 1024 * 1024 * 1024,
        download_timeout: float = 300.0,
        max_extract_bytes: int = 8 * 1024 * 1024 * 1024,
        max_archive_entries: int = 100_000,
    ) -> None:
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.platform = platform or sys.platform
        specs = (
            default_catalog(platform=self.platform, arch=arch)
            if catalog is None
            else tuple(catalog)
        )
        self.catalog = validate_catalog(specs)
        self._specs = {spec.name: spec for spec in self.catalog}
        self.root_dir = (
            Path(root).expanduser().resolve() if root else self.data_dir / "tools" / "preinstalled"
        )
        self.settings_path = (
            Path(settings_path).expanduser().resolve()
            if settings_path
            else self.data_dir / "data" / "user-settings.json"
        )
        self.downloader: Downloader = downloader or HttpDownloader()
        self.max_download_bytes = int(max_download_bytes)
        self.download_timeout = float(download_timeout)
        self.max_extract_bytes = int(max_extract_bytes)
        self.max_archive_entries = int(max_archive_entries)
        self._locks = {spec.name: threading.Lock() for spec in self.catalog}
        self._ops_lock = threading.RLock()
        self._settings_lock = threading.Lock()
        self._operations: dict[str, dict[str, Any]] = {}
        self._operation_order: list[str] = []
        self._listeners: list[Callable[[dict[str, Any]], None]] = []

    # ------------------------------------------------------------------
    # Catalog and paths
    # ------------------------------------------------------------------
    def require_spec(self, name: str) -> PreinstalledToolSpec:
        spec = self._specs.get(str(name))
        if spec is None:
            raise ToolNotFoundError(f"未知的预装工具：{name}")
        return spec

    def tool_dir(self, name: str) -> Path:
        self.require_spec(name)
        return self.root_dir / name

    def version_dir(self, name: str, version: str) -> Path:
        self.require_spec(name)
        return self.tool_dir(name) / version

    def _current_path(self, name: str) -> Path:
        return self.tool_dir(name) / CURRENT_FILENAME

    def _manifest_path(self, name: str, version: str) -> Path:
        return self.version_dir(name, version) / MANIFEST_FILENAME

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def _read_settings(self) -> dict[str, Any]:
        try:
            value = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    def auto_install_enabled(self) -> bool:
        section = self._read_settings().get("preinstalled_tools")
        return bool(isinstance(section, dict) and section.get("auto_install"))

    def set_auto_install(self, enabled: bool) -> bool:
        with self._settings_lock:
            settings = self._read_settings()
            section = settings.get("preinstalled_tools")
            if not isinstance(section, dict):
                section = {}
            section["auto_install"] = bool(enabled)
            settings["preinstalled_tools"] = section
            atomic_write_text(
                self.settings_path,
                json.dumps(settings, ensure_ascii=False, indent=2),
                mode=0o600,
                create_parents=True,
            )
        return bool(enabled)

    # ------------------------------------------------------------------
    # Operation state
    # ------------------------------------------------------------------
    def add_progress_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        self._listeners.append(listener)

    def remove_progress_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        try:
            self._listeners.remove(listener)
        except ValueError:
            pass

    def _emit(self, event: dict[str, Any]) -> None:
        for listener in list(self._listeners):
            try:
                listener(dict(event))
            except Exception:  # noqa: BLE001 — a broken listener cannot fail an install
                log.warning("preinstalled.progress_listener_failed", exc_info=True)

    def _create_operation(self, name: str, action: str) -> dict[str, Any]:
        if action not in {"install", "remove"}:
            raise ValueError(f"未知操作：{action}")
        spec = self.require_spec(name)
        if action == "install" and not spec.supports(self.platform):
            raise UnsupportedToolError(f"{spec.display_name} 不支持当前平台 {self.platform}")
        with self._ops_lock:
            for existing in self._operations.values():
                if existing["tool"] == name and existing["state"] in {"queued", "running"}:
                    raise ToolBusyError(f"{spec.display_name} 已有正在进行的操作")
            operation_id = uuid.uuid4().hex
            operation = {
                "operation_id": operation_id,
                "tool": name,
                "action": action,
                "state": "queued",
                "phase": "queued",
                "message": "已排队",
                "downloaded_bytes": 0,
                "total_bytes": spec.size_bytes,
                "percent": None,
                "started_at": _utcnow(),
                "updated_at": _utcnow(),
                "finished_at": None,
                "error": None,
            }
            self._operations[operation_id] = operation
            self._operation_order.append(operation_id)
            while len(self._operation_order) > _MAX_OPERATIONS:
                stale = self._operation_order.pop(0)
                self._operations.pop(stale, None)
            public = dict(operation)
        self._emit({"type": "operation", **public})
        return public

    def create_operation(self, name: str, action: str) -> dict[str, Any]:
        """Public entry point used by the API before starting a worker thread."""
        return self._create_operation(name, action)

    def _update_operation(self, operation_id: str, **fields: Any) -> dict[str, Any]:
        with self._ops_lock:
            operation = self._operations.get(operation_id)
            if operation is None:
                raise ToolNotFoundError(f"未知操作：{operation_id}")
            operation.update(fields)
            operation["updated_at"] = _utcnow()
            public = dict(operation)
        self._emit({"type": "operation", **public})
        return public

    def _finish_operation(
        self, operation_id: str, state: str, *, error: str | None = None, message: str | None = None
    ) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "state": state,
            "phase": "done" if state == "succeeded" else "failed",
            "finished_at": _utcnow(),
            "error": error,
        }
        if message is not None:
            fields["message"] = message
        if state == "succeeded":
            fields["percent"] = 100
        return self._update_operation(operation_id, **fields)

    def get_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._ops_lock:
            operation = self._operations.get(str(operation_id))
            return dict(operation) if operation else None

    def list_operations(self, *, limit: int = 50, tool: str | None = None) -> list[dict[str, Any]]:
        with self._ops_lock:
            rows = [
                self._operations[key] for key in self._operation_order if key in self._operations
            ]
        if tool is not None:
            rows = [row for row in rows if row["tool"] == tool]
        return [dict(row) for row in reversed(rows[-limit:])]

    def latest_operation(self, name: str | None = None) -> dict[str, Any] | None:
        rows = self.list_operations(limit=1, tool=name)
        return rows[0] if rows else None

    def _active_operation(self, name: str) -> dict[str, Any] | None:
        for operation in self.list_operations(limit=_MAX_OPERATIONS, tool=name):
            if operation["state"] in {"queued", "running"}:
                return operation
        return None

    def _is_busy(self, name: str) -> bool:
        lock = self._locks.get(name)
        return bool(lock and lock.locked()) or self._active_operation(name) is not None

    # ------------------------------------------------------------------
    # Installed state / status
    # ------------------------------------------------------------------
    def _read_current(self, name: str) -> dict[str, Any] | None:
        path = self._current_path(name)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or value.get("name") != name:
            return None
        version = str(value.get("version") or "")
        if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._+-]{0,63}", version):
            return None
        return value

    def _read_manifest(self, name: str, version: str) -> dict[str, Any] | None:
        path = self._manifest_path(name, version)
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict):
            return None
        if value.get("name") != name or value.get("version") != version:
            return None
        return value

    def installed_snapshot(self, name: str) -> dict[str, Any] | None:
        spec = self.require_spec(name)
        current = self._read_current(name)
        if current is None:
            return None
        version = str(current["version"])
        manifest = self._read_manifest(name, version)
        if manifest is None:
            return None
        install_dir = self.version_dir(name, version)
        if not install_dir.is_dir():
            return None
        executable = manifest.get("executable")
        if executable:
            try:
                executable_path = _join_within(install_dir, PurePosixPath(str(executable)).parts)
            except ArchiveSecurityError:
                return None
            if not executable_path.is_file():
                return None
        return {
            "name": name,
            "version": version,
            "target_version": spec.version,
            "install_dir": str(install_dir),
            "manifest": manifest,
            "executable": str(install_dir / str(executable)) if executable else None,
            "path_entries": list(manifest.get("path_entries") or []),
        }

    def _snapshot_path_entries(self, snapshot: Mapping[str, Any]) -> list[str]:
        install_dir = Path(str(snapshot["install_dir"]))
        entries: list[str] = []
        for relative in snapshot.get("path_entries") or []:
            candidate = install_dir if not str(relative) else install_dir / str(relative)
            if candidate.is_dir():
                entries.append(str(candidate))
        return entries

    def tool_status(self, name: str, *, disk_bytes: int | None = None) -> dict[str, Any]:
        spec = self.require_spec(name)
        snapshot = self.installed_snapshot(name)
        active = self._active_operation(name)
        status = "not-installed"
        error: str | None = None
        if not spec.supports(self.platform):
            status = "unsupported"
            error = f"当前平台 {self.platform} 没有可用资源"
        elif snapshot is not None:
            status = "installed"
        elif self.tool_dir(name).exists():
            status = "corrupt"
            error = "安装目录存在但缺少有效的安装记录"
        if active is not None:
            status = "installing" if active["action"] == "install" else "removing"
        if active is None:
            latest = self.latest_operation(name)
            if latest and latest["state"] == "failed":
                error = latest.get("error") or error
        return {
            "name": spec.name,
            "display_name": spec.display_name,
            "description": spec.description,
            "target_version": spec.version,
            "installed_version": snapshot["version"] if snapshot else None,
            "status": status,
            "upgrade_available": bool(snapshot and snapshot["version"] != spec.version),
            "supported": spec.supports(self.platform),
            "disk_bytes": (
                _directory_size(self.tool_dir(name)) if disk_bytes is None else int(disk_bytes)
            ),
            "path_entries": self._snapshot_path_entries(snapshot) if snapshot else [],
            "executable": snapshot["executable"] if snapshot else None,
            "error": error,
            "operation": active or (self.latest_operation(name) if status == "corrupt" else None),
        }

    def status(self) -> dict[str, Any]:
        usage = self.disk_usage()
        tools = [
            self.tool_status(spec.name, disk_bytes=usage["tools"].get(spec.name, 0))
            for spec in self.catalog
        ]
        return {
            "root": str(self.root_dir),
            "generated_at": _utcnow(),
            "auto_install_enabled": self.auto_install_enabled(),
            "tools": tools,
            "operations": self.list_operations(limit=50),
            "total_bytes": usage["total_bytes"],
        }

    def path_entries(self) -> dict[str, list[str]]:
        result: dict[str, list[str]] = {}
        for spec in self.catalog:
            snapshot = self.installed_snapshot(spec.name)
            if snapshot is None:
                continue
            result[spec.name] = self._snapshot_path_entries(snapshot)
        return result

    # ------------------------------------------------------------------
    # Disk usage
    # ------------------------------------------------------------------
    def disk_usage(self, name: str | None = None) -> dict[str, Any]:
        if name is not None:
            self.require_spec(name)
            names = [name]
        else:
            names = (
                sorted(
                    entry.name
                    for entry in self.root_dir.iterdir()
                    if entry.is_dir() and not entry.name.startswith(".")
                )
                if self.root_dir.exists()
                else []
            )
            for spec in self.catalog:
                if spec.name not in names:
                    names.append(spec.name)
        tools = {tool_name: _directory_size(self.root_dir / tool_name) for tool_name in names}
        try:
            free_bytes = shutil.disk_usage(
                str(self.root_dir if self.root_dir.exists() else self.data_dir)
            ).free
        except OSError:
            free_bytes = 0
        return {
            "root": str(self.root_dir),
            "total_bytes": sum(tools.values()),
            "free_bytes": free_bytes,
            "tools": tools,
        }

    # ------------------------------------------------------------------
    # Install
    # ------------------------------------------------------------------
    def _download_archive(
        self, spec: PreinstalledToolSpec, archive_path: Path, operation_id: str
    ) -> None:
        validate_download_url(spec.url)
        self._update_operation(
            operation_id,
            state="running",
            phase="downloading",
            message="正在下载",
        )

        def progress(received: int, total: int | None) -> None:
            percent = round(received / total * 100, 1) if total else None
            self._update_operation(
                operation_id,
                downloaded_bytes=received,
                total_bytes=total or spec.size_bytes,
                percent=percent,
            )

        try:
            self.downloader.download(
                spec.url,
                archive_path,
                max_bytes=self.max_download_bytes,
                timeout=self.download_timeout,
                expected_sha256=spec.sha256,
                progress=progress,
            )
        except (DownloadError, ChecksumMismatchError):
            raise
        except OSError as exc:
            raise DownloadError(f"下载失败：{exc}") from exc

        if not archive_path.is_file():
            raise DownloadError("下载器没有生成归档文件")
        size = archive_path.stat().st_size
        if size > self.max_download_bytes:
            archive_path.unlink(missing_ok=True)
            raise DownloadError(f"下载大小 {size} 字节超过限制 {self.max_download_bytes} 字节")
        self._update_operation(operation_id, phase="verifying", message="正在校验 SHA-256")
        digest = _sha256_file(archive_path).lower()
        if spec.sha256 and digest != spec.sha256.lower():
            archive_path.unlink(missing_ok=True)
            raise ChecksumMismatchError(
                f"SHA-256 校验失败：期望 {spec.sha256.lower()}，实际 {digest}"
            )
        if spec.size_bytes is not None and size != spec.size_bytes:
            archive_path.unlink(missing_ok=True)
            raise ChecksumMismatchError(
                f"归档大小不匹配：期望 {spec.size_bytes} 字节，实际 {size} 字节"
            )
        self._update_operation(
            operation_id,
            phase="extracting",
            message="正在解压",
            downloaded_bytes=size,
            total_bytes=size,
            percent=100,
        )

    def _build_manifest(
        self,
        spec: PreinstalledToolSpec,
        extract_dir: Path,
        installation_dir: Path,
        archive_sha256: str,
        archive_size: int,
    ) -> dict[str, Any]:
        files = _collect_files(extract_dir)
        return {
            "schema_version": SCHEMA_VERSION,
            "name": spec.name,
            "version": spec.version,
            "resource_id": spec.resource_id,
            "display_name": spec.display_name,
            "source_url": spec.url,
            "archive_filename": spec.filename,
            "archive_sha256": archive_sha256,
            "archive_size_bytes": archive_size,
            "sha256": spec.sha256,
            "installed_at": _utcnow(),
            "installation_dir": str(installation_dir),
            "executable": spec.executable,
            "path_entries": list(spec.path_entries),
            "detect_args": list(spec.detect_args),
            "env": [list(item) for item in spec.env],
            "files": files,
            "installed_size_bytes": sum(int(item["size"]) for item in files),
        }

    def _cleanup_old_versions(self, name: str, keep: str) -> None:
        tool_dir = self.tool_dir(name)
        if not tool_dir.is_dir():
            return
        for entry in tool_dir.iterdir():
            if not entry.is_dir() or entry.name == keep:
                continue
            try:
                _rmtree(entry)
            except OSError:
                log.warning(
                    "preinstalled.old_version_cleanup_failed",
                    tool=name,
                    version=entry.name,
                    exc_info=True,
                )

    def install(self, name: str, *, operation_id: str | None = None) -> dict[str, Any]:
        """Install or upgrade *name*; returns the refreshed tool status."""
        spec = self.require_spec(name)
        if not spec.supports(self.platform):
            raise UnsupportedToolError(f"{spec.display_name} 不支持当前平台 {self.platform}")
        operation = self.get_operation(operation_id) if operation_id else None
        if operation is None:
            operation = self._create_operation(name, "install")
            operation_id = operation["operation_id"]
        assert operation_id is not None
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            error = f"{spec.display_name} 已有正在进行的安装或删除"
            self._finish_operation(operation_id, "failed", error=error)
            raise ToolBusyError(error)
        work_dir: Path | None = None
        try:
            self._update_operation(
                operation_id,
                state="running",
                phase="preparing",
                message="准备安装",
            )
            self.root_dir.mkdir(parents=True, exist_ok=True)
            staging_parent = self.root_dir / ".staging"
            staging_parent.mkdir(parents=True, exist_ok=True)
            work_dir = staging_parent / uuid.uuid4().hex
            work_dir.mkdir()
            archive_path = work_dir / spec.filename
            extract_root = work_dir / "extract"
            extract_root.mkdir()
            self._download_archive(spec, archive_path, operation_id)
            digest = _sha256_file(archive_path).lower()
            extract_archive(
                archive_path,
                extract_root,
                spec,
                max_entries=self.max_archive_entries,
                max_extract_bytes=self.max_extract_bytes,
            )
            manifest = self._build_manifest(
                spec,
                extract_root,
                self.version_dir(name, spec.version),
                digest,
                archive_path.stat().st_size,
            )
            atomic_write_text(
                extract_root / MANIFEST_FILENAME,
                json.dumps(manifest, ensure_ascii=False, indent=2),
                mode=0o644,
            )

            final_dir = self.version_dir(name, spec.version)
            final_dir.parent.mkdir(parents=True, exist_ok=True)
            current_path = self._current_path(name)
            previous_current = current_path.read_bytes() if current_path.exists() else None
            backup: Path | None = None
            if final_dir.exists():
                backup = final_dir.with_name(f".{spec.version}.old-{uuid.uuid4().hex[:8]}")
                os.replace(final_dir, backup)
            published = False
            try:
                os.replace(extract_root, final_dir)
                published = True
                atomic_write_text(
                    current_path,
                    json.dumps(
                        {
                            "schema_version": SCHEMA_VERSION,
                            "name": name,
                            "version": spec.version,
                            "manifest": f"{spec.version}/{MANIFEST_FILENAME}",
                            "updated_at": _utcnow(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    mode=0o644,
                )
            except Exception:  # noqa: BLE001 — every publication failure must roll back
                if published:
                    try:
                        _rmtree(final_dir)
                    except OSError:
                        log.warning(
                            "preinstalled.rollback_remove_failed",
                            tool=name,
                            version=spec.version,
                            exc_info=True,
                        )
                if backup is not None and backup.exists():
                    try:
                        os.replace(backup, final_dir)
                    except OSError:
                        log.error(
                            "preinstalled.rollback_restore_failed",
                            tool=name,
                            version=spec.version,
                            exc_info=True,
                        )
                if previous_current is None:
                    current_path.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(current_path, previous_current, mode=0o644)
                raise
            if backup is not None:
                _rmtree(backup)
            self._cleanup_old_versions(name, keep=spec.version)
            self._finish_operation(
                operation_id,
                "succeeded",
                message=f"已安装 {spec.display_name} {spec.version}",
            )
            return self.tool_status(name)
        except (PreinstalledToolError, OSError, ValueError, KeyError, RuntimeError) as exc:
            if self.get_operation(operation_id) is not None:
                self._finish_operation(operation_id, "failed", error=str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 — record unexpected failures before re-raising
            if self.get_operation(operation_id) is not None:
                self._finish_operation(operation_id, "failed", error=str(exc))
            raise
        finally:
            if work_dir is not None:
                try:
                    _rmtree(work_dir)
                except OSError:
                    log.warning(
                        "preinstalled.staging_cleanup_failed", path=str(work_dir), exc_info=True
                    )
            lock.release()

    # ------------------------------------------------------------------
    # Remove
    # ------------------------------------------------------------------
    def remove(self, name: str, *, operation_id: str | None = None) -> dict[str, Any]:
        spec = self.require_spec(name)
        operation = self.get_operation(operation_id) if operation_id else None
        if operation is None:
            operation = self._create_operation(name, "remove")
            operation_id = operation["operation_id"]
        assert operation_id is not None
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            error = f"{spec.display_name} 已有正在进行的安装或删除"
            self._finish_operation(operation_id, "failed", error=error)
            raise ToolBusyError(error)
        try:
            self._update_operation(
                operation_id,
                state="running",
                phase="removing",
                message="正在删除",
            )
            tool_dir = self.tool_dir(name)
            if not tool_dir.exists():
                self._finish_operation(operation_id, "succeeded", message="工具未安装")
                return self.tool_status(name)
            trash_root = self.root_dir / ".trash"
            trash_root.mkdir(parents=True, exist_ok=True)
            trash_dir = trash_root / f"{name}-{uuid.uuid4().hex}"
            os.replace(tool_dir, trash_dir)
            try:
                _rmtree(trash_dir)
            except OSError:
                try:
                    os.replace(trash_dir, tool_dir)
                except OSError:
                    log.error("preinstalled.remove_restore_failed", tool=name, exc_info=True)
                raise
            self._finish_operation(
                operation_id,
                "succeeded",
                message=f"已删除 {spec.display_name}",
            )
            return self.tool_status(name)
        except (PreinstalledToolError, OSError, ValueError, RuntimeError) as exc:
            if self.get_operation(operation_id) is not None:
                self._finish_operation(operation_id, "failed", error=str(exc))
            raise
        finally:
            lock.release()

    # ------------------------------------------------------------------
    # Verify
    # ------------------------------------------------------------------
    def verify(self, name: str, *, run_detection: bool = False) -> dict[str, Any]:
        spec = self.require_spec(name)
        lock = self._locks[name]
        if not lock.acquire(blocking=False):
            raise ToolBusyError(f"{spec.display_name} 正在安装或删除，无法校验")
        try:
            snapshot = self.installed_snapshot(name)
            if snapshot is None:
                return {
                    "name": name,
                    "ok": False,
                    "status": "not-installed",
                    "installed_version": None,
                    "files_checked": 0,
                    "missing_files": [],
                    "size_mismatches": [],
                    "executable_ok": False,
                    "detection": None,
                    "error": "工具尚未安装",
                }
            manifest = snapshot["manifest"]
            install_dir = Path(snapshot["install_dir"])
            missing: list[str] = []
            size_mismatches: list[str] = []
            files = manifest.get("files")
            for item in files if isinstance(files, list) else []:
                if not isinstance(item, dict):
                    continue
                relative = str(item.get("path") or "")
                try:
                    parts = _safe_parts(relative, field_name="manifest 文件")
                except ArchiveSecurityError:
                    missing.append(relative)
                    continue
                target = _join_within(install_dir, parts)
                if not target.is_file():
                    missing.append(relative)
                elif target.stat().st_size != int(item.get("size") or 0):
                    size_mismatches.append(relative)
            executable_ok = True
            executable = snapshot["executable"]
            if executable:
                executable_ok = Path(executable).is_file()
            detection: dict[str, Any] | None = None
            if run_detection and executable and executable_ok:
                try:
                    completed = subprocess.run(
                        [executable, *[str(item) for item in manifest.get("detect_args") or []]],
                        cwd=str(install_dir),
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=10,
                        check=False,
                        creationflags=int(getattr(subprocess, "CREATE_NO_WINDOW", 0)),
                    )
                    output = (completed.stdout or "") + (completed.stderr or "")
                    detection = {
                        "ok": completed.returncode == 0,
                        "returncode": completed.returncode,
                        "output": output.strip()[:2000],
                    }
                except (OSError, subprocess.SubprocessError) as exc:
                    detection = {"ok": False, "returncode": None, "output": str(exc)}
            ok = bool(
                not missing
                and not size_mismatches
                and executable_ok
                and (detection is None or detection["ok"])
            )
            return {
                "name": name,
                "ok": ok,
                "status": "installed" if ok else "corrupt",
                "installed_version": snapshot["version"],
                "files_checked": len(files) if isinstance(files, list) else 0,
                "missing_files": missing,
                "size_mismatches": size_mismatches,
                "executable_ok": executable_ok,
                "detection": detection,
                "error": None if ok else "安装文件校验失败",
            }
        finally:
            lock.release()
