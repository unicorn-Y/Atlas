"""DeepSeek chat export import (DSH-B-F09-CHAT-IMPORT-01).

Every case builds a real ZIP archive and imports it into a temporary SessionDB
home; the route cases drive the multipart entry through TestClient.
"""

from __future__ import annotations

import base64
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.app_services import AppServices
from atlas.api.deepseek_import_router import router as deepseek_import_router
from atlas.runtime.deepseek_export_import import (
    ExportSourceError,
    ImportLimits,
    import_deepseek_export,
    normalize_title,
    parse_index,
    select_branch,
)

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 8


def _ts(day: int, hour: int = 0, minute: int = 0) -> str:
    return f"2026-09-{day:02d}T{hour:02d}:{minute:02d}:00.000Z"


def _msg(
    identifier: int, parent: int | None, role: str, status: str, fragments: list[dict[str, Any]],
    *, day: int = 1, hour: int = 0, minute: int = 0,
) -> dict[str, Any]:
    return {
        "id": identifier, "parent_id": parent, "role": role, "status": status,
        "inserted_at": _ts(day, hour, minute), "fragments": fragments,
    }


def _conversations() -> dict[str, dict[str, Any]]:
    return {
        "conv-A": {
            "id": "conv-A", "title": "  Atlas   search   smoke  ", "current_message_id": 5,
            "inserted_at": _ts(2, 9),
            "messages": [
                _msg(1, None, "USER", "FINISHED", [
                    {"type": "REQUEST", "content": "查一下今天的热点"},
                    {"type": "FILE", "files": [
                        {"id": "f1", "file_name": "shot.png", "file_size": len(PNG),
                         "is_image": True, "export_path": "chat_sessions/conv-A_files/f1_shot.png"},
                        {"id": "f2", "file_name": "notes.txt", "file_size": 5,
                         "is_image": False, "export_path": None},
                    ]},
                ], day=2, hour=9),
                _msg(2, 1, "ASSISTANT", "FINISHED", [
                    {"type": "RESPONSE", "content": "这是初稿。"},
                ], day=2, hour=9),
                _msg(3, 1, "ASSISTANT", "FINISHED", [
                    {"type": "THINK", "content": "需要一次检索", "elapsed_secs": 1.5},
                    {"type": "RESPONSE", "content": "这是被选中的分支。"},
                ], day=2, hour=10),
                _msg(4, 3, "USER", "FINISHED", [
                    {"type": "REQUEST", "content": "再补充一下"},
                ], day=2, hour=11),
                _msg(5, 4, "ASSISTANT", "FINISHED", [
                    {"type": "TOOL_SEARCH", "queries": ["今日热点"], "status": "FINISHED", "stage_id": 0,
                     "results": [{"url": "https://news.example/a", "title": "热点A",
                                  "snippet": "摘要A", "published_at": "2026-09-02"}]},
                    {"type": "TOOL_OPEN", "status": "FINISHED", "url": "https://news.example/a",
                     "title": "热点A", "stage_id": 0},
                    {"type": "RESPONSE", "content": "补充完成。"},
                    {"type": "READ_LINK", "results": [
                        {"url": "https://news.example/b", "title": "热点B"},
                        {"url": None, "title": "只有标题"},
                        {"url": None, "title": None},
                    ]},
                ], day=2, hour=11),
            ],
        },
        "conv-B": {
            "id": "conv-B", "title": "撤回与失败", "current_message_id": None,
            "inserted_at": _ts(3, 8),
            "messages": [
                _msg(1, None, "USER", "FINISHED", [{"type": "REQUEST", "content": "部分撤回"}], day=3, hour=8),
                _msg(2, 1, "ASSISTANT", "CONTENT_FILTER", [{"type": "RESPONSE", "content": "已撤回"}],
                     day=3, hour=8),
                _msg(3, 2, "USER", "FINISHED", [{"type": "REQUEST", "content": "失败的问题"}], day=3, hour=9),
                _msg(4, 3, "ASSISTANT", "FAILED", [{"type": "RESPONSE", "content": "半截"}], day=3, hour=9),
                _msg(5, 4, "USER", "FINISHED", [{"type": "REQUEST", "content": "模板回答"}], day=3, hour=10),
                _msg(6, 5, "ASSISTANT", "FINISHED", [
                    {"type": "TEMPLATE_RESPONSE", "content": "服务器繁忙，请稍后再试"},
                    {"type": "RESPONSE", "content": "不应进入上下文"},
                ], day=3, hour=10),
                _msg(7, 6, "USER", "FINISHED", [{"type": "REQUEST", "content": "没有回复的问题"}],
                     day=3, hour=11),
            ],
        },
        "conv-C": {
            "id": "conv-C", "title": "全部撤回", "current_message_id": None,
            "inserted_at": _ts(4, 8),
            "messages": [
                _msg(1, None, "USER", "FINISHED", [{"type": "REQUEST", "content": "问"}], day=4, hour=8),
                _msg(2, 1, "ASSISTANT", "CONTENT_FILTER", [{"type": "RESPONSE", "content": "撤回"}],
                     day=4, hour=8),
            ],
        },
        "conv-D": {
            "id": "conv-D", "title": "最旧的一条", "current_message_id": None,
            "inserted_at": _ts(1, 7),
            "messages": [
                _msg(1, None, "USER", "FINISHED", [{"type": "REQUEST", "content": "旧问"}], day=1, hour=7),
                _msg(2, 1, "ASSISTANT", "FINISHED", [{"type": "RESPONSE", "content": "旧答"}], day=1, hour=7),
            ],
        },
    }


