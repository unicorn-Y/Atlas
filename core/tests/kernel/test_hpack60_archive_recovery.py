"""HPACK-60 archive recovery tests: real loopback HTTP ladder, fake-200 rejection, provenance."""

from __future__ import annotations

import contextlib
import json
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from atlas.websearch import archive_recovery as ar

ORIGIN = "http://blocked.example/article/1"
_TINY = b"<html><title>blocked</title><body>tiny</body></html>"
_ARTICLE = (
    "<html><title>Real Article</title><body><p>" + "article text " * 400
    + "</p></body></html>"
).encode()
_JINA_TEXT = ("real reader output " * 80).encode()


class _Handler(BaseHTTPRequestHandler):
    server_version = "ArchiveTest/1.0"

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = urllib.parse.urlsplit(self.path).path
        for prefix, status, body in self.server.routes:  # type: ignore[attr-defined]
            if not path.startswith(prefix):
                continue
            payload = body(self) if callable(body) else body
            if status in (301, 302, 303, 307, 308):
                self.send_response(status)
                self.send_header("Location", payload.decode())
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = payload if isinstance(payload, bytes) else payload.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A002 - http.server API
        return


@contextlib.contextmanager
def _loopback(routes):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.routes = routes  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _endpoints(base: str) -> ar.ArchiveEndpoints:
    return ar.ArchiveEndpoints(
        wayback_discovery=base + "/available?url={url}",
        wayback_snapshot=base + "/web/{stamp}/{url}",
        archive_today_hosts=(base + "/a", base + "/b", base + "/c", base + "/d"),
        jina=base + "/jina/{url}",
    )


def _discovery_body(handler: BaseHTTPRequestHandler) -> bytes:
    port = handler.server.server_address[1]
    return json.dumps({
        "archived_snapshots": {
            "closest": {
                "available": True,
                "url": f"http://127.0.0.1:{port}/web/20240102030405/{ORIGIN}",
                "timestamp": "20240102030405",
            },
        },
    }).encode()


@pytest.mark.unit
def test_wayback_valid_snapshot_provenance():
    with _loopback([
        ("/available", 200, _discovery_body),
        ("/web/", 200, _ARTICLE),
    ]) as (base, _server):
        result = ar.recover_page(ORIGIN, endpoints=_endpoints(base), opener=_opener())
    assert result.recovered is True
    assert result.valid is True
    assert result.served_by == "wayback"
    assert result.snapshot_at == "20240102030405"
    assert "/web/20240102030405/" in (result.snapshot_url or "")
    assert result.bytes == len(_ARTICLE) and result.bytes >= ar.MIN_BODY_BYTES["wayback"]
    assert result.source_url == ORIGIN
    assert result.attempt_labels() == ["wayback_discovery", "wayback"]
    assert result.provenance() == {
        "served_by": "wayback",
        "snapshot_url": result.snapshot_url,
        "snapshot_at": "20240102030405",
        "source_url": ORIGIN,
        "bytes": len(_ARTICLE),
        "valid": True,
    }
    page = result.to_extract_page(char_limit=1000)
    assert page["metadata"]["archive_recovery"] is True
    assert page["metadata"]["served_by"] == "wayback"
    assert len(page["content"]) == 1000


@pytest.mark.unit
def test_discovery_ratelimit_uses_web2_redirect_fallback():
    port_holder: dict[str, int] = {}

    def redirect_body(handler: BaseHTTPRequestHandler) -> bytes:
        port = handler.server.server_address[1]
        port_holder["port"] = port
        return f"http://127.0.0.1:{port}/web/20240102030405/{ORIGIN}".encode()

    with _loopback([
        ("/available", 429, b"slow down"),
        ("/web/2/", 302, redirect_body),
        ("/web/", 200, _ARTICLE),
    ]) as (base, _server):
        result = ar.recover_page(ORIGIN, endpoints=_endpoints(base), opener=_opener())
    assert result.recovered is True
    assert result.attempts[0].provider == "wayback_discovery"
    assert result.attempts[0].status == 429
    assert "/web/2/" in result.attempts[1].url
    assert result.snapshot_at == "20240102030405"
    assert any("discovery status 429" in failure for failure in result.failures)


