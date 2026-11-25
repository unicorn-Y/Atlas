"""Microsoft Entra ID (keyless) authentication for Microsoft Foundry routes.

``DefaultAzureCredential`` is the documented chain and the default: environment
service principal -> workload identity -> managed identity -> VS Code -> Azure
CLI -> azd -> PowerShell -> broker (all inside ``azure.identity``, imported
lazily). Azure OpenAI / Foundry scopes are constants below; a caller can
override the scope per deployment.

Two behaviours this module enforces rather than inherits from the ambient
process:

* **No borrowed identity.** A partial credential configuration (for example a
  ``client_id`` with no tenant and no secret) is refused by
  :func:`validate_azure_identity_config`. Falling through to the startup
  identity would send another context's principal to the configured endpoint.
  A user-assigned managed identity is an explicit opt-in
  (``allow_managed_identity=True``), not an accidental fallback.
* **Foundry ``/anthropic`` endpoints.** :func:`is_foundry_anthropic` detects the
  Claude-compatible surface and :func:`apply_foundry_api_version` injects the
  required ``api-version`` query parameter exactly once.

``azure.identity`` is optional and imported lazily; an injected credential
object or token provider is enough for tests and for callers that already own a
credential. Importing this module opens no socket.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from atlas.models.cloud_transports.common import require_optional

#: Microsoft-documented inference scope used by the classic Azure OpenAI /
#: Cognitive Services surface.
SCOPE_AI_AZURE_DEFAULT = "https://cognitiveservices.azure.com/.default"
#: Newer Foundry resources document this scope for inference; select it per
#: deployment when the generated resource rejects the classic scope.
SCOPE_AI_FOUNDRY_DEFAULT = "https://ai.azure.com/.default"
#: Documented ``DefaultAzureCredential`` chain order (informational; azure.identity
#: implements the probing itself).
DEFAULT_AZURE_CREDENTIAL_CHAIN = (
    "EnvironmentCredential (service principal)",
    "WorkloadIdentityCredential (federated token file)",
    "ManagedIdentityCredential (host identity)",
    "VisualStudioCodeCredential",
    "AzureCliCredential",
    "AzureDeveloperCliCredential (azd)",
    "AzurePowerShellCredential",
    "BrokerCredential",
)
_INSTALL_HINT = "pip install azure-identity"
_ENV_CREDENTIAL_NAMES = (
    ("AZURE_TENANT_ID", "tenant_id"),
    ("AZURE_CLIENT_ID", "client_id"),
    ("AZURE_CLIENT_SECRET", "client_secret"),
    ("AZURE_FEDERATED_TOKEN_FILE", "federated_token_file"),
)


class EntraIdentityError(RuntimeError):
    """Entra ID authentication failed or is unavailable."""


class AzureIdentityConfigError(ValueError):
    """The Entra identity configuration is incomplete or contradictory."""


@dataclass(frozen=True)
class EntraIdentityConfig:
    """Explicit Entra knobs; everything else uses azure.identity's ``AZURE_*`` env vars."""

    scope: str = SCOPE_AI_AZURE_DEFAULT
    tenant_id: str = ""
    client_id: str = ""
    client_secret: str = field(default="", repr=False, compare=False)
    federated_token_file: str = ""
    allow_managed_identity: bool = False
    exclude_interactive_browser: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "scope", str(self.scope or "").strip() or SCOPE_AI_AZURE_DEFAULT)
        for name in ("tenant_id", "client_id", "client_secret", "federated_token_file"):
            object.__setattr__(self, name, str(getattr(self, name) or "").strip())

    def to_dict(self, *, reveal_secrets: bool = False) -> dict[str, Any]:
        payload = {
            "scope": self.scope,
            "tenant_id": self.tenant_id,
            "client_id": self.client_id,
            "federated_token_file": self.federated_token_file,
            "allow_managed_identity": self.allow_managed_identity,
            "exclude_interactive_browser": self.exclude_interactive_browser,
        }
        if reveal_secrets:
            payload["client_secret"] = self.client_secret
        return payload

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, Any] | None, *, default_scope: str | None = None,
    ) -> EntraIdentityConfig:
        values = data or {}
        return cls(
            scope=str(values.get("scope") or "").strip() or default_scope or SCOPE_AI_AZURE_DEFAULT,
            tenant_id=str(values.get("tenant_id") or "").strip(),
            client_id=str(values.get("client_id") or "").strip(),
            client_secret=str(values.get("client_secret") or "").strip(),
            federated_token_file=str(values.get("federated_token_file") or "").strip(),
            allow_managed_identity=bool(values.get("allow_managed_identity", False)),
            exclude_interactive_browser=bool(values.get("exclude_interactive_browser", True)),
        )


