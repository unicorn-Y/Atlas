"""PACK-42: unified connector credentials, authorization lifecycle, registry.

Every case is a unit test: no network (fake transports only), a temporary
owner-only credential document, a fake clock for TTL arithmetic, and loopback
servers only in the companion smoke script.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import integrations_router, linear_integration_router, notion_integration_router
from atlas.connectors import authorization_flows, linear, notion, upstream_skills
from atlas.connectors.authorization_flows import TRANSPORT
from atlas.connectors.registry import (
    ConnectorRegistrationError,
    ConnectorRegistry,
    ConnectorRequestError,
    UnknownConnectorError,
    set_default_registry,
)
from atlas.connectors.service import (
    ConnectorService,
    binding_record_id,
)
from atlas.credentials.authorization import (
    AuthorizationError,
    AuthorizationFlow,
    AuthorizationMethod,
    AuthorizationNotice,
    AuthorizationPrompt,
    AuthorizationService,
    HeadlessInteraction,
    set_authorization_service,
)
from atlas.credentials.connector_credentials import (
    ConnectorCredentialError,
    ConnectorCredentialStore,
    reset_connector_credentials,
    set_connector_credentials,
)
from atlas.credentials.secrets import SecretBuffer, mask_secret
from atlas.models.credential_store import GrantRecord, LocalCredentialStore

pytestmark = pytest.mark.unit

SECRET = "lin_api_pack42_secret_0123456789"
NOTION_SECRET = "ntn_pack42_notion_secret_987654321"
UPSTREAM_SECRET = "ups_pack42_catalog_secret_246813579"


# --- fakes -----------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


class FakeResponse:
    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status_code = int(status)
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> Any:
        return self._payload

    async def aclose(self) -> None:
        return None


class LinearFake:
    """Answers the connector's GraphQL documents through the shared http seam."""

    def __init__(self, *, reject_key: str | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.reject_key = reject_key

    def __call__(self, method: str, url: str, headers: dict[str, str],
                 body: Any, params: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, "headers": headers, "body": body})
        if self.reject_key is not None and self.reject_key in headers.get("Authorization", ""):
            return FakeResponse(401, {"errors": [{"message": "unauthorized"}]})
        query = str((body or {}).get("query") or "")
        variables = dict((body or {}).get("variables") or {})
        if "AtlasLinearIdentity" in query:
            return FakeResponse(200, {"data": {
                "viewer": {"id": "user-1", "name": "Ada", "email": "ada@example.test"},
                "teams": {"nodes": [{"id": "team-1", "name": "Core"}]},
            }})
        if "AtlasLinearIssues" in query:
            return FakeResponse(200, {"data": {"issues": {"nodes": [
                {"id": "issue-1", "identifier": "COR-1", "title": "Ship it",
                 "state": {"name": "Todo"}, "team": {"id": "team-1", "name": "Core"},
                 "url": "https://linear.app/issue/1"},
            ]}}})
        if "AtlasLinearIssueCreate" in query:
            return FakeResponse(200, {"data": {"issueCreate": {
                "success": True,
                "issue": {"id": "issue-2", "title": variables["input"]["title"]},
            }}})
        if "AtlasLinearCommentCreate" in query:
            return FakeResponse(200, {"data": {"commentCreate": {
                "success": True,
                "comment": {"id": "comment-1", "body": variables["input"]["body"]},
            }}})
        return FakeResponse(200, {"data": {}})


class NotionFake:
    def __call__(self, method: str, url: str, headers: dict[str, str],
                 body: Any, params: Any) -> FakeResponse:
        if url.endswith("/v1/search"):
            return FakeResponse(200, {"results": [{
                "object": "page", "id": "page-1", "url": "https://notion.so/page-1",
                "properties": {"title": {"type": "title", "title": [
                    {"type": "text", "text": {"content": "Roadmap"}},
                ]}},
            }]})
        if url.endswith("/v1/blocks/page-1/children"):
            return FakeResponse(200, {"has_more": False, "results": []})
        if url.endswith("/v1/pages/page-1"):
            return FakeResponse(200, {
                "id": "page-1",
                "properties": {"title": {"type": "title", "title": [
                    {"type": "text", "text": {"content": "Roadmap"}},
                ]}},
            })
        return FakeResponse(404, {"message": "not found"})


class CatalogFake:
    """One loopback-style catalog: /catalog and /skills/<name>."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def __call__(self, method: str, url: str, headers: dict[str, str],
                 body: Any, params: Any) -> FakeResponse:
        self.urls.append(url)
        if not headers.get("Authorization", "").startswith("Bearer "):
            return FakeResponse(401, {"message": "missing token"})
        if url.endswith("/catalog"):
            return FakeResponse(200, {
                "version": "catalog-7",
                "skills": [
                    {"name": "release-notes", "description": "Write release notes",
                     "version": "1.2", "entry": "SKILL.md", "files": ["SKILL.md"]},
                    {"name": "../escape", "description": "malformed"},
                    {"name": "Bad Name", "description": "malformed"},
                ],
            })
        if "/skills/" in url:
            name = url.rsplit("/", 1)[-1]
            return FakeResponse(200, {
                "name": name, "description": f"{name} skill",
                "entry": "SKILL.md", "content": f"# {name}\nbody",
            })
        return FakeResponse(404, {"message": "not found"})


# --- fixtures ---------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_ambient_legacy_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the operator's real legacy slot out of every unit test."""
    from atlas import secrets_store

    monkeypatch.setattr(secrets_store, "resolve_secret", lambda name: None)


