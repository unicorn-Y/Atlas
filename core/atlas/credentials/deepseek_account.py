"""DeepSeek account sign-in (browser authorization) and account reads.

Ported from DSH ``packages/credentials/deepseek-account`` (rc.5 ``9c2670d3``,
unchanged in master ``2e39e704``). Atlas owns the transport, storage and HTTP
surface; the protocol is the platform's own:

    POST {platform}/auth-api/v0/dsh/auth_init      PKCE challenge -> authorize URL
    POST {platform}/auth-api/v0/dsh/auth_exchange  code + verifier  -> grant token
    GET  {platform}/auth-api/v0/users/current      profile
    GET  {platform}/api/v0/users/get_user_summary  wallet balances
    GET  {platform}/api/v0/users/notifications/list
    POST {platform}/auth-api/v0/users/logout

The grant is a bearer credential held in the OS credential store
(:mod:`atlas.secrets_store`) and never returned by any route. The browser
callback is served by this process on a loopback HTTP origin with the PKCE
verifier and constant-time state comparison, so the authorization code never
crosses a non-loopback hop.

Deliberate differences from DSH (each explicit):

* One backend origin serves the callback (Atlas has a single local server), so
  the redirect URI is always ``http://127.0.0.1:<port>/oauth/callback``. DSH
  accepts a client-supplied loopback origin for SSH port forwarding; Atlas'
  forwarding path would need the same origin allow-list before it can do that.
* The platform/harness origins are configurable under ``[account.deepseek]`` and
  loopback HTTP is allowed only with ``allow_loopback_http = true`` (tests and a
  local development platform); production origins must be HTTPS.
* Profiles and balances return their field-level outcome instead of raising, so
  one failed read never reads as a zero balance. A 401 (or business code 40003)
  on a stored grant removes the grant through the same store the sign-in wrote.
* Logout removes the local grant first and revokes the old token in the
  background with bounded retries; the returned state is signed-out even while
  the remote session is still being ended.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import platform as _platform
import secrets
import threading
import time
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

import httpx

log = logging.getLogger("atlas.credentials.deepseek_account")

CALLBACK_PATH = "/oauth/callback"
AUTH_INIT_PATH = "/auth-api/v0/dsh/auth_init"
AUTH_EXCHANGE_PATH = "/auth-api/v0/dsh/auth_exchange"
LOGOUT_PATH = "/auth-api/v0/users/logout"
PROFILE_PATH = "/auth-api/v0/users/current"
BALANCE_PATH = "/api/v0/users/get_user_summary"
NOTIFICATIONS_PATH = "/api/v0/users/notifications/list"
NOTIFICATION_CONTENT_PATH = "/api/v0/users/notifications/content"
NOTIFICATION_EVENTS_PATH = "/api/v0/users/notifications/events"

DEFAULT_PLATFORM_ORIGIN = "https://platform.deepseek.com"
DEFAULT_INFERENCE_ORIGIN = "https://api.deepseek.com"
DEFAULT_REQUEST_TIMEOUT = 20.0
DEFAULT_ATTEMPT_TIMEOUT = 600.0
DEFAULT_LOGOUT_RETRIES = 2
DEFAULT_LOGOUT_DELAY = 0.25
MAX_RESPONSE_BYTES = 65_536
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}

GRANT_NAME = "deepseek_account"
DEVICE_NAME = "deepseek_account_device"

SIGN_IN_PHASES = ("initializing", "waiting-browser", "exchanging", "committing",
                  "succeeded", "failed", "cancelled", "expired")


class PlatformAuthError(Exception):
    """A platform sign-in or account read failed with one stable reason code."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or f"account: {code}")
        self.code = code


class AccountUnauthorized(PlatformAuthError):
    """The platform rejected the stored grant (HTTP 401 or business code 40003)."""

    def __init__(self) -> None:
        super().__init__("expired")


def _loopback(hostname: str | None, allow_loopback_http: bool) -> bool:
    return bool(allow_loopback_http) and (hostname or "").lower() in LOOPBACK_HOSTS