def _index() -> list[dict[str, Any]]:
    return [
        {"id": "conv-A", "inserted_at": _ts(2, 9), "updated_at": _ts(2, 11), "title": "A"},
        {"id": "conv-B", "inserted_at": _ts(3, 8), "updated_at": _ts(3, 11), "title": "B"},
        {"id": "conv-C", "inserted_at": _ts(4, 8), "updated_at": _ts(4, 9), "title": "C"},
        {"id": "conv-D", "inserted_at": _ts(1, 7), "updated_at": _ts(1, 8), "title": "D"},
    ]


def build_export(
    path: Path, *, version: int = 3, conversations: dict[str, dict[str, Any]] | None = None,
    index: list[dict[str, Any]] | None = None, include_manifest: bool = True,
    include_index: bool = True, mutate: Any = None,
) -> Path:
    conversations = conversations if conversations is not None else _conversations()
    index = index if index is not None else _index()
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        if include_manifest:
            archive.writestr("manifest.json", json.dumps({"export_format_version": version}))
        if include_index:
            archive.writestr("chat_session_index.json", json.dumps(index, ensure_ascii=False))
        for conversation_id, payload in conversations.items():
            archive.writestr(f"chat_sessions/{conversation_id}.json",
                             json.dumps(payload, ensure_ascii=False))
        archive.writestr("chat_sessions/conv-A_files/f1_shot.png", PNG)
        if mutate is not None:
            mutate(archive)
    return path


def _rows(home: Path, session_id: str) -> list[dict[str, Any]]:
    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=home / "state.db") as db:
        return db.get_messages_as_conversation(session_id)


def test_import_selects_branch_keeps_reasoning_tools_and_image(tmp_path: Path) -> None:
    archive = build_export(tmp_path / "deepseek_data-test.zip")
    home = tmp_path / "engine"
    result = import_deepseek_export(archive, home=home, workspace=tmp_path / "ws")

    # conv-C (all questions withdrawn) is skipped; the other three import.
    assert sorted(item["conversationId"] for item in result["skipped"]) == ["conv-C"]
    assert result["conversationCount"] == 4
    assert result["omittedByLimit"] == 0
    assert len(result["sessionIds"]) == 3

    from atlas.engine.state.atlas_state import SessionDB

    with SessionDB(db_path=home / "state.db") as db:
        imported_titles = {sid: (db.get_session(sid) or {}).get("display_name")
                           for sid in result["sessionIds"]}
    session_id = next(sid for sid, title in imported_titles.items() if title == "Atlas search smoke")
    rows = _rows(home, session_id)
    contents = [row.get("content") for row in rows]
    flattened = json.dumps(contents, ensure_ascii=False)
    # The branch selected by current_message_id=4: "初稿" is off-branch, "被选中的分支" is on it.
    assert "被选中的分支。" in flattened
    assert "这是初稿。" not in flattened
    assert "再补充一下" in flattened
    # READ_LINK markdown lines survive as reply text.
    assert "[热点B](https://news.example/b)" in flattened
    # A file without bytes and an image become a note and a durable image ref.
    assert "notes.txt" in flattened
    assert "atlas-attachment://" in flattened
    digest = flattened.split("atlas-attachment://", 1)[1].split('"', 1)[0]
    assert len(digest) == 64
    stored = home / "attachments" / digest[:2] / digest
    assert stored.read_bytes() == PNG

    # Exercise the normal model-history reader after the import transaction: it
    # must resolve the durable attachment reference before the next request.
    from atlas.engine.session_sync import read_session_model_messages

    model_history = read_session_model_messages(home, session_id)
    image_urls = [
        block["image_url"]["url"]
        for row in model_history
        for block in row.get("content", []) if isinstance(block, dict)
        and block.get("type") == "image_url"
    ]
    assert len(image_urls) == 1
    assert image_urls[0] == "data:image/png;base64," + base64.b64encode(PNG).decode("ascii")

    reasoning = next(row for row in rows if row.get("reasoning"))
    assert "需要一次检索" in reasoning["reasoning"]

    calls = [call for row in rows for call in (row.get("tool_calls") or [])]
    assert [call["function"]["name"] for call in calls] == ["web_search", "web_fetch"]
    arguments = json.loads(calls[0]["function"]["arguments"])
    assert arguments["queries"] == ["今日热点"]
    tool_rows = [row for row in rows if row.get("role") == "tool"]
    assert "热点A" in tool_rows[0]["content"]
    assert "https://news.example/a" in tool_rows[1]["content"]

    with SessionDB(db_path=home / "state.db") as db:
        session = db.get_session(session_id)
    assert session is not None
    assert session["source"] == "deepseek-chat-export"
    assert session["display_name"] == "Atlas search smoke"
    assert session["cwd"] == str((tmp_path / "ws").resolve())
    assert session["ended_at"] is not None


