"""Local named secrets API.

Values are write-only on the normal surface. The only read-back is the explicit
temporary reveal endpoint, which is gated to a loopback client. A request that
carries browser metadata (``Origin`` — including the local dev page and the
packaged renderer's ``Origin: null`` — or ``Sec-Fetch-Site``) must present a
valid ``X-Atlas-Api-Token``; ``X-Atlas-Local-Confirm`` alone is never enough for
a browser context. A pure local process with no ``Origin`` may still use the
confirmation marker. Every reveal writes a value-free audit line.
"""
from __future__ import annotations

import ipaddress
from typing import Any

import structlog
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from atlas import secrets_store
from atlas.origin_guard import TOKEN_HEADER, is_trusted

router = APIRouter(prefix="/api/secrets", tags=["secrets"])
log = structlog.get_logger(__name__)

class SecretInput(BaseModel):
    name: str
    value: str
    description: str = ""
    scope: str = "global"

def _reveal_is_local(request: Request) -> bool:
    """A non-IP peer (UDS/TestClient) is local; every networked peer must be loopback."""
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


# A probe origin/host that is never trusted and never loopback. ``is_trusted``
# answers two questions at once — "is this token valid" *and* "is this Origin an
# allowed local dev page" — and the reveal gate needs only the first: a page
# served from the allowed dev origin would otherwise prove nothing. With a
# non-allow-listed Origin, a cross-site fetch marker, and a non-loopback client
# host, the token branch is the only way ``is_trusted`` can return True.
_PROBE_ORIGIN = "https://token-probe.invalid"
_PROBE_HOST = "203.0.113.1"  # TEST-NET-3, never a loopback address


def _token_is_valid(token: str | None) -> bool:
    """True only when *token* alone is accepted, independent of Origin rules."""
    if not token:
        return False
    return is_trusted(
        _PROBE_ORIGIN, token, fetch_site="cross-site", client_host=_PROBE_HOST,
    )


def _reveal_may_read(request: Request) -> bool:
    if not _reveal_is_local(request):
        return False
    token = request.headers.get(TOKEN_HEADER)
    origin = request.headers.get("origin")
    fetch_site = request.headers.get("sec-fetch-site")
    # Any browser context (a local dev page, the file:// renderer sending
    # Origin: null, or a same-origin fetch) must prove it is Atlas with the
    # per-launch token. The confirm marker is only a local-process signal and
    # must not be accepted just because the browser happens to be on loopback.
    if origin is not None or fetch_site is not None:
        return _token_is_valid(token)
    if _token_is_valid(token):
        return True
    if token:
        # A token was offered and rejected. Falling through to the confirm
        # marker here would let a guesser treat any non-empty header as a
        # presence check; a wrong token must fail closed.
        return False
    # Explicit operator confirmation from a loopback process with no browser
    # headers. Such a process can already read the encrypted store's key, so this
    # marker adds intent, not a new capability; it never authorizes a remote
    # client (checked above) or a browser request (checked before this line).
    return request.headers.get("x-atlas-local-confirm", "").lower() in {"1", "true", "yes"}

@router.get("")
async def list_secrets() -> dict[str, Any]:
    return {"secrets": secrets_store.list_secrets()}


@router.put("")
async def put_secret(req: SecretInput) -> dict[str, Any]:
    try:
        return secrets_store.set_secret(req.name, req.value, req.description, req.scope)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/{name}")
async def remove_secret(name: str) -> dict[str, bool]:
    return {"deleted": secrets_store.delete_secret(name)}

@router.post("/{name}/reveal")
async def reveal_secret(name: str, request: Request) -> dict[str, str]:
    normalized = str(name).upper()
    if not _reveal_may_read(request):
        log.warning(
            "secrets.reveal_denied", name=normalized,
            client=request.client.host if request.client else "",
        )
        raise HTTPException(
            403,
            "Secret reveal is available only to a confirmed local Atlas client",
        )
    value = secrets_store.reveal_secret(normalized)
    if value is None:
        raise HTTPException(404, "Secret not found")
    # Never log the value or a prefix of it; the name and outcome are enough to audit.
    log.info(
        "secrets.revealed", name=normalized, outcome="allowed",
        client=request.client.host if request.client else "",
    )
    return {"value": value}
