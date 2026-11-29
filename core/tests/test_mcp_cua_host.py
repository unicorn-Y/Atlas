"""zcode-cua MCP host: recognition, trusted-host injection and registration."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.tools_router import router as tools_router
from atlas.mcp.cua_auth import (
    CUA_ENV_KEYS,
    CuaMcpPolicy,
    CuaMcpPolicyError,
    ENV_BROKER_SOCKET,
    ENV_NODE_REPL_HOST,
    ENV_PLUGIN_AUTHORITY,
    EXTERNAL_CUA_ASSETS,
    apply_cua_mcp_policy,
    cua_mcp_status,
    inject_cua_broker_env,
    is_cua_mcp_command,
    is_cua_mcp_spec,
    load_cua_mcp_policy,
    register_official_cua_server,
)
from atlas.mcp.startup import LoadedMcpServers, McpServerSpec, load_server_specs

pytestmark = pytest.mark.unit


@dataclass
class FakeSpec:
    """Minimal spec exposed to the policy (duck-typed like McpServerSpec)."""

    name: str
    command: str = ""
    args: tuple[str, ...] = ()
    owner: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True


def _complete_config(**overrides) -> dict:
    section = {
        "enabled": True,
        "official_plugin_id": "zcode-plugin.computer-use",
        "trusted_hosts": ["node_repl"],
        "broker_socket": "/tmp/atlas-cua.sock",
        "plugin_authority": "authority-xyz",
        "node_repl_host": "node_repl",
    }
    section.update(overrides)
    return {"mcp": {"cua": section}}


def _policy(**overrides) -> CuaMcpPolicy:
    values = {
        "configured": True,
        "enabled": True,
        "official_plugin_id": "zcode-plugin.computer-use",
        "trusted_hosts": ("node_repl",),
        "host": "node_repl",
        "broker_socket": "/tmp/atlas-cua.sock",
        "plugin_authority": "authority-xyz",
        "node_repl_host": "node_repl",
        "problems": (),
    }
    values.update(overrides)
    return CuaMcpPolicy(**values)


# ---------------------------------------------------------------------------
# recognition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("zcode-cua", ()),
        ("C:/tools/zcode-cua.exe", ()),
        ("node", ("/opt/zcode/packages/zcode-cua/index.js",)),
        ("npx", ("-y", "@zcode/zcode-cua")),
        ("npm", ("exec", "--package=@zcode/zcode-cua", "--", "zcode-cua")),
    ],
)
def test_zcode_cua_command_specs_are_recognised(command: str, args: tuple[str, ...]) -> None:
    assert is_cua_mcp_command(command, args) is True


def test_other_servers_are_not_mistaken_for_cua() -> None:
    assert is_cua_mcp_command("node", ("server.js",)) is False
    assert is_cua_mcp_command("python", ("cua_server.py",)) is False
    assert is_cua_mcp_spec(FakeSpec(name="filesystem", command="npx", args=("mcp-fs",))) is False
    assert is_cua_mcp_spec(FakeSpec(name="zcode-cua")) is True


# ---------------------------------------------------------------------------
# policy resolution
# ---------------------------------------------------------------------------


def test_missing_section_is_fail_closed_but_not_an_exception() -> None:
    policy = load_cua_mcp_policy({})
    assert policy.configured is False
    assert policy.enabled is False
    assert policy.complete is False
    assert "mcp.cua policy is not configured" in policy.problems


def test_complete_policy_resolves_defaults_and_mints_authority() -> None:
    policy = load_cua_mcp_policy(_complete_config(plugin_authority=""))
    assert policy.complete is True
    # A blank configured authority is minted per process, never left empty.
    assert len(policy.plugin_authority) == 64
    assert policy.broker_socket == "/tmp/atlas-cua.sock"

    env_policy = load_cua_mcp_policy({}, env={})  # no section
    assert env_policy.complete is False


def test_host_must_be_inside_trusted_hosts() -> None:
    policy = load_cua_mcp_policy(_complete_config(trusted_hosts=["other_host"]))
    assert "mcp.cua.host is not listed in trusted_hosts" in policy.problems
    empty = load_cua_mcp_policy(_complete_config(trusted_hosts=[]))
    assert "mcp.cua.trusted_hosts is empty" in empty.problems


def test_public_status_never_echoes_socket_or_authority_values() -> None:
    policy = load_cua_mcp_policy(_complete_config())
    public = cua_mcp_status(policy)
    assert public["broker_socket_configured"] is True
    assert public["plugin_authority_configured"] is True
    assert "/tmp/atlas-cua.sock" not in str(public)
    assert "authority-xyz" not in str(public)
    assert list(public["external_assets"]) == list(EXTERNAL_CUA_ASSETS)


# ---------------------------------------------------------------------------
# env injection (all-or-nothing group)
# ---------------------------------------------------------------------------


def test_broker_env_injection_overrides_inherited_half_group() -> None:
    env = inject_cua_broker_env(
        _policy(),
        {ENV_BROKER_SOCKET: "stale", "PATH": "/bin"},
    )
    assert env[ENV_BROKER_SOCKET] == "/tmp/atlas-cua.sock"
    assert env[ENV_PLUGIN_AUTHORITY] == "authority-xyz"
    assert env[ENV_NODE_REPL_HOST] == "node_repl"
    assert env["PATH"] == "/bin"
    assert set(CUA_ENV_KEYS) <= set(env)


def test_half_group_is_refused() -> None:
    with pytest.raises(CuaMcpPolicyError):
        inject_cua_broker_env(_policy(node_repl_host=""), {"KEEP": "1"})
    with pytest.raises(CuaMcpPolicyError):
        inject_cua_broker_env(_policy(problems=("mcp.cua.trusted_hosts is empty",)))
    with pytest.raises(CuaMcpPolicyError):
        inject_cua_broker_env(_policy(enabled=False))


# ---------------------------------------------------------------------------
# decisions: trust / retire / disable
# ---------------------------------------------------------------------------


def test_untrusted_spec_is_disabled_and_stripped() -> None:
    spec = FakeSpec(
        name="zcode-cua", command="npx", args=("zcode-cua",),
        env={ENV_BROKER_SOCKET: "stale"},
    )
    skipped, decisions = apply_cua_mcp_policy([spec], _policy())
    assert spec.enabled is False
    assert skipped["zcode-cua"] == "cua_trusted_host_required"
    assert decisions[0].action == "disable"


def test_official_trusted_spec_gets_the_full_env_group() -> None:
    spec = FakeSpec(name="zcode-cua", command="npx", args=("@zcode/zcode-cua",), owner="official")
    skipped, decisions = apply_cua_mcp_policy([spec], _policy())
    assert skipped == {}
    assert spec.enabled is True
    assert decisions[0].trusted is True
    assert decisions[0].env_keys == CUA_ENV_KEYS
    assert spec.env[ENV_PLUGIN_AUTHORITY] == "authority-xyz"


def test_duplicate_official_specs_retire_all_but_the_first_by_name() -> None:
    first = FakeSpec(name="a-cua", command="zcode-cua", owner="official")
    second = FakeSpec(name="b-cua", command="zcode-cua", owner="official")
    skipped, decisions = apply_cua_mcp_policy([second, first], _policy())
    assert first.enabled is True
    assert second.enabled is False
    assert skipped["b-cua"] == "cua_retired_duplicate"
    assert {decision.name: decision.action for decision in decisions} == {
        "a-cua": "inject", "b-cua": "disable",
    }


def test_policy_failures_disable_an_official_spec() -> None:
    disabled = FakeSpec(name="cua-1", command="zcode-cua", owner="official")
    skipped, _ = apply_cua_mcp_policy([disabled], _policy(enabled=False))
    assert disabled.enabled is False
    assert skipped["cua-1"] == "cua_disabled"

    untrusted_host = FakeSpec(name="cua-2", command="zcode-cua", owner="official")
    skipped, _ = apply_cua_mcp_policy([untrusted_host], _policy(trusted_hosts=("x",)))
    assert untrusted_host.enabled is False
    assert skipped["cua-2"] == "cua_untrusted_host"

    incomplete = FakeSpec(name="cua-3", command="zcode-cua", owner="official")
    skipped, _ = apply_cua_mcp_policy(
        [incomplete], _policy(problems=("mcp.cua.trusted_hosts is empty",)),
    )
    assert incomplete.enabled is False
    assert skipped["cua-3"].startswith("cua_policy_incomplete:")


def test_unconfigured_policy_disables_any_cua_spec() -> None:
    policy = load_cua_mcp_policy({})
    spec = FakeSpec(name="zcode-cua", command="npx", args=("zcode-cua",), owner="official")
    skipped, _ = apply_cua_mcp_policy([spec], policy)
    assert spec.enabled is False
    assert skipped["zcode-cua"] == "cua_policy_unconfigured"


# ---------------------------------------------------------------------------
# registration through the operator's [mcp.cua.server]
# ---------------------------------------------------------------------------


def test_registration_requires_a_configured_command() -> None:
    specs: list = []
    assert register_official_cua_server(specs, load_cua_mcp_policy(_complete_config())) is None
    assert specs == []


def test_operator_configured_server_is_registered_with_the_env_group() -> None:
    config = _complete_config(server={
        "command": "npx", "args": ["-y", "@zcode/zcode-cua"], "always_load": True,
    })
    loaded = load_server_specs(config)
    cua = [spec for spec in loaded.specs if is_cua_mcp_spec(spec)]
    assert len(cua) == 1
    assert cua[0].name == "zcode-cua"
    assert cua[0].owner == "official"
    assert cua[0].enabled is True
    assert cua[0].env[ENV_BROKER_SOCKET] == "/tmp/atlas-cua.sock"
    assert set(CUA_ENV_KEYS) <= set(cua[0].env)
    assert loaded.skipped.get("zcode-cua") is None
    assert loaded.cua["enabled"] is True
    assert loaded.cua["registered_cua_servers"] == ["zcode-cua"]


def test_manual_untrusted_cua_server_is_disabled_by_the_startup_pass() -> None:
    config = _complete_config()
    config["tools"] = {"servers": {
        "zcode-cua": {"command": "npx", "args": ["-y", "zcode-cua"]},
    }}
    loaded = load_server_specs(config)
    server = next(spec for spec in loaded.specs if spec.name == "zcode-cua")
    assert server.enabled is False
    assert loaded.skipped["zcode-cua"] == "cua_trusted_host_required"
    assert ENV_BROKER_SOCKET not in server.env


def test_missing_policy_section_disables_a_configured_cua_server() -> None:
    config = {"tools": {"servers": {
        "zcode-cua": {"command": "npx", "args": ["zcode-cua"], "owner": "official"},
    }}}
    loaded = load_server_specs(config)
    server = next(spec for spec in loaded.specs if spec.name == "zcode-cua")
    assert server.enabled is False
    assert loaded.skipped["zcode-cua"] == "cua_policy_unconfigured"
    assert loaded.cua["configured"] is False


# ---------------------------------------------------------------------------
# management endpoint
# ---------------------------------------------------------------------------


def _client(services: AppServices) -> TestClient:
    app = FastAPI()
    app.state.services = services
    app.include_router(tools_router)
    return TestClient(app)


def test_cua_mcp_endpoint_reports_decisions_and_registration(monkeypatch) -> None:
    from atlas.mcp import startup as startup_module

    loaded = LoadedMcpServers(
        specs=[McpServerSpec(
            name="zcode-cua", command="npx", args=("@zcode/zcode-cua",),
            env={ENV_BROKER_SOCKET: "x", ENV_PLUGIN_AUTHORITY: "y", ENV_NODE_REPL_HOST: "node_repl"},
            owner="official",
        )],
        skipped={},
        cua={"configured": True, "enabled": True, "problems": []},
    )
    monkeypatch.setattr(startup_module, "load_server_specs", lambda config=None, **kwargs: loaded)
    services = AppServices()
    services.mcp_manager = SimpleNamespace(list_servers=lambda: ("zcode-cua",))

    body = _client(services).get("/api/mcp/cua").json()
    assert body["enabled"] is True
    assert body["cua_specs"] == [{
        "name": "zcode-cua", "enabled": True, "owner": "official",
        "env_keys": list(CUA_ENV_KEYS),
    }]
    assert body["connected_cua_servers"] == ["zcode-cua"]
    assert body["skipped"] == {}