"""多 Profile 隔离存储。

每个 Profile 独占 ``<root>/<name>/``，其数据根为 ``<root>/<name>/home``：
``home/state.db`` 保存会话转录，``home/data/atlas.db`` 保存记忆库，
``home/config/`` 保存配置。身份/描述/模型信息写在 ``profile.json``（原子替换），
活动指针写在 ``<root>/active_profile``（原子替换）。

删除 Profile 只会把目录移动到 ``<root>/.deleted/<name>-<时间戳>``，绝不递归删除。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

__all__ = [
    "ProfileCorruptError",
    "ProfileExistsError",
    "ProfileNotFoundError",
    "ProfilePaths",
    "ProfileRecord",
    "ProfileStore",
    "normalize_profile_name",
    "validate_profile_name",
]

_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_RESERVED_NAMES = frozenset(
    {
        "default",
        "profiles",
        "home",
        "data",
        "config",
        "engine",
        "tmp",
        "temp",
        "test",
        "root",
        "sudo",
    }
    | {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)
_NAME_RULE = "小写字母、数字、'-' 或 '_'，以字母或数字开头，最长 64 个字符"
_IDENTITY_FILE = "profile.json"
_ACTIVE_FILE = "active_profile"
_TRASH_DIR = ".deleted"
_IDENTITY_FORMAT = "atlas.profile.identity.v1"


class ProfileNotFoundError(FileNotFoundError):
    """指定名字的 Profile 不存在。"""


class ProfileExistsError(FileExistsError):
    """指定名字的 Profile 已存在。"""


class ProfileCorruptError(ValueError):
    """Profile 身份文件存在但无法解析；调用方必须显式修复。"""


def normalize_profile_name(name: str) -> str:
    """归一化 Profile 名（去空白、转小写）。"""
    if not isinstance(name, str):
        raise ValueError(f"Profile 名必须是字符串，收到 {type(name).__name__}")
    stripped = name.strip()
    if not stripped:
        raise ValueError("Profile 名不能为空")
    return stripped.lower()


def validate_profile_name(name: str) -> None:
    """校验已归一化的 Profile 名；不合法或保留名抛 :class:`ValueError`。"""
    if not isinstance(name, str) or not _PROFILE_ID_RE.fullmatch(name):
        raise ValueError(f"非法的 Profile 名 {name!r}：请使用{_NAME_RULE}")
    if name in _RESERVED_NAMES:
        raise ValueError(f"Profile 名 {name!r} 为保留名，请换一个名字")


@dataclass(frozen=True, slots=True)
class ProfilePaths:
    """一个 Profile 的磁盘布局。"""

    name: str
    profile_dir: Path
    home: Path
    state_db: Path
    memory_db: Path
    config_path: Path
    identity_path: Path

    def as_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "profile_dir": str(self.profile_dir),
            "home": str(self.home),
            "state_db": str(self.state_db),
            "memory_db": str(self.memory_db),
            "config_path": str(self.config_path),
            "identity_path": str(self.identity_path),
        }


@dataclass(frozen=True, slots=True)
class ProfileRecord:
    """一个 Profile 的身份与模型信息。"""

    name: str
    display_name: str
    description: str
    provider: str
    model: str
    created_at: float
    updated_at: float
    paths: ProfilePaths
    model_config: dict[str, Any] = field(default_factory=dict)

    @property
    def profile_dir(self) -> Path:
        return self.paths.profile_dir

    @property
    def home(self) -> Path:
        return self.paths.home

    @property
    def state_db(self) -> Path:
        return self.paths.state_db

    @property
    def memory_db(self) -> Path:
        return self.paths.memory_db

    @property
    def config_path(self) -> Path:
        return self.paths.config_path

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "provider": self.provider,
            "model": self.model,
            "model_config": dict(self.model_config),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _utc_stamp() -> str:
    return datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")


class ProfileStore:
    """``<root>/<name>/home`` 布局下的 Profile 管理。"""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser()

    @classmethod
    def for_atlas_home(cls, atlas_home: str | Path) -> ProfileStore:
        """从 Atlas 主目录构造（Profile 根为 ``<atlas-home>/profiles``）。"""
        return cls(Path(atlas_home).expanduser() / "profiles")

    # ------------------------------------------------------------------ 路径

    def paths(self, name: str) -> ProfilePaths:
        """``paths_for`` 的短别名。"""
        return self.paths_for(name)

    def paths_for(self, name: str) -> ProfilePaths:
        """解析一个合法名字的路径（不要求 Profile 已存在）。"""
        canonical = normalize_profile_name(name)
        validate_profile_name(canonical)
        profile_dir = self.root / canonical
        home = profile_dir / "home"
        return ProfilePaths(
            name=canonical,
            profile_dir=profile_dir,
            home=home,
            state_db=home / "state.db",
            memory_db=home / "data" / "atlas.db",
            config_path=home / "config" / "atlas.toml",
            identity_path=profile_dir / _IDENTITY_FILE,
        )

    @property
    def active_path(self) -> Path:
        return self.root / _ACTIVE_FILE

    # ------------------------------------------------------------------ 创建/读取

    def create(
        self,
        name: str,
        *,
        display_name: str = "",
        description: str = "",
        provider: str = "",
        model: str = "",
        model_config: dict[str, Any] | None = None,
    ) -> ProfileRecord:
        """创建一个隔离的 Profile（同名已存在时抛 :class:`ProfileExistsError`）。"""
        paths = self.paths_for(name)
        if paths.profile_dir.exists():
            raise ProfileExistsError(f"Profile 已存在：{paths.name}")
        self.root.mkdir(parents=True, exist_ok=True)
        staging = self.root / f".{paths.name}.creating-{uuid.uuid4().hex[:8]}"
        try:
            (staging / "home" / "data").mkdir(parents=True)
            (staging / "home" / "config").mkdir(parents=True)
            now = time.time()
            identity = {
                "format": _IDENTITY_FORMAT,
                "name": paths.name,
                "display_name": str(display_name or "").strip(),
                "description": str(description or "").strip(),
                "provider": str(provider or "").strip(),
                "model": str(model or "").strip(),
                "model_config": dict(model_config or {}),
                "created_at": now,
                "updated_at": now,
            }
            atomic_write_text(
                staging / _IDENTITY_FILE,
                json.dumps(identity, ensure_ascii=False, indent=2) + "\n",
                mode=0o600,
                create_parents=True,
            )
            os.replace(staging, paths.profile_dir)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return self.get(paths.name)

    def get(self, name: str) -> ProfileRecord:
        """按名字读取 Profile；不存在抛 :class:`ProfileNotFoundError`。"""
        paths = self.paths_for(name)
        if not paths.profile_dir.is_dir() or not paths.identity_path.is_file():
            raise ProfileNotFoundError(f"Profile 不存在：{paths.name}")
        try:
            raw = json.loads(paths.identity_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProfileCorruptError(f"Profile 身份文件损坏：{paths.identity_path}") from exc
        if not isinstance(raw, dict):
            raise ProfileCorruptError(f"Profile 身份文件格式非法：{paths.identity_path}")
        model_config = raw.get("model_config")
        try:
            created_at = float(raw.get("created_at") or 0.0)
            updated_at = float(raw.get("updated_at") or 0.0)
        except (TypeError, ValueError) as exc:
            raise ProfileCorruptError(f"Profile 身份文件时间戳非法：{paths.identity_path}") from exc
        return ProfileRecord(
            name=paths.name,
            display_name=str(raw.get("display_name") or ""),
            description=str(raw.get("description") or ""),
            provider=str(raw.get("provider") or ""),
            model=str(raw.get("model") or ""),
            created_at=created_at,
            updated_at=updated_at,
            paths=paths,
            model_config=dict(model_config) if isinstance(model_config, dict) else {},
        )

    def list(self) -> list[ProfileRecord]:
        """列出全部有效 Profile（按名字排序）；忽略隐藏目录与无身份文件的目录。"""
        if not self.root.is_dir():
            return []
        records: list[ProfileRecord] = []
        for entry in sorted(self.root.iterdir(), key=lambda item: item.name):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if not _PROFILE_ID_RE.fullmatch(entry.name):
                continue
            if not (entry / _IDENTITY_FILE).is_file():
                continue
            records.append(self.get(entry.name))
        return records

    # ------------------------------------------------------------------ 活动指针

    def set_active(self, name: str) -> str:
        """把 Profile 设为活动 Profile（原子写入活动指针）。"""
        record = self.get(name)
        self.root.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.active_path, record.name + "\n", mode=0o600, create_parents=True)
        return record.name

    def get_active(self) -> str | None:
        """读取活动 Profile 名；指针缺失/非法/指向已删除 Profile 时返回 None。"""
        try:
            name = self.active_path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not name:
            return None
        try:
            canonical = normalize_profile_name(name)
            validate_profile_name(canonical)
        except ValueError:
            return None
        if not (self.root / canonical / _IDENTITY_FILE).is_file():
            return None
        return canonical

    def clear_active(self) -> None:
        """清空活动指针。"""
        atomic_write_text(self.active_path, "", mode=0o600, create_parents=True)

    # ------------------------------------------------------------------ 删除

    def delete(self, name: str) -> Path:
        """删除一个 Profile：移动到 ``.deleted`` 回收目录，返回回收路径。"""
        record = self.get(name)
        profile_dir = record.paths.profile_dir
        if self.get_active() == record.name:
            self.clear_active()
        trash_root = self.root / _TRASH_DIR
        trash_root.mkdir(parents=True, exist_ok=True)
        target = trash_root / f"{record.name}-{_utc_stamp()}"
        counter = 1
        while target.exists():
            target = trash_root / f"{record.name}-{_utc_stamp()}-{counter}"
            counter += 1
        os.replace(profile_dir, target)
        return target
