"""Chunked binary transfer for prompt attachments over a remote attachment lease.

The lease registry in :mod:`atlas.remote.attachments` answers *which workspace*
a remote consumer is mounted on, but it deliberately never carried bytes. This
module adds the missing transport: one transfer object per prompt attachment
(image/file/path or inline bytes) with a SHA-256 digest, size, MIME type,
filename and source workspace identity. Receivers pull chunks by index or push
chunks into a staging payload; the state machine is bounded and inspectable so
a dropped socket can resume from the last acknowledged chunk or be retried.

Everything here is process-local, exactly like the lease registry: an
attachment lease already dies with the server process, so its transfer queue
must not outlive it either.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import mimetypes
import os
import re
import secrets
import shutil
import stat
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_TRANSFER_BYTES = 64 * 1024 * 1024
DEFAULT_CHUNK_BYTES = 256 * 1024
MAX_CHUNK_BYTES = 1024 * 1024
MIN_CHUNK_BYTES = 4 * 1024
TRANSFER_TTL_SECONDS = 24 * 60 * 60

DIRECTIONS = frozenset({"pull", "push"})
STATUSES = frozenset({"pending", "transferring", "completed", "failed", "cancelled"})
ACTIVE_STATUSES = frozenset({"pending", "transferring"})
RETRYABLE_STATUSES = frozenset({"failed", "cancelled"})

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_MIME_RE = re.compile(r"[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*")
_DATA_URL_RE = re.compile(
    r"data:(?P<mime>[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*);base64,"
    r"(?P<data>[A-Za-z0-9+/]+={0,2})\Z",
    re.IGNORECASE,
)


class PromptAttachmentError(ValueError):
    """The transfer request is invalid."""


class PromptTransferNotFoundError(PromptAttachmentError):
    """The named transfer does not exist (or expired)."""


class PromptTransferConflictError(PromptAttachmentError):
    """The transfer exists but its state forbids this operation."""


class PromptTransferForbiddenError(PromptAttachmentError):
    """The caller does not own the transfer."""


class PromptTransferTooLargeError(PromptAttachmentError):
    """The attachment or one chunk exceeds its size ceiling."""


def _now(clock: Callable[[], float]) -> float:
    return float(clock())


def _clean_direction(value: Any) -> str:
    text = str(value or "pull").strip().lower()
    if text not in DIRECTIONS:
        raise PromptAttachmentError("direction 必须是 pull 或 push")
    return text


def _clean_chunk_size(value: Any) -> int:
    if value is None or value == "":
        return DEFAULT_CHUNK_BYTES
    if isinstance(value, bool):
        raise PromptAttachmentError("chunk_size 必须是整数")
    try:
        size = int(value)
    except (TypeError, ValueError) as exc:
        raise PromptAttachmentError("chunk_size 必须是整数") from exc
    if size < MIN_CHUNK_BYTES or size > MAX_CHUNK_BYTES:
        raise PromptAttachmentError(
            f"chunk_size 必须在 {MIN_CHUNK_BYTES} 到 {MAX_CHUNK_BYTES} 字节之间"
        )
    return size


def _clean_sha256(value: Any, *, required: bool = True) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        if required:
            raise PromptAttachmentError("sha256 不能为空")
        return None
    if _SHA256_RE.fullmatch(text) is None:
        raise PromptAttachmentError("sha256 必须是 64 位十六进制摘要")
    return text


def _clean_size(value: Any, *, maximum: int = MAX_TRANSFER_BYTES) -> int:
    if isinstance(value, bool):
        raise PromptAttachmentError("size 必须是整数")
    try:
        size = int(value)
    except (TypeError, ValueError) as exc:
        raise PromptAttachmentError("size 必须是整数") from exc
    if size < 1:
        raise PromptAttachmentError("size 必须大于 0")
    if size > maximum:
        raise PromptTransferTooLargeError(f"附件超过 {maximum // (1024 * 1024)} MiB 限制")
    return size


def _safe_filename(value: Any) -> str:
    name = str(value or "").strip()
    if not name:
        raise PromptAttachmentError("filename 不能为空")
    if "\x00" in name:
        raise PromptAttachmentError("filename 不能包含空字符")
    # A prompt attachment never legitimately carries a directory component in
    # its display name; refusing separators here prevents a later receiver from
    # writing outside its landing directory.
    if "/" in name or "\\" in name or name in {".", ".."}:
        raise PromptAttachmentError("filename 不能包含路径分隔符或上级目录")
    if len(name) > 240:
        raise PromptAttachmentError("filename 过长")
    return name


def _clean_mime(value: Any, filename: str) -> str:
    text = str(value or "").strip().lower()
    if not text:
        guessed, _encoding = mimetypes.guess_type(filename)
        text = (guessed or "application/octet-stream").lower()
    if _MIME_RE.fullmatch(text) is None:
        raise PromptAttachmentError("mime 格式无效")
    return text


def _decode_base64_text(text: str) -> bytes:
    padded = text + "=" * (-len(text) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise PromptAttachmentError("base64 载荷无效") from exc


def decode_data_url(value: Any) -> tuple[bytes, str | None]:
    """Decode one ``data:<mime>;base64,<payload>`` prompt attachment."""

    text = str(value or "").strip()
    match = _DATA_URL_RE.fullmatch(text)
    if match is None:
        raise PromptAttachmentError("data_url 必须是 base64 data URL")
    return _decode_base64_text(match.group("data")), match.group("mime").lower()


def decode_base64(value: Any) -> bytes:
    """Decode a bare base64 prompt attachment body."""

    text = str(value or "").strip()
    if not text:
        raise PromptAttachmentError("content_base64 不能为空")
    return _decode_base64_text(text)


def _normalized(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _within(candidate: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_normalized(root), _normalized(candidate)]) == _normalized(root)
    except ValueError:
        # Different Windows drives (or otherwise incomparable paths).
        return False


def _local_workspace_root(lease: Any) -> Path:
    scope = getattr(lease, "scope", None)
    host_type = str(getattr(scope, "host_type", "") or "")
    workspace = str(getattr(scope, "workspace", "") or "")
    if host_type != "local":
        raise PromptAttachmentError("只有本地工作区支持按路径登记附件")
    if not workspace:
        raise PromptAttachmentError("附件租约缺少工作区路径")
    root = Path(workspace).expanduser()
    try:
        root = root.resolve(strict=True)
    except OSError as exc:
        raise PromptAttachmentError("工作区路径不可用") from exc
    if not root.is_dir():
        raise PromptAttachmentError("工作区路径不是目录")
    return root


def _resolve_under_root(
    root: Path,
    value: Any,
    *,
    must_exist: bool,
    label: str,
) -> Path:
    raw = str(value or "").strip()
    if not raw:
        raise PromptAttachmentError(f"{label} 不能为空")
    if "\x00" in raw:
        raise PromptAttachmentError(f"{label} 包含空字符")
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=must_exist)
    except OSError as exc:
        raise PromptAttachmentError(f"{label} 不存在或不可读") from exc
    if not _within(resolved, root):
        raise PromptAttachmentError(f"{label} 越界：必须位于源工作区内")
    if must_exist:
        try:
            info = resolved.lstat()
        except OSError as exc:
            raise PromptAttachmentError(f"{label} 不存在或不可读") from exc
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise PromptAttachmentError(f"{label} 必须是普通文件，不能是符号链接")
    return resolved


def _resolve_workspace_path(
    lease: Any,
    value: Any,
    *,
    must_exist: bool,
    label: str,
) -> Path:
    return _resolve_under_root(
        _local_workspace_root(lease),
        value,
        must_exist=must_exist,
        label=label,
    )


def _copy_source(source: Path, destination: Path, maximum: int) -> tuple[int, str]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    hasher = hashlib.sha256()
    total = 0
    with source.open("rb") as reader, destination.open("wb") as writer:
        while block := reader.read(1024 * 1024):
            total += len(block)
            if total > maximum:
                destination.unlink(missing_ok=True)
                raise PromptTransferTooLargeError(f"附件超过 {maximum // (1024 * 1024)} MiB 限制")
            hasher.update(block)
            writer.write(block)
    return total, hasher.hexdigest()


def _hash_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            hasher.update(block)
    return hasher.hexdigest()


@dataclass(slots=True)
class PromptAttachmentTransfer:
    """One prompt attachment moving between the host and a remote consumer."""

    transfer_id: str
    attachment_id: str
    direction: str
    filename: str
    mime: str
    size: int
    sha256: str
    chunk_size: int
    status: str
    created_at: float
    updated_at: float
    expires_at: float
    source_workspace_identity: str
    source_workspace_key: str = ""
    source_workspace_path: str = ""
    source_scope_key: str = ""
    source_remote_session_id: str | None = None
    source_generation: int = 0
    received_size: int = 0
    chunks_received: int = 0
    error: str | None = None
    target_path: str | None = None
    landing_path: str | None = None
    workspace_root: str | None = None
    served_chunks: set[int] = field(default_factory=set)
    received_chunks: set[int] = field(default_factory=set)

    @property
    def chunks_total(self) -> int:
        return max(1, (self.size + self.chunk_size - 1) // self.chunk_size)

    @property
    def progress(self) -> float:
        if self.status == "completed":
            return 1.0
        if self.size <= 0:
            return 0.0
        return round(min(1.0, max(0.0, self.received_size / self.size)), 4)

    def public(self) -> dict[str, Any]:
        return {
            "transferId": self.transfer_id,
            "attachmentId": self.attachment_id,
            "direction": self.direction,
            "filename": self.filename,
            "mime": self.mime,
            "size": self.size,
            "sha256": self.sha256,
            "chunkSize": self.chunk_size,
            "chunksTotal": self.chunks_total,
            "chunksReceived": self.chunks_received,
            "receivedSize": self.received_size,
            "progress": self.progress,
            "status": self.status,
            "error": self.error,
            "sourceWorkspaceIdentity": self.source_workspace_identity,
            "sourceWorkspaceKey": self.source_workspace_key,
            "sourceWorkspacePath": self.source_workspace_path,
            "sourceScopeKey": self.source_scope_key,
            "sourceRemoteSessionId": self.source_remote_session_id,
            "sourceGeneration": self.source_generation,
            "targetPath": self.target_path,
            "landingPath": self.landing_path,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "expiresAt": self.expires_at,
            "nextChunk": self.next_chunk,
            "canRetry": self.status in RETRYABLE_STATUSES,
            "canCancel": self.status in ACTIVE_STATUSES,
        }

    @property
    def next_chunk(self) -> int:
        if self.status not in ACTIVE_STATUSES:
            return self.chunks_total
        expected = self.received_size // self.chunk_size
        return max(0, min(self.chunks_total, expected))


class PromptAttachmentStore:
    """Thread-safe in-memory transfer registry with isolated payload files."""

    def __init__(
        self,
        root: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        max_bytes: int = MAX_TRANSFER_BYTES,
        max_chunk_bytes: int = MAX_CHUNK_BYTES,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self.max_bytes = int(max_bytes)
        self.max_chunk_bytes = int(max_chunk_bytes)
        self._lock = threading.RLock()
        self._transfers: dict[str, PromptAttachmentTransfer] = {}

    # -- registration -----------------------------------------------------
    def create(
        self,
        lease: Any,
        *,
        direction: Any = "pull",
        filename: Any = None,
        mime: Any = None,
        data: bytes | None = None,
        data_url: Any = None,
        path: Any = None,
        sha256: Any = None,
        size: Any = None,
        target_path: Any = None,
        chunk_size: Any = None,
    ) -> PromptAttachmentTransfer:
        """Register one prompt attachment as a transferable object.

        A ``pull`` transfer carries the bytes already (inline ``data``,
        ``data_url`` or a workspace-relative ``path``); a ``push`` transfer
        starts with declared ``sha256``/``size`` and receives chunks later.
        """

        direction_value = _clean_direction(direction)
        chunk = _clean_chunk_size(chunk_size)
        if data_url is not None:
            if data is not None or path is not None:
                raise PromptAttachmentError("data_url、data 与 path 只能提供一个")
            data, data_mime = decode_data_url(data_url)
            mime = mime or data_mime
        elif data is not None and path is not None:
            raise PromptAttachmentError("data 与 path 只能提供一个")

        resolved_name = str(filename or "").strip()
        if not resolved_name and path is not None:
            resolved_name = Path(str(path).replace("\\", "/")).name
        if not resolved_name:
            extension = mimetypes.guess_extension(str(mime or "")) or ""
            resolved_name = f"prompt-attachment{extension}"
        resolved_name = _safe_filename(resolved_name)
        resolved_mime = _clean_mime(mime, resolved_name)

        declared_sha = _clean_sha256(sha256, required=direction_value == "push")
        declared_size = (
            _clean_size(size, maximum=self.max_bytes) if size not in (None, "") else None
        )
        target_value = str(target_path or "").strip() or None
        target_root: Path | None = None
        if target_value is not None:
            # Validate containment up front; the file is written on completion.
            _resolve_workspace_path(lease, target_value, must_exist=False, label="target_path")
            target_root = _local_workspace_root(lease)

        transfer_id = f"ptf_{secrets.token_hex(12)}"
        now = _now(self.clock)
        scope = getattr(lease, "scope", None)
        record = PromptAttachmentTransfer(
            transfer_id=transfer_id,
            attachment_id=str(getattr(lease, "attachment_id", "")),
            direction=direction_value,
            filename=resolved_name,
            mime=resolved_mime,
            size=declared_size or 0,
            sha256=declared_sha or "",
            chunk_size=chunk,
            status="pending",
            created_at=now,
            updated_at=now,
            expires_at=now + TRANSFER_TTL_SECONDS,
            source_workspace_identity=str(getattr(scope, "workspace_identity", "") or ""),
            source_workspace_key=_workspace_key_text(scope),
            source_workspace_path=str(getattr(scope, "workspace", "") or ""),
            source_scope_key=str(getattr(scope, "scope_key", "") or ""),
            source_remote_session_id=(
                getattr(scope, "remote_session_id", None) or getattr(lease, "session_id", None)
            ),
            source_generation=int(getattr(scope, "generation", 0) or 0),
            target_path=target_value,
            workspace_root=str(target_root) if target_root is not None else None,
        )

        if direction_value == "pull":
            if data is None and path is None:
                raise PromptAttachmentError("pull 传输必须提供 data、data_url 或 path")
            if data is not None:
                if not data:
                    raise PromptAttachmentError("附件内容为空")
                if len(data) > self.max_bytes:
                    raise PromptTransferTooLargeError(
                        f"附件超过 {self.max_bytes // (1024 * 1024)} MiB 限制"
                    )
                record.size = len(data)
                record.sha256 = hashlib.sha256(data).hexdigest()
                if declared_size is not None and declared_size != record.size:
                    raise PromptAttachmentError("size 与附件内容不一致")
                if declared_sha is not None and declared_sha != record.sha256:
                    raise PromptAttachmentError("sha256 与附件内容不一致")
                payload = self._payload_path(transfer_id, create=True)
                payload.write_bytes(data)
            else:
                source = _resolve_workspace_path(lease, path, must_exist=True, label="path")
                if declared_size is not None:
                    try:
                        actual_size = source.stat().st_size
                    except OSError as exc:
                        raise PromptAttachmentError("附件路径不可读") from exc
                    if actual_size != declared_size:
                        raise PromptAttachmentError("size 与附件内容不一致")
                payload = self._payload_path(transfer_id, create=True)
                actual_size, digest = _copy_source(source, payload, self.max_bytes)
                record.size = actual_size
                record.sha256 = digest
                if declared_sha is not None and declared_sha != digest:
                    payload.unlink(missing_ok=True)
                    raise PromptAttachmentError("sha256 与附件内容不一致")
                if declared_size is not None and declared_size != actual_size:
                    payload.unlink(missing_ok=True)
                    raise PromptAttachmentError("size 与附件内容不一致")
        else:
            if data is not None or path is not None or data_url is not None:
                raise PromptAttachmentError("push 传输由接收端分块上传，不能同时携带内容")
            if declared_size is None:
                raise PromptAttachmentError("push 传输必须提供 size")
            record.size = declared_size
            record.sha256 = declared_sha or ""
            payload = self._payload_path(transfer_id, create=True)
            payload.write_bytes(b"")

        with self._lock:
            self._transfers[transfer_id] = record
        return record

    # -- reads ------------------------------------------------------------
    def get(self, transfer_id: str) -> PromptAttachmentTransfer | None:
        now = _now(self.clock)
        with self._lock:
            record = self._transfers.get(str(transfer_id))
            if record is None:
                return None
            self._expire_locked(record, now)
            return record

    def list(self, attachment_id: str | None = None) -> list[dict[str, Any]]:
        now = _now(self.clock)
        with self._lock:
            records = []
            for record in self._transfers.values():
                self._expire_locked(record, now)
                if attachment_id is None or record.attachment_id == str(attachment_id):
                    records.append(record)
            records.sort(key=lambda item: (item.created_at, item.transfer_id), reverse=True)
            return [record.public() for record in records]

    def read_chunk(self, transfer_id: str, index: int) -> tuple[PromptAttachmentTransfer, bytes]:
        """Serve one chunk of a ``pull`` transfer; idempotent per index."""

        with self._lock:
            record = self._require(transfer_id)
            if record.direction != "pull":
                raise PromptTransferConflictError("只有 pull 传输可以下载分块")
            if record.status not in ACTIVE_STATUSES:
                raise PromptTransferConflictError(f"传输状态为 {record.status}，不能继续下载")
            total = record.chunks_total
            if index < 0 or index >= total:
                raise PromptTransferConflictError("分块索引越界")
            offset = index * record.chunk_size
            length = min(record.chunk_size, record.size - offset)
            try:
                with self._payload_path(record.transfer_id).open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read(length)
            except OSError as exc:
                raise PromptTransferConflictError("附件载荷不可读") from exc
            if len(data) != length:
                raise PromptTransferConflictError("附件载荷不完整")
            record.served_chunks.add(index)
            record.received_size = sum(
                min(record.chunk_size, record.size - served * record.chunk_size)
                for served in record.served_chunks
            )
            record.chunks_received = len(record.served_chunks)
            record.updated_at = _now(self.clock)
            if record.chunks_received >= total:
                record.status = "completed"
                record.error = None
            else:
                record.status = "transferring"
            return record, data

    # -- writes -----------------------------------------------------------
    def write_chunk(
        self,
        transfer_id: str,
        index: int,
        data: bytes,
    ) -> PromptAttachmentTransfer:
        """Append one sequential chunk of a ``push`` transfer.

        Re-sending an already accepted chunk with identical bytes is allowed so
        a client whose response was lost can safely retry it.
        """

        if not data:
            raise PromptAttachmentError("分块内容为空")
        with self._lock:
            record = self._require(transfer_id)
            if record.direction != "push":
                raise PromptTransferConflictError("只有 push 传输可以上传分块")
            if record.status not in ACTIVE_STATUSES:
                raise PromptTransferConflictError(f"传输状态为 {record.status}，不能继续上传")
            if len(data) > record.chunk_size:
                raise PromptTransferTooLargeError(f"分块超过 {record.chunk_size} 字节上限")
            total = record.chunks_total
            if index < 0 or index >= total:
                raise PromptTransferConflictError("分块索引越界")
            offset = index * record.chunk_size
            expected_length = min(record.chunk_size, record.size - offset)
            if len(data) != expected_length:
                raise PromptAttachmentError("分块长度不符合声明的附件大小")
            if offset + len(data) > record.size:
                raise PromptTransferTooLargeError("分块超出声明的附件大小")
            payload = self._payload_path(record.transfer_id)
            if index in record.received_chunks:
                try:
                    with payload.open("rb") as stream:
                        stream.seek(offset)
                        existing = stream.read(len(data))
                except OSError as exc:
                    raise PromptTransferConflictError("附件载荷不可读") from exc
                if existing != data:
                    raise PromptTransferConflictError("重复分块的内容与已接收内容不一致")
                return record
            if record.received_size != offset:
                raise PromptTransferConflictError(
                    f"分块顺序错误；当前偏移 {record.received_size}，收到 {offset}"
                )
            try:
                mode = "r+b" if payload.exists() else "wb"
                with payload.open(mode) as stream:
                    stream.seek(offset)
                    stream.write(data)
            except OSError as exc:
                raise PromptTransferConflictError("附件载荷不可写") from exc
            record.received_chunks.add(index)
            record.received_size += len(data)
            record.chunks_received = len(record.received_chunks)
            record.updated_at = _now(self.clock)
            record.status = "transferring"
            if record.chunks_received >= total:
                digest = _hash_file(payload)
                if digest != record.sha256:
                    record.status = "failed"
                    record.error = "SHA-256 校验失败：收到的内容与登记摘要不一致"
                else:
                    try:
                        record.landing_path = self._land(record, payload)
                        record.status = "completed"
                        record.error = None
                    except PromptAttachmentError as exc:
                        record.status = "failed"
                        record.error = str(exc)
            return record

    def complete(
        self,
        transfer_id: str,
        *,
        actual_sha256: Any = None,
    ) -> PromptAttachmentTransfer:
        """Explicitly finish a transfer after every chunk was exchanged."""

        with self._lock:
            record = self._require(transfer_id)
            digest = _clean_sha256(actual_sha256, required=False)
            if record.status == "completed":
                if digest is not None and digest != record.sha256:
                    record.status = "failed"
                    record.error = "SHA-256 校验失败：接收端摘要与登记摘要不一致"
                    record.updated_at = _now(self.clock)
                return record
            if record.status not in ACTIVE_STATUSES:
                raise PromptTransferConflictError(f"传输状态为 {record.status}，不能完成")
            if record.received_size < record.size or record.chunks_received < record.chunks_total:
                raise PromptTransferConflictError("分块尚未完整传输")
            if digest is not None and digest != record.sha256:
                record.status = "failed"
                record.error = "SHA-256 校验失败：接收端摘要与登记摘要不一致"
                record.updated_at = _now(self.clock)
                return record
            if record.direction == "push":
                payload = self._payload_path(record.transfer_id)
                if _hash_file(payload) != record.sha256:
                    record.status = "failed"
                    record.error = "SHA-256 校验失败：收到的内容与登记摘要不一致"
                    record.updated_at = _now(self.clock)
                    return record
                try:
                    record.landing_path = self._land(record, payload)
                except PromptAttachmentError as exc:
                    record.status = "failed"
                    record.error = str(exc)
                    record.updated_at = _now(self.clock)
                    return record
            record.status = "completed"
            record.error = None
            record.updated_at = _now(self.clock)
            return record

    def cancel(self, transfer_id: str) -> PromptAttachmentTransfer:
        with self._lock:
            record = self._require(transfer_id)
            if record.status == "completed":
                raise PromptTransferConflictError("已完成的传输不能取消")
            if record.status == "cancelled":
                return record
            if record.status not in ACTIVE_STATUSES:
                raise PromptTransferConflictError(f"传输状态为 {record.status}，不能取消")
            record.status = "cancelled"
            record.error = None
            record.updated_at = _now(self.clock)
            # Keep the payload so a later ``retry`` of a pull transfer can
            # still serve the same verified bytes. Expired records clean it up.
            return record

    def retry(self, transfer_id: str) -> PromptAttachmentTransfer:
        with self._lock:
            record = self._require(transfer_id)
            if record.status not in RETRYABLE_STATUSES:
                raise PromptTransferConflictError(f"传输状态为 {record.status}，不能重试")
            if _now(self.clock) >= record.expires_at:
                raise PromptTransferConflictError("传输已过期，不能重试")
            record.status = "pending"
            record.error = None
            record.received_size = 0
            record.chunks_received = 0
            record.served_chunks.clear()
            record.received_chunks.clear()
            record.landing_path = None
            record.updated_at = _now(self.clock)
            if record.direction == "push":
                payload = self._payload_path(record.transfer_id, create=True)
                payload.write_bytes(b"")
            return record

    def cancel_for_attachment(self, attachment_id: str) -> int:
        with self._lock:
            matches = [
                record
                for record in self._transfers.values()
                if record.attachment_id == str(attachment_id) and record.status in ACTIVE_STATUSES
            ]
            for record in matches:
                self.cancel(record.transfer_id)
            return len(matches)

    def cancel_for_session(self, session_id: str | None) -> int:
        if not session_id:
            return 0
        with self._lock:
            matches = [
                record
                for record in self._transfers.values()
                if record.source_remote_session_id == str(session_id)
                and record.status in ACTIVE_STATUSES
            ]
            for record in matches:
                self.cancel(record.transfer_id)
            return len(matches)

    def cancel_all(self) -> int:
        with self._lock:
            matches = [
                record for record in self._transfers.values() if record.status in ACTIVE_STATUSES
            ]
            for record in matches:
                self.cancel(record.transfer_id)
            return len(matches)

    def clear(self) -> None:
        with self._lock:
            self._transfers.clear()

    # -- internals --------------------------------------------------------
    def _require(self, transfer_id: str) -> PromptAttachmentTransfer:
        record = self._transfers.get(str(transfer_id))
        if record is None:
            raise PromptTransferNotFoundError("传输任务不存在")
        self._expire_locked(record, _now(self.clock))
        return record

    def _expire_locked(self, record: PromptAttachmentTransfer, now: float) -> None:
        if record.status in ACTIVE_STATUSES and now >= record.expires_at:
            record.status = "failed"
            record.error = "传输已过期"
            record.updated_at = now
            self._payload_path(record.transfer_id).unlink(missing_ok=True)

    def _payload_path(self, transfer_id: str, *, create: bool = False) -> Path:
        directory = self.root / str(transfer_id)
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        return directory / "payload.bin"

    def _land(self, record: PromptAttachmentTransfer, payload: Path) -> str:
        """Place a completed push payload at its receiver-side destination."""

        if record.target_path:
            # target_path was validated at registration; resolve it again so a
            # workspace that changed under us cannot redirect the write.
            if not record.workspace_root:
                raise PromptTransferConflictError("传输缺少可用的目标工作区")
            root = Path(record.workspace_root)
            destination = _resolve_under_root(
                root,
                record.target_path,
                must_exist=False,
                label="target_path",
            )
        else:
            destination = self.root / "landing" / record.transfer_id / record.filename
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            raise PromptTransferConflictError("目标文件已存在，拒绝覆盖")
        shutil.copyfile(payload, destination)
        return str(destination)


def _workspace_key_text(scope: Any) -> str:
    """Stable text for the lease's ``workspaceKey`` mapping (host_type/host_id)."""

    value = getattr(scope, "workspace_key", "")
    if isinstance(value, str):
        return value
    return str(value or "")


