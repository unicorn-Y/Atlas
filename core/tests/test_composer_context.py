"""G009: user composer context is durable enough to restore a historical edit."""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path

import pytest

from atlas import config
from atlas.api.run_drive import _build_user_composer_context


@pytest.mark.unit
def test_composer_context_persists_text_mentions_refs_and_attachment_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    data_root = tmp_path / "atlas-data"
    data_root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", data_root)
    image_bytes = b"\x89PNG\r\n\x1a\nimage"
    file_bytes = b"notes body"
    data = {
        "composer_text": "Review @main.ts and the attachment",
        "composer_mentions": [
            {"kind": "file", "id": "src/main.ts", "label": "main.ts", "hint": "src/main.ts"},
            {"kind": "quote", "id": "m-9", "label": "Earlier answer"},
            {"kind": "bogus", "id": "x", "label": "ignored"},
        ],
        "attachments": [
            "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii"),
        ],
        "files": [{
            "name": "notes.txt",
            "mime": "text/plain",
            "data_base64": base64.b64encode(file_bytes).decode("ascii"),
        }],
        "quoted_message_ids": ["m-9"],
    }

    context = _build_user_composer_context(
        data, "conversation-1",
        context_files=["src/main.ts"],
        context_conversations=["other-session"],
    )

    assert context is not None
    assert context["text"] == "Review @main.ts and the attachment"
    assert context["mentions"] == [
        {"kind": "file", "id": "src/main.ts", "label": "main.ts", "hint": "src/main.ts"},
        {"kind": "quote", "id": "m-9", "label": "Earlier answer"},
    ]
    assert context["refs"] == {
        "files": ["src/main.ts"], "conversations": ["other-session"], "quotes": ["m-9"],
    }
    image_digest = hashlib.sha256(image_bytes).hexdigest()
    file_digest = hashlib.sha256(file_bytes).hexdigest()
    assert context["attachments"] == [{
        "digest": image_digest, "size": len(image_bytes), "mime": "image/png",
    }]
    assert context["files"] == [{
        "digest": file_digest, "size": len(file_bytes), "name": "notes.txt", "mime": "text/plain",
    }]
    store = data_root / "engine" / "attachments"
    assert (store / image_digest[:2] / image_digest).read_bytes() == image_bytes
    assert (store / file_digest[:2] / file_digest).read_bytes() == file_bytes


@pytest.mark.unit
def test_composer_context_is_absent_without_composer_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config, "DATA_ROOT", tmp_path)
    assert _build_user_composer_context(
        {}, "conversation-1", context_files=[], context_conversations=[],
    ) is None


@pytest.mark.unit
def test_composer_context_round_trips_through_the_message_history_api(tmp_path: Path) -> None:
    from atlas.engine.session_sync import append_user_message_before_model, read_session_messages

    home = tmp_path / "engine"
    context = {
        "text": "Keep this text",
        "mentions": [{"kind": "file", "id": "src/main.ts", "label": "main.ts"}],
        "refs": {"files": ["src/main.ts"], "conversations": [], "quotes": ["m-1"]},
    }
    append_user_message_before_model(home, "conversation-1", "rendered prompt", {
        "composer_context": context,
    })

    rows = read_session_messages(home, "conversation-1")
    assert rows[0]["role"] == "user"
    assert rows[0]["metadata"]["composer_context"] == context
