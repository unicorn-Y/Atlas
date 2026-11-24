"""W9-2 part 1: deliverables storage, registry, workspace tracker, and safe opening."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest

from atlas.deliverables.open_in_app import (
    DeliverableOpenError,
    open_in_app,
    resolve_open_target,
)
from atlas.deliverables.registry import (
    DeliverableError,
    DeliverableRegistry,
    classify_kind,
    get_registry,
    reset_registry,
    set_registry,
)
from atlas.deliverables.store import DeliverableStore
from atlas.deliverables.tracker import WorkspaceChangeTracker

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def _registry(tmp_path: Path) -> DeliverableRegistry:
    return DeliverableRegistry(DeliverableStore(tmp_path / "deliverables.db"))


def test_store_constructor_is_inert_until_first_use(tmp_path):
    db = tmp_path / "nested" / "deliverables.db"
    store = DeliverableStore(db)
    assert not db.exists()
    assert store.get("missing") is None
    assert db.exists()
    store.close()


def test_store_roundtrip_preserves_created_at_and_deletes(tmp_path):
    store = DeliverableStore(tmp_path / "deliverables.db")
    record = {
        "deliverable_id": "abc123",
        "conversation_id": "conv-1",
        "path": "C:/workspace/a.md",
        "title": "A",
        "kind": "document",
        "mime": "text/markdown",
        "size": 3,
        "sha256": "abc",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
    }
    saved = store.upsert(record)
    assert saved["deliverable_id"] == "abc123"
    assert store.get("abc123")["title"] == "A"
    assert store.find_by_path("conv-1", "C:/workspace/a.md")["deliverable_id"] == "abc123"
    assert store.find_by_path("conv-2", "C:/workspace/a.md") is None
    assert store.list_for_conversation("conv-1")[0]["path"] == "C:/workspace/a.md"

    updated = store.upsert(
        {**record, "title": "B", "created_at": "2026-02-02T00:00:00+00:00"}
    )
    assert updated["title"] == "B"
    assert updated["created_at"] == "2026-01-01T00:00:00+00:00"
    assert store.delete("abc123") is True
    assert store.delete("abc123") is False


def test_register_list_dedup_and_persistence_across_store_reopen(tmp_path, workspace):
    target = workspace / "report.md"
    target.write_text("hello", encoding="utf-8")
    db = tmp_path / "deliverables.db"
    store = DeliverableStore(db)
    registry = DeliverableRegistry(store)
    first = registry.register(
        "conv-1",
        "./report.md",
        workspace=workspace,
        run_id="run-1",
        title="Report",
        summary="Ready",
        source_tool="write_file",
    )
    second = registry.register(
        "conv-1",
        "report.md",
        workspace=workspace,
        source_tool="present",
        presented=True,
    )
    assert second["deliverable_id"] == first["deliverable_id"]
    assert len(first["deliverable_id"]) == 20
    assert second["created_at"] == first["created_at"]
    assert second["run_id"] == "run-1"
    assert second["title"] == "Report"
    assert second["summary"] == "Ready"
    assert second["presented"] == 1
    assert second["source_tool"] == "present"
    assert len(registry.list("conv-1")) == 1
    store.close()

    reopened = DeliverableRegistry(DeliverableStore(db))
    rows = reopened.list("conv-1")
    assert len(rows) == 1
    assert rows[0]["path"] == str(target.resolve())
    assert reopened.get(first["deliverable_id"])["title"] == "Report"


def test_register_records_size_sha256_and_missing_state(tmp_path, workspace):
    target = workspace / "payload.bin"
    payload = b"atlas-deliverable"
    target.write_bytes(payload)
    registry = _registry(tmp_path)
    record = registry.register("conv-hash", target, workspace=workspace)
    assert record["exists_on_disk"] == 1
    assert record["size"] == len(payload)
    assert record["sha256"] == hashlib.sha256(payload).hexdigest()
    assert record["mime"]
    assert record["kind"] == "other"

    replacement = b"new contents"
    target.write_bytes(replacement)
    refreshed = registry.list("conv-hash")[0]
    assert refreshed["size"] == len(replacement)
    assert refreshed["sha256"] == hashlib.sha256(replacement).hexdigest()

    missing = registry.register("conv-hash", "not-there.txt", workspace=workspace)
    assert missing["exists_on_disk"] == 0
    assert missing["size"] is None
    assert missing["sha256"] == ""


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("report.pdf", "document"),
        ("notes.md", "document"),
        ("slides.pptx", "document"),
        ("script.py", "code"),
        ("view.tsx", "code"),
        ("styles.css", "code"),
        ("photo.JPG", "image"),
        ("vector.svg", "image"),
        ("table.xlsx", "data"),
        ("payload.json", "data"),
        ("rows.csv", "data"),
        ("bundle.zip", "archive"),
        ("backup.tar.gz", "archive"),
        ("binary.dat", "other"),
        ("no-suffix", "other"),
    ],
)
def test_classify_kind(name, expected):
    assert classify_kind(name) == expected


def test_relative_path_resolves_under_workspace(tmp_path, workspace):
    nested = workspace / "notes"
    nested.mkdir()
    target = nested / "plan.md"
    target.write_text("plan", encoding="utf-8")
    record = _registry(tmp_path).register("conv-rel", "notes/plan.md", workspace=workspace)
    assert Path(record["path"]).is_absolute()
    assert Path(record["path"]) == target.resolve()
    assert record["title"] == "plan.md"


def test_path_traversal_outside_workspace_is_rejected(tmp_path, workspace):
    outside = tmp_path / "secret.md"
    outside.write_text("private", encoding="utf-8")
    with pytest.raises(DeliverableError) as relative:
        _registry(tmp_path).register("conv-escape", "../secret.md", workspace=workspace)
    assert relative.value.code == "outside_workspace"
    assert relative.value.status_code == 403

    with pytest.raises(DeliverableError) as absolute:
        _registry(tmp_path).register("conv-escape", str(outside), workspace=workspace)
    assert absolute.value.code == "outside_workspace"


def test_register_requires_a_conversation_id(tmp_path, workspace):
    with pytest.raises(DeliverableError) as excinfo:
        _registry(tmp_path).register("  ", "a.md", workspace=workspace)
    assert excinfo.value.code == "invalid_path"
    assert excinfo.value.status_code == 400


def test_present_marks_the_record_and_delete_removes_it(tmp_path, workspace):
    target = workspace / "shown.md"
    target.write_text("shown", encoding="utf-8")
    registry = _registry(tmp_path)
    record = registry.present(
        "conv-present", "shown.md", workspace=workspace, title="Shown"
    )
    assert record["presented"] == 1
    assert registry.get(record["deliverable_id"])["title"] == "Shown"
    assert registry.delete(record["deliverable_id"]) is True
    assert registry.get(record["deliverable_id"]) is None
    assert registry.list("conv-present") == []


def test_module_level_registry_can_be_installed_and_reset(tmp_path):
    registry = _registry(tmp_path)
    set_registry(registry)
    try:
        assert get_registry() is registry
    finally:
        reset_registry()


def test_tracker_registers_created_and_modified_files_and_ignores_directories(
    tmp_path, workspace
):
    created = workspace / "out" / "created.md"
    modified = workspace / "out" / "modified.py"
    created.parent.mkdir()
    created.write_text("created", encoding="utf-8")
    modified.write_text("print('hi')", encoding="utf-8")
    (workspace / "out" / "sub").mkdir()
    registry = _registry(tmp_path)
    tracker = WorkspaceChangeTracker(registry)

    records = tracker.observe_tool_result(
        "conv-track",
        "run-track",
        "local_edit",
        {"path": str(workspace / "missing.md")},
        {
            "created": ["out/created.md"],
            "modified": [str(modified)],
            "files": ["out", "out/sub"],
        },
        workspace=workspace,
    )

    assert {Path(record["path"]).name for record in records} == {
        "created.md",
        "modified.py",
    }
    assert all(record["source_tool"] == "local_edit" for record in records)
    assert all(record["presented"] == 0 for record in records)
    assert len(registry.list("conv-track")) == 2


def test_tracker_extracts_result_text_paths_only_with_a_workspace(tmp_path, workspace):
    target = workspace / "out" / "report.txt"
    target.parent.mkdir()
    target.write_text("done", encoding="utf-8")
    tracker = WorkspaceChangeTracker(_registry(tmp_path))

    records = tracker.observe_tool_result(
        "conv-text",
        "run-text",
        "shell",
        {},
        {"stdout": "saved\nout/report.txt\n"},
        workspace=workspace,
    )
    assert [Path(record["path"]).name for record in records] == ["report.txt"]

    without_workspace = tracker.observe_tool_result(
        "conv-text-2", "run-text", "shell", {}, {"stdout": str(target)}
    )
    assert without_workspace == []


def test_tracker_deduplicates_a_file_reported_by_several_keys(tmp_path, workspace):
    target = workspace / "same.md"
    target.write_text("x", encoding="utf-8")
    registry = _registry(tmp_path)
    tracker = WorkspaceChangeTracker(registry)
    records = tracker.observe_tool_result(
        "conv-dedup",
        "run",
        "write_file",
        {"path": "same.md", "files": ["same.md", str(target)]},
        {"created": ["same.md"], "modified": [str(target)]},
        workspace=workspace,
    )
    assert len(records) == 1
    assert len(registry.list("conv-dedup")) == 1


def test_tracker_never_raises_on_invalid_input(tmp_path, workspace):
    target = workspace / "a.md"
    target.write_text("a", encoding="utf-8")
    tracker = WorkspaceChangeTracker(_registry(tmp_path))
    assert (
        tracker.observe_tool_result(
            "", "", "tool", {"path": str(target)}, {"created": [str(target)]},
            workspace=workspace,
        )
        == []
    )
    assert (
        tracker.observe_tool_result(
            "conv", "run", "tool", {"path": object()}, object(), workspace=workspace
        )
        == []
    )


def test_open_in_app_downgrades_unsafe_extensions_to_reveal(tmp_path):
    target = tmp_path / "installer.EXE"
    target.write_bytes(b"MZ")
    calls: list[tuple[str, Path]] = []

    def opener(mode: str, path: Path) -> None:
        calls.append((mode, path))

    result = open_in_app(target, workspace=tmp_path, opener=opener)
    assert result["opened"] is True
    assert result["mode"] == "reveal"
    assert result["requested_mode"] == "default"
    assert result["downgraded"] is True
    assert result["downgraded_reason"] == "unsafe_extension"

    vscode = open_in_app(target, "vscode", workspace=tmp_path, opener=opener)
    assert vscode["mode"] == "reveal"
    assert vscode["downgraded"] is True
    assert calls == [("reveal", target.resolve()), ("reveal", target.resolve())]

    revealed = open_in_app(target, "reveal", workspace=tmp_path, opener=opener)
    assert revealed["downgraded"] is False
    assert calls[-1] == ("reveal", target.resolve())


def test_open_in_app_launches_safe_document_types(tmp_path):
    target = tmp_path / "report.pdf"
    target.write_bytes(b"%PDF-1.4")
    calls: list[tuple[str, Path]] = []

    def opener(mode: str, path: Path) -> None:
        calls.append((mode, path))

    result = open_in_app(target, "default", workspace=tmp_path, opener=opener)
    assert result["mode"] == "default"
    assert result["downgraded"] is False
    assert calls == [("default", target.resolve())]


def test_open_in_app_rejects_symlink_escape_after_strict_resolution(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside = outside_dir / "secret.txt"
    outside.write_text("secret", encoding="utf-8")
    link = workspace / "escape"
    linked = False
    try:
        link.symlink_to(outside_dir, target_is_directory=True)
        linked = True
    except OSError:
        import subprocess

        completed = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(outside_dir)],
            check=False, capture_output=True,
        )
        linked = completed.returncode == 0
    if not linked:
        # Last resort on hosts with neither privilege: a relative traversal
        # still proves the strict-resolve boundary check.
        link = workspace / ".." / "outside" / "secret.txt"
    target = link / "secret.txt" if linked else link
    with pytest.raises(DeliverableOpenError) as excinfo:
        resolve_open_target(target, workspace=workspace)
    assert excinfo.value.code == "outside_roots"


def test_open_in_app_rejects_paths_outside_all_roots(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(DeliverableOpenError) as absolute:
        open_in_app(outside, workspace=workspace, opener=lambda mode, path: None)
    assert absolute.value.code == "outside_roots"
    assert absolute.value.status_code == 403

    with pytest.raises(DeliverableOpenError) as relative:
        open_in_app("../outside.txt", workspace=workspace)
    assert relative.value.code == "outside_roots"


def test_open_in_app_allows_a_registered_deliverable_path(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "final.md"
    target.write_text("final", encoding="utf-8")
    registry = _registry(tmp_path)
    entry = registry.register("conv-open", "final.md", workspace=workspace)
    calls: list[tuple[str, Path]] = []

    def opener(mode: str, path: Path) -> None:
        calls.append((mode, path))

    result = open_in_app(
        entry["path"], workspace=None, registry_entry=entry, opener=opener
    )
    assert result["path"] == entry["path"]
    assert result["mode"] == "default"
    assert result["opened"] is True
    assert result["kind"] == "document"
    assert result["downgraded"] is False
    assert calls == [("default", target.resolve())]

    other = tmp_path / "other.txt"
    other.write_text("other", encoding="utf-8")
    with pytest.raises(DeliverableOpenError) as mismatch:
        open_in_app(other, registry_entry=entry, opener=opener)
    assert mismatch.value.code == "outside_roots"


def test_injectable_opener_returns_the_contract_dict(tmp_path):
    target = tmp_path / "plan.md"
    target.write_text("plan", encoding="utf-8")
    calls: list[tuple[str, Path]] = []

    def opener(mode: str, path: Path) -> None:
        calls.append((mode, path))

    result = open_in_app(target, "vscode", workspace=tmp_path, opener=opener)
    assert result["path"] == str(target.resolve())
    assert result["mode"] == "vscode"
    assert result["opened"] is True
    assert result["kind"] == "document"
    assert result["downgraded"] is False
    assert calls == [("vscode", target.resolve())]


def test_open_in_app_missing_file_is_not_found(tmp_path):
    with pytest.raises(DeliverableOpenError) as excinfo:
        open_in_app(tmp_path / "gone.md", workspace=tmp_path)
    assert excinfo.value.code == "not_found"
    assert excinfo.value.status_code == 404


def test_open_in_app_rejects_an_unknown_mode(tmp_path):
    target = tmp_path / "a.md"
    target.write_text("a", encoding="utf-8")
    with pytest.raises(DeliverableOpenError) as excinfo:
        open_in_app(target, "editor", workspace=tmp_path)
    assert excinfo.value.code == "invalid_path"
    assert excinfo.value.status_code == 400


def test_vscode_mode_reports_a_missing_opener(tmp_path, monkeypatch):
    target = tmp_path / "a.md"
    target.write_text("a", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(DeliverableOpenError) as excinfo:
        open_in_app(target, "vscode", workspace=tmp_path)
    assert excinfo.value.code == "opener_unavailable"
    assert excinfo.value.status_code == 409


def test_resolve_open_target_requires_a_trusted_root(tmp_path):
    target = tmp_path / "trusted" / "a.txt"
    target.parent.mkdir()
    target.write_text("a", encoding="utf-8")
    assert resolve_open_target(target, trusted_roots=[tmp_path]) == target.resolve()
    assert resolve_open_target(target, trusted_roots=str(tmp_path)) == target.resolve()
    with pytest.raises(DeliverableOpenError) as excinfo:
        resolve_open_target(target, trusted_roots=[tmp_path / "elsewhere"])
    assert excinfo.value.code == "outside_roots"
