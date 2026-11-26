"""MCP OAuth package: credential manager plus interactive flow helpers.

``atlas.mcp.oauth`` used to be a single module; HPACK-43 splits it into a
package so the authorization-code (PKCE), device-code (RFC 8628), and
dashboard callback flows live next to the credential manager. Every name the
old module exported is re-exported here, so existing imports keep working.

The MCP SDK bridge (``atlas.mcp.oauth.sdk_bridge``) is deliberately **not**
imported here: importing this package must not pull the MCP SDK into the
process until a caller actually needs the SDK-backed provider.
"""

from __future__ import annotations

from atlas.mcp.oauth.dashboard import DashboardFlowError, DashboardOAuthFlow
from atlas.mcp.oauth.device_flow import (
    DEVICE_CODE_GRANT_TYPE,
    DeviceAuthorization,
    DeviceFlowError,
    DeviceFlowExpired,
    DeviceFlowPoller,
    request_device_authorization,
)
from atlas.mcp.oauth.manager import (
    CredentialSource,
    HttpPost,
    InMemoryCredentialSource,
    LocalCredentialSource,
    OAuthAuthorizationRequiredError,
    OAuthConfigError,
    OAuthCredentialManager,
    OAuthError,
    OAuthErrorKind,
    OAuthGrant,
    OAuthRefreshError,
    OAuthTokens,
    bearer_auth_flow,
    default_credential_ref,
    default_record_key,
    local_credential_source,
)
from atlas.mcp.oauth.manager import (
    _default_http_post as _default_http_post,
)
from atlas.mcp.oauth.manager import (
    _positive_number as _positive_number,
)
from atlas.mcp.oauth.manager import (
    _response_payload as _response_payload,
)
from atlas.mcp.oauth.pkce import (
    OAuthAuthorizationDenied,
    OAuthStateMismatch,
    PkcePair,
    build_authorization_url,
    exchange_authorization_code,
    generate_pkce,
    parse_callback_url,
    validate_authorization_url,
)

__all__ = [
    "CredentialSource",
    "DEVICE_CODE_GRANT_TYPE",
    "DashboardFlowError",
    "DashboardOAuthFlow",
    "DeviceAuthorization",
    "DeviceFlowError",
    "DeviceFlowExpired",
    "DeviceFlowPoller",
    "HttpPost",
    "InMemoryCredentialSource",
    "LocalCredentialSource",
    "OAuthAuthorizationDenied",
    "OAuthAuthorizationRequiredError",
    "OAuthConfigError",
    "OAuthCredentialManager",
    "OAuthError",
    "OAuthErrorKind",
    "OAuthGrant",
    "OAuthRefreshError",
    "OAuthStateMismatch",
    "OAuthTokens",
    "PkcePair",
    "bearer_auth_flow",
    "build_authorization_url",
    "default_credential_ref",
    "default_record_key",
    "exchange_authorization_code",
    "generate_pkce",
    "local_credential_source",
    "parse_callback_url",
    "request_device_authorization",
    "validate_authorization_url",
]
