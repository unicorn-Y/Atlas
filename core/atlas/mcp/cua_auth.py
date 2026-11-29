"""ZCode-compatible ``zcode-cua`` MCP policy: trust, env injection, registration.

ZCode ships the Computer Use MCP server as an *official plugin* MCP server and
only injects the broker environment into a **trusted** node_repl host:

* the ``zcode-cua`` command/package argument spec is recognised so a stray
  copy of the same server cannot masquerade as the official one;
* ``ZCODE_CUA_BROKER_SOCKET`` / ``ZCODE_CUA_PLUGIN_AUTHORITY`` /
  ``ZCODE_CUA_NODE_REPL_HOST`` are injected as one all-or-nothing group -- a
  half group is a configuration error, never a partial launch;
* anything not owned by the official section, or configured for an untrusted
  host, is **disabled** (fail-closed) with a stable reason string;
* when several ``zcode-cua`` servers are configured, exactly one trusted
  official server survives and the rest are retired.

Atlas has no bundled helper, so this module never downloads or fabricates one:
registration only happens when the operator configures a command in
``[mcp.cua.server]``. ``EXTERNAL_CUA_ASSETS`` names the parts that stay
vendor-supplied (the signed helper and the ``@zcode/zcode-cua`` package).
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "CUA_COMMAND_NAMES",
    "CUA_ENV_KEYS",
    "DEFAULT_HOST",
    "DEFAULT_OFFICIAL_PLUGIN_ID",
    "ENV_BROKER_SOCKET",
    "ENV_NODE_REPL_HOST",
    "ENV_PLUGIN_AUTHORITY",
    "EXTERNAL_CUA_ASSETS",
    "CuaMcpDecision",
    "CuaMcpPolicy",
    "CuaMcpPolicyError",
    "apply_cua_mcp_policy",
    "cua_mcp_status",
    "inject_cua_broker_env",
    "is_cua_mcp_command",
    "is_cua_mcp_spec",
    "load_cua_mcp_policy",
    "register_official_cua_server",
]

ENV_BROKER_SOCKET = "ZCODE_CUA_BROKER_SOCKET"
ENV_PLUGIN_AUTHORITY = "ZCODE_CUA_PLUGIN_AUTHORITY"
ENV_NODE_REPL_HOST = "ZCODE_CUA_NODE_REPL_HOST"
CUA_ENV_KEYS: tuple[str, ...] = (
    ENV_BROKER_SOCKET,
    ENV_PLUGIN_AUTHORITY,
    ENV_NODE_REPL_HOST,
)

DEFAULT_OFFICIAL_PLUGIN_ID = "zcode-plugin.computer-use"
DEFAULT_HOST = "node_repl"
#: Command basenames that identify the ZCode Computer Use MCP server.
CUA_COMMAND_NAMES: frozenset[str] = frozenset({
    "zcode-cua",
    "zcode-cua.exe",
    "zcode-cua.cmd",
    "zcode-cua-mcp",
    "zcode-cua-mcp.exe",
    "@zcode/zcode-cua",
})
#: Package arguments that identify the same server when launched via npx/npm.
CUA_PACKAGE_ARGS: frozenset[str] = frozenset({
    "@zcode/zcode-cua",
    "zcode-cua",
    "@zcode/zcode-cua@latest",
})

#: Vendor-supplied assets Atlas deliberately does not reimplement.
EXTERNAL_CUA_ASSETS: tuple[str, ...] = (
    "signed cua-helper binary (codesign/TeamIdentifier/notarization)",
    "@zcode/zcode-cua MCP server package",
    "platform accessibility/screen-recording TCC onboarding UI",
)

_PROBLEM_ORDER = (
    "mcp.cua policy is not configured",
    "mcp.cua.official_plugin_id is empty",
    "mcp.cua.trusted_hosts is empty",
    "mcp.cua.host is not listed in trusted_hosts",
    "ZCODE_CUA_BROKER_SOCKET is empty",
    "ZCODE_CUA_PLUGIN_AUTHORITY is empty",
    "ZCODE_CUA_NODE_REPL_HOST is empty",
)


class CuaMcpPolicyError(ValueError):
    """An incomplete or contradictory CUA MCP policy (fail-closed)."""


def _section(config: Any) -> Mapping[str, Any] | None:
    if config is None:
        try:
            from atlas.config import get_config

            config = get_config()
        except (ImportError, RuntimeError, ValueError, OSError):
            return None
    getter = getattr(config, "get", None)
    if callable(getter):
        try:
            value = getter("mcp.cua", None)
        except (KeyError, TypeError, ValueError):
            value = None
        if isinstance(value, Mapping):
            return value
    if isinstance(config, Mapping):
        value = config
        for part in ("mcp", "cua"):
            if not isinstance(value, Mapping):
                return None
            value = value.get(part)
        return value if isinstance(value, Mapping) else None
    return None


def _text(value: Any) -> str:
    return str(value or "").strip()


def _string_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple, set, frozenset)):
        return tuple(item for item in (_text(entry) for entry in value) if item)
    return ()


def load_cua_mcp_policy(config: Any = None, *, env: Mapping[str, str] | None = None) -> CuaMcpPolicy:
    """Read ``[mcp.cua]`` into an immutable, fail-closed policy.

    A missing section is not an error: it means "no CUA MCP server", and any
    configured ``zcode-cua`` spec is then disabled with
    ``cua_policy_unconfigured``. A present-but-incomplete section is recorded as
    ``problems`` and disables the server instead of launching a half-configured
    helper.
    """
    environment = env if env is not None else os.environ
    raw = _section(config)
    if raw is None:
        return CuaMcpPolicy(
            configured=False,
            enabled=False,
            official_plugin_id="",
            trusted_hosts=(),
            host=DEFAULT_HOST,
            broker_socket="",
            plugin_authority="",
            node_repl_host="",
            problems=("mcp.cua policy is not configured",),
        )
    enabled = raw.get("enabled", True) is not False
    official_plugin_id = _text(raw.get("official_plugin_id")) or DEFAULT_OFFICIAL_PLUGIN_ID
    trusted_hosts = _string_tuple(raw.get("trusted_hosts"))
    host = _text(raw.get("host")) or DEFAULT_HOST
    broker_socket = (
        _text(raw.get("broker_socket"))
        or _text(environment.get(ENV_BROKER_SOCKET))
    )
    if not broker_socket:
        try:
            from atlas.cua.peer_transport import default_broker_socket_path

            broker_socket = str(default_broker_socket_path())
        except (ImportError, OSError, RuntimeError, ValueError):
            broker_socket = ""
    plugin_authority = (
        _text(raw.get("plugin_authority"))
        or _text(environment.get(ENV_PLUGIN_AUTHORITY))
    )
    if enabled and not plugin_authority:
        # ZCode derives the authority from the agent process; Atlas mints one
        # per process. It never leaves the trusted server's environment.
        plugin_authority = secrets.token_hex(32)
    node_repl_host = (
        _text(raw.get("node_repl_host"))
        or _text(environment.get(ENV_NODE_REPL_HOST))
        or DEFAULT_HOST
    )

    problems: list[str] = []
    if not official_plugin_id:
        problems.append("mcp.cua.official_plugin_id is empty")
    if not trusted_hosts:
        problems.append("mcp.cua.trusted_hosts is empty")
    elif host not in trusted_hosts:
        problems.append("mcp.cua.host is not listed in trusted_hosts")
    if not broker_socket:
        problems.append("ZCODE_CUA_BROKER_SOCKET is empty")
    if not plugin_authority:
        problems.append("ZCODE_CUA_PLUGIN_AUTHORITY is empty")
    if not node_repl_host:
        problems.append("ZCODE_CUA_NODE_REPL_HOST is empty")
    # Stable order for diagnostics/tests.
    problems.sort(key=lambda item: _PROBLEM_ORDER.index(item) if item in _PROBLEM_ORDER else 99)
    return CuaMcpPolicy(
        configured=True,
        enabled=enabled,
        official_plugin_id=official_plugin_id,
        trusted_hosts=trusted_hosts,
        host=host,
        broker_socket=broker_socket,
        plugin_authority=plugin_authority,
        node_repl_host=node_repl_host,
        problems=tuple(problems),
        server=dict(raw.get("server") or {}) if isinstance(raw.get("server"), Mapping) else {},
    )


@dataclass(frozen=True)
class CuaMcpPolicy:
    """One resolved policy; ``problems`` must be empty for any injection."""

    configured: bool
    enabled: bool
    official_plugin_id: str
    trusted_hosts: tuple[str, ...]
    host: str
    broker_socket: str
    plugin_authority: str
    node_repl_host: str
    problems: tuple[str, ...] = ()
    server: dict[str, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return self.enabled and not self.problems

    def to_public(self) -> dict[str, Any]:
        """Diagnostics: booleans and names only, never the socket/authority values."""
        return {
            "configured": self.configured,
            "enabled": self.enabled,
            "official_plugin_id": self.official_plugin_id,
            "trusted_hosts": list(self.trusted_hosts),
            "host": self.host,
            "node_repl_host": self.node_repl_host,
            "broker_socket_configured": bool(self.broker_socket),
            "plugin_authority_configured": bool(self.plugin_authority),
            "problems": list(self.problems),
            "external_assets": list(EXTERNAL_CUA_ASSETS),
        }


def _basename(command: str) -> str:
    normalized = _text(command).replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1].casefold()


def is_cua_mcp_command(command: Any, args: Sequence[Any] = ()) -> bool:
    """True when *command*/*args* name the ZCode Computer Use MCP server.

    Handles a direct binary, a ``node <path>/zcode-cua/...`` launch, and
    ``npx|npm exec --package @zcode/zcode-cua`` style package arguments.
    """
    base = _basename(str(command or ""))
    if base in CUA_COMMAND_NAMES:
        return True
    for raw in args or ():
        token = _text(raw).casefold()
        if not token:
            continue
        if token in CUA_PACKAGE_ARGS:
            return True
        if token.startswith("@zcode/zcode-cua"):
            return True
        if "/zcode-cua/" in token or token.endswith("/zcode-cua"):
            return True
    return False


def is_cua_mcp_spec(spec: Any) -> bool:
    """Duck-typed recognition so a fake spec is usable in tests."""
    if spec is None:
        return False
    if bool(getattr(spec, "is_cua", False)):
        return True
    name = _text(getattr(spec, "name", ""))
    if name.casefold() in {"zcode-cua", "zcode_cua", "zcode-cua-mcp"}:
        return True
    return is_cua_mcp_command(
        getattr(spec, "command", ""), tuple(getattr(spec, "args", ()) or ())
    )


def inject_cua_broker_env(
    policy: CuaMcpPolicy, base: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Return *base* with the three-variable CUA group injected, or raise.

    A half group is refused: either every variable is present (and overrides an
    inherited value) or nothing is written at all.
    """
    values = {
        ENV_BROKER_SOCKET: _text(policy.broker_socket),
        ENV_PLUGIN_AUTHORITY: _text(policy.plugin_authority),
        ENV_NODE_REPL_HOST: _text(policy.node_repl_host),
    }
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise CuaMcpPolicyError(
            "CUA broker environment is incomplete (fail-closed): "
            + ", ".join(missing)
        )
    if not policy.enabled:
        raise CuaMcpPolicyError("CUA MCP policy is disabled")
    if policy.problems:
        raise CuaMcpPolicyError(
            "CUA MCP policy is incomplete: " + "; ".join(policy.problems)
        )
    env = {str(key): str(value) for key, value in (base or {}).items()}
    for key in CUA_ENV_KEYS:
        env.pop(key, None)
    env.update(values)
    return env


@dataclass(frozen=True)
class CuaMcpDecision:
    """One recognised CUA server's disposition."""

    name: str
    trusted: bool
    action: str  # "inject" | "disable" | "none"
    reason: str = ""
    env_keys: tuple[str, ...] = ()

    def to_public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "trusted": self.trusted,
            "action": self.action,
            "reason": self.reason,
            "env_keys": list(self.env_keys),
        }


def _disable(spec: Any) -> None:
    try:
        spec.enabled = False
    except (AttributeError, TypeError):
        pass


def _trusted(spec: Any, policy: CuaMcpPolicy) -> tuple[bool, str]:
    if not policy.configured:
        return False, "cua_policy_unconfigured"
    if not policy.enabled:
        return False, "cua_disabled"
    if str(getattr(spec, "owner", "") or "").casefold() != "official":
        return False, "cua_trusted_host_required"
    if policy.host not in policy.trusted_hosts:
        return False, "cua_untrusted_host"
    if policy.problems:
        return False, "cua_policy_incomplete"
    return True, ""


def apply_cua_mcp_policy(
    specs: Sequence[Any], policy: CuaMcpPolicy
) -> tuple[dict[str, str], tuple[CuaMcpDecision, ...]]:
    """Disable untrusted CUA servers, inject the trusted one, retire duplicates.

    Mutates each spec's ``enabled``/``env`` in place (MCP specs are plain
    dataclasses) and returns ``(skip_reasons, decisions)``. The trusted server
    is chosen deterministically: the first official-owned CUA spec in name
    order. Every other ``zcode-cua`` spec is retired so two copies cannot race
    for the same broker socket.
    """
    candidates = [spec for spec in specs if is_cua_mcp_spec(spec)]
    skip_reasons: dict[str, str] = {}
    decisions: list[CuaMcpDecision] = []
    if not candidates:
        return skip_reasons, ()
    eligible: list[Any] = []
    for spec in sorted(candidates, key=lambda item: _text(getattr(item, "name", ""))):
        trusted, reason = _trusted(spec, policy)
        if trusted:
            eligible.append(spec)
            continue
        _disable(spec)
        name = _text(getattr(spec, "name", "")) or "zcode-cua"
        if reason == "cua_policy_incomplete":
            reason = "cua_policy_incomplete:" + ",".join(policy.problems)
        skip_reasons[name] = reason
        decisions.append(CuaMcpDecision(name=name, trusted=False, action="disable", reason=reason))
    winner = eligible[0] if eligible else None
    for spec in eligible[1:]:
        _disable(spec)
        name = _text(getattr(spec, "name", "")) or "zcode-cua"
        skip_reasons[name] = "cua_retired_duplicate"
        decisions.append(CuaMcpDecision(
            name=name, trusted=False, action="disable", reason="cua_retired_duplicate",
        ))
    if winner is not None:
        name = _text(getattr(winner, "name", "")) or "zcode-cua"
        try:
            winner.env = inject_cua_broker_env(policy, getattr(winner, "env", {}) or {})
        except CuaMcpPolicyError as exc:
            _disable(winner)
            skip_reasons[name] = f"cua_broker_env_incomplete:{exc}"
            decisions.append(CuaMcpDecision(
                name=name, trusted=False, action="disable",
                reason="cua_broker_env_incomplete",
            ))
        else:
            decisions.append(CuaMcpDecision(
                name=name, trusted=True, action="inject", env_keys=CUA_ENV_KEYS,
            ))
    return skip_reasons, tuple(decisions)


def register_official_cua_server(specs: list[Any], policy: CuaMcpPolicy) -> Any:
    """Append the operator-configured ``[mcp.cua.server]`` spec when needed.

    No command configured means no CUA server is registered: Atlas does not
    download ``@zcode/zcode-cua`` (an EXTERNAL asset). Returns the created spec
    or ``None``. An existing ``zcode-cua`` spec is left untouched so the normal
    policy pass can trust or retire it.
    """
    if not policy.complete:
        return None
    if any(is_cua_mcp_spec(spec) for spec in specs):
        return None
    server = policy.server
    command = _text(server.get("command"))
    if not command:
        return None
    try:
        from atlas.mcp.manager import McpServerSpec

        env = inject_cua_broker_env(policy, {
            str(key): str(value) for key, value in (server.get("env") or {}).items()
        })
        spec = McpServerSpec(
            name="zcode-cua",
            transport="stdio",
            command=command,
            args=tuple(_text(arg) for arg in (server.get("args") or ()) if _text(arg)),
            env=env,
            cwd=_text(server.get("cwd")) or None,
            owner="official",
            startup_timeout=float(server.get("startup_timeout") or 30.0),
            always_load=bool(server.get("always_load", True)),
        )
    except (ImportError, ValueError, TypeError, KeyError, AttributeError, CuaMcpPolicyError):
        return None
    specs.append(spec)
    return spec


def cua_mcp_status(
    policy: CuaMcpPolicy | None = None,
    decisions: Sequence[CuaMcpDecision] = (),
    *,
    registered: Sequence[str] = (),
) -> dict[str, Any]:
    """Wire-safe status: policy flags, per-server decisions, registered names."""
    resolved = policy if policy is not None else load_cua_mcp_policy()
    return {
        **resolved.to_public(),
        "decisions": [decision.to_public() for decision in decisions],
        "registered_cua_servers": list(registered),
    }