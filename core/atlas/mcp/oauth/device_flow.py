"""RFC 8628 device authorization flow for MCP servers.

Device authorization is the interactive alternative for servers that cannot
open a browser callback (headless hosts, SSH sessions, appliance logins). The
poller owns the RFC-mandated ``authorization_pending`` / ``slow_down`` retry
state machine; sleeping and time are injected so tests never wait in real time.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from atlas.mcp.oauth.manager import OAuthError, OAuthErrorKind, OAuthTokens
from atlas.mcp.oauth.pkce import TokenHttpPost, validate_authorization_url

__all__ = [
    "DEVICE_CODE_GRANT_TYPE",
    "DeviceAuthorization",
    "DeviceFlowError",
    "DeviceFlowExpired",
    "DeviceFlowPoller",
    "request_device_authorization",
]

DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

#: RFC 8628 §3.2 default polling interval when the server omits ``interval``.
DEFAULT_POLL_INTERVAL = 5.0

#: RFC 8628 §3.5: ``slow_down`` increases the interval by five seconds.
SLOW_DOWN_INCREMENT = 5.0

#: Upper bound for one token POST so a hung socket cannot stall the poller.
_POST_TIMEOUT = 30.0


class DeviceFlowError(OAuthError):
    """A device authorization exchange failed in a non-retryable way."""

    def __init__(
        self,
        message: str,
        kind: OAuthErrorKind | str = OAuthErrorKind.INVALID_RESPONSE,
    ) -> None:
        super().__init__(kind, message)


class DeviceFlowExpired(DeviceFlowError):  # noqa: N818 - public name fixed by the API contract
    """The device code expired before a human approved it."""

    def __init__(self, message: str = "device authorization expired before approval") -> None:
        super().__init__(message, OAuthErrorKind.EXPIRED)


@dataclass(frozen=True, slots=True)
class DeviceAuthorization:
    """One RFC 8628 device authorization response; the code stays secret."""

    device_code: str = field(repr=False)
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    expires_in: float
    interval: float


def _positive_seconds(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeviceFlowError(f"device authorization has an invalid {label}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise DeviceFlowError(f"device authorization has an invalid {label}")
    return number


def _payload(value: Any) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise DeviceFlowError("device authorization response is not an object")
    return value


async def request_device_authorization(
    *,
    device_authorization_endpoint: str,
    client_id: str,
    scopes: str | None,
    http_post: TokenHttpPost,
) -> DeviceAuthorization:
    """Start a device authorization and return its user-facing instructions."""
    validate_authorization_url(device_authorization_endpoint)
    if not isinstance(client_id, str) or not client_id:
        raise DeviceFlowError("device authorization requires a client_id", OAuthErrorKind.CONFIG)
    form: dict[str, str] = {"client_id": client_id}
    if scopes:
        form["scope"] = str(scopes)
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
    }
    try:
        status, response = await asyncio.wait_for(
            http_post(device_authorization_endpoint, form, headers), timeout=_POST_TIMEOUT
        )
    except TimeoutError as exc:
        raise DeviceFlowError(
            "device authorization endpoint timed out", OAuthErrorKind.TIMEOUT
        ) from exc
    except Exception as exc:  # noqa: BLE001 - always re-raised as a typed device failure
        raise DeviceFlowError(
            f"device authorization request failed: {type(exc).__name__}",
            OAuthErrorKind.UNAVAILABLE,
        ) from exc
    if status >= 400 or not isinstance(response, Mapping):
        raise DeviceFlowError(
            f"device authorization request failed (HTTP {status})",
            OAuthErrorKind.REJECTED,
        )
    payload = _payload(response)
    device_code = payload.get("device_code")
    user_code = payload.get("user_code")
    verification_uri = payload.get("verification_uri", payload.get("verification_url"))
    for name, value in (
        ("device_code", device_code),
        ("user_code", user_code),
        ("verification_uri", verification_uri),
    ):
        if not isinstance(value, str) or not value:
            raise DeviceFlowError(f"device authorization is missing {name}")
    expires_in = _positive_seconds(payload.get("expires_in"), "expires_in")
    interval_raw = payload.get("interval", DEFAULT_POLL_INTERVAL)
    interval = _positive_seconds(interval_raw, "interval")
    complete = payload.get("verification_uri_complete")
    return DeviceAuthorization(
        device_code=device_code,
        user_code=user_code,
        verification_uri=verification_uri,
        verification_uri_complete=complete if isinstance(complete, str) and complete else None,
        expires_in=expires_in,
        interval=interval,
    )


class DeviceFlowPoller:
    """Poll a token endpoint until the device grant is approved or expires."""

    def __init__(
        self,
        http_post: TokenHttpPost,
        *,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not callable(http_post):
            raise DeviceFlowError(
                "device flow poller requires an http_post callable",
                OAuthErrorKind.CONFIG,
            )
        self._http_post = http_post
        self._sleep = sleep
        self._clock = clock

    async def poll(
        self,
        *,
        token_endpoint: str,
        device_code: str,
        interval: float,
        expires_in: float,
        client_id: str,
    ) -> OAuthTokens:
        """Run the polling loop; ``authorization_pending`` continues, expiry stops."""
        if not isinstance(device_code, str) or not device_code:
            raise DeviceFlowError("device flow requires a device code", OAuthErrorKind.CONFIG)
        if not isinstance(client_id, str) or not client_id:
            raise DeviceFlowError("device flow requires a client_id", OAuthErrorKind.CONFIG)
        validate_authorization_url(token_endpoint)
        interval = _positive_seconds(interval, "interval")
        expires_in = _positive_seconds(expires_in, "expires_in")
        deadline = self._clock() + expires_in
        form: dict[str, str] = {
            "grant_type": DEVICE_CODE_GRANT_TYPE,
            "device_code": device_code,
            "client_id": client_id,
        }
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        while True:
            if self._clock() >= deadline:
                raise DeviceFlowExpired()
            if self._clock() + interval > deadline:
                raise DeviceFlowExpired()
            await self._sleep(interval)
            if self._clock() >= deadline:
                raise DeviceFlowExpired()
            response: tuple[int, Mapping[str, Any]] | None = None
            try:
                response = await asyncio.wait_for(
                    self._http_post(token_endpoint, dict(form), dict(headers)),
                    timeout=_POST_TIMEOUT,
                )
            except TimeoutError:
                # RFC 8628 §3.5: a connection timeout means polling too fast.
                interval *= 2
            except OSError:
                interval *= 2
            if response is None:
                continue
            status, raw_payload = response
            payload = raw_payload if isinstance(raw_payload, Mapping) else {}
            if 200 <= status < 300:
                tokens = self._tokens(payload)
                return tokens
            error = payload.get("error")
            error = str(error)[:80] if error else ""
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += SLOW_DOWN_INCREMENT
                continue
            if error == "expired_token":
                raise DeviceFlowExpired()
            if error == "access_denied":
                raise DeviceFlowError(
                    "device authorization was denied by the user", OAuthErrorKind.DENIED
                )
            if status >= 500 or status == 429:
                raise DeviceFlowError(
                    f"token endpoint returned HTTP {status}", OAuthErrorKind.UNAVAILABLE
                )
            detail = f" ({error})" if error else ""
            raise DeviceFlowError(
                f"device authorization failed{detail}", OAuthErrorKind.REJECTED
            )

    def _tokens(self, payload: Mapping[str, Any]) -> OAuthTokens:
        try:
            tokens = OAuthTokens.from_payload(payload, now=time.time())
        except OAuthError as exc:
            raise DeviceFlowError(
                "device token response is unusable", OAuthErrorKind.INVALID_RESPONSE
            ) from exc
        if not isinstance(tokens.token_type, str) or tokens.token_type.lower() != "bearer":
            raise DeviceFlowError(
                "device token response is not a bearer token", OAuthErrorKind.INVALID_RESPONSE
            )
        if tokens.expires_in is not None and not (
            math.isfinite(tokens.expires_in) and tokens.expires_in > 0
        ):
            raise DeviceFlowError(
                "device token response has an invalid expires_in",
                OAuthErrorKind.INVALID_RESPONSE,
            )
        return tokens
