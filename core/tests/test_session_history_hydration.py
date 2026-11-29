from __future__ import annotations

import json
from pathlib import Path

from atlas.engine.kernel.edit import EditManager
from atlas.engine.session_hydration import (
    file_part_to_content_block,
    hydrate_message_history_from_session,
    hydrate_read_file_state_from_session,
    hydrate_tool_search_content,
    hydrate_tool_search_state_from_session,
    persisted_token_usage_baseline,
    read_file_state_from_messages,
    read_persisted_token_usage_baseline,
    select_tool_parts_for_history,
    tool_search_state_from_messages,
)
from atlas.engine.session_sync import _open_db, append_session_message, read_session_model_messages
from atlas.fs.observation_policy import file_version


def _seed(home: Path, session_id: str) -> None:
    with _open_db(home) as db:
        db.ensure_session(session_id, "api_server")


def _append_message(home: Path, session_id: str, role: str, content, metadata=None):
    return append_session_message(home, session_id, role, content, metadata)


def _append_read_pair(home: Path, session_id: str, path: str, *, call_id: str = "read-1") -> None:
    _append_message(
        home,
        session_id,
        "assistant",
        "",
        {
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "local_file",
                        "arguments": json.dumps({"action": "read", "path": path}),
                    },
                }
            ],
        },
    )
    _append_message(
        home,
        session_id,
        "tool",
        json.dumps(
            {"path": path, "content": Path(path).read_text(encoding="utf-8"), "complete": True}
        ),
        {"tool_name": "local_file", "tool_call_id": call_id},
    )


def test_select_tool_parts_dedupes_last_and_sorts_by_block_index():
    parts = [
        {"callID": "b", "blockIndex": 1, "name": "second"},
        {"callID": "a", "blockIndex": 0, "name": "first"},
        {"callID": "a", "blockIndex": 2, "name": "first-final"},
    ]
    selected = select_tool_parts_for_history(parts)
    assert [part["callID"] for part in selected] == ["b", "a"]
    assert selected[-1]["name"] == "first-final"


def test_file_part_to_content_block_converts_image_pdf_text_and_generic():
    image = file_part_to_content_block(
        {
            "type": "file",
            "mime": "image/png",
            "filename": "shot.png",
            "data": "data:image/png;base64,AAAA",
        }
    )
    assert image == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,AAAA"},
    }
    pdf = file_part_to_content_block(
        {
            "type": "file",
            "mime": "application/pdf",
            "filename": "doc.pdf",
            "data": "data:application/pdf;base64,AAAA",
        }
    )
    assert pdf == {
        "type": "file",
        "file": {"filename": "doc.pdf", "file_data": "data:application/pdf;base64,AAAA"},
    }
    text = file_part_to_content_block(
        {
            "type": "file",
            "mime": "text/plain",
            "filename": "note.txt",
            "data": "hello",
        }
    )
    assert text == {"type": "text", "text": "hello"}
    generic = file_part_to_content_block(
        {
            "type": "file",
            "mime": "application/octet-stream",
            "filename": "blob.bin",
        }
    )
    assert generic == {"type": "text", "text": "[Attached application/octet-stream: blob.bin]"}
    assert file_part_to_content_block({"type": "text", "text": "kept"}) == {
        "type": "text",
        "text": "kept",
    }
    provider_file = {
        "type": "input_file",
        "file_data": "atlas-attachment://" + "a" * 64,
    }
    assert file_part_to_content_block(provider_file) == provider_file


def test_message_history_hydration_pairs_results_in_call_order():
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "b",
                    "type": "function",
                    "function": {"name": "tool_b", "arguments": "{}"},
                    "index": 1,
                },
                {
                    "id": "a",
                    "type": "function",
                    "function": {"name": "tool_a", "arguments": "{}"},
                    "index": 0,
                },
            ],
        },
        {"role": "tool", "tool_call_id": "b", "content": "result-b", "tool_name": "tool_b"},
        {"role": "tool", "tool_call_id": "a", "content": "result-a", "tool_name": "tool_a"},
    ]
    hydrated = hydrate_message_history_from_session(messages)
    assert [item["role"] for item in hydrated] == ["assistant", "tool", "tool"]
    assert [item["tool_calls"][0]["id"] for item in hydrated if item["role"] == "assistant"] == [
        "a"
    ]
    assert [item["tool_call_id"] for item in hydrated if item["role"] == "tool"] == ["a", "b"]