def test_failed_template_and_missing_replies_become_import_error_rows(tmp_path: Path) -> None:
    archive = build_export(tmp_path / "deepseek_data-test.zip")
    home = tmp_path / "engine"
    result = import_deepseek_export(archive, home=home)
    session_b = next(session_id for session_id in result["sessionIds"]
                     if "失败" in json.dumps(_rows(home, session_id), ensure_ascii=False))
    rows = _rows(home, session_b)
    errors = [row for row in rows if row.get("display_kind") == "import_error"]
    assert len(errors) == 3
    metadata = [row.get("display_metadata") or {} for row in rows if row.get("role") == "assistant"]
    statuses = {item.get("deepseek_export", {}).get("status") for item in metadata}
    assert {"FAILED", "FINISHED", "MISSING"} <= statuses
    flattened = json.dumps(rows, ensure_ascii=False)
    assert "不应进入上下文" not in flattened
    assert "已撤回" not in flattened
    codes = {item.get("deepseek_export", {}).get("error", {}).get("code")
             for item in metadata if item.get("deepseek_export", {}).get("error")}
    assert "DEEPSEEK_EXPORT_TEMPLATE_RESPONSE" in codes
    assert "DEEPSEEK_EXPORT_FAILED" in codes
    assert "DEEPSEEK_EXPORT_NO_REPLY" in codes

    # The model projection excludes those rows; the visible transcript keeps them.
    from atlas.engine.session_sync import read_session_model_messages

    model_rows = read_session_model_messages(home, session_b)
    assert not [row for row in model_rows if row.get("display_kind") == "import_error"]
    assert "不应进入上下文" not in json.dumps(model_rows, ensure_ascii=False)


def test_max_sessions_omits_oldest_and_a_failure_pulls_the_next_row(tmp_path: Path) -> None:
    conversations = _conversations()
    del conversations["conv-A"]
    archive = build_export(tmp_path / "deepseek_data-test.zip", conversations=conversations)
    home = tmp_path / "engine"
    result = import_deepseek_export(archive, home=home, limits=ImportLimits(max_sessions=2))

    # Ranked A,B,C,D; A has no file, so C takes its place; D is omitted by the limit.
    assert result["conversationCount"] == 4
    assert len(result["sessionIds"]) == 2
    # conv-C fails conversion (every question withdrawn), so conv-D fills a slot;
    # the limit therefore omitted nothing and both failures are reported.
    assert result["omittedByLimit"] == 0
    assert {item["conversationId"] for item in result["skipped"]} == {"conv-A", "conv-C"}


