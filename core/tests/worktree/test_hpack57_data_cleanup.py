"""HPACK-57 data wipe planning: real temporary trees, protection set, links and refusals.

The tree is a real directory layout with every protected entry the contract names; links are real
symlinks and, where the host allows it, a real NTFS junction created with ``mklink /J``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from atlas.runtime.data_cleanup import (
    PROTECTED_DIR_NAMES,
    apply_data_removal,
    default_protected_paths,
    plan_data_removal,
)

pytestmark = pytest.mark.unit


def _build_home(root: Path) -> dict[str, Path]:
    protected: dict[str, Path] = {}
    for name in PROTECTED_DIR_NAMES:
        path = root / name
        path.mkdir(parents=True)
        (path / "marker.txt").write_text(name, encoding="utf-8")
        protected[name] = path
    for name in ("spawn-ledger.json", "spawn-ledger.json.lock", "gateway.lock", ".backup.lock"):
        path = root / name
        path.write_text(name, encoding="utf-8")
        protected[name] = path
    for name in ("runtime/active_sessions.lock", "cron/.tick.lock"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name, encoding="utf-8")
        protected[name] = path
    (root / "sessions.db").write_bytes(b"sqlite placeholder")
    (root / "logs").mkdir()
    (root / "logs" / "agent.log").write_text("log line\n", encoding="utf-8")
    return protected


def _try_junction(link: Path, target: Path) -> bool:
    if os.name != "nt":
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            return False
        return True
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.returncode == 0


def test_default_protection_set_is_kept_and_data_is_removable(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    protected = _build_home(root)

    plan = plan_data_removal(root)

    assert plan.ok is True
    kept = set(plan.keep)
    for relative, path in protected.items():
        assert path in kept, relative
    assert root / "sessions.db" in plan.remove
    assert root / "logs" in plan.remove
    assert not any(path in plan.remove for path in protected.values())
    assert set(plan.protected) >= set(protected.values())
    assert set(default_protected_paths(root)) >= set(protected.values())


def test_filesystem_root_is_refused(tmp_path):
    anchor = Path(tmp_path.anchor)

    plan = plan_data_removal(anchor)

    assert plan.ok is False
    assert plan.refused is not None
    assert "filesystem" in plan.refused
    assert plan.remove == ()


def test_user_home_is_refused_unless_explicitly_allowed(tmp_path):
    home = Path.home().resolve()

    refused = plan_data_removal(home)
    assert refused.ok is False
    assert refused.refused is not None and "user home" in refused.refused
    assert refused.remove == ()

    allowed = plan_data_removal(home, allow_home=True)
    assert allowed.refused is None


def test_ancestor_of_a_protected_path_is_descended_into(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    keep = root / "deep" / "nested" / "keep.txt"
    keep.parent.mkdir(parents=True)
    keep.write_text("must stay\n", encoding="utf-8")
    sibling = root / "deep" / "nested" / "other.txt"
    sibling.write_text("goes\n", encoding="utf-8")
    outer = root / "deep" / "outer.txt"
    outer.write_text("goes\n", encoding="utf-8")

    plan = plan_data_removal(root, protected=[keep])

    assert keep in plan.keep
    assert sibling in plan.remove
    assert outer in plan.remove
    assert root / "deep" not in plan.remove
    assert root / "deep" not in plan.keep


def test_link_entry_is_removed_and_its_target_survives(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me\n", encoding="utf-8")
    link = root / "escape"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        # Windows without Developer Mode: a junction is the same "directory entry only" case.
        if not _try_junction(link, outside):
            pytest.skip("host can create neither a symlink nor a junction")

    plan = plan_data_removal(root)
    assert link in plan.remove

    report = apply_data_removal(plan)

    assert report.ok is True
    assert not link.exists() and not link.is_symlink()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep me\n"


def test_junction_entry_is_removed_and_its_target_survives(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    outside = tmp_path / "junction-target"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me\n", encoding="utf-8")
    junction = root / "junction"
    if not _try_junction(junction, outside):
        pytest.skip("this host could not create a junction (mklink /J failed)")

    plan = plan_data_removal(root)
    assert junction in plan.remove

    report = apply_data_removal(plan)

    assert report.ok is True
    assert not junction.exists()
    assert (outside / "precious.txt").read_text(encoding="utf-8") == "keep me\n"


def test_apply_refuses_a_plan_that_was_refused(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    victim = root / "sessions.db"
    victim.write_text("data\n", encoding="utf-8")
    plan = plan_data_removal(Path(tmp_path.anchor))

    report = apply_data_removal(plan)

    assert report.ok is False
    assert report.refused is not None
    assert report.removed == ()
    assert victim.exists()


def test_apply_removes_planned_entries_only(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    protected = _build_home(root)
    plan = plan_data_removal(root)

    report = apply_data_removal(plan)

    assert report.ok is True
    assert report.failed == ()
    assert not (root / "sessions.db").exists()
    assert not (root / "logs").exists()
    for relative, path in protected.items():
        assert path.exists(), relative


def test_protected_path_outside_the_root_is_ignored(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("out of scope\n", encoding="utf-8")

    plan = plan_data_removal(root, protected=[outside])

    assert outside not in plan.protected
    assert outside not in plan.keep
    assert plan.ok is True