@pytest.fixture()
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture()
def store(tmp_path: Path) -> LocalCredentialStore:
    document = LocalCredentialStore(path=tmp_path / "credentials.yaml")
    document.load()
    return document


@pytest.fixture()
def credentials(store: LocalCredentialStore, clock: FakeClock) -> ConnectorCredentialStore:
    lifecycle = ConnectorCredentialStore(
        ConnectorService(store=store, clock=clock),
        clock=clock,
        refresh_skew_seconds=30.0,
    )
    set_connector_credentials(lifecycle)
    yield lifecycle
    reset_connector_credentials()
    set_authorization_service(None)  # type: ignore[arg-type]
    set_default_registry(None)
    TRANSPORT.reset()


@pytest.fixture()
def registry(credentials: ConnectorCredentialStore) -> ConnectorRegistry:
    catalog = ConnectorRegistry(
        [
            linear.LinearConnector(),
            notion.NotionConnector(),
            upstream_skills.UpstreamSkillsConnector(),
        ],
        credentials=credentials,
    )
    set_default_registry(catalog)
    return catalog


def _document_text(store: LocalCredentialStore) -> str:
    path = Path(store.filename)
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _tree_bytes(root: Path) -> bytes:
    return b"".join(
        path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()
    )


def _client(app: FastAPI) -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


# --- ConnectorService: existing contract + new scoping ----------------------


def test_bind_status_revoke_contract_is_preserved(
    store: LocalCredentialStore, clock: FakeClock,
) -> None:
    service = ConnectorService(store=store, clock=clock)
    account = service.bind(
        "github", "work", display_name="Work GitHub", secret="sk-github-secret-123456",
        metadata={"team": "platform"},
    )
    assert account.status == "connected"
    assert account.credential_ref == "ATLAS_CONNECTOR_GITHUB_WORK"
    assert account.credential_masked and "sk-github-secret-123456" not in account.credential_masked
    assert account.credential_masked != account.credential_ref
    assert store.resolve("ATLAS_CONNECTOR_GITHUB_WORK").value == "sk-github-secret-123456"
    record = store.read_record("connectors/github")
    assert isinstance(record, GrantRecord)
    assert "sk-github-secret-123456" not in json.dumps(record.payload)
    assert service.status("github").status == "connected"
    assert service.check("github").connector_id == "github"
    assert service.revoke("github") is True
    assert service.status("github").status == "unbound"
    assert store.resolve("ATLAS_CONNECTOR_GITHUB_WORK") is None
    assert service.revoke("github") is False


def test_workspace_profile_scoped_bindings_are_isolated(
    credentials: ConnectorCredentialStore, store: LocalCredentialStore,
) -> None:
    first = credentials.save("linear", SECRET, workspace="/repo/a", account_id="ada")
    second = credentials.save("linear", "lin_api_other_workspace_0001", workspace="/repo/b")
    assert first.workspace == "/repo/a" and second.workspace == "/repo/b"
    assert first.credential_ref != second.credential_ref
    assert binding_record_id("linear", "/repo/a") != binding_record_id("linear", "/repo/b")
    assert credentials.load("linear", workspace="/repo/a") == SECRET
    assert credentials.load("linear", workspace="/repo/b") == "lin_api_other_workspace_0001"
    assert credentials.load("linear", workspace="/repo/c") is None
    assert credentials.load("linear") is None  # the default scope was never bound
    scoped = credentials.bindings("linear")
    assert {(view.workspace, view.profile) for view in scoped} == {
        ("/repo/a", "default"), ("/repo/b", "default"),
    }
    assert credentials.disconnect("linear", workspace="/repo/a").erased is True
    assert credentials.load("linear", workspace="/repo/a") is None
    assert credentials.load("linear", workspace="/repo/b") == "lin_api_other_workspace_0001"


def test_ttl_expiry_and_refresh_state_machine(
    credentials: ConnectorCredentialStore, clock: FakeClock,
) -> None:
    binding = credentials.save(
        "linear", SECRET, ttl_seconds=100, account_identity={"email": "ada@example.test"},
    )
    assert binding.state == "connected"
    assert binding.expired is False and binding.refresh_due is False
    assert binding.ttl_seconds == pytest.approx(100.0)

    clock.advance(75)
    assert credentials.describe("linear").refresh_due is True
    assert credentials.describe("linear").state == "refresh_due"

    clock.advance(30)
    expired = credentials.describe("linear")
    assert expired.expired is True and expired.state == "expired"
    assert expired.configured is True  # still stored, just stale

    refreshed = credentials.refresh("linear", ttl_seconds=120)
    assert refreshed.state == "connected"
    assert refreshed.account.last_refresh_at == clock.now
    assert refreshed.account.expires_at == clock.now + 120

    rotated = credentials.refresh("linear", token="lin_api_rotated_0002", ttl_seconds=60)
    assert rotated.masked and "lin_api_rotated" not in rotated.masked
    assert credentials.load("linear") == "lin_api_rotated_0002"


