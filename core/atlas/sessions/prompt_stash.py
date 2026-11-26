"""跨进程持久化的提示词暂存夹。

状态保存在 ``<root>/prompt-stash.json``，每次变更都原子替换；相同内容按
SHA-256 去重，条目数与单条字符数都有上限。损坏的 JSON 不会被静默覆盖：
默认抛出 :class:`StashCorruptError`，显式 ``recover_corrupt=True`` 时先把坏文件
隔离成 ``.corrupt-<时间戳>`` 再以空暂存夹继续。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from atlas.atomic_io import atomic_write_text

__all__ = [
    "PromptStash",
    "StashCorruptError",
    "StashEntry",
    "StashLimitError",
]

_FILE_NAME = "prompt-stash.json"
_FORMAT_VERSION = 1
_MAX_TAGS = 16
_MAX_TAG_CHARS = 48


class StashCorruptError(ValueError):
    """暂存文件存在但不是合法的暂存文档；调用方必须先显式处理，不能被覆盖。"""


class StashLimitError(ValueError):
    """条目超出大小或数量上限。"""


@dataclass(frozen=True, slots=True)
class StashEntry:
    """一条暂存的提示词。"""

    id: str
    text: str
    tags: tuple[str, ...] = ()
    created_at: float = 0.0
    session_id: str | None = None
    content_sha256: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "tags": list(self.tags),
            "created_at": self.created_at,
            "session_id": self.session_id,
            "content_sha256": self.content_sha256,
        }

    @classmethod
    def from_dict(cls, raw: Any) -> StashEntry:
        if not isinstance(raw, dict):
            raise StashCorruptError("暂存条目必须是 JSON 对象")
        entry_id = raw.get("id")
        text = raw.get("text")
        created_at = raw.get("created_at")
        if not isinstance(entry_id, str) or not entry_id.strip():
            raise StashCorruptError("暂存条目缺少 id")
        if not isinstance(text, str) or not text.strip():
            raise StashCorruptError(f"暂存条目 {entry_id} 缺少文本")
        if not isinstance(created_at, (int, float)) or isinstance(created_at, bool):
            raise StashCorruptError(f"暂存条目 {entry_id} 的时间戳非法")
        raw_tags = raw.get("tags")
        tags = tuple(str(tag) for tag in raw_tags) if isinstance(raw_tags, list) else ()
        digest = raw.get("content_sha256")
        if not isinstance(digest, str) or not digest:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        session_id = raw.get("session_id")
        return cls(
            id=entry_id,
            text=text,
            tags=tags,
            created_at=float(created_at),
            session_id=session_id if isinstance(session_id, str) else None,
            content_sha256=digest,
        )


def _normalize_tags(tags: str | Iterable[str] | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    values = [tags] if isinstance(tags, str) else list(tags)
    cleaned: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text or text in cleaned:
            continue
        cleaned.append(text[:_MAX_TAG_CHARS])
    return tuple(cleaned[:_MAX_TAGS])


@dataclass
class PromptStash:
    """文件持久化的提示词暂存夹（同一进程内线程安全）。"""

    root: Path
    max_entries: int = 100
    max_entry_chars: int = 20_000
    max_total_bytes: int = 4 * 1024 * 1024
    recover_corrupt: bool = False
    recovered_from: Path | None = field(default=None, init=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    def __post_init__(self) -> None:
        self.root = Path(self.root).expanduser()
        self.max_entries = max(1, int(self.max_entries))
        self.max_entry_chars = max(1, int(self.max_entry_chars))
        self.max_total_bytes = max(1024, int(self.max_total_bytes))

    @property
    def path(self) -> Path:
        return self.root / _FILE_NAME

    # ------------------------------------------------------------------ 读写

    def _quarantine(self) -> Path:
        stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
        target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}")
        counter = 1
        while target.exists():
            target = self.path.with_name(f"{self.path.name}.corrupt-{stamp}-{counter}")
            counter += 1
        os.replace(self.path, target)
        return target

    def _load(self) -> list[StashEntry]:
        path = self.path
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return self._recover(exc)
        try:
            return self._entries_from_document(raw)
        except StashCorruptError as exc:
            return self._recover(exc)

    def _recover(self, exc: BaseException) -> list[StashEntry]:
        if not self.recover_corrupt:
            raise StashCorruptError(
                f"提示词暂存文件损坏：{self.path}（{type(exc).__name__}）。"
                "修复前不会覆盖已有内容；如需隔离坏文件请显式 recover_corrupt=True。"
            ) from exc
        self.recovered_from = self._quarantine()
        return []

    @staticmethod
    def _entries_from_document(raw: Any) -> list[StashEntry]:
        if not isinstance(raw, dict):
            raise StashCorruptError("暂存文件根节点必须是 JSON 对象")
        if int(raw.get("version") or 0) != _FORMAT_VERSION:
            raise StashCorruptError("暂存文件版本不受支持")
        raw_entries = raw.get("entries")
        if not isinstance(raw_entries, list):
            raise StashCorruptError("暂存文件缺少 entries 列表")
        entries = [StashEntry.from_dict(item) for item in raw_entries]
        entries.sort(key=lambda entry: (-entry.created_at, entry.id))
        return entries

    def _document(self, entries: list[StashEntry]) -> str:
        payload = {
            "version": _FORMAT_VERSION,
            "entries": [entry.as_dict() for entry in entries],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

    def _save(self, entries: list[StashEntry]) -> None:
        contents = self._document(entries)
        while len(contents.encode("utf-8")) > self.max_total_bytes and len(entries) > 1:
            entries = entries[:-1]
            contents = self._document(entries)
        if len(contents.encode("utf-8")) > self.max_total_bytes:
            raise StashLimitError(
                f"暂存夹总量超过 {self.max_total_bytes} 字节上限，无法写入"
            )
        atomic_write_text(self.path, contents, mode=0o600, create_parents=True)

    # ------------------------------------------------------------------ 公共 API

    def add(
        self,
        text: str,
        *,
        tags: str | Iterable[str] | None = None,
        session_id: str | None = None,
    ) -> StashEntry:
        """新增一条（相同内容按哈希去重，返回既有条目）。"""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("暂存的提示词不能为空")
        if len(text) > self.max_entry_chars:
            raise StashLimitError(
                f"单条提示词超过 {self.max_entry_chars} 字符上限"
            )
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        normalized_tags = _normalize_tags(tags)
        with self._lock:
            entries = self._load()
            existing = next(
                (entry for entry in entries if entry.content_sha256 == digest), None
            )
            if existing is not None:
                return existing
            entry = StashEntry(
                id=uuid.uuid4().hex,
                text=text,
                tags=normalized_tags,
                created_at=time.time(),
                session_id=str(session_id) if session_id else None,
                content_sha256=digest,
            )
            entries.insert(0, entry)
            entries = entries[: self.max_entries]
            self._save(entries)
            return entry

    def list(self) -> list[StashEntry]:
        """按时间倒序列出全部条目。"""
        with self._lock:
            return list(self._load())

    def get(self, entry_id: str) -> StashEntry | None:
        """按 id 取一条；不存在返回 None。"""
        wanted = str(entry_id or "").strip()
        if not wanted:
            return None
        with self._lock:
            return next((entry for entry in self._load() if entry.id == wanted), None)

    def delete(self, entry_id: str) -> bool:
        """删除一条；返回是否真的删除了。"""
        wanted = str(entry_id or "").strip()
        if not wanted:
            return False
        with self._lock:
            entries = self._load()
            kept = [entry for entry in entries if entry.id != wanted]
            if len(kept) == len(entries):
                return False
            self._save(kept)
            return True

    def search(self, query: str) -> list[StashEntry]:
        """在文本与标签中做大小写不敏感的子串搜索。"""
        needle = str(query or "").strip().casefold()
        with self._lock:
            entries = self._load()
        if not needle:
            return list(entries)
        return [
            entry
            for entry in entries
            if needle in entry.text.casefold()
            or any(needle in tag.casefold() for tag in entry.tags)
        ]

    def clear(self) -> None:
        """清空暂存夹（原子写入空文档）。"""
        with self._lock:
            self._save([])

    def __len__(self) -> int:
        with self._lock:
            return len(self._load())
