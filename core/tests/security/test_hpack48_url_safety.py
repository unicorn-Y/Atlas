"""HPACK-48: URL/SSRF policy — structural refusals, real DNS, real redirects.

The DNS assertions call ``socket.getaddrinfo`` for real (localhost resolves to
loopback on every supported platform), and the redirect walk runs against a real
local ``ThreadingHTTPServer``: the first hop is fetched over a socket, and the hop
aimed at a private/metadata address is refused *before* a connection is made —
which the server's own hit log proves.
"""

from __future__ import annotations

import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from atlas.security.audit.url_safety import (
    MAX_URL_LENGTH,
    is_safe_url,
    resolve_ips,
    scan_redirect_chain,
    scan_url,
)

pytestmark = pytest.mark.unit


class _RedirectHandler(BaseHTTPRequestHandler):
    server_version = "TestRedirect/1.0"

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        self.server.hits.append(self.path)  # type: ignore[attr-defined]
        port = self.server.server_port
        if self.path == "/start":
            self._redirect("http://169.254.169.254/latest/meta-data/")
        elif self.path == "/public-start":
            self._redirect(f"http://127.0.0.1:{port}/end")
        elif self.path == "/end":
            self._body(b"done")
        elif self.path == "/loop":
            self._redirect("/loop")
        elif self.path.startswith("/chain/"):
            step = int(self.path.rsplit("/", 1)[1])
            if step >= 6:
                self._body(b"end")
            else:
                self._redirect(f"/chain/{step + 1}")
        else:
            self.send_error(404)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self, payload: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args: Any) -> None:
        return


@pytest.fixture
def redirect_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    server.hits = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _local_fetch(url: str) -> tuple[int, str | None]:
    """Real HTTP GET to the local server, bypassing any configured proxy.

    The loopback proxy in the developer environment would otherwise intercept the
    request; ``trust_env=False`` keeps the probe talking to the server this test
    started. This is the documented ``fetch`` seam, not a fake transport.
    """
    with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
        response = client.get(url)
        return int(response.status_code), response.headers.get("location")


# --- structural refusals -----------------------------------------------------
@pytest.mark.parametrize(
    ("url", "reason_fragment"),
    [
        ("file:///etc/passwd", "scheme-not-allowed"),
        ("ftp://example.com/pub", "scheme-not-allowed"),
        ("gopher://example.com/", "scheme-not-allowed"),
        ("http://user:pw@example.com/", "userinfo-in-authority"),
        ("http://user@127.0.0.1/", "userinfo-in-authority"),
        ("http://example.com/\x00path", "control-character-in-url"),
        ("http://exa mple.com/", "whitespace-in-url"),
        ("http://example.com:99999/", "invalid-port"),
        ("http:///nohost", "authority-missing"),
        ("http://intranet/", "single-label-hostname"),
        ("", "url-empty"),
    ],
)
def test_structural_refusals(url, reason_fragment):
    decision = scan_url(url)
    assert decision.allowed is False
    assert reason_fragment in decision.reason, decision.reason


def test_overlong_url_is_refused():
    decision = scan_url("http://example.com/" + "a" * MAX_URL_LENGTH)
    assert decision.allowed is False
    assert "url-too-long" in decision.reason


# --- literal addresses -------------------------------------------------------
@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", "loopback"),
        ("10.1.2.3", "private"),
        ("172.16.5.4", "private"),
        ("192.168.0.9", "private"),
        ("169.254.169.254", "cloud-metadata"),
        ("169.254.10.10", "cloud-metadata"),
        ("100.64.0.1", "cgnat"),
        ("0.0.0.0", "unspecified"),
        ("224.0.0.1", "multicast"),
        ("240.0.0.1", "address-blocked"),
        ("[::1]", "loopback"),
        ("[fe80::1]", "link-local"),
        ("[fc00::1]", "private"),
        ("[::ffff:127.0.0.1]", "loopback"),
        ("[::ffff:0:127.0.0.1]", "loopback"),
        ("[2002:7f00:1::]", "special-use"),
        ("[64:ff9b::7f00:1]", "special-use"),
    ],
)
def test_private_and_special_literals_are_rejected(host, expected):
    decision = scan_url(f"http://{host}/")
    assert decision.allowed is False
    assert expected in decision.reason, decision.reason


@pytest.mark.parametrize("host", ["1.1.1.1", "8.8.8.8", "93.184.216.34", "[2606:4700:4700::1111]"])
def test_public_literals_are_allowed(host):
    decision = scan_url(f"http://{host}/")
    assert decision.allowed is True, decision.reason
    assert decision.resolved_ips  # the literal itself


@pytest.mark.parametrize(
    "host",
    ["2130706433", "0x7f000001", "017700000001", "0177.0.0.1", "127.1", "0x7f.1", "3232235521"],
)
def test_numeric_host_obfuscation_is_rejected(host):
    decision = scan_url(f"http://{host}/")
    assert decision.allowed is False
    assert "numeric-host-obfuscation" in decision.reason, decision.reason