def test_metadata_never_carries_the_plaintext(
    credentials: ConnectorCredentialStore, store: LocalCredentialStore,
) -> None:
    with pytest.raises(ConnectorCredentialError, match="must not contain the credential"):
        credentials.save("linear", SECRET, metadata={"note": f"key={SECRET}"})
    with pytest.raises(ConnectorCredentialError, match="must not contain the credential"):
        credentials.save("linear", SECRET, account_identity={"token": SECRET})
    assert credentials.describe("linear") is None

    binding = credentials.save(
        "linear", SECRET,
        metadata={"provider": "linear"}, health={"ok": True, "detail": "verified"},
        account_identity={"email": "ada@example.test"}, scopes=("issues.list",),
    )
    record = store.read_record("connectors/linear")
    payload_text = json.dumps(record.payload)
    assert SECRET not in payload_text
    assert binding.account.account_identity == {"email": "ada@example.test"}
    assert binding.account.health == {"ok": True, "detail": "verified"}
    assert binding.account.scopes == ("issues.list",)
    assert binding.masked and SECRET not in binding.masked


# --- full erase -------------------------------------------------------------


def test_disconnect_erases_disk_and_memory(
    credentials: ConnectorCredentialStore, store: LocalCredentialStore, tmp_path: Path,
) -> None:
    credentials.save("linear", SECRET, account_id="ada")
    assert credentials.load("linear") == SECRET  # populates the buffer cache
    cached = next(iter(credentials._cache.values()))
    assert isinstance(cached, SecretBuffer)
    report = credentials.disconnect("linear")

    assert report.erased is True
    assert report.record_removed is True
    assert report.credential_resolvable is False
    assert report.cache_entries_remaining == 0
    assert cached.zeroized is True
    assert bytes(cached.export()) == b""
    assert credentials.cache_snapshot()["cached_count"] == 0
    assert credentials.load("linear") is None
    assert credentials.describe("linear") is None
    assert store.read_record("connectors/linear") is None
    assert store.resolve("ATLAS_CONNECTOR_LINEAR_ADA") is None
    document = _document_text(store)
    assert SECRET not in document
    assert "credential_ref" not in document
    assert SECRET.encode() not in _tree_bytes(tmp_path)


def test_disconnect_leaves_a_caller_owned_reference_alone(
    credentials: ConnectorCredentialStore, store: LocalCredentialStore,
) -> None:
    store.set_ref("EXTERNAL_LINEAR_TOKEN", "external-secret-abcdef123456")
    # A caller that manages its own reference binds it without handing over a secret.
    project = ConnectorService(store=store)
    project.bind("linear", "ada", credential_ref="EXTERNAL_LINEAR_TOKEN")
    assert credentials.load("linear") == "external-secret-abcdef123456"
    report = credentials.disconnect("linear")
    assert report.record_removed is True
    assert report.cache_entries_remaining == 0
    # The user's own reference survives (it is not a secret this connector owns).
    assert store.resolve("EXTERNAL_LINEAR_TOKEN") is not None
    # But the connector no longer resolves through it, and no buffer is cached.
    assert credentials.describe("linear") is None
    assert credentials.load("linear") is None
    assert credentials.cache_snapshot()["cached_count"] == 0