def validate_origin(value: str, *, allow_loopback_http: bool, field: str) -> str:
    """Accept an HTTPS origin, or loopback HTTP only when explicitly enabled."""
    try:
        parsed = urlsplit(str(value or "").strip())
    except ValueError as exc:
        raise PlatformAuthError("protocol", f"account: {field} is not a URL") from exc
    hostname = parsed.hostname or ""
    scheme_ok = parsed.scheme == "https" or (
        parsed.scheme == "http" and _loopback(hostname, allow_loopback_http)
    )
    clean_path = parsed.path in ("", "/")
    if (not scheme_ok or parsed.username or parsed.password or not hostname
            or not clean_path or parsed.query or parsed.fragment):
        raise PlatformAuthError(
            "protocol",
            f"account: {field} must be an HTTPS origin or explicitly enabled loopback HTTP origin",
        )
    port = f":{parsed.port}" if parsed.port else ""
    return f"{parsed.scheme}://{hostname}{port}"


def browser_url(value: str, origin: str, path: str) -> str:
    """Validate a platform-owned browser destination; never forward an arbitrary URL."""
    try:
        parsed = urlsplit(str(value or ""))
    except ValueError as exc:
        raise PlatformAuthError("protocol", "account: browser URL is not a URL") from exc
    port = f":{parsed.port}" if parsed.port else ""
    actual_origin = f"{parsed.scheme}://{parsed.hostname}{port}"
    if (actual_origin != origin or parsed.path != path or parsed.username or parsed.password
            or parsed.fragment):
        raise PlatformAuthError("protocol", "account: unexpected browser destination")
    query = parsed.query
    return f"{origin}{path}" + (f"?{query}" if query else "")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


