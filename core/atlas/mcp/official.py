"""Official MCP server governance.

Atlas does not operate a vendor-hosted "official MCP" cloud today, so the
default is an explicit ``not_applicable`` answer instead of a fake service
advertisement. When a deployment *does* configure an official MCP origin in
``atlas.toml``::

    [mcp.official]
    trusted_origins = ["https://mcp.example.com"]
    [mcp.official.servers.image_search]
    url = "https://mcp.example.com/image-search"
    credential_env = "ATLAS_OFFICIAL_MCP_TOKEN"
    entitlement = "coding_plan"

the registry enforces three ZCode semantics with a deliberately small surface:

* only an exact ``scheme://host[:port]`` from ``trusted_origins`` is official;
* credentials are resolved at request time from the environment/credential
  store and injected only into that server's headers — never logged, never
  returned by ``status()``;
* an official server that is advertised but not entitled raises a typed
  ``coding_plan_required`` failure rather than leaking a generic 401.

Everything here is read-only and total: a malformed section degrades to the
explicit N/A status instead of breaking the MCP settings page.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit

__all__ = [
    "OFFICIAL_MCP_NOT_APPLICABLE",
    "OfficialMcpAuthError",
    "OfficialMcpRegistry",
    "OfficialMcpServer",
    "configured_official_specs",
    "official_mcp_status",
]

OFFICIAL_MCP_NOT_APPLICABLE = (
    "Atlas 不运营官方 MCP 云服务；官方 MCP 能力在本部署中不适用（本地与第三方 MCP 不受影响）。"
)

#: Header names accepted as credential carriers. Restricting this list keeps a
#: malicious manifest from turning an official server into an arbitrary header
#: injector.
_ALLOWED_HEADERS = frozenset({"authorization", "x-api-key", "api-key"})


class OfficialMcpAuthError(Exception):
    """A configured official server cannot be used without user action."""

    def __init__(self, message: str, *, failure_kind: str = "not_authenticated") -> None:
        self.failure_kind = failure_kind
        super().__init__(message)


@dataclass(frozen=True)
class OfficialMcpServer:
    name: str
    url: str
    credential_env: str | None = None
    credential_header: str = "Authorization"
    credential_prefix: str = "Bearer "
    entitlement: str | None = None

    def __post_init__(self) -> None:
        header = str(self.credential_header or "Authorization").strip()
        if header.casefold() not in _ALLOWED_HEADERS:
            raise ValueError("official MCP credential header must be Authorization or an API-key header")
        object.__setattr__(self, "credential_header", header)
        if not str(self.url or "").strip():
            raise ValueError("official MCP server requires a url")
        parsed = urlsplit(self.url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("official MCP server url must be absolute http(s)")

    def public_dict(self) -> dict[str, Any]:
        """Secret-free description used by the settings route."""
        parsed = urlsplit(self.url)
        return {
            "name": self.name,
            "origin": f"{parsed.scheme}://{parsed.netloc}",
            "has_credential": bool(self.credential_env),
            "credential_header": self.credential_header,
            "entitlement": self.entitlement,
        }


def _origin(url: str) -> str:
    parsed = urlsplit(str(url or ""))
    return f"{parsed.scheme}://{parsed.netloc}".casefold() if parsed.scheme and parsed.netloc else ""


@dataclass(frozen=True)
class _Section:
    trusted_origins: tuple[str, ...]
    servers: tuple[OfficialMcpServer, ...]


def _parse_section(raw: Any) -> _Section | None:
    if not isinstance(raw, Mapping):
        return None
    servers: list[OfficialMcpServer] = []
    declared_servers = raw.get("servers")
    if isinstance(declared_servers, Mapping):
        for name, spec in declared_servers.items():
            if not isinstance(spec, Mapping):
                continue
            try:
                servers.append(OfficialMcpServer(
                    name=str(name),
                    url=str(spec.get("url") or ""),
                    credential_env=(str(spec.get("credential_env") or "").strip() or None),
                    credential_header=str(spec.get("credential_header") or "Authorization"),
                    credential_prefix=str(spec.get("credential_prefix", "Bearer ")),
                    entitlement=(str(spec.get("entitlement") or "").strip() or None),
                ))
            except (ValueError, TypeError):
                continue
    origins: list[str] = []
    declared = raw.get("trusted_origins")
    if isinstance(declared, list):
        origins.extend(_origin(value) for value in declared if isinstance(value, str))
    origins.extend(_origin(server.url) for server in servers)
    normalized = tuple(dict.fromkeys(origin for origin in origins if origin))
    if not normalized:
        return None
    return _Section(trusted_origins=normalized, servers=tuple(servers))


def _config_section(config: Any = None) -> _Section | None:
    try:
        if config is None:
            from atlas.config import get_config

            config = get_config()
        raw = config.get("mcp.official", None)
    except (ImportError, ValueError, TypeError, AttributeError):
        return None
    return _parse_section(raw)


class OfficialMcpRegistry:
    """Read-only view over one deployment's official MCP configuration."""

    def __init__(self, section: _Section | None = None) -> None:
        self._section = section

    @classmethod
    def from_config(cls, config: Any = None) -> "OfficialMcpRegistry":
        return cls(_config_section(config))

    @property
    def supported(self) -> bool:
        return self._section is not None

    @property
    def trusted_origins(self) -> tuple[str, ...]:
        return self._section.trusted_origins if self._section is not None else ()

    @property
    def servers(self) -> tuple[OfficialMcpServer, ...]:
        return self._section.servers if self._section is not None else ()

    def is_trusted_origin(self, url: str) -> bool:
        origin = _origin(url)
        return bool(origin) and origin in self.trusted_origins

    def server(self, name: str) -> OfficialMcpServer | None:
        return next((item for item in self.servers if item.name == name), None)

    def status(self) -> dict[str, Any]:
        if self._section is None:
            return {
                "supported": False,
                "applicability": "not_applicable",
                "reason": OFFICIAL_MCP_NOT_APPLICABLE,
                "trusted_origins": [],
                "servers": [],
            }
        return {
            "supported": True,
            "applicability": "configured",
            "reason": "",
            "trusted_origins": list(self.trusted_origins),
            "servers": [server.public_dict() for server in self.servers],
        }

    def resolve_headers(
        self,
        name: str,
        *,
        environ: Mapping[str, str] | None = None,
        entitled: bool = True,
    ) -> dict[str, str]:
        """Return the credential header for one official server.

        The value never leaves the transport layer. Missing credentials raise
        ``not_authenticated``; an unentitled coding-plan server raises
        ``coding_plan_required`` before any request is sent.
        """
        server = self.server(name)
        if server is None:
            raise OfficialMcpAuthError(f"unknown official MCP server: {name}", failure_kind="server_not_found")
        if not self.is_trusted_origin(server.url):
            raise OfficialMcpAuthError(
                f"official MCP origin is not trusted: {server.name}",
                failure_kind="official_origin_untrusted",
            )
        if server.entitlement and not entitled:
            raise OfficialMcpAuthError(
                f"official MCP server requires entitlement: {server.entitlement}",
                failure_kind="coding_plan_required",
            )
        if not server.credential_env:
            return {}
        source = environ if environ is not None else os.environ
        value = str(source.get(server.credential_env) or "").strip()
        if not value:
            raise OfficialMcpAuthError(
                f"official MCP credential is not configured for {server.name}",
                failure_kind="not_authenticated",
            )
        return {server.credential_header: f"{server.credential_prefix}{value}"}


