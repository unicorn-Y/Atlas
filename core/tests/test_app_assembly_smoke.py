"""Production router assembly smoke: real ``create_app``, no test-only FastAPI.

The earlier wiring tests asserted OpenAPI path strings or built a bare FastAPI
with one router. This one builds the actual application factory with a no-op
lifespan and exercises a few new read-only endpoints so dependency resolution,
service lookup and middleware ordering are real.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.application import create_app

pytestmark = pytest.mark.unit


@asynccontextmanager
async def _noop_lifespan(_app):
    yield


@pytest.fixture(scope="module")
def client() -> TestClient:
    app = create_app(lifespan=_noop_lifespan, services=AppServices())
    return TestClient(app)


def test_new_routes_are_in_the_real_openapi(client: TestClient) -> None:
    paths = client.app.openapi()["paths"]
    for path in (
        "/api/estop",
        "/api/moa/run",
        "/api/conversations/{conversation_id}/side-question",
        "/api/conversations/{conversation_id}/inbox",
        "/api/attachments/{sha256}",
        "/api/plugins/ui-surfaces",
        "/api/feedback/tickets",
        "/api/resources/snapshot",
        "/api/task-index/tasks",
        "/api/diagnostics/bundle",
        "/v1/chat/completions",
    ):
        assert path in paths, path


def test_read_only_new_route_resolves_with_the_real_container(client: TestClient) -> None:
    response = client.get("/api/resources/snapshot")
    assert response.status_code == 200, response.text
    assert response.json()["scope"] == "local_process_tree"


def test_plugin_surface_route_is_empty_without_a_runtime(client: TestClient) -> None:
    response = client.get("/api/plugins/ui-surfaces")
    assert response.status_code == 200
    assert response.json() == {"surfaces": []}


def test_estop_state_reads_the_process_latch(client: TestClient) -> None:
    response = client.get("/api/estop")
    assert response.status_code == 200
    assert "engaged" in response.json()