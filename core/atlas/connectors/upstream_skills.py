"""Upstream Skills connector: list and read a vendor skill catalog.

Port of the DSH ``upstream-skills`` seam (``packages/connector/upstream-skills``)
to Atlas' connector contract: instead of downloading archives, the connector
reads a *controlled* catalog endpoint — one fixed HTTPS base URL, a bearer
credential from the unified store, and two read operations:

``catalog``
    list the skills the endpoint publishes (name, description, version, files).
``skill``
    read one skill's entry document by *validated name*, never by path.

What the connector deliberately cannot do:

* it never accepts a URL from a caller — the base URL is construction/config
  only and must be HTTPS (plain HTTP is accepted solely for an explicit loopback
  test/smoke endpoint),
* it never resolves a caller-supplied path: a skill name is validated against
  ``[a-z0-9][a-z0-9._-]*`` and percent-quoted into a fixed ``/skills/<name>``
  suffix, so ``..`` or an absolute path cannot escape,
* it never executes, installs or writes a downloaded file; the caller receives
  a bounded JSON document and decides.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

import httpx

from atlas.connectors.registry import (
    Connector,
    ConnectorAuthError,
    ConnectorNotFoundError,
    ConnectorRequestError,
    ConnectorTimeoutError,
    ConnectorTransportError,
    normalize_http_failure,
)
from atlas.credentials.connector_credentials import connector_credentials

CONNECTOR_ID = "upstream-skills"
DEFAULT_ENDPOINT = "https://skills.atlas.app/v1"
ENDPOINT_ENV = "ATLAS_UPSTREAM_SKILLS_URL"
REQUEST_TIMEOUT = httpx.Timeout(10.0, connect=4.0)
MAX_BODY_BYTES = 512 * 1024
MAX_CATALOG_ITEMS = 200

_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


class UpstreamSkillsError(ConnectorRequestError):
    """One catalog request failed; the normalized taxonomy with a local tag."""

    code = "upstream_skills_error"
    status_code = 502

    def __init__(self, message: str, *, status_code: int = 502,
                 code: str | None = None, retryable: bool = False) -> None:
        super().__init__(
            message, status_code=status_code, code=code,
            retryable=retryable, connector_id=CONNECTOR_ID,
        )


class UpstreamSkillsResponse(Protocol):
    status_code: int
    text: str

    def json(self) -> Any: ...


HttpFn = Any


def default_endpoint() -> str:
    """The configured catalog base URL (an explicit override wins)."""
    override = os.environ.get(ENDPOINT_ENV, "").strip()
    return override or DEFAULT_ENDPOINT


def validate_endpoint(value: str, *, allow_insecure: bool = False) -> str:
    """Admit one catalog base URL.

    HTTPS with no credentials, query or fragment.  Plain HTTP is admitted only
    when the caller says so *and* the host is loopback, which is what a local
    smoke server needs; any other plain-HTTP origin is refused, so a
    misconfiguration cannot silently send a bearer token in the clear.
    """
    text = str(value or "").strip()
    if not text:
        raise UpstreamSkillsError(
            "upstream skill catalog URL is not configured", code="invalid_endpoint",
        )
    parts = urlsplit(text)
    if parts.username or parts.password or parts.query or parts.fragment:
        raise UpstreamSkillsError(
            "upstream skill catalog URL must not carry credentials, a query, or a fragment",
            code="invalid_endpoint",
        )
    host = (parts.hostname or "").lower()
    if parts.scheme == "https" and host:
        return text.rstrip("/")
    if allow_insecure and parts.scheme == "http" and host in _LOOPBACK_HOSTS:
        return text.rstrip("/")
    raise UpstreamSkillsError(
        "upstream skill catalog URL must be an HTTPS URL without credentials"
        " (plain HTTP is accepted only for a loopback test endpoint)",
        code="invalid_endpoint",
    )


def validate_skill_name(value: Any) -> str:
    """One catalog skill name; the only caller-supplied path component kept."""
    name = str(value or "").strip()
    if not _SKILL_NAME_RE.fullmatch(name):
        raise UpstreamSkillsError(
            "skill name must match [a-z0-9][a-z0-9._-]* (max 128 characters)",
            status_code=422, code="invalid_skill_name",
        )
    return name


class UpstreamSkillsClient:
    """Read-only client over one controlled catalog endpoint."""

    def __init__(
        self,
        credential: str,
        *,
        http: HttpFn | None = None,
        endpoint: str | None = None,
        allow_insecure: bool = False,
    ) -> None:
        if not str(credential or "").strip():
            raise UpstreamSkillsError(
                "upstream skill catalog token is not configured",
                status_code=409, code="not_configured",
            )
        self._credential = str(credential).strip()
        self._http = http
        self._allow_insecure = bool(allow_insecure)
        self._base = validate_endpoint(
            endpoint or default_endpoint(), allow_insecure=self._allow_insecure,
        )

    def __repr__(self) -> str:
        return f"<UpstreamSkillsClient endpoint={self._base!r}>"

    @property
    def endpoint(self) -> str:
        return self._base

    def _url(self, *segments: str) -> str:
        tail = "/".join(quote(segment, safe="") for segment in segments)
        return f"{self._base}/{tail}" if tail else self._base

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._credential}",
            "Accept": "application/json",
        }

    async def _request(self, url: str) -> dict[str, Any]:
        try:
            if self._http is not None:
                response = self._http("GET", url, self._headers(), None, None)
                if hasattr(response, "__await__"):
                    response = await response
            else:
                async with httpx.AsyncClient(
                    timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False,
                ) as client:
                    response = await client.get(
                        url, headers=self._headers(),
                    )
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise UpstreamSkillsError(
                "upstream skill catalog request timed out",
                status_code=504, code="timeout", retryable=True,
            ) from exc
        except (httpx.RequestError, OSError) as exc:
            raise UpstreamSkillsError(
                f"upstream skill catalog network error: {type(exc).__name__}",
                code="transport_error", retryable=True,
            ) from exc
        status = int(getattr(response, "status_code", 500) or 500)
        text = str(getattr(response, "text", "") or "")
        if len(text.encode("utf-8", errors="ignore")) > MAX_BODY_BYTES:
            raise UpstreamSkillsError(
                "upstream skill catalog response exceeded the size limit",
                code="response_too_large",
            )
        if status >= 400:
            failure = normalize_http_failure(
                "Upstream Skills", status, "", connector_id=CONNECTOR_ID,
            )
            if status in {401, 403}:
                raise ConnectorAuthError(str(failure), connector_id=CONNECTOR_ID)
            if status == 404:
                raise ConnectorNotFoundError(str(failure), connector_id=CONNECTOR_ID)
            raise UpstreamSkillsError(
                str(failure), code=failure.code, retryable=failure.retryable,
            )
        payload: Any
        try:
            payload = response.json() if hasattr(response, "json") else json.loads(text)
        except (ValueError, TypeError, AttributeError) as exc:
            raise UpstreamSkillsError(
                "upstream skill catalog returned invalid JSON", code="invalid_response",
            ) from exc
        if not isinstance(payload, dict):
            raise UpstreamSkillsError(
                "upstream skill catalog response must be a JSON object",
                code="invalid_response",
            )
        return payload

    async def list_catalog(self, *, page_size: int = 50) -> dict[str, Any]:
        """List the catalog's skills; names are re-validated on the way out."""
        limit = max(1, min(MAX_CATALOG_ITEMS, int(page_size)))
        payload = await self._request(self._url("catalog"))
        rows = payload.get("skills")
        items: list[dict[str, Any]] = []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict):
                continue
            try:
                name = validate_skill_name(row.get("name"))
            except UpstreamSkillsError:
                # A malformed entry is dropped rather than echoed to the caller.
                continue
            items.append({
                "name": name,
                "description": str(row.get("description") or "")[:500],
                "version": str(row.get("version") or "")[:64],
                "entry": str(row.get("entry") or "SKILL.md")[:128],
                "files": [
                    str(item)[:256] for item in (row.get("files") or [])
                    if isinstance(item, str)
                ][:64],
            })
            if len(items) >= limit:
                break
        return {
            "count": len(items),
            "skills": items,
            "catalog_version": str(payload.get("version") or "")[:64],
        }

    async def read_skill(self, name: str, *, max_chars: int = 200_000) -> dict[str, Any]:
        """Read one skill document by validated name."""
        skill = validate_skill_name(name)
        payload = await self._request(self._url("skills", skill))
        content = payload.get("content")
        if not isinstance(content, str):
            raise UpstreamSkillsError(
                "upstream skill document has no content",
                code="invalid_response",
            )
        limit = max(1, min(MAX_BODY_BYTES, int(max_chars)))
        if len(content) > limit:
            raise UpstreamSkillsError(
                "upstream skill document exceeded the size limit",
                code="response_too_large",
            )
        return {
            "name": skill,
            "description": str(payload.get("description") or "")[:500],
            "entry": str(payload.get("entry") or "SKILL.md")[:128],
            "content": content,
            "truncated": len(content) >= limit,
        }

    async def health(self) -> dict[str, Any]:
        """One cheap catalog call proving the token is accepted."""
        catalog = await self.list_catalog(page_size=1)
        return {"ok": True, "catalog_reachable": True, "sample_count": catalog["count"]}


