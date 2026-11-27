from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.forge_router import router
from atlas.design.audit import audit_project
from atlas.design.tokens_importer import import_design_tokens

pytestmark = pytest.mark.unit


def test_importer_extracts_css_variables_tailwind_and_json_tokens(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "theme.css").write_text(
        ":root { --brand-color: #123456; --font-body: Inter, sans-serif; --space-page: 1.5rem; --radius-card: 8px; }",
        encoding="utf-8",
    )
    (tmp_path / "tailwind.config.cjs").write_text(
        "module.exports = { theme: { extend: { colors: { ocean: '#123456', dynamic: getColor() }, fontFamily: { display: ['Inter', 'sans-serif'] }, spacing: { page: '1.5rem' }, borderRadius: { card: '8px' } } } }",
        encoding="utf-8",
    )
    (tmp_path / "tokens.json").write_text(json.dumps({"color": {"brand": {"value": "#abcdef"}}, "radius": {"small": {"value": "4px"}}}), encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "hidden.css").write_text(":root { --secret: #fff; }", encoding="utf-8")

    result = import_design_tokens(tmp_path)

    assert result["files_scanned"] == 3
    assert "src/theme.css" in result["sources"]
    assert "node_modules/hidden.css" not in result["sources"]
    assert result["design_tokens"]["colors"]["brand-color"][0]["value"] == "#123456"
    assert result["design_tokens"]["typography"]["font-body"]
    assert result["design_tokens"]["spacing"]["space-page"]
    assert result["design_tokens"]["radii"]["radius-card"]
    assert any("dynamic" in row["value"] for row in result["skipped_dynamic_values"])


def test_importer_rejects_paths_that_escape_project(tmp_path):
    outside = tmp_path.parent / "outside.css"
    outside.write_text(":root { --secret: red; }", encoding="utf-8")
    with pytest.raises(ValueError, match="escapes"):
        import_design_tokens(tmp_path, ["../outside.css"])


def test_audit_reports_contrast_duplicates_alt_labels_and_missing_breakpoints(tmp_path):
    (tmp_path / "styles.css").write_text(
        ".low { color: #777; background: #888; }\n.a { color: #123456; }\n.b { border-color: #123456; }\n.c { background-color: #123456; }",
        encoding="utf-8",
    )
    (tmp_path / "index.html").write_text(
        '<img src="hero.png"><input type="text"><label for="email">Email</label><input id="email">',
        encoding="utf-8",
    )

    result = audit_project(tmp_path)
    rules = [issue["rule"] for issue in result["issues"]]

    assert "contrast-risk" in rules
    assert "repeated-hardcoded-color" in rules
    assert "missing-alt" in rules
    assert "missing-label" in rules
    assert "missing-responsive-breakpoint" in rules


def test_design_routes_expose_templates_import_and_audit(tmp_path):
    (tmp_path / "index.html").write_text('<img src="x.png">', encoding="utf-8")
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    templates = client.get("/api/forge/design/templates")
    imported = client.post("/api/forge/design/import", json={"project_path": str(tmp_path)})
    audit = client.post("/api/forge/design/audit", json={"project_path": str(tmp_path)})

    assert templates.status_code == 200
    assert templates.json()["count"] >= 3
    assert imported.status_code == 200
    assert "design_tokens" in imported.json()
    assert audit.status_code == 200
    assert any(issue["rule"] == "missing-alt" for issue in audit.json()["issues"])


def test_design_routes_return_400_for_invalid_project(tmp_path):
    app = FastAPI()
    app.include_router(router)
    response = TestClient(app).post("/api/forge/design/audit", json={"project_path": str(tmp_path / "missing")})
    assert response.status_code == 400
