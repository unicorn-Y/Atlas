"""原子备份、只读校验与安全恢复。

* :func:`atlas.backup.create.create_backup` — SQLite 一致快照 + 清单 + 原子 ZIP
* :func:`atlas.backup.verify.verify_backup` — 只读校验（哈希/路径/重复名）
* :func:`atlas.backup.restore.restore_backup` — 校验通过后才写入目标目录

导入本包不读写磁盘，也不解析任何运行时路径。
"""

from __future__ import annotations

from atlas.backup._common import (
    BackupError,
    BackupVerificationError,
    BackupVerifyReport,
    ManifestEntry,
)
from atlas.backup.create import BackupReport, create_backup
from atlas.backup.restore import RestoreReport, restore_backup
from atlas.backup.verify import verify_backup

__all__ = [
    "BackupError",
    "BackupReport",
    "BackupVerificationError",
    "BackupVerifyReport",
    "ManifestEntry",
    "RestoreReport",
    "create_backup",
    "restore_backup",
    "verify_backup",
]
