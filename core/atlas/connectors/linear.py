"""Linear connector backend: credential-bound GraphQL client and operations.

The chain the Settings panel and the agent use — verify the key and list teams,
list issues, create an issue, add a comment, health — lives here, behind the
unified credential lifecycle.  The router (:mod:`atlas.api.linear_integration_router`)
no longer reads a key, migrates a keyring slot, or maps errors: it asks
:func:`atlas.connectors.linear.client_from_store` for a client and translates
the normalized failure.

Posture (unchanged from the previous inline implementation, now centralized):
one fixed GraphQL host, redirects disabled, the API key only ever in a request
header, every error message redacted against the key, and the HTTP transport
injectable so tests and the smoke run against a loopback server.
"""

from __future__ import annotations

import re
from typing import Any, Protocol

import httpx

from atlas.api.network_retry import retry_external_request
from atlas.connectors.registry import (
    Connector,
    ConnectorAuthError,
    ConnectorRequestError,
    ConnectorTimeoutError,
    ConnectorTransportError,
    normalize_http_failure,
)
from atlas.credentials.connector_credentials import (
    ConnectorCredentialNotConfigured,
    ConnectorCredentialStore,
    connector_credentials,
)

GRAPHQL_ENDPOINT = "https://api.linear.app/graphql"
REQUEST_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
CONNECTOR_ID = "linear"

_ISSUE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_MAX_ISSUE_PAGE = 50

IDENTITY_TEAMS_QUERY = """
query AtlasLinearIdentity {
  viewer { id name email }
  teams { nodes { id name } }
}
"""

ISSUES_QUERY = """
query AtlasLinearIssues($first: Int!, $teamId: ID) {
  issues(first: $first, filter: { team: { id: { eq: $teamId } } }) {
    nodes { id identifier title state { name } team { id name } url }
  }
}
"""

ISSUE_CREATE_MUTATION = """
mutation AtlasLinearIssueCreate($input: IssueCreateInput!) {
  issueCreate(input: $input) {
    success
    issue { id title }
  }
}
"""

COMMENT_CREATE_MUTATION = """
mutation AtlasLinearCommentCreate($input: CommentCreateInput!) {
  commentCreate(input: $input) {
    success
    comment { id body }
  }
}
"""


class LinearAPIError(ConnectorRequestError):
    """One Linear request failed; ``status_code``/``detail`` keep the old shape."""

    code = "linear_error"
    status_code = 502

    def __init__(
        self,
        status_code: int = 502,
        detail: str = "Linear API 请求失败",
        *,
        code: str | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            str(detail or "Linear API 请求失败"),
            status_code=status_code,
            code=code,
            retryable=retryable,
            connector_id=CONNECTOR_ID,
        )

    @property
    def detail(self) -> str:
        return str(self)


class LinearResponse(Protocol):
    status_code: int
    text: str

    def json(self) -> Any: ...


HttpFn = Any


def safe_message(value: Any, secret: str = "") -> str:
    """Bound and redact one diagnostic so it never carries the API key."""
    message = str(value or "Linear API 请求失败").strip()
    if secret:
        message = message.replace(secret, "[redacted]")
    return message[:500] or "Linear API 请求失败"


def require_identifier(value: Any, label: str) -> str:
    """Validate one Linear id (team id, issue id) against the accepted grammar."""
    text = str(value or "").strip()
    if not text or not _ISSUE_ID_RE.fullmatch(text):
        raise ValueError(f"Linear {label} 格式无效。")
    return text


async def _send(
    token: str,
    payload: dict[str, Any],
    *,
    http: HttpFn | None,
    endpoint: str,
) -> Any:
    headers = {"Authorization": token, "Content-Type": "application/json"}
    if http is not None:
        response = http("POST", endpoint, headers, payload, None)
        if hasattr(response, "__await__"):
            response = await response
        return response
    async with httpx.AsyncClient(
        timeout=REQUEST_TIMEOUT, follow_redirects=False, trust_env=False,
    ) as client:
        return await client.post(endpoint, headers=headers, json=payload)


