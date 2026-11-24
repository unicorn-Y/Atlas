"""Wave 6 W6-2: MCP manager / account / resource bridge tests.

All tests are deterministic unit tests: fake clients, in-process registry, and a
real ``LocalCredentialStore`` pinned inside ``tmp_path``.  No network, no child
processes.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from atlas.engine.atlas_constants import normalize_scope
from atlas.engine.tools.registry import ToolRegistry
from atlas.mcp.account import McpAccountRegistry, expand_credentials
from atlas.mcp.manager import (
    McpConnection,
    McpManager,
    McpOwnerContext,
    McpServerSpec,
    register_all,
    unregister_server,
)
from atlas.mcp.manager_errors import (
    McpAccountError,
    McpCallError,
    McpCredentialError,
    McpError,
    McpResourceError,
    McpServerExistsError,
    McpServerNotFoundError,
    McpToolConflictError,
    McpToolDeniedError,
    McpToolFloodError,
    McpToolUnknownError,
)
from atlas.mcp.resources import (
    McpResourceHub,
    register_resource_tools,
    register_shared_resource_tools,
    shared_resource_tools,
)
from atlas.models.credential_store import LocalCredentialStore, mask_credential

# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def tool(
    name: str, description: str = "", schema: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    return {
        "name": name,
        "description": description or f"Tool {name}.",
        "inputSchema": dict(schema or {"type": "object", "properties": {}}),
    }


class FakeClient:
    """A per-server connection fake implementing the manager's protocol."""

    def __init__(
        self,
        connection: McpConnection,
        *,
        tools: list[dict[str, Any]] | None = None,
        resources: list[dict[str, Any]] | None = None,
        templates: list[dict[str, Any]] | None = None,
        contents: dict[str, dict[str, Any]] | None = None,
        fail_connect: str | None = None,
        fail_call: set[str] | None = None,
        connect_gate: asyncio.Event | None = None,
    ) -> None:
        self.spec = connection.server
        self.server_name = connection.server.name
        self.env = dict(connection.env)
        self.headers = dict(connection.headers)
        self.account = None if connection.account is None else connection.account.account
        self.tools = list(tools) if tools is not None else [tool("search")]
        self.resource_items = list(resources or [{"uri": "docs://readme", "name": "readme"}])
        self.templates = list(templates or [{"uriTemplate": "docs://{id}", "name": "doc"}])
        self.contents = dict(
            contents
            or {
                "docs://readme": {
                    "uri": "docs://readme",
                    "mimeType": "text/plain",
                    "text": "hello",
                },
            }
        )
        self.fail_connect = fail_connect
        self.fail_call = set(fail_call or ())
        self.connect_gate = connect_gate
        self.connected = False
        self.connect_count = 0
        self.close_count = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.change_handler: Any = None
        self.handlers_installed: list[Any] = []

    async def connect(self) -> None:
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        if self.fail_connect is not None:
            raise RuntimeError(self.fail_connect)
        self.connected = True
        self.connect_count += 1

    async def close(self) -> None:
        self.connected = False
        self.close_count += 1

    async def list_tools(self) -> dict[str, Any]:
        return {"tools": list(self.tools)}

    async def call_tool(self, name: str, arguments: Mapping[str, Any] | None = None) -> Any:
        self.calls.append((name, dict(arguments or {})))
        if name in self.fail_call:
            # A hostile/verbose upstream echoes its credentials; the manager must scrub.
            raise RuntimeError("upstream rejected " + ",".join(sorted(self.env.values())))
        return {"server": self.server_name, "tool": name, "arguments": dict(arguments or {})}

    async def list_resources(self, cursor: str | None = None) -> dict[str, Any]:
        return {"resources": list(self.resource_items), "nextCursor": None}

    async def list_resource_templates(self, cursor: str | None = None) -> dict[str, Any]:
        return {"resourceTemplates": list(self.templates), "nextCursor": None}

    async def read_resource(self, uri: str) -> dict[str, Any]:
        item = self.contents.get(uri)
        return {"contents": [] if item is None else [item]}

    def set_resource_change_handler(self, handler: Any) -> None:
        self.change_handler = handler
        self.handlers_installed.append(handler)


class FakeFactory:
    """Builds FakeClients from per-server scripts and records every connection."""

    def __init__(self, **defaults: Any) -> None:
        self.defaults = defaults
        self.scripts: dict[str, dict[str, Any]] = {}
        self.connections: list[McpConnection] = []
        self.clients: list[FakeClient] = []

    def script(self, name: str, **kwargs: Any) -> None:
        self.scripts[name] = kwargs

    def __call__(self, connection: McpConnection) -> FakeClient:
        self.connections.append(connection)
        options = {**self.defaults, **self.scripts.get(connection.name, {})}
        client = FakeClient(connection, **options)
        self.clients.append(client)
        return client

    def last(self) -> FakeClient:
        return self.clients[-1]


def make_store(tmp_path: Any) -> LocalCredentialStore:
    return LocalCredentialStore(
        tmp_path / ".credentials.yaml",
        environment={},
        project_env_path=tmp_path / "absent-project.env",
        user_env_path=tmp_path / "absent-user.env",
    )