def _default_root() -> Path:
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT).expanduser().resolve() / "remote" / "prompt-attachments"


_store_lock = threading.RLock()
_store: PromptAttachmentStore | None = None


def get_store() -> PromptAttachmentStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = PromptAttachmentStore(_default_root())
        return _store


def reset_for_tests(root: str | Path | None = None) -> PromptAttachmentStore:
    global _store
    with _store_lock:
        _store = PromptAttachmentStore(root or _default_root())
        return _store


#: Convenience alias so API code reads naturally (``store.list(...)``).
class _StoreProxy:
    def __getattr__(self, name: str) -> Any:
        return getattr(get_store(), name)


store = _StoreProxy()


__all__ = [
    "ACTIVE_STATUSES",
    "DEFAULT_CHUNK_BYTES",
    "DIRECTIONS",
    "MAX_CHUNK_BYTES",
    "MAX_TRANSFER_BYTES",
    "MIN_CHUNK_BYTES",
    "PromptAttachmentError",
    "PromptAttachmentStore",
    "PromptAttachmentTransfer",
    "PromptTransferConflictError",
    "PromptTransferForbiddenError",
    "PromptTransferNotFoundError",
    "PromptTransferTooLargeError",
    "RETRYABLE_STATUSES",
    "STATUSES",
    "TRANSFER_TTL_SECONDS",
    "decode_base64",
    "decode_data_url",
    "get_store",
    "reset_for_tests",
    "store",
]
