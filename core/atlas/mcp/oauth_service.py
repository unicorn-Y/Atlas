"""HTTP-facing service layer for interactive MCP OAuth 2.1 authorization.

:mod:`atlas.mcp.oauth_flow` owns the interactive PKCE loopback flow and writes
the resulting grant through :class:`atlas.models.credential_store.LocalCredentialStore`.
This module owns the pieces the management API needs around it: a non-blocking
authorization start (so a 5-minute browser handshake does not hold an HTTP
request), a secret-free status projection, and revocation.

Nothing here ever returns an access token, refresh token, or client secret.
The status payload reports presence and expiry only — the renderer needs to
know whether to show ``重新授权``, not what the credential is.
"""

from __future__ import annotations

import asyncio
import time
import webbrowser
from collections.abc import Callable
from typing import Any

import structlog

from atlas.mcp.oauth import (
    OAuthError,
    OAuthGrant,
    default_record_key,
    local_credential_source,
)
from atlas.mcp.oauth_flow import authorize_mcp_server, validate_oauth_url

log = structlog.get_logger()

__all__ = [
    "McpOAuthError",
    "authorize_server",
    "cancel_pending",
    "oauth_status",
    "revoke_tokens",
]

#: One in-flight authorization per server name. The browser handshake is
#: user-paced; a second click must observe the first attempt, not mint a second
#: loopback receiver and PKCE verifier.
_TASKS: dict[str, asyncio.Task[OAuthGrant]] = {}
_RESULTS: dict[str, dict[str, Any]] = {}
_URLS: dict[str, str] = {}

_FAILURES = (
    OAuthError,
    OSError,
    ValueError,
    TypeError,
    RuntimeError,
    TimeoutError,
    KeyError,
    AttributeError,
    webbrowser.Error,
)


class McpOAuthError(Exception):
    """A management-surface precondition failed."""

    def __init__(self, code: str, detail: str, *, status_code: int = 400) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code


def _credential_store(store: Any | None) -> Any:
    if store is not None:
        return store
    from atlas.models.credential_store import LocalCredentialStore

    return LocalCredentialStore()


def _source(server_name: str, store: Any | None) -> Any:
    return local_credential_source(server_name, store=_credential_store(store))


