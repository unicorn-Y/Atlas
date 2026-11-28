from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import quote, urlencode

import pytest
from click.testing import CliRunner
from starlette.datastructures import Headers
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from atlas.web_client import (
    AtlasWebApp,
    CAPABILITIES_PATH,
    DOWNLOAD_HEADER,
    DOWNLOAD_PATH,
    MAX_DOWNLOAD_BYTES,
    SESSION_COOKIE,
    WEB_ENTRY,
    WebPortInUse,
    build_web_url,
    create_web_app,
    ensure_port_free,
    is_loopback_bind,
    missing_web_build,
    normalize_editor_url_template,
    resolve_download_path,
    resolve_static_path,
    resolve_web_token,
    validate_web_token,
)

pytestmark = pytest.mark.unit

SESSION = "session-token-123"
INTERNAL = "internal-api-token"


class RecordingBackend:
    """Minimal ASGI app that records what the web layer forwarded to it."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.started = False
        self.stopped = False

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    self.started = True
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    self.stopped = True
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if kind == "websocket":
            headers = Headers(scope=scope)
            self.requests.append({
                "kind": "websocket",
                "path": scope.get("path"),
                "token": headers.get("x-atlas-api-token"),
                "protocol": headers.get("sec-websocket-protocol"),
            })
            await receive()  # websocket.connect
            await send({"type": "websocket.accept"})
            await send({"type": "websocket.send", "text": json.dumps({"state": "accepted"})})
            await send({"type": "websocket.close", "code": 1000})
            return
        headers = Headers(scope=scope)
        self.requests.append({
            "kind": "http",
            "path": scope.get("path"),
            "method": scope.get("method"),
            "token": headers.get("x-atlas-api-token"),
            "origin": headers.get("origin"),
            "cookie": headers.get("cookie"),
        })
        payload = json.dumps({
            "path": scope.get("path"),
            "token": headers.get("x-atlas-api-token"),
        }).encode()
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        })
        await send({"type": "http.response.body", "body": payload})


def build_dist(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "project"
    dist = root / "frontend" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "pdfjs" / "cmaps").mkdir(parents=True)
    (dist / WEB_ENTRY).write_text(
        "<!doctype html><html><head><!-- atlas-web-config --></head><body>"
        '<div id="root"></div><script type="module" src="./assets/app.js"></script>'
        "</body></html>",
        encoding="utf-8",
    )
    (dist / "assets" / "app.js").write_text("console.log('atlas-web');", encoding="utf-8")
    (dist / "assets" / "app.css").write_text("body{color:#111}", encoding="utf-8")
    (dist / "pdfjs" / "cmaps" / "UniJIS-UCS2-H.bcmap").write_bytes(b"cmap")
    (dist / "dashboard.html").write_text("OTHER-ENTRY", encoding="utf-8")
    (dist / "secret.txt").write_text("INSIDE-DIST-SECRET", encoding="utf-8")
    (dist / "web-manifest.json").write_text('{"name":"Atlas Web"}', encoding="utf-8")
    (dist / "service-worker.js").write_text(
        "self.addEventListener('install',()=>{});", encoding="utf-8",
    )
    (dist / "web-icon-512.png").write_bytes(b"\x89PNG\r\n\x1a\nicon")
    (root / "outside.txt").write_text("OUTSIDE-SECRET", encoding="utf-8")
    return dist, root


def build_data_root(tmp_path: Path) -> Path:
    """A data root shaped like the real one: artifacts plus secrets to deny."""
    root = tmp_path / "atlas-data"
    (root / "artifacts").mkdir(parents=True)
    (root / "artifacts" / "report.md").write_text("# report", encoding="utf-8")
    (root / "artifacts" / "报告 1.txt").write_text("中文产物", encoding="utf-8")
    (root / "data" / "uploads").mkdir(parents=True)
    (root / "data" / "uploads" / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\nimage")
    (root / "data" / "atlas.db").write_bytes(b"SQLite format 3\x00secret")
    (root / "config").mkdir()
    (root / "config" / "atlas.toml").write_text('api_key = "PLAINTEXT-SECRET"\n', encoding="utf-8")
    (root / "engine").mkdir()
    (root / "engine" / "auth.json").write_text('{"token":"ENGINE-SECRET"}', encoding="utf-8")
    (root / "artifacts" / ".hidden").write_text("HIDDEN-SECRET", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("OUTSIDE-DATA-SECRET", encoding="utf-8")
    return root


def make_app(dist: Path, backend: RecordingBackend | None = None, **overrides) -> tuple[AtlasWebApp, RecordingBackend]:
    backend = backend or RecordingBackend()
    app = create_web_app(
        backend,
        dist_dir=dist,
        host=overrides.pop("host", "127.0.0.1"),
        port=overrides.pop("port", 18765),
        api_token=overrides.pop("api_token", INTERNAL),
        **overrides,
    )
    return app, backend


def client_for(app: AtlasWebApp) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:18765", client=("127.0.0.1", 50000))


async def call_http(
    app: AtlasWebApp,
    path: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    query: str = "",
) -> tuple[int, bytes, dict[str, str]]:
    """Invoke the ASGI app with an unnormalised path (httpx would collapse `..`)."""
    raw_headers = [(key.lower().encode("latin-1"), value.encode("latin-1"))
                   for key, value in (headers or {}).items()]
    scope = {
        "type": "http", "method": method, "path": path, "raw_path": path.encode(),
        "query_string": query.encode("latin-1"), "headers": raw_headers, "scheme": "http",
        "server": ("127.0.0.1", 18765), "client": ("127.0.0.1", 50000), "http_version": "1.1",
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    status = sent[0]["status"]
    body = b"".join(item.get("body", b"") for item in sent[1:])
    response_headers = {name.decode("latin-1").lower(): value.decode("latin-1") for name, value in sent[0]["headers"]}
    return status, body, response_headers


# ---------------------------------------------------------------------------
# static serving and path traversal
# ---------------------------------------------------------------------------


def test_serves_web_entry_assets_and_injected_config(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, _backend = make_app(dist)
    client = client_for(app)

    page = client.get("/")
    assert page.status_code == 200
    assert '<script src="/web-config.js"></script>' in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["cache-control"] == "no-store"

    asset = client.get("/assets/app.js")
    assert asset.status_code == 200
    assert asset.text == "console.log('atlas-web');"
    assert "immutable" in asset.headers["cache-control"]
    assert client.get("/assets/app.css").headers["content-type"].startswith("text/css")
    assert client.get("/pdfjs/cmaps/UniJIS-UCS2-H.bcmap").status_code == 200

    config = client.get("/web-config.js")
    assert config.status_code == 200
    payload = json.loads(config.text.split(" = ", 1)[1].strip().rstrip(";"))
    assert payload == {
        "origin": "http://127.0.0.1:18765", "workspace": None,
        "tokenRequired": False, "desktop": False, "editorUrlTemplate": None,
    }
    assert config.headers["cache-control"] == "no-store"

    # The PWA shell is addressable, but only at its three known root names.
    manifest = client.get("/web-manifest.json")
    assert manifest.status_code == 200
    assert manifest.headers["cache-control"] == "no-cache"
    worker = client.get("/service-worker.js")
    assert worker.status_code == 200
    assert worker.headers["cache-control"] == "no-cache"
    assert client.get("/web-icon-512.png").status_code == 200


def test_dist_is_not_a_document_root(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    client = client_for(app)

    # Only the web entry, assets/ and pdfjs/ are static. A build root file and a
    # file outside dist must reach the API (or 404), never the filesystem.
    for path in ("/secret.txt", "/dashboard.html", "/boot-manifest.json"):
        response = client.get(path)
        assert response.status_code == 200
        assert json.loads(response.text)["path"] == path
        assert "SECRET" not in response.text and "OTHER-ENTRY" not in response.text
    assert [item["path"] for item in backend.requests] == ["/secret.txt", "/dashboard.html", "/boot-manifest.json"]


@pytest.mark.parametrize("relative", [
    "../outside.txt",
    "assets/../../outside.txt",
    "assets/%2e%2e/%2e%2e/outside.txt",
    "assets\\..\\..\\outside.txt",
    "/etc/passwd",
    "C:/Windows/win.ini",
    "assets/C:/Windows/win.ini",
    "assets/.hidden",
    "assets/%00app.js",
])
def test_static_path_resolver_refuses_escapes(tmp_path, relative):
    dist, _ = build_dist(tmp_path)
    assert resolve_static_path(dist, relative) is None
    assert resolve_static_path(dist, "assets/app.js") == (dist / "assets" / "app.js").resolve()


async def test_traversal_requests_never_read_files(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    for path in (
        "/assets/../../outside.txt",
        "/assets/%2e%2e/%2e%2e/outside.txt",
        "/assets/..%5coutside.txt",
        "/assets/C:/Windows/win.ini",
    ):
        status, body, _headers = await call_http(app, path)
        assert status == 404, path
        assert b"OUTSIDE-SECRET" not in body
    # None of those reached the API either: a static-shaped path never proxies.
    assert backend.requests == []


def test_missing_web_build_is_reported(tmp_path):
    dist, _ = build_dist(tmp_path)
    assert missing_web_build(dist) is None
    assert missing_web_build(tmp_path / "empty") is not None
    assert "npm run build:web" in missing_web_build(tmp_path / "empty")


# ---------------------------------------------------------------------------
# token auth, cookies, redirect
# ---------------------------------------------------------------------------


def test_token_surface_redirects_and_sets_httponly_cookie(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist, token=SESSION)
    client = client_for(app)

    denied = client.get("/")
    assert denied.status_code == 401
    assert "需要 Atlas Web 访问令牌" in denied.text

    minted = client.get(f"/?token={SESSION}", follow_redirects=False)
    assert minted.status_code == 302
    assert minted.headers["location"] == "/"
    cookie = minted.headers["set-cookie"]
    assert f"{SESSION_COOKIE}={SESSION}" in cookie
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    assert SESSION not in minted.headers["location"]
    assert backend.requests == []

    cookie_header = {"Cookie": f"{SESSION_COOKIE}={SESSION}"}
    page = client.get("/", headers=cookie_header)
    assert page.status_code == 200 and 'src="/web-config.js"' in page.text
    config = client.get("/web-config.js", headers=cookie_header)
    assert '"tokenRequired":true' in config.text
    assert SESSION not in config.text


def test_token_guards_api_and_web_config_but_not_same_origin_assets(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist, token=SESSION)
    client = client_for(app)
    cookie = {"Cookie": f"{SESSION_COOKIE}={SESSION}"}

    assert client.get("/api/health").status_code == 401
    assert client.get("/web-config.js").status_code == 401
    assert backend.requests == []

    allowed = client.get("/api/health", headers={**cookie, "Origin": "http://127.0.0.1:18765"})
    assert allowed.status_code == 200
    assert json.loads(allowed.text)["token"] == INTERNAL
    assert client.get("/assets/app.js", headers=cookie).status_code == 200
    assert client.get("/?token=wrong-token-value").status_code == 401


def test_token_query_is_stripped_from_redirect_query(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, _backend = make_app(dist, token=SESSION)
    client = client_for(app)
    response = client.get(f"/?token={SESSION}&tab=chats", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/?tab=chats"


# ---------------------------------------------------------------------------
# API / WebSocket delegation and token injection
# ---------------------------------------------------------------------------


def test_loopback_requests_get_the_internal_api_token(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    client = client_for(app)

    get = client.get("/api/health")
    assert get.status_code == 200
    assert json.loads(get.text)["token"] == INTERNAL

    post = client.post("/api/runs", headers={"Origin": "http://127.0.0.1:18765"})
    assert json.loads(post.text)["token"] == INTERNAL
    # localhost is a valid loopback alias for the same listener.
    localhost = client.post("/api/runs", headers={"Origin": "http://localhost:18765"})
    assert json.loads(localhost.text)["token"] == INTERNAL
    assert len(backend.requests) == 3


def test_cross_site_browser_requests_are_not_granted_the_token(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    client = client_for(app)

    evil = client.post("/api/runs", headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"})
    assert json.loads(evil.text)["token"] is None
    opaque = client.post("/api/runs", headers={"Origin": "null"})
    assert json.loads(opaque.text)["token"] is None
    # No Origin + cross-site metadata is still a browser request, not a local process.
    metadata = client.post("/api/runs", headers={"Sec-Fetch-Site": "cross-site"})
    assert json.loads(metadata.text)["token"] is None
    assert [item["token"] for item in backend.requests] == [None, None, None]


def test_lan_host_with_session_token_accepts_its_own_origin(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist, host="0.0.0.0", port=18765, token=SESSION)
    client = TestClient(app, base_url="http://192.168.1.20:18765", client=("192.168.1.20", 50000))
    headers = {"Cookie": f"{SESSION_COOKIE}={SESSION}", "Origin": "http://192.168.1.20:18765"}
    response = client.post("/api/runs", headers=headers)
    assert json.loads(response.text)["token"] == INTERNAL
    assert backend.requests[-1]["origin"] == "http://192.168.1.20:18765"
    # A different host with the same path is not this origin.
    other = client.post("/api/runs", headers={
        "Cookie": f"{SESSION_COOKIE}={SESSION}", "Origin": "http://192.168.1.21:18765",
    })
    assert json.loads(other.text)["token"] is None


def test_websocket_handshake_carries_atlas_subprotocol_token(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    client = client_for(app)
    with client.websocket_connect("/ws/chat", headers={"Origin": "http://127.0.0.1:18765"}) as websocket:
        assert json.loads(websocket.receive_text()) == {"state": "accepted"}
    recorded = backend.requests[-1]
    assert recorded["kind"] == "websocket"
    assert recorded["token"] == INTERNAL
    assert recorded["protocol"] == f"atlas, {INTERNAL}"


def test_websocket_without_session_is_closed(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, _backend = make_app(dist, token=SESSION)
    client = client_for(app)
    with pytest.raises(WebSocketDisconnect) as failure:
        with client.websocket_connect("/ws/chat") as websocket:
            websocket.receive_text()
    assert failure.value.code == 1008


def test_lifespan_is_forwarded_to_the_backend_app(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, backend = make_app(dist)
    with client_for(app):
        pass
    assert backend.started is True
    assert backend.stopped is True


# ---------------------------------------------------------------------------
# browser capabilities and guarded download
# ---------------------------------------------------------------------------


def download_headers(**extra: str) -> dict[str, str]:
    return {DOWNLOAD_HEADER: "1", **extra}


def test_capabilities_are_public_and_secret_free(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data)
    response = client_for(app).get(CAPABILITIES_PATH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["kind"] == "atlas-web-capabilities"
    assert payload["version"] == 1
    assert payload["desktop"] is False
    assert payload["origin"] == "http://127.0.0.1:18765"
    assert payload["download"] == {
        "enabled": True,
        "maxBytes": MAX_DOWNLOAD_BYTES,
        "header": DOWNLOAD_HEADER,
        "scope": "data-root",
    }
    assert payload["editorUrlTemplate"] is None
    assert response.headers["cache-control"] == "no-store"
    text = response.text
    assert INTERNAL not in text
    assert SESSION not in text
    assert str(data) not in text


def test_capabilities_require_the_session_when_a_token_is_set(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data, token=SESSION)
    client = client_for(app)
    assert client.get(CAPABILITIES_PATH).status_code == 401
    allowed = client.get(
        CAPABILITIES_PATH, headers={"Cookie": f"{SESSION_COOKIE}={SESSION}"},
    )
    assert allowed.status_code == 200
    assert allowed.json()["tokenRequired"] is True


def test_editor_template_is_validated_and_exposed(tmp_path):
    dist, _ = build_dist(tmp_path)
    app, _backend = make_app(dist, editor_url_template="vscode://file/{path}")
    assert app.editor_url_template == "vscode://file/{path}"
    payload = client_for(app).get(CAPABILITIES_PATH).json()
    assert payload["editorUrlTemplate"] == "vscode://file/{path}"
    config = client_for(app).get("/web-config.js")
    body = json.loads(config.text.split(" = ", 1)[1].strip().rstrip(";"))
    assert body["editorUrlTemplate"] == "vscode://file/{path}"

    for bad in (
        "javascript:alert({path})", "vscode://file/static", "{path}", "data:text/html,{path}",
    ):
        bad_app, _ = make_app(dist, editor_url_template=bad)
        assert bad_app.editor_url_template is None, bad


def test_editor_template_env_is_used_when_argument_is_absent(tmp_path, monkeypatch):
    dist, _ = build_dist(tmp_path)
    monkeypatch.setenv("ATLAS_WEB_EDITOR_URL", "cursor://file/{pathEncoded}")
    app, _backend = make_app(dist)
    assert app.editor_url_template == "cursor://file/{pathEncoded}"


def test_normalize_editor_template_rejects_control_characters_and_length():
    assert normalize_editor_url_template("  vscode://file/{path}  ") == "vscode://file/{path}"
    assert normalize_editor_url_template("vscode://file/{path}\n") is None
    assert normalize_editor_url_template(
        "https://editor.example/open?file={pathEncoded}",
    ) is not None
    assert normalize_editor_url_template("vscode://file/" + "x" * 600 + "/{path}") is None


async def test_download_serves_only_safe_files_inside_the_data_root(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data)

    status, body, headers = await call_http(
        app, DOWNLOAD_PATH,
        query=urlencode({"path": "artifacts/report.md"}),
        headers=download_headers(),
    )
    assert status == 200
    assert body == b"# report"
    assert headers["content-type"].startswith("application/octet-stream")
    assert headers["content-disposition"].startswith("attachment;")
    assert "report.md" in headers["content-disposition"]
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"

    absolute = data / "artifacts" / "报告 1.txt"
    status, body, headers = await call_http(
        app, DOWNLOAD_PATH,
        query=urlencode({"path": str(absolute)}),
        headers=download_headers(),
    )
    assert status == 200
    assert body.decode("utf-8") == "中文产物"
    assert quote("报告 1.txt") in headers["content-disposition"]

    nested = data / "data" / "uploads" / "pic.png"
    status, body, _headers = await call_http(
        app, DOWNLOAD_PATH,
        query=urlencode({"path": str(nested)}),
        headers=download_headers(),
    )
    assert status == 200
    assert body.startswith(b"\x89PNG")


async def test_download_refuses_traversal_sensitive_and_missing_paths(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data)
    cases = [
        "outside.txt",
        "../outside.txt",
        "artifacts/../../outside.txt",
        "artifacts/%2e%2e/%2e%2e/outside.txt",
        "config/atlas.toml",
        "engine/auth.json",
        "data/atlas.db",
        "artifacts/.hidden",
        "artifacts",
        "missing.txt",
        "\\\\server\\share\\secret.txt",
        "C:/Windows/win.ini",
        str(tmp_path / "outside.txt"),
        data / "config" / "atlas.toml",
    ]
    for raw in cases:
        status, body, _headers = await call_http(
            app, DOWNLOAD_PATH,
            query=urlencode({"path": str(raw)}),
            headers=download_headers(),
        )
        assert status in {403}, f"{raw}: {status}"
        assert b"SECRET" not in body, raw
        assert b"SQLite" not in body, raw
    assert _backend.requests == []


async def test_download_requires_confirmation_header_same_origin_and_get(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data)
    query = urlencode({"path": "artifacts/report.md"})

    status, _body, _headers = await call_http(app, DOWNLOAD_PATH, query=query)
    assert status == 403

    status, _body, _headers = await call_http(
        app, DOWNLOAD_PATH, query=query, headers={DOWNLOAD_HEADER: "0"},
    )
    assert status == 403

    status, _body, _headers = await call_http(
        app, DOWNLOAD_PATH, query=query,
        headers=download_headers(**{"Sec-Fetch-Site": "cross-site"}),
    )
    assert status == 403

    status, _body, _headers = await call_http(
        app, DOWNLOAD_PATH, query=query,
        headers=download_headers(Origin="https://evil.example"),
    )
    assert status == 403

    status, _body, headers = await call_http(
        app, DOWNLOAD_PATH, query=query, method="POST", headers=download_headers(),
    )
    assert status == 405
    assert headers["allow"] == "GET"

    status, _body, _headers = await call_http(
        app, DOWNLOAD_PATH, query="", headers=download_headers(),
    )
    assert status == 400

    status, _body, _headers = await call_http(
        app, DOWNLOAD_PATH,
        query="path=artifacts/report.md&path=artifacts/%E6%8A%A5%E5%91%8A%201.txt",
        headers=download_headers(),
    )
    assert status == 400


async def test_download_enforces_the_byte_limit_and_can_be_disabled(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    (data / "artifacts" / "large.bin").write_bytes(b"x" * 32)
    app, _backend = make_app(dist, data_root=data, max_download_bytes=8)
    status, _body, headers = await call_http(
        app, DOWNLOAD_PATH,
        query=urlencode({"path": "artifacts/large.bin"}),
        headers=download_headers(),
    )
    assert status == 413
    assert headers["x-atlas-download-limit"] == "8"
    assert _backend.requests == []

    disabled, _ = make_app(dist, data_root=data, max_download_bytes=0)
    assert disabled.capabilities()["download"]["enabled"] is False
    status, _body, _headers = await call_http(
        disabled, DOWNLOAD_PATH,
        query=urlencode({"path": "artifacts/report.md"}),
        headers=download_headers(),
    )
    assert status == 404


def test_download_requires_the_session_cookie_when_a_token_is_set(tmp_path):
    dist, _ = build_dist(tmp_path)
    data = build_data_root(tmp_path)
    app, _backend = make_app(dist, data_root=data, token=SESSION)
    client = client_for(app)
    query = urlencode({"path": "artifacts/report.md"})
    assert client.get(f"{DOWNLOAD_PATH}?{query}", headers=download_headers()).status_code == 401
    allowed = client.get(
        f"{DOWNLOAD_PATH}?{query}",
        headers=download_headers(**{"Cookie": f"{SESSION_COOKIE}={SESSION}"}),
    )
    assert allowed.status_code == 200
    assert allowed.content == b"# report"
    assert INTERNAL not in allowed.text


def test_resolve_download_path_allows_relative_and_absolute_files(tmp_path):
    data = build_data_root(tmp_path)
    relative = resolve_download_path(data, "artifacts/report.md")
    assert relative == (data / "artifacts" / "report.md").resolve()
    assert resolve_download_path(data, str(data / "data" / "uploads" / "pic.png")) is not None
    for bad in (
        "", "  ", ".", "..", "artifacts/../config/atlas.toml",
        "config/atlas.toml", "engine/auth.json", "data/atlas.db",
        "artifacts/.hidden", "artifacts", str(tmp_path / "outside.txt"),
        "file:///etc/passwd", "artifacts/report.md:secret", "//server/share/x.txt",
    ):
        assert resolve_download_path(data, bad) is None, bad


def test_resolve_download_path_refuses_symlink_escape(tmp_path):
    data = build_data_root(tmp_path)
    link = data / "artifacts" / "escape.txt"
    try:
        link.symlink_to(tmp_path / "outside.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are unavailable without elevated privileges")
    assert resolve_download_path(data, "artifacts/escape.txt") is None


# ---------------------------------------------------------------------------
# launch helpers
# ---------------------------------------------------------------------------


def test_loopback_detection_and_token_policy():
    assert is_loopback_bind("127.0.0.1")
    assert is_loopback_bind("::1")
    assert is_loopback_bind("[::1]")
    assert is_loopback_bind("localhost")
    assert not is_loopback_bind("0.0.0.0")
    assert not is_loopback_bind("192.168.1.5")

    assert resolve_web_token("127.0.0.1", None) is None
    assert resolve_web_token("localhost", None) is None
    generated = resolve_web_token("0.0.0.0", None)
    assert generated and validate_web_token(generated) == generated
    assert resolve_web_token("192.168.1.5", "custom-token-123") == "custom-token-123"
    with pytest.raises(ValueError):
        resolve_web_token("127.0.0.1", "bad token!")
    with pytest.raises(ValueError):
        validate_web_token("short")


def test_web_url_hides_the_token_in_the_query_and_handles_ipv6():
    assert build_web_url("127.0.0.1", 8765) == "http://127.0.0.1:8765/"
    url = build_web_url("127.0.0.1", 8765, "token-123456")
    assert url == "http://127.0.0.1:8765/?token=token-123456"
    assert build_web_url("::1", 8765) == "http://[::1]:8765/"
    assert build_web_url("0.0.0.0", 8765) == "http://127.0.0.1:8765/"


def test_port_probe_blocks_a_bound_port_and_accepts_a_free_one(monkeypatch):
    from atlas import web_client

    monkeypatch.setattr(web_client, "probe_port", lambda host, port: {
        "host": host, "port": port, "listening": True, "bindable": False,
        "bind_error": "in use", "pids": [4242], "atlas_pids": [4242],
    })
    with pytest.raises(WebPortInUse) as failure:
        ensure_port_free("127.0.0.1", 18765)
    assert "18765" in str(failure.value)
    assert "4242" in str(failure.value)

    monkeypatch.setattr(web_client, "probe_port", lambda host, port: {
        "host": host, "port": port, "listening": False, "bindable": True,
        "bind_error": "", "pids": [], "atlas_pids": [],
    })
    result = ensure_port_free("127.0.0.1", 18766)
    assert result["listening"] is False


def test_web_command_exposes_the_documented_flags():
    from atlas.cli import main

    result = CliRunner().invoke(main, ["web", "--help"])
    assert result.exit_code == 0, result.output
    for flag in ("--workspace", "--port", "--host", "--no-open", "--token"):
        assert flag in result.output
    assert "127.0.0.1" in result.output