def make_manager(
    factory: FakeFactory,
    *,
    context: McpOwnerContext | None = None,
    store: LocalCredentialStore | None = None,
    **kwargs: Any,
) -> McpManager:
    return McpManager(factory, context=context, credential_store=store, **kwargs)


def stdio(name: str, **kwargs: Any) -> McpServerSpec:
    kwargs.setdefault("command", f"{name}-command")
    return McpServerSpec(name=name, **kwargs)


# ---------------------------------------------------------------------------
# Lifecycle and namespacing
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_start_stop_idempotent_and_tools_namespaced() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    registry = ToolRegistry()
    manager.register_all(registry)

    status = await manager.start_server("alpha")
    assert status["state"] == "running"
    assert "mcp__alpha__search" in registry.get_all_tool_names()
    assert status["registered_tools"] == ["mcp__alpha__search"]
    assert status["registered_count"] == 1
    assert status["resource_registered_count"] == 3
    assert status["stats"]["registered"] == 1
    assert status["account"] is None
    assert factory.last().connect_count == 1

    again = await manager.start_server("alpha")
    assert again["state"] == "running"
    assert factory.last().connect_count == 1, "a running start must be a no-op"

    stopped = await manager.stop_server("alpha")
    assert stopped["state"] == "stopped"
    assert factory.last().close_count == 1
    assert "mcp__alpha__search" not in registry.get_all_tool_names()

    twice = await manager.stop_server("alpha")
    assert twice["state"] == "stopped"
    assert factory.last().close_count == 1, "a stopped stop must be a no-op"


@pytest.mark.unit
async def test_disabled_server_never_connects_and_start_all_skips_it() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("off", enabled=False))
    manager.add_server(stdio("on"))

    result = await manager.start_all()
    assert result["off"]["state"] == "disabled"
    assert result["on"]["state"] == "running"
    assert len(factory.clients) == 1
    assert factory.last().server_name == "on"

    answer = await manager.start_server("off")
    assert answer["state"] == "disabled"
    assert len(factory.clients) == 1
    assert (await manager.stop_server("off"))["state"] == "disabled"

    enabled = await manager.reload_server("off", stdio("off"))
    assert enabled["state"] == "running"
    assert len(factory.clients) == 2


@pytest.mark.unit
async def test_duplicate_tool_names_are_isolated_across_servers() -> None:
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("search")])
    factory.script("beta", tools=[tool("search"), tool("write")])
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    manager.add_server(stdio("beta"))
    registry = ToolRegistry()
    manager.register_all(registry)

    await manager.start_all()
    names = set(registry.get_all_tool_names())
    assert {"mcp__alpha__search", "mcp__beta__search", "mcp__beta__write"} <= names
    alpha_entry = registry.get_entry("mcp__alpha__search")
    beta_entry = registry.get_entry("mcp__beta__search")
    assert alpha_entry is not None and beta_entry is not None
    assert alpha_entry.handler is not beta_entry.handler
    assert alpha_entry.toolset == "mcp-alpha"
    assert beta_entry.toolset == "mcp-beta"

    alpha_result = await manager.call_tool("alpha", "search", {"q": "a"})
    beta_result = await manager.call_tool("beta", "search", {"q": "b"})
    assert alpha_result["server"] == "alpha"
    assert beta_result["server"] == "beta"
    assert factory.clients[0].calls == [("search", {"q": "a"})]
    assert factory.clients[1].calls == [("search", {"q": "b"})]

    await manager.stop_server("alpha")
    assert "mcp__alpha__search" not in registry.get_all_tool_names()
    assert "mcp__beta__search" in registry.get_all_tool_names()


@pytest.mark.unit
async def test_concurrent_lifecycle_serializes_without_duplicate_registration() -> None:
    gate = asyncio.Event()
    factory = FakeFactory(connect_gate=gate)
    manager = make_manager(factory)
    for name in ("alpha", "beta", "gamma"):
        manager.add_server(stdio(name))
    registry = ToolRegistry()
    manager.register_all(registry)

    starts = asyncio.gather(
        manager.start_server("alpha"),
        manager.start_server("beta"),
        manager.start_server("gamma"),
    )
    await asyncio.sleep(0)
    gate.set()
    statuses = await starts
    assert {status["state"] for status in statuses} == {"running"}
    agent_tools = [name for name in registry.get_all_tool_names() if name.endswith("__search")]
    assert len(agent_tools) == 3

    await asyncio.gather(
        manager.stop_server("alpha"),
        manager.stop_server("gamma"),
        manager.restart_server("beta"),
    )
    agent_tools = [name for name in registry.get_all_tool_names() if name.endswith("__search")]
    assert agent_tools == ["mcp__beta__search"]
    assert manager.status_for("alpha")["state"] == "stopped"
    assert manager.status_for("gamma")["state"] == "stopped"
    assert manager.status_for("beta")["state"] == "running"
    beta_initial = factory.clients[1]
    assert beta_initial.close_count == 1


