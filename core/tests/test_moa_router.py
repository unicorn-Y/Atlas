"""MoA defaults: a prompt alone resolves the configured model catalog."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.moa_router import router

pytestmark = pytest.mark.unit


class _FakeManager:
    current_model = "primary"
    model_router = object()

    def list_models(self):
        return [{"id": "primary"}, {"id": "secondary"}, {"id": "tertiary"}]


class _EmptyManager(_FakeManager):
    current_model = ""

    def list_models(self):
        return []


def _client(manager) -> TestClient:
    app = FastAPI()
    services = AppServices(model_mgr=manager)
    app.state.services = services
    app.include_router(router)
    return TestClient(app)


def test_prompt_only_resolves_proposals_and_synthesis(monkeypatch) -> None:
    calls: dict[str, object] = {}

    async def fake_run(model_router, prompt, proposals, reviewers, synthesis, *, max_parallel=4):
        calls.update(proposals=proposals, reviewers=reviewers, synthesis=synthesis, prompt=prompt)
        return {"answer": "combined", "synthesis_model": synthesis, "samples": [], "trace": {}, "usage": {}}

    monkeypatch.setattr("atlas.api.moa_router.run_moa", fake_run)
    response = _client(_FakeManager()).post("/api/moa/run", json={"prompt": "design a cache"})

    assert response.status_code == 200, response.text
    assert response.json()["answer"] == "combined"
    assert calls["proposals"] == ["primary", "secondary", "tertiary"]
    assert calls["synthesis"] == "primary"
    assert calls["reviewers"] == []


def test_no_configured_model_is_a_clear_422(monkeypatch) -> None:
    async def fake_run(*_args, **_kwargs):
        raise AssertionError("run_moa must not be called without a model")

    monkeypatch.setattr("atlas.api.moa_router.run_moa", fake_run)
    response = _client(_EmptyManager()).post("/api/moa/run", json={"prompt": "hi"})

    # An empty catalog still leaves no synthesis target.
    assert response.status_code == 422