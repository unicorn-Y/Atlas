"""HPACK-52: network_transport must describe the REAL native transports."""

from __future__ import annotations

import pytest

from atlas.models.network_transport import (
    BEDROCK_CONVERSE_API_MODE,
    GEMINI_NATIVE_API_MODES,
    ModelNetworkSettings,
    ModelNetworkSettingsError,
    assert_transport_supported,
    is_native_cloud_transport,
)

pytestmark = pytest.mark.unit

_PROXY = ModelNetworkSettings(proxy_url="http://127.0.0.1:3128")
_CA = ModelNetworkSettings(ca_bundle_path="C:/certs/ca.pem")
_DISABLED = ModelNetworkSettings()


@pytest.mark.parametrize("settings", [_DISABLED])
@pytest.mark.parametrize(("provider", "api_mode"), [
    ("bedrock", "bedrock_converse"),
    ("google", "gemini_native"),
    ("google", "generate_content"),
    ("google", "openai"),
    ("anthropic", "anthropic_messages"),
])
def test_disabled_settings_accept_every_transport(settings, provider, api_mode):
    assert_transport_supported(settings, provider=provider, api_mode=api_mode)


@pytest.mark.parametrize("settings", [_PROXY, _CA])
def test_bedrock_converse_rejection_describes_the_real_transport(settings):
    with pytest.raises(ModelNetworkSettingsError) as excinfo:
        assert_transport_supported(settings, provider="bedrock", api_mode="bedrock_converse")
    message = str(excinfo.value)
    assert "Atlas 原生传输" in message
    assert "Converse" in message
    assert "SigV4" in message
    assert "HTTPX" in message
    assert "不经过 HTTPX" in message or "不使用 HTTPX" in message
    # No nonexistent boto3 transport may be claimed.
    assert "boto3 transport" not in message
    assert "独立的 boto3" not in message


@pytest.mark.parametrize("settings", [_PROXY, _CA])
@pytest.mark.parametrize("api_mode", ["gemini_native", "generate_content"])
def test_gemini_native_rejection_describes_the_real_transport(settings, api_mode):
    with pytest.raises(ModelNetworkSettingsError) as excinfo:
        assert_transport_supported(settings, provider="google", api_mode=api_mode)
    message = str(excinfo.value)
    assert "Gemini" in message
    assert "generateContent" in message
    assert "Atlas 原生传输" in message
    assert "HTTPX" in message
    assert "boto3" not in message


@pytest.mark.parametrize(("provider", "api_mode"), [
    ("google", "openai"),
    ("google", "chat_completions"),
    ("anthropic", "anthropic_messages"),
    ("openai", "chat_completions"),
    ("deepseek", "openai"),
])
def test_proxy_settings_still_accept_httpx_transports(provider, api_mode):
    assert_transport_supported(_PROXY, provider=provider, api_mode=api_mode)
    assert_transport_supported(_CA, provider=provider, api_mode=api_mode)


@pytest.mark.parametrize(("provider", "api_mode", "expected"), [
    ("bedrock", "bedrock_converse", True),
    ("bedrock", "Bedrock_Converse", True),
    ("google", "gemini_native", True),
    ("google", "generate_content", True),
    ("google", "GENERATE_CONTENT", True),
    ("google", "openai", False),
    ("anthropic", "anthropic_messages", False),
    ("openai", "chat_completions", False),
    ("", "", False),
])
def test_is_native_cloud_transport(provider, api_mode, expected):
    assert is_native_cloud_transport(provider, api_mode) is expected


def test_constants_are_exported_for_router_wiring():
    assert BEDROCK_CONVERSE_API_MODE == "bedrock_converse"
    assert GEMINI_NATIVE_API_MODES == frozenset({"gemini_native", "generate_content", "generatecontent"})