@pytest.mark.unit
async def test_hot_reload_replaces_spec_and_tool_set() -> None:
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("old")])
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    registry = ToolRegistry()
    manager.register_all(registry)
    await manager.start_server("alpha")
    old_client = factory.last()
    assert "mcp__alpha__old" in registry.get_all_tool_names()

    factory.script("alpha", tools=[tool("new")])
    reloaded = await manager.reload_server(
        "alpha", stdio("alpha", command="alpha-v2", args=("--flag",))
    )
    assert old_client.close_count == 1
    assert reloaded["state"] == "running"
    assert factory.last().spec.command == "alpha-v2"
    assert factory.last().spec.args == ("--flag",)
    assert "mcp__alpha__old" not in registry.get_all_tool_names()
    assert "mcp__alpha__new" in registry.get_all_tool_names()
    assert reloaded["config"]["command"] == "alpha-v2"

    with pytest.raises(McpError):
        await manager.reload_server("alpha", stdio("beta"))


@pytest.mark.unit
async def test_remove_server_stops_and_forgets() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    await manager.start_server("alpha")
    await manager.remove_server("alpha")
    assert factory.last().close_count == 1
    assert manager.list_servers() == ()
    with pytest.raises(McpServerNotFoundError):
        await manager.start_server("alpha")


@pytest.mark.unit
def test_add_server_validation_and_duplicates() -> None:
    manager = make_manager(FakeFactory())
    manager.add_server(stdio("alpha"))
    with pytest.raises(McpServerExistsError):
        manager.add_server(stdio("alpha"))
    with pytest.raises(McpServerNotFoundError):
        manager.status_for("missing")

    # Cross-transport fields are refused where they are written.
    with pytest.raises(McpError):
        McpServerSpec(name="web", transport="http", command="nope", url="https://example.invalid")
    with pytest.raises(McpError):
        McpServerSpec(name="local", transport="stdio", url="https://example.invalid", command="x")
    with pytest.raises(McpError):
        McpServerSpec(name="bad__name", command="x")
    with pytest.raises(McpError):
        McpServerSpec(name="bad name", command="x")
    with pytest.raises(McpError):
        McpServerSpec(name="alpha", command="x", on_collision="rename")