def test_legacy_slot_is_adopted_once_then_erased_for_good(
    credentials: ConnectorCredentialStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def legacy(name: str) -> str | None:
        calls.append(name)
        return "legacy-linear-key-abcdef123456" if name == "ATLAS_LINEAR_API_KEY" else None

    from atlas import secrets_store

    monkeypatch.setattr(secrets_store, "resolve_secret", legacy)
    assert credentials.describe("linear").configured is True
    assert calls == ["ATLAS_LINEAR_API_KEY"]
    assert credentials.load("linear") == "legacy-linear-key-abcdef123456"
    assert calls == ["ATLAS_LINEAR_API_KEY"]  # a cached/described binding is not re-read

    report = credentials.disconnect("linear")
    assert report.erased is True
    assert credentials.load("linear") is None
    assert credentials.describe("linear") is None
    # Adoption is once per connector per process: a disconnect cannot resurrect it.
    assert calls == ["ATLAS_LINEAR_API_KEY"]


def test_legacy_adoption_is_never_applied_to_a_named_workspace(
    credentials: ConnectorCredentialStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas import secrets_store

    monkeypatch.setattr(
        secrets_store, "resolve_secret", lambda name: "legacy-linear-key-abcdef123456",
    )
    assert credentials.describe("linear", workspace="/repo/a") is None
    assert credentials.load("linear", workspace="/repo/a") is None
    assert credentials.describe("linear").configured is True


# --- authorization seam -----------------------------------------------------


async def _run(coroutine: Any) -> Any:
    return await coroutine


def test_authorization_flow_commits_and_reports_settlement(tmp_path: Path) -> None:
    store = LocalCredentialStore(path=tmp_path / "credentials.yaml")
    store.load()
    lifecycle = ConnectorCredentialStore(ConnectorService(store=store))
    service = AuthorizationService()
    settled: list[tuple[str, str]] = []
    service.subscribe(lambda key, status: settled.append((key, status)))

    async def run(session: Any) -> None:
        session.notify(AuthorizationNotice(message="paste the key"))
        secret = await session.prompt(AuthorizationPrompt(kind="secret", message="key"))
        await session.commit(lambda: lifecycle.save("linear", secret))
        session.result = {"verified": True}

    flow = AuthorizationFlow(
        key="linear", label="Linear",
        methods=(AuthorizationMethod("api-key", "API key"),),
        run=run, verify=lambda session: lifecycle.state("linear") == "connected",
    )
    service.register_flow(flow)
    with pytest.raises(AuthorizationError, match="already registered"):
        service.register_flow(flow)

    outcome = asyncio.run(service.begin(
        "linear", interaction=HeadlessInteraction(secret=SECRET),
    ))
    assert outcome.status == "authorized"
    assert outcome.data == {"verified": True}
    assert lifecycle.load("linear") == SECRET
    assert settled == [("linear", "authorized")]
    assert service.list()[0].in_flight is False


def test_authorization_decline_is_cancelled_and_uncommitted_is_a_failure(tmp_path: Path) -> None:
    service = AuthorizationService()

    async def decline(session: Any) -> None:
        await session.prompt(AuthorizationPrompt(kind="secret", message="key"))

    service.register_flow(AuthorizationFlow(key="linear", label="Linear", run=decline))
    outcome = asyncio.run(service.begin("linear", interaction=HeadlessInteraction()))
    assert outcome.status == "cancelled"

    async def forget_to_commit(_session: Any) -> None:
        return None

    service.unregister_flow("linear")
    service.register_flow(AuthorizationFlow(key="linear", label="Linear", run=forget_to_commit))
    with pytest.raises(AuthorizationError) as excinfo:
        asyncio.run(service.begin("linear", interaction=HeadlessInteraction(secret=SECRET)))
    assert excinfo.value.code == "not_committed"

    with pytest.raises(AuthorizationError) as missing:
        asyncio.run(service.begin("notion", interaction=HeadlessInteraction(secret="x")))
    assert missing.value.code == "no_flow"


def test_connector_flows_register_once_and_write_through_the_store(
    credentials: ConnectorCredentialStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = LinearFake()
    TRANSPORT.http = fake
    TRANSPORT.endpoints["linear"] = "https://linear.test/graphql"
    service = AuthorizationService()
    set_authorization_service(service)

    from atlas.connectors import authorization_flows as flows

    registered = flows.ensure_flows_registered(service)
    flows.ensure_flows_registered(service)  # idempotent
    assert [entry.key for entry in registered.list()] == ["linear", "notion", "upstream-skills"]

    outcome = asyncio.run(authorization_flows.authorize_connector(
        "linear", SECRET, service=service,
    ))
    assert outcome.authorized is True
    assert outcome.data["viewer"]["email"] == "ada@example.test"
    assert credentials.load("linear") == SECRET
    binding = credentials.describe("linear")
    assert binding.account.account_identity["email"] == "ada@example.test"
    assert fake.calls and fake.calls[0]["headers"]["Authorization"] == SECRET


def test_authorization_flow_refuses_a_rejected_key_without_storing_it(
    credentials: ConnectorCredentialStore,
) -> None:
    TRANSPORT.http = LinearFake(reject_key="bad-key")
    TRANSPORT.endpoints["linear"] = "https://linear.test/graphql"
    service = AuthorizationService()
    with pytest.raises(ConnectorRequestError) as rejected:
        asyncio.run(authorization_flows.authorize_connector(
            "linear", "bad-key", service=service,
        ))
    assert rejected.value.code == "credential_rejected"
    assert rejected.value.status_code == 502
    assert credentials.describe("linear") is None
    assert credentials.load("linear") is None


# --- Linear backend chain ---------------------------------------------------


def test_linear_client_chain_and_read_allowlist(
    credentials: ConnectorCredentialStore, registry: ConnectorRegistry,
) -> None:
    fake = LinearFake()
    credentials.save("linear", SECRET)
    TRANSPORT.http = fake
    TRANSPORT.endpoints["linear"] = "https://linear.test/graphql"

    identity = asyncio.run(registry.read(
        "linear", "identity", http=fake, endpoint="https://linear.test/graphql",
    ))
    assert identity["viewer"]["id"] == "user-1"
    assert identity["teams"] == [{"id": "team-1", "name": "Core"}]

    issues = asyncio.run(registry.read(
        "linear", "issues", http=fake, endpoint="https://linear.test/graphql",
        team_id="team-1", first=5,
    ))
    assert issues["count"] == 1 and issues["issues"][0]["identifier"] == "COR-1"

    created = asyncio.run(linear.client_from_store(
        http=fake, endpoint="https://linear.test/graphql",
    ).create_issue("New", "body", "team-1"))
    assert created["id"] == "issue-2"

    commented = asyncio.run(linear.client_from_store(
        http=fake, endpoint="https://linear.test/graphql",
    ).create_comment("issue-1", "looks good"))
    assert commented["id"] == "comment-1"

    with pytest.raises(ConnectorRequestError) as unsupported:
        asyncio.run(registry.read("linear", "delete_everything"))
    assert unsupported.value.code == "unsupported_operation"
    assert unsupported.value.status_code == 422

    with pytest.raises(ConnectorRequestError) as bad_params:
        asyncio.run(registry.read("linear", "issues", nope=1))
    assert bad_params.value.code == "invalid_parameters"

    health = asyncio.run(registry.health(
        "linear", http=fake, endpoint="https://linear.test/graphql",
    ))
    assert health.ok is True and health.data["team_count"] == 1
    assert credentials.describe("linear").account.health["ok"] is True


def test_linear_graphql_failures_are_normalized_and_redacted() -> None:
    def unauthorized(_method, _url, _headers, _body, _params):
        return FakeResponse(401, {"errors": [{"message": "bad token"}]})

    with pytest.raises(ConnectorRequestError) as excinfo:
        asyncio.run(linear.graphql(SECRET, linear.IDENTITY_TEAMS_QUERY, http=unauthorized))
    assert excinfo.value.status_code == 502
    assert excinfo.value.code == "credential_rejected"
    assert SECRET not in str(excinfo.value)

    def graphql_error(_method, _url, headers, _body, _params):
        leaked = f"invalid key {headers['Authorization']}"
        return FakeResponse(200, {"errors": [{"message": leaked}]})

    with pytest.raises(linear.LinearAPIError) as errors:
        asyncio.run(linear.graphql(SECRET, linear.IDENTITY_TEAMS_QUERY, http=graphql_error))
    assert SECRET not in str(errors.value)
    assert "[redacted]" in str(errors.value)

    def invalid_json(_method, _url, _headers, _body, _params):
        response = FakeResponse(200, {})
        response._payload = None
        response.json = lambda: (_ for _ in ()).throw(ValueError("bad json"))  # type: ignore[method-assign]
        return response

    with pytest.raises(linear.LinearAPIError) as invalid:
        asyncio.run(linear.graphql(SECRET, linear.IDENTITY_TEAMS_QUERY, http=invalid_json))
    assert invalid.value.status_code == 502

    with pytest.raises(ValueError, match="格式无效"):
        linear.require_identifier("bad/team", "team ID")


def test_linear_graphql_retries_transient_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[int] = []

    def flaky(_method, _url, _headers, _body, _params):
        attempts.append(1)
        if len(attempts) < 3:
            return FakeResponse(503, {"message": "busy"})
        return FakeResponse(200, {"data": {"viewer": {"id": "u"}, "teams": {"nodes": []}}})

    data = asyncio.run(linear.graphql(SECRET, linear.IDENTITY_TEAMS_QUERY, http=flaky))
    assert len(attempts) == 3
    assert data["viewer"]["id"] == "u"


# --- Notion migration -------------------------------------------------------


def test_notion_tracks_the_unified_store(
    credentials: ConnectorCredentialStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas import secrets_store

    calls: list[str] = []

    def legacy(name: str) -> str | None:
        calls.append(name)
        return None

    monkeypatch.setattr(secrets_store, "resolve_secret", legacy)
    assert notion.credential_status() == {
        "configured": False, "key_hint": "", "secret_name": "ATLAS_NOTION_API_KEY",
    }
    # Exactly one contained adoption probe exists in the whole chain.
    assert calls == ["ATLAS_NOTION_API_KEY"]
    with pytest.raises(notion.NotionAPIError) as unconfigured:
        notion.client_from_store()
    assert unconfigured.value.status_code == 503
    assert unconfigured.value.code == "not_configured"

    notion.save_token(NOTION_SECRET)
    status = notion.credential_status()
    assert status["configured"] is True
    assert NOTION_SECRET not in status["key_hint"]
    assert notion.load_token() == NOTION_SECRET
    assert calls == ["ATLAS_NOTION_API_KEY"]  # a bound connector never re-probes the slot
    assert isinstance(notion.client_from_store(), notion.NotionClient)

    assert notion.delete_token() is True
    assert notion.credential_status()["configured"] is False
    assert notion.load_token() is None
    assert notion.delete_token() is False


def test_notion_client_still_maps_errors_without_echoing_the_token() -> None:
    def unauthorized(_method, _url, _headers, _body, _params):
        return FakeResponse(401, {"message": "unauthorized"})

    client = notion.NotionClient(NOTION_SECRET, http=unauthorized)
    with pytest.raises(notion.NotionAPIError) as excinfo:
        asyncio.run(client.search("x"))
    assert excinfo.value.status_code == 502
    assert NOTION_SECRET not in excinfo.value.detail
    assert excinfo.value.status_code == 502


# --- Upstream Skills --------------------------------------------------------


def test_upstream_skills_endpoint_and_name_validation() -> None:
    assert upstream_skills.validate_endpoint("https://skills.example.test/v1") == "https://skills.example.test/v1"
    for rejected in (
        "http://skills.example.test/v1",
        "https://user:pass@skills.example.test/v1",
        "https://skills.example.test/v1?q=1",
        "https://skills.example.test/v1#frag",
        "ftp://skills.example.test/v1",
        "",
    ):
        with pytest.raises(upstream_skills.UpstreamSkillsError):
            upstream_skills.validate_endpoint(rejected)
    assert upstream_skills.validate_endpoint(
        "http://127.0.0.1:8123/v1", allow_insecure=True,
    ) == "http://127.0.0.1:8123/v1"
    assert upstream_skills.validate_endpoint(
        "http://localhost:8123/v1", allow_insecure=True,
    ) == "http://localhost:8123/v1"

    assert upstream_skills.validate_skill_name("release-notes") == "release-notes"
    for rejected in ("../etc/passwd", "/abs/path", "Bad Name", "", "a" * 129):
        with pytest.raises(upstream_skills.UpstreamSkillsError):
            upstream_skills.validate_skill_name(rejected)


def test_upstream_skills_catalog_read_is_controlled(
    credentials: ConnectorCredentialStore, registry: ConnectorRegistry,
) -> None:
    fake = CatalogFake()
    credentials.save("upstream-skills", UPSTREAM_SECRET)
    TRANSPORT.http = fake
    TRANSPORT.endpoints["upstream-skills"] = "http://127.0.0.1:8123/v1"

    catalog = asyncio.run(registry.read(
        "upstream-skills", "catalog",
        http=fake, endpoint="http://127.0.0.1:8123/v1", page_size=10,
    ))
    assert catalog["count"] == 1
    assert catalog["skills"][0]["name"] == "release-notes"
    assert all(item["name"] != "../escape" for item in catalog["skills"])

    skill = asyncio.run(registry.read(
        "upstream-skills", "skill",
        http=fake, endpoint="http://127.0.0.1:8123/v1", name="release-notes",
    ))
    assert skill["content"].startswith("# release-notes")
    assert fake.urls[-1] == "http://127.0.0.1:8123/v1/skills/release-notes"

    with pytest.raises(ConnectorRequestError) as traversal:
        asyncio.run(registry.read(
            "upstream-skills", "skill",
            http=fake, endpoint="http://127.0.0.1:8123/v1", name="../../etc/passwd",
        ))
    assert traversal.value.code == "invalid_skill_name"
    assert traversal.value.status_code == 422

    health = asyncio.run(registry.health(
        "upstream-skills", http=fake, endpoint="http://127.0.0.1:8123/v1",
    ))
    assert health.ok is True
    assert credentials.describe("upstream-skills").account.health["ok"] is True

    report = credentials.disconnect("upstream-skills")
    assert report.erased is True
    assert credentials.load("upstream-skills") is None


def test_upstream_skills_client_rejects_oversized_and_invalid_payloads() -> None:
    def oversized(_method, _url, _headers, _body, _params):
        response = FakeResponse(200, {"skills": []})
        response.text = "x" * (upstream_skills.MAX_BODY_BYTES + 1)
        return response

    client = upstream_skills.UpstreamSkillsClient(
        UPSTREAM_SECRET, http=oversized, endpoint="http://127.0.0.1:9/v1", allow_insecure=True,
    )
    with pytest.raises(upstream_skills.UpstreamSkillsError) as too_big:
        asyncio.run(client.list_catalog())
    assert too_big.value.code == "response_too_large"

    def not_object(_method, _url, _headers, _body, _params):
        return FakeResponse(200, ["not", "an", "object"])

    client = upstream_skills.UpstreamSkillsClient(
        "token", http=not_object, endpoint="http://127.0.0.1:9/v1", allow_insecure=True,
    )
    with pytest.raises(upstream_skills.UpstreamSkillsError) as invalid:
        asyncio.run(client.list_catalog())
    assert invalid.value.code == "invalid_response"


# --- registry ---------------------------------------------------------------


def test_registry_refuses_duplicates_and_unknown_ids() -> None:
    catalog = ConnectorRegistry([linear.LinearConnector()])
    with pytest.raises(ConnectorRegistrationError, match="already registered"):
        catalog.register(linear.LinearConnector())
    with pytest.raises(UnknownConnectorError):
        catalog.get("nope")
    class Nameless(linear.LinearConnector):
        id = "nameless"
        display_name = ""

    with pytest.raises(ConnectorRegistrationError, match="display name"):
        catalog.register(Nameless())

    class BadId(linear.LinearConnector):
        id = "Not Linear"
        display_name = "Bad"

    with pytest.raises(ConnectorRegistrationError):
        catalog.register(BadId())
    assert catalog.ids() == ["linear"]


def test_registry_status_is_local_and_registry_driven(
    credentials: ConnectorCredentialStore, registry: ConnectorRegistry,
) -> None:
    def exploding(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("status must never touch the network")

    TRANSPORT.http = exploding
    status = registry.status("linear")
    assert status["configured"] is False and status["connected"] is False
    assert status["state"] == "unbound"

    credentials.save("linear", SECRET, account_identity={"email": "ada@example.test"})
    status = registry.status("linear")
    assert status["configured"] is True and status["connected"] is True
    assert status["account"] == {"email": "ada@example.test"}
    assert status["credential_masked"] and SECRET not in status["credential_masked"]
    assert status["capabilities"] == list(linear.LinearConnector.capabilities)
    assert status["auth_kind"] == "api-key"
    assert "credential" not in json.dumps(status).replace("credential_masked", "")


def test_lifecycle_never_logs_the_plaintext(
    credentials: ConnectorCredentialStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import atlas.connectors.authorization_flows as flows_module
    import atlas.connectors.service as service_module
    import atlas.credentials.authorization as authorization_module
    import atlas.credentials.connector_credentials as credentials_module

    calls: list[tuple[str, dict[str, Any]]] = []

    class RecordingLog:
        def info(self, event: str, **fields: Any) -> None:
            calls.append((event, fields))

        def warning(self, event: str, **fields: Any) -> None:
            calls.append((event, fields))

        def debug(self, event: str, **fields: Any) -> None:
            calls.append((event, fields))

    for module in (
        credentials_module, service_module, flows_module, authorization_module,
    ):
        monkeypatch.setattr(module, "log", RecordingLog())

    credentials.save("linear", SECRET, metadata={"provider": "linear"})
    credentials.load("linear")
    credentials.refresh("linear", ttl_seconds=30)
    credentials.disconnect("linear")

    rendered = repr(calls)
    assert SECRET not in rendered
    events = {event for event, _fields in calls}
    assert "connector.credential_saved" in events
    assert "connector.disconnected" in events


def test_secret_buffer_zeroizes_in_place() -> None:
    buffer = SecretBuffer(SECRET)
    assert buffer.reveal() == SECRET
    assert len(buffer) == len(SECRET)
    live = buffer.export()
    buffer.zeroize()
    assert buffer.zeroized is True
    assert bytes(live) == b""
    assert len(buffer) == 0
    assert "zeroized" in repr(buffer)
    with pytest.raises(ValueError):
        buffer.reveal()


def test_mask_secret_hides_the_middle_of_a_long_key() -> None:
    masked = mask_secret("lin_api_abcdefghijklmnopqrstuvwxyz012345")
    assert "abcdefghijkl" not in masked.replace("lin_api_", "", 1) or "•" in masked
    assert masked.endswith("2345")
    assert mask_secret("short") == "•••••"
    assert mask_secret("") == ""


# --- routers (in-process TestClient, no loopback needed) --------------------


def test_linear_router_save_list_and_disconnect(
    credentials: ConnectorCredentialStore, tmp_path: Path,
) -> None:
    fake = LinearFake()
    TRANSPORT.http = fake
    TRANSPORT.endpoints["linear"] = "https://linear.test/graphql"
    app = FastAPI()
    app.include_router(linear_integration_router.router)

    with _client(app) as client:
        assert client.get("/api/integrations/linear/status").json()["configured"] is False
        saved = client.put("/api/integrations/linear/credential", json={"api_key": SECRET})
        assert saved.status_code == 200, saved.text
        assert saved.json()["viewer"]["email"] == "ada@example.test"
        assert saved.json()["teams"] == [{"id": "team-1", "name": "Core"}]

        status = client.get("/api/integrations/linear/status").json()
        assert status["configured"] is True and status["connected"] is True

        health = client.get("/api/integrations/linear/health")
        assert health.status_code == 200 and health.json()["ok"] is True
        assert health.json()["data"]["team_count"] == 1

        issues = client.get("/api/integrations/linear/issues", params={"team_id": "team-1"}).json()
        assert issues["count"] == 1

        created = client.post("/api/integrations/linear/issues", json={
            "title": "New issue", "description": "body", "team_id": "team-1",
        })
        assert created.status_code == 200, created.text
        comment = client.post(
            "/api/integrations/linear/issues/issue-1/comments", json={"body": "hi"},
        )
        assert comment.status_code == 200, comment.text

        fake.reject_key = "bad-key"
        rejected = client.put("/api/integrations/linear/credential", json={"api_key": "bad-key"})
        assert rejected.status_code == 502
        assert "bad-key" not in rejected.text
        # A refused key is never persisted: the previous binding still resolves.
        assert credentials.load("linear") == SECRET
        fake.reject_key = None

        erased = client.delete("/api/integrations/linear/credential")
        assert erased.status_code == 200
        assert erased.json()["erased"] is True and erased.json()["configured"] is False

        assert client.get("/api/integrations/linear/health").status_code == 503

        after = client.get("/api/integrations/linear/status").json()
        assert after == {
            "configured": False, "connected": False, "viewer": None,
            "teams": [], "error": None,
        }
        assert client.get("/api/integrations/linear/issues").status_code == 409

    assert SECRET.encode() not in _tree_bytes(tmp_path)
    assert credentials.cache_snapshot()["cached_count"] == 0


def test_notion_router_unconfigured_then_configured_then_erased(
    credentials: ConnectorCredentialStore, tmp_path: Path,
) -> None:
    TRANSPORT.http = NotionFake()
    TRANSPORT.endpoints["notion"] = "https://notion.test"
    app = FastAPI()
    app.include_router(notion_integration_router.router)

    with _client(app) as client:
        assert client.get("/api/integrations/notion/status").json()["configured"] is False
        assert client.get("/api/integrations/notion/health").status_code == 503
        empty = client.put("/api/integrations/notion/credential", json={"token": ""})
        assert empty.status_code == 422

        saved = client.put("/api/integrations/notion/credential", json={"token": NOTION_SECRET})
        assert saved.status_code == 200, saved.text
        assert saved.json()["configured"] is True
        assert NOTION_SECRET not in saved.text

        health = client.get("/api/integrations/notion/health")
        assert health.status_code == 200 and health.json()["ok"] is True
        found = client.post("/api/integrations/notion/search", json={"query": "road"})
        assert found.status_code == 200 and found.json()["count"] == 1

        erased = client.delete("/api/integrations/notion/credential")
        assert erased.status_code == 200
        assert erased.json()["removed"] is True
        assert erased.json()["configured"] is False

    assert NOTION_SECRET.encode() not in _tree_bytes(tmp_path)
    assert credentials.cache_snapshot()["cached_count"] == 0


def test_upstream_skills_router_catalog_skill_and_erasure(
    credentials: ConnectorCredentialStore, registry: ConnectorRegistry,
) -> None:
    TRANSPORT.http = CatalogFake()
    TRANSPORT.endpoints["upstream-skills"] = "http://127.0.0.1:8123/v1"
    app = FastAPI()
    app.include_router(integrations_router.router)

    with _client(app) as client:
        assert client.get("/api/integrations/upstream-skills/catalog").status_code == 409
        saved = client.put(
            "/api/integrations/upstream-skills/credential",
            json={"token": UPSTREAM_SECRET},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["configured"] is True

        catalog = client.get("/api/integrations/upstream-skills/catalog")
        assert catalog.status_code == 200 and catalog.json()["count"] == 1
        skill = client.get("/api/integrations/upstream-skills/skills/release-notes")
        assert skill.status_code == 200 and skill.json()["name"] == "release-notes"
        assert client.get("/api/integrations/upstream-skills/skills/Bad%20Name").status_code == 422
        escape = client.get("/api/integrations/upstream-skills/skills/..%2Fescape")
        assert escape.status_code in {404, 422}

        health = client.get("/api/integrations/upstream-skills/health")
        assert health.status_code == 200 and health.json()["ok"] is True

        listed = client.get("/api/integrations/credentials").json()
        assert listed["count"] == 1
        assert UPSTREAM_SECRET not in json.dumps(listed)

        erased = client.delete("/api/integrations/upstream-skills/credential")
        assert erased.status_code == 200 and erased.json()["erased"] is True
        assert client.get("/api/integrations/upstream-skills/catalog").status_code == 409


def test_connector_catalog_is_driven_by_the_registry(
    credentials: ConnectorCredentialStore, registry: ConnectorRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from atlas.api import cloud_documents_router

    async def google_status() -> dict[str, Any]:
        return {"configured": True, "connected": True, "account": "user@example.test"}

    monkeypatch.setattr(cloud_documents_router, "google_status", google_status)
    credentials.save("linear", SECRET)
    app = FastAPI()
    app.include_router(integrations_router.router)

    with _client(app) as client:
        payload = client.get("/api/connectors").json()
    rows = {row["id"]: row for row in payload["connectors"]}
    assert rows["google-workspace"]["authorization"] == "oauth-localhost"
    assert rows["linear"]["configured"] is True
    assert rows["linear"]["authorization"] == "secret-handle"
    assert rows["linear"]["state"] == "connected"
    assert rows["notion"]["configured"] is False
    assert rows["upstream-skills"]["capabilities"] == ["skills.catalog", "skills.read"]
    assert payload["count"] == 4


def test_disconnected_binding_reports_unauthorized_after_a_fresh_process(
    credentials: ConnectorCredentialStore, store: LocalCredentialStore, tmp_path: Path,
) -> None:
    credentials.save("linear", SECRET)
    credentials.disconnect("linear")
    # A second lifecycle over the same document (a restart) sees nothing.
    restarted = ConnectorCredentialStore(
        ConnectorService(store=LocalCredentialStore(path=tmp_path / "credentials.yaml")),
    )
    assert restarted.describe("linear") is None
    assert restarted.load("linear", adopt_legacy=False) is None
    assert restarted.cache_snapshot() == {
        "cached": [], "cached_count": 0, "zeroized_total": 0, "cached_secrets": [],
    }
    assert SECRET not in _document_text(store)