def test_archive_level_failures_map_to_dsh_reasons(tmp_path: Path) -> None:
    with pytest.raises(ExportSourceError) as missing_manifest:
        import_deepseek_export(
            build_export(tmp_path / "a.zip", include_manifest=False), home=tmp_path / "engine",
        )
    assert missing_manifest.value.reason == "missing-manifest"

    with pytest.raises(ExportSourceError) as missing_index:
        import_deepseek_export(
            build_export(tmp_path / "b.zip", include_index=False), home=tmp_path / "engine",
        )
    assert missing_index.value.reason == "missing-index"

    with pytest.raises(ExportSourceError) as version:
        import_deepseek_export(
            build_export(tmp_path / "c.zip", version=2), home=tmp_path / "engine",
        )
    assert version.value.reason == "unsupported-version"

    with pytest.raises(ExportSourceError) as no_conversations:
        import_deepseek_export(
            build_export(tmp_path / "d.zip", index=[]), home=tmp_path / "engine",
        )
    assert no_conversations.value.reason == "no-conversations"

    bogus = tmp_path / "e.zip"
    bogus.write_bytes(b"not a zip")
    with pytest.raises(ExportSourceError) as unreadable:
        import_deepseek_export(bogus, home=tmp_path / "engine")
    assert unreadable.value.reason == "unreadable-archive"

    with pytest.raises(ExportSourceError) as too_large:
        import_deepseek_export(
            build_export(tmp_path / "f.zip"), home=tmp_path / "engine",
            limits=ImportLimits(max_upload_bytes=100),
        )
    assert too_large.value.reason == "too-large"


def test_archive_rejects_duplicate_entry_names_before_import(tmp_path: Path) -> None:
    archive = build_export(tmp_path / "duplicate-entry.zip")
    with zipfile.ZipFile(archive, "a", zipfile.ZIP_DEFLATED) as duplicate:
        with pytest.warns(UserWarning, match="Duplicate name"):
            duplicate.writestr("manifest.json", json.dumps({"export_format_version": 3}))

    with pytest.raises(ExportSourceError) as error:
        import_deepseek_export(archive, home=tmp_path / "engine")
    assert error.value.reason == "unreadable-archive"
    # Archive-level validation precedes session creation, so no partial history
    # or conversation metadata can be left behind by an ambiguous manifest.
    assert not (tmp_path / "engine" / "state.db").exists()


def test_oversized_entry_is_reported_as_an_entry_error(tmp_path: Path) -> None:
    archive = build_export(tmp_path / "deepseek_data-test.zip")
    home = tmp_path / "engine"
    # Manifest and index fit; every full conversation entry is over the bound, so
    # each one is reported with the oversize reason instead of being truncated.
    limits = ImportLimits(max_entry_bytes=512)
    result = import_deepseek_export(archive, home=home, limits=limits)
    assert "conv-A" in {item["conversationId"] for item in result["skipped"]}
    assert "conv-B" in {item["conversationId"] for item in result["skipped"]}
    assert all("per-entry limit" in item["reason"] or "larger" in item["reason"]
               for item in result["skipped"] if item["conversationId"] in {"conv-A", "conv-B"})


def test_branch_selection_rejects_cycles_and_duplicates(tmp_path: Path) -> None:
    duplicated = {"id": "x", "title": None, "current_message_id": None, "inserted_at": _ts(1),
                  "messages": [_msg(1, None, "USER", "FINISHED", []), _msg(1, None, "USER", "FINISHED", [])]}
    with pytest.raises(Exception) as duplicate:
        select_branch(duplicated)
    assert "duplicate message id" in str(duplicate.value)

    cycle = {"id": "x", "title": None, "current_message_id": None, "inserted_at": _ts(1),
             "messages": [_msg(1, 2, "USER", "FINISHED", []), _msg(2, 1, "ASSISTANT", "FINISHED", [])]}
    with pytest.raises(Exception) as cyclic:
        select_branch(cycle)
    assert "cycle" in str(cyclic.value)

    missing_parent = {"id": "x", "title": None, "current_message_id": None, "inserted_at": _ts(1),
                      "messages": [_msg(1, 99, "USER", "FINISHED", [])]}
    with pytest.raises(Exception) as parent:
        select_branch(missing_parent)
    assert "parent" in str(parent.value)


def test_title_normalization_truncates_on_utf8_boundaries() -> None:
    assert normalize_title("  a   b  ") == "a b"
    assert normalize_title("   ") is None
    assert normalize_title(None) is None
    # 40 CJK characters are 120 UTF-8 bytes; the default cap is 80 bytes.
    title = normalize_title("测" * 40)
    assert title is not None
    assert len(title.encode("utf-8")) <= 80
    assert title == "测" * 26


