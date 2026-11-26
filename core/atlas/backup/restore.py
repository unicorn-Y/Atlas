"""从已验证的备份 ZIP 恢复到目标目录。

恢复顺序是硬约束：先只读校验，再决定是否触碰目标。校验失败时目标目录连创建
都不会发生；校验通过后逐个成员在写入前重新核对大小与哈希，通过
``atomic_write_text`` 的底层原子替换落盘，并拒绝任何符号链接父路径。
"""

from __future__ import annotations

import hashlib
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_bytes
from atlas.backup._common import (
    BackupError,
    BackupVerificationError,
    ManifestEntry,
    normalize_member_name,
)
from atlas.backup.verify import verify_backup

__all__ = ["RestoreReport", "restore_backup"]

_HASH_CHUNK = 1024 * 1024
_MAX_PROBLEMS_SHOWN = 5


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """一次恢复的结果。"""

    target: Path
    restored: list[str]
    file_count: int
    total_size: int
    manifest: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": str(self.target),
            "restored": list(self.restored),
            "file_count": self.file_count,
            "total_size": self.total_size,
            "manifest": self.manifest,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc


def _ensure_parent_dirs(
    target_root: Path, relative: str, created: list[Path]
) -> Path:
    """校验/创建成员父目录；拒绝已有符号链接或非目录组件。"""
    destination = target_root.joinpath(*relative.split("/"))
    current = target_root
    for part in relative.split("/")[:-1]:
        current = current / part
        if current.is_symlink():
            raise BackupError(f"恢复路径包含符号链接：{current}")
        if current.exists():
            if not current.is_dir():
                raise BackupError(f"恢复路径包含非目录组件：{current}")
            continue
        current.mkdir()
        created.append(current)
    resolved_root = target_root.resolve()
    resolved_destination = destination.resolve(strict=False)
    if not resolved_destination.is_relative_to(resolved_root):
        raise BackupError(f"恢复路径越界：{relative}")
    return destination


def _read_member(archive: zipfile.ZipFile, entry: ManifestEntry) -> bytes:
    try:
        data = archive.read(entry.path)
    except (KeyError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise BackupError(f"读取归档成员失败：{entry.path}（{exc}）") from exc
    if len(data) != entry.size or hashlib.sha256(data).hexdigest() != entry.sha256:
        raise BackupVerificationError(f"恢复过程中成员被篡改：{entry.path}")
    return data


def _rollback(
    written: list[Path], created_dirs: list[Path], created_target: bool, target: Path
) -> None:
    for path in reversed(written):
        with suppress(OSError):
            path.unlink()
    for directory in reversed(created_dirs):
        with suppress(OSError):
            directory.rmdir()
    if created_target:
        with suppress(OSError):
            target.rmdir()


def restore_backup(
    zip_path: str | Path,
    target_root: str | Path,
    *,
    overwrite: bool = False,
) -> RestoreReport:
    """校验后把备份恢复到 ``target_root``。

    校验失败抛 :class:`BackupVerificationError`，此时目标目录保持原样。
    ``overwrite=False`` 只接受不存在或空的目标目录。
    """
    report = verify_backup(zip_path)
    if not report.ok or report.manifest is None:
        shown = "；".join(report.problems[:_MAX_PROBLEMS_SHOWN])
        raise BackupVerificationError(f"备份校验失败，未写入任何文件：{shown}")
    raw_entries = report.manifest.get("files")
    if not isinstance(raw_entries, list):
        raise BackupVerificationError("备份清单缺少 files 列表，未写入任何文件")
    entries = [ManifestEntry.from_dict(item) for item in raw_entries]
    target = Path(target_root).expanduser()
    created_target = False
    if target.is_symlink():
        raise BackupError("恢复目标不能是符号链接")
    if target.exists():
        if not target.is_dir():
            raise ValueError(f"恢复目标必须是目录：{target}")
        if any(target.iterdir()) and not overwrite:
            raise FileExistsError(f"恢复目标非空：{target}（如需覆盖请显式 overwrite=True）")
    else:
        target.mkdir(parents=True)
        created_target = True
    written: list[Path] = []
    created_dirs: list[Path] = []
    total_size = 0
    try:
        with zipfile.ZipFile(zip_path) as archive:
            for entry in entries:
                safe = normalize_member_name(entry.path)
                if safe is None:
                    raise BackupVerificationError(f"不安全的成员路径：{entry.path!r}")
                destination = _ensure_parent_dirs(target, safe, created_dirs)
                if destination.is_symlink():
                    raise BackupError(f"拒绝覆盖符号链接：{destination}")
                data = _read_member(archive, entry)
                atomic_write_bytes(destination, data, mode=0o600, create_parents=True)
                with suppress(OSError):
                    destination.chmod(entry.mode & 0o777)
                written.append(destination)
                total_size += len(data)
    except BaseException:
        _rollback(written, created_dirs, created_target, target)
        raise
    return RestoreReport(
        target=target,
        restored=[entry.path for entry in entries],
        file_count=len(written),
        total_size=total_size,
        manifest=report.manifest,
    )
