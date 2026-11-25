"""Local Linear integration: thin HTTP seam over the connector backend.

Everything that touches Linear lives in :mod:`atlas.connectors.linear`:

* the credential is saved/erased through the *authorization flow* and the
  unified credential lifecycle (no keyring migration, no ``secrets_store`` read,
  no per-request token cache is kept here),
* the GraphQL protocol, host pinning, retries, redaction and error
  normalization live in the client,
* this module only parses the request body, runs the flow, dispatches the
  operation and translates the normalized failure into an HTTP answer.

All GraphQL writes require an explicit API request from the UI; this module
does not schedule or automatically submit anything to Linear.
"""

from __future__ import annotations

from typing import Any, NoReturn

import httpx  # noqa: F401 - re-exported for the historical check harness that patches AsyncClient
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from atlas.connectors import linear
from atlas.connectors.authorization_flows import TRANSPORT, authorize_connector
from atlas.connectors.registry import (
    ConnectorRequestError,
    default_registry,
)
from atlas.credentials.authorization import AuthorizationError
from atlas.credentials.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialNotConfigured,
    connector_credentials,
)

router = APIRouter(prefix="/api/integrations/linear", tags=["linear"])

CONNECTOR_ID = linear.CONNECTOR_ID
#: Compatibility alias: ``core/scripts/u42_check.py`` calls this seam directly.
_graphql = linear.graphql
LinearAPIError = linear.LinearAPIError


class LinearIssuePayload(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(default="", max_length=30_000)
    team_id: str = Field(min_length=1, max_length=128)


class LinearCommentPayload(BaseModel):
    model_config = {"extra": "forbid"}

    body: str = Field(min_length=1, max_length=20_000)


def _client(*, workspace: str = "", profile: str = "default") -> linear.LinearClient:
    """Build a client from the unified store over the shared transport seam."""
    return linear.client_from_store(
        workspace=workspace,
        profile=profile,
        http=TRANSPORT.http,
        endpoint=TRANSPORT.endpoint_for(CONNECTOR_ID) or linear.GRAPHQL_ENDPOINT,
    )


def _raise_linear_error(exc: ConnectorRequestError) -> NoReturn:
    # The Settings panel renders ``detail`` as a string (LinearIntegrationPanel);
    # keep the pre-PACK-42 shape so the UI is unchanged.
    raise HTTPException(
        status_code=exc.status_code,
        detail=linear.safe_message(str(exc)),
    ) from exc


def _unconfigured() -> dict[str, Any]:
    return {
        "configured": False, "connected": False, "viewer": None,
        "teams": [], "error": None,
    }


@router.get("/status")
async def linear_status(workspace: str = "", profile: str = "default") -> dict[str, Any]:
    binding = connector_credentials().describe(
        CONNECTOR_ID, workspace=workspace, profile=profile,
    )
    if binding is None or not binding.configured:
        return _unconfigured()
    try:
        identity = await default_registry().read(
            CONNECTOR_ID, "identity",
            workspace=workspace, profile=profile,
            http=TRANSPORT.http,
            endpoint=TRANSPORT.endpoint_for(CONNECTOR_ID),
        )
    except ConnectorRequestError as exc:
        return {
            "configured": True,
            "connected": False,
            "viewer": None,
            "teams": [],
            "error": linear.safe_message(str(exc)),
        }
    return linear.identity_payload(identity)


@router.get("/health")
async def linear_health(
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    """One live identity call proving the stored key is still accepted."""
    health = await default_registry().health(
        CONNECTOR_ID,
        workspace=workspace,
        profile=profile,
        http=TRANSPORT.http,
        endpoint=TRANSPORT.endpoint_for(CONNECTOR_ID),
    )
    if not health.ok and health.state == "missing_credentials":
        raise HTTPException(
            status_code=503,
            detail="尚未连接 Linear，请先保存并验证个人 API key。",
        )
    return health.to_dict()


@router.put("/credential")
async def save_linear_credential(request: Request) -> dict[str, Any]:
    try:
        body: Any = await request.json()
    except Exception as exc:  # noqa: BLE001 - an unparseable body is a 422
        raise HTTPException(
            status_code=422, detail="请求必须包含 JSON 格式的 API key。",
        ) from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=422, detail="请求必须包含 JSON 格式的 API key。")
    raw_token = body.get("api_key")
    if not isinstance(raw_token, str):
        raise HTTPException(status_code=422, detail="Linear API key 必须是字符串。")
    token = raw_token.strip()
    if not token or len(token) > 1024:
        raise HTTPException(status_code=422, detail="Linear API key 长度无效。")
    workspace = str(body.get("workspace") or "")
    profile = str(body.get("profile") or "default")
    try:
        outcome = await authorize_connector(
            CONNECTOR_ID, token, workspace=workspace, profile=profile,
        )
    except ConnectorRequestError as exc:
        _raise_linear_error(exc)
    except AuthorizationError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=str(exc),
        ) from exc
    except ConnectorCredentialError as exc:
        raise HTTPException(
            status_code=503, detail="系统凭据库写入失败；Linear API key 未保存。",
        ) from exc
    if not outcome.authorized or not isinstance(outcome.data, dict):
        raise HTTPException(status_code=422, detail="Linear API key 未通过验证。")
    return linear.identity_payload(outcome.data)


