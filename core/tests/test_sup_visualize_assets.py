"""Offline visualize assets, sandbox fallback and standalone shell."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.gen_ui_router import router
from atlas.genui.assets import (
    asset_manifest,
    asset_root,
    build_standalone_export,
    embed_vendor_scripts,
    localize_vendor_scripts,
    vendor_resources,
)
from atlas.genui.documents import assert_html_fragment, build_sandbox_document

pytestmark = pytest.mark.unit

D3_URL = "https://cdn.jsdelivr.net/npm/d3@7.9.0/dist/d3.min.js"
LUCIDE_URL = "https://unpkg.com/lucide@1.17.0/dist/umd/lucide.js"
FRAGMENT = (
    '<div id="chart"></div>'
    f'<script src="{D3_URL}"></script>'
    f'<script src="{LUCIDE_URL}"></script>'
    '<script>d3.select("#chart").text("ok");</script>'
)


def test_skill_bundles_pinned_vendor_assets() -> None:
    root = asset_root()
    assert root is not None, "the visualize skill assets must ship with Atlas"
    resources = vendor_resources()
    assert {item["package"] for item in resources.values()} == {
        "@floating-ui/core", "@floating-ui/dom", "d3", "lucide",
    }
    manifest = asset_manifest()
    assert manifest["available"] is True
    assert manifest["standaloneShell"] is True
    assert {"visualize.css", "visualize.html", "calendar.js"} <= set(manifest["assets"])
    for entry in manifest["vendor"]:
        assert (root / "vendor" / entry["file"]).is_file()
        assert entry["sha256"]


def test_sandbox_rewrites_known_cdn_scripts_to_local_data_urls() -> None:
    localized, urls = localize_vendor_scripts(FRAGMENT)
    assert sorted(urls) == sorted([D3_URL, LUCIDE_URL])
    assert "data:text/javascript;base64," in localized
    assert f'src="{D3_URL}"' not in localized
    assert f'src="{LUCIDE_URL}"' not in localized

    sandbox = build_sandbox_document(localized, title="Offline")
    assert "Content-Security-Policy" in sandbox
    assert "data:text/javascript;base64," in sandbox


def test_unknown_cdn_script_is_left_to_the_csp() -> None:
    source = '<script src="https://example.com/evil.js"></script><p>ok</p>'
    localized, urls = localize_vendor_scripts(source)
    assert urls == []
    assert localized == source


def test_calendar_element_gets_its_bundled_definition() -> None:
    sandbox = build_sandbox_document("<viz-calendar></viz-calendar>", title="Calendar")
    assert "customElements" in sandbox or "viz-calendar" in sandbox
    assert sandbox.count("viz-calendar") >= 2


def test_embed_vendor_scripts_is_strict_and_keeps_unknown_tags() -> None:
    html = f'<script src="{D3_URL}" async></script><script src="https://example.com/x.js"></script>'
    embedded = embed_vendor_scripts(html)
    assert "data:text/javascript;base64," in embedded
    assert "async" in embedded
    assert 'src="https://example.com/x.js"' in embedded


def test_standalone_export_is_self_contained() -> None:
    document = build_standalone_export(FRAGMENT, "Revenue")
    assert document.startswith("<!doctype html>")
    assert "zcode-visualization" in document
    assert "data:text/javascript;base64," in document
    live = document.split('<template id="atlas-visualize-fragment-source"')[0]
    assert 'src="https://unpkg.com' not in live
    assert 'src="https://cdn.jsdelivr.net' not in live
    # The inert source copy keeps the author's original fragment verbatim.
    assert D3_URL in document
    # The document still carries the fragment text inside the encoded iframe.
    assert "Revenue" in document


def test_visualization_artifact_uses_the_offline_shell() -> None:
    from atlas.tools.workspace_workflows import _render_chart, _render_chart_fragment

    fragment = _render_chart_fragment("bar", "Demo", [("A", 1.0), ("B", 2.0)], "desc")
    assert_html_fragment(fragment)
    page = _render_chart("bar", "Demo", [("A", 1.0), ("B", 2.0)], "desc")
    assert page.startswith("<!doctype html>")
    assert "zcode-visualization" in page
    assert fragment in page


def test_asset_api_lists_and_serves_the_shell(tmp_path: Path) -> None:
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        config = client.get("/api/gen-ui/config").json()
        assert config["offlineAssets"] is True
        listing = client.get("/api/gen-ui/assets").json()
        assert listing["available"] is True
        shell = client.get("/api/gen-ui/assets/visualize.css")
        assert shell.status_code == 200
        assert "viz" in shell.text or "--" in shell.text
        assert client.get("/api/gen-ui/assets/../manifest.json").status_code == 404