"""DSH parity: per-session working directory is durable and workspace-bound.

DSH commits ``working-directory/change`` to the session log; a new run resumes in
the committed directory and the sandbox/permission root never moves. Atlas had
the tool and the agent-level plumbing, but the desktop run path neither persisted
the choice nor started from it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from atlas.engine.working_directory import persist_session_cwd, read_session_cwd, resume_directory

pytestmark = pytest.mark.unit


def _home(tmp_path: Path) -> Path:
    home = tmp_path / "engine"
    from atlas.engine.session_sync import _open_db

    with _open_db(home) as db:
        db.create_session("conv-1", "desktop")
    return home


def test_persist_and_read_round_trip(tmp_path: Path) -> None:
    home = _home(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sub = workspace / "sub"
    sub.mkdir()

    assert read_session_cwd("conv-1", home=home) == ""
    assert persist_session_cwd("conv-1", str(sub), home=home) is True
    assert Path(read_session_cwd("conv-1", home=home)) == sub.resolve()


def test_persist_rejects_empty_and_unknown_sessions(tmp_path: Path) -> None:
    home = _home(tmp_path)
    assert persist_session_cwd("", "C:/x", home=home) is False
    assert persist_session_cwd("conv-1", "", home=home) is False
    assert persist_session_cwd("missing", "C:/x", home=home) is False


def test_resume_admits_a_directory_inside_the_workspace(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    sub = workspace / "sub"
    sub.mkdir(parents=True)

    assert resume_directory(str(workspace), str(sub)) == str(sub.resolve())


def test_resume_refuses_missing_or_outside_directories(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    assert resume_directory(str(workspace), str(workspace / "gone")) is None
    assert resume_directory(str(workspace), str(outside)) is None
    assert resume_directory(str(workspace), "") is None
    assert resume_directory("", str(workspace)) is None


def test_resume_does_not_widen_the_workspace_for_prefix_siblings(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    sibling = tmp_path / "work-other"
    workspace.mkdir()
    sibling.mkdir()

    assert resume_directory(str(workspace), str(sibling)) is None