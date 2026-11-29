"""Design page runtime and starter-template consumer contract."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.forge_router import router
from atlas.design import page_runtime


@pytest.mark.unit
def test_design_message_validation_bounds_tokens() -> None:
    assert page_runtime.validate_design_message({"type": "atlas.design.ping"}) == {
        "ok": True, "type": "atlas.design.ping",
    }
    assert page_runtime.validate_design_message({
        "type": "atlas.design.tokens", "tokens": {"--brand": "#123456", "--space": "1rem"},
    })["tokens"] == {"--brand": "#123456", "--space": "1rem"}

    bad_name = page_runtime.validate_design_message({
        "type": "atlas.design.tweak", "name": "color", "value": "red",
    })
    assert bad_name["ok"] is False
    too_many = {f"--t{index}": "1px" for index in range(page_runtime._MAX_TOKENS + 1)}
    assert page_runtime.validate_design_message({
        "type": "atlas.design.tokens", "tokens": too_many,
    })["ok"] is False
    assert page_runtime.validate_design_message({"type": "other"})["ok"] is False


@pytest.mark.unit
def test_runtime_script_contains_contract_and_no_network() -> None:
    descriptor = page_runtime.runtime_descriptor()
    script = descriptor["script"]
    assert descriptor["version"] == page_runtime.DESIGN_RUNTIME_VERSION
    assert set(descriptor["messageTypes"]) == set(page_runtime.MESSAGE_TYPES)
    for message_type in page_runtime.MESSAGE_TYPES:
        assert message_type in script
    assert "__atlasDesignRuntime" in script
    assert "setProperty" not in script  # values go through the generated :root rule
    assert "fetch(" not in script and "XMLHttpRequest" not in script
    assert "innerHTML" not in script


@pytest.mark.unit
def test_runtime_and_templates_endpoints(tmp_path) -> None:
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)

    runtime = client.get("/api/forge/design/runtime")
    assert runtime.status_code == 200
    assert runtime.json()["version"] == page_runtime.DESIGN_RUNTIME_VERSION
    assert "atlas.design.tokens" in runtime.json()["script"]

    templates = client.get("/api/forge/design/templates")
    assert templates.status_code == 200
    assert templates.json()["count"] >= 3
    assert all({"id", "name", "description"} <= set(row) for row in templates.json()["templates"])