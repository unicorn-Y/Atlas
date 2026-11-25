"""HPACK-52: Vertex ADC / Azure Entra keyless auth with real loopback HTTP."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from atlas.models.cloud_transports import azure_entra as az
from atlas.models.cloud_transports import vertex_auth as va
from atlas.models.cloud_transports.common import OptionalDependencyError

pytestmark = pytest.mark.unit


class _Loopback:
    """Records GET/POST on 127.0.0.1:0 and answers with a canned JSON body."""

    def __init__(self, *, payload: dict | None = None, status: int = 200) -> None:
        self.requests: list[dict] = []
        self.payload = payload if payload is not None else {"ok": True}
        self.status = status
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _record(self):
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                with outer._lock:
                    outer.requests.append({
                        "method": self.command,
                        "raw_path": self.path,
                        "headers": {key.lower(): value for key, value in self.headers.items()},
                        "body": raw,
                    })
                body = json.dumps(outer.payload).encode("utf-8")
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _record  # noqa: N815 - handler contract

            def do_POST(self):  # noqa: N802 - handler contract
                self._record()

            def log_message(self, *args):
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server.server_address[1])}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def loopback():
    server = _Loopback()
    try:
        yield server
    finally:
        server.close()


# ---------------------------------------------------------------------------
# Vertex: credential-shape refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [
    "C:\\keys\\vertex-sa.json",
    "/etc/vertex/credentials.json",
    "~/.config/gcp/sa.pem",
    "artifact.p12",
])
def test_looks_like_credential_path_true(value):
    assert va.looks_like_credential_path(value) is True


@pytest.mark.parametrize("value", [
    "AQ.Ab8RN6LioS1x0T2f9example",
    "ya29.a0AfH6SMBexample",
    "sk-ant-api03-example",
    "",
    "plain-api-key",
    "data:text/plain;base64,AAAA",
])
def test_looks_like_credential_path_false(value):
    assert va.looks_like_credential_path(value) is False


def test_validate_refuses_credential_path_as_api_key_without_echoing_it():
    secret_path = "C:\\Users\\someone\\secrets\\vertex-sa.json"
    with pytest.raises(va.VertexAuthError) as excinfo:
        va.validate_vertex_config(api_key=secret_path)
    message = str(excinfo.value)
    assert "credential-file path" in message
    assert "credentials_path" in message
    assert "vertex-sa.json" not in message


def test_validate_rejects_missing_credentials_file_and_blank_project(tmp_path):
    with pytest.raises(va.VertexAuthError) as excinfo:
        va.validate_vertex_config(credentials_path=str(tmp_path / "missing.json"))
    assert "not readable" in str(excinfo.value)

    valid = tmp_path / "sa.json"
    valid.write_text(json.dumps({"project_id": "proj-file", "client_email": "sa@example.com"}), encoding="utf-8")
    va.validate_vertex_config(credentials_path=str(valid), project_id="proj", region="global")

    with pytest.raises(va.VertexAuthError):
        va.validate_vertex_config(project_id="   ")


def test_vertex_auth_resolves_env_and_surfaces(monkeypatch, tmp_path):
    sa = tmp_path / "vertex-sa.json"
    sa.write_text(json.dumps({"project_id": "proj-file"}), encoding="utf-8")
    env = {"VERTEX_CREDENTIALS_PATH": str(sa), "VERTEX_REGION": "us-central1"}

    auth = va.VertexAuth.from_env(env, token_provider=lambda: "ya29.token")
    assert auth.project_id is None
    assert auth.resolved_project_id() == "proj-file"
    assert auth.resolved_credentials_path() == str(sa)
    assert auth.region == "us-central1"
    assert auth.auth_type == "vertex"
    assert va.VERTEX_AUTH_TYPE == "vertex"
    assert auth.base_url() == (
        "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj-file/locations/"
        "us-central1/publishers/google"
    )
    assert auth.base_url(va.VERTEX_SURFACE_OPENAI) == (
        "https://us-central1-aiplatform.googleapis.com/v1beta1/projects/proj-file/locations/"
        "us-central1/endpoints/openapi"
    )
    assert auth.headers() == {"Authorization": "Bearer ya29.token"}


def test_vertex_surface_for_api_mode():
    assert va.surface_for_api_mode("gemini_native") == va.VERTEX_SURFACE_NATIVE
    assert va.surface_for_api_mode("generate_content") == va.VERTEX_SURFACE_NATIVE
    assert va.surface_for_api_mode("openai") == va.VERTEX_SURFACE_OPENAI
    assert va.surface_for_api_mode("") == va.VERTEX_SURFACE_OPENAI


def test_vertex_headers_include_quota_project_and_reject_empty_token():
    auth = va.VertexAuth(project_id="proj", region="global", quota_project="billing-proj")
    headers = auth.headers("ya29.injected")
    assert headers == {
        "Authorization": "Bearer ya29.injected",
        "x-goog-user-project": "billing-proj",
    }
    with pytest.raises(va.VertexAuthError):
        auth.headers("   ")
    with pytest.raises(va.VertexAuthError):
        va.VertexAuth(project_id="proj", token_provider=lambda: "").get_token()


def test_vertex_base_url_requires_project(monkeypatch):
    def _no_adc():
        raise va.VertexAuthUnavailableError("ADC disabled for this test")

    monkeypatch.setattr(va, "_google_default", _no_adc)
    auth = va.VertexAuth(token_provider=lambda: "token")
    with pytest.raises(va.VertexAuthError) as excinfo:
        auth.base_url()
    assert "project id is required" in str(excinfo.value)


def test_service_account_mint_is_lazy_and_never_network_here(monkeypatch, tmp_path):
    # A syntactically valid JSON file with no usable key material: the failure
    # must be a sanitized VertexAuthError, not a leaked traceback/secret.
    sa = tmp_path / "sa.json"
    sa.write_text(json.dumps({"project_id": "p", "client_email": "x@example.com", "private_key": "not-a-key"}), encoding="utf-8")
    try:
        import google.oauth2.service_account  # noqa: F401
    except ImportError:
        with pytest.raises(OptionalDependencyError) as excinfo:
            va.mint_service_account_token(str(sa))
        assert "pip install google-auth" in str(excinfo.value)
    else:
        with pytest.raises((va.VertexAuthError, va.VertexAuthUnavailableError, ValueError)):
            va.mint_service_account_token(str(sa))


# ---------------------------------------------------------------------------
# Vertex loopback: real Bearer + real project/location path
# ---------------------------------------------------------------------------


def test_loopback_vertex_native_request_carries_bearer_and_project_path(loopback):
    auth = va.VertexAuth(
        project_id="proj-1", region="us-central1", token_provider=lambda: "ya29.loopback-token",
    )
    resolved = auth.base_url()
    path = urlsplit(resolved).path
    url = f"{loopback.base_url}{path}/models/gemini-3-flash:generateContent"
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        response = client.post(url, json={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
                               headers=auth.headers())
    assert response.status_code == 200
    assert len(loopback.requests) == 1
    observed = loopback.requests[0]
    assert observed["method"] == "POST"
    assert observed["raw_path"] == (
        "/v1beta1/projects/proj-1/locations/us-central1/publishers/google/models/"
        "gemini-3-flash:generateContent"
    )
    assert observed["headers"]["authorization"] == "Bearer ya29.loopback-token"
    assert json.loads(observed["body"])["contents"][0]["parts"][0]["text"] == "hi"


def test_loopback_vertex_openai_compat_surface_path(loopback):
    auth = va.VertexAuth(project_id="proj-2", region="global", token_provider=lambda: "ya29.openai")
    surface_url = auth.base_url(va.VERTEX_SURFACE_OPENAI)
    path = surface_url.split("aiplatform.googleapis.com", 1)[-1]
    url = f"{loopback.base_url}{path}/chat/completions"
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        response = client.post(url, json={"model": "google/gemini-3-flash", "messages": []},
                               headers=auth.headers())
    assert response.status_code == 200
    observed = loopback.requests[0]
    assert observed["raw_path"] == (
        "/v1beta1/projects/proj-2/locations/global/endpoints/openapi/chat/completions"
    )
    assert observed["headers"]["authorization"] == "Bearer ya29.openai"


# ---------------------------------------------------------------------------
# Azure Entra: configuration refusals and token providers
# ---------------------------------------------------------------------------


def test_azure_scope_constants():
    assert az.SCOPE_AI_AZURE_DEFAULT == "https://cognitiveservices.azure.com/.default"
    assert az.SCOPE_AI_FOUNDRY_DEFAULT == "https://ai.azure.com/.default"
    assert "ManagedIdentityCredential" in az.DEFAULT_AZURE_CREDENTIAL_CHAIN[2]


@pytest.mark.parametrize("config", [
    az.EntraIdentityConfig(client_id="client-only"),
    az.EntraIdentityConfig(tenant_id="tenant-only"),
    az.EntraIdentityConfig(client_id="c", client_secret="s"),
    az.EntraIdentityConfig(tenant_id="t", client_id="c"),
    az.EntraIdentityConfig(client_id="c", federated_token_file="/var/run/token"),
])
def test_validate_rejects_incomplete_credentials(config):
    with pytest.raises(az.AzureIdentityConfigError) as excinfo:
        az.validate_azure_identity_config(config)
    assert "startup identity" in str(excinfo.value) or "borrow" in str(excinfo.value)


def test_validate_accepts_complete_sp_workload_and_explicit_managed_identity():
    az.validate_azure_identity_config(
        az.EntraIdentityConfig(tenant_id="t", client_id="c", client_secret="s")
    )
    az.validate_azure_identity_config(
        az.EntraIdentityConfig(tenant_id="t", client_id="c", federated_token_file="/var/run/token")
    )
    az.validate_azure_identity_config(az.EntraIdentityConfig(client_id="mi-client", allow_managed_identity=True))
    az.validate_azure_identity_config(az.EntraIdentityConfig())  # documented default chain


def test_validate_reads_azure_env_fallbacks():
    with pytest.raises(az.AzureIdentityConfigError):
        az.validate_azure_identity_config(
            az.EntraIdentityConfig(), env={"AZURE_CLIENT_ID": "client-only"}
        )
    az.validate_azure_identity_config(
        az.EntraIdentityConfig(),
        env={"AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c", "AZURE_CLIENT_SECRET": "s"},
    )


def test_entra_config_repr_and_dict_never_leak_the_secret():
    config = az.EntraIdentityConfig(tenant_id="t", client_id="c", client_secret="super-secret")
    assert "super-secret" not in repr(config)
    assert "client_secret" not in config.to_dict()


def test_build_token_provider_uses_injected_credential_and_scope():
    class _Credential:
        def __init__(self) -> None:
            self.scopes: list[str] = []

        def get_token(self, scope: str) -> SimpleNamespace:
            self.scopes.append(scope)
            return SimpleNamespace(token="entra-token-1")

    credential = _Credential()
    provider = az.build_token_provider(credential=credential)
    assert provider() == "entra-token-1"
    assert credential.scopes == [az.SCOPE_AI_AZURE_DEFAULT]

    azure_scope = "https://ai.azure.com/.default"
    provider = az.build_token_provider(scope=azure_scope, credential=credential)
    assert provider() == "entra-token-1"
    assert credential.scopes[-1] == azure_scope


def test_build_token_provider_wraps_empty_tokens():
    class _Empty:
        def get_token(self, scope):
            return SimpleNamespace(token="")

    provider = az.build_token_provider(credential=_Empty())
    with pytest.raises(az.EntraIdentityError):
        provider()


def test_azure_identity_is_lazy_when_sdk_missing():
    if az.has_azure_identity_installed():
        pytest.skip("azure-identity is installed in this environment")
    with pytest.raises(OptionalDependencyError) as excinfo:
        az.build_default_credential(az.EntraIdentityConfig())
    assert "pip install azure-identity" in str(excinfo.value)


def test_entra_headers_bearer_and_newline_guard():
    assert az.build_entra_headers("entra-token", extra={"anthropic-version": "2023-06-01"}) == {
        "Authorization": "Bearer entra-token",
        "anthropic-version": "2023-06-01",
    }
    with pytest.raises(az.EntraIdentityError):
        az.build_entra_headers("bad\r\nInjected: 1")


# ---------------------------------------------------------------------------
# Foundry /anthropic endpoint handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("url", "expected"), [
    ("https://res.services.ai.azure.com/anthropic", True),
    ("https://res.services.ai.azure.com/anthropic/v1/messages", True),
    ("https://res.services.ai.azure.com/openai/v1", False),
    ("https://api.anthropic.com", False),
    ("", False),
])
def test_is_foundry_anthropic(url, expected):
    assert az.is_foundry_anthropic(url) is expected


def test_apply_foundry_api_version_injects_exactly_once():
    url = "https://res.services.ai.azure.com/anthropic/v1/messages"
    once = az.apply_foundry_api_version(url, "2024-10-01-preview")
    assert once == f"{url}?api-version=2024-10-01-preview"
    assert az.apply_foundry_api_version(once, "2024-10-01-preview") == once
    assert az.apply_foundry_api_version(once, "2099-01-01").count("api-version=") == 1
    # Existing unrelated query parameters survive.
    with_query = az.apply_foundry_api_version(f"{url}?beta=true", "2024-10-01-preview")
    assert "beta=true" in with_query and "api-version=2024-10-01-preview" in with_query


def test_loopback_foundry_anthropic_api_version_and_bearer(loopback):
    url = f"{loopback.base_url}/anthropic/v1/messages"
    final_url = az.apply_foundry_api_version(url, "2024-10-01-preview")
    headers = az.build_entra_headers("entra-injected-token", extra={"anthropic-version": "2023-06-01"})
    body = {"model": "claude-sonnet", "max_tokens": 16, "messages": [{"role": "user", "content": "hi"}]}
    with httpx.Client(trust_env=False, timeout=10.0) as client:
        response = client.post(final_url, json=body, headers=headers)
    assert response.status_code == 200

    observed = loopback.requests[0]
    assert observed["raw_path"] == "/anthropic/v1/messages?api-version=2024-10-01-preview"
    assert observed["raw_path"].count("api-version=") == 1
    assert observed["headers"]["authorization"] == "Bearer entra-injected-token"
    assert observed["headers"]["anthropic-version"] == "2023-06-01"
    assert json.loads(observed["body"])["model"] == "claude-sonnet"


def test_build_foundry_request_preserves_single_api_version(loopback):
    final_url, headers = az.build_foundry_request(
        f"{loopback.base_url}/anthropic/v1/messages", "2024-10-01-preview", "entra-token",
    )
    assert final_url.count("api-version=") == 1
    assert headers["Authorization"] == "Bearer entra-token"
    assert az.is_foundry_anthropic(final_url) is True