class UpstreamSkillsConnector(Connector):
    """Registry entry for the upstream skill catalog."""

    id = CONNECTOR_ID
    display_name = "Upstream Skills"
    auth_kind = "token"
    description = "读取受控上游技能目录；按名称拉取技能文档，不接受任意 URL 或路径。"
    capabilities = ("skills.catalog", "skills.read")
    default_endpoint = DEFAULT_ENDPOINT
    READ_OPERATIONS = {"catalog": "list_catalog", "skill": "read_skill"}
    timeout_seconds = 10.0

    def build_client(self, credential: str, *, http: HttpFn | None = None,
                     endpoint: str | None = None) -> UpstreamSkillsClient:
        return UpstreamSkillsClient(
            credential,
            http=http,
            endpoint=str(endpoint or default_endpoint()),
            allow_insecure=_is_loopback_endpoint(endpoint or default_endpoint()),
        )

    async def verify_credential(self, credential: str, *, http: HttpFn | None = None,
                                endpoint: str | None = None) -> dict[str, Any]:
        client = self.build_client(credential, http=http, endpoint=endpoint)
        return await client.list_catalog(page_size=1)

    async def health(self, client: UpstreamSkillsClient) -> dict[str, Any]:
        return await client.health()

    def normalize_error(self, exc: BaseException) -> ConnectorRequestError:
        if isinstance(exc, ConnectorRequestError):
            return exc
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return ConnectorTimeoutError(
                "upstream skill catalog request timed out", connector_id=self.id,
            )
        if isinstance(exc, (httpx.RequestError, OSError)):
            return ConnectorTransportError(
                "upstream skill catalog network error", connector_id=self.id,
            )
        return super().normalize_error(exc)


