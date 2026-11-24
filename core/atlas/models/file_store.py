"""DeepSeek Files upload reuse, cancellation and quota recovery.

The store sits between the Atlas image request path and
:class:`atlas.models.files_api.FilesApiClient`:

- a durable :class:`atlas.models.upload_index.UploadIndex` lets a second
  request (and a second process) reuse a provider ``file_id`` instead of
  uploading the same bytes again;
- concurrent callers with the same ``(attachment_id, variant_id)`` share one
  upload; each waiter waits independently and the shared transport is aborted
  only when the last waiter cancels;
- a record whose remaining lifetime is below ``refresh_margin_seconds`` is
  re-uploaded before it expires;
- a provider quota error triggers one bounded cleanup of Atlas-owned remote
  files and one retry;
- one image larger than ``MAX_IMAGE_BYTES`` is rejected locally.
"""

from __future__ import annotations

import asyncio

import concurrent.futures
import hashlib
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from atlas.models.files_api import (
    DEFAULT_TIMEOUT_SECONDS,
    ERROR_AUTH,
    ERROR_FILES_API,
    ERROR_RATE_LIMIT,
    ERROR_SERVER,
    ERROR_TRANSPORT,
    MAX_FILE_EXPIRY_SECONDS,
    MIN_FILE_EXPIRY_SECONDS,
    FilesApiCancelled,
    FilesApiClient,
    FilesApiError,
    is_files_quota_error,
)
from atlas.models.upload_index import (
    UploadIndex,
    UploadRecord,
    default_index_path,
    file_scope,
)

logger = logging.getLogger(__name__)

MAX_IMAGE_BYTES = 32 * 1024 * 1024
"""Shared Files-store limit for each request image (32 MiB)."""

OWNED_FILE_PREFIX = "atlas-"
"""Remote filenames with this prefix are cleanup candidates; other files are never deleted."""

_DEFAULT_REFRESH_MARGIN_SECONDS = 86_400
_DEFAULT_QUOTA_CLEANUP_BATCH = 100
_DEFAULT_UNAVAILABLE_COOLDOWN_SECONDS = 300
_MAX_CLEANUP_PAGES = 50
_COOLDOWN_CODES = {
    ERROR_AUTH, ERROR_RATE_LIMIT, ERROR_SERVER, ERROR_FILES_API, ERROR_TRANSPORT,
}
_MEDIA_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/webp": "webp",
    "image/gif": "gif",
}


@dataclass(frozen=True)
class FilesApiPolicy:
    """Expiry and quota-recovery policy resolved from configuration."""

    expires_after_seconds: int = MAX_FILE_EXPIRY_SECONDS
    refresh_margin_seconds: int = _DEFAULT_REFRESH_MARGIN_SECONDS
    quota_cleanup_batch: int = _DEFAULT_QUOTA_CLEANUP_BATCH
    unavailable_cooldown_seconds: int = _DEFAULT_UNAVAILABLE_COOLDOWN_SECONDS


@dataclass(frozen=True)
class FilesApiSettings:
    """Complete Files API configuration for the Atlas image request path."""

    enabled: bool = False
    policy: FilesApiPolicy = FilesApiPolicy()
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    index_path: str = ""

    @property
    def expiry_seconds(self) -> int:
        return self.policy.expires_after_seconds

    @property
    def refresh_margin_seconds(self) -> int:
        return self.policy.refresh_margin_seconds