def _env_value(env: Mapping[str, str], name: str) -> str:
    return str(env.get(name) or "").strip()


def resolved_identity(config: EntraIdentityConfig, env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Config fields with ``AZURE_*`` env fallbacks, secrets included (never logged)."""
    values = os.environ if env is None else env
    resolved: dict[str, str] = {}
    for env_name, field_name in _ENV_CREDENTIAL_NAMES:
        resolved[field_name] = getattr(config, field_name) or _env_value(values, env_name)
    resolved["scope"] = config.scope
    return resolved


def validate_azure_identity_config(
    config: EntraIdentityConfig | None = None, *, env: Mapping[str, str] | None = None,
) -> None:
    """Reject incomplete or contradictory Entra credentials.

    The documented chain (CLI login, managed identity, broker) is used when no
    explicit credential is configured at all. Anything *partial* is an error:
    borrowing the startup identity silently is never acceptable when the user
    clearly tried to configure a credential.
    """
    config = config or EntraIdentityConfig()
    credential = resolved_identity(config, env)
    tenant = credential["tenant_id"]
    client = credential["client_id"]
    secret = credential["client_secret"]
    federated = credential["federated_token_file"]
    if not any((tenant, client, secret, federated)):
        return
    if client and not (tenant or config.allow_managed_identity):
        raise AzureIdentityConfigError(
            "Azure Entra ID configuration is incomplete: a client_id was supplied without a tenant_id "
            "and without allow_managed_identity. Refusing to fall back to the process startup identity. "
            "Set AZURE_TENANT_ID + AZURE_CLIENT_ID + AZURE_CLIENT_SECRET (or a federated token file), "
            "or opt in to the user-assigned managed identity explicitly."
        )
    if secret and not (tenant and client):
        raise AzureIdentityConfigError(
            "Azure Entra ID configuration is incomplete: a client secret requires both tenant_id and "
            "client_id. Refusing to borrow the startup identity."
        )
    if federated and not (tenant and client):
        raise AzureIdentityConfigError(
            "Azure Entra ID configuration is incomplete: a federated token file requires both tenant_id "
            "and client_id. Refusing to borrow the startup identity."
        )
    if tenant and not client:
        raise AzureIdentityConfigError(
            "Azure Entra ID configuration is incomplete: a tenant_id was supplied without a client_id. "
            "Refusing to borrow the startup identity."
        )
    if tenant and client and not (secret or federated) and not config.allow_managed_identity:
        raise AzureIdentityConfigError(
            "Azure Entra ID configuration is incomplete: tenant_id and client_id were supplied without a "
            "client secret or federated token file. Refusing to borrow the startup identity. Set "
            "AZURE_CLIENT_SECRET/AZURE_FEDERATED_TOKEN_FILE, or set allow_managed_identity=True to target "
            "the user-assigned managed identity."
        )


def has_azure_identity_installed() -> bool:
    """Cheap importability check (does not walk the chain)."""
    try:
        import azure.identity  # noqa: F401
    except ImportError:
        return False
    return True


def _require_azure_identity() -> Any:
    return require_optional(
        "azure.identity", feature="Azure Foundry Entra ID authentication", install_hint=_INSTALL_HINT,
    )


def build_default_credential(
    config: EntraIdentityConfig | None = None, *, env: Mapping[str, str] | None = None,
) -> Any:
    """Build the Entra credential (explicit SP/workload/MI, else the default chain)."""
    config = config or EntraIdentityConfig()
    validate_azure_identity_config(config, env=env)
    credential = resolved_identity(config, env)
    ai = _require_azure_identity()
    tenant, client = credential["tenant_id"], credential["client_id"]
    secret, federated = credential["client_secret"], credential["federated_token_file"]
    if credential["client_secret"] and tenant and client:
        return ai.ClientSecretCredential(tenant, client, secret)
    if federated and tenant and client:
        return ai.WorkloadIdentityCredential(
            tenant_id=tenant, client_id=client, token_file_path=federated,
        )
    if client and config.allow_managed_identity and not (tenant and (secret or federated)):
        return ai.ManagedIdentityCredential(client_id=client)
    kwargs = {} if config.exclude_interactive_browser else {"exclude_interactive_browser_credential": False}
    return ai.DefaultAzureCredential(**kwargs)


def _token_value(token: Any) -> str:
    value = getattr(token, "token", token)
    if not isinstance(value, str) or not value.strip():
        raise EntraIdentityError("Entra credential returned an empty access token.")
    return value.strip()


def build_token_provider(
    config: EntraIdentityConfig | None = None,
    *,
    scope: str | None = None,
    credential: Any = None,
    env: Mapping[str, str] | None = None,
) -> Callable[[], str]:
    """Zero-argument callable returning a fresh Entra bearer token.

    ``credential`` is the injection seam (any object with
    ``get_token(scope) -> {token}``); when omitted the configured credential is
    built, which is the only step that needs ``azure.identity``.
    """
    config = config or EntraIdentityConfig(scope=(scope or "").strip() or SCOPE_AI_AZURE_DEFAULT)
    effective_scope = str(scope or "").strip() or config.scope
    if credential is None:
        credential = build_default_credential(config, env=env)

    def provider() -> str:
        try:
            return _token_value(credential.get_token(effective_scope))
        except EntraIdentityError:
            raise
        except Exception as exc:  # noqa: BLE001 - wrap SDK chain exhaustion
            raise EntraIdentityError(
                f"Entra ID token acquisition failed: {type(exc).__name__}. "
                "Run `az login`, configure a service principal, or enable a managed identity."
            ) from exc

    return provider


def build_entra_headers(token: str, *, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """``Authorization: Bearer`` headers for a Foundry/Azure OpenAI request."""
    if not isinstance(token, str) or not token.strip():
        raise EntraIdentityError("Entra access token is empty.")
    value = token.strip()
    if "\r" in value or "\n" in value:
        raise EntraIdentityError("Entra access token contains a newline; refusing to build headers.")
    headers = {"Authorization": f"Bearer {value}"}
    headers.update({str(key): str(item) for key, item in (extra or {}).items()})
    return headers


def is_foundry_anthropic(base_url: str | None) -> bool:
    """True for the Foundry Claude-compatible ``/anthropic`` surface."""
    try:
        path = urlsplit(str(base_url or "")).path
    except ValueError:
        return False
    segments = [segment for segment in path.lower().split("/") if segment]
    return "anthropic" in segments


def apply_foundry_api_version(url: str, api_version: str) -> str:
    """Inject ``api-version`` into a Foundry URL exactly once.

    An existing ``api-version`` query parameter is preserved (never duplicated,
    never silently overwritten).
    """
    version = str(api_version or "").strip()
    if not version:
        return str(url)
    parts = urlsplit(str(url))
    query = parse_qsl(parts.query, keep_blank_values=True)
    if any(key.lower() == "api-version" for key, _value in query):
        return str(url)
    query.append(("api-version", version))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def foundry_api_version_headers(api_version: str | None) -> dict[str, str]:
    """Optional header form for proxies that accept ``api-version`` as a header."""
    version = str(api_version or "").strip()
    return {"api-version": version} if version else {}


def build_foundry_request(
    url: str, api_version: str | None, token: str, *, extra_headers: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    """Final URL + headers for one Foundry ``/anthropic`` request."""
    final_url = apply_foundry_api_version(url, api_version) if api_version else str(url)
    headers = build_entra_headers(token, extra=extra_headers)
    if api_version and "api-version=" not in final_url.lower():
        # A proxy shaped URL that the query injection could not change still
        # carries the version; header form is additive and harmless.
        headers.update(foundry_api_version_headers(api_version))
    return final_url, headers
