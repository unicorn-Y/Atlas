"""HPACK-58: Atlas-scoped disk cleanup tracks only tool-created scratch files.

Real probes: a real temporary root tree, a real ``git init`` repository, real
``os.utime`` age changes and the real ``maintenance_audit`` SQLite table.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from atlas.safety.disk_cleanup import DiskCleanupTracker

pytestmark = pytest.mark.unit


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=60,
        check=True,
    )
    return completed.stdout


def _init_repo(repo: Path, files: dict[str, str]) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "probe@example.invalid")
    _git(repo, "config", "user.name", "Probe")
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-qm", "probe fixture")


def _age_file(path: Path, days: float, now: datetime) -> None:
    timestamp = (now - timedelta(days=days)).timestamp()
    os.utime(path, (timestamp, timestamp))


@pytest.fixture
def roots(tmp_path: Path) -> tuple[Path, Path]:
    scratch = tmp_path / "scratch"
    temp = tmp_path / "tmp"
    scratch.mkdir()
    temp.mkdir()
    return scratch, temp


@pytest.fixture
def tracker(roots: tuple[Path, Path], tmp_path: Path) -> DiskCleanupTracker:
    return DiskCleanupTracker(
        roots=list(roots), state_path=tmp_path / "state" / "tracked.json", audit=False,
    )


def test_safe_path_rejects_escapes_system_and_home(tracker: DiskCleanupTracker,
                                                   roots: tuple[Path, Path]) -> None:
    scratch, temp = roots
    assert tracker.is_safe_path(scratch / "nested" / "file.txt")
    assert tracker.is_safe_path(temp / "file.txt")
    # A root itself is never a cleanup target.
    assert not tracker.is_safe_path(scratch)
    # Lexical escape is refused before resolution.
    assert not tracker.is_safe_path(scratch / ".." / "outside.txt")
    assert not tracker.is_safe_path(
        Path(str(scratch) + os.sep + ".." + os.sep + ".." + os.sep + "x"),
    )
    # Sibling trees, the platform temp root, the user home and the workspace are out.
    assert not tracker.is_safe_path(scratch.parent / "outside.txt")
    assert not tracker.is_safe_path(Path(tempfile.gettempdir()))
    assert not tracker.is_safe_path(Path.home())
    assert not tracker.is_safe_path(Path.cwd())
    assert not tracker.is_safe_path("C:/Windows/System32/drivers/etc/hosts")


def test_git_tracked_files_are_never_classified_or_deleted(
    tracker: DiskCleanupTracker, roots: tuple[Path, Path],
) -> None:
    scratch, _temp = roots
    repo = scratch / "repo"
    _init_repo(repo, {"test_keep.py": "def test_probe():\n    assert True\n"})
    target = repo / "test_keep.py"

    assert tracker.git_tracked(target) is True
    assert tracker.guess_category(target) is None
    assert tracker.track(target, "test") is False

    # Even forged legacy state cannot delete a Git-tracked file.
    tracker.state_path.parent.mkdir(parents=True, exist_ok=True)
    tracker.state_path.write_text(json.dumps([{
        "path": str(target.resolve()),
        "timestamp": datetime.now(UTC).isoformat(),
        "category": "test", "size": 1,
    }]), encoding="utf-8")
    result = tracker.cleanup()
    assert target.is_file()
    assert str(target.resolve()) not in result["deleted"]
    assert any(str(target.resolve()) in str(item["path"]) for item in result["skipped"])


def test_cleanup_skips_git_tracked_even_when_category_still_matches(
    tracker: DiskCleanupTracker, roots: tuple[Path, Path],
) -> None:
    scratch, _temp = roots
    repo = scratch / "repo"
    _init_repo(repo, {"notes.py": "PROBE = True\n"})
    target = repo / "notes.py"
    assert tracker.guess_category(target) == "scratch"
    assert tracker.track(target, "scratch") is False
    tracker.state_path.parent.mkdir(parents=True, exist_ok=True)
    tracker.state_path.write_text(json.dumps([{
        "path": str(target.resolve()),
        "timestamp": datetime.now(UTC).isoformat(),
        "category": "scratch", "size": 1,
    }]), encoding="utf-8")
    _age_file(target, 90, datetime.now(UTC))

    result = tracker.cleanup()
    assert target.is_file()
    assert result["deleted"] == []
    assert {item["reason"] for item in result["skipped"]} == {"git-tracked"}


def test_pre_post_tracks_only_paths_this_call_created(tracker: DiskCleanupTracker,
                                                      roots: tuple[Path, Path]) -> None:
    scratch, _temp = roots
    old = scratch / "test_old.py"
    old.write_text("old\n", encoding="utf-8")
    fresh = scratch / "test_fresh.py"

    # The old file exists in the pre snapshot: it was not created by this call.
    tracker.pre_tool_call("write_file", {"path": str(old), "content": "old\n"}, "call-old")
    assert tracker.post_tool_call(
        "write_file", {"path": str(old), "content": "old\n"}, "call-old",
    ) == []
    # The fresh path was absent before the call and exists after it.
    tracker.pre_tool_call("write_file", {"path": str(fresh), "content": "new\n"}, "call-new")
    fresh.write_text("new\n", encoding="utf-8")
    created = tracker.post_tool_call(
        "write_file", {"path": str(fresh), "content": "new\n"}, "call-new",
    )
    assert created == [str(fresh.resolve())]
    tracked = {item["path"]: item["category"] for item in tracker.tracked()}
    assert tracked == {str(fresh.resolve()): "test"}
    # No tool_call_id means no snapshot and no tracking.
    tracker.pre_tool_call("write_file", {"path": str(scratch / "test_noid.py")}, "")
    assert tracker.post_tool_call("write_file", {"path": str(scratch / "test_noid.py")}, "") == []


def test_terminal_result_paths_are_never_tracked(tracker: DiskCleanupTracker,
                                                 roots: tuple[Path, Path]) -> None:
    scratch, _temp = roots
    created = scratch / "test_from_command.py"
    mentioned_only = scratch / "test_from_stdout.py"
    command = f'touch "{created}"'
    tracker.pre_tool_call("terminal", {"command": command}, "call-terminal")
    created.write_text("x\n", encoding="utf-8")
    mentioned_only.write_text("x\n", encoding="utf-8")  # exists, but only in the output

    tracked_paths = tracker.post_tool_call(
        "terminal", {"command": command}, "call-terminal",
        result={"stdout": f"{mentioned_only}\n"},
    )
    assert tracked_paths == [str(created.resolve())]
    assert str(mentioned_only.resolve()) not in {item["path"] for item in tracker.tracked()}


def test_cleanup_uses_real_mtime_age_thresholds(tracker: DiskCleanupTracker,
                                                roots: tuple[Path, Path]) -> None:
    scratch, temp = roots
    now = datetime.now(UTC)
    files = [
        ("test", scratch / "test_now.py", 0.0),
        ("temp", temp / "young.tmp", 6.0),
        ("temp", temp / "old.tmp", 8.0),
        ("cron-output", scratch / "cron-output" / "young.log", 13.0),
        ("cron-output", scratch / "cron-output" / "old.log", 15.0),
        ("scratch", scratch / "young.md", 29.0),
        ("scratch", scratch / "old.md", 31.0),
    ]
    (scratch / "cron-output").mkdir()
    for category, path, age in files:
        path.write_text("payload\n", encoding="utf-8")
        _age_file(path, age, now)
        assert tracker.track(path, category) is True

    result = tracker.cleanup(now=now)
    deleted = {Path(item).name for item in result["deleted"]}
    assert deleted == {"test_now.py", "old.tmp", "old.log", "old.md"}
    assert result["bytes_freed"] > 0
    remaining = {Path(item["path"]).name for item in tracker.tracked()}
    assert remaining == {"young.tmp", "young.log", "young.md"}
    for name in ("young.tmp", "young.log", "young.md"):
        assert name not in deleted


def test_cleanup_dry_run_only_reports(tracker: DiskCleanupTracker,
                                     roots: tuple[Path, Path]) -> None:
    scratch, _temp = roots
    now = datetime.now(UTC)
    target = scratch / "test_dry.py"
    target.write_text("x\n", encoding="utf-8")
    tracker.track(target, "test")
    result = tracker.cleanup(now=now, dry_run=True)
    assert result["deleted"] == [str(target.resolve())]
    assert target.is_file()


def test_cleanup_deletes_empty_dirs_but_never_rmtree(tracker: DiskCleanupTracker,
                                                     roots: tuple[Path, Path]) -> None:
    scratch, _temp = roots
    now = datetime.now(UTC)
    empty = scratch / "empty_dir"
    full = scratch / "full_dir"
    empty.mkdir()
    full.mkdir()
    (full / "keep.md").write_text("keep\n", encoding="utf-8")
    _age_file(empty, 90, now)
    _age_file(full, 90, now)
    assert tracker.track(empty, "scratch") is True
    assert tracker.track(full, "scratch") is True

    result = tracker.cleanup(now=now)
    assert not empty.exists()
    assert full.is_dir() and (full / "keep.md").is_file()
    assert any(str(full.resolve()) in str(item["path"]) for item in result["skipped"])


def test_delete_is_recorded_in_real_maintenance_audit(roots: tuple[Path, Path],
                                                      tmp_path: Path) -> None:
    from atlas.diagnostic_store import list_audit_events

    scratch, _temp = roots
    tracker = DiskCleanupTracker(
        roots=[scratch], state_path=tmp_path / "state-audit" / "tracked.json", audit=True,
    )
    target = scratch / "test_audit_probe_hpack58.py"
    target.write_text("audit", encoding="utf-8")
    assert tracker.track(target, "test") is True
    result = tracker.cleanup()
    assert str(target.resolve()) in result["deleted"]
    assert not target.exists()

    events = list_audit_events("disk_cleanup", limit=200)
    matching = [item for item in events
                if item["category"] == "disk_cleanup" and item["action"] == "delete"
                and item["details"].get("path") == str(target.resolve())]
    assert matching, events[:5]
    assert matching[0]["details"]["bytes"] == 5


def test_state_corruption_restores_the_backup(tracker: DiskCleanupTracker,
                                              roots: tuple[Path, Path]) -> None:
    scratch, _temp = roots
    first, second = scratch / "note-a.md", scratch / "note-b.md"
    first.write_text("a\n", encoding="utf-8")
    second.write_text("b\n", encoding="utf-8")
    assert tracker.track(first, "scratch") is True
    assert tracker.track(second, "scratch") is True
    backup = tracker.state_path.with_name(tracker.state_path.name + ".bak")
    assert backup.is_file()

    tracker.state_path.write_text("{ this is not json", encoding="utf-8")
    restored = tracker.tracked()
    assert [Path(item["path"]).name for item in restored] == ["note-a.md"]


def test_cron_control_plane_paths_are_never_tracked(tracker: DiskCleanupTracker,
                                                    tmp_path: Path) -> None:
    # Point the tracker at the real DATA_ROOT cron directory: the scheduler
    # control plane must be refused even when a root would contain it.
    from atlas.config import DATA_ROOT

    cron = DATA_ROOT / "cron"
    cron.mkdir(parents=True, exist_ok=True)
    jobs = cron / "jobs.json"
    jobs.write_text("{}", encoding="utf-8")
    scoped = DiskCleanupTracker(roots=[DATA_ROOT], state_path=tmp_path / "state2" / "t.json")
    assert scoped.guess_category(jobs) is None
    assert scoped.track(jobs, "scratch") is False
    assert scoped.guess_category(cron / "output") is None
    assert scoped.guess_category(cron / ".tick.lock") is None
