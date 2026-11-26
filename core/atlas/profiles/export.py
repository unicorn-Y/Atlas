"""Profile 的脱敏导出。

导出以一个 JSON 可序列化的 bundle 为单位，包含身份/模型元数据、配置文本与记忆
文本文件；内容逐层经过 ``redact_structured`` / ``redact_for_egress``。凭据目录、
vault、``.env``、私钥与数据库二进制一律排除（数据库只保留文件名/大小/哈希元数据）。

清洗完成后还会用 :func:`assert_no_secret_literals` 复核；任何残留的 API key
字面量都会让导出被拒绝，而不是带着明文返回。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text
from atlas.backup._common import normalize_member_name
from atlas.profiles.store import (
    ProfileExistsError,
    ProfileRecord,
    ProfileStore,
    normalize_profile_name,
)
from atlas.sessions.portability_io._redaction import (
    assert_no_secret_literals,
    scrub_payload,
    scrub_text,
)

__all__ = ["export_profile_bundle", "import_profile_bundle", "write_profile_bundle"]

_FORMAT = "atlas.profile.bundle.v1"
_MAX_FILE_BYTES = 2 * 1024 * 1024
_TEXT_SUFFIXES = frozenset(
    {
        ".md",
        ".txt",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".py",
        ".sh",
        ".bash",
        ".csv",
        ".xml",
        ".html",
    }
)
_EXCLUDED_DIRS = frozenset(
    {
        "credentials",
        "credential",
        "vault",
        "secrets",
        "secret",
        "tokens",
        "auth",
        ".ssh",
        ".gnupg",
        ".aws",
        ".azure",
        ".deleted",
    }
)
_EXCLUDED_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".env.production",
        "auth.json",
        "credentials.json",
        "vault.json",
        "secrets.json",
        "token.json",
        "tokens.json",
        "gateway-connections.json",
        "gateway-connection-tokens.json",
        "id_rsa",
        "id_ed25519",
    }
)
_CREDENTIAL_SUFFIXES = frozenset(
    {".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".kdbx"}
)
_DATABASE_SUFFIXES = frozenset({".db", ".db-wal", ".db-shm", ".db-journal", ".sqlite", ".sqlite3"})
_RUNTIME_TOKENS = ("-wal", "-shm", "-journal", ".lock", ".pid", ".sock", ".tmp", ".partial")
_EXCLUDED_ROOTS = ("config", "data", "memories")


def _default_store() -> ProfileStore:
    from atlas.engine.atlas_constants import get_atlas_home

    return ProfileStore.for_atlas_home(get_atlas_home())


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_path(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _exclusion_reason(relative: str, path: Path) -> str | None:
    """返回排除原因；``None`` 表示可以尝试导出。"""
    parts = [part.casefold() for part in Path(relative).parts]
    if any(part in _EXCLUDED_DIRS for part in parts[:-1]):
        return "credentials"
    name = path.name.casefold()
    if name in _EXCLUDED_NAMES or any(
        name.endswith(suffix) for suffix in _CREDENTIAL_SUFFIXES
    ):
        return "credentials"
    if any(name.endswith(suffix) for suffix in _DATABASE_SUFFIXES):
        return "database"
    if any(name.endswith(token) for token in _RUNTIME_TOKENS):
        return "runtime-state"
    try:
        if path.is_symlink() or not path.is_file():
            return "not-regular-file"
    except OSError:
        return "unreadable"
    return None


def _scrub_file(path: Path, relative: str) -> tuple[dict[str, Any], int]:
    """读取一个文本文件并脱敏；返回 ``(文件条目, 变化叶子数)``。"""
    try:
        size = path.stat().st_size
    except OSError:
        return {"path": relative, "included": False, "reason": "unreadable"}, 0
    if size > _MAX_FILE_BYTES:
        return {
            "path": relative,
            "size": size,
            "included": False,
            "reason": "too-large",
        }, 0
    suffix = path.suffix.casefold()
    if suffix and suffix not in _TEXT_SUFFIXES:
        return {
            "path": relative,
            "size": size,
            "included": False,
            "reason": "binary",
        }, 0
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (UnicodeDecodeError, OSError):
        return {
            "path": relative,
            "size": size,
            "included": False,
            "reason": "unreadable",
        }, 0
    if suffix == ".json":
        try:
            parsed = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError):
            cleaned, changes = scrub_text(raw_text)
        else:
            cleaned_payload, changes = scrub_payload(parsed)
            cleaned = json.dumps(cleaned_payload, ensure_ascii=False, indent=2) + "\n"
    else:
        cleaned, changes = scrub_text(raw_text)
    return {
        "path": relative,
        "size": len(cleaned.encode("utf-8")),
        "sha256": _sha256_bytes(cleaned.encode("utf-8")),
        "included": True,
        "content": cleaned,
    }, changes


def _collect_files(record: ProfileRecord) -> tuple[list[dict[str, Any]], list[dict[str, str]], int]:
    files: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    redacted_fields = 0
    home = record.paths.home
    for root_name in _EXCLUDED_ROOTS:
        root = home / root_name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*"), key=lambda item: item.as_posix()):
            if path.is_dir():
                continue
            relative = path.relative_to(home).as_posix()
            safe_relative, path_changes = scrub_text(relative)
            redacted_fields += path_changes
            reason = _exclusion_reason(relative, path)
            if reason == "database":
                try:
                    size = path.stat().st_size
                    digest = _sha256_path(path)
                except OSError:
                    excluded.append({"path": safe_relative, "reason": "unreadable"})
                    continue
                files.append(
                    {
                        "path": safe_relative,
                        "size": size,
                        "sha256": digest,
                        "included": False,
                        "reason": "database",
                    }
                )
                continue
            if reason is not None:
                excluded.append({"path": safe_relative, "reason": reason})
                continue
            entry, changes = _scrub_file(path, safe_relative)
            redacted_fields += changes
            files.append(entry)
    files.sort(key=lambda item: str(item.get("path") or ""))
    return files, excluded, redacted_fields


def export_profile_bundle(
    name: str,
    *,
    root: str | Path | None = None,
    store: ProfileStore | None = None,
) -> dict[str, Any]:
    """导出一个 Profile 的脱敏 JSON bundle。

    清洗后仍有密钥字面量时抛 :class:`atlas.sessions.portability_io._redaction.SecretLiteralError`。
    """
    if root is not None and store is not None:
        raise ValueError("root 与 store 只能提供一个")
    profile_store = store or (ProfileStore(root) if root is not None else _default_store())
    record = profile_store.get(name)
    files, excluded, redacted_fields = _collect_files(record)
    metadata, metadata_changes = scrub_payload(record.as_dict())
    redacted_fields += metadata_changes
    safe_home, home_changes = scrub_text(str(record.paths.home))
    redacted_fields += home_changes
    bundle: dict[str, Any] = {
        "format": _FORMAT,
        "exported_at": datetime.now(tz=UTC).isoformat().replace("+00:00", "Z"),
        "profile": metadata,
        "source_home": safe_home,
        "files": files,
        "manifest": {
            "file_count": len(files),
            "included_count": sum(1 for item in files if item.get("included")),
            "metadata_only_count": sum(1 for item in files if not item.get("included")),
            "excluded_count": len(excluded),
            "excluded": excluded,
            "redacted_fields": redacted_fields,
            "redactions": redacted_fields,
            "secret_literals": 0,
        },
    }
    assert_no_secret_literals(bundle, origin=f"Profile {record.name} 导出")
    return bundle


def write_profile_bundle(
    bundle: dict[str, Any],
    output_path: str | Path,
    *,
    overwrite: bool = False,
) -> Path:
    """把 bundle 原子写入文件；默认拒绝覆盖已有文件。"""
    target = Path(output_path).expanduser()
    if target.exists() and not overwrite:
        raise FileExistsError(f"导出文件已存在：{target}（如需覆盖请显式 overwrite=True）")
    assert_no_secret_literals(bundle, origin="Profile 导出文件")
    document = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(target, document, mode=0o600, create_parents=True)
    return target


def import_profile_bundle(
    bundle: dict[str, Any],
    *,
    root: str | Path | None = None,
    store: ProfileStore | None = None,
    name: str | None = None,
    overwrite: bool = False,
) -> ProfileRecord:
    """把脱敏 bundle 导入成一个 Profile；默认拒绝覆盖已有 Profile。

    只写入 ``included`` 标记的文件，路径必须是安全的相对路径且落在该 Profile 的
    ``home`` 之内。``overwrite=True`` 才会覆盖同名 Profile 的已有文件，但不会
    删除 bundle 之外的文件。
    """
    if not isinstance(bundle, dict) or bundle.get("format") != _FORMAT:
        raise ValueError("Profile bundle 格式不受支持")
    if root is not None and store is not None:
        raise ValueError("root 与 store 只能提供一个")
    assert_no_secret_literals(bundle, origin="Profile 导入内容")
    metadata = bundle.get("profile")
    if not isinstance(metadata, dict):
        raise ValueError("Profile bundle 缺少 profile 元数据")
    raw_name = name or metadata.get("name")
    if not isinstance(raw_name, str):
        raise ValueError("Profile bundle 缺少有效的 Profile 名")
    canonical = normalize_profile_name(raw_name)
    profile_store = store or (ProfileStore(root) if root is not None else _default_store())
    exists = (profile_store.root / canonical).exists()
    if exists and not overwrite:
        raise ProfileExistsError(
            f"Profile 已存在：{canonical}（导入不会静默覆盖，请显式 overwrite=True）"
        )
    if exists:
        record = profile_store.get(canonical)
    else:
        record = profile_store.create(
            canonical,
            display_name=str(metadata.get("display_name") or ""),
            description=str(metadata.get("description") or ""),
            provider=str(metadata.get("provider") or ""),
            model=str(metadata.get("model") or ""),
            model_config=(
                metadata.get("model_config")
                if isinstance(metadata.get("model_config"), dict)
                else None
            ),
        )
    files = bundle.get("files")
    if not isinstance(files, list):
        raise ValueError("Profile bundle 缺少 files 列表")
    home = record.paths.home.resolve()
    for index, entry in enumerate(files):
        if not isinstance(entry, dict) or not entry.get("included"):
            continue
        safe = normalize_member_name(entry.get("path"))
        if safe is None:
            raise ValueError(f"Profile bundle 条目 #{index} 路径不安全")
        content = entry.get("content")
        if not isinstance(content, str):
            raise ValueError(f"Profile bundle 条目 #{index} 缺少文本内容")
        destination = record.paths.home.joinpath(*safe.split("/"))
        if not destination.resolve(strict=False).is_relative_to(home):
            raise ValueError(f"Profile bundle 条目 #{index} 越出 Profile 目录")
        if destination.is_symlink():
            raise ValueError(f"拒绝覆盖符号链接：{destination}")
        atomic_write_text(destination, content, mode=0o600, create_parents=True)
    return profile_store.get(canonical)