@dataclass
class AccountConfig:
    platform_origin: str = DEFAULT_PLATFORM_ORIGIN
    harness_origin: str = DEFAULT_PLATFORM_ORIGIN
    inference_origin: str = DEFAULT_INFERENCE_ORIGIN
    allow_loopback_http: bool = False
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    balance_timeout: float = DEFAULT_REQUEST_TIMEOUT
    attempt_timeout: float = DEFAULT_ATTEMPT_TIMEOUT
    logout_retries: int = DEFAULT_LOGOUT_RETRIES
    logout_delay: float = DEFAULT_LOGOUT_DELAY

    @classmethod
    def from_config(cls, raw: dict[str, Any] | None = None) -> "AccountConfig":
        raw = raw if isinstance(raw, dict) else {}

        def _bool(name: str, default: bool) -> bool:
            value = raw.get(name, default)
            if isinstance(value, bool):
                return value
            return str(value).strip().lower() in {"1", "true", "yes", "on"}

        def _float(name: str, default: float, *, minimum: float = 0.1, maximum: float = 3600.0) -> float:
            try:
                value = float(raw.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(minimum, min(maximum, value))

        def _int(name: str, default: int, *, maximum: int = 5) -> int:
            try:
                value = int(raw.get(name, default))
            except (TypeError, ValueError):
                return default
            return max(0, min(maximum, value))

        allow_loopback = _bool("allow_loopback_http", False)
        platform_origin = validate_origin(
            str(raw.get("platform_origin") or DEFAULT_PLATFORM_ORIGIN),
            allow_loopback_http=allow_loopback, field="platform_origin",
        )
        harness_origin = validate_origin(
            str(raw.get("harness_origin") or platform_origin),
            allow_loopback_http=allow_loopback, field="harness_origin",
        )
        inference_origin = validate_origin(
            str(raw.get("inference_origin") or DEFAULT_INFERENCE_ORIGIN),
            allow_loopback_http=allow_loopback, field="inference_origin",
        )
        return cls(
            platform_origin=platform_origin,
            harness_origin=harness_origin,
            inference_origin=inference_origin,
            allow_loopback_http=allow_loopback,
            request_timeout=_float("request_timeout", DEFAULT_REQUEST_TIMEOUT),
            balance_timeout=_float("balance_timeout", DEFAULT_REQUEST_TIMEOUT),
            attempt_timeout=_float("attempt_timeout", DEFAULT_ATTEMPT_TIMEOUT, maximum=3_600_000.0),
            logout_retries=_int("logout_retries", DEFAULT_LOGOUT_RETRIES),
            logout_delay=_float("logout_delay", DEFAULT_LOGOUT_DELAY, maximum=30.0),
        )


class CredentialStore:
    """The two records sign-in owns: the grant and the device identity."""

    def read(self, name: str) -> str | None:
        from atlas import secrets_store

        try:
            return secrets_store.resolve_secret(name)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return None

    def write(self, name: str, value: str, description: str) -> None:
        from atlas import secrets_store

        secrets_store.set_secret(name, value, description=description)

    def delete(self, name: str) -> bool:
        from atlas import secrets_store

        try:
            return bool(secrets_store.delete_secret(name))
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            return False


@dataclass
class _Grant:
    token: str
    issuer: str
    authorized_at: float = field(default_factory=time.time)


@dataclass
class _Attempt:
    id: str
    verifier: str
    state: str
    device_id: str
    locale: str
    login_source: str
    created_at: float
    phase: str = "initializing"
    authorize_url: str | None = None
    expires_at: float | None = None
    error_code: str | None = None
    completion_url: str | None = None
    code_future: asyncio.Future[str] | None = None
    task: asyncio.Task[Any] | None = None
    server: ThreadingHTTPServer | None = None
    thread: threading.Thread | None = None
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def view(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "phase": self.phase,
            "authorizeUrl": self.authorize_url,
            "expiresAt": self.expires_at,
            "errorCode": self.error_code,
        }


class _CallbackHandler(BaseHTTPRequestHandler):
    """The one GET the browser makes after the user approves the sign-in."""

    protocol_version = "HTTP/1.1"

    def log_message(self, _format: str, *_args: Any) -> None:  # no quiet-by-default
        pass

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        service: DeepSeekAccountService = self.server.atlas_service  # type: ignore[attr-defined]
        attempt = self.server.atlas_attempt  # type: ignore[attr-defined]
        try:
            parsed = urlsplit(self.path)
            params = parse_qs(parsed.query, keep_blank_values=True)
            codes = params.get("code") or []
            states = params.get("state") or []
            valid_state = len(states) == 1 and secrets.compare_digest(states[0], attempt.state)
            if (self.command != "GET" or parsed.path != CALLBACK_PATH or not valid_state
                    or len(codes) != 1 or not codes[0]):
                self._respond(400)
                return
            if attempt.phase != "waiting-browser" or attempt.code_future is None \
                    or attempt.code_future.done():
                self._respond(410)
                return
            service._loop.call_soon_threadsafe(_resolve_code, attempt, codes[0])
            self._respond(204)
        except (ValueError, KeyError, AttributeError):
            self._respond(400)
        finally:
            self.close_connection = True

    def _respond(self, status: int) -> None:
        try:
            self.send_response(status)
            self.send_header("cache-control", "no-store")
            self.send_header("content-length", "0")
            self.end_headers()
        except OSError:
            pass


def _resolve_code(attempt: _Attempt, code: str) -> None:
    if attempt.code_future is not None and not attempt.code_future.done():
        attempt.code_future.set_result(code)


class DeepSeekAccountService:
    """One process-wide DeepSeek account session."""

    def __init__(
        self, config: AccountConfig | None = None, *, store: CredentialStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config or AccountConfig()
        self._store = store or CredentialStore()
        self._transport = transport
        self._grant: _Grant | None = None
        self._attempt: _Attempt | None = None
        self._revocations: set[asyncio.Task[Any]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._load_grant()

    # --- grant storage ---------------------------------------------------

    def _grant_name(self) -> str:
        return GRANT_NAME

    def _load_grant(self) -> None:
        raw = self._store.read(self._grant_name())
        if not raw:
            self._grant = None
            return
        try:
            payload = json.loads(raw)
        except (TypeError, ValueError):
            self._store.delete(self._grant_name())
            self._grant = None
            return
        token = payload.get("token") if isinstance(payload, dict) else None
        issuer = payload.get("issuer") if isinstance(payload, dict) else None
        if not isinstance(token, str) or not token or issuer != self.config.platform_origin:
            # A grant issued by another origin is not a credential for this one.
            self._store.delete(self._grant_name())
            self._grant = None
            return
        authorized_at = payload.get("authorized_at")
        self._grant = _Grant(token, issuer, float(authorized_at) if isinstance(authorized_at, (int, float)) else time.time())

    def _store_grant(self, token: str) -> None:
        record = {"token": token, "issuer": self.config.platform_origin, "authorized_at": time.time()}
        self._store.write(self._grant_name(), json.dumps(record), "DeepSeek 账户登录凭据")
        self._grant = _Grant(token, self.config.platform_origin, record["authorized_at"])

    def _drop_grant(self) -> str | None:
        token = self._grant.token if self._grant is not None else None
        self._store.delete(self._grant_name())
        self._grant = None
        return token

    def token_for_inference(self) -> str | None:
        """The stored grant for the configured inference origin, or ``None``.

        Synchronous on purpose: the web-search provider asks for a token on its
        availability check, and an async read there would make the provider
        chain's cheap gate a coroutine.
        """
        if self._grant is None:
            self._load_grant()
        return self._grant.token if self._grant is not None else None

    def invalidate_token(self, token: str) -> None:
        """Remove exactly the token a platform rejected; a later login is untouched."""
        if self._grant is None or self._grant.token != token:
            return
        self._drop_grant()

    def _device_id(self) -> str:
        raw = self._store.read(DEVICE_NAME)
        try:
            payload = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            payload = None
        device = payload.get("id") if isinstance(payload, dict) else None
        if isinstance(device, str) and device:
            return device
        device = str(uuid.uuid4())
        self._store.write(DEVICE_NAME, json.dumps({"id": device}), "Atlas 设备标识（DeepSeek 登录）")
        return device

    # --- transport --------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=self.config.request_timeout,
            follow_redirects=False,
            transport=self._transport,
        )

    async def _request(
        self, origin: str, path: str, *, body: dict[str, Any] | None = None,
        token: str | None = None, timeout: float | None = None, method: str | None = None,
    ) -> Any:
        """POST/GET the platform's JSON envelope and return ``biz_data``."""
        headers = {"content-type": "application/json", "accept": "application/json"}
        if token:
            headers["x-dsh-auth-token"] = token
        method = method or ("GET" if body is None else "POST")
        try:
            async with self._client() as client:
                request = client.build_request(
                    method, f"{origin}{path}", json=body, headers=headers,
                    timeout=timeout or self.config.request_timeout,
                )
                response = await client.send(request)
                try:
                    raw = await response.aread()
                finally:
                    await response.aclose()
        except httpx.HTTPError as exc:
            raise PlatformAuthError("no-response", "account: platform is unreachable") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PlatformAuthError("protocol", "account: platform response is too large")
        if response.status_code == 401 and token:
            raise AccountUnauthorized()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformAuthError("protocol", "account: platform response is not JSON") from exc
        if isinstance(payload, dict) and payload.get("code") == 40003 and token:
            raise AccountUnauthorized()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise PlatformAuthError(
                "network" if response.status_code >= 400 else "protocol",
                f"account: platform rejected the request (HTTP {response.status_code})",
            )
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("biz_code") != 0:
            raise PlatformAuthError("protocol", "account: platform business code is not success")
        return data.get("biz_data")

    # --- sign-in ----------------------------------------------------------

    def _callback_origin(self) -> tuple[str, ThreadingHTTPServer, threading.Thread]:
        server = ThreadingHTTPServer(("127.0.0.1", 0), _CallbackHandler)
        server.daemon_threads = True
        server.atlas_service = self  # type: ignore[attr-defined]
        thread = threading.Thread(target=server.serve_forever, name="atlas-deepseek-oauth", daemon=True)
        thread.start()
        port = server.server_address[1]
        return f"http://127.0.0.1:{port}", server, thread

    async def start_sign_in(
        self, *, locale: str = "zh", login_source: str = "desktop",
    ) -> dict[str, Any]:
        """Join an in-flight attempt or start one; returns the attempt view at once."""
        self._loop = asyncio.get_running_loop()
        active = self._attempt
        if active is not None and active.phase in {"initializing", "waiting-browser", "exchanging", "committing"}:
            return active.view()
        redirect_origin, server, thread = self._callback_origin()
        verifier = _b64url(secrets.token_bytes(32))
        attempt = _Attempt(
            id=str(uuid.uuid4()),
            verifier=verifier,
            state=_b64url(secrets.token_bytes(32)),
            device_id=self._device_id(),
            locale=locale,
            login_source=login_source,
            created_at=time.time(),
            code_future=self._loop.create_future(),
            server=server,
            thread=thread,
        )
        server.atlas_attempt = attempt  # type: ignore[attr-defined]
        attempt._redirect_uri = f"{redirect_origin}{CALLBACK_PATH}"  # type: ignore[attr-defined]
        self._attempt = attempt
        attempt.task = asyncio.create_task(self._run_sign_in(attempt))
        return attempt.view()

    async def _finish_attempt(self, attempt: _Attempt) -> None:
        server = attempt.server
        if server is not None:
            try:
                server.shutdown()
            except (OSError, RuntimeError):
                pass
            server.server_close()
        if attempt.thread is not None and attempt.thread.is_alive():
            await asyncio.to_thread(attempt.thread.join, 1.0)

    async def _run_sign_in(self, attempt: _Attempt) -> None:
        try:
            init = await self._request(
                self.config.platform_origin, AUTH_INIT_PATH,
                body={
                    "code_challenge": _b64url(hashlib.sha256(attempt.verifier.encode("ascii")).digest()),
                    "code_challenge_method": "S256",
                    "state": attempt.state,
                    "redirect_uri": getattr(attempt, "_redirect_uri", ""),
                    "locale": attempt.locale,
                    "login_source": attempt.login_source,
                },
            )
            if not isinstance(init, dict):
                raise PlatformAuthError("protocol", "account: authorize response is malformed")
            authorize_url = browser_url(str(init.get("authorize_url") or ""),
                                        self.config.platform_origin, "/dsh/authorize")
            expires_in = init.get("expires_in")
            attempt.expires_at = time.time() + (float(expires_in) if isinstance(expires_in, (int, float)) and expires_in > 0 else 60.0)
            attempt.expires_at = min(attempt.expires_at, time.time() + self.config.attempt_timeout)
            attempt.authorize_url = authorize_url
            attempt.phase = "waiting-browser"
            remaining = max(0.0, attempt.expires_at - time.time())
            try:
                code = await asyncio.wait_for(asyncio.shield(attempt.code_future), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise PlatformAuthError("expired", "account: authorization expired") from exc
            attempt.phase = "exchanging"
            result = await self._request(
                self.config.platform_origin, AUTH_EXCHANGE_PATH,
                body={
                    "code": code,
                    "code_verifier": attempt.verifier,
                    "redirect_uri": getattr(attempt, "_redirect_uri", ""),
                    "device_id": attempt.device_id,
                    "device_model": f"{_platform.system()}-{_platform.machine()}",
                    "os_version": _platform.version()[:128],
                },
            )
            token = result.get("token") if isinstance(result, dict) else None
            if not isinstance(token, str) or not token:
                raise PlatformAuthError("protocol", "account: exchange response has no token")
            authorized = result.get("authorized_url")
            if isinstance(authorized, str) and authorized:
                attempt.completion_url = browser_url(
                    authorized, self.config.platform_origin, "/dsh/authorized",
                )
            attempt.phase = "committing"
            self._store_grant(token)
            attempt.phase = "succeeded"
        except asyncio.CancelledError:
            attempt.phase = "cancelled"
            raise
        except AccountUnauthorized:
            attempt.phase = "failed"
            attempt.error_code = "expired"
        except PlatformAuthError as exc:
            attempt.phase = "failed" if exc.code != "expired" else "expired"
            attempt.error_code = exc.code
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            log.warning("deepseek_account.sign_in_failed", error=str(exc))
            attempt.phase = "failed"
            attempt.error_code = "protocol"
        finally:
            await self._finish_attempt(attempt)

    async def cancel_sign_in(self, attempt_id: str | None = None) -> dict[str, Any]:
        attempt = self._attempt
        if attempt is not None and (attempt_id in (None, attempt.id)):
            if attempt.task is not None and not attempt.task.done():
                attempt.task.cancel()
                try:
                    await attempt.task
                except asyncio.CancelledError:
                    pass
            if attempt.phase not in {"succeeded", "failed", "expired", "cancelled"}:
                attempt.phase = "cancelled"
            await self._finish_attempt(attempt)
        return self.get_state()

    # --- account reads ----------------------------------------------------

    def get_state(self) -> dict[str, Any]:
        if self._grant is None:
            self._load_grant()
        attempt = self._attempt.view() if self._attempt is not None else None
        if self._grant is None and attempt is not None and attempt.get("phase") == "succeeded":
            attempt = None
        origin = self.config.platform_origin
        return {
            "status": "signed-out" if self._grant is None else "credential-stored",
            "attempt": attempt,
            "links": {"usageUrl": f"{origin}/usage", "topUpUrl": f"{origin}/top_up"},
        }

    async def get_profile(self) -> dict[str, Any] | None:
        if self.token_for_inference() is None:
            return None
        token = self._grant.token if self._grant is not None else None
        if token is None:
            return None
        try:
            data = await self._request(self.config.platform_origin, PROFILE_PATH, token=token)
        except AccountUnauthorized:
            self.invalidate_token(token)
            return None
        except PlatformAuthError:
            return {"status": "failed"}
        profile = self._project_profile(data)
        if profile is None:
            return {"status": "failed"}
        return {"status": "ready", "value": profile}

    @staticmethod
    def _project_profile(data: Any) -> dict[str, Any] | None:
        if not isinstance(data, dict):
            return None
        user = data.get("user") if isinstance(data.get("user"), dict) else data
        if not isinstance(user, dict):
            return None
        identity = user.get("id_profile") if isinstance(user.get("id_profile"), dict) else {}
        name = identity.get("name") if isinstance(identity, dict) else None
        picture = identity.get("picture") if isinstance(identity, dict) else None
        contact = user.get("mobile") or user.get("mobile_number") or user.get("email")
        identifier = user.get("id")
        return {
            "id": str(identifier) if identifier is not None else None,
            "name": name if isinstance(name, str) else None,
            "avatarUrl": picture if isinstance(picture, str) and picture else None,
            "contact": contact if isinstance(contact, str) else None,
        }

    async def get_balance(self) -> dict[str, Any] | None:
        if self.token_for_inference() is None or self._grant is None:
            return None
        token = self._grant.token
        try:
            data = await self._request(
                self.config.platform_origin, BALANCE_PATH, token=token,
                timeout=self.config.balance_timeout,
            )
        except AccountUnauthorized:
            self.invalidate_token(token)
            return None
        except PlatformAuthError:
            return {"status": "failed"}
        wallets = data.get("normal_wallets") if isinstance(data, dict) else None
        bonus = data.get("bonus_wallets") if isinstance(data, dict) else None
        if not isinstance(wallets, list):
            return {"status": "failed"}
        return {
            "status": "ready",
            "value": [item for item in wallets if isinstance(item, dict)],
            "bonusWallets": [item for item in bonus if isinstance(item, dict)] if isinstance(bonus, list) else [],
        }

    async def get_notifications(self) -> dict[str, Any] | None:
        if self.token_for_inference() is None or self._grant is None:
            return None
        token = self._grant.token
        try:
            data = await self._request(self.config.harness_origin, NOTIFICATIONS_PATH, token=token)
        except AccountUnauthorized:
            self.invalidate_token(token)
            return None
        except PlatformAuthError:
            return None
        items = data.get("notifications") if isinstance(data, dict) else None
        delay = data.get("next_poll_after") if isinstance(data, dict) else None
        notifications = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            actions = [action for action in item.get("actions") or [] if isinstance(action, dict)]
            notifications.append({
                "id": str(item.get("id") or ""),
                "createdAt": item.get("created_at"),
                "displayUntil": item.get("display_until"),
                "title": item.get("title"),
                "body": item.get("body"),
                "actions": actions,
            })
        return {
            "nextPollAfter": float(delay) if isinstance(delay, (int, float)) and delay > 0 else 60.0,
            "notifications": notifications,
        }

    async def get_notification_content(self, notification_id: str) -> dict[str, Any] | None:
        return await self._notification(
            NOTIFICATION_CONTENT_PATH, notification_id, body=None,
        )

    async def report_notification_event(self, notification_id: str, event: str) -> bool:
        result = await self._notification(
            NOTIFICATION_EVENTS_PATH, notification_id,
            body={"notification_id": notification_id, "type": event},
        )
        return result is not None

    async def _notification(self, path: str, notification_id: str, *, body: dict[str, Any] | None) -> Any:
        if not notification_id or self.token_for_inference() is None or self._grant is None:
            return None
        token = self._grant.token
        target = path if body is not None else f"{path}?id={quote(notification_id, safe='')}"
        try:
            if body is None:
                # A GET with a token is the same reader; pass an explicit empty marker
                # so _request selects GET without a body.
                return await self._request_get(f"{self.config.harness_origin}{target}", token=token)
            data = await self._request(self.config.harness_origin, path, body=body, token=token)
        except AccountUnauthorized:
            self.invalidate_token(token)
            return None
        except PlatformAuthError:
            return None
        if isinstance(data, dict):
            return data
        return None

    async def _request_get(self, url: str, *, token: str) -> Any:
        headers = {"accept": "application/json", "x-dsh-auth-token": token}
        try:
            async with self._client() as client:
                response = await client.get(url, headers=headers)
                raw = await response.aread()
                await response.aclose()
        except httpx.HTTPError as exc:
            raise PlatformAuthError("no-response") from exc
        if response.status_code == 401:
            raise AccountUnauthorized()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise PlatformAuthError("protocol")
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, ValueError) as exc:
            raise PlatformAuthError("protocol") from exc
        if isinstance(payload, dict) and payload.get("code") == 40003:
            raise AccountUnauthorized()
        if not isinstance(payload, dict) or payload.get("code") != 0:
            raise PlatformAuthError("protocol")
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("biz_code") != 0:
            raise PlatformAuthError("protocol")
        return data.get("biz_data")

    # --- logout -----------------------------------------------------------

    async def logout(self) -> dict[str, Any]:
        """Remove the local grant at once, then revoke the old token in the background."""
        attempt = self._attempt
        if attempt is not None and attempt.task is not None and not attempt.task.done():
            await self.cancel_sign_in(attempt.id)
        token = self._drop_grant()
        if token:
            task = asyncio.create_task(self._revoke(token))
            self._revocations.add(task)
            task.add_done_callback(self._revocations.discard)
        self._attempt = None
        return self.get_state()

    async def _revoke(self, token: str) -> None:
        for attempt in range(self.config.logout_retries + 1):
            if attempt:
                await asyncio.sleep(self.config.logout_delay * (2 ** (attempt - 1)))
            try:
                await self._request(
                    self.config.platform_origin, LOGOUT_PATH, token=token, method="POST",
                )
                return
            except (PlatformAuthError, OSError, ValueError, RuntimeError):
                continue

    async def aclose(self) -> None:
        """Stop the callback listener and drain background revocations."""
        attempt = self._attempt
        if attempt is not None and attempt.task is not None and not attempt.task.done():
            try:
                await self.cancel_sign_in(attempt.id)
            except (RuntimeError, asyncio.CancelledError, OSError):
                pass
        pending = list(self._revocations)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


__all__ = [
    "AccountConfig",
    "AccountUnauthorized",
    "CALLBACK_PATH",
    "CredentialStore",
    "DEFAULT_INFERENCE_ORIGIN",
    "DEFAULT_PLATFORM_ORIGIN",
    "DeepSeekAccountService",
    "GRANT_NAME",
    "PlatformAuthError",
    "browser_url",
    "validate_origin",
]