@router.delete("/credential")
async def clear_linear_credential(
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    try:
        report = connector_credentials().disconnect(
            CONNECTOR_ID, workspace=workspace, profile=profile, adopt_legacy=True,
        )
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="系统凭据库删除失败。") from exc
    return {"ok": True, "configured": False, **report.to_dict()}


@router.get("/issues")
async def list_linear_issues(
    team_id: str | None = None, first: int = 20,
    workspace: str = "", profile: str = "default",
) -> dict[str, Any]:
    try:
        return await default_registry().read(
            CONNECTOR_ID, "issues",
            workspace=workspace, profile=profile,
            http=TRANSPORT.http,
            endpoint=TRANSPORT.endpoint_for(CONNECTOR_ID),
            team_id=team_id, first=first,
        )
    except ConnectorCredentialNotConfigured as exc:
        raise HTTPException(
            status_code=409, detail="尚未连接 Linear，请先保存并验证个人 API key。",
        ) from exc
    except ConnectorRequestError as exc:
        _raise_linear_error(exc)


@router.post("/issues")
async def create_linear_issue(payload: LinearIssuePayload) -> dict[str, Any]:
    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=422, detail="标题和团队不能为空。")
    try:
        team_id = linear.require_identifier(payload.team_id, "team ID")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        client = _client()
        return await client.create_issue(title, payload.description, team_id)
    except ConnectorCredentialNotConfigured as exc:
        raise HTTPException(
            status_code=409, detail="尚未连接 Linear，请先保存并验证个人 API key。",
        ) from exc
    except ConnectorRequestError as exc:
        _raise_linear_error(exc)


@router.post("/issues/{issue_id}/comments")
async def create_linear_comment(issue_id: str, payload: LinearCommentPayload) -> dict[str, Any]:
    try:
        identifier = linear.require_identifier(issue_id, "issue ID")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    body = payload.body.strip()
    if not body:
        raise HTTPException(status_code=422, detail="评论内容不能为空。")
    try:
        client = _client()
        return await client.create_comment(identifier, body)
    except ConnectorCredentialNotConfigured as exc:
        raise HTTPException(
            status_code=409, detail="尚未连接 Linear，请先保存并验证个人 API key。",
        ) from exc
    except ConnectorRequestError as exc:
        _raise_linear_error(exc)


__all__ = [
    "CONNECTOR_ID",
    "LinearAPIError",
    "LinearCommentPayload",
    "LinearIssuePayload",
    "router",
]
