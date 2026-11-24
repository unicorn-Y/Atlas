"""W9-2: deliverables REST surface and the ``present_deliverable`` kernel tool."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from atlas.api.app_services import AppServices
from atlas.api.deliverables_router import (
    DeliverableOpenBody,
    DeliverableRegisterBody,
    delete_deliverable,
    list_deliverables,
    open_deliverable,
    register_deliverable,
)
from atlas.deliverables.registry import DeliverableRegistry, reset_registry, set_registry
from atlas.deliverables.store import DeliverableStore
from atlas.engine.kernel.w9_tools import dispatch_w9_tool


class FakeMemory:
    def __init__(self, row: dict | None) -> None:
        self.row = row

    async def get_conversation(self, _conversation_id: str):
        return self.row


@pytest.mark.unit
async def test_registry_rest_lifecycle(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "report.md"
    target.write_text("# report\n", encoding="utf-8")
    store = DeliverableStore(tmp_path / "deliverables.db")
    registry = DeliverableRegistry(store)
    set_registry(registry)
    try:
        services = AppServices(
            deliverables=registry,
            memory=FakeMemory({"workspace": str(workspace), "allowed_paths": [], "extra_roots": []}),
        )
        created = await register_deliverable(
            services, "conv-1",
            DeliverableRegisterBody(path="report.md", title="Report", presented=True),
        )
        assert bool(created["exists_on_disk"]) is True
        assert created["kind"] == "document"
        listed = await list_deliverables(services, "conv-1")
        assert listed["count"] == 1
        assert listed["deliverables"][0]["title"] == "Report"
        deleted = await delete_deliverable(services, "conv-1", created["deliverable_id"])
        assert deleted["deleted"] is True
        assert (await list_deliverables(services, "conv-1"))["count"] == 0
    finally:
        reset_registry()


@pytest.mark.unit
async def test_registry_rest_rejects_traversal_and_missing_file(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    registry = DeliverableRegistry(DeliverableStore(tmp_path / "d.db"))
    set_registry(registry)
    try:
        services = AppServices(
            deliverables=registry,
            memory=FakeMemory({"workspace": str(workspace), "allowed_paths": [], "extra_roots": []}),
        )
        with pytest.raises(HTTPException) as excinfo:
            await register_deliverable(
                services, "conv-1", DeliverableRegisterBody(path="../secret.txt"),
            )
        assert excinfo.value.status_code == 403
        with pytest.raises(HTTPException) as missing:
            await register_deliverable(
                services, "conv-1", DeliverableRegisterBody(path="absent.md"),
            )
        assert missing.value.status_code == 404
    finally:
        reset_registry()


@pytest.mark.unit
async def test_open_route_uses_registered_entry_and_injected_opener(
    tmp_path: Path, monkeypatch,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "chart.png"
    target.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 128)
    registry = DeliverableRegistry(DeliverableStore(tmp_path / "d.db"))
    record = registry.present("conv-1", str(target), workspace=workspace)
    set_registry(registry)
    calls: list[tuple[str, str]] = []

    def fake_open(path, mode, **kwargs):
        calls.append((str(path), mode))
        return {"path": str(path), "mode": mode, "opened": True, "kind": "image"}

    import atlas.deliverables.open_in_app as opener_module

    monkeypatch.setattr(opener_module, "open_in_app", fake_open)
    try:
        services = AppServices(
            deliverables=registry,
            memory=FakeMemory({"workspace": str(workspace), "allowed_paths": [], "extra_roots": []}),
        )
        result = await open_deliverable(
            services,
            DeliverableOpenBody(
                path=str(target), mode="reveal", conversation_id="conv-1",
                deliverable_id=record["deliverable_id"],
            ),
        )
        assert result["opened"] is True
        assert calls == [(str(target), "reveal")]
    finally:
        reset_registry()


@pytest.mark.unit
async def test_present_deliverable_tool_registers_and_emits(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "notes.txt"
    target.write_text("hello", encoding="utf-8")
    registry = DeliverableRegistry(DeliverableStore(tmp_path / "d.db"))
    set_registry(registry)
    queue: asyncio.Queue = asyncio.Queue()
    runtime = SimpleNamespace(
        conversation_id="conv-1", run_id="run-1", workspace=str(workspace),
        tool_allow=None, tool_deny=[], read_only=False, mode="act",
    )
    try:
        result = await dispatch_w9_tool(
            "present_deliverable", {"path": "notes.txt", "title": "Notes"},
            runtime=runtime, event_queue=queue,
        )
        assert result is not None and not result.get("is_error")
        records = registry.list("conv-1", refresh=False)
        assert len(records) == 1 and bool(records[0]["presented"]) is True
        event = queue.get_nowait()
        assert event["type"] == "deliverable.presented"
        assert event["data"]["title"] == "Notes"
    finally:
        reset_registry()


@pytest.mark.unit
async def test_present_deliverable_tool_denies_outside_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    registry = DeliverableRegistry(DeliverableStore(tmp_path / "d.db"))
    set_registry(registry)
    queue: asyncio.Queue = asyncio.Queue()
    runtime = SimpleNamespace(
        conversation_id="conv-1", run_id="run-1", workspace=str(workspace),
        tool_allow=None, tool_deny=[], read_only=False, mode="act",
    )
    try:
        result = await dispatch_w9_tool(
            "present_deliverable", {"path": str(outside)},
            runtime=runtime, event_queue=queue,
        )
        assert result is not None and result.get("is_error") is True
        assert queue.empty()
        assert registry.list("conv-1", refresh=False) == []
    finally:
        reset_registry()