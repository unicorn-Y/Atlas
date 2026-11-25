"""HPACK-60 checkpoint maintenance tests: locked fail-closed prune, GC marker, rekey, undo, refs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.agent import checkpoints_maintenance as cm

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CORE = Path(__file__).resolve().parents[2]


def _snapshot(
    storage: Path, cid: str, *, created_at: datetime, workspace: str,
    files: dict[str, str | None] | None = None, scopes: list[dict] | None = None,
) -> Path:
    Path(workspace).mkdir(parents=True, exist_ok=True)
    folder = storage / cid
    folder.mkdir(parents=True, exist_ok=True)
    entries = []
    for relative, content in (files or {}).items():
        entries.append({"path": relative, "exists": content is not None})
        if content is not None and not Path(relative).is_absolute():
            target = folder / "files" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
    manifest = {
        "id": cid, "workspace": workspace, "created_at": created_at.isoformat(),
        "files": entries, "run_id": None, "conversation_id": None,
        "scopes": scopes or [],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return folder


def _corrupt(storage: Path, cid: str) -> Path:
    folder = storage / cid
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.json").write_text("{not json", encoding="utf-8")
    return folder


@pytest.mark.unit
def test_scan_and_prune_only_provably_safe(tmp_path):
    storage = tmp_path / "checkpoints"
    workspace = str(tmp_path / "project")
    _snapshot(storage, "newest", created_at=NOW - timedelta(days=1), workspace=workspace,
              files={"a.txt": "a"})
    _snapshot(storage, "old-free", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"b.txt": "b"})
    _snapshot(storage, "old-ref", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"c.txt": "c"})
    _snapshot(storage, "w2-newest", created_at=NOW - timedelta(days=30),
              workspace=str(tmp_path / "other"), files={"d.txt": "d"})
    _corrupt(storage, "broken")

    scanned = {info.id: info for info in cm.scan_snapshots(storage)}
    assert scanned["broken"].valid is False
    assert scanned["broken"].reason.startswith("manifest_unreadable:")
    assert scanned["newest"].valid and scanned["newest"].created_at is not None

    report = cm.prune_checkpoints(storage, retention_days=7, now=NOW, referenced={"old-ref"})
    assert report.scanned == 5
    assert report.deleted == 1 and report.deleted_ids == ["old-free"]
    assert report.kept_newest == 2
    assert report.kept_referenced == 1
    assert report.kept_invalid == 1
    assert report.errors == 0 and report.gc_pending is False
    assert not (storage / "old-free").exists()
    for kept in ("newest", "old-ref", "w2-newest", "broken"):
        assert (storage / kept / "manifest.json").exists()
    assert not (storage / cm.GC_PENDING_NAME).exists()


@pytest.mark.unit
def test_prune_refuses_when_store_lock_is_held(tmp_path):
    storage = tmp_path / "checkpoints"
    workspace = str(tmp_path / "project")
    _snapshot(storage, "newest", created_at=NOW, workspace=workspace, files={"a": "a"})
    _snapshot(storage, "old", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"b": "b"})
    started = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with cm.store_lock(storage):
            started.set()
            release.wait(10.0)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    try:
        assert started.wait(10.0)
        with pytest.raises(cm.PruneBusy):
            cm.prune_checkpoints(storage, retention_days=7, now=NOW)
    finally:
        release.set()
        thread.join(timeout=10.0)
    assert (storage / "old" / "manifest.json").exists()
    report = cm.prune_checkpoints(storage, retention_days=7, now=NOW)
    assert report.deleted == 1


@pytest.mark.unit
def test_prune_refuses_when_another_process_holds_the_lock(tmp_path):
    storage = tmp_path / "checkpoints"
    workspace = str(tmp_path / "project")
    _snapshot(storage, "newest", created_at=NOW, workspace=workspace, files={"a": "a"})
    _snapshot(storage, "old", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"b": "b"})
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(CORE)!r})\n"
        "from atlas.agent import checkpoints_maintenance as cm\n"
        "with cm.store_lock(sys.argv[1]):\n"
        "    print('locked', flush=True)\n"
        "    sys.stdin.read(1)\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(storage)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    holder: dict[str, str] = {}
    ready = threading.Event()

    def read_line() -> None:
        assert process.stdout is not None
        holder["line"] = process.stdout.readline()
        ready.set()

    reader = threading.Thread(target=read_line, daemon=True)
    reader.start()
    try:
        if not ready.wait(30.0):  # 子进程起不来/卡住：不要吊死测试
            process.kill()
            pytest.fail("子进程未能取得 checkpoint store 锁")
        assert holder["line"].strip() == "locked"
        with pytest.raises(cm.PruneBusy):
            cm.prune_checkpoints(storage, retention_days=7, now=NOW)
    finally:
        if process.stdin is not None:
            try:
                process.stdin.write("x")
                process.stdin.flush()
                process.stdin.close()
            except OSError:
                pass
        try:
            process.wait(timeout=20.0)
        except subprocess.TimeoutExpired:
            process.kill()
    assert (storage / "old" / "manifest.json").exists()


@pytest.mark.unit
def test_partial_failure_writes_gc_pending_atomically(tmp_path):
    storage = tmp_path / "checkpoints"
    workspace = str(tmp_path / "project")
    _snapshot(storage, "newest", created_at=NOW - timedelta(days=1), workspace=workspace,
              files={"a": "a"})
    _snapshot(storage, "ok-del", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"b": "b"})
    _snapshot(storage, "fail-del", created_at=NOW - timedelta(days=40), workspace=workspace,
              files={"c": "c"})

    def remove(path: Path) -> None:
        if path.name == "fail-del":
            raise OSError("句柄未释放")
        shutil.rmtree(path)

    report = cm.prune_checkpoints(storage, retention_days=7, now=NOW, remove=remove)
    assert report.errors == 1
    assert report.deleted == 1
    assert report.gc_pending is True
    marker = storage / cm.GC_PENDING_NAME
    assert marker.is_file()
    payload = json.loads(marker.read_text(encoding="utf-8"))
    assert payload["errors"] and "句柄未释放" in payload["errors"][0]
    assert (storage / "fail-del" / "manifest.json").exists()
    assert not (storage / "ok-del").exists()
    assert list(storage.glob(f"{cm.GC_PENDING_NAME}.*")) == []  # 原子写没有留下临时文件
    cm.clear_gc_pending(storage)
    assert not marker.exists()


@pytest.mark.unit
def test_profile_rename_rekeys_absolute_paths(tmp_path):
    old_root = tmp_path / "profiles" / "work"
    storage = tmp_path / "checkpoints"
    workspace = old_root / "project"
    folder = _snapshot(
        storage, "snap", created_at=NOW, workspace=str(workspace),
        files={"a.txt": "a", str(workspace / "abs.txt"): "abs"},
        scopes=[{"path": "src", "directory": True}],
    )
    new_root = tmp_path / "profiles" / "renamed"
    old_root.rename(new_root)

    report = cm.rekey_profile_manifests(storage, old_root, new_root)
    assert report.scanned == 1 and report.rekeyed == 1 and report.refused == 0
    manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["workspace"] == str(new_root / "project")
    assert manifest["files"][0]["path"] == "a.txt"  # 相对路径不动
    assert manifest["files"][1]["path"] == str(new_root / "project" / "abs.txt")
    assert manifest["scopes"][0]["path"] == "src"


@pytest.mark.unit
def test_rekey_refuses_any_path_outside_old_root(tmp_path):
    old_root = tmp_path / "profiles" / "work"
    storage = tmp_path / "checkpoints"
    workspace = old_root / "project"
    outside = tmp_path / "elsewhere" / "secret.txt"
    folder = _snapshot(
        storage, "snap", created_at=NOW, workspace=str(workspace),
        files={"a.txt": "a", str(outside): "x"},
    )
    before = (folder / "manifest.json").read_bytes()
    new_root = tmp_path / "profiles" / "renamed"
    old_root.rename(new_root)
    report = cm.rekey_profile_manifests(storage, old_root, new_root)
    assert report.refused == 1 and report.rekeyed == 0
    assert any("路径越出旧根" in detail for detail in report.details)
    assert (folder / "manifest.json").read_bytes() == before


@pytest.mark.unit
def test_undo_hint_lists_only_restorable_files(tmp_path):
    storage = tmp_path / "checkpoints"
    folder = _snapshot(
        storage, "snap", created_at=NOW, workspace=str(tmp_path / "project"),
        files={"a.txt": "alpha", "sub/b.py": "beta", "deleted.txt": None},
    )
    (folder / "files" / "orphan.txt").write_text("no manifest entry", encoding="utf-8")

    assert cm.rollback_restorable_files(folder) == ["a.txt", "sub/b.py"]
    hint = cm.undo_hint(storage, "snap")
    assert hint is not None
    assert hint["files"] == ["a.txt", "sub/b.py"]
    assert "a.txt" in hint["text"] and "sub/b.py" in hint["text"]
    assert "deleted.txt" not in hint["text"]
    assert "/rollback" in hint["text"]
    assert "等 2 个文件" in cm.format_undo_hint(["a.txt", "sub/b.py"], max_files=1)
    assert cm.undo_hint(storage, "../escape") is None
    assert cm.undo_hint(storage, "missing") is None


@pytest.mark.unit
def test_checkpoint_ref_resolution_rules():
    checkpoints = [
        {"id": "abcd1234"}, {"id": "deadbeef"}, {"id": "11112222"}, {"id": "11113333"},
    ]
    assert cm.resolve_checkpoint_ref(checkpoints, "abcd1234") == "abcd1234"  # 完整 hash 优先
    assert cm.resolve_checkpoint_ref(checkpoints, "2") == "deadbeef"        # 列表序号
    assert cm.resolve_checkpoint_ref(checkpoints, "dead") == "deadbeef"     # 唯一短 hash
    assert cm.resolve_checkpoint_ref(checkpoints, "ffff") == "ffff"         # 透传由 restore 校验
    with pytest.raises(cm.AmbiguousRefError):
        cm.resolve_checkpoint_ref(checkpoints, "1111")  # 命中两个短 hash
    with pytest.raises(ValueError):
        cm.resolve_checkpoint_ref([{"id": "abcd1234"}], "3")  # 越界短数字
    with pytest.raises(ValueError):
        cm.resolve_checkpoint_ref(checkpoints, "")

    # 序号与另一个检查点的短 hash 冲突：歧义，不猜测。
    conflicting = [{"id": "1111aa"}, {"id": "2222bb"}]
    assert cm.resolve_checkpoint_ref(conflicting, "1") == "1111aa"
    with pytest.raises(cm.AmbiguousRefError):
        cm.resolve_checkpoint_ref([{"id": "1111aa"}, {"id": "1111bb"}], "1111")
