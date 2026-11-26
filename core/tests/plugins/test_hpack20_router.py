"""HPACK-20: provider-kind routes and plugin storage route (direct handler calls)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from atlas.api import plugins_router
from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.plugins import storage
from atlas.plugins.provider_kinds import ProviderKindError


class _FakeRuntime:
    """Real behaviour for the two provider methods and plugin discovery."""

    def __init__(self) -> None:
        self.switches: list[tuple[str, str]] = []
        self.snapshot = {
            "kinds": [{
                "kind": "web",
                "label": "网页搜索",
                "contract": "register_web_search_provider",
                "builtin": "builtin",
                "active": "builtin",
                "contributions": [],
            }],
            "invalid": [],
        }

    def provider_kinds_snapshot(self) -> dict:
        return self.snapshot

    def set_provider_active(self, kind: str, provider_id: str) -> dict:
        self.switches.append((kind, provider_id))
        if provider_id == "missing":
            raise ProviderKindError("provider 'missing' is not installed")
        return {
            "kind": kind,
            "provider": provider_id,
            "previous": "builtin",
            "withdrawn_skills": ["web.search"],
            "state": "switched",
        }

    def discover(self) -> list[dict]:
        return [{"name": "demo"}, {"name": "other"}]


class _FakeServer:
    def __init__(self) -> None:
        self.reloads = 0

    async def _reload_extensions(self) -> dict:
        self.reloads += 1
        return {"ok": True}


@pytest.fixture
def wired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runtime = _FakeRuntime()
    server = _FakeServer()
    monkeypatch.setattr(plugins_router, "_server", lambda: server)
    data_root = tmp_path / "plugin-data"
    monkeypatch.setattr(storage, "_default_data_root", lambda: data_root)
    return AppServices(plugin_runtime=runtime), runtime, server, data_root


@pytest.mark.unit
async def test_list_provider_kinds_returns_snapshot(wired) -> None:
    services, runtime, _server, _data_root = wired
    result = await plugins_router.list_provider_kinds(services)
    assert result == runtime.snapshot


@pytest.mark.unit
async def test_list_provider_kinds_503_without_runtime(wired) -> None:
    _services, _runtime, _server, _data_root = wired
    with pytest.raises(HTTPException) as excinfo:
        await plugins_router.list_provider_kinds(AppServices())
    assert excinfo.value.status_code == 503


@pytest.mark.unit
async def test_switch_provider_kind_persists_and_reloads(wired) -> None:
    services, runtime, server, _data_root = wired
    result = await plugins_router.switch_provider_kind(
        "web", services, plugins_router.ProviderKindSwitchBody(provider="searx"),
    )
    assert runtime.switches == [("web", "searx")]
    assert result["state"] == "switched"
    assert result["withdrawn_skills"] == ["web.search"]
    assert result["report"] == {"ok": True}
    assert server.reloads == 1


@pytest.mark.unit
async def test_switch_provider_kind_invalid_provider_is_422(wired) -> None:
    services, runtime, server, _data_root = wired
    with pytest.raises(HTTPException) as excinfo:
        await plugins_router.switch_provider_kind(
            "web", services, plugins_router.ProviderKindSwitchBody(provider="missing"),
        )
    assert excinfo.value.status_code == 422
    assert "missing" in str(excinfo.value.detail)
    assert server.reloads == 0
    assert runtime.switches == [("web", "missing")]


@pytest.mark.unit
async def test_switch_provider_kind_empty_body_is_rejected(wired) -> None:
    _services, _runtime, _server, _data_root = wired
    with pytest.raises(ValidationError):
        plugins_router.ProviderKindSwitchBody(provider="")


@pytest.mark.unit
async def test_storage_route_reports_real_usage(wired) -> None:
    services, _runtime, _server, data_root = wired
    directory = data_root / "demo"
    directory.mkdir(parents=True)
    (directory / "state.json").write_text("payload", encoding="utf-8")

    result = await plugins_router.plugin_storage("demo", services)
    assert result["name"] == "demo"
    assert result["exists"] is True
    assert result["files"] == 1
    assert result["bytes"] == len("payload")
    assert result["path"] == str(directory.resolve())
    assert json.dumps(result)


@pytest.mark.unit
async def test_storage_route_rejects_invalid_name(wired) -> None:
    services, _runtime, _server, _data_root = wired
    for name in ("..", "a/b", "CON"):
        with pytest.raises(HTTPException) as excinfo:
            await plugins_router.plugin_storage(name, services)
        assert excinfo.value.status_code == 400


@pytest.mark.unit
async def test_storage_route_404_for_unknown_plugin(wired) -> None:
    services, _runtime, _server, _data_root = wired
    with pytest.raises(HTTPException) as excinfo:
        await plugins_router.plugin_storage("ghost", services)
    assert excinfo.value.status_code == 404


@pytest.mark.unit
async def test_storage_route_503_without_runtime(wired) -> None:
    _services, _runtime, _server, _data_root = wired
    with pytest.raises(HTTPException) as excinfo:
        await plugins_router.plugin_storage("demo", AppServices())
    assert excinfo.value.status_code == 503


@pytest.mark.unit
def test_static_provider_kind_route_precedes_parameterized_routes() -> None:
    paths = [route.path for route in plugins_router.router.routes]
    static_index = paths.index("/api/plugins/provider-kinds")
    first_parameterized = min(
        index for index, path in enumerate(paths)
        if path.startswith("/api/plugins/{name}")
    )
    assert static_index < first_parameterized


@pytest.mark.unit
def test_provider_kind_route_dispatches_over_http(wired) -> None:
    services, runtime, server, _data_root = wired
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_router.router)
    client = TestClient(app)

    listed = client.get("/api/plugins/provider-kinds")
    assert listed.status_code == 200
    assert listed.json() == runtime.snapshot

    switched = client.put(
        "/api/plugins/provider-kinds/web", json={"provider": "searx"},
    )
    assert switched.status_code == 200
    assert switched.json()["provider"] == "searx"
    assert switched.json()["report"] == {"ok": True}
    assert server.reloads == 1

    rejected = client.put(
        "/api/plugins/provider-kinds/web", json={"provider": "missing"},
    )
    assert rejected.status_code == 422

    storage_response = client.get("/api/plugins/demo/storage")
    assert storage_response.status_code == 200
    assert storage_response.json()["exists"] is False


@pytest.mark.unit
def test_provider_kind_route_rejects_invalid_kind_over_http(wired) -> None:
    services, runtime, server, _data_root = wired

    def invalid_kind(kind: str, provider_id: str) -> dict:
        raise ProviderKindError(f"unknown provider kind: {kind!r}")

    runtime.set_provider_active = invalid_kind  # type: ignore[method-assign]
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_router.router)
    response = TestClient(app).put(
        "/api/plugins/provider-kinds/quantum", json={"provider": "x"},
    )
    assert response.status_code == 422
    assert server.reloads == 0
