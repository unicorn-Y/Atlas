"""DeepSeek Files API transport (upload, list, delete).

The Files API exposes Anthropic-style ``/v1/files`` resources and image
references by ``file_id``. This module is deliberately transport-only: it
owns the wire contract, limit constants and error taxonomy. Upload reuse and
durable indexing live in :mod:`atlas.models.file_store`.

Contract highlights (parity with the reference harness):

- expiry must be between ``MIN_FILE_EXPIRY_SECONDS`` and
  ``MAX_FILE_EXPIRY_SECONDS`` (1 hour to 30 days);
- one upload is capped at ``MAX_FILE_UPLOAD_BYTES`` (128 MiB);
- provider namespaces are bounded by ``MAX_STORED_FILE_COUNT`` (10,000) and
  ``MAX_STORED_FILE_BYTES`` (25 GiB);
- HTTP errors map to ``AUTH`` (401/403), ``RATE_LIMIT`` (429), ``SERVER``
  (5xx) and ``FILES_API`` (everything else); a malformed body is
  ``INVALID_RESPONSE`` and a transport failure is ``TRANSPORT``;
- requests go directly to the configured root and never follow redirects, so
  the API key cannot be replayed to another origin.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

MIN_FILE_EXPIRY_SECONDS = 3_600
"""Minimum provider-supported file lifetime (1 hour)."""

MAX_FILE_EXPIRY_SECONDS = 2_592_000
"""Maximum provider-supported file lifetime (30 days)."""

MAX_FILE_UPLOAD_BYTES = 128 * 1024 * 1024
"""Maximum Files API upload size (128 MiB)."""

MAX_STORED_FILE_COUNT = 10_000
"""Current per-key file-count quota."""

MAX_STORED_FILE_BYTES = 25 * 1024 * 1024 * 1024
"""Current per-key storage quota (25 GiB)."""

FILES_API_BETA = "files-api-2025-04-14"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_TIMEOUT_SECONDS = 120.0

ERROR_AUTH = "AUTH"
ERROR_RATE_LIMIT = "RATE_LIMIT"
ERROR_SERVER = "SERVER"
ERROR_FILES_API = "FILES_API"
ERROR_INVALID_RESPONSE = "INVALID_RESPONSE"
ERROR_INVALID_REQUEST = "INVALID_REQUEST"
ERROR_TRANSPORT = "TRANSPORT"
ERROR_ABORTED = "ABORTED"

_QUOTA_PATTERN = re.compile(
    r"(?:quota|storage|stored files|file count|too many files)", re.IGNORECASE,
)


class FilesApiError(Exception):
    """One Files API failure with the HTTP status retained for recovery policy."""

    def __init__(
        self,
        message: str,
        code: str = ERROR_FILES_API,
        *,
        status: int | None = None,
        detail: str = "",
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.detail = detail
        if cause is not None:
            self.__cause__ = cause

    def __str__(self) -> str:
        return f"{self.code}: {super().__str__()}"


class FilesApiCancelledError(FilesApiError):
    """The caller aborted its wait and no waiter remained for the upload."""

    def __init__(self, message: str = "DeepSeek file upload was cancelled.") -> None:
        super().__init__(message, ERROR_ABORTED)


# Short alias kept for call sites that read naturally without the suffix.
FilesApiCancelled = FilesApiCancelledError


@dataclass(frozen=True)
class FilesFile:
    """Validated provider file metadata."""

    id: str
    bytes: int
    created_at: int
    filename: str
    mime_type: str
    expires_at: int | None = None


@dataclass(frozen=True)
class FilesPage:
    """One page returned by ``GET /files``."""

    data: tuple[FilesFile, ...]
    first_id: str | None
    last_id: str | None
    has_more: bool


def files_api_root(base_url: str) -> str:
    """Resolve the Files resource root without duplicating an explicit ``/v1``.

    The root always comes from the configured endpoint; callers must not pass a
    gateway-derived URL or a credential-bearing URL of their own.
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("DeepSeek Files API base URL is not configured")
    parsed = urlsplit(base)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("DeepSeek Files API base URL must be an HTTP(S) origin")
    path = parsed.path.rstrip("/")
    return base if path.endswith("/v1") else f"{base}/v1"


