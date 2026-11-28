"""ZCode-style browser client: serve the Atlas web build and API from one origin.

``atlas serve`` exposes the API and a read-only console; it never serves the
desktop renderer. This module adds the missing surface: a small ASGI wrapper
that

* serves ``frontend/dist/web.html`` plus its hashed assets,
* hands every other request (``/api/...``, ``/ws/...``) to the normal Atlas
  ASGI app *after* proving the request came from this browser surface,
* attaches the per-launch ``X-Atlas-Api-Token`` to those requests, because
  :class:`atlas.origin_guard.OriginGuard` deliberately refuses same-origin
  browser traffic that has no token (it cannot tell it apart from a page the
  backend itself served).

Putting the static files and the API on one origin is what keeps the renderer
unchanged: ``window.location.origin`` is a valid ``apiBaseUrl``, POSTs avoid
CORS preflights, and WebSocket upgrades carry the session cookie.  Nothing here
is a general-purpose file server: only the web entry, Vite's hashed ``assets/``
and the copied ``pdfjs/`` tree are reachable, and every resolved path must stay
inside the dist directory.

Tokens: binding to a non-loopback host always mints a session token unless one
is supplied with ``--token``.  The first visit to ``/?token=...`` stores an
HttpOnly, SameSite=Strict cookie and redirects to the clean URL, so the token
does not linger in the address bar, history, or the ``Referer`` of later
requests.  Loopback binds may run without a session token (the OS is the
boundary), matching ``atlas serve``.

The browser bridge also asks this layer what it can do
(``/api/web/capabilities``) and can fetch a file the UI would otherwise "open"
(``/api/web/download``).  Download is deliberately narrow: GET only, same-origin
plus a custom confirmation header, inside the resolved Atlas data root, never a
hidden/credential/config/database path, and bounded by a byte limit.  It is a
read-only degradation for a browser that cannot launch local programs, not a
general file-server.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import webbrowser
from http.cookies import CookieError, SimpleCookie
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode

from starlette.datastructures import Headers
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from atlas.origin_guard import TOKEN_HEADER
from atlas.port_guard import describe as describe_port
from atlas.port_guard import probe as probe_port

__all__ = [
    "AtlasWebApp",
    "CAPABILITIES_PATH",
    "DEFAULT_HOST",
    "DOWNLOAD_HEADER",
    "DOWNLOAD_PATH",
    "MAX_DOWNLOAD_BYTES",
    "SESSION_COOKIE",
    "WEB_ENTRY",
    "WebPortInUse",
    "build_web_url",
    "create_web_app",
    "default_dist_dir",
    "ensure_port_free",
    "is_loopback_bind",
    "missing_web_build",
    "normalize_editor_url_template",
    "open_web_browser",
    "resolve_download_path",
    "resolve_static_path",
    "resolve_web_token",
    "validate_web_token",
]

DEFAULT_HOST = "127.0.0.1"
WEB_ENTRY = "web.html"
CONFIG_PATH = "/web-config.js"
CAPABILITIES_PATH = "/api/web/capabilities"
DOWNLOAD_PATH = "/api/web/download"
DOWNLOAD_HEADER = "x-atlas-web-download"
DOWNLOAD_HEADER_VALUE = "1"
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
SESSION_COOKIE = "atlas_web_session"
_TOKEN_HEADER_BYTES = TOKEN_HEADER.encode("ascii")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~-]{8,256}")

# Directories inside the Vite build that may be requested directly. Everything
# else (source maps, other HTML entry points, build metadata) stays private.
_STATIC_PREFIXES = ("assets/", "pdfjs/")
_ROOT_FILES = {
    WEB_ENTRY,
    "index.html",
    "favicon.ico",
    "favicon.svg",
    # PWA shell: Vite copies the manifest from public/ and the build plugin
    # emits these two root-level files. They are public by design.
    "web-manifest.json",
    "service-worker.js",
    "web-icon-512.png",
}
_CONFIG_MARKER = "<!-- atlas-web-config -->"

# Download guard. The data root also holds config/atlas.toml, engine/auth.json
# and SQLite state; those must never become browser downloads. Hidden paths and
# credential-shaped names are refused for the same reason.
_DENIED_PATH_PARTS = frozenset({"config", "engine", "node_modules"})
_DENIED_FILE_NAMES = frozenset({
    "atlas.toml", "user-settings.json", "auth.json", "credentials.json", "secrets.json",
})
_DENIED_FILE_BASES = frozenset({
    "credential", "credentials", "secret", "secrets", "auth", "token", "tokens",
    "cookie", "cookies", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
})
_DENIED_SUFFIXES = (
    ".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm",
    ".pem", ".key", ".p12", ".pfx", ".kdbx",
)
_EDITOR_TEMPLATE_SCHEMES = frozenset({
    "http", "https",
    "vscode", "vscode-insiders", "cursor", "zed", "fleet", "subl",
    "idea", "pycharm", "webstorm", "goland", "rider", "clion",
    "phpstorm", "rubymine", "datagrip",
})
_EDITOR_TEMPLATE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*)://")

_CSP = "; ".join((
    "default-src 'self'",
    "base-uri 'self'",
    "object-src 'none'",
    # Vite emits only external modules, but a few upstream panels still rely on
    # inline style attributes; scripts stay same-origin.
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob: https:",
    "media-src 'self' data: blob:",
    "font-src 'self' data:",
    "connect-src 'self' ws: wss:",
    "worker-src 'self' blob:",
    "frame-src 'self' blob: data:",
    "form-action 'self'",
    "frame-ancestors 'none'",
))

_UNAUTHORIZED_HTML = """<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>Atlas Web · 需要访问令牌</title>
<style>body{font:15px system-ui,Segoe UI,sans-serif;margin:0;background:#10141c;color:#e5e7eb}
main{max-width:640px;margin:14vh auto;padding:0 20px}h1{font-size:20px}
p{color:#a4afbd;line-height:1.65}code{background:#1b2331;border:1px solid #2a3545;border-radius:6px;
padding:2px 6px;font:13px ui-monospace,Consolas,monospace}</style>
<main><h1>需要 Atlas Web 访问令牌</h1>
<p>这个地址没有带启动时生成的 <code>?token=…</code>，也没有有效的会话 cookie。</p>
<p>回到运行 <code>atlas web</code> 的终端，复制它打印的完整网址重新打开；令牌只在本次启动内有效。</p>
</main></html>"""


class WebPortInUse(RuntimeError):
    """Raised before uvicorn binds when the web port already has a listener."""

    def __init__(self, message: str, probe: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.probe = probe or {}


# ---------------------------------------------------------------------------
# launch helpers (pure enough to test without starting a server)
# ---------------------------------------------------------------------------


def is_loopback_bind(host: str) -> bool:
    value = (host or "").strip().strip("[]").lower()
    if value in {"localhost", ""}:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def display_host(host: str) -> str:
    """The host a browser on this machine can use for the printed URL."""
    value = (host or "").strip()
    if value in {"", "0.0.0.0", "::", "[::]"}:
        return "127.0.0.1"
    return value


def _host_for_url(host: str) -> str:
    value = display_host(host)
    return f"[{value}]" if ":" in value and not value.startswith("[") else value


def build_web_url(host: str, port: int, token: str | None = None) -> str:
    base = f"http://{_host_for_url(host)}:{int(port)}/"
    if not token:
        return base
    return f"{base}?{urlencode({'token': token})}"


def validate_web_token(token: str) -> str:
    if not _TOKEN_RE.fullmatch(token or ""):
        raise ValueError(
            "Web 访问令牌必须是 8–256 个 URL 安全字符（A-Z a-z 0-9 . _ ~ -），"
            "否则无法安全地放进 URL 和 cookie。"
        )
    return token


def resolve_web_token(host: str, token: str | None) -> str | None:
    """Explicit token wins; a non-loopback bind always gets one."""
    if token:
        return validate_web_token(token)
    if is_loopback_bind(host):
        return None
    return secrets.token_urlsafe(32)


def default_dist_dir() -> Path:
    override = os.environ.get("ATLAS_WEB_DIST", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    from atlas.config import PROJECT_ROOT

    return (PROJECT_ROOT / "frontend" / "dist").resolve()


def missing_web_build(dist_dir: Path) -> str | None:
    entry = Path(dist_dir) / WEB_ENTRY
    if entry.is_file():
        return None
    return (
        f"没有找到 Web 构建产物：{entry}\n"
        "先构建前端：cd frontend && npm run build:web（或在仓库根目录：npm --prefix frontend run build:web）"
    )


def ensure_port_free(host: str, port: int) -> dict[str, Any]:
    result = probe_port(host, int(port))
    if result.get("listening"):
        raise WebPortInUse(describe_port(result), dict(result))
    return dict(result)


def open_web_browser(url: str) -> bool:
    """Best-effort; headless hosts and sandboxed sessions return False."""
    try:
        return bool(webbrowser.open(url))
    except Exception:  # noqa: BLE001 - a missing browser is not a server failure
        return False


# ---------------------------------------------------------------------------
# static path resolution
# ---------------------------------------------------------------------------


def _static_relative(path: str) -> str | None:
    """Map a request path to a dist-relative file, or None (not a static path).

    The dist is a build directory, not a document root: only the web entry,
    the hashed Vite assets and the copied pdf.js assets are addressable.
    """
    value = unquote(path or "").replace("\\", "/")
    if "\x00" in value or any(ord(char) < 32 for char in value):
        return None
    value = value.lstrip("/")
    if value in {"", "index.html", WEB_ENTRY}:
        return WEB_ENTRY
    if value.startswith(_STATIC_PREFIXES):
        return value
    if value in _ROOT_FILES:
        return value
    return None


def resolve_static_path(dist_dir: Path, relative: str) -> Path | None:
    """Resolve a dist-relative path, refusing traversal and hidden files."""
    raw = unquote(relative or "").replace("\\", "/")
    if "\x00" in raw or any(ord(char) < 32 for char in raw):
        return None
    parts = PurePosixPath(raw).parts
    if not parts or raw.startswith("/"):
        return None
    if any(part in {"", ".", ".."} or part.startswith(".") or ":" in part for part in parts):
        return None
    root = Path(dist_dir).resolve()
    candidate = root.joinpath(*parts)
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if resolved != root and root not in resolved.parents:
        return None
    return resolved if resolved.is_file() else None


# ---------------------------------------------------------------------------
# browser download guard
# ---------------------------------------------------------------------------


def _default_data_root() -> Path:
    from atlas.config import DATA_ROOT

    return Path(DATA_ROOT).expanduser().resolve()


def normalize_editor_url_template(value: str | None) -> str | None:
    """Keep only an editor URL template that cannot smuggle another scheme.

    ``{path}`` (URI path, slashes preserved) or ``{pathEncoded}`` (a single
    query-value) must be present; the scheme is restricted to editors and http(s).
    """
    text = (value or "").strip()
    if not text or len(text) > 512:
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in (value or "")):
        return None
    if "{path}" not in text and "{pathEncoded}" not in text:
        return None
    match = _EDITOR_TEMPLATE_RE.match(text)
    if match is None or match.group(1).lower() not in _EDITOR_TEMPLATE_SCHEMES:
        return None
    return text


def _is_sensitive_download(relative: Path) -> bool:
    parts = relative.parts
    if not parts:
        return True
    if any(part.startswith(".") for part in parts):
        return True
    if any(part.lower() in _DENIED_PATH_PARTS for part in parts):
        return True
    name = parts[-1]
    lowered = name.lower()
    if lowered in _DENIED_FILE_NAMES:
        return True
    if lowered.endswith(_DENIED_SUFFIXES):
        return True
    return lowered.split(".", 1)[0] in _DENIED_FILE_BASES


def resolve_download_path(data_root: Path | str, raw: str) -> Path | None:
    """Resolve a requested download to a regular file inside *data_root*.

    Applies the same traversal rules as static serving plus a deny-list for
    credential/config/database paths that also live under the data root.
    Returns ``None`` for every refusal so callers do not leak existence.
    """
    value = (raw or "").strip()
    if not value or "\x00" in value or any(ord(char) < 32 for char in value):
        return None
    # UNC shares would make ``resolve`` touch the network; never serve them.
    if value.startswith("\\\\") or value.startswith("//"):
        return None
    # Reject URLs, device namespaces and NTFS alternate data streams, while
    # still allowing a Windows drive prefix (``C:\...``).
    if ":" in value and not re.match(r"^[A-Za-z]:[\\/]", value):
        return None
    root = Path(data_root).expanduser().resolve()
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        relative = resolved.relative_to(root)
    except ValueError:
        return None
    if _is_sensitive_download(relative):
        return None
    return resolved if resolved.is_file() else None


def _content_disposition(filename: str) -> str:
    ascii_name = "".join(
        char for char in filename if 32 <= ord(char) < 127 and char not in {'"', "\\"}
    ) or "download"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename, safe='')}"


# ---------------------------------------------------------------------------
# ASGI app
# ---------------------------------------------------------------------------


class AtlasWebApp:
    """Serve the web build and delegate everything else to the Atlas API app."""

    def __init__(
        self,
        api_app: ASGIApp,
        *,
        dist_dir: Path,
        host: str = DEFAULT_HOST,
        port: int,
        token: str | None = None,
        workspace: str | Path | None = None,
        api_token: str | None = None,
        data_root: str | Path | None = None,
        max_download_bytes: int = MAX_DOWNLOAD_BYTES,
        editor_url_template: str | None = None,
    ) -> None:
        self.api_app = api_app
        self.dist_dir = Path(dist_dir).resolve()
        self.host = host
        self.port = int(port)
        self.token = validate_web_token(token) if token else None
        self.workspace = (
            str(Path(workspace).expanduser().resolve()) if workspace is not None else None
        )
        self.api_token = api_token or os.environ.get("ATLAS_API_TOKEN") or secrets.token_urlsafe(32)
        try:
            self._api_token_bytes = self.api_token.encode("ascii")
        except UnicodeEncodeError as exc:
            raise ValueError("ATLAS_API_TOKEN must be ASCII for the request header") from exc
        if any(ord(char) < 33 or ord(char) == 127 for char in self.api_token):
            raise ValueError("ATLAS_API_TOKEN must not contain whitespace or control characters")
        self.origins = _allowed_origins(host, self.port)
        self.display_host = display_host(host)
        self.origin = f"http://{_host_for_url(host)}:{self.port}"
        self.url = build_web_url(host, self.port, self.token)
        self.token_required = self.token is not None
        self.data_root = (
            Path(data_root).expanduser().resolve()
            if data_root is not None
            else _default_data_root()
        )
        self.max_download_bytes = max(0, int(max_download_bytes))
        self.download_enabled = self.max_download_bytes > 0 and self.data_root.is_dir()
        requested_template = (
            editor_url_template
            if editor_url_template is not None
            else os.environ.get("ATLAS_WEB_EDITOR_URL")
        )
        self.editor_url_template = normalize_editor_url_template(requested_template)

    # -- capabilities -------------------------------------------------------

    def capabilities(self) -> dict[str, Any]:
        """Public, secret-free description of what this server can do for the page.

        The browser probe supplies the client half (clipboard/display/notification
        availability); this payload only describes server-side support.  It never
        contains the session token, the internal API token, or an absolute data
        root path.
        """
        return {
            "kind": "atlas-web-capabilities",
            "version": 1,
            "desktop": False,
            "origin": self.origin,
            "workspace": self.workspace,
            "tokenRequired": self.token_required,
            "download": {
                "enabled": self.download_enabled,
                "maxBytes": self.max_download_bytes,
                "header": DOWNLOAD_HEADER,
                "scope": "data-root",
            },
            "editorUrlTemplate": self.editor_url_template,
            "pwa": {
                "manifest": "/web-manifest.json",
                "serviceWorker": "/service-worker.js",
            },
        }

    # -- ASGI entry ---------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            # The wrapped FastAPI app owns startup/shutdown; our static layer has
            # no state to initialize.
            await self.api_app(scope, receive, send)
            return
        if kind == "http":
            await self._handle_http(scope, receive, send)
            return
        if kind == "websocket":
            await self._handle_websocket(scope, receive, send)
            return
        await self.api_app(scope, receive, send)

    # -- auth ---------------------------------------------------------------

    def _cookie_token(self, headers: Headers) -> str | None:
        raw = headers.get("cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None

    def _query_token(self, scope: Scope) -> str | None:
        values = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        candidates = values.get("token") or []
        return candidates[0] if candidates else None

    @staticmethod
    def _matches(expected: str | None, supplied: str | None) -> bool:
        if not expected or not supplied:
            return False
        try:
            return secrets.compare_digest(expected, supplied)
        except TypeError:
            return False

    def _authorized(self, scope: Scope, headers: Headers) -> bool:
        if self.token is None:
            return True
        return self._matches(self.token, self._cookie_token(headers)) or self._matches(
            self.token, self._query_token(scope)
        )

    def _same_origin(self, scope: Scope, headers: Headers) -> bool:
        """True when the browser request comes from *this* web surface.

        ``Sec-Fetch-Site`` is browser-controlled metadata, not something a local
        process sends; a cross-site page can never borrow it. When a session
        token is in play, a same-origin check against the Host header is enough
        for LAN addresses the process cannot predict at launch time.
        """
        fetch_site = headers.get("sec-fetch-site")
        if fetch_site in {"cross-site", "same-site"}:
            return False
        origin = headers.get("origin")
        if origin is None:
            # Non-browser local client, or a same-origin safe GET (browsers omit
            # Origin there). The API token we attach is still only minted for
            # callers that passed the static/auth gate above.
            return True
        if origin == "null":
            return False
        if origin.rstrip("/") in self.origins:
            return True
        host_header = headers.get("host")
        scheme = str(scope.get("scheme") or "http")
        if host_header and origin.rstrip("/") == f"{scheme}://{host_header}".rstrip("/"):
            # Only trusted when the request also proved the session token; a
            # DNS-rebound page cannot obtain this cookie.
            return self.token is not None and self._matches(self.token, self._cookie_token(headers))
        return False

    # -- HTTP ---------------------------------------------------------------

    async def _handle_http(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = str(scope.get("path") or "/")
        headers = Headers(scope=scope)

        if not self._authorized(scope, headers):
            await self._unauthorized(scope, headers, send)
            return

        if path == CAPABILITIES_PATH:
            await self._serve_capabilities(scope, send)
            return
        if path == DOWNLOAD_PATH:
            await self._serve_download(scope, headers, send)
            return

        relative = _static_relative(path)
        if relative is not None:
            file = resolve_static_path(self.dist_dir, relative)
            if file is None:
                await _plain(scope, send, 404, "Static asset was not found")
                return
            if relative == WEB_ENTRY and self._query_token(scope) is not None:
                await self._redirect_with_cookie(scope, send)
                return
            await self._serve_static(file, scope, send, entry=relative == WEB_ENTRY)
            return

        if path == CONFIG_PATH:
            await self._serve_config(scope, send)
            return

        await self._delegate(scope, receive, send, inject=self._same_origin(scope, headers))

    async def _unauthorized(self, scope: Scope, headers: Headers, send: Send) -> None:
        wants_json = str(scope.get("path") or "").startswith("/api/") or "application/json" in (
            headers.get("accept") or ""
        )
        if wants_json:
            response: Response = JSONResponse(
                {"detail": "Atlas Web 会话未授权；请使用 `atlas web` 打印的带 token 的网址打开"},
                status_code=401,
            )
        else:
            response = HTMLResponse(
                _UNAUTHORIZED_HTML,
                status_code=401,
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
        await response(scope, await _empty_receive(scope), send)

    async def _redirect_with_cookie(self, scope: Scope, send: Send) -> None:
        pairs = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        kept = [(key, value) for key, value in pairs if key != "token"]
        location = str(scope.get("path") or "/")
        if kept:
            location = f"{location}?{urlencode(kept)}"
        response = RedirectResponse(location, status_code=302)
        max_age = 30 * 24 * 60 * 60
        response.headers.append(
            "set-cookie",
            f"{SESSION_COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}",
        )
        response.headers["cache-control"] = "no-store"
        await response(scope, await _empty_receive(scope), send)

    async def _serve_static(self, file: Path, scope: Scope, send: Send, *, entry: bool) -> None:
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "X-Frame-Options": "DENY",
        }
        if entry:
            headers["Cache-Control"] = "no-store"
            headers["Content-Security-Policy"] = _CSP
        elif file.name in {"service-worker.js", "web-manifest.json"}:
            # The worker/manifest must revalidate so updates and a changed icon
            # are picked up; hashed assets remain immutable.
            headers["Cache-Control"] = "no-cache"
        elif "/assets/" in str(file).replace("\\", "/"):
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            headers["Cache-Control"] = "public, max-age=3600"
        media_type = _media_type(file)
        if entry:
            html = file.read_text(encoding="utf-8", errors="replace")
            if _CONFIG_MARKER in html:
                html = html.replace(
                    _CONFIG_MARKER, '<script src="/web-config.js"></script>', 1,
                )
            elif "</head>" in html:
                html = html.replace(
                    "</head>", '<script src="/web-config.js"></script></head>', 1,
                )
            else:
                html = f'<script src="/web-config.js"></script>{html}'
            response: Response = HTMLResponse(html, headers=headers)
        else:
            response = FileResponse(file, headers=headers, media_type=media_type)
        await _send_streaming(scope, send, response)

    async def _serve_config(self, scope: Scope, send: Send) -> None:
        payload = {
            "origin": self.origin,
            "workspace": self.workspace,
            "tokenRequired": self.token_required,
            "desktop": False,
            "editorUrlTemplate": self.editor_url_template,
        }
        body = "window.__ATLAS_WEB__ = " + json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"),
        ).replace("</", "<\\/") + ";\n"
        response = Response(
            body,
            media_type="application/javascript; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'",
            },
        )
        await response(scope, await _empty_receive(scope), send)

    async def _serve_capabilities(self, scope: Scope, send: Send) -> None:
        if scope.get("method") != "GET":
            await _plain(scope, send, 405, "只支持 GET", headers={"allow": "GET"})
            return
        response = JSONResponse(
            self.capabilities(),
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": "default-src 'none'",
            },
        )
        await response(scope, await _empty_receive(scope), send)

    async def _serve_download(self, scope: Scope, headers: Headers, send: Send) -> None:
        """Read-only download of a non-sensitive file inside the Atlas data root.

        Four independent gates: session auth (already checked by ``_handle_http``),
        same-origin browser metadata, an explicit confirmation header that a
        cross-site form cannot set, and the path/deny/size checks below.
        """
        if scope.get("method") != "GET":
            await _plain(scope, send, 405, "只支持 GET 下载", headers={"allow": "GET"})
            return
        if headers.get(DOWNLOAD_HEADER) != DOWNLOAD_HEADER_VALUE:
            await _plain(scope, send, 403, "缺少浏览器下载确认请求头。")
            return
        if not self._same_origin(scope, headers):
            await _plain(scope, send, 403, "跨站请求不能下载 Atlas 文件。")
            return
        if not self.download_enabled:
            await _plain(scope, send, 404, "浏览器下载未启用。")
            return
        values = parse_qs(
            scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True,
        ).get("path") or []
        if len(values) != 1 or not str(values[0]).strip():
            await _plain(scope, send, 400, "必须提供且只能提供一个 path 参数。")
            return
        file = resolve_download_path(self.data_root, str(values[0]))
        if file is None:
            # One message for traversal, sensitive paths, missing files and
            # directories alike: no filesystem oracle for the browser.
            await _plain(scope, send, 403, "只允许下载 Atlas 数据目录内的非敏感普通文件。")
            return
        try:
            size = file.stat().st_size
        except OSError:
            await _plain(scope, send, 404, "文件不可读。")
            return
        if size > self.max_download_bytes:
            await _plain(
                scope, send, 413,
                f"文件超过浏览器下载上限（{self.max_download_bytes} 字节）。",
                headers={"x-atlas-download-limit": str(self.max_download_bytes)},
            )
            return
        response = FileResponse(
            file,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": _content_disposition(file.name),
                "Content-Type": "application/octet-stream",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'",
            },
        )
        await _send_streaming(scope, send, response)

    async def _delegate(self, scope: Scope, receive: Receive, send: Send, *, inject: bool) -> None:
        if not inject:
            await self.api_app(scope, receive, send)
            return
        headers = [
            (name, value)
            for name, value in scope.get("headers", [])
            if name.lower() not in {_TOKEN_HEADER_BYTES, b"sec-websocket-protocol"}
        ]
        headers.append((_TOKEN_HEADER_BYTES, self._api_token_bytes))
        delegated = dict(scope)
        delegated["headers"] = headers
        await self.api_app(delegated, receive, send)

    # -- WebSocket ----------------------------------------------------------

    async def _handle_websocket(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = Headers(scope=scope)
        if not self._authorized(scope, headers):
            await receive()  # websocket.connect
            await send({"type": "websocket.close", "code": 1008, "reason": "Atlas Web session required"})
            return
        if not self._same_origin(scope, headers):
            # Let OriginGuard say no in the normal way (a browser WebSocket is
            # always an Origin-bearing request).
            await self.api_app(scope, receive, send)
            return
        headers_list = [
            (name, value)
            for name, value in scope.get("headers", [])
            if name.lower() not in {_TOKEN_HEADER_BYTES, b"sec-websocket-protocol"}
        ]
        # OriginGuard accepts ``atlas, <token>`` as the WebSocket credential when
        # a browser cannot set headers on the handshake.
        headers_list.append((b"sec-websocket-protocol", b"atlas, " + self._api_token_bytes))
        headers_list.append((_TOKEN_HEADER_BYTES, self._api_token_bytes))
        delegated = dict(scope)
        delegated["headers"] = headers_list
        await self.api_app(delegated, receive, send)


def _allowed_origins(host: str, port: int) -> set[str]:
    hosts = {host}
    if is_loopback_bind(host) or host in {"0.0.0.0", "::", "[::]", ""}:
        hosts.update({"127.0.0.1", "localhost", "::1"})
    origins: set[str] = set()
    for item in hosts:
        value = item.strip().strip("[]")
        if not value:
            continue
        # IPv6 literals need brackets in an Origin header.
        rendered = f"[{value}]" if ":" in value else value
        origins.add(f"http://{rendered}:{int(port)}")
    return origins


def _media_type(path: Path) -> str | None:
    overrides = {
        ".js": "text/javascript; charset=utf-8",
        ".mjs": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".json": "application/json",
        ".map": "application/json",
        ".svg": "image/svg+xml",
        ".wasm": "application/wasm",
        ".woff2": "font/woff2",
        ".woff": "font/woff",
        ".ttf": "font/ttf",
    }
    return overrides.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0]


async def _empty_receive(scope: Scope) -> Any:
    """Responses only need ``receive`` for disconnect bookkeeping."""
    if scope["type"] == "http":
        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b"", "more_body": False}
        return receive

    async def receive() -> dict[str, Any]:  # pragma: no cover - Response on ws is unused
        return {"type": "websocket.disconnect"}
    return receive


async def _send_streaming(scope: Scope, send: Send, response: Response) -> None:
    """Send a streaming response and wait for its final body chunk.

    ``FileResponse`` streams in a task group and waits for ``http.disconnect``;
    returning before the final chunk would truncate the file (or hang TestClient).
    """
    finished = asyncio.Event()

    async def tracked_send(message: dict[str, Any]) -> None:
        await send(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            finished.set()

    async def receive() -> dict[str, Any]:
        await finished.wait()
        return {"type": "http.disconnect"}

    await response(scope, receive, tracked_send)


async def _plain(
    scope: Scope,
    send: Send,
    status: int,
    detail: str,
    headers: dict[str, str] | None = None,
) -> None:
    response = JSONResponse({"detail": detail}, status_code=status, headers=headers)
    await response(scope, await _empty_receive(scope), send)


def create_web_app(
    api_app: ASGIApp,
    *,
    dist_dir: Path | None = None,
    host: str = DEFAULT_HOST,
    port: int,
    token: str | None = None,
    workspace: str | Path | None = None,
    api_token: str | None = None,
    data_root: str | Path | None = None,
    max_download_bytes: int = MAX_DOWNLOAD_BYTES,
    editor_url_template: str | None = None,
) -> AtlasWebApp:
    return AtlasWebApp(
        api_app,
        dist_dir=dist_dir or default_dist_dir(),
        host=host,
        port=port,
        token=token,
        workspace=workspace,
        api_token=api_token,
        data_root=data_root,
        max_download_bytes=max_download_bytes,
        editor_url_template=editor_url_template,
    )
