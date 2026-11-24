"""Durable DeepSeek Files upload index.

The index maps ``(endpoint/credential scope, variant id)`` to a provider
``file_id`` so the same image (and the same request transformation) uploads
once per user, across processes. It is a small JSON file protected by an
exclusive lock file and replaced atomically; a corrupt or unreadable index is
treated as empty rather than blocking requests.

The scope digest hashes the configured Files root and the credential headers.
The digest is not reversible in practice and the index never stores or logs
header values.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from atlas.models.files_api import files_api_root

INDEX_FORMAT_VERSION = 1
_LOCK_STALE_SECONDS = 30.0
_LOCK_TIMEOUT_SECONDS = 10.0
_ATTACHMENT_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_SCOPE = re.compile(r"^[0-9a-f]{64}$")


class UploadIndexError(Exception):
    """The local index could not be locked or written."""


class InvalidUploadIndexError(ValueError):
    """A stored index row does not match the durable format."""


@dataclass(frozen=True)
class UploadRecord:
    """One durable remote upload mapping. Unix times are milliseconds."""

    scope: str
    attachment_id: str
    variant_id: str
    file_id: str
    bytes: int
    created_at: int
    expires_at: int


@dataclass(frozen=True)
class UploadIndexCommit:
    """Commit outcome when another process already published a reusable upload."""

    record: UploadRecord
    accepted: bool


def default_index_path() -> Path:
    """User-level durable index path (``ATLAS_HOME/llm-deepseek/files-v1.json``)."""
    from atlas.engine.atlas_constants import get_atlas_home

    return get_atlas_home() / "llm-deepseek" / "files-v1.json"


def file_scope(base_url: str, headers: dict[str, str]) -> str:
    """Derive a non-secret stable namespace from the endpoint and credential headers."""
    digest = hashlib.sha256()
    digest.update(files_api_root(base_url).rstrip("/").encode("utf-8"))
    digest.update(b"\0")
    digest.update(json.dumps(sorted((str(k), str(v)) for k, v in headers.items()),
                             ensure_ascii=False).encode("utf-8"))
    return digest.hexdigest()


def _parse_record(value: Any) -> UploadRecord:
    if not isinstance(value, dict):
        raise InvalidUploadIndexError("upload index contains a non-object record")
    scope = value.get("scope")
    attachment_id = value.get("attachment_id")
    variant_id = value.get("variant_id")
    file_id = value.get("file_id")
    size = value.get("bytes")
    created_at = value.get("created_at")
    expires_at = value.get("expires_at")
    if (not isinstance(scope, str) or not _SCOPE.match(scope)
            or not isinstance(attachment_id, str) or not _ATTACHMENT_ID.match(attachment_id)
            or not isinstance(variant_id, str) or not _ATTACHMENT_ID.match(variant_id)
            or not isinstance(file_id, str) or not file_id
            or not _safe_int(size) or not _safe_int(created_at) or not _safe_int(expires_at)):
        raise InvalidUploadIndexError("upload index contains an invalid record")
    return UploadRecord(
        scope=scope,
        attachment_id=attachment_id,
        variant_id=variant_id,
        file_id=file_id,
        bytes=int(size),
        created_at=int(created_at),
        expires_at=int(expires_at),
    )


def _safe_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_index(text: str) -> list[UploadRecord]:
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidUploadIndexError("upload index is not valid JSON") from exc
    if not isinstance(value, dict):
        raise InvalidUploadIndexError("upload index is not an object")
    if (value.get("format_version") != INDEX_FORMAT_VERSION
            or not isinstance(value.get("records"), list)):
        raise InvalidUploadIndexError("unsupported upload index format")
    records = [_parse_record(item) for item in value["records"]]
    keys = set()
    for record in records:
        key = f"{record.scope}\0{record.variant_id}"
        if key in keys:
            raise InvalidUploadIndexError("upload index contains duplicate mappings")
        keys.add(key)
    return records


def _reusable(record: UploadRecord, now_ms: int, refresh_margin_ms: int) -> bool:
    return record.expires_at - now_ms > refresh_margin_ms


@contextmanager
def _exclusive_lock(path: Path, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Cross-process lock based on an exclusive lock file.

    ``os.replace`` keeps writes atomic; the lock serializes read-modify-write
    cycles between processes. A lock older than ``_LOCK_STALE_SECONDS`` is
    treated as abandoned after a crash.
    """
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while fd is None:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
            except OSError:
                age = _LOCK_STALE_SECONDS + 1
            if age > _LOCK_STALE_SECONDS:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise UploadIndexError("timed out waiting for the DeepSeek upload index lock")
            time.sleep(0.01)
        except OSError as exc:
            raise UploadIndexError("cannot create the DeepSeek upload index lock") from exc
    try:
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        yield
    finally:
        try:
            os.close(fd)
        finally:
            try:
                lock_path.unlink()
            except OSError:
                pass


class UploadIndex:
    """Atomic local index shared by every Atlas session in this user home."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else default_index_path()

    def _load(self) -> list[UploadRecord]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except OSError:
            return []
        try:
            return _parse_index(text)
        except InvalidUploadIndexError:
            # A corrupt index is self-healing: the next commit rewrites it.
            return []

    def _save(self, records: list[UploadRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "format_version": INDEX_FORMAT_VERSION,
            "records": [asdict(record) for record in records],
        }
        temporary = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp",
        )
        try:
            temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(temporary, 0o600)
            except OSError:
                pass
            os.replace(temporary, self.path)
        finally:
            try:
                temporary.unlink()
            except OSError:
                pass

    def get(
        self,
        scope: str,
        variant_id: str,
        now_ms: int,
        refresh_margin_ms: int,
    ) -> UploadRecord | None:
        """Read one reusable mapping with enough lifetime remaining."""
        for record in self._load():
            if record.scope == scope and record.variant_id == variant_id:
                return record if _reusable(record, now_ms, refresh_margin_ms) else None
        return None

    def commit(
        self,
        candidate: UploadRecord,
        now_ms: int,
        refresh_margin_ms: int,
    ) -> UploadIndexCommit:
        """Publish a completed upload unless another process already published one."""
        with _exclusive_lock(self.path):
            records = self._load()
            existing = next((
                record for record in records
                if record.scope == candidate.scope
                and record.variant_id == candidate.variant_id
                and _reusable(record, now_ms, refresh_margin_ms)
            ), None)
            if existing is not None:
                return UploadIndexCommit(record=existing, accepted=False)
            kept = [
                record for record in records
                if _reusable(record, now_ms, refresh_margin_ms)
                and not (
                    record.scope == candidate.scope
                    and record.variant_id == candidate.variant_id
                )
            ]
            kept.append(candidate)
            self._save(kept)
            return UploadIndexCommit(record=candidate, accepted=True)

    def remove(self, scope: str, generations: list[dict[str, str]]) -> None:
        """Remove exact mappings in one locked rewrite without touching successors."""
        invalidated = {(item["variant_id"], item["file_id"]) for item in generations}
        with _exclusive_lock(self.path):
            records = self._load()
            kept = [
                record for record in records
                if not (record.scope == scope
                        and (record.variant_id, record.file_id) in invalidated)
            ]
            if len(kept) != len(records):
                self._save(kept)

    def clear(self, scope: str) -> None:
        """Remove every local mapping for one remote namespace."""
        with _exclusive_lock(self.path):
            records = self._load()
            kept = [record for record in records if record.scope != scope]
            if len(kept) != len(records):
                self._save(kept)
