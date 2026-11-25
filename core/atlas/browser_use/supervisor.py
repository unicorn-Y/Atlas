"""Dialog, frame and screenshot supervision over a duck-typed page backend.

The supervisor is the local evidence layer around a browser session that a
vault fill may write into:

* **Dialogs** — ``install_dialog_guard()`` registers one ``page.on("dialog")``
  handler (Playwright sync *or* async API).  Every dialog is recorded with its
  type, message and default value **already scrubbed**; the policy decides the
  response: ``auto_accept``, ``auto_dismiss`` or ``record_only`` (record and
  unblock the page with the same dismissal Playwright's no-listener default
  uses).  A prompt answer containing a registered vault credential is refused:
  the dialog is dismissed and a ``security`` event is appended instead of
  sending the credential back into the page.
* **Frames** — ``frames()`` reports every frame's url/origin/title and marks
  one outside the allowlist ``blocked``.  ``assert_origin()`` is the fail-closed
  gate a caller uses before acting on the page.
* **Screenshots** — ``screenshot()`` writes a PNG inside the isolated
  supervision directory and returns *metadata only* (path, byte count, size,
  sha256).  The origin is read before and after; a mismatch discards the file
  and answers ``SUPERVISION_ORIGIN_CHANGED``.  Pixels never enter a tool
  result.
* **Events** — one bounded ``deque`` of already-scrubbed records;
  ``events()`` returns copies and ``clear()`` empties it.

Nothing in this module accepts a credential as an argument; it borrows the
:class:`atlas.browser_use.vault.Vault` redaction boundary so page-originated
text is scrubbed before it is stored.  All failures are fixed codes/messages.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import struct
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from atlas.browser_use.vault import (
    Vault,
    VaultError,
    backend_origin,
    backend_origin_sync,
    normalize_origin,
)

log = logging.getLogger(__name__)

DIALOG_POLICY_RECORD_ONLY = "record_only"
DIALOG_POLICY_AUTO_DISMISS = "auto_dismiss"
DIALOG_POLICY_AUTO_ACCEPT = "auto_accept"
DIALOG_POLICIES = frozenset(
    {DIALOG_POLICY_RECORD_ONLY, DIALOG_POLICY_AUTO_DISMISS, DIALOG_POLICY_AUTO_ACCEPT}
)
DEFAULT_DIALOG_POLICY = DIALOG_POLICY_RECORD_ONLY
DEFAULT_EVENT_CAPACITY = 200

_ERROR_MESSAGES: dict[str, str] = {
    "SUPERVISION_BACKEND_UNAVAILABLE": "没有可监督的页面后端。",
    "SUPERVISION_ASYNC_REQUIRED": "事件循环运行中不能使用同步监督方法。",
    "SUPERVISION_ORIGIN_UNKNOWN": "无法读取当前页面 origin，已拒绝操作。",
    "SUPERVISION_ORIGIN_MISMATCH": "当前页面 origin 与期望不一致，已拒绝操作。",
    "SUPERVISION_ORIGIN_CHANGED": "页面 origin 在操作期间变化，证据已丢弃。",
    "SUPERVISION_SCREENSHOT_UNAVAILABLE": "该页面后端不支持截图。",
    "SUPERVISION_SCREENSHOT_FAILED": "截图失败，未返回任何图像内容。",
    "SUPERVISION_DIALOGS_UNAVAILABLE": "该页面后端不支持弹窗事件。",
}

ORIGIN_CHANGED = "SUPERVISION_ORIGIN_CHANGED"
ORIGIN_MISMATCH = "SUPERVISION_ORIGIN_MISMATCH"
ORIGIN_UNKNOWN = "SUPERVISION_ORIGIN_UNKNOWN"


class SupervisionError(RuntimeError):
    """One refused supervision operation with a stable code and fixed message."""

    def __init__(self, code: str, **details: Any) -> None:
        self.code = str(code)
        self.message = _ERROR_MESSAGES.get(
            self.code, _ERROR_MESSAGES["SUPERVISION_SCREENSHOT_FAILED"]
        )
        self.details = {
            key: value
            for key, value in details.items()
            if key not in {"code", "error"}
            and isinstance(value, (str, int, float, bool, type(None)))
        }
        super().__init__(self.message)

    def to_dict(self) -> dict[str, Any]:
        return {"success": False, "code": self.code, "error": self.message, **self.details}


def _error(code: str, **details: Any) -> dict[str, Any]:
    return SupervisionError(code, **details).to_dict()


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    value = getattr(obj, name, default)
    return value() if callable(value) else value


def _frame_id(frame: Any, index: int) -> str:
    for source in (frame, getattr(frame, "_impl_obj", None)):
        if source is None:
            continue
        guid = getattr(source, "_guid", None) or getattr(source, "guid", None)
        if isinstance(guid, str) and guid:
            return guid
    return f"frame-{index}"


def _png_size(data: bytes) -> tuple[int, int]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        try:
            width, height = struct.unpack(">II", data[16:24])
            return int(width), int(height)
        except struct.error:  # pragma: no cover - truncated header
            return 0, 0
    return 0, 0


class BrowserSupervisor:
    """Bounded dialog/frame/screenshot supervision for one page backend."""

    def __init__(
        self,
        backend: Any = None,
        *,
        vault: Vault | None = None,
        allow_origins: Any = (),
        supervision_dir: str | Path | None = None,
        dialog_policy: str = DEFAULT_DIALOG_POLICY,
        event_capacity: int = DEFAULT_EVENT_CAPACITY,
    ) -> None:
        if dialog_policy not in DIALOG_POLICIES:
            raise ValueError(f"unknown dialog policy {dialog_policy!r}")
        self._backend = backend
        self._vault = vault
        self._allow_origins = frozenset(
            origin for origin in (normalize_origin(item) for item in allow_origins) if origin
        )
        self._supervision_dir = Path(supervision_dir) if supervision_dir is not None else None
        self._dialog_policy = dialog_policy
        self._events: deque[dict[str, Any]] = deque(maxlen=max(1, int(event_capacity)))
        self._lock = threading.RLock()
        self._seq = 0
        self._dialog_installed = False
        self._last_frame_signature: tuple[Any, ...] = ()

    # -- state -------------------------------------------------------------
    @property
    def backend(self) -> Any:
        return self._backend

    @property
    def dialog_policy(self) -> str:
        with self._lock:
            return self._dialog_policy

    def set_dialog_policy(self, policy: str) -> None:
        if policy not in DIALOG_POLICIES:
            raise ValueError(f"unknown dialog policy {policy!r}")
        with self._lock:
            self._dialog_policy = policy

    @property
    def supervision_dir(self) -> Path:
        with self._lock:
            if self._supervision_dir is None:
                from atlas.config import DATA_ROOT

                self._supervision_dir = Path(DATA_ROOT) / "browser-use" / "supervision"
            return Path(self._supervision_dir)

    def allow_origins(self) -> list[str]:
        return sorted(self._allow_origins)

    # -- redaction / events ------------------------------------------------
    def _redact(self, value: Any) -> Any:
        if self._vault is not None:
            return self._vault.scrub(value)
        if isinstance(value, str) and value:
            try:
                from atlas.secrets_store import scrub_bare_tokens

                return scrub_bare_tokens(value)
            except Exception as exc:  # noqa: BLE001 - redaction is best effort here
                log.debug("supervisor.redact_failed", extra={"error_type": type(exc).__name__})
                return value
        return value

    def _scrub(self, value: Any) -> Any:
        if isinstance(value, Mapping):
            return {str(key): self._scrub(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._scrub(item) for item in value]
        return self._redact(value)

    def _record(self, kind: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            entry: dict[str, Any] = {"seq": self._seq, "kind": str(kind), "at": time.time()}
            entry.update(fields)
            entry = self._scrub(entry)
            self._events.append(entry)
            return dict(entry)

    def events(self, *, kind: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """Bounded, already-scrubbed event snapshot; latest ``limit`` when given."""
        with self._lock:
            snapshot = [dict(item) for item in self._events]
        if kind is not None:
            snapshot = [item for item in snapshot if item.get("kind") == kind]
        if limit is not None and limit >= 0:
            snapshot = snapshot[-int(limit):] if limit else []
        return [self._scrub(item) for item in snapshot]

    def clear(self) -> int:
        with self._lock:
            count = len(self._events)
            self._events.clear()
            return count

    def describe(self) -> dict[str, Any]:
        with self._lock:
            count = len(self._events)
            policy = self._dialog_policy
            installed = self._dialog_installed
        backend_name = str(getattr(self._backend, "name", "") or "")
        return {
            "backend": backend_name,
            "dialog_policy": policy,
            "dialog_guard": installed,
            "allow_origins": sorted(self._allow_origins),
            "events": count,
            "supervision_dir": str(self.supervision_dir),
        }

    # -- dialogs -----------------------------------------------------------
    def install_dialog_guard(self) -> dict[str, Any]:
        """Register the one dialog handler; safe to call more than once."""
        with self._lock:
            if self._dialog_installed:
                return {"installed": True, "already": True, "policy": self._dialog_policy}
        backend = self._backend
        if backend is None:
            return {"installed": False, "code": "SUPERVISION_BACKEND_UNAVAILABLE",
                    "error": _ERROR_MESSAGES["SUPERVISION_BACKEND_UNAVAILABLE"]}
        register = getattr(backend, "on_dialog", None)
        if not callable(register):
            page = getattr(backend, "page", None)
            on = getattr(page, "on", None)
            if callable(on):
                register = lambda handler: on("dialog", handler)  # noqa: E731 - local adapter
            elif callable(getattr(backend, "on", None)):
                register = lambda handler: backend.on("dialog", handler)  # noqa: E731
        if not callable(register):
            return {"installed": False, "code": "SUPERVISION_DIALOGS_UNAVAILABLE",
                    "error": _ERROR_MESSAGES["SUPERVISION_DIALOGS_UNAVAILABLE"]}
        try:
            register(self._handle_dialog)
        except Exception as exc:  # noqa: BLE001 - registration failure is fixed text
            log.debug("supervisor.dialog_guard_failed", extra={"error_type": type(exc).__name__})
            return {"installed": False, "code": "SUPERVISION_DIALOGS_UNAVAILABLE",
                    "error": _ERROR_MESSAGES["SUPERVISION_DIALOGS_UNAVAILABLE"]}
        with self._lock:
            self._dialog_installed = True
            policy = self._dialog_policy
        return {"installed": True, "already": False, "policy": policy}

    def capture_dialogs(self) -> list[dict[str, Any]]:
        """Polling accessor for the dialogs the guard recorded."""
        return self.events(kind="dialog")

    def _handle_dialog(self, dialog: Any) -> None:
        try:
            dtype = str(_attr(dialog, "type", "") or "").lower()
            message = str(_attr(dialog, "message", "") or "")
            default_value = str(_attr(dialog, "default_value", "") or "")
        except Exception as exc:  # noqa: BLE001 - malformed dialog is not answered
            log.debug("supervisor.dialog_read_failed", extra={"error_type": type(exc).__name__})
            return

        with self._lock:
            policy = self._dialog_policy
        contains_secret = bool(
            self._vault is not None
            and (self._vault.contains_secret(message) or self._vault.contains_secret(default_value))
        )
        accept = getattr(dialog, "accept", None)
        dismiss = getattr(dialog, "dismiss", None)
        handled = False
        action = "none"
        refused_reason = ""
        try:
            if policy == DIALOG_POLICY_AUTO_ACCEPT:
                secret_answer = bool(
                    dtype == "prompt"
                    and self._vault is not None
                    and self._vault.contains_secret(default_value)
                )
                if secret_answer:
                    # Never post a registered credential back into the page as a
                    # prompt answer: dismiss and record a security event.
                    self._fire(dismiss)
                    handled, action, refused_reason = True, "dismiss", "secret_in_prompt_answer"
                    self._record(
                        "security",
                        topic="dialog_prompt_secret_refused",
                        dialog_type=dtype,
                    )
                elif dtype == "prompt":
                    self._fire(accept, default_value)
                    handled, action = True, "accept"
                else:
                    self._fire(accept)
                    handled, action = True, "accept"
            else:
                # auto_dismiss and record_only both unblock the page by
                # dismissing; record_only never invents an answer.
                self._fire(dismiss)
                handled, action = True, "dismiss"
        except Exception as exc:  # noqa: BLE001 - a response failure is recorded, not raised
            log.debug("supervisor.dialog_response_failed", extra={"error_type": type(exc).__name__})
            handled, action = False, "failed"

        self._record(
            "dialog",
            dialog_type=dtype,
            message=message,
            default_value=default_value,
            handled=handled,
            action=action,
            policy=policy,
            message_contains_secret=contains_secret,
            refused_reason=refused_reason,
        )

    @staticmethod
    def _fire(method: Any, *args: Any) -> None:
        """Call a Playwright dialog responder; schedule it on the async API."""
        if not callable(method):
            return
        value = method(*args)
        if not inspect.isawaitable(value):
            return
        try:
            asyncio.ensure_future(value)
        except RuntimeError:
            if inspect.iscoroutine(value):
                value.close()

    # -- frames ------------------------------------------------------------
    def frames(self) -> list[dict[str, Any]]:
        """Synchronous frame snapshot; ``[]`` when the backend cannot list frames.

        Never routes through ``asyncio.run``: Playwright's sync API already runs
        an event loop in this thread.  An async-only backend raises
        ``SUPERVISION_ASYNC_REQUIRED``; use :meth:`frames_async`.
        """
        backend = self._backend
        if backend is None:
            return []
        try:
            objects = self._frame_objects_sync(backend)
        except VaultError as exc:
            if exc.code == "VAULT_ASYNC_REQUIRED":
                raise SupervisionError("SUPERVISION_ASYNC_REQUIRED") from None
            return []
        except SupervisionError:
            raise
        except Exception as exc:  # noqa: BLE001 - a broken frame tree is empty
            log.debug("supervisor.frames_failed", extra={"error_type": type(exc).__name__})
            return []
        page = getattr(backend, "page", None)
        main_frame = getattr(page, "main_frame", None) if page is not None else None
        return self._snapshot_frames(objects, main_frame, self._frame_titles_sync(objects))

    async def frames_async(self) -> list[dict[str, Any]]:
        backend = self._backend
        if backend is None:
            return []
        try:
            objects = await self._frame_objects_async(backend)
        except Exception as exc:  # noqa: BLE001 - frame listing failure
            log.debug("supervisor.frame_list_failed", extra={"error_type": type(exc).__name__})
            return []
        page = getattr(backend, "page", None)
        main_frame = getattr(page, "main_frame", None) if page is not None else None
        return self._snapshot_frames(objects, main_frame, await self._frame_titles_async(objects))

    @staticmethod
    def _frame_objects_sync(backend: Any) -> list[Any]:
        objects = getattr(backend, "frames", None)
        if callable(objects):
            value = objects()
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise VaultError("VAULT_ASYNC_REQUIRED")
        else:
            page = getattr(backend, "page", None)
            value = list(getattr(page, "frames", []) or []) if page is not None else []
        return list(value or [])

    @staticmethod
    async def _frame_objects_async(backend: Any) -> list[Any]:
        objects = getattr(backend, "frames", None)
        if callable(objects):
            value = objects()
            if inspect.isawaitable(value):
                value = await value
        else:
            page = getattr(backend, "page", None)
            value = list(getattr(page, "frames", []) or []) if page is not None else []
        return list(value or [])

    @staticmethod
    def _frame_titles_sync(objects: list[Any]) -> list[str]:
        titles: list[str] = []
        for frame in objects:
            try:
                reported = _attr(frame, "title", "")
            except Exception:  # noqa: BLE001 - a frame without a title is fine
                reported = ""
            if inspect.isawaitable(reported):
                if inspect.iscoroutine(reported):
                    reported.close()
                reported = ""
            titles.append(str(reported or ""))
        return titles

    @staticmethod
    async def _frame_titles_async(objects: list[Any]) -> list[str]:
        titles: list[str] = []
        for frame in objects:
            try:
                reported = _attr(frame, "title", "")
                if inspect.isawaitable(reported):
                    reported = await reported
            except Exception:  # noqa: BLE001 - a frame without a title is fine
                reported = ""
            titles.append(str(reported or ""))
        return titles

    def _snapshot_frames(
        self, objects: list[Any], main_frame: Any, titles: list[str]
    ) -> list[dict[str, Any]]:
        snapshot: list[dict[str, Any]] = []
        for index, frame in enumerate(objects):
            try:
                url = str(getattr(frame, "url", "") or "")
            except Exception:  # noqa: BLE001 - detached frame
                url = ""
            origin = normalize_origin(url)
            parent = getattr(frame, "parent_frame", None)
            is_main = frame is main_frame if main_frame is not None else parent is None
            allowed = self._origin_allowed(origin)
            snapshot.append(
                {
                    "frame_id": _frame_id(frame, index),
                    "name": self._redact(str(_attr(frame, "name", "") or "")),
                    "url": self._redact(url),
                    "origin": self._redact(origin),
                    "title": self._redact(titles[index] if index < len(titles) else ""),
                    "is_main": bool(is_main),
                    "allowed": allowed,
                    "status": "allowed" if allowed else "blocked",
                }
            )
        self._note_frames(snapshot)
        return snapshot

    def _origin_allowed(self, origin: str | None) -> bool:
        if not self._allow_origins:
            return True  # no allowlist configured = no classification restriction
        return origin is not None and origin in self._allow_origins

    def _note_frames(self, snapshot: list[dict[str, Any]]) -> None:
        signature = tuple((item.get("origin"), item.get("allowed")) for item in snapshot)
        with self._lock:
            changed = signature != self._last_frame_signature
            if changed:
                self._last_frame_signature = signature
        if changed:
            self._record(
                "frame",
                frames=len(snapshot),
                blocked=[item["origin"] for item in snapshot if not item["allowed"]],
            )

    # -- origin ------------------------------------------------------------
    def origin(self) -> str | None:
        if self._backend is None:
            return None
        try:
            return backend_origin_sync(self._backend)
        except VaultError as exc:
            if exc.code == "VAULT_ASYNC_REQUIRED":
                raise SupervisionError("SUPERVISION_ASYNC_REQUIRED") from None
            raise SupervisionError(ORIGIN_UNKNOWN) from None

    async def origin_async(self) -> str | None:
        if self._backend is None:
            return None
        return await backend_origin(self._backend)

    def assert_origin(self, expected: object) -> str:
        """Fail closed unless the page's exact origin equals ``expected``."""
        wanted = normalize_origin(expected)
        if not wanted:
            raise SupervisionError(ORIGIN_UNKNOWN, expected=str(expected or ""))
        actual = self.origin()
        if not actual:
            raise SupervisionError(ORIGIN_UNKNOWN)
        if actual != wanted:
            raise SupervisionError(ORIGIN_MISMATCH, expected=wanted, actual=actual)
        return actual

    async def assert_origin_async(self, expected: object) -> str:
        wanted = normalize_origin(expected)
        if not wanted:
            raise SupervisionError(ORIGIN_UNKNOWN, expected=str(expected or ""))
        actual = await self.origin_async()
        if not actual:
            raise SupervisionError(ORIGIN_UNKNOWN)
        if actual != wanted:
            raise SupervisionError(ORIGIN_MISMATCH, expected=wanted, actual=actual)
        return actual

    # -- screenshots -------------------------------------------------------
    def screenshot(self, *, full_page: bool = False) -> dict[str, Any]:
        """Capture one local PNG; the result carries metadata only.

        Synchronous on purpose: Playwright's sync API already drives an event
        loop, so this path never calls ``asyncio.run``.
        """
        backend = self._backend
        if backend is None:
            return _error("SUPERVISION_BACKEND_UNAVAILABLE")
        try:
            before = backend_origin_sync(backend)
        except VaultError as exc:
            return (
                _error("SUPERVISION_ASYNC_REQUIRED")
                if exc.code == "VAULT_ASYNC_REQUIRED"
                else _error(ORIGIN_UNKNOWN)
            )
        if not before:
            return _error(ORIGIN_UNKNOWN)
        try:
            path = self._screenshot_path()
        except SupervisionError as exc:
            return exc.to_dict()
        try:
            data = self._capture_sync(backend, path, full_page=full_page)
            payload = self._store_capture(path, data)
        except SupervisionError as exc:
            self._discard(path)
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - a capture failure never leaks pixels
            log.debug(
                "supervisor.screenshot_capture_failed",
                extra={"error_type": type(exc).__name__},
            )
            self._discard(path)
            return _error("SUPERVISION_SCREENSHOT_FAILED")
        try:
            after = backend_origin_sync(backend)
        except VaultError:
            after = None
        if after != before:
            self._discard(path)
            self._record(
                "origin",
                topic="screenshot_origin_changed",
                before=before,
                after=after or "",
            )
            return _error(ORIGIN_CHANGED, origin_before=before, origin_after=after or "")
        return self._screenshot_metadata(path, payload, before)

    async def screenshot_async(self, *, full_page: bool = False) -> dict[str, Any]:
        backend = self._backend
        if backend is None:
            return _error("SUPERVISION_BACKEND_UNAVAILABLE")
        before = await backend_origin(backend)
        if not before:
            return _error(ORIGIN_UNKNOWN)
        try:
            path = self._screenshot_path()
        except SupervisionError as exc:
            return exc.to_dict()
        try:
            data = await self._capture(backend, path, full_page=full_page)
            payload = self._store_capture(path, data)
        except SupervisionError as exc:
            self._discard(path)
            return exc.to_dict()
        except Exception as exc:  # noqa: BLE001 - a capture failure never leaks pixels
            log.debug(
                "supervisor.screenshot_capture_failed",
                extra={"error_type": type(exc).__name__},
            )
            self._discard(path)
            return _error("SUPERVISION_SCREENSHOT_FAILED")
        after = await backend_origin(backend)
        if after != before:
            self._discard(path)
            self._record(
                "origin",
                topic="screenshot_origin_changed",
                before=before,
                after=after or "",
            )
            return _error(ORIGIN_CHANGED, origin_before=before, origin_after=after or "")
        return self._screenshot_metadata(path, payload, before)

    @staticmethod
    def _store_capture(path: Path, data: bytes) -> bytes:
        if not path.exists():
            if not data:
                raise SupervisionError("SUPERVISION_SCREENSHOT_FAILED")
            path.write_bytes(bytes(data))
        return path.read_bytes()

    def _screenshot_metadata(self, path: Path, payload: bytes, origin: str) -> dict[str, Any]:
        width, height = _png_size(payload)
        result = {
            "success": True,
            "path": str(path),
            "bytes": len(payload),
            "width": width,
            "height": height,
            "sha256": hashlib.sha256(payload).hexdigest(),
            "captured_at": time.time(),
            "origin": origin,
        }
        self._record(
            "screenshot",
            path=str(path),
            bytes=len(payload),
            width=width,
            height=height,
            sha256=result["sha256"],
            origin=origin,
        )
        return result

    def _screenshot_path(self) -> Path:
        directory = self.supervision_dir
        directory.mkdir(parents=True, exist_ok=True)
        candidate = (directory / f"shot-{uuid.uuid4().hex}.png").resolve()
        if candidate.parent != directory.resolve():
            raise SupervisionError("SUPERVISION_SCREENSHOT_FAILED")
        return candidate

    @staticmethod
    def _shooter(backend: Any) -> Any:
        shoot = getattr(backend, "screenshot", None)
        if not callable(shoot):
            page = getattr(backend, "page", None)
            shoot = getattr(page, "screenshot", None) if page is not None else None
        if not callable(shoot):
            raise SupervisionError("SUPERVISION_SCREENSHOT_UNAVAILABLE")
        return shoot

    def _capture_sync(self, backend: Any, path: Path, *, full_page: bool) -> bytes:
        shoot = self._shooter(backend)
        try:
            value = shoot(str(path), full_page=bool(full_page))
        except TypeError:
            value = shoot(str(path))
        if inspect.isawaitable(value):
            if inspect.iscoroutine(value):
                value.close()
            raise SupervisionError("SUPERVISION_ASYNC_REQUIRED")
        return bytes(value) if isinstance(value, (bytes, bytearray)) else b""

    async def _capture(self, backend: Any, path: Path, *, full_page: bool) -> bytes:
        shoot = self._shooter(backend)
        try:
            value = shoot(str(path), full_page=bool(full_page))
        except TypeError:
            value = shoot(str(path))
        if inspect.isawaitable(value):
            value = await value
        return bytes(value) if isinstance(value, (bytes, bytearray)) else b""

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - Windows file lock
            log.debug("supervisor.discard_failed", extra={"error_type": type(exc).__name__})


__all__ = [
    "DEFAULT_DIALOG_POLICY",
    "DEFAULT_EVENT_CAPACITY",
    "DIALOG_POLICIES",
    "DIALOG_POLICY_AUTO_ACCEPT",
    "DIALOG_POLICY_AUTO_DISMISS",
    "DIALOG_POLICY_RECORD_ONLY",
    "ORIGIN_CHANGED",
    "ORIGIN_MISMATCH",
    "ORIGIN_UNKNOWN",
    "BrowserSupervisor",
    "SupervisionError",
]
