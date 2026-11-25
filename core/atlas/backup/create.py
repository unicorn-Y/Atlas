"""原子备份创建：SQLite 一致快照 + 清单 + 临时文件替换。

SQLite 数据库用 ``sqlite3`` 的在线 backup API 复制（已提交的 WAL 帧会折进镜像），
因此归档不需要也不包含 ``-wal``/``-shm``/``-journal``。锁文件、临时文件与套接字
一律排除。最终 ZIP 先写到同目录临时文件，fsync 后再 ``os.replace`` 发布。
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_replace, fsync_directory
from atlas.backup._common import FORMAT, MANIFEST_NAME, BackupError, sha256_file

__all__ = ["BackupReport", "create_backup"]

_SQLITE_HEADER = b"SQLite format 3\x00"
_SKIP_DIRS = frozenset({"__pycache__", ".git", ".pytest_cache", "node_modules"})
_SKIP_TOKENS = (
    ".lock",
    ".lck",
    ".pid",
    ".sock",
    ".socket",
    ".tmp",
    ".temp",
    ".partial",
    ".part",
    "-wal",
    "-shm",
    "-journal",
)
_COPY_CHUNK = 1024 * 1024


@dataclass(frozen=True, slots=True)
class BackupReport:
    """一次备份创建的结果。"""

    path: Path
    bytes_written: int
    file_count: int
    total_size: int
    manifest: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "bytes_written": self.bytes_written,
            "file_count": self.file_count,
            "total_size": self.total_size,
            "manifest": self.manifest,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


def _skip(relative: str, name: str, excludes: tuple[str, ...]) -> bool:
    parts = relative.split("/")
    if any(part.casefold() in _SKIP_DIRS for part in parts[:-1]):
        return True
    if any(relative == item or relative.startswith(item.rstrip("/") + "/") for item in excludes):
        return True
    lowered = name.casefold()
    return any(lowered.endswith(token) for token in _SKIP_TOKENS)


def _copy_stream(source: Path, target: Path) -> None:
    with source.open("rb") as reader, target.open("wb") as writer:
        while chunk := reader.read(_COPY_CHUNK):
            writer.write(chunk)
        writer.flush()
        os.fsync(writer.fileno())


def _stage_sqlite(source: Path, target: Path) -> None:
    """用在线 backup API 生成一致快照；失败即中止备份（绝不发布撕裂文件）。"""
    source_conn: sqlite3.Connection | None = None
    target_conn: sqlite3.Connection | None = None
    try:
        source_conn = sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=5.0)
        target_conn = sqlite3.connect(str(target))
        source_conn.backup(target_conn)
    except sqlite3.Error as exc:
        raise BackupError(f"SQLite 快照失败（{source.name}）：{exc}") from exc
    finally:
        if target_conn is not None:
            target_conn.close()
        if source_conn is not None:
            source_conn.close()


def _looks_like_sqlite(source: Path) -> bool:
    try:
        with source.open("rb") as handle:
            return handle.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError as exc:
        raise BackupError(f"无法读取备份源文件 {source}：{exc}") from exc


def _stage_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if _looks_like_sqlite(source):
        _stage_sqlite(source, target)
    else:
        _copy_stream(source, target)


def _file_mode(source: Path) -> int:
    try:
        return stat.S_IMODE(source.stat().st_mode) & 0o777 or 0o600
    except OSError:
        return 0o600


def create_backup(
    source_root: str | Path,
    dest_zip: str | Path,
    *,
    overwrite: bool = False,
    exclude: Iterable[str] = (),
) -> BackupReport:
    """把 ``source_root`` 打成一致的原子 ZIP 备份。

    ``exclude`` 为相对 POSIX 路径或目录前缀；``overwrite=False`` 时拒绝覆盖
    已有目标文件。
    """
    source = Path(source_root).expanduser().resolve()
    dest = Path(dest_zip).expanduser().resolve(strict=False)
    if not source.is_dir():
        raise ValueError(f"备份源目录不存在：{source}")
    if dest == source or dest.is_relative_to(source):
        raise ValueError("备份目标不能位于源目录内")
    if dest.exists() and not overwrite:
        raise FileExistsError(f"备份文件已存在：{dest}（如需覆盖请显式 overwrite=True）")
    excludes = tuple(str(item).replace("\\", "/").strip("/") for item in exclude if str(item))
    dest.parent.mkdir(parents=True, exist_ok=True)

    entries: list[dict[str, Any]] = []
    staged_rel: list[str] = []
    with tempfile.TemporaryDirectory(prefix="atlas-backup-", dir=str(dest.parent)) as staging:
        staging_root = Path(staging)
        for path in sorted(source.rglob("*"), key=lambda item: item.relative_to(source).as_posix()):
            if path.is_dir():
                continue
            relative = path.relative_to(source).as_posix()
            if relative == MANIFEST_NAME:
                raise BackupError("源目录根部的 manifest.json 与备份清单保留名冲突")
            if _skip(relative, path.name, excludes):
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                continue
            staged_path = staging_root / relative
            _stage_file(path, staged_path)
            entries.append(
                {
                    "path": relative,
                    "size": staged_path.stat().st_size,
                    "sha256": sha256_file(staged_path),
                    "mode": _file_mode(path),
                }
            )
            staged_rel.append(relative)
        if not entries:
            raise BackupError("备份源目录没有可归档的文件")
        manifest: dict[str, Any] = {
            "format": FORMAT,
            "created_at": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
            "source_root": source.name,
            "file_count": len(entries),
            "total_size": sum(int(entry["size"]) for entry in entries),
            "files": entries,
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        descriptor, temp_name = tempfile.mkstemp(
            prefix=".atlas-backup-", suffix=".zip.partial", dir=str(dest.parent)
        )
        os.close(descriptor)
        temp_path = Path(temp_name)
        try:
            with zipfile.ZipFile(
                temp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as archive:
                info = zipfile.ZipInfo(MANIFEST_NAME, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (stat.S_IFREG | 0o600) << 16
                archive.writestr(info, manifest_bytes)
                for relative in staged_rel:
                    archive.write(staging_root / relative, arcname=relative)
            descriptor = os.open(temp_path, os.O_RDWR)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
            atomic_replace(temp_path, dest)
            fsync_directory(dest.parent)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
    return BackupReport(
        path=dest,
        bytes_written=dest.stat().st_size,
        file_count=len(entries),
        total_size=int(manifest["total_size"]),
        manifest=manifest,
    )
