"""备份 ZIP 的只读校验：清单、成员哈希、路径安全与重复名。

校验从不解压到磁盘：只打开成员流式计算 SHA-256。任何篡改、遍历路径、
重复成员或大小不符都返回 ``ok=False`` 并在 ``problems`` 中说明。
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

from atlas.backup._common import (
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    MAX_MEMBERS,
    BackupVerifyReport,
    ManifestEntry,
    normalize_member_name,
)

__all__ = ["verify_backup"]

_HASH_CHUNK = 1024 * 1024
_MAX_PROBLEMS = 40


def _report(
    problems: list[str],
    file_count: int = 0,
    total_size: int = 0,
    manifest: dict[str, Any] | None = None,
) -> BackupVerifyReport:
    unique = list(dict.fromkeys(problems))
    if len(unique) > _MAX_PROBLEMS:
        dropped = len(unique) - _MAX_PROBLEMS
        unique = unique[:_MAX_PROBLEMS] + [f"（另有 {dropped} 个问题未列出）"]
    return BackupVerifyReport(
        ok=not unique,
        problems=unique,
        file_count=file_count,
        total_size=total_size,
        manifest=manifest,
    )


def _parse_manifest(payload: bytes, problems: list[str]) -> dict[str, Any] | None:
    try:
        manifest = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        problems.append(f"备份清单无法解析：{exc}")
        return None
    if not isinstance(manifest, dict):
        problems.append("备份清单根节点必须是 JSON 对象")
        return None
    if not isinstance(manifest.get("files"), list):
        problems.append("备份清单缺少 files 列表")
        return None
    return manifest


def verify_backup(zip_path: str | Path) -> BackupVerifyReport:
    """只读校验一个备份 ZIP；不创建任何文件，也不解压成员。"""
    path = Path(zip_path).expanduser()
    if not path.is_file():
        return _report([f"备份文件不存在：{path}"])
    problems: list[str] = []
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError) as exc:
        return _report([f"无法打开 ZIP：{exc}"])
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_MEMBERS:
            return _report([f"归档成员过多（{len(infos)} > {MAX_MEMBERS}）"])
        raw_names = [info.filename for info in infos]
        if raw_names.count(MANIFEST_NAME) != 1:
            return _report(["归档必须且只能包含一个 manifest.json"])
        safe_members: dict[str, zipfile.ZipInfo] = {}
        seen: dict[str, str] = {}
        for info in infos:
            safe = normalize_member_name(info.filename)
            if safe is None:
                problems.append(f"归档包含不安全成员名：{info.filename!r}")
                continue
            folded = safe.casefold()
            if folded in seen:
                problems.append(f"归档包含重复成员名：{safe!r}")
                continue
            seen[folded] = safe
            safe_members[safe] = info
        manifest_info = safe_members.get(MANIFEST_NAME)
        manifest: dict[str, Any] | None = None
        if manifest_info is not None:
            if manifest_info.file_size > MAX_MANIFEST_BYTES:
                problems.append("备份清单过大")
            else:
                try:
                    manifest = _parse_manifest(archive.read(manifest_info), problems)
                except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                    problems.append(f"读取备份清单失败：{exc}")
        entries: list[ManifestEntry] = []
        raw_entries = manifest.get("files") if manifest is not None else None
        if isinstance(raw_entries, list):
            for index, raw in enumerate(raw_entries):
                try:
                    entries.append(ManifestEntry.from_dict(raw))
                except ValueError as exc:
                    problems.append(f"清单条目 #{index} 非法：{exc}")
        if manifest is not None:
            declared_count = manifest.get("file_count")
            if isinstance(declared_count, int) and not isinstance(declared_count, bool):
                if declared_count != len(entries):
                    problems.append(
                        f"清单 file_count 不符：声明 {declared_count}，实际 {len(entries)}"
                    )
            declared_size = manifest.get("total_size")
            if isinstance(declared_size, int) and not isinstance(declared_size, bool):
                actual_size = sum(entry.size for entry in entries)
                if declared_size != actual_size:
                    problems.append(
                        f"清单 total_size 不符：声明 {declared_size}，实际 {actual_size}"
                    )
        entry_paths: dict[str, ManifestEntry] = {}
        for entry in entries:
            folded = entry.path.casefold()
            if folded in entry_paths:
                problems.append(f"清单包含重复路径：{entry.path}")
                continue
            entry_paths[folded] = entry
        listed = {entry.path for entry in entry_paths.values()}
        members = set(safe_members) - {MANIFEST_NAME}
        for missing in sorted(listed - members):
            problems.append(f"清单条目缺少归档成员：{missing}")
        for extra in sorted(members - listed):
            problems.append(f"归档包含清单外的成员：{extra}")
        total_size = 0
        for entry in entry_paths.values():
            info = safe_members.get(entry.path)
            if info is None:
                continue
            total_size += entry.size
            digest = hashlib.sha256()
            written = 0
            try:
                with archive.open(info) as handle:
                    while chunk := handle.read(_HASH_CHUNK):
                        digest.update(chunk)
                        written += len(chunk)
            except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
                problems.append(f"读取成员 {entry.path} 失败：{exc}")
                continue
            if written != entry.size:
                problems.append(
                    f"成员大小不符：{entry.path}（清单 {entry.size}，实际 {written}）"
                )
            if digest.hexdigest() != entry.sha256:
                problems.append(f"成员哈希不符：{entry.path}")
    return _report(problems, len(entry_paths), total_size, manifest)