def test_read_session_model_messages_restores_canonical_tool_order(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "order-session")
    _append_message(
        home,
        "order-session",
        "assistant",
        "",
        {
            "tool_calls": [
                {
                    "id": "b",
                    "type": "function",
                    "function": {"name": "tool_b", "arguments": "{}"},
                    "index": 1,
                },
                {
                    "id": "a",
                    "type": "function",
                    "function": {"name": "tool_a", "arguments": "{}"},
                    "index": 0,
                },
            ],
        },
    )
    # Durable result order deliberately follows the declaration order, not the
    # canonical block order; hydration restores the provider pairing order.
    _append_message(
        home,
        "order-session",
        "tool",
        "result-b",
        {
            "tool_name": "tool_b",
            "tool_call_id": "b",
        },
    )
    _append_message(
        home,
        "order-session",
        "tool",
        "result-a",
        {
            "tool_name": "tool_a",
            "tool_call_id": "a",
        },
    )
    messages = read_session_model_messages(home, "order-session")
    assert [item["role"] for item in messages] == ["assistant", "tool", "tool"]
    assert [call["id"] for call in messages[0]["tool_calls"]] == ["a", "b"]
    assert [item["tool_call_id"] for item in messages[1:]] == ["a", "b"]


def test_hydrate_tool_search_content_validates_persisted_blocks():
    assert hydrate_tool_search_content(
        '[{"type":"text","text":"first"},{"type":"tool_reference","toolName":"read_file"}]'
    ) == [
        {"type": "text", "text": "first"},
        {"type": "tool_reference", "toolName": "read_file"},
    ]
    assert hydrate_tool_search_content('[{"type":"tool_reference","toolName":""}]') is None
    assert hydrate_tool_search_content("not json") is None
    assert hydrate_tool_search_content([]) is None


def test_read_file_state_from_messages_records_full_reads_and_versions(tmp_path):
    a_path = str(tmp_path / "a.py")
    b_path = str(tmp_path / "b.py")
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "read-1",
                    "type": "function",
                    "function": {
                        "name": "local_file",
                        "arguments": json.dumps(
                            {
                                "action": "read",
                                "path": a_path,
                            }
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "read-1",
            "content": "print(1)",
            "tool_name": "local_file",
            "display_metadata": {"file_version": {"exists": True, "is_file": True}},
        },
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "page-1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps(
                            {
                                "path": b_path,
                                "offset": 20,
                                "limit": 10,
                            }
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "page-1",
            "content": "page",
            "tool_name": "read_file",
        },
    ]
    state = read_file_state_from_messages(messages, workspace=str(tmp_path))
    assert state[a_path]["complete"] is True
    assert state[a_path]["version"] == {"exists": True, "is_file": True}
    assert state[b_path]["complete"] is False


def test_hydrate_read_file_state_restores_edit_manager(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "read-session")
    target = tmp_path / "hello.txt"
    target.write_bytes(b"hello world\n")
    version = file_version(target).as_dict()

    from atlas.engine.session_sync import record_file_observation

    record_file_observation(home, "read-session", str(target), version)
    _append_read_pair(home, "read-session", str(target))

    manager = EditManager(tmp_path)
    result = hydrate_read_file_state_from_session(home, "read-session", manager)
    assert result["restored_count"] == 1
    assert result["skipped_stale_count"] == 0
    assert str(target).casefold() in {key.casefold() for key in manager.reads}
    # A cold-resumed editor may modify the previously read file without a
    # spurious READ_REQUIRED refusal.
    assert manager._existing(target).text == "hello world\n"


def test_hydrate_read_file_state_keeps_stale_file_unread(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "stale-session")
    target = tmp_path / "stale.txt"
    target.write_text("before\n", encoding="utf-8")
    version = file_version(target).as_dict()

    from atlas.engine.session_sync import record_file_observation

    record_file_observation(home, "stale-session", str(target), version)
    _append_read_pair(home, "stale-session", str(target))
    target.write_text("changed externally\n", encoding="utf-8")

    manager = EditManager(tmp_path)
    result = hydrate_read_file_state_from_session(home, "stale-session", manager)
    assert result["restored_count"] == 0
    assert result["skipped_stale_count"] == 1
    assert not manager.reads


