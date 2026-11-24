"""The connector authorization flows registered with the authorization seam.

One flow per connector, each following the same three steps:

1. **notify** the surface what the human must do (never a secret),
2. **prompt** for the credential (`secret` prompt) — a decline is an outcome,
3. **verify then commit** through the connector's own client and the unified
   credential lifecycle, so a key that the provider rejects is never persisted.

The routers do not carry a second copy of this protocol: an HTTP save endpoint
starts a real attempt with :class:`~atlas.credentials.authorization.HeadlessInteraction`
supplying the value the user typed, so the HTTP path and the interactive path
share one write chain.

:data:`TRANSPORT` is the composition seam for the verification call (an
injectable HTTP client and/or an alternate base URL).  It is closed over rather
than copied, so a test or smoke run can point verification at a loopback server
without monkeypatching the connector modules.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import structlog

from atlas.connectors import linear, notion, upstream_skills
from atlas.connectors.registry import ConnectorRequestError, default_registry
from atlas.credentials.authorization import (
    AuthorizationDeclinedError,
    AuthorizationFlow,
    AuthorizationMethod,
    AuthorizationNotice,
    AuthorizationOutcome,
    AuthorizationPrompt,
    AuthorizationService,
    AuthorizationSession,
    HeadlessInteraction,
    authorization_service,
)
from atlas.credentials.connector_credentials import (
    ConnectorCredentialStore,
    connector_credentials,
)

log = structlog.get_logger()


@dataclass
class FlowTransport:
    """Injectable transport for the flows' and routers' HTTP round trips.

    ``endpoints`` maps a connector id to the base URL its client should use
    (default: the connector's own fixed host), so an installation can point a
    connector at a self-hosted gateway; ``http`` replaces the transport itself
    (a loopback fake in tests/smoke).  One mutable instance is the single seam,
    so no module ever carries a second endpoint copy.
    """

    http: Any = None
    endpoints: dict[str, str] = field(default_factory=dict)

    def endpoint_for(self, connector_id: str) -> str | None:
        return self.endpoints.get(str(connector_id))

    def reset(self) -> None:
        self.http = None
        self.endpoints.clear()


TRANSPORT = FlowTransport()


def _scope(session: AuthorizationSession) -> tuple[str, str]:
    workspace = str(session.context.get("workspace") or "")
    profile = str(session.context.get("profile") or "default")
    return workspace, profile


def _configured(
    connector_id: str, session: AuthorizationSession, credentials: ConnectorCredentialStore,
) -> bool:
    workspace, profile = _scope(session)
    binding = credentials.describe(connector_id, workspace=workspace, profile=profile)
    return bool(binding is not None and binding.configured)


def _prompt_label(connector_id: str) -> str:
    registry = default_registry()
    return registry.status(connector_id)["name"]


def _linear_flow(credentials: ConnectorCredentialStore) -> AuthorizationFlow:
    connector_id = linear.CONNECTOR_ID

    async def run(session: AuthorizationSession) -> None:
        session.notify(AuthorizationNotice(
            message="在 Linear「Settings → API → Personal API keys」创建 key，然后粘贴到此处。",
            url="https://linear.app/settings/api",
        ))
        secret = (await session.prompt(AuthorizationPrompt(
            kind="secret", message="Linear 个人 API key", placeholder="lin_api_…",
        ))).strip()
        if not secret:
            raise AuthorizationDeclinedError("Linear API key 为空")
        identity = await linear.LinearConnector().verify_credential(
            secret,
            http=TRANSPORT.http,
            endpoint=TRANSPORT.endpoint_for(connector_id) or linear.GRAPHQL_ENDPOINT,
        )
        workspace, profile = _scope(session)

        def commit() -> Any:
            return credentials.save(
                connector_id,
                secret,
                workspace=workspace,
                profile=profile,
                display_name="Linear",
                auth_kind="api-key",
                scopes=("teams.list", "issues.list", "issues.create", "comments.create"),
                account_identity=linear.account_identity(identity),
                metadata={"provider": "linear", "endpoint": linear.GRAPHQL_ENDPOINT},
            )

        await session.commit(commit)
        session.result = dict(identity)

    return AuthorizationFlow(
        key=connector_id,
        label="Linear",
        methods=(AuthorizationMethod("api-key", "个人 API key"),),
        run=run,
        verify=lambda session: _configured(connector_id, session, credentials),
    )


def _notion_flow(credentials: ConnectorCredentialStore) -> AuthorizationFlow:
    connector_id = notion.CONNECTOR_ID

    async def run(session: AuthorizationSession) -> None:
        session.notify(AuthorizationNotice(
            message="在 Notion「Settings → Connections」创建 integration token 并授权页面。",
            url="https://www.notion.so/my-integrations",
        ))
        secret = (await session.prompt(AuthorizationPrompt(
            kind="secret", message="Notion integration token", placeholder="ntn_…",
        ))).strip()
        if not secret:
            raise AuthorizationDeclinedError("Notion token 为空")
        verification = await notion.NotionConnector().verify_credential(
            secret,
            http=TRANSPORT.http,
            endpoint=TRANSPORT.endpoint_for(connector_id) or notion.NOTION_API_BASE,
        )
        workspace, profile = _scope(session)

        def commit() -> Any:
            return credentials.save(
                connector_id,
                secret,
                workspace=workspace,
                profile=profile,
                display_name="Notion",
                auth_kind="token",
                scopes=("search", "pages.read", "pages.write"),
                account_identity={
                    "result_count": int(verification.get("result_count") or 0),
                },
                metadata={"provider": "notion", "endpoint": notion.NOTION_API_BASE},
            )

        await session.commit(commit)
        session.result = {
            "ok": bool(verification.get("ok")),
            "result_count": int(verification.get("result_count") or 0),
        }

    return AuthorizationFlow(
        key=connector_id,
        label="Notion",
        methods=(AuthorizationMethod("token", "Integration token"),),
        run=run,
        verify=lambda session: _configured(connector_id, session, credentials),
    )


def _upstream_skills_flow(credentials: ConnectorCredentialStore) -> AuthorizationFlow:
    connector_id = upstream_skills.CONNECTOR_ID

    async def run(session: AuthorizationSession) -> None:
        endpoint = TRANSPORT.endpoint_for(connector_id) or upstream_skills.default_endpoint()
        session.notify(AuthorizationNotice(
            message=f"粘贴上游技能目录的访问 token（目录：{endpoint}）。",
        ))
        secret = (await session.prompt(AuthorizationPrompt(
            kind="secret", message="上游技能目录 token",
        ))).strip()
        if not secret:
            raise AuthorizationDeclinedError("upstream skill catalog token 为空")
        verification = await upstream_skills.UpstreamSkillsConnector().verify_credential(
            secret, http=TRANSPORT.http, endpoint=endpoint,
        )
        workspace, profile = _scope(session)

        def commit() -> Any:
            return credentials.save(
                connector_id,
                secret,
                workspace=workspace,
                profile=profile,
                display_name="Upstream Skills",
                auth_kind="token",
                scopes=("skills.catalog", "skills.read"),
                account_identity={
                    "catalog_version": str(verification.get("catalog_version") or "")[:64],
                    "endpoint": endpoint[:300],
                },
                metadata={"provider": "upstream-skills"},
            )

        await session.commit(commit)
        session.result = {
            "ok": True,
            "catalog_version": str(verification.get("catalog_version") or ""),
            "count": int(verification.get("count") or 0),
        }

    return AuthorizationFlow(
        key=connector_id,
        label="Upstream Skills",
        methods=(AuthorizationMethod("token", "Catalog token"),),
        run=run,
        verify=lambda session: _configured(connector_id, session, credentials),
    )


def connector_flows(
    credentials: ConnectorCredentialStore | None = None,
) -> list[AuthorizationFlow]:
    """Build the three connector flows over one credential lifecycle."""
    store = credentials or connector_credentials()
    return [
        _linear_flow(store),
        _notion_flow(store),
        _upstream_skills_flow(store),
    ]


def ensure_flows_registered(
    service: AuthorizationService | None = None,
    *,
    credentials: ConnectorCredentialStore | None = None,
) -> AuthorizationService:
    """Register any connector flow the service does not already hold.

    Idempotent: a router may call this per request, and a second registration
    of the same connector id is skipped rather than refused (the seam itself
    still refuses a duplicate flow from a *different* caller).
    """
    registry = service or authorization_service()
    for flow in connector_flows(credentials):
        if registry.describe(flow.key) is None:
            registry.register_flow(flow)
    return registry


async def authorize_connector(
    connector_id: str,
    secret: str,
    *,
    method: str | None = None,
    workspace: str = "",
    profile: str = "default",
    service: AuthorizationService | None = None,
) -> AuthorizationOutcome:
    """Run one headless attempt with a value the endpoint already received."""
    registry = ensure_flows_registered(service)
    return await registry.begin(
        connector_id,
        method=method,
        interaction=HeadlessInteraction(secret=secret),
        context={"workspace": workspace, "profile": profile},
    )


def flow_catalog(service: AuthorizationService | None = None) -> list[dict[str, Any]]:
    """Every registered flow as a surface sees it."""
    registry = ensure_flows_registered(service)
    return [entry.to_dict() for entry in registry.list()]


def failure_to_dict(exc: BaseException) -> dict[str, Any]:
    """Normalize any connector-or-authorization failure for a JSON answer."""
    if isinstance(exc, ConnectorRequestError):
        return exc.to_dict()
    status = getattr(exc, "status_code", None)
    code = getattr(exc, "code", None)
    return {
        "code": str(code or "connector_error"),
        "message": str(exc)[:500],
        "status": int(status) if isinstance(status, int) else 502,
        "retryable": False,
    }


def prompt_message(connector_id: str) -> str:
    """The human-facing label of a connector (used in router messages)."""
    try:
        return _prompt_label(connector_id)
    except Exception:  # noqa: BLE001 - a label is never worth failing a status call
        return connector_id


__all__ = [
    "FlowTransport",
    "TRANSPORT",
    "authorize_connector",
    "connector_flows",
    "ensure_flows_registered",
    "failure_to_dict",
    "flow_catalog",
    "prompt_message",
]