async def graphql(
    token: str,
    query: str,
    variables: dict[str, Any] | None = None,
    *,
    http: HttpFn | None = None,
    endpoint: str = GRAPHQL_ENDPOINT,
) -> dict[str, Any]:
    """Send one fixed-host GraphQL request and return its ``data`` mapping."""
    text = str(token or "").strip()
    if not text:
        raise LinearAPIError(502, "Linear API key 为空。", code="credential_rejected")
    payload = {"query": query, "variables": variables or {}}
    try:
        response = await retry_external_request(
            lambda: _send(text, payload, http=http, endpoint=endpoint),
            service="Linear API",
        )
    except httpx.TimeoutException as exc:
        raise LinearAPIError(504, "Linear API 请求超时。", code="timeout", retryable=True) from exc
    except httpx.RequestError as exc:
        raise LinearAPIError(
            502, "无法连接 Linear API。", code="transport_error", retryable=True,
        ) from exc
    except ConnectorRequestError:
        raise
    except Exception as exc:  # noqa: BLE001 - retry_external_request raises HTTPException
        status = getattr(exc, "status_code", None)
        detail = getattr(exc, "detail", None)
        if isinstance(status, int):
            raise LinearAPIError(
                status, safe_message(detail, text), code="upstream_error", retryable=False,
            ) from exc
        raise LinearAPIError(
            502, f"Linear API 请求失败：{type(exc).__name__}", code="upstream_error",
        ) from exc

    if not getattr(response, "is_success", False):
        status = int(getattr(response, "status_code", 500) or 500)
        failure = normalize_http_failure("Linear API", status, "", connector_id=CONNECTOR_ID)
        raise LinearAPIError(
            failure.status_code, str(failure), code=failure.code, retryable=failure.retryable,
        )
    try:
        body = response.json()
    except (ValueError, TypeError, AttributeError) as exc:
        raise LinearAPIError(502, "Linear API 返回了无效 JSON。", code="upstream_error") from exc
    if not isinstance(body, dict):
        raise LinearAPIError(502, "Linear API 返回了无效 GraphQL 响应。", code="upstream_error")
    errors = body.get("errors")
    if isinstance(errors, list) and errors:
        messages = [
            safe_message(item.get("message") if isinstance(item, dict) else item, text)
            for item in errors[:3]
        ]
        raise LinearAPIError(502, "; ".join(messages), code="graphql_error")
    data = body.get("data")
    if not isinstance(data, dict):
        raise LinearAPIError(502, "Linear API 响应缺少 GraphQL data。", code="upstream_error")
    return data


