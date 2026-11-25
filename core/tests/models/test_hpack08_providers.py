"""HPACK-08 provider-profile contract, registry and Anthropic pagination tests."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from atlas.models.providers import (
    ANTHROPIC_DEFAULT_PAGE_SIZE,
    all_profiles,
    anthropic_models_url,
    collect_model_ids,
    crop_lmstudio_effort,
    get_profile,
    is_local_base_url,
    is_ollama_endpoint,
    iter_model_pages,
    next_cursor,
    profile_for_catalog_id,
    resolve_alias,
)
from atlas.models.providers.profiles_data import FAMILY_IDS
from atlas.models.providers.profile import AUTH_TYPES

pytestmark = pytest.mark.unit

_EXPECTED_FAMILIES = {
    "actual", "ai-gateway", "alibaba", "alibaba-coding-plan", "anthropic", "arcee",
    "azure-foundry", "bedrock", "commandcode", "custom", "deepinfra", "deepseek",
    "fireworks", "gemini", "gmi", "huggingface", "kilocode", "kimi-coding", "lmstudio",
    "meta-ai", "minimax", "nebius-token-factory", "nous", "novita", "nvidia",
    "ollama-cloud", "openai-codex", "opencode-zen", "openrouter", "qwen-oauth", "router",
    "solstice", "stepfun", "tencent-tokenhub", "upstage", "vertex", "xai", "xiaomi", "zai",
}


def test_registry_covers_39_families_plus_openai_fallback():
    assert len(FAMILY_IDS) == 39
    assert set(FAMILY_IDS) == _EXPECTED_FAMILIES
    ids = {profile.id for profile in all_profiles()}
    assert _EXPECTED_FAMILIES <= ids
    assert "openai" in ids  # generic fallback
    for family in _EXPECTED_FAMILIES:
        profile = get_profile(family)
        assert profile is not None and profile.id == family
    assert get_profile("no-such-provider") is None
    assert get_profile(None) is None


def test_alias_and_catalog_resolution():
    assert get_profile("moonshot").id == "kimi-coding"
    assert get_profile("MOONSHOT").id == "kimi-coding"
    assert get_profile("google").id == "gemini"
    assert get_profile("glm").id == "zai"
    assert get_profile("ollama").id == "custom"
    assert resolve_alias("google-vertex") == "vertex"
    assert resolve_alias("nope") is None
    # Catalog ids bridge to the behavioural profile (never a guess for unmapped ids).
    assert profile_for_catalog_id("qwen").id == "alibaba"
    assert profile_for_catalog_id("google").id == "gemini"
    assert profile_for_catalog_id("kimi").id == "kimi-coding"
    assert profile_for_catalog_id("ollama").id == "custom"
    assert profile_for_catalog_id("siliconflow") is None
    assert profile_for_catalog_id("") is None
    assert profile_for_catalog_id("deepseek").id == "deepseek"


def test_profile_contract_fields_cover_auth_and_pagination_shapes():
    for profile in all_profiles():
        assert profile.auth_type in AUTH_TYPES
        assert profile.models_pagination in (None, "cursor", "offset")
        assert isinstance(profile.reasoning_carriers, tuple)
        assert isinstance(profile.strict_hosts, tuple)
        assert callable(profile.build_extra_body)
    anthropic = get_profile("anthropic")
    assert anthropic.api_mode == "anthropic_messages"
    assert anthropic.models_pagination == "cursor"
    assert anthropic.models_page_size == ANTHROPIC_DEFAULT_PAGE_SIZE == 20
    assert get_profile("vertex").auth_type == "vertex"
    assert get_profile("bedrock").auth_type == "aws"
    assert get_profile("azure-foundry").auth_type == "azure_entra"
    assert get_profile("openai-codex").auth_type == "oauth"
    assert get_profile("lmstudio").is_local is True
    assert get_profile("deepseek").reasoning_echo is True
    assert get_profile("kimi-coding").reasoning_echo is True
    assert get_profile("xiaomi").reasoning_echo is True
    assert get_profile("openrouter").reasoning_carriers == (
        "reasoning_content", "reasoning", "reasoning_details",
    )


def test_anthropic_models_url_is_cursor_ready():
    url = anthropic_models_url("https://api.anthropic.com", after_id="model-x")
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://api.anthropic.com/v1/models?")
    assert query["limit"] == ["1000"]
    assert query["after_id"] == ["model-x"]
    # A base that already ends in /v1 never doubles the segment.
    assert "/v1/v1/" not in anthropic_models_url("https://proxy.example/v1")
    assert "after_id" not in anthropic_models_url("https://proxy.example/v1")


def test_next_cursor_defaults_to_20_item_pages_and_guards_repeats():
    assert ANTHROPIC_DEFAULT_PAGE_SIZE == 20
    page_one = {"data": [{"id": f"m{i}"} for i in range(20)], "has_more": True, "last_id": "m19"}
    seen: set[str] = set()
    assert next_cursor(page_one, seen) == "m19"
    assert next_cursor(page_one, seen) is None  # repeated cursor cannot loop
    final = {"data": [{"id": "m20"}], "has_more": False, "last_id": "m20"}
    assert next_cursor(final, set()) is None
    assert next_cursor({"has_more": True, "last_id": None}, set()) is None
    assert next_cursor(None, set()) is None


def test_iter_model_pages_pure_helper_follows_cursor():
    pages = {
        None: {"data": [{"id": "a"}, {"id": "b"}], "has_more": True, "last_id": "b"},
        "b": {"data": [{"id": "c"}], "has_more": False, "last_id": "c"},
    }
    cursors: list[str | None] = []

    def fetch_page(cursor):
        cursors.append(cursor)
        return pages[cursor]

    assert collect_model_ids(fetch_page) == ["a", "b", "c"]
    assert cursors == [None, "b"]


def test_iter_model_pages_stops_on_repeated_cursor():
    def fetch_page(cursor):
        return {"data": [{"id": cursor or "first"}], "has_more": True, "last_id": "same"}

    pages = list(iter_model_pages(fetch_page, max_pages=10))
    assert len(pages) == 2  # first page + one repeat detection, then stop


def test_lmstudio_effort_crop_omits_unsupported_and_never_substitutes_medium():
    assert crop_lmstudio_effort(["off", "on"], "none") == "none"
    assert crop_lmstudio_effort(["off", "on"], "medium") == "medium"  # "on" alias
    assert crop_lmstudio_effort(["off", "on"], "high") is None
    assert crop_lmstudio_effort(["off", "minimal", "low"], "low") == "low"
    assert crop_lmstudio_effort(["off", "minimal", "low"], "medium") is None
    assert crop_lmstudio_effort(["off", "minimal", "low"], "max") is None  # max → xhigh, cropped away
    assert crop_lmstudio_effort(["off", "minimal", "low"], "ultra") is None
    assert crop_lmstudio_effort(None, "high") == "high"  # probe failed → no clamp
    assert crop_lmstudio_effort([], "high") == "high"
    profile = get_profile("lmstudio")
    assert profile.build_extra_body("m", "high", None, allowed_options=["off", "on"]) == {}
    assert profile.build_extra_body("m", "low", None, allowed_options=["off", "minimal", "low"]) == {
        "reasoning_effort": "low",
    }


def test_vertex_credential_file_path_warns_instead_of_becoming_a_bearer(caplog):
    vertex = get_profile("vertex")
    with caplog.at_level("WARNING", logger="atlas.models.providers.profile"):
        message = vertex.credential_warning(r"C:\Users\me\.config\gcp\service-account.json")
    assert message and "ADC" in message
    assert any("credential file path" in record.message for record in caplog.records)
    assert vertex.credential_warning("ya29.a0AfH6SMBexample-token") is None
    assert get_profile("azure-foundry").credential_warning("/home/me/azure-creds.json") is not None
    assert get_profile("deepseek").credential_warning("/home/me/sa.json") is None


def test_ollama_detection_is_explicit_not_arbitrary_localhost():
    assert is_ollama_endpoint("http://127.0.0.1:11434/v1") is True
    assert is_ollama_endpoint("http://ollama.lan:8080/v1") is True
    assert is_ollama_endpoint("https://ollama.com/v1") is True
    assert is_ollama_endpoint("http://localhost:1234/v1") is False   # LM Studio
    assert is_ollama_endpoint("http://localhost:8080/v1") is False    # llama.cpp / vLLM
    assert is_local_base_url("http://127.0.0.1:8080/v1") is True
    assert is_local_base_url("https://api.deepseek.com/v1") is False


def test_profile_extra_body_hot_path_performs_no_socket_io(monkeypatch):
    def _explode(*args, **kwargs):
        raise AssertionError("provider profile build must never open a socket")

    monkeypatch.setattr(socket.socket, "connect", _explode)
    monkeypatch.setattr(socket, "create_connection", _explode)
    payloads = []
    for profile in all_profiles():
        payloads.append(profile.build_extra_body("gpt-6", "high", {"enabled": True, "effort": "high"}))
        payloads.append(profile.build_extra_body("glm-5.2", None, {"enabled": False}))
    assert isinstance(payloads, list)


class _AnthropicModelsHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler contract
        parsed = urlsplit(self.path)
        query = parse_qs(parsed.query)
        self.server.requests.append({  # type: ignore[attr-defined]
            "path": parsed.path,
            "limit": query.get("limit", [None])[0],
            "after_id": query.get("after_id", [None])[0],
            "x_api_key": self.headers.get("x-api-key"),
            "anthropic_version": self.headers.get("anthropic-version"),
        })
        if query.get("after_id", [None])[0] in (None, ""):
            data = [{"id": f"claude-page1-{i}", "type": "model"} for i in range(20)]
            body = {"data": data, "has_more": True, "last_id": "claude-page1-19"}
        else:
            data = [{"id": f"claude-page2-{i}", "type": "model"} for i in range(5)]
            body = {"data": data, "has_more": False, "last_id": "claude-page2-4"}
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):  # silence the test log
        pass


def test_loopback_anthropic_models_cursor_pagination_follows_has_more_last_id():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AnthropicModelsHandler)
    server.requests = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}/v1"
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as client:
            def fetch_page(cursor):
                response = client.get(
                    anthropic_models_url(base_url, after_id=cursor),
                    headers={"x-api-key": "test-key", "anthropic-version": "2023-06-01"},
                )
                assert response.status_code == 200
                return response.json()

            models = collect_model_ids(fetch_page)
        observed = server.requests  # type: ignore[attr-defined]
        assert len(observed) == 2
        assert observed[0]["path"] == "/v1/models"
        assert observed[0]["after_id"] is None
        assert observed[1]["after_id"] == "claude-page1-19"
        assert observed[1]["limit"] == "1000"
        assert all(row["x_api_key"] == "test-key" for row in observed)
        assert all(row["anthropic_version"] == "2023-06-01" for row in observed)
        assert len(models) == 25
        assert models[0] == "claude-page1-0"
        assert models[-1] == "claude-page2-4"
    finally:
        server.shutdown()
        server.server_close()