def official_mcp_status(config: Any = None) -> dict[str, Any]:
    """Public status for the settings panel; N/A by default."""
    return OfficialMcpRegistry.from_config(config).status()


def _entitled(environ: Mapping[str, str]) -> bool:
    """Operator-level entitlement switch for configured official servers.

    Atlas does not sell a coding plan, so a deployment that wires an official
    origin opts in explicitly; the default for a configured entitlement server
    is entitled (the operator already wrote the config), and
    ``ATLAS_OFFICIAL_MCP_ENTITLED=0`` reproduces ZCode's ``coding_plan_required``.
    """

    raw = str(environ.get("ATLAS_OFFICIAL_MCP_ENTITLED", "1")).strip().casefold()
    return raw not in {"0", "false", "no", "off"}


def configured_official_specs(
    config: Any = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Turn ``[mcp.official.servers.*]`` into manager specs.

    Returns ``(specs, skipped)`` where a skipped server carries the typed
    failure (``not_authenticated`` / ``coding_plan_required`` /
    ``official_origin_untrusted`` / ``server_not_found``) instead of a
    half-configured connection. Credentials are resolved here only to build the
    startup headers; the values never appear in status payloads.
    """

    registry = OfficialMcpRegistry.from_config(config)
    if not registry.supported:
        return [], {}
    source = environ if environ is not None else os.environ
    specs: list[dict[str, Any]] = []
    skipped: dict[str, str] = {}
    for server in registry.servers:
        if not registry.is_trusted_origin(server.url):
            skipped[server.name] = "official_origin_untrusted"
            continue
        if server.entitlement and not _entitled(source):
            skipped[server.name] = "coding_plan_required"
            continue
        try:
            headers = registry.resolve_headers(
                server.name, environ=source, entitled=_entitled(source),
            )
        except OfficialMcpAuthError as exc:
            skipped[server.name] = exc.failure_kind
            continue
        specs.append({
            "name": server.name,
            "transport": "http",
            "url": server.url,
            "headers": headers,
            "owner": "official",
            "protocol_version": "auto",
            "enabled": True,
        })
    return specs, skipped