def test_metadata_floor_cannot_be_allowlisted():
    for url, allowlist in (
        ("http://169.254.169.254/latest/meta-data/", ("169.254.169.254",)),
        ("http://metadata.google.internal/computeMetadata/v1/", ("metadata.google.internal",)),
        ("http://[fd00:ec2::254]/", ("fd00:ec2::254",)),
    ):
        decision = scan_url(url, allowlist=allowlist)
        assert decision.allowed is False, url
        assert "cloud-metadata" in decision.reason or "hostname-blocked" in decision.reason


# --- real DNS ----------------------------------------------------------------
def test_localhost_resolves_for_real_and_needs_an_allowlist():
    addresses = resolve_ips("localhost")
    assert addresses, "getaddrinfo returned nothing for localhost"
    assert any(ipaddress.ip_address(text).is_loopback for text in addresses)

    blocked = scan_url("http://localhost:8080/health")
    assert blocked.allowed is False
    assert "hostname-blocked" in blocked.reason

    allowed = scan_url("http://localhost:8080/health", allowlist=("localhost",))
    assert allowed.allowed is True
    assert allowed.reason == "allowlisted-host: localhost"
    assert allowed.resolved_ips  # the real DNS answers are reported
    assert all(ipaddress.ip_address(text).is_loopback for text in allowed.resolved_ips)

    literal = scan_url("http://127.0.0.1:8080/health", allowlist=("localhost",))
    assert literal.allowed is False
    assert "loopback" in literal.reason


def test_allowlist_suffix_matches_subdomains():
    decision = scan_url("http://dev.localhost/", allowlist=(".localhost",))
    assert decision.allowed is True
    assert decision.reason.startswith("allowlisted-host")


def test_scan_url_without_resolution_still_rejects_structure():
    denied = scan_url("http://127.0.0.1/", resolve=False)
    assert denied.allowed is False
    accepted = scan_url("http://93.184.216.34/", resolve=False)
    assert accepted.allowed is True


def test_is_safe_url_boolean():
    assert is_safe_url("http://1.1.1.1/") is True
    assert is_safe_url("http://127.0.0.1/") is False
    assert is_safe_url("file:///etc/passwd") is False


# --- redirects ---------------------------------------------------------------
def test_redirect_to_private_target_is_refused_before_contact(redirect_server):
    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/start",
        fetch=_local_fetch,
        allowlist=("127.0.0.1",),
    )
    assert decision.allowed is False
    assert decision.reason.startswith("hop-not-allowed: address-blocked: cloud-metadata")
    assert decision.final_url is None
    assert len(decision.hops) == 2  # the fetched hop, then the refused target
    assert decision.hops[0].status == 302
    assert decision.hops[0].location == "http://169.254.169.254/latest/meta-data/"
    assert decision.hops[1].status == 0
    assert decision.hops[1].decision.allowed is False
    # The metadata target was never dialled: the server saw only the first hop.
    assert redirect_server.hits == ["/start"]  # type: ignore[attr-defined]


def test_redirect_chain_without_allowlist_never_contacts_the_server(redirect_server):
    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/start", fetch=_local_fetch
    )
    assert decision.allowed is False
    assert decision.reason.startswith("hop-not-allowed: address-blocked: loopback")
    assert redirect_server.hits == []  # type: ignore[attr-defined]


def test_redirect_chain_follows_allowlisted_hops(redirect_server):
    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/public-start",
        fetch=_local_fetch,
        allowlist=("127.0.0.1",),
    )
    assert decision.allowed is True, decision.reason
    assert decision.final_url == f"http://127.0.0.1:{port}/end"
    assert [hop.status for hop in decision.hops] == [302, 200]
    assert redirect_server.hits == ["/public-start", "/end"]  # type: ignore[attr-defined]


def test_redirect_loop_is_detected(redirect_server):
    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/loop", fetch=_local_fetch, allowlist=("127.0.0.1",)
    )
    assert decision.allowed is False
    assert decision.reason == "redirect-loop-detected"
    assert redirect_server.hits == ["/loop"]  # type: ignore[attr-defined]


def test_redirect_limit_is_enforced(redirect_server):
    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/chain/1",
        fetch=_local_fetch,
        max_redirects=2,
        allowlist=("127.0.0.1",),
    )
    assert decision.allowed is False
    assert decision.reason == "redirect-limit-exceeded: 2"
    assert len(decision.hops) == 3
    assert redirect_server.hits == ["/chain/1", "/chain/2", "/chain/3"]  # type: ignore[attr-defined]


def test_redirect_fetch_failure_is_refused(redirect_server):
    def broken_fetch(_url: str) -> tuple[int, str | None]:
        raise OSError("connection refused")

    port = redirect_server.server_port
    decision = scan_redirect_chain(
        f"http://127.0.0.1:{port}/end", fetch=broken_fetch, allowlist=("127.0.0.1",)
    )
    assert decision.allowed is False
    assert decision.reason == "hop-fetch-failed: OSError"
