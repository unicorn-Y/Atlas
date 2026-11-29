"""Session-scoped plugin page lifecycle and multi-instance policy.

``ui.surfaces[].availability == "session"`` pages are conversation-bound: one
live handle per open tool call, several handles for the same surface when a
conversation opens several documents, bounded capacity per session/surface and
deterministic ids so a re-render addresses the same instance.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.dependencies import get_app_services
from atlas.api.plugins_ui_router import reset_surface_instances
from atlas.api.plugins_ui_router import router as plugins_ui_router
from atlas.plugins.runtime import PluginRuntime
from atlas.plugins.ui_surfaces import (
    MAX_INSTANCES_PER_SESSION,
    MAX_INSTANCES_PER_SURFACE,
    SURFACE_INSTANCE_IDLE_SECONDS,
    SurfaceInstanceLimitError,
    SurfaceSessionError,
    SurfaceSessionRegistry,
)


def _plugin(
    tmp_path: Path,
    *,
    name: str = "demo",
    availability: str = "session",
) -> PluginRuntime:
    installed = tmp_path / "plugins"
    installed.mkdir()
    root = installed / name
    root.mkdir()
    manifest = {
        "name": name,
        "version": "1.0.0",
        "ui": {
            "surfaces": [
                {
                    "id": "editor",
                    "title": "Editor",
                    "entry": "ui/editor.html",
                    "availability": availability,
                },
                {
                    "id": "settings",
                    "title": "Settings",
                    "entry": "ui/settings.html",
                    "availability": "",
                },
            ],
        },
    }
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "ui").mkdir()
    (root / "ui" / "editor.html").write_text("<h1>editor</h1>", encoding="utf-8")
    (root / "ui" / "settings.html").write_text("<h1>settings</h1>", encoding="utf-8")
    return PluginRuntime([installed], tmp_path / "state.json")


def _client(runtime: PluginRuntime) -> TestClient:
    services = AppServices(plugin_runtime=runtime)
    app = FastAPI()
    app.state.services = services
    app.dependency_overrides[get_app_services] = lambda: services
    app.include_router(plugins_ui_router)
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clean_instances() -> None:
    reset_surface_instances()
    yield
    reset_surface_instances()


class _Clock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.mark.unit
def test_open_is_idempotent_per_tool_call_and_distinct_per_instance() -> None:
    registry = SurfaceSessionRegistry()

    first = registry.open(
        plugin="demo", surface_id="editor", session_id="s1", tool_call_id="call-1"
    )
    same = registry.open(plugin="demo", surface_id="editor", session_id="s1", tool_call_id="call-1")
    second = registry.open(
        plugin="demo", surface_id="editor", session_id="s1", tool_call_id="call-2"
    )

    assert first["reused"] is False
    assert same["reused"] is True
    assert same["instance_id"] == first["instance_id"]
    assert second["instance_id"] != first["instance_id"]
    assert len(registry) == 2
    assert [row["tool_call_id"] for row in registry.list("s1")] == ["call-1", "call-2"]


@pytest.mark.unit
def test_instances_are_scoped_per_session_and_close_independently() -> None:
    registry = SurfaceSessionRegistry()
    a = registry.open(plugin="demo", surface_id="editor", session_id="s1", tool_call_id="call-1")
    b = registry.open(plugin="demo", surface_id="editor", session_id="s2", tool_call_id="call-1")

    assert len(registry.list("s1")) == 1
    assert len(registry.list("s2")) == 1
    assert registry.close(a["instance_id"], "s2") is False
    assert registry.close(a["instance_id"], "s1") is True
    assert registry.list("s1") == []
    assert registry.list("s2")[0]["instance_id"] == b["instance_id"]


@pytest.mark.unit
def test_per_surface_and_per_session_limits_are_enforced() -> None:
    registry = SurfaceSessionRegistry()
    for index in range(MAX_INSTANCES_PER_SURFACE):
        registry.open(
            plugin="demo", surface_id="editor", session_id="s1", tool_call_id=f"call-{index}"
        )
    with pytest.raises(SurfaceInstanceLimitError):
        registry.open(plugin="demo", surface_id="editor", session_id="s1", tool_call_id="overflow")

    other = SurfaceSessionRegistry()
    for index in range(MAX_INSTANCES_PER_SESSION):
        other.open(
            plugin="demo",
            surface_id=f"surface-{index}",
            session_id="s1",
            tool_call_id=f"call-{index}",
        )
    with pytest.raises(SurfaceInstanceLimitError):
        other.open(plugin="demo", surface_id="one-more", session_id="s1", tool_call_id="overflow")


@pytest.mark.unit
def test_idle_instances_are_pruned_and_close_session_is_bulk() -> None:
    clock = _Clock()
    registry = SurfaceSessionRegistry(clock=clock)
    stale = registry.open(plugin="demo", surface_id="editor", session_id="s1", tool_call_id="stale")
    clock.now += SURFACE_INSTANCE_IDLE_SECONDS + 1
    fresh = registry.open(plugin="demo", surface_id="editor", session_id="s1", tool_call_id="fresh")

    rows = registry.list("s1")
    assert [row["instance_id"] for row in rows] == [fresh["instance_id"]]
    assert stale["instance_id"] != fresh["instance_id"]
    assert registry.close_session("s1") == 1
    assert registry.close_session("s1") == 0


@pytest.mark.unit
def test_registry_rejects_empty_or_control_character_ids() -> None:
    registry = SurfaceSessionRegistry()
    with pytest.raises(SurfaceSessionError):
        registry.open(plugin="demo", surface_id="editor", session_id="")
    with pytest.raises(SurfaceSessionError):
        registry.open(plugin="demo", surface_id="editor", session_id="bad\nid")


@pytest.mark.unit
def test_router_session_lifecycle_and_availability_gate(tmp_path: Path) -> None:
    runtime = _plugin(tmp_path)
    client = _client(runtime)

    opened = client.post(
        "/api/plugins/demo/ui/editor/instances",
        json={
            "session_id": "session-1",
            "tool_call_id": "call-1",
        },
    )
    assert opened.status_code == 200, opened.text
    instance = opened.json()["instance"]
    assert instance["plugin"] == "demo"
    assert instance["surface_id"] == "editor"
    assert instance["state_key"].endswith(instance["instance_id"])

    again = client.post(
        "/api/plugins/demo/ui/editor/instances",
        json={
            "session_id": "session-1",
            "tool_call_id": "call-1",
        },
    )
    assert again.json()["instance"]["instance_id"] == instance["instance_id"]
    assert again.json()["instance"]["reused"] is True

    second = client.post(
        "/api/plugins/demo/ui/editor/instances",
        json={
            "session_id": "session-1",
            "tool_call_id": "call-2",
        },
    )
    assert second.json()["instance"]["instance_id"] != instance["instance_id"]

    listed = client.get("/api/plugins/ui-surface-instances", params={"session_id": "session-1"})
    assert listed.status_code == 200
    assert len(listed.json()["instances"]) == 2

    touched = client.post(
        f"/api/plugins/ui-surface-instances/{instance['instance_id']}/touch",
        params={"session_id": "session-1"},
    )
    assert touched.status_code == 200

    closed = client.delete(
        f"/api/plugins/ui-surface-instances/{instance['instance_id']}",
        params={"session_id": "session-1"},
    )
    assert closed.json() == {"closed": True}

    closed_all = client.delete(
        "/api/plugins/ui-surface-instances", params={"session_id": "session-1"}
    )
    assert closed_all.json() == {"closed": 1}

    non_session = client.post(
        "/api/plugins/demo/ui/settings/instances",
        json={
            "session_id": "session-1",
            "tool_call_id": "call-1",
        },
    )
    assert non_session.status_code == 409