def validate_upload_size(size: int) -> None:
    """Reject one upload larger than the provider limit before any network I/O."""
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise FilesApiError("DeepSeek upload size is invalid.", ERROR_INVALID_REQUEST)
    if size > MAX_FILE_UPLOAD_BYTES:
        raise FilesApiError(
            f"DeepSeek Files API upload exceeds {MAX_FILE_UPLOAD_BYTES // (1024 * 1024)} MiB.",
            ERROR_INVALID_REQUEST,
        )


def validate_expiry(seconds: int) -> int:
    """Validate and return one provider-supported expiry in seconds."""
    if (not isinstance(seconds, int) or isinstance(seconds, bool)
            or seconds < MIN_FILE_EXPIRY_SECONDS or seconds > MAX_FILE_EXPIRY_SECONDS):
        raise FilesApiError(
            "DeepSeek file expiry must be between 3600 and 2592000 seconds.",
            ERROR_INVALID_REQUEST,
        )
    return seconds


def is_files_quota_error(error: BaseException | None) -> bool:
    """Whether an upload failure reports a provider storage or file-count quota."""
    if not isinstance(error, FilesApiError):
        return False
    return bool(_QUOTA_PATTERN.search(f"{error.detail} {error}"))


def _error_code_for_status(status: int) -> str:
    if status in {401, 403}:
        return ERROR_AUTH
    if status == 429:
        return ERROR_RATE_LIMIT
    if status >= 500:
        return ERROR_SERVER
    return ERROR_FILES_API


def _invalid_response(operation: str, status: int | None = None) -> FilesApiError:
    suffix = f" (HTTP {status})" if status is not None else ""
    return FilesApiError(
        f"DeepSeek Files API returned an invalid {operation} response{suffix}.",
        ERROR_INVALID_RESPONSE,
        status=status,
    )


def _response_json(response: httpx.Response, operation: str) -> Any:
    """Decode a successful body; malformed JSON is INVALID_RESPONSE."""
    try:
        return response.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise _invalid_response(operation, response.status_code) from exc


def _provider_error_detail(value: Any) -> tuple[str | None, str]:
    """Extract provider ``message``/``type``/``code`` for classification only."""
    if not isinstance(value, dict):
        return None, ""
    error = value.get("error")
    if not isinstance(error, dict):
        return None, ""
    message = error.get("message")
    parts = [error.get("code"), error.get("type"), message]
    detail = " ".join(str(part) for part in parts if isinstance(part, str))
    return (message if isinstance(message, str) else None), detail


def _parse_created_at(value: Any) -> int:
    if not isinstance(value, str) or not value:
        raise _invalid_response("file")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _invalid_response("file") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp())


def parse_file_object(value: Any, operation: str = "file") -> FilesFile:
    """Validate one provider file object; unknown shapes are INVALID_RESPONSE."""
    if not isinstance(value, dict):
        raise _invalid_response(operation)
    file_id = value.get("id")
    size = value.get("size_bytes")
    created_at = value.get("created_at")
    filename = value.get("filename")
    if (not isinstance(file_id, str) or not file_id
            or value.get("type") != "file"
            or not isinstance(value.get("mime_type"), str)
            or not isinstance(size, int) or isinstance(size, bool) or size < 0
            or not isinstance(filename, str) or not filename):
        raise _invalid_response(operation)
    return FilesFile(
        id=file_id,
        bytes=size,
        created_at=_parse_created_at(created_at),
        filename=filename,
        mime_type=str(value.get("mime_type")),
    )


def parse_file_page(value: Any) -> FilesPage:
    """Validate one ``GET /files`` page."""
    if not isinstance(value, dict):
        raise _invalid_response("list")
    data = value.get("data")
    first_id = value.get("first_id")
    last_id = value.get("last_id")
    has_more = value.get("has_more")
    if (not isinstance(data, list) or not isinstance(has_more, bool)
            or (first_id is not None and not isinstance(first_id, str))
            or (last_id is not None and not isinstance(last_id, str))):
        raise _invalid_response("list")
    return FilesPage(
        data=tuple(parse_file_object(item, "list") for item in data),
        first_id=first_id,
        last_id=last_id,
        has_more=has_more,
    )


