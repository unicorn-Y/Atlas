"""多 Profile 隔离与脱敏导出。

* :class:`atlas.profiles.store.ProfileStore` — 创建/列出/切换/删除 Profile
* :func:`atlas.profiles.export.export_profile_bundle` — 生成脱敏 JSON bundle

导入本包不读写磁盘、不解析 Atlas 主目录；默认路径只在调用导出时惰性解析。
"""

from __future__ import annotations

from atlas.profiles.export import (
    export_profile_bundle,
    import_profile_bundle,
    write_profile_bundle,
)
from atlas.profiles.store import (
    ProfileCorruptError,
    ProfileExistsError,
    ProfileNotFoundError,
    ProfilePaths,
    ProfileRecord,
    ProfileStore,
    normalize_profile_name,
    validate_profile_name,
)

__all__ = [
    "ProfileCorruptError",
    "ProfileExistsError",
    "ProfileNotFoundError",
    "ProfilePaths",
    "ProfileRecord",
    "ProfileStore",
    "export_profile_bundle",
    "import_profile_bundle",
    "normalize_profile_name",
    "validate_profile_name",
    "write_profile_bundle",
]