@pytest.mark.unit
def test_fake_200_bodies_rejected_then_archive_today_wins():
    interstitial = (
        "<html><title>Just a moment...</title><body>" + "filler " * 600 + "</body></html>"
    ).encode()
    redirect_stub = (
        '<html><title>Article</title><body>'
        '<meta http-equiv="refresh" content="0;url=http://blocked.example/article/1">'
        + "filler " * 500 + "</body></html>"
    ).encode()
    with _loopback([
        ("/available", 200, _discovery_body),
        ("/web/", 200, _TINY),          # 假 200：正文太小
        ("/a/newest/", 200, _TINY),
        ("/b/newest/", 200, interstitial),
        ("/c/newest/", 200, redirect_stub),
        ("/d/newest/", 200, _ARTICLE),
    ]) as (base, _server):
        result = ar.recover_page(ORIGIN, endpoints=_endpoints(base), opener=_opener())
    assert result.recovered is True
    assert result.served_by == f"archive_today:{base}/d"
    assert [attempt.provider for attempt in result.attempts] == [
        "wayback_discovery", "wayback",
        f"archive_today:{base}/a", f"archive_today:{base}/b",
        f"archive_today:{base}/c", f"archive_today:{base}/d",
    ]
    joined = " | ".join(result.failures)
    assert "body_too_small" in joined
    assert "interstitial_title" in joined
    assert "redirect_stub_to_origin" in joined


@pytest.mark.unit
def test_jina_floor_and_missing_key():
    with _loopback([
        ("/available", 200, _discovery_body),
        ("/web/", 200, _TINY),
        ("/newest/", 200, _TINY),
    ]) as (base, _server):
        without_key = ar.recover_page(ORIGIN, endpoints=_endpoints(base), opener=_opener())
    assert without_key.recovered is False
    assert "jina_reader" not in without_key.attempt_labels()
    assert any("JINA_API_KEY" in failure for failure in without_key.failures)

    with _loopback([
        ("/available", 200, _discovery_body),
        ("/web/", 200, _TINY),
        ("/newest/", 200, _TINY),
        ("/jina/", 200, _JINA_TEXT),
    ]) as (base, _server):
        with_key = ar.recover_page(
            ORIGIN, endpoints=_endpoints(base), opener=_opener(), jina_key="test-key",
        )
    assert with_key.recovered is True
    assert with_key.served_by == "jina_reader"
    assert with_key.bytes == len(_JINA_TEXT)
    assert ar.MIN_BODY_BYTES["jina"] <= with_key.bytes < ar.MIN_BODY_BYTES["wayback"]


@pytest.mark.unit
def test_validate_body_unit_rules():
    assert ar.validate_body(b"x" * 100, "wayback", ORIGIN) == "body_too_small:100<3072"
    assert ar.validate_body(_ARTICLE, "wayback", ORIGIN) is None
    interstitial = b"<html><title>Attention Required! | Cloudflare</title>" + b"x" * 4000
    assert ar.validate_body(interstitial, "wayback", ORIGIN).startswith("interstitial_title:")
    stub = (
        b"<html><title>ok</title><body>window.location='http://blocked.example/x';"
        + b"x" * 4000 + b"</body></html>"
    )
    assert ar.validate_body(stub, "archive_today", ORIGIN) == "redirect_stub_to_origin"
    # 回跳到别的站不是回跳桩。
    other = stub.replace(b"blocked.example", b"elsewhere.example")
    assert ar.validate_body(other, "archive_today", ORIGIN) is None


@pytest.mark.unit
async def test_async_recovery_and_batch():
    with _loopback([
        ("/available", 200, _discovery_body),
        ("/web/", 200, _ARTICLE),
    ]) as (base, _server):
        endpoints = _endpoints(base)
        single = await ar.recover_page_async(
            ORIGIN, endpoints=endpoints, opener=_opener(), timeout=5.0,
        )
        batch = await ar.recover_pages(
            [ORIGIN, "http://blocked.example/article/2"], endpoints=endpoints,
            opener=_opener(), timeout=5.0,
        )
    assert single.recovered is True and single.served_by == "wayback"
    assert set(batch) == {ORIGIN, "http://blocked.example/article/2"}
    assert all(result.recovered for result in batch.values())
