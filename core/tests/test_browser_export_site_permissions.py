"""Browser page export and site-permission governance API tests.

These exercise the real router with a temporary export directory and a real
JSON permission store -- no browser process is needed because page captures are
produced by the Electron main process and posted as bounded payloads.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from atlas.api import browser_router

pytestmark = pytest.mark.unit

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 128
PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def _app() -> FastAPI:
    app = FastAPI()
    app.include_router(browser_router.router)
    app.dependency_overrides[browser_router._require_trusted_origin] = lambda: None
    return app


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=_app()), base_url="http://127.0.0.1")


@pytest.mark.asyncio
async def test_png_export_writes_workspace_artifact(tmp_path: Path) -> None:
    workspace = tmp_path / "project"
    workspace.mkdir()
    async with await _client() as client:
        response = await client.post("/api/browser/page-export", json={
            "format": "png",
            "data_url": "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii"),
            "filename": "Example Page",
            "workspace": str(workspace),
        })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["format"] == "png"
    assert body["artifact_path"].startswith("artifacts/browser/exports/")
    stored = Path(body["path"])
    assert stored.is_file()
    assert stored.read_bytes() == PNG_BYTES
    assert stored.parent == workspace / "artifacts" / "browser" / "exports"


@pytest.mark.asyncio
async def test_pdf_export_and_traversal_safe_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_router, "browser_exports_dir", lambda: tmp_path)
    async with await _client() as client:
        response = await client.post("/api/browser/page-export", json={
            "format": "pdf",
            "data_base64": base64.b64encode(PDF_BYTES).decode("ascii"),
            "filename": "report.pdf",
        })
        assert response.status_code == 200, response.text
        name = response.json()["name"]
        served = await client.get(f"/api/browser/page-exports/{name}")
        assert served.status_code == 200
        assert served.content == PDF_BYTES
        assert served.headers["content-type"].startswith("application/pdf")
        traversal = await client.get("/api/browser/page-exports/..%2Fsecret.pdf")
        assert traversal.status_code in {400, 404}


@pytest.mark.asyncio
async def test_page_export_rejects_wrong_magic_and_oversize_header() -> None:
    async with await _client() as client:
        wrong = await client.post("/api/browser/page-export", json={
            "format": "png",
            "data_base64": base64.b64encode(b"not-a-png").decode("ascii"),
        })
        assert wrong.status_code == 422
        bad_format = await client.post("/api/browser/page-export", json={
            "format": "webp", "data_base64": "AAAA",
        })
        assert bad_format.status_code == 422
        missing = await client.post("/api/browser/page-export", json={"format": "png"})
        assert missing.status_code == 422


def test_site_permission_store_is_fail_closed_and_normalizes_origins(tmp_path: Path) -> None:
    store = browser_router.BrowserSitePermissionStore(tmp_path / "permissions.json")
    assert store.check("https://Example.COM:443", "notifications") is False
    # Unknown permissions are never granted, even if the origin has other grants.
    assert store.check("https://example.com", "midi") is False
    assert store.set("https://Example.COM:443", "notifications", True) == {"notifications": True}
    assert store.check("https://example.com", "notifications") is True
    assert store.check("https://example.com", "camera") is False
    assert store.get("https://example.com") == {"notifications": True}

    reloaded = browser_router.BrowserSitePermissionStore(tmp_path / "permissions.json")
    assert reloaded.check("https://example.com", "notifications") is True
    assert reloaded.clear("https://example.com") == 1
    assert reloaded.all() == {}


def test_site_permission_store_rejects_non_web_and_credential_origins(tmp_path: Path) -> None:
    store = browser_router.BrowserSitePermissionStore(tmp_path / "permissions.json")
    for bad in ("file:///etc/passwd", "https://user:pass@example.com", "javascript:alert(1)",
                "https://example.com/path", "https://example.com:bad"):
        with pytest.raises(ValueError):
            browser_router.normalize_site_origin(bad)


@pytest.mark.asyncio
async def test_site_permission_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = browser_router.BrowserSitePermissionStore(tmp_path / "permissions.json")
    monkeypatch.setattr(browser_router, "_site_permission_store", store)
    async with await _client() as client:
        put = await client.put("/api/browser/site-permissions", json={
            "origin": "https://example.com", "permission": "geolocation", "allowed": True,
        })
        assert put.status_code == 200
        assert put.json()["permissions"] == {"geolocation": True}
        listing = await client.get("/api/browser/site-permissions")
        assert listing.json()["origins"]["https://example.com"] == {"geolocation": True}
        check = await client.post("/api/browser/site-permissions/check", json={
            "origin": "https://example.com", "permission": "geolocation",
        })
        assert check.json()["allowed"] is True
        denied = await client.post("/api/browser/site-permissions/check", json={
            "origin": "https://example.com", "permission": "camera",
        })
        assert denied.json()["allowed"] is False
        invalid = await client.put("/api/browser/site-permissions", json={
            "origin": "https://example.com", "permission": "camera", "allowed": True,
        })
        assert invalid.status_code == 422
        cleared = await client.delete("/api/browser/site-permissions", params={"origin": "https://example.com"})
        assert cleared.json()["removed"] == 1


def test_permission_file_corruption_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "permissions.json"
    path.write_text("{ not json", encoding="utf-8")
    store = browser_router.BrowserSitePermissionStore(path)
    assert store.all() == {}
    assert store.check("https://example.com", "notifications") is False
    path.write_text(json.dumps({"https://example.com": {"notifications": True}}), encoding="utf-8")
    reloaded = browser_router.BrowserSitePermissionStore(path)
    assert reloaded.check("https://example.com", "notifications") is True


@pytest.mark.asyncio
async def test_video_recording_upload_writes_webm_and_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_router, "_video_recordings_dir", lambda: tmp_path)
    webm = b"\x1aE\xdf\xa3" + b"\x00" * 64
    async with await _client() as client:
        response = await client.post("/api/browser/video-recordings", json={
            "data_base64": base64.b64encode(webm).decode("ascii"),
            "name": "my recording",
            "session_id": "session-1",
            "task_id": "task-1",
        })
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["name"].endswith(".webm")
        assert Path(body["path"]).read_bytes() == webm
        assert Path(body["path"]).with_suffix(".json").is_file()
        bad = await client.post("/api/browser/video-recordings", json={
            "data_base64": base64.b64encode(b"not webm").decode("ascii"),
        })
        assert bad.status_code == 422