def test_hydrate_tool_search_state_restores_announcement_and_discovered_tools(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "search-session")
    payload = {
        "queries": ["browser"],
        "total_available": 2,
        "results": [{"query": "browser", "matches": ["browser_navigate"]}],
        "tools": {
            "browser_navigate": {"source": "atlas", "description": "navigate", "required": []},
            "computer_click": {"source": "atlas", "description": "click", "required": []},
        },
    }
    _append_message(
        home,
        "search-session",
        "assistant",
        "",
        {
            "tool_calls": [
                {
                    "id": "ts-1",
                    "type": "function",
                    "function": {
                        "name": "tool_search",
                        "arguments": json.dumps({"queries": ["browser"]}),
                    },
                }
            ]
        },
    )
    _append_message(
        home,
        "search-session",
        "tool",
        json.dumps(payload),
        {"tool_name": "tool_search", "tool_call_id": "ts-1"},
    )

    state = hydrate_tool_search_state_from_session(home, "search-session")
    assert state["called"] is True
    assert state["mode"] == "local"
    assert state["announcement"]["addedNames"] == ["browser_navigate", "computer_click"]
    assert set(state["discovered"]) == {"browser_navigate", "computer_click"}
    assert state["loadedToolCallIds"] == ["ts-1"]

    replay = tool_search_state_from_messages(
        [
            {"role": "tool", "tool_name": "tool_search", "content": json.dumps(payload)},
        ]
    )
    assert replay["announcement"]["addedNames"] == ["browser_navigate", "computer_click"]


def test_persisted_token_usage_baseline_pure_and_from_session(tmp_path):
    assert persisted_token_usage_baseline(
        [
            {"input_tokens": 10, "output_tokens": 1},
            {
                "input_tokens": 1200,
                "output_tokens": 300,
                "cache_read_tokens": 90,
                "cache_write_tokens": 5,
                "reasoning_tokens": 20,
            },
        ]
    ) == {
        "input_tokens": 1200,
        "output_tokens": 300,
        "cache_read_tokens": 90,
        "cache_write_tokens": 5,
        "reasoning_tokens": 20,
        "context_usage_tokens": 1500,
    }
    assert (
        persisted_token_usage_baseline({"input": 500, "output": 100})["context_usage_tokens"] == 600
    )
    assert persisted_token_usage_baseline([]) is None

    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "usage-session")
    with _open_db(home) as db:
        db.update_token_counts(
            "usage-session",
            input_tokens=1200,
            output_tokens=300,
            cache_read_tokens=100,
            cache_write_tokens=7,
            reasoning_tokens=11,
            api_call_count=1,
        )
    baseline = read_persisted_token_usage_baseline(home, "usage-session")
    assert baseline["input_tokens"] == 1200
    assert baseline["output_tokens"] == 300
    assert baseline["cache_read_tokens"] == 100
    assert baseline["context_usage_tokens"] == 1500
    assert baseline["total_input_tokens"] == 1200
    assert baseline["total_api_call_count"] == 1
    assert baseline["source"] == "session_model_usage"


def test_read_session_model_messages_hydrates_tool_and_file_parts(tmp_path):
    home = tmp_path / "engine"
    home.mkdir()
    _seed(home, "resume-session")
    target = tmp_path / "note.txt"
    target.write_text("note body\n", encoding="utf-8")
    version = file_version(target).as_dict()

    from atlas.engine.session_sync import record_file_observation

    record_file_observation(home, "resume-session", str(target), version)
    _append_message(
        home,
        "resume-session",
        "user",
        [
            {"type": "file", "mime": "text/plain", "filename": "note.txt", "data": "note body"},
        ],
    )
    _append_read_pair(home, "resume-session", str(target))

    messages = read_session_model_messages(home, "resume-session")
    assert messages[0]["content"] == [{"type": "text", "text": "note body"}]
    assert [item["role"] for item in messages[1:]] == ["assistant", "tool"]
    resumed = hydrate_read_file_state_from_session(home, "resume-session")
    assert resumed["files"][str(target)]["version"] == version
    assert resumed["restored_count"] == 0  # no edit manager supplied
