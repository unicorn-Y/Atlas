"""HPACK-19: hot-update code drift detection and the restart-required marker.

Every revision is produced by a real temporary git repository with real
commits; every marker is a real file written through the atomic writer and read
back from disk.  Corrupt input is exercised with real malformed files.
"""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime

import pytest

from atlas.api.code_skew_guard import (
    clear_on_boot,
    clear_restart_marker,
    detect_code_skew,
    mark_restart_required,
    read_restart_marker,
    record_boot_fingerprint,
    reset_boot_fingerprint,
    restart_required_state,
)

pytestmark = pytest.mark.unit


def _git(root, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _make_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "atlas-test@example.invalid")
    _git(root, "config", "user.name", "Atlas Test")
    _git(root, "config", "commit.gpgsign", "false")
    (root / "code.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _commit(root, value: str) -> str:
    (root / "code.py").write_text(f"VALUE = {value}\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", f"value {value}")
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(autouse=True)
def _fresh_boot_snapshot():
    reset_boot_fingerprint()
    yield
    reset_boot_fingerprint()


def test_record_is_idempotent_and_unchanged_checkout_reports_no_skew(tmp_path):
    repo = _make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    ref = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")

    assert detect_code_skew(repo) is None  # nothing recorded yet: never a false positive
    recorded = record_boot_fingerprint(repo)
    assert recorded == f"git:{ref}:{sha}"
    assert detect_code_skew(repo) is None

    _commit(repo, "2")
    assert record_boot_fingerprint(repo) == recorded  # first snapshot wins
    assert detect_code_skew(repo) is not None  # ... and still describes the old boot


def test_new_commit_reports_drift_with_short_labels(tmp_path):
    repo = _make_repo(tmp_path)
    boot_sha = _git(repo, "rev-parse", "HEAD")
    record_boot_fingerprint(repo)
    disk_sha = _commit(repo, "2")

    skew = detect_code_skew(repo)
    assert skew is not None
    assert skew.boot_sha == boot_sha
    assert skew.disk_sha == disk_sha
    assert skew.boot_label == boot_sha[:10]
    assert skew.disk_label == disk_sha[:10]
    assert skew.boot_fingerprint.endswith(boot_sha)
    assert skew.disk_fingerprint.endswith(disk_sha)


def test_non_git_directory_and_nested_directory_never_report_skew(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert record_boot_fingerprint(plain) is None
    assert detect_code_skew(plain) is None

    repo = _make_repo(tmp_path)
    nested = repo / "core" / "atlas"
    nested.mkdir(parents=True)
    reset_boot_fingerprint()
    assert record_boot_fingerprint(nested) is None
    assert detect_code_skew(nested) is None

    marker_path = tmp_path / "state" / "code-skew.json"
    marker = mark_restart_required("hot update", path=marker_path, project_root=repo)
    assert marker.disk_sha == _git(repo, "rev-parse", "HEAD")
    assert clear_on_boot(plain, path=marker_path) is False
    assert read_restart_marker(marker_path) is not None


def test_marker_writes_atomically_and_reads_back(tmp_path):
    repo = _make_repo(tmp_path)
    sha = _git(repo, "rev-parse", "HEAD")
    record_boot_fingerprint(repo)
    path = tmp_path / "state" / "code-skew.json"
    fixed = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)

    marker = mark_restart_required("hot update", path=path, now=fixed, project_root=repo)
    assert path.is_file()
    assert list(path.parent.glob("*.tmp")) == []
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "boot_sha": sha,
        "disk_sha": sha,
        "detected_at": fixed.isoformat(),
        "reason": "hot update",
    }
    assert read_restart_marker(path) == marker
    assert restart_required_state(path) == {
        "restart_required": True,
        "boot_sha": sha,
        "disk_sha": sha,
        "detected_at": fixed.isoformat(),
        "reason": "hot update",
    }


def test_clear_on_boot_clears_when_the_marker_matches_the_disk(tmp_path):
    repo = _make_repo(tmp_path)
    record_boot_fingerprint(repo)
    path = tmp_path / "state" / "code-skew.json"
    mark_restart_required("hot update", path=path, project_root=repo)

    assert clear_on_boot(repo, path=path) is True
    assert path.exists() is False
    assert clear_on_boot(repo, path=path) is False  # already clear
    assert restart_required_state(path)["restart_required"] is False


def test_clear_on_boot_retains_and_refreshes_when_disk_moved_again(tmp_path):
    repo = _make_repo(tmp_path)
    boot_sha = _git(repo, "rev-parse", "HEAD")
    record_boot_fingerprint(repo)
    path = tmp_path / "state" / "code-skew.json"
    mark_restart_required("hot update", path=path, project_root=repo)

    newer_sha = _commit(repo, "2")
    assert clear_on_boot(repo, path=path) is False
    retained = read_restart_marker(path)
    assert retained is not None
    assert retained.boot_sha == boot_sha
    assert retained.disk_sha == newer_sha
    assert retained.reason == "hot update"
    assert restart_required_state(path)["restart_required"] is True

    # A second boot at the now-current revision satisfies the marker.
    assert clear_on_boot(repo, path=path) is True


def test_restart_state_is_fail_safe_for_missing_and_corrupt_markers(tmp_path):
    path = tmp_path / "state" / "code-skew.json"
    assert restart_required_state(path) == {
        "restart_required": False,
        "boot_sha": None,
        "disk_sha": None,
        "reason": None,
        "detected_at": None,
    }

    path.parent.mkdir(parents=True)
    path.write_text("{not valid json", encoding="utf-8")
    assert read_restart_marker(path) is None
    assert restart_required_state(path)["restart_required"] is False
    plain = tmp_path / "plain"
    plain.mkdir()
    assert clear_on_boot(plain, path=path) is False
    assert path.is_file()  # corrupt marker is retained, not silently consumed

    path.write_text(json.dumps({"boot_sha": "abc", "disk_sha": "def"}), encoding="utf-8")
    assert read_restart_marker(path) is None  # missing required fields

    assert clear_restart_marker(path) is True
    assert clear_restart_marker(path) is False
    assert read_restart_marker(path) is None


def test_marker_write_failure_is_swallowed(tmp_path):
    repo = _make_repo(tmp_path)
    record_boot_fingerprint(repo)
    directory_as_path = tmp_path / "a-directory"
    directory_as_path.mkdir()

    marker = mark_restart_required(
        "hot update", path=directory_as_path, project_root=repo,
    )
    assert marker.reason == "hot update"
    assert marker.disk_sha == _git(repo, "rev-parse", "HEAD")
    assert read_restart_marker(directory_as_path) is None
    assert restart_required_state(directory_as_path)["restart_required"] is False


def test_marker_default_path_uses_data_root_and_config_override(tmp_path, monkeypatch):
    import atlas.config as atlas_config

    repo = _make_repo(tmp_path)
    record_boot_fingerprint(repo)
    data_root = tmp_path / "atlas-data"
    monkeypatch.setattr(atlas_config, "DATA_ROOT", data_root)

    mark_restart_required("hot update", project_root=repo)
    assert (data_root / "state" / "code-skew.json").is_file()

    class _Config:
        def get(self, key, default=None):
            if key == "runtime.code_skew.marker_path":
                return "skew/custom.json"
            return default

    monkeypatch.setattr(atlas_config, "get_config", lambda: _Config())
    mark_restart_required("hot update", project_root=repo)
    assert (data_root / "skew" / "custom.json").is_file()