def _is_loopback_endpoint(value: str) -> bool:
    parts = urlsplit(str(value or ""))
    return parts.scheme == "http" and (parts.hostname or "").lower() in _LOOPBACK_HOSTS


# --- credential-bound convenience seams used by the router -----------------


def save_credential(
    token: str,
    *,
    workspace: str = "",
    profile: str = "default",
    endpoint: str | None = None,
    ttl_seconds: float | None = None,
    http: HttpFn | None = None,
) -> Any:
    """Bind one catalog token after the caller has verified it."""
    text = str(token or "").strip()
    if not text:
        raise UpstreamSkillsError(
            "upstream skill catalog token is not configured",
            status_code=422, code="invalid_parameters",
        )
    return connector_credentials().save(
        CONNECTOR_ID,
        text,
        workspace=workspace,
        profile=profile,
        display_name="Upstream Skills",
        auth_kind="token",
        scopes=("skills.catalog", "skills.read"),
        account_identity={"endpoint": str(endpoint or default_endpoint())[:300]},
        ttl_seconds=ttl_seconds,
        metadata={"provider": "upstream-skills"},
    )


def client_from_store(
    *,
    workspace: str = "",
    profile: str = "default",
    endpoint: str | None = None,
    http: HttpFn | None = None,
) -> UpstreamSkillsClient:
    """Build a catalog client from the unified store."""
    secret = connector_credentials().require(
        CONNECTOR_ID, workspace=workspace, profile=profile,
    )
    target = str(endpoint or default_endpoint())
    return UpstreamSkillsClient(
        secret, http=http, endpoint=target, allow_insecure=_is_loopback_endpoint(target),
    )


def disconnect(
    *, workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    report = connector_credentials().disconnect(
        CONNECTOR_ID, workspace=workspace, profile=profile,
    )
    return {"ok": True, **report.to_dict()}


__all__ = [
    "CONNECTOR_ID",
    "DEFAULT_ENDPOINT",
    "ENDPOINT_ENV",
    "MAX_BODY_BYTES",
    "UpstreamSkillsClient",
    "UpstreamSkillsConnector",
    "UpstreamSkillsError",
    "client_from_store",
    "default_endpoint",
    "disconnect",
    "save_credential",
    "validate_endpoint",
    "validate_skill_name",
]
