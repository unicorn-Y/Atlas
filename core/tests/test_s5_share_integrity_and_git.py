from __future__ import annotations

import hashlib
import json
import subprocess

import pytest
from fastapi import HTTPException

from atlas.api import shares_router, workspace_router
from atlas.api.app_services import AppServices
from atlas.sharing import ConversationShareStore


@pytest.mark.unit
def test_share_export_filters_turns_and_attaches_sha256_manifest(tmp_path, monkeypatch):
    store = ConversationShareStore(tmp_path / "shares.sqlite3")
    created = store.create(conversation_id="conversation", title="test", base_url="https://example.test",
                           messages=[
                               {"role": "user", "content": "one"},
                               {"role": "assistant", "content": "answer one"},
                               {"role": "user", "content": "two"},
                               {"role": "assistant", "content": "answer two"},
                           ])
    token = created["url"].rsplit("/", 1)[-1]
    monkeypatch.setattr(shares_router, "ConversationShareStore", lambda: store)

    response = shares_router._share_json(token, "", turn_ids="2")
    body = json.loads(response.body)
    assert [message["content"] for message in body["messages"]] == ["two", "answer two"]
    assert body["integrity"]["algorithm"] == "sha256"
    digest = hashlib.sha256(json.dumps(body["messages"][0], ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()
    assert body["integrity"]["messages"][0] == {"index": 0, "sha256": digest}
    shares_router._verify_share_integrity(body)


@pytest.mark.unit
def test_share_integrity_rejects_tampering_and_path_traversal():
    snapshot = {"messages": [{"role": "assistant", "content": "original"}]}
    snapshot["integrity"] = shares_router._share_integrity(snapshot["messages"])
    tampered = {**snapshot, "messages": [{"role": "assistant", "content": "changed"}]}
    with pytest.raises(HTTPException, match="校验失败"):
        shares_router._verify_share_integrity(tampered)

    malicious = {"messages": [{"role": "assistant", "content": "x", "artifacts": [{"path": "../outside.txt", "content": "data"}]}]}
    with pytest.raises(HTTPException, match="路径无效"):
        shares_router._share_integrity(malicious["messages"])


@pytest.mark.unit
async def test_git_history_supports_skip_pagination(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.test"], check=True)
    for index in range(3):
        (root / "item.txt").write_text(str(index), encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "item.txt"], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", f"change {index}"], check=True)

    first = await workspace_router.get_git_history(AppServices(), str(root), limit=2, skip=0, source="current")
    second = await workspace_router.get_git_history(AppServices(), str(root), limit=2, skip=2, source="current")
    assert [item["subject"] for item in first["commits"]] == ["change 2", "change 1"]
    assert first["has_more"] is True
    assert [item["subject"] for item in second["commits"]] == ["change 0"]
    assert second["has_more"] is False