def _setting_bool(value: Any, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _setting_int(value: Any, default: int, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        return default
    return max(low, min(high, value))


def files_api_settings_from_config(config: Any = None) -> FilesApiSettings:
    """Read ``models.files_api`` using Atlas' dotted-config convention.

    ``models.files_api`` may be a boolean (enable with defaults) or a table:

    - ``enabled`` (bool, default false)
    - ``expires_after_seconds`` (3600..2592000, default 2592000)
    - ``refresh_margin_seconds`` (0..expiry-3600, default 86400)
    - ``quota_cleanup_batch`` (1..1000, default 100)
    - ``timeout_seconds`` (1..900, default 120)
    - ``index_path`` (optional explicit durable index path)
    """
    if config is None:
        from atlas.config import get_config

        config = get_config()
    try:
        row = config.get("models.files_api", {})
    except (AttributeError, TypeError, ValueError, KeyError, OSError):  # a malformed user config must not block requests
        row = {}
    if isinstance(row, bool):
        return FilesApiSettings(enabled=row)
    if not isinstance(row, Mapping):
        return FilesApiSettings()
    enabled = _setting_bool(row.get("enabled"), False)
    expiry = _setting_int(row.get("expires_after_seconds"), MAX_FILE_EXPIRY_SECONDS,
                          MIN_FILE_EXPIRY_SECONDS, MAX_FILE_EXPIRY_SECONDS)
    margin_default = _DEFAULT_REFRESH_MARGIN_SECONDS
    margin = _setting_int(row.get("refresh_margin_seconds"), margin_default, 0, expiry)
    # A margin at (or above) the whole lifetime would re-upload every request.
    margin = min(margin, max(0, expiry - MIN_FILE_EXPIRY_SECONDS))
    batch = _setting_int(row.get("quota_cleanup_batch"), _DEFAULT_QUOTA_CLEANUP_BATCH, 1, 1000)
    timeout_value = row.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        timeout = float(timeout_value)
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT_SECONDS
    timeout = max(1.0, min(900.0, timeout))
    index_path = row.get("index_path")
    return FilesApiSettings(
        enabled=enabled,
        policy=FilesApiPolicy(
            expires_after_seconds=expiry,
            refresh_margin_seconds=margin,
            quota_cleanup_batch=batch,
        ),
        timeout_seconds=timeout,
        index_path=index_path if isinstance(index_path, str) and index_path.strip() else "",
    )


@dataclass(frozen=True)
class FileConnection:
    """Endpoint and credential snapshot used for one file operation."""

    base_url: str
    headers: Mapping[str, str]


@dataclass(frozen=True)
class FileReference:
    """Result of one file-id resolution."""

    record: UploadRecord
    uploaded: bool


class FilesApiUnavailableError(FilesApiError):
    """A previous failure put this endpoint into a bounded cooldown."""

    def __init__(
        self,
        message: str = "DeepSeek Files API is cooling down after a failure.",
    ) -> None:
        super().__init__(message, "UNAVAILABLE")


# Short alias kept for call sites that read naturally without the suffix.
FilesApiUnavailable = FilesApiUnavailableError


def attachment_digest(data: bytes) -> str:
    """Content identity of one normalized image."""
    return f"sha256:{hashlib.sha256(data).hexdigest()}"


def variant_digest(
    attachment_id: str, media_type: str, route_identity: str,
) -> str:
    """Complete request transformation identity for one image occurrence."""
    digest = hashlib.sha256()
    digest.update(b"atlas-files-v1\0")
    digest.update(attachment_id.encode("ascii"))
    digest.update(b"\0")
    digest.update(media_type.encode("ascii"))
    digest.update(b"\0")
    digest.update(route_identity.encode("utf-8"))
    return f"sha256:{digest.hexdigest()}"


def _filename(attachment_id: str, variant_id: str, media_type: str) -> str:
    extension = _MEDIA_EXTENSIONS.get(media_type)
    if extension is None:
        raise FilesApiError(
            f"DeepSeek Files API does not support {media_type!r}.", "INVALID_REQUEST",
        )
    attachment = attachment_id.removeprefix("sha256:")[:16]
    variant = variant_id.removeprefix("sha256:")[:8]
    return f"{OWNED_FILE_PREFIX}{attachment}-{variant}.{extension}"


class _SharedUpload:
    """One in-flight upload shared by every waiter with the same key."""

    def __init__(self, key: str) -> None:
        self.key = key
        self.future: concurrent.futures.Future[FileReference] = concurrent.futures.Future()
        self.controller = threading.Event()
        self.lock = threading.Lock()
        self.waiters = 0
        self.settled = False
        self.http_client: httpx.Client | None = None


class FileStore:
    """User-scoped durable file-id reuse for the DeepSeek route."""

    def __init__(
        self,
        index: UploadIndex | None = None,
        *,
        index_path: str | Path | None = None,
        now: Callable[[], int] | None = None,
        http_client_factory: Callable[[float], httpx.Client] | None = None,
        max_image_bytes: int = MAX_IMAGE_BYTES,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.index = index or UploadIndex(index_path)
        self._now = now or (lambda: int(time.time() * 1000))
        self._http_client_factory = http_client_factory or _default_http_client
        self.max_image_bytes = max_image_bytes
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self._inflight: dict[str, _SharedUpload] = {}
        self._inflight_lock = threading.Lock()
        self._unavailable: dict[str, int] = {}
        self._state_lock = threading.Lock()

    # -- public API ------------------------------------------------------

    def ensure_uploaded(
        self,
        data: Any,
        media_type: str,
        attachment_id: str,
        variant_id: str,
        connection: FileConnection,
        policy: FilesApiPolicy,
        cancel: threading.Event | None = None,
    ) -> FileReference:
        """Resolve or upload one deterministic request image.

        Concurrent calls for the same ``(scope, variant_id)`` share one upload.
        ``cancel`` cancels only this waiter's wait; the shared transport is
        aborted when no waiter remains.
        """
        if cancel is not None and cancel.is_set():
            raise FilesApiCancelled()
        if len(data) > self.max_image_bytes:
            limit_mib = self.max_image_bytes // (1024 * 1024)
            raise FilesApiError(
                f"DeepSeek image exceeds the {limit_mib} MiB per-image limit.",
                "INVALID_REQUEST",
            )
        if media_type not in _MEDIA_EXTENSIONS:
            raise FilesApiError(
                f"DeepSeek Files API does not support {media_type!r}.", "INVALID_REQUEST",
            )
        scope = file_scope(connection.base_url, dict(connection.headers))
        now_ms = self._now()
        margin_ms = max(0, policy.refresh_margin_seconds) * 1000
        cached = self.index.get(scope, variant_id, now_ms, margin_ms)
        if cached is not None:
            return FileReference(record=cached, uploaded=False)
        with self._state_lock:
            unavailable_until = self._unavailable.get(scope, 0)
        if unavailable_until > now_ms:
            raise FilesApiUnavailable()
        key = f"{scope}\0{variant_id}"
        with self._inflight_lock:
            shared = self._inflight.get(key)
            if shared is None or shared.settled or shared.controller.is_set():
                shared = _SharedUpload(key)
                self._inflight[key] = shared
                thread = threading.Thread(
                    target=self._run_shared,
                    args=(shared, data, media_type, attachment_id, variant_id,
                          connection, policy, scope),
                    name="atlas-files-upload",
                    daemon=True,
                )
                thread.start()
        return self._wait(shared, cancel)

    def release(
        self,
        data: Any,
        media_type: str,
        attachment_id: str,
        variant_id: str,
        connection: FileConnection,
        policy: FilesApiPolicy,
        cancel: threading.Event | None = None,
    ) -> bool:
        """Delete the indexed remote file and remove its local mapping."""
        scope = file_scope(connection.base_url, dict(connection.headers))
        now_ms = self._now()
        record = self.index.get(scope, variant_id, now_ms,
                                max(0, policy.refresh_margin_seconds) * 1000)
        if record is None:
            return False
        client = self._http_client_factory(self.timeout_seconds)
        try:
            FilesApiClient(
                connection.base_url, connection.headers, http_client=client,
                timeout=self.timeout_seconds,
            ).delete(record.file_id, cancel=cancel)
        finally:
            client.close()
        self.index.remove(scope, [{"variant_id": variant_id, "file_id": record.file_id}])
        return True

    def invalidate(
        self,
        connection: FileConnection,
        generations: list[dict[str, str]],
    ) -> None:
        """Remove exact local mappings after a provider rejected their file ids."""
        self.index.remove(
            file_scope(connection.base_url, dict(connection.headers)), generations,
        )

    def reclaim_oldest_owned(
        self,
        connection: FileConnection,
        count: int,
        cancel: threading.Event | None = None,
    ) -> int:
        """Delete up to ``count`` oldest Atlas-owned remote files."""
        client = self._http_client_factory(self.timeout_seconds)
        try:
            api = FilesApiClient(
                connection.base_url, connection.headers, http_client=client,
                timeout=self.timeout_seconds,
            )
            return self._reclaim_with_client(api, count, cancel)
        finally:
            client.close()

    def release_all(
        self,
        connection: FileConnection,
        cancel: threading.Event | None = None,
    ) -> int:
        """Delete every Atlas-owned remote file and clear the namespace index."""
        total = 0
        while True:
            deleted = self.reclaim_oldest_owned(connection, 1_000, cancel)
            total += deleted
            if deleted < 1_000:
                break
        self.index.clear(file_scope(connection.base_url, dict(connection.headers)))
        return total

    # -- shared-upload machinery -----------------------------------------

    def _wait(
        self, shared: _SharedUpload, cancel: threading.Event | None,
    ) -> FileReference:
        with shared.lock:
            shared.waiters += 1
        released = False
        try:
            if cancel is None:
                return shared.future.result()
            while True:
                try:
                    return shared.future.result(timeout=0.05)
                except concurrent.futures.TimeoutError:
                    if cancel.is_set():
                        self._release(shared, cancelled=True)
                        released = True
                        raise FilesApiCancelled() from None
        finally:
            if not released:
                self._release(shared, cancelled=False)

    def _release(self, shared: _SharedUpload, *, cancelled: bool) -> None:
        abort_client: httpx.Client | None = None
        with shared.lock:
            shared.waiters = max(0, shared.waiters - 1)
            if cancelled and shared.waiters == 0 and not shared.settled:
                shared.controller.set()
                abort_client = shared.http_client
        if abort_client is not None:
            # Closing the socket is the only way to interrupt a blocking
            # synchronous HTTPX request. A provider that already received the
            # bytes may still create the file; it is not indexed and is
            # reclaimed later as an Atlas-owned file.
            try:
                abort_client.close()
            except (httpx.HTTPError, OSError, RuntimeError) as exc:
                logger.debug("files_api.abort_close_failed", exc_info=exc)

    def _run_shared(
        self,
        shared: _SharedUpload,
        data: Any,
        media_type: str,
        attachment_id: str,
        variant_id: str,
        connection: FileConnection,
        policy: FilesApiPolicy,
        scope: str,
    ) -> None:
        def settle_error(mapped: BaseException) -> None:
            with shared.lock:
                shared.settled = True
            try:
                shared.future.set_exception(mapped)
            except concurrent.futures.InvalidStateError:
                pass

        try:
            reference = self._ensure_uploaded_once(
                shared, data, media_type, attachment_id, variant_id,
                connection, policy, scope,
            )
            if shared.controller.is_set():
                raise FilesApiCancelled()
            with shared.lock:
                shared.settled = True
                shared.future.set_result(reference)
        except asyncio.CancelledError:
            settle_error(
                FilesApiCancelled() if shared.controller.is_set()
                else RuntimeError("DeepSeek file upload failed")
            )
        except (
            FilesApiError, OSError, RuntimeError, ValueError, TypeError,
            KeyError, AttributeError, ImportError, UnicodeError,
        ) as exc:  # future must always settle
            settle_error(
                FilesApiCancelled()
                if shared.controller.is_set() and not isinstance(exc, FilesApiCancelled)
                else exc
            )
        finally:
            with self._inflight_lock:
                if self._inflight.get(shared.key) is shared:
                    self._inflight.pop(shared.key, None)

    def _ensure_uploaded_once(
        self,
        shared: _SharedUpload,
        data: Any,
        media_type: str,
        attachment_id: str,
        variant_id: str,
        connection: FileConnection,
        policy: FilesApiPolicy,
        scope: str,
    ) -> FileReference:
        now_ms = self._now()
        margin_ms = max(0, policy.refresh_margin_seconds) * 1000
        # Another process may have committed between our first read and the
        # moment this worker started.
        cached = self.index.get(scope, variant_id, now_ms, margin_ms)
        if cached is not None:
            return FileReference(record=cached, uploaded=False)
        client = self._http_client_factory(self.timeout_seconds)
        try:
            with shared.lock:
                shared.http_client = client
            if shared.controller.is_set():
                raise FilesApiCancelled()
            api = FilesApiClient(
                connection.base_url, connection.headers, http_client=client,
                timeout=self.timeout_seconds,
            )

            def upload() -> UploadRecord:
                if shared.controller.is_set():
                    raise FilesApiCancelled()
                remote = api.upload(
                    data,
                    media_type,
                    _filename(attachment_id, variant_id, media_type),
                    policy.expires_after_seconds,
                    cancel=shared.controller,
                )
                if remote.bytes != len(data):
                    raise FilesApiError(
                        "DeepSeek Files API upload response does not match the submitted image.",
                        "INVALID_RESPONSE",
                    )
                if remote.expires_at is None:
                    raise FilesApiError(
                        "DeepSeek Files API upload response omitted the reuse deadline.",
                        "INVALID_RESPONSE",
                    )
                return UploadRecord(
                    scope=scope,
                    attachment_id=attachment_id,
                    variant_id=variant_id,
                    file_id=remote.id,
                    bytes=remote.bytes,
                    created_at=remote.created_at * 1000,
                    expires_at=remote.expires_at * 1000,
                )

            try:
                candidate = upload()
            except FilesApiError as exc:
                if not is_files_quota_error(exc):
                    raise
                deleted = self._reclaim_with_client(
                    api, policy.quota_cleanup_batch, shared.controller,
                )
                if deleted == 0:
                    raise
                candidate = upload()
            if shared.controller.is_set():
                raise FilesApiCancelled()
            committed = self.index.commit(candidate, self._now(), margin_ms)
            if not committed.accepted:
                try:
                    api.delete(candidate.file_id, cancel=shared.controller)
                except (FilesApiError, httpx.HTTPError, OSError, RuntimeError) as exc:
                    # The winning mapping is durable; an orphan only affects
                    # quota and is covered by the next bounded cleanup.
                    logger.debug("files_api.duplicate_cleanup_failed", exc_info=exc)
            return FileReference(record=committed.record, uploaded=committed.accepted)
        except FilesApiError as exc:
            if exc.code in _COOLDOWN_CODES and not shared.controller.is_set():
                with self._state_lock:
                    self._unavailable[scope] = self._now() + (
                        policy.unavailable_cooldown_seconds * 1000
                    )
            raise
        finally:
            with shared.lock:
                shared.http_client = None
            try:
                client.close()
            except (httpx.HTTPError, OSError, RuntimeError) as exc:
                logger.debug("files_api.client_close_failed", exc_info=exc)

    def _reclaim_with_client(
        self,
        api: FilesApiClient,
        count: int,
        cancel: threading.Event | None,
    ) -> int:
        limit = max(1, int(count))
        after: str | None = None
        owned: list[tuple[int, str]] = []
        for _page in range(_MAX_CLEANUP_PAGES):
            page = api.list(after=after, limit=1_000, cancel=cancel)
            for file in page.data:
                if not file.filename.startswith(OWNED_FILE_PREFIX):
                    continue
                owned.append((file.created_at, file.id))
            # The API offers no ascending query; retain the oldest candidates
            # across every page rather than deleting the newest first.
            owned.sort(key=lambda item: item[0])
            del owned[limit:]
            if not page.has_more or not page.last_id or page.last_id == after:
                break
            after = page.last_id
        deleted = 0
        for _created, file_id in owned:
            if cancel is not None and cancel.is_set():
                raise FilesApiCancelled()
            api.delete(file_id, cancel=cancel)
            deleted += 1
        return deleted


def _default_http_client(timeout: float) -> httpx.Client:
    # Direct to the configured origin: environment proxies are ignored so a
    # credential-bearing request can never be routed through an unrelated
    # intermediary by ambient configuration.
    return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False)


_stores: dict[str, FileStore] = {}
_stores_lock = threading.Lock()


def default_file_store(
    index_path: str | Path | None = None,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
) -> FileStore:
    """Process-wide store keyed by its durable index path and transport timeout."""
    path = Path(index_path) if index_path is not None else default_index_path()
    key = f"{path.resolve()}|{max(1.0, float(timeout_seconds)):.3f}"
    with _stores_lock:
        store = _stores.get(key)
        if store is None:
            store = FileStore(index_path=path, timeout_seconds=timeout_seconds)
            _stores[key] = store
        return store


def reset_default_file_stores() -> None:
    """Test seam: forget cached process-wide stores."""
    with _stores_lock:
        _stores.clear()
