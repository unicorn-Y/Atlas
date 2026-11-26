"""Session picker tests against a real SQLite engine state database."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from atlas.engine.state.atlas_state import SessionDB
from atlas.tui.session_picker import SessionPicker, default_state_db_path

pytestmark = pytest.mark.unit


@pytest.fixture()
def state_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "engine" / "state.db"
    db_path.parent.mkdir(parents=True)
    now = time.time()
    with SessionDB(db_path=db_path) as db:
        db.create_session("aaa-111", "cli", model="deepseek-v3", cwd=str(tmp_path))
        db.set_session_title("aaa-111", "第一个会话")
        db.append_message("aaa-111", "user", "你好", timestamp=now - 30)
        db.append_message("aaa-111", "assistant", "你好，有什么可以帮你？", timestamp=now - 29)
        db.create_session("bbb-222", "cli", model="gpt-5", cwd=str(tmp_path))
        db.set_session_title("bbb-222", "第二个会话")
        db.append_message("bbb-222", "user", "第二个问题", timestamp=now - 10)
    return db_path


def test_list_sessions_newest_first_with_fields(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    sessions = picker.list_sessions()
    assert [session.session_id for session in sessions] == ["bbb-222", "aaa-111"]
    newest = sessions[0]
    assert newest.display_title == "第二个会话"
    assert newest.display_model == "gpt-5"
    assert newest.message_count == 1
    assert newest.source == "cli"
    assert newest.cwd == str(state_db.parent.parent)
    assert newest.updated_at > 0
    assert "第二个问题" in newest.preview


def test_render_rows_include_title_model_count_and_id(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    rows = picker.render_rows()
    assert len(rows) == 2
    assert rows[0].startswith(" 1. 第二个会话")
    assert "gpt-5" in rows[0]
    assert "1 条消息" in rows[0]
    assert "bbb-222" in rows[0]
    assert "deepseek-v3" in rows[1]
    assert "2 条消息" in rows[1]


def test_picker_opens_database_read_only(state_db: Path) -> None:
    flags: list[bool] = []

    def factory(path: Path, *, read_only: bool = True) -> Any:
        flags.append(read_only)
        return SessionDB(db_path=path, read_only=read_only)

    picker = SessionPicker(state_db, db_factory=factory)
    assert len(picker.list_sessions()) == 2
    assert picker.resume(1) is not None
    assert flags
    assert all(flags)


def test_resume_by_index_loads_transcript_preview(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    view = picker.resume(2)
    assert view is not None
    assert view.session.session_id == "aaa-111"
    assert [entry.role for entry in view.messages] == ["user", "assistant"]
    assert view.messages[0].content == "你好"
    lines = view.preview_lines()
    assert lines[0].strip().startswith("用户:")
    assert lines[1].strip().startswith("Atlas:")


def test_resume_by_exact_id_and_unique_prefix(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    exact = picker.resume("aaa-111")
    assert exact is not None and exact.session.session_id == "aaa-111"
    by_prefix = picker.resume("bbb")
    assert by_prefix is not None and by_prefix.session.session_id == "bbb-222"


def test_resume_unknown_or_ambiguous_selector_returns_none(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    assert picker.resume("missing") is None
    assert picker.resume(99) is None
    assert picker.resume("") is None


def test_missing_database_is_empty_and_not_created(tmp_path: Path) -> None:
    missing = tmp_path / "absent" / "state.db"
    picker = SessionPicker(missing)
    assert picker.available is False
    assert picker.list_sessions() == []
    assert picker.transcript("any") == []
    assert picker.resume(1) is None
    assert not missing.exists()
    assert not missing.parent.exists()


def test_new_activity_reorders_sessions(state_db: Path) -> None:
    picker = SessionPicker(state_db)
    assert picker.list_sessions()[0].session_id == "bbb-222"
    with SessionDB(db_path=state_db) as db:
        db.append_message("aaa-111", "user", "后续消息", timestamp=time.time() + 5)
    assert picker.list_sessions()[0].session_id == "aaa-111"


def test_transcript_is_limited_and_chronological(state_db: Path) -> None:
    picker = SessionPicker(state_db, preview_limit=1)
    entries = picker.transcript("aaa-111")
    assert len(entries) == 1
    assert entries[0].content == "你好，有什么可以帮你？"
    full = picker.transcript("aaa-111", limit=10)
    assert [entry.content for entry in full] == ["你好", "你好，有什么可以帮你？"]


def test_default_state_db_path_points_at_engine_state_db() -> None:
    path = default_state_db_path()
    assert path.name == "state.db"
    assert path.parent.name == "engine"
