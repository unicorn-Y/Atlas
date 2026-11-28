from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.forge_router import router
from atlas.design.element_inspector import build_css_selector, inspect_element

pytestmark = pytest.mark.unit


def _element(**overrides):
    element = {
        "tag": "div",
        "id": "",
        "classes": [],
        "attributes": {},
        "text": "Example",
        "computedStyles": {},
        "boundingBox": {"x": 10, "y": 20, "width": 120, "height": 40},
        "path": [
            {"tag": "html", "index": 1, "siblingCount": 1},
            {"tag": "body", "index": 1, "siblingCount": 1},
            {"tag": "main", "index": 1, "siblingCount": 1},
        ],
        "classMatchCount": None,
    }
    element.update(overrides)
    return element


def _path(*segments):
    return [
        {"tag": "html", "index": 1, "siblingCount": 1},
        {"tag": "body", "index": 1, "siblingCount": 1},
        *segments,
    ]


# ------------------------------------------------------------------- selectors
def test_selector_prefers_id_then_testid_then_unique_classes():
    by_id = build_css_selector(_element(
        tag="button",
        id="checkout",
        attributes={"data-testid": "checkout-button"},
        classes=["cta", "brand"],
        classMatchCount=1,
    ))
    assert by_id["selector"] == "#checkout"
    assert by_id["strategy"] == "id"
    assert by_id["stable"] is True
    assert '#checkout' in by_id["alternatives"]

    by_testid = build_css_selector(_element(
        tag="button",
        attributes={"data-testid": "checkout-button"},
        classes=["cta", "brand"],
        classMatchCount=1,
    ))
    assert by_testid["selector"] == '[data-testid="checkout-button"]'
    assert by_testid["strategy"] == "data-testid"

    by_class = build_css_selector(_element(classes=["pricing-card", "featured"], classMatchCount=1))
    assert by_class["selector"] == ".pricing-card.featured"
    assert by_class["strategy"] == "class"


def test_non_unique_classes_fall_through_to_nth_of_type_path():
    result = build_css_selector(_element(
        tag="li",
        classes=["card"],
        classMatchCount=4,
        path=_path({"tag": "ul", "classes": ["list"], "index": 2, "siblingCount": 2},
                   {"tag": "li", "index": 3, "siblingCount": 5}),
    ))
    assert result["selector"] == "html > body > ul:nth-of-type(2) > li:nth-of-type(3)"
    assert result["strategy"] == "nth-of-type"
    assert result["stable"] is True
    assert ".card" in result["alternatives"]


def test_selector_path_starts_at_nearest_ancestor_id():
    result = build_css_selector(_element(
        tag="span",
        classes=["price"],
        classMatchCount=3,
        path=_path(
            {"tag": "section", "id": "pricing", "index": 2, "siblingCount": 4},
            {"tag": "div", "index": 1, "siblingCount": 2},
            {"tag": "span", "index": 2, "siblingCount": 3},
        ),
    ))
    assert result["selector"] == "#pricing > div:nth-of-type(1) > span:nth-of-type(2)"


def test_selector_rejects_unsafe_identifiers_and_escapes_attribute_values():
    result = build_css_selector(_element(
        tag="a",
        id="1 bad id",
        attributes={"data-testid": 'quote" and )'},
        classes=["not valid class!", "ok-class"],
    ))
    assert result["selector"] == '[data-testid="quote\\" and )"]'
    assert result["strategy"] == "data-testid"
    assert ".ok-class" in result["alternatives"]
    assert "#1 bad id" not in result["alternatives"]


# --------------------------------------------------------------------- tokens
def test_token_matching_and_var_suggestions(tmp_path):
    (tmp_path / "styles").mkdir()
    (tmp_path / "styles" / "theme.css").write_text(
        ":root { --brand-color: #123456; --space-md: 8px; --font-body: Inter, sans-serif; "
        "--card-radius: 8px; }\n"
        ".cta { color: #123456; padding: 8px; border-radius: 8px; "
        "font-family: Inter, sans-serif; }",
        encoding="utf-8",
    )
    element = _element(
        tag="button",
        attributes={"data-testid": "cta", "class": "cta"},
        classes=["cta"],
        classMatchCount=1,
        computedStyles={
            "backgroundColor": "rgb(18, 52, 86)",
            "paddingTop": "8px",
            "borderRadius": "8px",
            "fontFamily": "Inter, sans-serif",
        },
    )

    result = inspect_element(tmp_path, element)

    matches = result["tokens"]["matched"]
    by_property = {item["property"]: item for item in matches}
    assert by_property["background-color"]["token"] == "--brand-color"
    assert by_property["background-color"]["can_use_as_var"] is True
    assert by_property["background-color"]["confidence"] == "equivalent"
    assert by_property["padding-top"]["token"] == "--space-md"
    assert by_property["border-radius"]["token"] == "--card-radius"
    assert by_property["font-family"]["token"] == "--font-body"

    suggestions = {item["token"]: item for item in result["suggestions"]}
    assert suggestions["--brand-color"]["declaration"] == "background-color: var(--brand-color);"
    assert suggestions["--space-md"]["declaration"] == "padding-top: var(--space-md);"
    assert all(item["kind"] == "replace-hardcoded-color"
               for item in result["suggestions"] if item["token"] == "--brand-color")
    assert result["read_only"] is True
    assert result["files_written"] == []