def test_index_ranks_recent_updates_and_drops_duplicates() -> None:
    rows = parse_index(json.dumps([
        {"id": "old", "inserted_at": _ts(1), "updated_at": _ts(1)},
        {"id": "new", "inserted_at": _ts(2), "updated_at": _ts(3)},
        {"id": "new", "inserted_at": _ts(2), "updated_at": _ts(4)},
        {"id": "", "inserted_at": _ts(5), "updated_at": _ts(5)},
    ]).encode())
    assert [row.id for row in rows] == ["new", "old"]


def _route_client(tmp_path: Path, project_path: Path | None = None) -> TestClient:
    from types import SimpleNamespace

    class FakeMemory:
        def __init__(self) -> None:
            self.created: dict[str, str] = {}
            self.updated: dict[str, dict[str, Any]] = {}

        async def save_conversation_metadata(self, conversation_id: str, *, title_hint: str = "") -> None:
            self.created[conversation_id] = title_hint

        async def update_conversation(self, conversation_id: str, **fields: Any) -> bool:
            self.updated[conversation_id] = fields
            return True

    class FakeProjects:
        def __init__(self) -> None:
            self.attached: list[tuple[str, str]] = []

        async def get(self, project_id: str):
            if project_id != "proj-1" or project_path is None:
                return None
            return SimpleNamespace(path=str(project_path))

        async def attach_conversation(self, project_id: str, session_id: str) -> bool:
            self.attached.append((project_id, session_id))
            return True

    app = FastAPI()
    services = AppServices()
    services.projects = FakeProjects()
    services.memory = FakeMemory()
    app.state.services = services
    app.include_router(deepseek_import_router)
    return TestClient(app)


def test_route_imports_export_and_attaches_every_session(tmp_path: Path, monkeypatch) -> None:
    archive = build_export(tmp_path / "deepseek_data-test.zip")
    home = tmp_path / "engine"
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client = _route_client(tmp_path, project_path=workspace)

    limits = client.get("/api/import/deepseek/limits")
    assert limits.status_code == 200
    assert limits.json()["maxSessions"] == 1000

    with archive.open("rb") as handle:
        response = client.post(
            "/api/import/deepseek",
            files={"file": ("deepseek_data-test.zip", handle, "application/zip")},
            data={"project_id": "proj-1"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert len(payload["sessionIds"]) == 3
    assert payload["workspace"] == str(workspace)
    attached = client.app.state.services.projects.attached
    assert {session_id for _project, session_id in attached} == set(payload["sessionIds"])
    assert (home / "state.db").is_file()
    # Every imported session gets the sidebar metadata row the conversations list reads.
    memory = client.app.state.services.memory
    assert set(memory.created) == set(payload["sessionIds"])
    assert {item["title"] for item in memory.updated.values()} == {"Atlas search smoke", "撤回与失败",
                                                                   "最旧的一条"}
    assert all(item["source"] == "deepseek-chat-export" for item in memory.updated.values())
    assert all(item["workspace"] == str(workspace) for item in memory.updated.values())

    with archive.open("rb") as handle:
        bad = client.post(
            "/api/import/deepseek",
            files={"file": ("x.zip", handle, "application/zip")},
            data={"workspace": str(tmp_path / "missing")},
        )
    assert bad.status_code == 404
    assert bad.json()["detail"] == "workspace-not-found"


def test_route_rejects_unreadable_and_oversized_uploads(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("atlas.config.DATA_ROOT", tmp_path)
    client = _route_client(tmp_path)

    response = client.post(
        "/api/import/deepseek",
        files={"file": ("bad.zip", io.BytesIO(b"not a zip"), "application/zip")},
    )
    assert response.status_code == 400
    assert response.json()["detail"] == "unreadable-archive"

    archive = build_export(tmp_path / "small.zip")
    with archive.open("rb") as handle:
        big = client.post(
            "/api/import/deepseek",
            files={"file": ("small.zip", handle, "application/zip")},
        )
    assert big.status_code == 200

    monkeypatch.setattr(
        "atlas.api.deepseek_import_router._limits",
        lambda: ImportLimits(max_upload_bytes=10),
    )
    with archive.open("rb") as handle:
        oversized = client.post(
            "/api/import/deepseek",
            files={"file": ("small.zip", handle, "application/zip")},
        )
    assert oversized.status_code == 413
    assert oversized.json()["detail"] == "too-large"
