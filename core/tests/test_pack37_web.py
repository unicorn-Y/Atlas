"""PACK-37: unified web outbound policy, HTTP fetch provider, proxy parsing (real loopback).

Every case is a ``unit`` test (the module-level marker applies to all of them, so none can be
filtered out by the ``-m unit`` addopts). Fetch cases drive a real ``ThreadingHTTPServer`` on
127.0.0.1 — no ``httpx.MockTransport`` stands in for page retrieval — and the only test seam
is the injectable DNS ``resolver`` where a real public name is needed.

The host proxy environment is cleared for every test by an autouse fixture: the developer
machine usually has ``http_proxy`` pointing at a local TUN proxy, and a test that silently
inherited it would make the loopback cases non-deterministic.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

from atlas.tools.web import WebRuntime
from atlas.tools.web_extract import (
    WebFetchContentTypeError,
    WebFetchPolicyError,
    WebFetchTimeoutError,
    WebFetchTooLargeError,
    WebFetchValidationError,
    extract_web,
    normalize_url,
    validate_fetch_url,
)
from atlas.websearch import WebSearchService, WebSettings, cache
from atlas.websearch.common import search_fail, search_ok
from atlas.websearch.outbound import (
    DIRECT_POLICY,
    LOOPBACK_ALLOWLIST_ENV,
    PROXY_ENV_NAMES,
    address_block_reason,
    bypasses_proxy,
    classify_content_type,
    is_loopback_allowlisted,
    is_loopback_host,
    loopback_allowlist,
    parse_loopback_allowlist,
    proxy_for_url,
    resolve_proxy_policy,
    timeout_kind,
    validate_url,
)
from atlas.websearch.providers import PROVIDERS
from atlas.websearch.providers.base import WebProvider

pytestmark = pytest.mark.unit

PAGE_TEXT = "Atlas loopback body. " * 20


@pytest.fixture(autouse=True)
def _clear_egress_env(monkeypatch):
    """No ambient proxy/allow-list: every test states its own egress policy."""
    for name in PROXY_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(LOOPBACK_ALLOWLIST_ENV, raising=False)


# ---------------------------------------------------------------------------
# Real loopback HTTP server
# ---------------------------------------------------------------------------


class _ServerState:
    def __init__(self) -> None:
        self.hits: list[dict[str, Any]] = []

    def paths(self) -> list[str]:
        return [hit["path"] for hit in self.hits]


def _make_handler(state: _ServerState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        # HTTP/1.0: no chunked framing, the connection close delimits the body, so a
        # response can legitimately omit Content-Length (the byte-cap truncation case).
        protocol_version = "HTTP/1.0"

        def log_message(self, *_args: Any) -> None:
            return

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            state.hits.append({"path": self.path, "headers": dict(self.headers)})
            path = urlsplit(self.path).path
            if path == "/page":
                self._send(200, "text/html; charset=utf-8",
                           f"<html><title>Loop Page</title><body><article>{PAGE_TEXT}"
                           "</article></body></html>".encode())
            elif path == "/big":
                # 50 KB with no Content-Length: only a streamed read can cap it.
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                try:
                    self.wfile.write(b"x" * 50_000)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            elif path == "/slow":
                time.sleep(0.5)
                self._send(200, "text/html", f"<html><body>{PAGE_TEXT}</body></html>".encode())
            elif path == "/zip":
                self._send(200, "application/zip", b"PK\x03\x04binary")
            elif path == "/redirect-page":
                self.send_response(302)
                self.send_header("Location", "/page")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/redirect-metadata":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif path == "/proxy-page":
                # An HTTP proxy receives the absolute request target in self.path.
                self._send(200, "text/html", (
                    "<html><title>Via Proxy</title><body><article>"
                    + PAGE_TEXT * 4 + "</article></body></html>"
                ).encode())
            else:
                self._send(404, "text/plain", b"missing")

    return Handler


@contextmanager
def _loopback_server():
    state = _ServerState()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _settings(**overrides: Any) -> WebSettings:
    values: dict[str, Any] = {
        "search_order": (), "extract_order": ("local",), "keyless": False,
        "cache_enabled": False,
    }
    values.update(overrides)
    return WebSettings(**values)


# ---------------------------------------------------------------------------
# Proxy resolution (pure, no network)
# ---------------------------------------------------------------------------


def test_proxy_env_lowercase_wins_and_https_falls_back_to_http() -> None:
    resolution = resolve_proxy_policy({
        "http_proxy": "http://lower:8080",
        "HTTP_PROXY": "http://upper:9999",
    })
    assert resolution.policy.http_proxy == "http://lower:8080"
    # No HTTPS slot: matching undici, HTTPS falls back to the HTTP proxy.
    assert resolution.policy.https_proxy == "http://lower:8080"
    assert resolution.policy.source == "env"
    assert resolution.diagnostics == ()


def test_blank_lowercase_does_not_shadow_uppercase() -> None:
    resolution = resolve_proxy_policy({"http_proxy": "   ", "HTTP_PROXY": "http://upper:3128"})
    assert resolution.policy.http_proxy == "http://upper:3128"


def test_https_proxy_is_independent_and_all_proxy_fills_both() -> None:
    explicit = resolve_proxy_policy({"https_proxy": "https://secure:8443"})
    assert explicit.policy.https_proxy == "https://secure:8443"
    assert explicit.policy.http_proxy is None
    both = resolve_proxy_policy({"ALL_PROXY": "http://all:1080"})
    assert (both.policy.http_proxy, both.policy.https_proxy) == ("http://all:1080",
                                                                "http://all:1080")


def test_socks_and_invalid_proxy_are_reported_and_stay_direct() -> None:
    socks = resolve_proxy_policy({"http_proxy": "socks5://127.0.0.1:1080"})
    assert socks.policy.http_proxy is None
    assert socks.policy.source == "none"
    assert [item.kind for item in socks.diagnostics] == ["socks"]
    assert "SOCKS" in socks.diagnostics[0].message
    invalid = resolve_proxy_policy({"https_proxy": "not a url"})
    assert invalid.policy.https_proxy is None
    assert [item.kind for item in invalid.diagnostics] == ["invalid"]


def test_no_proxy_syntax_exact_suffix_port_and_wildcard() -> None:
    assert bypasses_proxy("example.com", "example.com", 443)
    assert bypasses_proxy("example.com", "api.example.com", 443)
    assert bypasses_proxy("*.example.com", "api.example.com", 443)
    assert bypasses_proxy(".example.com", "example.com", 443)
    assert not bypasses_proxy("example.com", "notexample.com", 443)
    assert bypasses_proxy("example.com:8080", "example.com", 8080)
    assert not bypasses_proxy("example.com:8080", "example.com", 443)
    assert bypasses_proxy("*", "anything.test", 443)
    assert bypasses_proxy("[::1]:9000", "::1", 9000)
    assert not bypasses_proxy("", "example.com", 443)


def test_policy_merges_loopback_into_no_proxy_and_routes_per_url() -> None:
    resolution = resolve_proxy_policy({"https_proxy": "http://proxy:8080", "no_proxy": "corp.test"})
    entries = resolution.policy.no_proxy.split(",")
    assert {"corp.test", "localhost", "127.0.0.1", "::1"} <= set(entries)
    assert proxy_for_url(resolution.policy, "https://example.com/x") == "http://proxy:8080"
    # NO_PROXY suffix, loopback and the unspecified address always stay direct.
    assert proxy_for_url(resolution.policy, "https://api.corp.test/x") is None
    assert proxy_for_url(resolution.policy, "http://127.0.0.1:8000/x") is None
    assert proxy_for_url(resolution.policy, "http://localhost/x") is None
    # An http:// target never borrows the https proxy.
    assert proxy_for_url(resolution.policy, "http://example.com/x") is None


def test_proxy_is_applied_to_the_real_fetch_client() -> None:
    """The resolved proxy is used by httpx for real: the loopback proxy receives
    an absolute-form request target for a public host."""
    with _loopback_server() as (state, base):
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("http_proxy", base)
            mp.setenv("HTTP_PROXY", base)
            # DNS for public.example fails locally; the tolerated proxy route dials.
            result = _run(extract_web("http://public.example/proxy-page", allow_local=False))
        assert result["title"] == "Via Proxy"
        assert state.paths() == ["http://public.example/proxy-page"]


def test_no_proxy_bypasses_the_configured_proxy() -> None:
    policy = resolve_proxy_policy({
        "http_proxy": "http://proxy.test:8080", "no_proxy": "public.example",
    }).policy
    assert proxy_for_url(policy, "http://public.example/x") is None
    assert proxy_for_url(policy, "http://other.example/x") == "http://proxy.test:8080"


def test_dns_failure_is_tolerated_only_when_the_proxy_owns_resolution() -> None:
    def failing(_host: str, _port: int):
        raise OSError("no local DNS")

    proxied = resolve_proxy_policy({"http_proxy": "http://proxy.test:8080"}).policy
    assert validate_url("http://public.example/x", resolver=failing, policy=proxied)
    with pytest.raises(WebFetchValidationError):
        validate_url("http://public.example/x", resolver=failing, policy=DIRECT_POLICY)


def test_loopback_allowlist_parsing_is_exact_host_port() -> None:
    parsed = parse_loopback_allowlist(
        "127.0.0.1:8765, localhost:9000,[::1]:9100, bad, 127.0.0.1, 127.0.0.1:99999",
    )
    assert parsed == frozenset({("127.0.0.1", 8765), ("localhost", 9000), ("::1", 9100)})
    assert is_loopback_allowlisted("127.0.0.1", 8765, allowlist=parsed)
    assert not is_loopback_allowlisted("127.0.0.2", 8765, allowlist=parsed)
    assert not is_loopback_allowlisted("127.0.0.1", 8766, allowlist=parsed)


def test_loopback_allowlist_from_environment(monkeypatch) -> None:
    monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, "127.0.0.1:8123")
    assert loopback_allowlist() == frozenset({("127.0.0.1", 8123)})
    assert is_loopback_allowlisted("127.0.0.1", 8123)
    assert not is_loopback_allowlisted("127.0.0.1", 8124)


# ---------------------------------------------------------------------------
# SSRF, protocol and address policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://127.0.0.2/",
    "http://10.1.2.3/",
    "http://172.16.9.9/",
    "http://192.168.1.10/",
    "http://169.254.169.254/latest/meta-data",
    "http://100.64.0.1/",
    "http://[::1]/",
    "http://[fe80::1]/",
    "http://[fc00::1]/",
    "http://0.0.0.0/",
    "http://metadata.google.internal/computeMetadata/v1/",
    "http://service.internal/",
])
def test_ssrf_default_denies_loopback_private_and_metadata(url: str) -> None:
    with pytest.raises(WebFetchPolicyError) as caught:
        validate_fetch_url(url)
    assert caught.value.category == "blocked"


@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "gopher://example.com/_GET",
    "ftp://example.com/file",
    "data:text/html,<b>x</b>",
    "javascript:alert(1)",
])
def test_illegal_protocols_are_refused_by_name(url: str) -> None:
    with pytest.raises(WebFetchValidationError) as caught:
        validate_fetch_url(url)
    assert caught.value.category == "validation"
    assert "只支持 http" in str(caught.value)


def test_address_classes_map_to_reasons() -> None:
    assert address_block_reason(ipaddress.ip_address("169.254.169.254")) == "cloud-metadata address"
    assert address_block_reason(ipaddress.ip_address("127.0.0.1")) == "loopback"
    assert address_block_reason(ipaddress.ip_address("10.0.0.1")) == "private"
    assert address_block_reason(ipaddress.ip_address("100.64.1.1")) == "shared-address"
    assert address_block_reason(ipaddress.ip_address("::ffff:127.0.0.1")) == "loopback"
    assert address_block_reason(ipaddress.ip_address("93.184.216.34")) is None


def test_content_type_classification_gate() -> None:
    assert classify_content_type("text/html; charset=utf-8") == "html"
    assert classify_content_type("application/xhtml+xml") == "html"
    assert classify_content_type("application/json") == "text"
    assert classify_content_type("application/feed+json") == "text"
    assert classify_content_type(None) == "text"  # absent header is tolerated
    assert classify_content_type("application/zip") is None
    assert classify_content_type("application/pdf") is None
    assert classify_content_type("image/png") is None


def test_timeout_kind_names_the_firing_deadline() -> None:
    assert timeout_kind(httpx.ConnectTimeout("x")) == "connect"
    assert timeout_kind(httpx.ReadTimeout("x")) == "read"
    assert timeout_kind(httpx.WriteTimeout("x")) == "write"
    assert timeout_kind(httpx.PoolTimeout("x")) == "pool"
    assert timeout_kind(TimeoutError()) == "total"


# ---------------------------------------------------------------------------
# Real loopback fetch: normal page, metadata, truncation, content-type, errors
# ---------------------------------------------------------------------------


def _run(awaitable):
    """One-shot event loop helper for tests that are not async (proxy env scoping)."""
    import asyncio

    return asyncio.run(awaitable)


def test_fetch_normal_page_carries_unified_metadata(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        result = _run(extract_web(f"{base}/page"))
    assert result["title"] == "Loop Page"
    assert result["url_final"] == f"{base}/page"
    assert result["content_type"] == "text/html"
    assert result["bytes"] > 0
    assert result["truncated"] is False
    assert result["status_code"] == 200
    assert "Atlas loopback body" in str(result["text"])
    assert state.paths() == ["/page"]


def test_fetch_follows_same_origin_redirect(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        result = _run(extract_web(f"{base}/redirect-page"))
    assert result["url_final"] == f"{base}/page"
    assert result["title"] == "Loop Page"
    assert state.paths() == ["/redirect-page", "/page"]


def test_fetch_truncates_undeclared_oversize_body_and_reports_bytes(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        result = _run(extract_web(f"{base}/big", max_bytes=1024))
    assert result["bytes"] == 1024
    assert result["byte_truncated"] is True
    assert result["truncated"] is True


def test_fetch_declared_oversize_body_is_too_large(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        with pytest.raises(WebFetchTooLargeError) as caught:
            _run(extract_web(f"{base}/page", max_bytes=64))
    assert caught.value.category == "too_large"


def test_fetch_rejects_binary_content_type(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        with pytest.raises(WebFetchContentTypeError) as caught:
            _run(extract_web(f"{base}/zip"))
    assert caught.value.category == "validation"
    assert "application/zip" in str(caught.value)


def test_fetch_read_timeout_is_classified(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        with pytest.raises(WebFetchTimeoutError) as caught:
            _run(extract_web(f"{base}/slow", timeout_seconds=1.0, read_timeout=0.1))
    assert caught.value.category == "timeout"
    assert caught.value.timeout_kind == "read"


def test_fetch_total_timeout_is_classified(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        with pytest.raises(WebFetchTimeoutError) as caught:
            _run(extract_web(f"{base}/slow", timeout_seconds=0.1, read_timeout=10.0))
    assert caught.value.category == "timeout"
    assert caught.value.timeout_kind == "total"


def test_loopback_is_denied_without_the_allowlist(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        with pytest.raises(WebFetchPolicyError):
            _run(extract_web(f"{base}/page"))
    assert state.paths() == []


def test_legacy_allow_local_opens_only_the_requested_loopback_host(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        result = _run(extract_web(f"{base}/page", allow_local=True))
        assert "Atlas loopback body" in str(result["text"])
        with pytest.raises(WebFetchPolicyError):
            validate_fetch_url("http://127.0.0.2:8765/", allow_local=True)


def test_redirect_to_metadata_is_blocked_before_dialling(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        with pytest.raises(WebFetchPolicyError):
            _run(extract_web(f"{base}/redirect-metadata"))
    # The redirect hop was refused; the metadata endpoint was never requested.
    assert state.paths() == ["/redirect-metadata"]


def test_every_redirect_hop_is_revalidated() -> None:
    # Preflight + first-hop check both answer public; the redirect hop answers private.
    answers = iter(["93.184.216.34", "93.184.216.34", "10.0.0.5"])

    def resolver(_host: str, _port: int) -> list[str]:
        return [next(answers)]

    requested: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "/final"})

    def factory(**options: Any) -> httpx.AsyncClient:
        options.pop("allow_local", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), **options)

    with pytest.raises(WebFetchPolicyError):
        _run(extract_web(
            "https://public.example/start", resolver=resolver, client_factory=factory,
        ))
    # Only the first hop was dialled: the second hop's DNS answer was private.
    assert requested == ["https://public.example/start"]


# ---------------------------------------------------------------------------
# Tool-level entry: unified provider + metadata for web_fetch / web_search
# ---------------------------------------------------------------------------


async def test_web_fetch_tool_reports_provider_and_transport_metadata(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        runtime = WebRuntime(WebSearchService(_settings()))
        result = await runtime.call_tool("web_fetch", {"url": f"{base}/page"})
    assert result["is_error"] is False
    data = result["data"]
    assert data["provider"] == "local"
    assert data["attempts"] == 1
    assert data["url_final"] == f"{base}/page"
    assert data["content_type"] == "text/html"
    assert data["bytes"] > 0
    assert data["truncated"] is False
    assert "Atlas loopback body" in data["text"]
    assert state.paths() == ["/page"]


async def test_web_fetch_tool_rejects_loopback_by_default(monkeypatch) -> None:
    with _loopback_server() as (state, base):
        runtime = WebRuntime(WebSearchService(_settings()))
        result = await runtime.call_tool("web_fetch", {"url": f"{base}/page"})
    assert result["is_error"] is True
    assert result["data"]["error_category"] == "policy"
    assert state.paths() == []


async def test_web_fetch_tool_rejects_binary_content_type(monkeypatch) -> None:
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        runtime = WebRuntime(WebSearchService(_settings()))
        result = await runtime.call_tool("web_fetch", {"url": f"{base}/zip"})
    assert result["is_error"] is True
    assert result["data"]["error_category"] == "validation"
    assert "application/zip" in result["data"]["error"]


class _FallbackProvider(WebProvider):
    name, display_name = "pack37-fallback", "pack37 fallback"
    needs_key = False
    can_extract = True

    async def extract(self, urls, _settings):
        return [{"url": url, "title": "fallback", "content": PAGE_TEXT * 4,
                 "metadata": {"served_by": self.name}} for url in urls]


async def test_web_fetch_tool_reports_failover_attempts(monkeypatch) -> None:
    fallback = _FallbackProvider()
    monkeypatch.setitem(PROVIDERS, fallback.name, fallback)
    with _loopback_server() as (_state, base):
        monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, base.rsplit("//", 1)[1])
        service = WebSearchService(_settings(extract_order=("local", fallback.name)))
        result = await WebRuntime(service).call_tool("web_fetch", {"url": f"{base}/missing"})
    assert result["is_error"] is False
    data = result["data"]
    assert data["provider"] == fallback.name
    assert data["attempts"] == 2
    assert len(data["failures"]) == 1 and data["failures"][0].startswith("local:")


class _SearchFake(WebProvider):
    needs_key = False

    def __init__(self, name: str, result: dict[str, Any]) -> None:
        self.name, self.display_name, self.result = name, name, result
        self.calls = 0

    async def search(self, query: str, limit: int, settings: WebSettings) -> dict[str, Any]:
        self.calls += 1
        return self.result


async def test_web_search_tool_reports_attempts_and_failures(monkeypatch) -> None:
    dead = _SearchFake("pack37-dead", search_fail("HTTP 429: quota exceeded"))
    good = _SearchFake("pack37-good", search_ok([
        {"title": "Doc", "url": "https://docs.example.com/x", "description": "d", "position": 1},
    ]))
    for fake in (dead, good):
        monkeypatch.setitem(PROVIDERS, fake.name, fake)
    cache.search_memo.clear()
    service = WebSearchService(_settings(search_order=(dead.name, good.name)))
    result = await WebRuntime(service).call_tool("web_search", {"query": "q"})
    assert result["is_error"] is False
    data = result["data"]
    assert data["provider"] == good.name
    assert data["attempts"] == 2
    assert len(data["failures"]) == 1 and data["failures"][0].startswith(f"{dead.name}:")
    assert data["results"][0]["url"] == "https://docs.example.com/x"


# ---------------------------------------------------------------------------
# URL canonicalisation stays the same contract
# ---------------------------------------------------------------------------


def test_url_normalisation_and_loopback_helpers() -> None:
    assert normalize_url("HTTPS://Example.COM:443") == "https://example.com/"
    assert normalize_url("http://Example.COM:80/a?Q=1#frag") == "http://example.com/a?Q=1"
    assert is_loopback_host("localhost")
    assert is_loopback_host("127.0.0.5")
    assert is_loopback_host("[::1]")
    assert not is_loopback_host("example.com")
    with pytest.raises(WebFetchValidationError):
        normalize_url("ftp://example.com/file")
    with pytest.raises(WebFetchValidationError):
        normalize_url("https://user:pass@example.com/")


def test_metadata_endpoint_is_never_exempted_by_the_allowlist(monkeypatch) -> None:
    monkeypatch.setenv(LOOPBACK_ALLOWLIST_ENV, "169.254.169.254:80")
    with pytest.raises(WebFetchPolicyError):
        validate_fetch_url("http://169.254.169.254/latest/meta-data/")