def oauth_status(
    server_name: str,
    *,
    store: Any | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Secret-free authorization state for one server.

    ``authorized`` means a usable grant record exists. ``needs_reauth`` is true
    when that grant is expired and has no refresh token (the only state that a
    fresh interactive authorization can fix).
    """
    clock = time.time() if now is None else float(now)
    source = _source(server_name, store)
    key = default_record_key(server_name)
    payload: dict[str, Any] | None
    try:
        raw = source.load_tokens(key)
        payload = dict(raw) if raw else None
    except OAuthError as exc:
        payload = None
        invalid_reason = exc.detail if hasattr(exc, "detail") else str(exc)
    else:
        invalid_reason = ""
    task = _TASKS.get(server_name)
    pending = task is not None and not task.done()
    status: dict[str, Any] = {
        "server": server_name,
        "record_key": key,
        "authorized": False,
        "pending": pending,
        "authorization_url": _URLS.get(server_name, "") if pending else "",
        "flow_status": "pending" if pending else (_RESULTS.get(server_name) or {}).get("status", ""),
        "needs_reauth": False,
        "expires_at": None,
        "expires_in_seconds": None,
        "has_access_token": False,
        "has_refresh_token": False,
        "token_type": "",
        "scope": "",
        "invalid_reason": invalid_reason,
    }
    if payload is None:
        return status
    try:
        grant = OAuthGrant.from_payload(payload, now=clock)
    except OAuthError as exc:
        status["invalid_reason"] = str(exc)
        return status
    tokens = grant.tokens
    expires_at = tokens.expires_at
    status.update({
        "authorized": True,
        "expires_at": expires_at,
        "expires_in_seconds": (
            max(0, int(expires_at - clock)) if isinstance(expires_at, (int, float)) else None
        ),
        "has_access_token": bool(tokens.access_token),
        "has_refresh_token": bool(tokens.refresh_token),
        "token_type": tokens.token_type,
        "scope": tokens.scope or "",
        "needs_reauth": bool(
            isinstance(expires_at, (int, float))
            and expires_at <= clock
            and not tokens.refresh_token
        ),
    })
    return status


def _check_server_url(server_url: str) -> str:
    url = str(server_url or "").strip()
    if not url:
        raise McpOAuthError(
            "server_has_no_url",
            "该 MCP server 未配置 HTTP URL，无法执行 OAuth 授权。",
            status_code=409,
        )
    try:
        validate_oauth_url(url)
    except OAuthError as exc:
        raise McpOAuthError("invalid_server_url", str(exc), status_code=400) from exc
    return url


async def authorize_server(
    server_name: str,
    server_url: str,
    *,
    scope: str | None = None,
    open_browser: bool = True,
    timeout: float = 300.0,
    store: Any | None = None,
    opener: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Start the PKCE flow without blocking on the human callback.

    Returns as soon as the authorization URL is known (or immediately with
    ``pending`` when a flow is already running). The task keeps running in the
    background; :func:`oauth_status` reflects its outcome.
    """
    url = _check_server_url(server_url)
    existing = _TASKS.get(server_name)
    if existing is not None and not existing.done():
        return {
            "server": server_name,
            "status": "pending",
            "authorization_url": _URLS.get(server_name, ""),
            "message": "已有一次授权流程在进行中。",
        }

    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    async def capturing_opener(target: str) -> None:
        _URLS[server_name] = target
        if not ready.done():
            ready.set_result(target)
        if not open_browser:
            return
        if opener is not None:
            result = opener(target)
            if asyncio.iscoroutine(result):
                await result
            return
        await asyncio.to_thread(webbrowser.open, target)

    async def run() -> OAuthGrant:
        try:
            grant = await authorize_mcp_server(
                server_name=server_name,
                server_url=url,
                store=_credential_store(store),
                scope=scope,
                opener=capturing_opener,
                timeout=timeout,
            )
        except _FAILURES as exc:
            log.debug("mcp.oauth.authorization_failed", server=server_name, error_type=type(exc).__name__)
            _RESULTS[server_name] = {
                "server": server_name,
                "status": "failed",
                "error": "无法完成授权，请检查服务配置后重试。",
            }
            raise
        _RESULTS[server_name] = {
            "server": server_name,
            "status": "authorized",
            "scope": grant.tokens.scope or "",
            "expires_at": grant.tokens.expires_at,
        }
        return grant

    task = asyncio.create_task(run(), name=f"mcp-oauth:{server_name}")
    _TASKS[server_name] = task
    _RESULTS.pop(server_name, None)

    def settled(done: asyncio.Task[OAuthGrant]) -> None:
        if not ready.done():
            ready.set_result(None)
        is_current = _TASKS.get(server_name) is done
        if is_current:
            _TASKS.pop(server_name, None)
            _URLS.pop(server_name, None)
        try:
            done.exception()
        except asyncio.CancelledError:
            if is_current:
                _RESULTS[server_name] = {"status": "cancelled"}

    task.add_done_callback(settled)

    authorization_url = ""
    try:
        authorization_url = await asyncio.wait_for(asyncio.shield(ready), timeout=5.0) or ""
    except TimeoutError:
        # Metadata discovery / dynamic registration can legitimately take
        # longer than the request budget. The status endpoint keeps reporting
        # the URL once the flow reaches the browser step.
        pass

    if task.done():
        result = _RESULTS.get(server_name) or {}
        if result.get("status") == "authorized":
            return {
                "server": server_name,
                "status": "authorized",
                "authorization_url": authorization_url,
                **{key: value for key, value in result.items() if key not in {"server", "status"}},
            }
        return {
            "server": server_name,
            "status": str(result.get("status") or "failed"),
            "authorization_url": "",
            "error": str(result.get("error") or ""),
        }
    return {
        "server": server_name,
        "status": "pending",
        "authorization_url": _URLS.get(server_name, ""),
        "message": "请在浏览器完成授权后回到 Atlas。",
    }


def revoke_tokens(server_name: str, *, store: Any | None = None) -> bool:
    """Delete the local grant record; returns whether a record was present."""
    task = _TASKS.get(server_name)
    if task is not None and not task.done():
        task.cancel()
    source = _source(server_name, store)
    key = default_record_key(server_name)
    try:
        present = source.load_tokens(key) is not None
    except OAuthError:
        present = False
    _credential_store(store).delete_record(key)
    _URLS.pop(server_name, None)
    _RESULTS.pop(server_name, None)
    return present


async def cancel_pending(server_name: str) -> bool:
    """Close the callback receiver without removing an existing grant."""
    task = _TASKS.get(server_name)
    if task is None or task.done():
        return False
    task.cancel()
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        return True
    return True