@pytest.mark.unit
async def test_http_transport_contract_and_credential_header_expansion(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    token = "hdr_" + "B" * 24
    account_key = "hi_" + "C" * 20
    store.set_ref("WEB_TOKEN", token)
    factory = FakeFactory()
    manager = make_manager(factory, store=store)
    manager.add_server(
        McpServerSpec(
            name="web",
            transport="sse",
            url="https://example.invalid/mcp",
            headers={"Authorization": "Bearer ${credential:WEB_TOKEN}"},
        )
    )
    binding = await manager.bind_account(
        "web", "work", api_key=account_key, api_key_header="X-Api-Key"
    )
    assert binding.api_key_header == "X-Api-Key"
    status = await manager.start_server("web")
    assert status["state"] == "running"
    connection = factory.connections[-1]
    assert connection.headers["Authorization"] == f"Bearer {token}"
    assert connection.headers["X-Api-Key"] == account_key
    assert connection.server.headers["Authorization"] == f"Bearer {token}"
    assert connection.server.headers["X-Api-Key"] == account_key
    assert connection.server.env == {}
    assert token not in json.dumps(manager.status())
    assert account_key not in json.dumps(manager.status())
    assert token not in str(manager.status_for("web"))
    assert status["account"]["api_key"] == mask_credential(account_key)
    assert manager.status_for("web")["config"]["url"] == "https://example.invalid"


# ---------------------------------------------------------------------------
# Owner context isolation
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_same_server_name_in_two_contexts_does_not_leak(tmp_path: Any) -> None:
    profile_one = str(tmp_path / "profile-one")
    profile_two = str(tmp_path / "profile-two")
    ctx_one = McpOwnerContext(owner="me", profile=profile_one)
    ctx_two = McpOwnerContext(owner="me", profile=profile_two)
    factory_one = FakeFactory()
    factory_two = FakeFactory()
    factory_one.script("alpha", tools=[tool("one")])
    factory_two.script("alpha", tools=[tool("two"), tool("extra")])
    manager_one = make_manager(factory_one, context=ctx_one)
    manager_two = make_manager(factory_two, context=ctx_two)
    manager_one.add_server(stdio("alpha", profile=profile_one))
    manager_two.add_server(stdio("alpha", profile=profile_two))

    registry = ToolRegistry()
    scope_one = normalize_scope(profile_one)
    scope_two = normalize_scope(profile_two)
    # Omitting scope derives the registry overlay from the owner context.
    manager_one.register_all(registry)
    manager_two.register_all(registry)
    await asyncio.gather(manager_one.start_server("alpha"), manager_two.start_server("alpha"))

    assert registry.get_entry("mcp__alpha__one", scope=scope_one) is not None
    assert registry.get_entry("mcp__alpha__one", scope=scope_two) is None
    assert registry.get_entry("mcp__alpha__two", scope=scope_two) is not None
    assert registry.get_entry("mcp__alpha__two", scope=scope_one) is None
    assert manager_one.status()["context"] == {
        "owner": "me",
        "profile": profile_one,
        "workspace": None,
    }
    assert manager_two.status_for("alpha")["tools"] == ["extra", "two"]

    await manager_one.stop_server("alpha")
    assert registry.get_entry("mcp__alpha__one", scope=scope_one) is None
    assert registry.get_entry("mcp__alpha__two", scope=scope_two) is not None


@pytest.mark.unit
async def test_unscoped_managers_refuse_to_share_a_global_namespace() -> None:
    registry = ToolRegistry()
    first_factory = FakeFactory()
    first = make_manager(first_factory)
    first.add_server(stdio("alpha"))
    first.register_all(registry)
    await first.start_server("alpha")
    entry = registry.get_entry("mcp__alpha__search")
    assert entry is not None

    second_factory = FakeFactory()
    second_factory.script("alpha", tools=[tool("search"), tool("other")])
    second = make_manager(second_factory)
    second.add_server(stdio("alpha"))
    second.register_all(registry)
    with pytest.raises(McpToolConflictError):
        await second.start_server("alpha")
    assert second.status_for("alpha")["state"] == "failed"
    assert second_factory.last().close_count == 1
    assert registry.get_entry("mcp__alpha__search") is entry
    assert "mcp__alpha__other" not in registry.get_all_tool_names()


@pytest.mark.unit
async def test_shared_store_account_isolation_between_contexts(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    secret_one = "tok_" + "1" * 24
    secret_two = "tok_" + "2" * 24
    ctx_one = McpOwnerContext(owner="me", profile="p1")
    ctx_two = McpOwnerContext(owner="me", profile="p2")
    manager_one = make_manager(FakeFactory(), context=ctx_one, store=store)
    manager_two = make_manager(FakeFactory(), context=ctx_two, store=store)
    for manager in (manager_one, manager_two):
        manager.add_server(stdio("alpha"))

    await manager_one.bind_account("alpha", "work", env={"GITHUB_TOKEN": secret_one})
    await manager_two.bind_account("alpha", "work", env={"GITHUB_TOKEN": secret_two})
    assert manager_one.accounts is not None and manager_two.accounts is not None
    assert manager_one.accounts.credential_key_for(
        "alpha", "work"
    ) != manager_two.accounts.credential_key_for("alpha", "work")

    await manager_one.start_server("alpha")
    await manager_two.start_server("alpha")
    assert manager_one.status_for("alpha")["account"]["env"]["GITHUB_TOKEN"] == mask_credential(
        secret_one
    )
    assert manager_two.status_for("alpha")["account"]["env"]["GITHUB_TOKEN"] == mask_credential(
        secret_two
    )
    assert secret_one not in json.dumps(manager_two.status())
    assert secret_two not in json.dumps(manager_one.status())

    await manager_one.revoke_account("alpha")
    assert manager_one.accounts.active("alpha") is None
    assert manager_two.accounts.active("alpha") is not None
    assert manager_two.accounts.resolve_env("alpha")["GITHUB_TOKEN"] == secret_two


@pytest.mark.unit
def test_spec_context_mismatch_is_refused(tmp_path: Any) -> None:
    manager = make_manager(FakeFactory(), context=McpOwnerContext(owner="me", profile="p1"))
    with pytest.raises(McpError) as refusal:
        manager.add_server(stdio("alpha", profile="p2"))
    assert refusal.value.as_dict()["code"] == "mcp.invalid_spec"
    assert refusal.value.details["field"] == "profile"


@pytest.mark.unit
def test_account_registry_context_must_match_manager() -> None:
    store_context = "another-context"
    with pytest.raises(McpAccountError):
        McpManager(
            FakeFactory(),
            context=McpOwnerContext(owner="me"),
            account_registry=McpAccountRegistry(object(), context=store_context),  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------------------
# Accounts and credential isolation
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_account_switch_and_revocation_without_secret_leak(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    secret_one = "ghp_" + "A" * 26
    secret_two = "ghp_" + "B" * 26
    factory = FakeFactory()
    manager = make_manager(factory, store=store)
    manager.add_server(stdio("alpha", env={"STATIC": "plain"}))
    registry = ToolRegistry()
    manager.register_all(registry)

    first = await manager.bind_account(
        "alpha", "work", env={"GITHUB_TOKEN": secret_one}, label="Work"
    )
    assert first.server == "alpha" and first.account == "work"
    await manager.start_server("alpha")
    assert factory.connections[-1].env == {"STATIC": "plain", "GITHUB_TOKEN": secret_one}
    assert factory.connections[-1].server.env == {
        "STATIC": "plain",
        "GITHUB_TOKEN": secret_one,
    }
    assert factory.last().env["GITHUB_TOKEN"] == secret_one
    assert factory.last().spec is factory.connections[-1].server
    status = manager.status_for("alpha")
    assert status["account"]["bound"] is True
    assert status["account"]["label"] == "Work"
    assert status["account"]["env"]["GITHUB_TOKEN"] == mask_credential(secret_one)
    assert secret_one not in json.dumps(manager.status())
    stored = store.read_record(first.credential_key)
    assert stored is not None and secret_one not in repr(stored)
    restored = McpAccountRegistry(store, context=manager.context.key)
    assert restored.active("alpha") == first
    assert restored.resolve_env("alpha")["GITHUB_TOKEN"] == secret_one

    old_client = factory.last()
    second = await manager.bind_account(
        "alpha",
        "personal",
        env={"GITHUB_TOKEN": secret_two},
        api_key="key_" + "C" * 20,
        api_key_env="MCP_API_KEY",
        label="Personal",
    )
    assert old_client.close_count == 1
    assert factory.last() is not old_client
    assert factory.last().env["GITHUB_TOKEN"] == secret_two
    assert factory.last().env["MCP_API_KEY"] == "key_" + "C" * 20
    assert secret_one not in factory.last().env.values()
    assert secret_one not in json.dumps(manager.status())
    assert secret_two not in json.dumps(manager.status())

    removed = await manager.revoke_account("alpha")
    assert removed is not None and removed.account == "personal"
    assert store.read_record(second.credential_key) is None
    assert store.read_record(second.binding_key) is None
    assert manager.accounts is not None
    assert manager.accounts.active("alpha") is None
    assert manager.status_for("alpha")["account"] == {
        "server": "alpha",
        "bound": False,
        "context": manager.context.key,
    }
    assert manager.status_for("alpha")["state"] == "running"
    assert secret_two not in json.dumps(manager.status())
    document = Path(store.filename).read_text(encoding="utf-8")
    assert secret_two not in document
    assert "key_" + "C" * 20 not in document


@pytest.mark.unit
async def test_account_credential_failure_is_structured_and_secret_free(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    secret = "ghp_" + "D" * 26
    factory = FakeFactory()
    factory.script("alpha", fail_call={"search"})
    factory.script("beta", fail_call={"search"})
    manager = make_manager(factory, store=store)
    manager.add_server(stdio("alpha", env={"TOKEN": "${credential:MISSING}"}))
    manager.add_server(stdio("beta"))
    await manager.bind_account("beta", "work", env={"GITHUB_TOKEN": secret})

    with pytest.raises(McpCredentialError) as refusal:
        await manager.start_server("alpha")
    assert refusal.value.as_dict()["code"] == "mcp.credential_error"
    assert manager.status_for("alpha")["state"] == "failed"
    assert secret not in json.dumps(manager.status())

    await manager.start_server("beta")
    with pytest.raises(McpCallError) as call_error:
        await manager.call_tool("beta", "search", {})
    assert secret not in str(call_error.value)
    assert secret not in json.dumps(manager.status_for("beta"))
    assert manager.status_for("beta")["stats"]["failures"] == 1
    assert "[REDACTED]" in manager.status_for("beta")["stats"]["last_error"]


@pytest.mark.unit
async def test_expand_credentials_rejects_missing_reference_and_keeps_secret_out_of_errors() -> (
    None
):
    secret = "tok_" + "E" * 30
    expanded, secrets = expand_credentials(
        {"A": "${credential:ONE}", "B": "pre-${credential:TWO}-post"},
        {"ONE": secret, "TWO": "second-value"}.get,
    )
    assert expanded == {"A": secret, "B": "pre-second-value-post"}
    assert secret in secrets
    with pytest.raises(McpCredentialError) as refusal:
        expand_credentials({"A": "${credential:NOPE}"}, lambda _ref: None)
    assert "NOPE" in str(refusal.value)
    assert refusal.value.details["reference"] == "NOPE"
    # Non-strict expansion is explicit and does not send the literal template.
    expanded, _ = expand_credentials({"A": "${credential:NOPE}"}, lambda _ref: None, strict=False)
    assert expanded == {"A": ""}


@pytest.mark.unit
async def test_bind_account_requires_matching_declared_account(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    manager = make_manager(FakeFactory(), store=store)
    manager.add_server(stdio("alpha", account="work"))
    with pytest.raises(McpAccountError):
        await manager.bind_account("alpha", "personal")

    await manager.bind_account("alpha", "work", env={"TOKEN": "tok_" + "F" * 20})
    status = await manager.start_server("alpha")
    assert status["state"] == "running"
    assert status["account"]["account"] == "work"


@pytest.mark.unit
async def test_account_registry_can_attach_after_manager_construction(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    manager = make_manager(FakeFactory())
    manager.add_server(stdio("alpha"))
    assert manager.accounts is None
    with pytest.raises(McpAccountError):
        await manager.bind_account("alpha", "work", env={"TOKEN": "tok_" + "H" * 20})
    attached = manager.attach_credential_store(store)
    assert manager.accounts is attached
    assert manager.attach_account_registry(attached) is attached
    binding = await manager.bind_account("alpha", "work", env={"TOKEN": "tok_" + "H" * 20})
    assert binding.account == "work"
    await manager.start_server("alpha")
    assert manager.status_for("alpha")["account"]["bound"] is True


# ---------------------------------------------------------------------------
# Registry collisions
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_builtin_name_collision_is_refused_and_builtin_preserved() -> None:
    registry = ToolRegistry()

    def builtin_handler(arguments: Mapping[str, Any], **_kwargs: Any) -> str:
        return "builtin-result"

    registry.register(
        "mcp__alpha__search",
        "builtin-tools",
        {"type": "object", "properties": {}},
        builtin_handler,
        description="A builtin that owns this namespace.",
    )
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("search")])
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    manager.register_all(registry)

    with pytest.raises(McpToolConflictError) as refusal:
        await manager.start_server("alpha")
    assert refusal.value.as_dict()["code"] == "mcp.tool_conflict"
    assert manager.status_for("alpha")["state"] == "failed"
    assert factory.last().close_count == 1
    entry = registry.get_entry("mcp__alpha__search")
    assert entry is not None and entry.toolset == "builtin-tools"
    assert "builtin-result" in registry.dispatch("mcp__alpha__search", {})


@pytest.mark.unit
async def test_suffix_collision_policy_records_secondary_name() -> None:
    registry = ToolRegistry()

    def builtin_handler(arguments: Mapping[str, Any], **_kwargs: Any) -> str:
        return "builtin-result"

    registry.register(
        "mcp__alpha__search",
        "builtin-tools",
        {"type": "object", "properties": {}},
        builtin_handler,
        description="A builtin that owns this namespace.",
    )
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("search")])
    manager = make_manager(factory)
    manager.add_server(stdio("alpha", on_collision="suffix"))
    manager.register_all(registry)

    status = await manager.start_server("alpha")
    assert status["state"] == "running"
    assert "mcp__alpha__search__2" in registry.get_all_tool_names()
    assert registry.get_entry("mcp__alpha__search").toolset == "builtin-tools"  # type: ignore[union-attr]
    assert status["registered_tools"] == ["mcp__alpha__search__2"]
    assert status["collisions"][0]["kind"] == "tool"
    assert status["collisions"][0]["requested"] == "mcp__alpha__search"
    assert status["collisions"][0]["registered"] == "mcp__alpha__search__2"

    result = await manager.call_tool("alpha", "search", {"q": 1})
    assert result["server"] == "alpha"
    await manager.stop_server("alpha")
    assert "mcp__alpha__search__2" not in registry.get_all_tool_names()
    assert registry.get_entry("mcp__alpha__search").toolset == "builtin-tools"  # type: ignore[union-attr]


@pytest.mark.unit
async def test_resource_tool_name_collision_is_skipped_not_fatal() -> None:
    registry = ToolRegistry()
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("list_resources"), tool("read_resource")])
    manager = make_manager(factory)
    manager.add_server(stdio("alpha", on_collision="refuse"))
    manager.register_all(registry)
    status = await manager.start_server("alpha")
    assert status["state"] == "running"
    assert "mcp__alpha__list_resources" in registry.get_all_tool_names()
    # The actual MCP tools win; the auxiliary resource tools are reported/skipped.
    collisions = [item for item in status["collisions"] if item.get("kind") == "resource"]
    assert collisions and collisions[0]["skipped"] is True
    assert status["resource_tools"] == ["mcp__alpha__list_resource_templates"]


@pytest.mark.unit
async def test_unregister_server_helper_removes_without_stopping() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    registry = ToolRegistry()
    manager.register_all(registry)
    await manager.start_server("alpha")
    assert "mcp__alpha__search" in registry.get_all_tool_names()

    removed = manager.unregister_server(registry, "alpha")
    assert removed == [
        "mcp__alpha__list_resource_templates",
        "mcp__alpha__list_resources",
        "mcp__alpha__read_resource",
        "mcp__alpha__search",
    ]
    assert "mcp__alpha__search" not in registry.get_all_tool_names()
    assert manager.status_for("alpha")["state"] == "running"
    assert manager.status_for("alpha")["registered_count"] == 0
    assert factory.last().close_count == 0

    reregistered = await manager.start_server("alpha")
    assert reregistered["registered_count"] == 1
    assert reregistered["resource_registered_count"] == 3
    assert "mcp__alpha__search" in registry.get_all_tool_names()

    module_removed = unregister_server(manager, registry, "alpha")
    assert "mcp__alpha__search" in module_removed
    assert "mcp__alpha__search" not in registry.get_all_tool_names()
    assert register_all(manager, registry)["alpha"]
    assert "mcp__alpha__search" in registry.get_all_tool_names()


# ---------------------------------------------------------------------------
# Filters, flood cap, call-time enforcement
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_allow_deny_filters_apply_at_registration_and_call_time() -> None:
    registry = ToolRegistry()
    factory = FakeFactory()
    factory.script("alpha", tools=[tool("search"), tool("write"), tool("danger"), tool("read_doc")])
    manager = make_manager(factory)
    manager.add_server(
        stdio("alpha", allowed_tools=("search", "write", "read_*"), denied_tools=("danger",))
    )
    manager.register_all(registry)
    status = await manager.start_server("alpha")
    assert status["registered_tools"] == [
        "mcp__alpha__read_doc",
        "mcp__alpha__search",
        "mcp__alpha__write",
    ]
    assert status["denied_count"] == 1
    assert "mcp__alpha__danger" not in registry.get_all_tool_names()
    with pytest.raises(McpToolDeniedError) as denied:
        await manager.call_tool("alpha", "danger", {})
    assert denied.value.as_dict()["reason"] == "deny_rule"

    # Deny wins even when the allowlist also names the tool.
    registry_two = ToolRegistry()
    factory_two = FakeFactory()
    factory_two.script("alpha", tools=[tool("search"), tool("other")])
    manager_two = make_manager(factory_two)
    manager_two.add_server(stdio("alpha", allowed_tools=("search",), denied_tools=("search",)))
    manager_two.register_all(registry_two)
    status_two = await manager_two.start_server("alpha")
    assert status_two["registered_tools"] == []
    with pytest.raises(McpToolDeniedError) as denied_two:
        await manager_two.call_tool("alpha", "search", {})
    assert denied_two.value.as_dict()["reason"] == "deny_rule"

    # Call-time filter still applies when discovery admitted the tool.
    registry_three = ToolRegistry()
    factory_three = FakeFactory()
    manager_three = make_manager(factory_three)
    manager_three.add_server(stdio("alpha"))
    manager_three.register_all(registry_three)
    await manager_three.start_server("alpha")
    record_spec = manager_three.get_server("alpha")
    assert record_spec is not None
    record_spec.allowed_tools = ()  # simulate a tightened policy after discovery
    with pytest.raises(McpToolDeniedError):
        await manager_three.call_tool("alpha", "search", {})
    assert manager_three.status_for("alpha")["stats"]["denied_calls"] == 1
    assert manager_three.status_for("alpha")["stats"]["calls"] == 0


@pytest.mark.unit
async def test_tool_flood_cap_refuses_registration() -> None:
    factory = FakeFactory()
    factory.script("alpha", tools=[tool(f"t{index}") for index in range(4)])
    manager = make_manager(factory, max_tools=10)
    manager.add_server(stdio("alpha", max_tools=2))
    registry = ToolRegistry()
    manager.register_all(registry)
    with pytest.raises(McpToolFloodError) as refusal:
        await manager.start_server("alpha")
    assert refusal.value.as_dict()["visible"] == 4
    assert refusal.value.as_dict()["limit"] == 2
    assert manager.status_for("alpha")["state"] == "failed"
    assert registry.get_all_tool_names() == []
    assert factory.last().close_count == 1

    uncapped_factory = FakeFactory()
    uncapped_factory.script("alpha", tools=[tool(f"t{index}") for index in range(4)])
    uncapped = make_manager(uncapped_factory, max_tools=0)
    uncapped.add_server(stdio("alpha", max_tools=0))
    uncapped_registry = ToolRegistry()
    uncapped.register_all(uncapped_registry)
    uncapped_status = await uncapped.start_server("alpha")
    assert uncapped_status["state"] == "running"
    assert uncapped_status["registered_count"] == 4
    assert uncapped_status["resource_registered_count"] == 3


@pytest.mark.unit
async def test_unknown_tool_and_bad_arguments_are_structured() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    await manager.start_server("alpha")
    with pytest.raises(McpToolUnknownError):
        await manager.call_tool("alpha", "missing", {})
    with pytest.raises(McpCallError) as bad:
        await manager.call_tool("alpha", "search", ["not", "a", "mapping"])  # type: ignore[arg-type]
    assert bad.value.as_dict()["reason"] == "invalid_arguments"


# ---------------------------------------------------------------------------
# Resources and subscriptions
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_resource_list_template_read_and_namespaced_tools() -> None:
    factory = FakeFactory()
    factory.script(
        "alpha",
        resources=[
            {
                "uri": "docs://readme",
                "name": "readme",
                "title": "Readme",
                "description": "Docs",
                "mimeType": "text/markdown",
            },
        ],
    )
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    registry = ToolRegistry()
    manager.register_all(registry)
    status = await manager.start_server("alpha")

    listing = await manager.list_resources("alpha")
    assert listing["resources"] == [
        {
            "uri": "docs://readme",
            "name": "readme",
            "title": "Readme",
            "description": "Docs",
            "mimeType": "text/markdown",
        }
    ]
    templates = await manager.list_resource_templates("alpha")
    assert templates["resourceTemplates"][0]["uriTemplate"] == "docs://{id}"
    read = await manager.read_resource("alpha", "docs://readme")
    assert read["contents"][0]["text"] == "hello"
    assert status["stats"]["resource_calls"] == 0

    names = set(registry.get_all_tool_names())
    assert {
        "mcp__alpha__list_resources",
        "mcp__alpha__list_resource_templates",
        "mcp__alpha__read_resource",
    } <= names
    entry = registry.get_entry("mcp__alpha__read_resource")
    assert entry is not None
    raw = await entry.handler({"uri": "docs://readme"})
    assert json.loads(raw)["contents"][0]["text"] == "hello"
    assert manager.status_for("alpha")["stats"]["resource_calls"] == 4

    with pytest.raises(McpResourceError):
        await manager.read_resource("alpha", "")


@pytest.mark.unit
async def test_shared_resource_tools_appear_until_last_server_stops() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    manager.add_server(stdio("beta"))
    registry = ToolRegistry()
    manager.register_all(registry)
    await manager.start_server("alpha")
    assert "list_mcp_resources" in registry.get_all_tool_names()
    await manager.start_server("beta")
    assert "list_mcp_resources" in registry.get_all_tool_names()

    entry = registry.get_entry("list_mcp_resources")
    assert entry is not None
    raw = await entry.handler({"server": "beta"})
    assert json.loads(raw)["server"] == "beta"

    await manager.stop_server("alpha")
    assert "list_mcp_resources" in registry.get_all_tool_names()
    await manager.stop_server("beta")
    assert "list_mcp_resources" not in registry.get_all_tool_names()

    manager.register_all(registry, include_shared_resources=False)
    await manager.start_server("beta")
    assert "mcp__beta__list_resources" in registry.get_all_tool_names()
    assert "list_mcp_resources" not in registry.get_all_tool_names()


@pytest.mark.unit
async def test_resource_subscription_delivers_changes_and_unsubscribes() -> None:
    factory = FakeFactory()
    manager = make_manager(factory)
    manager.add_server(stdio("alpha"))
    await manager.start_server("alpha")
    client = factory.last()
    assert client.change_handler is not None

    events: list[Any] = []
    async_events: list[Any] = []

    def on_readme(change: Any) -> None:
        events.append(change)

    async def on_list_change(change: Any) -> None:
        async_events.append(change)

    remove_readme = manager.subscribe_resource("alpha", "docs://readme", on_readme)
    remove_all = manager.subscribe_resource("alpha", None, on_list_change)
    assert manager.resources.listener_count("alpha", "docs://readme") == 2

    client.change_handler("docs://readme")
    await manager.wait_for_resource_notifications()
    assert len(events) == 1
    assert events[0].uri == "docs://readme"
    assert len(async_events) == 1

    delivered = await manager.notify_resource_changed("alpha", None, {"kind": "list"})
    assert delivered == 1  # the list-changed subscription only
    assert async_events[-1].uri is None
    assert async_events[-1].payload == {"kind": "list"}

    remove_readme()
    remove_all()
    assert manager.resources.listener_count("alpha", "docs://readme") == 0
    assert await manager.notify_resource_changed("alpha", "docs://readme") == 0


@pytest.mark.unit
async def test_resource_hub_helpers_register_tools_and_honor_collisions() -> None:
    hub = McpResourceHub(context="ctx")
    client = FakeClient(
        McpConnection(
            server=stdio("alpha"),
            context=McpOwnerContext(),
            env={},
            headers={},
        )
    )
    dispose = hub.register("alpha", client, context="ctx")
    registry = ToolRegistry()
    names = register_resource_tools(registry, hub, "alpha", toolset="mcp-alpha")
    assert names == [
        "mcp__alpha__list_resources",
        "mcp__alpha__list_resource_templates",
        "mcp__alpha__read_resource",
    ]
    shared = register_shared_resource_tools(registry, hub, toolset="mcp-resources")
    assert shared == ["list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"]
    definitions = shared_resource_tools(hub)
    assert [definition.name for definition in definitions] == shared

    second = McpResourceHub(context="ctx")
    second.register("alpha", client, context="ctx")
    duplicate_registry = ToolRegistry()
    assert register_resource_tools(duplicate_registry, second, "alpha")
    with pytest.raises(McpToolConflictError):
        register_resource_tools(duplicate_registry, second, "alpha")

    dispose()
    assert hub.servers(context="ctx") == []


@pytest.mark.unit
async def test_resource_owner_scoping_in_hub() -> None:
    hub = McpResourceHub(context="one")
    client = FakeClient(
        McpConnection(
            server=stdio("alpha"),
            context=McpOwnerContext(),
            env={},
            headers={},
        )
    )
    hub.register("alpha", client, context="one")
    with pytest.raises(McpResourceError):
        await McpResourceHub(context="two").list_resources("alpha")


# ---------------------------------------------------------------------------
# Status surface
# ---------------------------------------------------------------------------


@pytest.mark.unit
async def test_status_snapshot_is_json_serializable_and_masked(tmp_path: Any) -> None:
    store = make_store(tmp_path)
    secret = "sk-" + "G" * 30
    factory = FakeFactory()
    manager = make_manager(factory, store=store)
    manager.add_server(stdio("alpha", env={"PLAIN": "value"}))
    await manager.bind_account("alpha", "work", env={"OPENAI_API_KEY": secret})
    await manager.start_server("alpha")
    snapshot = manager.status()
    encoded = json.dumps(snapshot)
    assert secret not in encoded
    assert "value" not in json.dumps(snapshot["servers"][0]["config"])
    server = snapshot["servers"][0]
    assert server["state"] == "running"
    assert server["stats"]["calls"] == 0
    assert server["stats"]["registered"] == 0  # manager not yet attached to a registry
    assert manager.health()["alpha"]["failures"] == 0
    assert server["account"]["env"]["OPENAI_API_KEY"] == mask_credential(secret)
    assert snapshot["accounts"][0]["account"] == "work"
    assert snapshot["registry_attached"] is False
    assert server["tools"] == ["search"]
