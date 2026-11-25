"""原子备份/校验/恢复共用的清单类型与归档成员名校验。

归档只认规范化后的 POSIX 相对路径：绝对路径、盘符、反斜杠、``..``、空段与
重复名都会被拒绝；校验只读取 ZIP，不解压。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "BackupError",
    "BackupVerificationError",
    "BackupVerifyReport",
    "FORMAT",
    "MANIFEST_NAME",
    "ManifestEntry",
    "normalize_member_name",
    "sha256_bytes",
    "sha256_file",
]

FORMAT = "atlas.backup.zip.v1"
MANIFEST_NAME = "manifest.json"
MAX_MEMBERS = 100_000
MAX_MANIFEST_BYTES = 8 * 1024 * 1024
_HASH_CHUNK = 1024 * 1024
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)


class BackupError(RuntimeError):
    """备份创建/恢复过程中的不可恢复错误。"""


class BackupVerificationError(ValueError):
    """备份校验失败；恢复必须拒绝且不写目标目录。"""


def normalize_member_name(name: object) -> str | None:
    """把归档成员名规范化；不安全的名字返回 ``None``。"""
    if not isinstance(name, str) or not name or "\x00" in name:
        return None
    if "\\" in name or name.startswith("/") or _DRIVE_RE.match(name):
        return None
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    for part in parts:
        if ":" in part or part.endswith((".", " ")):
            return None
        if part.split(".", 1)[0].casefold() in _WINDOWS_RESERVED:
            return None
    return "/".join(parts)


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True, slots=True)
class ManifestEntry:
    """清单中的一个文件。"""

    path: str
    size: int
    sha256: str
    mode: int = 0o600

    def as_dict(self) -> dict[str, Any]:
        return {"path": self.path, "size": self.size, "sha256": self.sha256, "mode": self.mode}

    @classmethod
    def from_dict(cls, raw: Any) -> ManifestEntry:
        if not isinstance(raw, dict):
            raise ValueError("清单条目必须是 JSON 对象")
        safe_path = normalize_member_name(raw.get("path"))
        if safe_path is None:
            raise ValueError(f"清单条目路径不安全：{raw.get('path')!r}")
        size = raw.get("size")
        digest = raw.get("sha256")
        mode = raw.get("mode", 0o600)
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"清单条目 {safe_path} 的 size 非法")
        if not isinstance(digest, str) or not _SHA_RE.fullmatch(digest):
            raise ValueError(f"清单条目 {safe_path} 的 sha256 非法")
        if not isinstance(mode, int) or isinstance(mode, bool) or mode < 0 or mode > 0o7777:
            raise ValueError(f"清单条目 {safe_path} 的 mode 非法")
        return cls(path=safe_path, size=size, sha256=digest, mode=mode)


@dataclass(frozen=True, slots=True)
class BackupVerifyReport:
    """一次只读校验的结论。"""

    ok: bool
    problems: list[str]
    file_count: int = 0
    total_size: int = 0
    manifest: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "problems": list(self.problems),
            "file_count": self.file_count,
            "total_size": self.total_size,
            "manifest": self.manifest,
        }

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc

    @property
    def summary(self) -> str:
        if self.ok:
            return f"备份有效：{self.file_count} 个文件，共 {self.total_size} 字节"
        return "备份无效：" + "；".join(self.problems[:5])
