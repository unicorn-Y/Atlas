"""HPACK-43: the OAuth module moved into a package without breaking imports."""

from __future__ import annotations

import importlib.util
import subprocess
import sys

import pytest


@pytest.mark.unit
def test_legacy_tools_module_is_gone() -> None:
    assert importlib.util.find_spec("atlas.tools.mcp_oauth") is None


@pytest.mark.unit
def test_sdk_bridge_exports_the_old_bridge_names() -> None:
    from atlas.mcp.oauth.sdk_bridge import (
        BrowserOAuthCallback,
        FileTokenStorage,
        oauth_provider,
        oauth_streamable_transport,
        safe_server_name,
    )

    assert callable(oauth_provider)
    assert callable(oauth_streamable_transport)
    assert FileTokenStorage.__name__ == "FileTokenStorage"
    assert BrowserOAuthCallback.__name__ == "BrowserOAuthCallback"
    assert safe_server_name("server-1") == "server-1"
    with pytest.raises(ValueError):
        safe_server_name("../evil")


@pytest.mark.unit
def test_manager_names_are_reexported_from_the_package() -> None:
    from atlas.mcp.oauth import (
        CredentialSource,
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
    from atlas.mcp.oauth.manager import HttpPost

    assert all(
        name is not None
        for name in (
            CredentialSource,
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
            HttpPost,
        )
    )


@pytest.mark.unit
def test_new_flow_names_are_exported() -> None:
    from atlas.mcp.oauth import (
        DashboardFlowError,
        DashboardOAuthFlow,
        DeviceAuthorization,
        DeviceFlowError,
        DeviceFlowExpired,
        DeviceFlowPoller,
        OAuthAuthorizationDenied,
        OAuthStateMismatch,
        PkcePair,
        build_authorization_url,
        exchange_authorization_code,
        generate_pkce,
        parse_callback_url,
        request_device_authorization,
        validate_authorization_url,
    )

    assert all(
        name is not None
        for name in (
            DashboardFlowError,
            DashboardOAuthFlow,
            DeviceAuthorization,
            DeviceFlowError,
            DeviceFlowExpired,
            DeviceFlowPoller,
            OAuthAuthorizationDenied,
            OAuthStateMismatch,
            PkcePair,
            build_authorization_url,
            exchange_authorization_code,
            generate_pkce,
            parse_callback_url,
            request_device_authorization,
            validate_authorization_url,
        )
    )


@pytest.mark.unit
def test_package_import_does_not_load_the_mcp_sdk_bridge() -> None:
    """A fresh interpreter proves the package __init__ keeps the SDK lazy.

    A same-process check would depend on test order, because other tests (and
    the listed regressions) legitimately import the SDK bridge.
    """
    code = (
        "import sys; import atlas.mcp.oauth; "
        "print('atlas.mcp.oauth.sdk_bridge' in sys.modules)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "False"


@pytest.mark.unit
def test_existing_flow_modules_still_import() -> None:
    import atlas.mcp.oauth_flow as oauth_flow
    import atlas.mcp.oauth_service as oauth_service

    assert hasattr(oauth_flow, "authorize_mcp_server")
    assert hasattr(oauth_service, "authorize_server")
    assert oauth_service.default_record_key("server-a") == "mcp-oauth/server-a"
