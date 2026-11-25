"""Thread-safe emergency stop with process subscribers and async guarded work."""

from __future__ import annotations
import asyncio
import inspect
import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Awaitable, Callable

_lock = threading.RLock()
_update_lock = threading.Lock()
_engaged = False
_reason = None
_subscribers: dict[int, Callable[[], None]] = {}
_next = 0
_path_error = None


def _data_root() -> Path:
    from atlas.config import DATA_ROOT

    return DATA_ROOT


def sentinel_path() -> Path:
    override = os.environ.get("ATLAS_ESTOP_FILE")
    if override:
        return Path(override).expanduser()
    data = os.environ.get("ATLAS_DATA_DIR")
    return (Path(data) if data else _data_root()) / "ESTOP"


def is_engaged() -> bool:
    with _lock:
        memory = _engaged
        error = _path_error
    if memory or error:
        return True
    try:
        return sentinel_path().exists()
    except OSError:
        return True


def _notify() -> None:
    with _lock:
        callbacks = list(_subscribers.values())
    for callback in callbacks:
        try:
            callback()
        except Exception:
            pass


def subscribe(callback: Callable[[], None]) -> Callable[[], None]:
    global _next
    with _lock:
        _next += 1
        key = _next
        _subscribers[key] = callback

    def unsubscribe():
        with _lock:
            _subscribers.pop(key, None)

    return unsubscribe


def engage(reason: str | None = None) -> dict:
    global _engaged, _reason, _path_error
    state = {
        "engaged": True,
        "reason": (reason or "")[:500] or None,
        "engaged_at": datetime.now(timezone.utc).isoformat(),
    }
    with _update_lock:
        with _lock:
            _engaged = True
            _reason = state["reason"]
            _path_error = None
        # Stop current work before the sentinel write and fsync.
        _notify()
        path = sentinel_path()
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            with _lock:
                _path_error = type(exc).__name__
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
        return {**state, "persisted": _path_error is None}


def disengage() -> dict:
    global _engaged, _reason, _path_error
    with _update_lock:
        try:
            sentinel_path().unlink(missing_ok=True)
        except OSError as exc:
            with _lock:
                _path_error = type(exc).__name__
                _engaged = True
                return {"engaged": True, "reason": _reason, "error": _path_error}
        with _lock:
            _path_error = None
            _engaged = False
            _reason = None
    return {"engaged": False, "reason": None}


def state() -> dict:
    if not is_engaged():
        return {"engaged": False, "reason": None}
    try:
        value = json.loads(sentinel_path().read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return {
                "engaged": True,
                "reason": value.get("reason"),
                "engaged_at": value.get("engaged_at"),
            }
    except (OSError, ValueError):
        pass
    with _lock:
        return {"engaged": True, "reason": _reason, "error": _path_error}


async def run_guarded(
    awaitable: Awaitable,
    cancel_event: asyncio.Event | None = None,
    *,
    settle_on_cancel: bool = False,
    file_check_interval: float = 0.25,
):
    """Run work until local, user, or sentinel-file E-Stop; always run work finalizers."""
    if is_engaged() or (cancel_event is not None and cancel_event.is_set()):
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.CancelledError("emergency stop or user cancellation")
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()

    def request_cancel():
        try:
            loop.call_soon_threadsafe(stop.set)
        except RuntimeError:
            pass

    remove = subscribe(request_cancel)

    async def monitor_file():
        while not stop.is_set():
            if is_engaged() or (cancel_event is not None and cancel_event.is_set()):
                stop.set()
                return
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0.05, file_check_interval))
            except asyncio.TimeoutError:
                pass

    async def admitted():
        if stop.is_set() or is_engaged():
            if hasattr(awaitable, "close"):
                awaitable.close()
            raise asyncio.CancelledError("emergency stop engaged")
        return await awaitable

    watcher = asyncio.create_task(monitor_file())
    work = asyncio.create_task(admitted())
    waiters = {work, asyncio.create_task(stop.wait())}
    try:
        done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if work in done and not stop.is_set():
            return work.result()
        raise asyncio.CancelledError("emergency stop or user cancellation")
    except asyncio.CancelledError:
        work.cancel()
        if settle_on_cancel:
            # ToolScheduler catches cancellation and returns terminal audit receipts.
            return await work
        await asyncio.gather(work, return_exceptions=True)
        raise
    finally:
        remove()
        watcher.cancel()
        for pending in waiters:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(watcher, *waiters, return_exceptions=True)
        if (
            inspect.iscoroutine(awaitable)
            and inspect.getcoroutinestate(awaitable) == inspect.CORO_CREATED
        ):
            awaitable.close()
