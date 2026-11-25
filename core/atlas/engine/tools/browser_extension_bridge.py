"""Loopback WebSocket bridge for the Atlas MV3 browser controller.

Only Chrome debugging commands are relayed. The extension authenticates with a
short pairing code, after which the code rotates and a bearer token is retained
in Atlas settings. No page content is logged by this module.

Security contract (PACK-32):

- **Strict Origin allowlist at the handshake.**  ``process_request`` refuses any
  connection whose ``Origin`` is not an extension origin (or an operator
  allowlist entry).  The allowlist is configurable through
  ``ATLAS_BROWSER_EXTENSION_ORIGINS`` (comma separated; ``prefix*`` entries are
  prefixes) and ``browser.extension_allowed_origins``; a bare ``*`` is never
  honoured.  ``_handle_socket`` re-checks the same rule as defence in depth.
- **Pairing brute-force guard with exponential backoff.**  Five wrong codes
  inside one window lock pairing; each subsequent exhausted window doubles the
  lock (30s, 60s, 120s ... capped at 15 min) and rotates the code.  While locked
  even the correct code is refused with ``code: PAIR_LOCKED`` and a retry hint.
- **Liveness is refreshed by authenticated ``ping`` frames.**  The extension
  sends one every 12 s; without the refresh a healthy connection would look dead
  after the heartbeat window (default 45 s).  Only the currently authenticated
  socket may renew liveness.

The bridge is the *only* process that owns the extension websocket; the unified
runtime's ``ExtensionDriver`` opens logical sessions on this connection instead
of dialling a second one.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import os
import secrets
import threading
import time
from concurrent.futures import Future
from http import HTTPStatus
from typing import Any

log = logging.getLogger(__name__)

_LOCK = threading.RLock()
_LOOP: asyncio.AbstractEventLoop | None = None
_SERVER: Any = None
_SERVER_THREAD: threading.Thread | None = None
_SERVER_READY = threading.Event()
_SERVER_ERROR = ""
_SOCKET: Any = None
_PENDING: dict[str, Future] = {}
_LAST_SEEN = 0.0
_CONNECTION_GENERATION = 0
_PORT = int(os.environ.get("ATLAS_BROWSER_EXTENSION_PORT", "8766"))

#: Extension schemes are the default allowlist.  A normal web page reaching the
#: loopback port presents ``http(s)://`` and is refused before it can try a
#: pairing code (DNS-rebinding / localhost-probing defence).
_DEFAULT_ORIGIN_PREFIXES = (
    "chrome-extension://*",
    "moz-extension://*",
    "edge-extension://*",
)
_ALLOWED_ORIGIN_PREFIXES = _DEFAULT_ORIGIN_PREFIXES  # compatibility surface
_ORIGINS_ENV = "ATLAS_BROWSER_EXTENSION_ORIGINS"
_ALLOW_MISSING_ORIGIN_ENV = "ATLAS_BROWSER_EXTENSION_ALLOW_NO_ORIGIN"
_HEARTBEAT_ENV = "ATLAS_BROWSER_EXTENSION_HEARTBEAT_SECONDS"
_CALL_TIMEOUT_ENV = "ATLAS_BROWSER_EXTENSION_CALL_TIMEOUT_SECONDS"

_HEARTBEAT_TIMEOUT_SECONDS = 45.0
_HEARTBEAT_MIN_SECONDS = 0.2
_HEARTBEAT_MAX_SECONDS = 3600.0
_CALL_TIMEOUT_SECONDS = 45.0

#: Pairing brute-force guard.  ``_PAIR_LOCK_SECONDS`` is the base window and is
#: kept for callers/scripts that inspected it; the effective window is
#: exponential (``_PAIR_BASE_LOCK_SECONDS * 2 ** (level - 1)``).
_PAIR_FAILURE_LIMIT = 5
_PAIR_BASE_LOCK_SECONDS = 30.0
_PAIR_LOCK_MAX_SECONDS = 900.0
_PAIR_LOCK_SECONDS = _PAIR_BASE_LOCK_SECONDS
_PAIR_FAILURES = 0
_PAIR_LOCK_UNTIL = 0.0
_PAIR_LOCK_LEVEL = 0


def _truthy(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def heartbeat_timeout() -> float:
    """Current liveness window (environment override for tests/smoke)."""
    raw = os.environ.get(_HEARTBEAT_ENV)
    if raw:
        try:
            return max(_HEARTBEAT_MIN_SECONDS, min(float(raw), _HEARTBEAT_MAX_SECONDS))
        except ValueError:
            pass
    return _HEARTBEAT_TIMEOUT_SECONDS


def call_timeout() -> float:
    raw = os.environ.get(_CALL_TIMEOUT_ENV)
    if raw:
        try:
            return max(1.0, min(float(raw), 300.0))
        except ValueError:
            pass
    return _CALL_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Origin policy
# ---------------------------------------------------------------------------
def _parse_origin_rule(entry: Any) -> str:
    """Normalize one allowlist entry; ``*`` and scheme-less entries are refused."""
    rule = str(entry or "").strip().lower()
    if not rule or rule == "*" or "://" not in rule:
        return ""
    if rule.endswith("*"):
        return rule
    # An exact origin has no path/query for a websocket Origin header.
    return rule.rstrip("/")


def _configured_origin_rules() -> tuple[list[str], bool]:
    """Return (allowlist, allow_missing_origin).

    Defaults are the extension schemes.  An explicit environment or settings
    allowlist *replaces* them, so an operator can narrow the allowlist as well
    as add one local origin; a bare ``*`` is parsed away and can never widen it.
    """
    configured: list[str] = []
    allow_missing = _truthy(os.environ.get(_ALLOW_MISSING_ORIGIN_ENV))
    raw_env = os.environ.get(_ORIGINS_ENV, "")
    if raw_env:
        configured.extend(
            rule for rule in (_parse_origin_rule(item) for item in raw_env.split(",")) if rule
        )
    try:
        settings = _browser_settings()
        stored = settings.get("extension_allowed_origins")
        if isinstance(stored, str):
            stored = stored.split(",")
        if isinstance(stored, (list, tuple)):
            configured.extend(
                rule for rule in (_parse_origin_rule(item) for item in stored) if rule
            )
        if _truthy(settings.get("extension_allow_no_origin")):
            allow_missing = True
    except Exception:  # noqa: BLE001, S110 - a broken settings file must not open the bridge
        pass
    rules = configured or list(_DEFAULT_ORIGIN_PREFIXES)
    # Deduplicate while keeping order.
    deduped = list(dict.fromkeys(rules))
    return deduped, allow_missing


def origin_policy() -> dict[str, Any]:
    """Public, non-secret description of the current allowlist."""
    rules, allow_missing = _configured_origin_rules()
    return {
        "allowed_origins": rules,
        "allow_missing_origin": allow_missing,
        "wildcard_allowed": False,
    }


def _origin_allowed(origin: str) -> bool:
    normalized = str(origin or "").strip().lower()
    if not normalized:
        rules, allow_missing = _configured_origin_rules()
        return allow_missing
    rules, _ = _configured_origin_rules()
    for rule in rules:
        if rule.endswith("*"):
            if normalized.startswith(rule[:-1]):
                return True
        elif normalized == rule:
            return True
    return False


def _socket_origin(socket: Any) -> str:
    for holder in (getattr(socket, "request", None), socket):
        headers = getattr(holder, "headers", None)
        if headers is not None:
            try:
                return str(headers.get("Origin") or headers.get("origin") or "")
            except (AttributeError, TypeError, ValueError, KeyError):
                # malformed header containers are untrusted
                return ""
    headers = getattr(socket, "request_headers", None)
    if headers is not None:
        try:
            return str(headers.get("Origin") or headers.get("origin") or "")
        except (AttributeError, TypeError, ValueError, KeyError):
            return ""
    return ""


# ---------------------------------------------------------------------------
# Pairing code / settings
# ---------------------------------------------------------------------------
def _rotate_pairing_code() -> str:
    code = f"{secrets.randbelow(1_000_000):06d}"
    _save_browser_settings({"extension_pairing_code": code, "extension_token": ""})
    return code


def _browser_settings() -> dict[str, Any]:
    from atlas.config import load_user_settings
    return load_user_settings().get("browser") or {}


def _save_browser_settings(update: dict[str, Any]) -> dict[str, Any]:
    from atlas.config import load_user_settings, save_user_settings
    data = load_user_settings()
    browser = dict(data.get("browser") or {})
    browser.update(update)
    data["browser"] = browser
    save_user_settings(data)
    return browser


def _ensure_code() -> str:
    settings = _browser_settings()
    code = str(settings.get("extension_pairing_code") or "")
    if not (len(code) == 6 and code.isdigit()):
        code = f"{secrets.randbelow(1_000_000):06d}"
        _save_browser_settings({"extension_pairing_code": code, "extension_token": ""})
    return code


# ---------------------------------------------------------------------------
# Pairing guard
# ---------------------------------------------------------------------------
def _pair_lock_remaining(now: float | None = None) -> float:
    with _LOCK:
        return max(0.0, _PAIR_LOCK_UNTIL - (time.monotonic() if now is None else now))


def _pair_locked_message(remaining: float) -> dict[str, Any]:
    seconds = max(1, math.ceil(remaining))
    return {
        "type": "paired",
        "ok": False,
        "code": "PAIR_LOCKED",
        "error": f"配对尝试过多，请 {seconds} 秒后再试",
        "retry_after": seconds,
    }


def _record_pair_failure(now: float) -> tuple[int, float, int]:
    """Count one wrong code; return (failures, locked_for, lock_level)."""
    global _PAIR_FAILURES, _PAIR_LOCK_UNTIL, _PAIR_LOCK_LEVEL
    with _LOCK:
        _PAIR_FAILURES += 1
        failures = _PAIR_FAILURES
        locked_for = 0.0
        if failures >= _PAIR_FAILURE_LIMIT:
            _PAIR_FAILURES = 0
            _PAIR_LOCK_LEVEL += 1
            exponent = min(_PAIR_LOCK_LEVEL - 1, 10)
            locked_for = min(_PAIR_BASE_LOCK_SECONDS * (2 ** exponent), _PAIR_LOCK_MAX_SECONDS)
            _PAIR_LOCK_UNTIL = now + locked_for
        level = _PAIR_LOCK_LEVEL
    if failures >= _PAIR_FAILURE_LIMIT:
        # A guessed code consumed the whole budget: rotate the secret so the
        # guess cannot be reused after the lock ends.
        _rotate_pairing_code()
    return failures, locked_for, level


def _reset_pair_guard() -> None:
    global _PAIR_FAILURES, _PAIR_LOCK_UNTIL, _PAIR_LOCK_LEVEL
    with _LOCK:
        _PAIR_FAILURES = 0
        _PAIR_LOCK_UNTIL = 0.0
        _PAIR_LOCK_LEVEL = 0


# ---------------------------------------------------------------------------
# Connection ownership / liveness
# ---------------------------------------------------------------------------
def _adopt_socket(socket: Any) -> int:
    """Make ``socket`` the single authenticated controller and start its clock."""
    global _SOCKET, _LAST_SEEN, _CONNECTION_GENERATION
    with _LOCK:
        _SOCKET = socket
        _LAST_SEEN = time.monotonic()
        _CONNECTION_GENERATION += 1
        return _CONNECTION_GENERATION


def _touch(socket: Any) -> bool:
    """Refresh liveness for the authenticated socket only."""
    global _LAST_SEEN
    with _LOCK:
        if _SOCKET is not socket:
            return False
        _LAST_SEEN = time.monotonic()
        return True


def _release_socket(socket: Any) -> bool:
    global _SOCKET, _CONNECTION_GENERATION
    with _LOCK:
        if _SOCKET is not socket:
            return False
        _SOCKET = None
        # Keep _LAST_SEEN as the last observed heartbeat: liveness always also
        # requires an authenticated socket, and the existing bridge contract
        # exposes the renewed timestamp after a ping.
        _CONNECTION_GENERATION += 1
        return True


def is_connected() -> bool:
    """Socket liveness only: no settings I/O on the hot tool-routing path."""
    with _LOCK:
        socket = _SOCKET
        last_seen = _LAST_SEEN
    return (
        socket is not None
        and last_seen > 0.0
        and time.monotonic() - last_seen < heartbeat_timeout()
    )


def connection_status() -> dict[str, Any]:
    """Liveness plus pairing metadata without starting the server."""
    connected = is_connected()
    with _LOCK:
        generation = _CONNECTION_GENERATION
    try:
        paired = bool(str(_browser_settings().get("extension_token") or ""))
    except Exception:  # noqa: BLE001 - settings are optional for a status probe
        paired = False
    return {
        "connected": connected,
        "controller": "Chrome extension" if connected else None,
        "generation": generation,
        "paired": paired,
        "heartbeat_timeout_seconds": heartbeat_timeout(),
    }


def connection_generation() -> int:
    with _LOCK:
        return _CONNECTION_GENERATION


def has_pairing() -> bool:
    try:
        return bool(str(_browser_settings().get("extension_token") or ""))
    except Exception:  # noqa: BLE001
        return False


def server_running() -> bool:
    thread = _SERVER_THREAD
    return bool(thread and thread.is_alive() and _SERVER_READY.is_set())


def set_port(port: int) -> None:
    """Change the loopback port before the server starts (tests / smoke)."""
    global _PORT
    if server_running():
        raise RuntimeError("cannot change the browser bridge port while the server is running")
    value = int(port)
    if not 1 <= value <= 65535:
        raise ValueError("browser bridge port must be between 1 and 65535")
    _PORT = value


def wait_until_ready(timeout: float = 5.0) -> bool:
    return bool(_SERVER_READY.wait(timeout))


def disconnect() -> None:
    global _SOCKET, _LAST_SEEN, _CONNECTION_GENERATION
    with _LOCK:
        socket = _SOCKET
        _SOCKET = None
        _LAST_SEEN = 0.0
        if socket is not None:
            _CONNECTION_GENERATION += 1
    _fail_pending("Atlas browser extension disconnected")
    if socket is not None and _LOOP is not None:
        try:
            asyncio.run_coroutine_threadsafe(socket.close(), _LOOP)
        except (RuntimeError, ValueError):
            pass


# ---------------------------------------------------------------------------
# Server lifecycle
# ---------------------------------------------------------------------------
def _ensure_server() -> None:
    global _SERVER_THREAD
    with _LOCK:
        thread = _SERVER_THREAD
        if thread is not None and thread.is_alive():
            return
        _SERVER_READY.clear()
        thread = threading.Thread(
            target=_server_main, name="atlas-browser-extension", daemon=True,
        )
        _SERVER_THREAD = thread
        # Start under the lock: Thread.is_alive() is False before start(), so a
        # concurrent caller could otherwise launch a second loopback server.
        thread.start()


def _server_main() -> None:
    global _LOOP, _SERVER, _SERVER_ERROR
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    _LOOP = loop
    try:
        try:
            from websockets.asyncio.server import serve
        except ImportError:  # pragma: no cover - websockets < 13 fallback
            from websockets import serve

        async def start() -> None:
            global _SERVER
            kwargs: dict[str, Any] = {"max_size": 2_000_000, "ping_interval": 15}
            if "process_request" in inspect.signature(serve).parameters:
                # Handshake-level rejection: a disallowed Origin never becomes a
                # websocket at all (HTTP 403 instead of accept-then-close).
                kwargs["process_request"] = _process_request
            _SERVER = await serve(_handle_socket, "127.0.0.1", _PORT, **kwargs)

        try:
            loop.run_until_complete(start())
        except OSError as exc:
            # Another Atlas process owns the loopback port; callers receive a
            # clear disconnected status rather than assuming the extension is
            # paired.
            _SERVER_ERROR = f"loopback port {_PORT} unavailable: {exc}"
            log.warning("browser_extension.bridge_port_unavailable", extra={"port": _PORT,
                                                                            "error": str(exc)})
            _SERVER_READY.set()
            return
        _SERVER_ERROR = ""
        _SERVER_READY.set()
        loop.run_forever()
    finally:
        server = _SERVER
        if server is not None:
            try:
                server.close()
                loop.run_until_complete(server.wait_closed())
            except (RuntimeError, ValueError, OSError):
                pass
        _SERVER = None
        _LOOP = None
        loop.close()


def stop_server() -> None:
    """Stop the loopback server (tests/smoke teardown)."""
    global _SERVER_THREAD, _LOOP, _SERVER
    loop = _LOOP
    thread = _SERVER_THREAD
    if loop is not None:
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
    if thread is not None:
        thread.join(timeout=5)
    with _LOCK:
        _SERVER_THREAD = None
        _LOOP = None
        _SERVER = None
    _SERVER_READY.clear()


def _process_request(connection: Any, request: Any) -> Any:
    """Reject a non-allowlisted Origin before the websocket handshake completes."""
    headers = getattr(request, "headers", None)
    origin = ""
    try:
        if headers is not None:
            origin = str(headers.get("Origin") or headers.get("origin") or "")
    except (AttributeError, TypeError, ValueError, KeyError):
        origin = ""
    if not _origin_allowed(origin):
        log.warning("browser_extension.origin_rejected", extra={"origin": origin[:200]})
        return connection.respond(
            HTTPStatus.FORBIDDEN, "Atlas browser bridge: origin not allowed\n",
        )
    return None


def connection_info(*, start: bool = True) -> dict[str, Any]:
    if start:
        _ensure_server()
    from pathlib import Path
    extension_dir = Path(__file__).resolve().parents[4] / "browser-extension"
    return {
        "url": f"ws://127.0.0.1:{_PORT}/extension",
        "pairing_code": _ensure_code(),
        "extension_path": str(extension_dir),
        "connected": is_connected(),
        "controller": "Chrome extension" if is_connected() else None,
        # Additive diagnostics: do not start the bridge just to render settings.
        "server_running": server_running(),
        "server_error": _SERVER_ERROR,
        "origin_policy": origin_policy(),
    }


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------
def _fail_pending(message: str) -> None:
    with _LOCK:
        pending = list(_PENDING.values())
        _PENDING.clear()
    for future in pending:
        if not future.done():
            try:
                future.set_exception(RuntimeError(message))
            except (RuntimeError, ValueError):
                pass


async def _handle_socket(socket: Any, *_: Any) -> None:
    global _SOCKET, _LAST_SEEN
    origin = _socket_origin(socket)
    if not _origin_allowed(origin):
        try:
            await socket.close(code=4003, reason="origin not allowed")
        except (OSError, RuntimeError, TimeoutError):
            # refusing is the point; close may race
            pass
        return
    try:
        async for raw in socket:
            try:
                message = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(message, dict):
                continue
            kind = str(message.get("type") or "")
            if kind == "pair":
                now = time.monotonic()
                remaining = _pair_lock_remaining(now)
                if remaining > 0:
                    # Locked means locked: even the correct code waits out the
                    # window (the code was rotated when the budget was spent).
                    await socket.send(json.dumps(_pair_locked_message(remaining)))
                    continue
                supplied = str(message.get("code") or "")
                expected = _ensure_code()
                if not secrets.compare_digest(supplied, expected):
                    failures, locked_for, _level = _record_pair_failure(now)
                    if locked_for:
                        seconds = max(1, math.ceil(locked_for))
                        await socket.send(json.dumps({
                            "type": "paired",
                            "ok": False,
                            "code": "PAIR_LOCKED",
                            "error": f"配对码无效，已锁定 {seconds} 秒",
                            "retry_after": seconds,
                        }))
                    else:
                        await socket.send(json.dumps({
                            "type": "paired",
                            "ok": False,
                            "code": "PAIR_INVALID",
                            "error": f"配对码无效，还可尝试 {_PAIR_FAILURE_LIMIT - failures} 次",
                            "attempts_remaining": _PAIR_FAILURE_LIMIT - failures,
                        }))
                    continue
                _reset_pair_guard()
                token = secrets.token_urlsafe(32)
                _save_browser_settings({"extension_token": token, "extension_pairing_code": ""})
                generation = _adopt_socket(socket)
                await socket.send(json.dumps({
                    "type": "paired", "ok": True, "token": token, "generation": generation,
                }))
                continue
            if kind == "auth":
                token = str(message.get("token") or "")
                expected = str(_browser_settings().get("extension_token") or "")
                if not expected or not secrets.compare_digest(token, expected):
                    await socket.close(code=4001, reason="invalid token")
                    return
                generation = _adopt_socket(socket)
                await socket.send(json.dumps({"type": "ready", "generation": generation}))
                continue
            with _LOCK:
                authenticated = _SOCKET is socket
                if kind == "ping":
                    # Only an authenticated extension may renew liveness;
                    # otherwise any loopback client could keep the bridge
                    # "connected" forever with a ping loop.  The refresh itself
                    # is the bug this branch exists for: without it a healthy
                    # idle extension is declared dead after the heartbeat window.
                    if authenticated:
                        _LAST_SEEN = time.monotonic()
                    continue
                if not authenticated:
                    continue
                _LAST_SEEN = time.monotonic()
                pending = _PENDING.get(str(message.get("id") or ""))
            if pending is not None and not pending.done():
                pending.set_result(
                    message.get("result")
                    or {
                        "success": False,
                        "error": message.get("error") or "Extension command failed",
                    }
                )
    except Exception as exc:
        if not exc.__class__.__name__.startswith("ConnectionClosed"):
            raise
    finally:
        if _release_socket(socket):
            _fail_pending("Atlas browser extension disconnected")


def call_extension(
    action: str, args: dict[str, Any], *, task_id: str | None = None,
) -> dict[str, Any]:
    """Send one tool operation to the paired extension and wait for its response."""
    _ensure_server()
    with _LOCK:
        socket, loop = _SOCKET, _LOOP
        last_seen = _LAST_SEEN
    stale = socket is None or last_seen <= 0.0 or (
        time.monotonic() - last_seen >= heartbeat_timeout()
    )
    if stale or loop is None:
        raise RuntimeError(
            "Atlas browser extension is disconnected. Reconnect it in Settings → Browser."
        )
    request_id = secrets.token_hex(12)
    future: Future = Future()
    with _LOCK:
        _PENDING[request_id] = future

    async def send() -> None:
        await socket.send(json.dumps({
            "type": "command", "id": request_id, "action": action,
            "args": args, "task_id": task_id,
        }, ensure_ascii=False))

    try:
        asyncio.run_coroutine_threadsafe(send(), loop).result(timeout=5)
        return future.result(timeout=call_timeout())
    except Exception as exc:
        raise RuntimeError(f"Atlas extension action {action} failed: {exc}") from exc
    finally:
        with _LOCK:
            _PENDING.pop(request_id, None)