class LinearClient:
    """Fixed-host Linear GraphQL client bound to one credential."""

    def __init__(
        self,
        credential: str,
        *,
        http: HttpFn | None = None,
        endpoint: str = GRAPHQL_ENDPOINT,
    ) -> None:
        if not str(credential or "").strip():
            raise ConnectorCredentialNotConfigured("Linear API key is not configured")
        self._credential = str(credential).strip()
        self._http = http
        self._endpoint = str(endpoint or GRAPHQL_ENDPOINT)

    def __repr__(self) -> str:
        return f"<LinearClient endpoint={self._endpoint!r}>"

    async def _graphql(
        self, query: str, variables: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await graphql(
            self._credential, query, variables, http=self._http, endpoint=self._endpoint,
        )

    async def identity(self) -> dict[str, Any]:
        """The viewer and the teams the key can reach."""
        return _identity(await self._graphql(IDENTITY_TEAMS_QUERY))

    async def list_issues(self, *, team_id: str | None = None,
                          first: int = 20) -> dict[str, Any]:
        """One page of issues, optionally restricted to a team."""
        limit = max(1, min(_MAX_ISSUE_PAGE, int(first)))
        team = require_identifier(team_id, "team ID") if team_id else None
        data = await self._graphql(ISSUES_QUERY, {"first": limit, "teamId": team})
        connection = data.get("issues")
        nodes = connection.get("nodes") if isinstance(connection, dict) else None
        rows = [
            {
                "id": str(node.get("id") or ""),
                "identifier": str(node.get("identifier") or ""),
                "title": str(node.get("title") or ""),
                "state": str((node.get("state") or {}).get("name") or "")
                if isinstance(node.get("state"), dict) else "",
                "team": str((node.get("team") or {}).get("name") or "")
                if isinstance(node.get("team"), dict) else "",
                "url": str(node.get("url") or ""),
            }
            for node in (nodes if isinstance(nodes, list) else [])
            if isinstance(node, dict)
        ]
        return {"team_id": team, "count": len(rows), "issues": rows}

    async def create_issue(self, title: str, description: str, team_id: str) -> dict[str, Any]:
        """Create one issue; ``team_id`` must be a team the key can see."""
        team = require_identifier(team_id, "team ID")
        identity = await self.identity()
        if team not in {item["id"] for item in identity["teams"]}:
            raise LinearAPIError(
                422,
                "所选团队不在当前 Linear 账号可访问的团队列表中。",
                code="invalid_team",
            )
        data = await self._graphql(ISSUE_CREATE_MUTATION, {"input": {
            "title": str(title or "").strip(),
            "description": str(description or "").strip(),
            "teamId": team,
        }})
        result = data.get("issueCreate")
        issue = result.get("issue") if isinstance(result, dict) else None
        if not isinstance(result, dict) or result.get("success") is not True \
                or not isinstance(issue, dict):
            raise LinearAPIError(502, "Linear 未确认 issue 创建成功。", code="upstream_error")
        return {"id": str(issue.get("id") or ""), "title": str(issue.get("title") or title)}

    async def create_comment(self, issue_id: str, body: str) -> dict[str, Any]:
        """Add one comment to an existing issue."""
        issue = require_identifier(issue_id, "issue ID")
        text = str(body or "").strip()
        if not text:
            raise LinearAPIError(422, "评论内容不能为空。", code="invalid_parameters")
        data = await self._graphql(COMMENT_CREATE_MUTATION, {"input": {
            "issueId": issue, "body": text,
        }})
        result = data.get("commentCreate")
        comment = result.get("comment") if isinstance(result, dict) else None
        if not isinstance(result, dict) or result.get("success") is not True \
                or not isinstance(comment, dict):
            raise LinearAPIError(502, "Linear 未确认评论创建成功。", code="upstream_error")
        return {"id": str(comment.get("id") or ""), "body": str(comment.get("body") or text)}

    async def health(self) -> dict[str, Any]:
        """One cheap call proving the key is accepted."""
        identity = await self.identity()
        return {"ok": True, "viewer": identity["viewer"], "team_count": len(identity["teams"])}


def _identity(data: dict[str, Any]) -> dict[str, Any]:
    viewer = data.get("viewer")
    teams_connection = data.get("teams")
    nodes = teams_connection.get("nodes") if isinstance(teams_connection, dict) else None
    if not isinstance(viewer, dict) or not isinstance(nodes, list):
        raise LinearAPIError(502, "Linear API 未返回 viewer 或 teams。", code="upstream_error")
    teams = [
        {"id": item["id"], "name": item["name"]}
        for item in nodes
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and isinstance(item.get("name"), str)
    ]
    return {
        "viewer": {
            "id": str(viewer.get("id") or ""),
            "name": str(viewer.get("name") or ""),
            "email": str(viewer.get("email") or ""),
        },
        "teams": teams,
    }


def identity_payload(identity: dict[str, Any]) -> dict[str, Any]:
    """The Settings-panel status shape for a verified identity."""
    return {
        "configured": True,
        "connected": True,
        "viewer": dict(identity["viewer"]),
        "teams": list(identity["teams"]),
        "error": None,
    }


def account_identity(identity: dict[str, Any]) -> dict[str, Any]:
    """The credential-free identity recorded on the binding."""
    viewer = identity.get("viewer") or {}
    return {
        "id": str(viewer.get("id") or ""),
        "name": str(viewer.get("name") or ""),
        "email": str(viewer.get("email") or ""),
        "teams": [item.get("name", "") for item in identity.get("teams") or []],
    }


class LinearConnector(Connector):
    """Registry entry for Linear's GraphQL API."""

    id = CONNECTOR_ID
    display_name = "Linear"
    auth_kind = "api-key"
    description = "本机保存个人 API key；查看团队并管理 issue。"
    capabilities = ("teams.list", "issues.list", "issues.create", "comments.create")
    default_endpoint = GRAPHQL_ENDPOINT
    READ_OPERATIONS = {"identity": "identity", "issues": "list_issues"}
    timeout_seconds = 15.0

    def build_client(self, credential: str, *, http: HttpFn | None = None,
                     endpoint: str | None = None) -> LinearClient:
        return LinearClient(
            credential, http=http, endpoint=str(endpoint or GRAPHQL_ENDPOINT),
        )

    async def verify_credential(self, credential: str, *, http: HttpFn | None = None,
                                endpoint: str | None = None) -> dict[str, Any]:
        client = self.build_client(credential, http=http, endpoint=endpoint)
        return identity_payload(await client.identity())

    async def health(self, client: LinearClient) -> dict[str, Any]:
        return await client.health()

    def normalize_error(self, exc: BaseException) -> ConnectorRequestError:
        if isinstance(exc, ConnectorRequestError):
            return exc
        if isinstance(exc, ConnectorCredentialNotConfigured):
            return ConnectorAuthError("尚未连接 Linear。", connector_id=self.id)
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            return ConnectorTimeoutError("Linear API 请求超时。", connector_id=self.id)
        if isinstance(exc, httpx.RequestError):
            return ConnectorTransportError("无法连接 Linear API。", connector_id=self.id)
        if isinstance(exc, ValueError):
            return ConnectorRequestError(
                str(exc), status_code=422, code="invalid_parameters", connector_id=self.id,
            )
        return super().normalize_error(exc)


# --- credential-bound convenience seams used by routers --------------------


def _credentials() -> ConnectorCredentialStore:
    return connector_credentials()


def client_from_store(
    *,
    workspace: str = "",
    profile: str = "default",
    http: HttpFn | None = None,
    endpoint: str | None = None,
) -> LinearClient:
    """Build a client from the unified store; raise "not configured" when unbound."""
    secret = _credentials().require(CONNECTOR_ID, workspace=workspace, profile=profile)
    return LinearClient(secret, http=http, endpoint=str(endpoint or GRAPHQL_ENDPOINT))


async def save_credential(
    api_key: str,
    *,
    workspace: str = "",
    profile: str = "default",
    ttl_seconds: float | None = None,
    http: HttpFn | None = None,
    endpoint: str | None = None,
) -> dict[str, Any]:
    """Verify, then bind one Linear API key; returns the verified status payload."""
    verdict = str(api_key or "").strip()
    if not verdict or len(verdict) > 1024:
        raise ValueError("Linear API key 长度无效。")
    client = LinearClient(
        verdict, http=http, endpoint=str(endpoint or GRAPHQL_ENDPOINT),
    )
    identity = identity_payload(await client.identity())
    binding = _credentials().save(
        CONNECTOR_ID,
        verdict,
        workspace=workspace,
        profile=profile,
        display_name="Linear",
        auth_kind="api-key",
        scopes=("teams.list", "issues.list", "issues.create", "comments.create"),
        account_identity=account_identity(identity),
        ttl_seconds=ttl_seconds,
        metadata={"provider": "linear", "endpoint": GRAPHQL_ENDPOINT},
    )
    assert binding.configured
    return identity


async def verified_status(
    *,
    workspace: str = "",
    profile: str = "default",
    http: HttpFn | None = None,
    endpoint: str | None = None,
) -> dict[str, Any]:
    """Verify the bound credential live and report the viewer/teams."""
    client = client_from_store(
        workspace=workspace, profile=profile, http=http, endpoint=endpoint,
    )
    return identity_payload(await client.identity())


async def connector_status(
    *,
    workspace: str = "",
    profile: str = "default",
    http: HttpFn | None = None,
    endpoint: str | None = None,
) -> dict[str, Any]:
    """Status with a contained live verification (never raises for a bad key)."""
    credentials = _credentials()
    binding = credentials.describe(CONNECTOR_ID, workspace=workspace, profile=profile)
    if binding is None or not binding.configured:
        return {
            "configured": False, "connected": False, "viewer": None,
            "teams": [], "error": None,
        }
    try:
        return await verified_status(
            workspace=workspace, profile=profile, http=http, endpoint=endpoint,
        )
    except ConnectorRequestError as exc:
        return {
            "configured": True,
            "connected": False,
            "viewer": None,
            "teams": [],
            "error": safe_message(str(exc)),
        }


def disconnect(
    *, workspace: str = "", profile: str = "default", adopt_legacy: bool = True,
) -> dict[str, Any]:
    """Erase the binding from disk and memory; the report proves it."""
    report = _credentials().disconnect(
        CONNECTOR_ID, workspace=workspace, profile=profile, adopt_legacy=adopt_legacy,
    )
    return {"ok": True, "configured": False, **report.to_dict()}


def truncate_message(value: Any, secret: str = "") -> str:
    return safe_message(value, secret)


__all__ = [
    "COMMENT_CREATE_MUTATION",
    "CONNECTOR_ID",
    "GRAPHQL_ENDPOINT",
    "IDENTITY_TEAMS_QUERY",
    "ISSUE_CREATE_MUTATION",
    "ISSUES_QUERY",
    "LinearAPIError",
    "LinearClient",
    "LinearConnector",
    "REQUEST_TIMEOUT",
    "account_identity",
    "client_from_store",
    "connector_status",
    "disconnect",
    "graphql",
    "identity_payload",
    "require_identifier",
    "safe_message",
    "save_credential",
    "verified_status",
]