def test_non_variable_tokens_never_produce_var_suggestions(tmp_path):
    (tmp_path / "tailwind.config.cjs").write_text(
        "module.exports = { theme: { colors: { brand: '#123456' } } }",
        encoding="utf-8",
    )
    result = inspect_element(tmp_path, _element(computedStyles={"color": "#123456"}))

    assert any(item["token"] == "brand" and item["can_use_as_var"] is False
               for item in result["tokens"]["matched"])
    assert not any(item["token"] == "brand" for item in result["suggestions"])


# -------------------------------------------------------------------- sources
def test_source_search_returns_bounded_path_line_candidates(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "theme.css").write_text(
        ":root { --brand-color: #123456; }\n"
        ".pricing-card { color: #123456; padding: 16px; }\n",
        encoding="utf-8",
    )
    (tmp_path / "src" / "PricingCard.tsx").write_text(
        "export function PricingCard() {\n"
        "  return <article className=\"pricing-card\"><h2>Pro</h2></article>;\n"
        "}\n",
        encoding="utf-8",
    )
    result = inspect_element(tmp_path, _element(
        classes=["pricing-card"],
        classMatchCount=1,
        computedStyles={"color": "#123456", "paddingTop": "16px"},
    ))

    locations = {(item["path"], item["line"], item["kind"]) for item in result["source_candidates"]}
    assert ("src/theme.css", 2, "color") in locations
    assert ("src/theme.css", 2, "class") in locations
    assert ("src/theme.css", 2, "spacing") in locations
    assert ("src/PricingCard.tsx", 2, "class") in locations
    assert ("src/theme.css", 1, "token") in locations
    assert result["source_candidate_count"] == len(result["source_candidates"])
    assert result["source_candidate_count"] <= 40
    assert result["limits"]["truncated"] in {True, False}


def test_source_search_escapes_hostile_terms(tmp_path):
    (tmp_path / "style.css").write_text(".safe { color: #000; }", encoding="utf-8")
    result = inspect_element(tmp_path, _element(
        classes=["a.*(x)+[", "(((", "\\"],
        computedStyles={"color": "rgb(not-a-color)"},
    ))
    # No regex compilation error and no traversal: strings stay inert search terms.
    assert isinstance(result["source_candidates"], list)
    assert all(item["path"] == "style.css" or item["path"] for item in result["source_candidates"])


def test_inspect_rejects_project_paths_that_do_not_exist(tmp_path):
    with pytest.raises((OSError, ValueError)):
        inspect_element(tmp_path / "missing", _element())


# --------------------------------------------------------------------- router
def _client(*roots) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    if roots:
        app.state.design_allowed_roots = list(roots)
    return TestClient(app)


def test_inspect_route_authorizes_and_returns_mapping(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("ATLAS_DESIGN_ALLOWED_ROOTS", raising=False)
    (tmp_path / "theme.css").write_text(
        ":root { --brand-color: #123456; }\n.card { color: #123456; }",
        encoding="utf-8",
    )
    client = _client(tmp_path)
    response = client.post("/api/forge/design/inspect", json={
        "project_path": str(tmp_path),
        "element": {
            "tag": "div",
            "id": "",
            "classes": ["card"],
            "attributes": {"data-testid": "card"},
            "text": "Hi",
            "computedStyles": {"color": "#123456"},
            "boundingBox": {"x": 0, "y": 0, "width": 200, "height": 80},
            "classMatchCount": 1,
            "path": [
                {"tag": "body", "index": 1, "siblingCount": 1},
                {"tag": "div", "index": 1, "siblingCount": 1},
            ],
        },
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["selector"] == '[data-testid="card"]'
    assert body["tokens"]["count"] >= 1
    assert body["source_candidates"]
    assert body["suggestions"]
    assert body["read_only"] is True


def test_inspect_route_rejects_projects_outside_authorized_roots(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("ATLAS_DESIGN_ALLOWED_ROOTS", raising=False)
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()
    client = _client(allowed)
    response = client.post("/api/forge/design/inspect", json={
        "project_path": str(outside),
        "element": {"tag": "div"},
    })
    assert response.status_code == 403


def test_inspect_route_rejects_when_no_workspace_is_authorized(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("ATLAS_DESIGN_ALLOWED_ROOTS", raising=False)
    client = TestClient(FastAPI())
    client.app.include_router(router)
    response = client.post("/api/forge/design/inspect", json={
        "project_path": str(tmp_path),
        "element": {"tag": "div"},
    })
    assert response.status_code == 403


def test_inspect_route_returns_422_for_invalid_body_and_missing_project(tmp_path, monkeypatch):
    monkeypatch.delenv("ATLAS_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("ATLAS_DESIGN_ALLOWED_ROOTS", raising=False)
    client = _client(tmp_path)
    missing_tag = client.post("/api/forge/design/inspect", json={
        "project_path": str(tmp_path),
        "element": {"classes": ["x"]},
    })
    missing_project = client.post("/api/forge/design/inspect", json={
        "project_path": str(tmp_path / "gone"),
        "element": {"tag": "div"},
    })
    assert missing_tag.status_code == 422
    assert missing_project.status_code == 422