class FilesApiClient:
    """Direct Files API client rooted at the configured endpoint.

    ``http_client`` is injectable so a shared upload can close the socket when
    every waiter cancels. Redirects are always refused: a 3xx is reported as a
    Files API failure and its ``Location`` is never contacted.
    """

    def __init__(
        self,
        base_url: str,
        headers: Mapping[str, str],
        *,
        http_client: httpx.Client | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.root = files_api_root(base_url)
        merged = {"anthropic-version": ANTHROPIC_VERSION, "anthropic-beta": FILES_API_BETA}
        for name, value in (headers or {}).items():
            if value is not None:
                merged[str(name)] = str(value)
        self.headers = merged
        self._http = http_client
        self.timeout = max(1.0, float(timeout))

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        owns_client = self._http is None
        client = self._http or httpx.Client(
            timeout=self.timeout, follow_redirects=False, trust_env=False,
        )
        try:
            response = client.request(
                method,
                f"{self.root}{path}",
                headers=dict(self.headers),
                follow_redirects=False,
                **kwargs,
            )
        except httpx.TimeoutException as exc:
            raise FilesApiError(
                "DeepSeek Files API request timed out.", ERROR_TRANSPORT, cause=exc,
            ) from exc
        except (httpx.HTTPError, RuntimeError, OSError) as exc:
            raise FilesApiError(
                "DeepSeek Files API transport failed.", ERROR_TRANSPORT, cause=exc,
            ) from exc
        finally:
            if owns_client:
                client.close()
        if 300 <= response.status_code < 400:
            # The transport never follows this; report it explicitly so a
            # gateway redirect is visible instead of looking like a 2xx.
            raise FilesApiError(
                f"DeepSeek Files API refused a redirect (HTTP {response.status_code}).",
                ERROR_FILES_API,
                status=response.status_code,
                detail="redirect refused",
            )
        if not response.is_success:
            try:
                parsed = response.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                parsed = None
            message, detail = _provider_error_detail(parsed)
            raise FilesApiError(
                message or f"DeepSeek Files API error (HTTP {response.status_code}).",
                _error_code_for_status(response.status_code),
                status=response.status_code,
                detail=detail,
            )
        return response

    def upload(
        self,
        data: Any,
        media_type: str,
        filename: str,
        expires_after_seconds: int,
        *,
        cancel: Any = None,
    ) -> FilesFile:
        """Upload one image with an explicit expiry and return its file object."""
        validate_upload_size(len(data))
        validate_expiry(expires_after_seconds)
        if cancel is not None and cancel.is_set():
            raise FilesApiCancelled()
        response = self._request(
            "POST",
            "/files",
            data={
                "expires_after[anchor]": "created_at",
                "expires_after[seconds]": str(expires_after_seconds),
            },
            files={"file": (filename, bytes(data), media_type)},
        )
        file = parse_file_object(_response_json(response, "upload"), "upload")
        return FilesFile(
            id=file.id,
            bytes=file.bytes,
            created_at=file.created_at,
            filename=file.filename,
            mime_type=file.mime_type,
            expires_at=file.created_at + expires_after_seconds,
        )

    def list(
        self,
        *,
        after: str | None = None,
        limit: int | None = None,
        cancel: Any = None,
    ) -> FilesPage:
        """List one provider-ordered page of files."""
        if cancel is not None and cancel.is_set():
            raise FilesApiCancelled()
        params: dict[str, Any] = {}
        if after is not None:
            params["after_id"] = after
        if limit is not None:
            params["limit"] = int(limit)
        response = self._request("GET", "/files", params=params)
        return parse_file_page(_response_json(response, "list"))

    def delete(self, file_id: str, *, cancel: Any = None) -> None:
        """Delete one provider file and validate the deletion receipt."""
        if cancel is not None and cancel.is_set():
            raise FilesApiCancelled()
        if not isinstance(file_id, str) or not file_id:
            raise FilesApiError("DeepSeek file id is invalid.", ERROR_INVALID_REQUEST)
        response = self._request("DELETE", f"/files/{file_id}")
        value = _response_json(response, "delete")
        if (not isinstance(value, dict) or value.get("id") != file_id
                or value.get("type") != "file_deleted"):
            raise _invalid_response("delete")
