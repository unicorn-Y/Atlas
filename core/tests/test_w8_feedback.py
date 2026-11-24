"""Message feedback HTTP surface, exercised through a local app.

``feedback_router`` is intentionally not mounted in ``application.py`` yet
(integration is the Wave 8 owner's call), so these tests build the smallest
FastAPI app that includes it. That also proves the router has no hidden
dependency on the full application lifespan.

Every test is a ``unit``: ``pyproject.toml`` sets ``addopts = "-m unit"``, and a
module-level ``pytestmark`` keeps this file from being silently deselected.
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import feedback_router

pytestmark = pytest.mark.unit


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """A throwaway ledger file; the router reads ``_path()`` on every call."""
    path = tmp_path / "message-feedback.json"
    monkeypatch.setattr(feedback_router, "_path", lambda: path)
    return path


@pytest.fixture()
def client(ledger) -> TestClient:
    app = FastAPI()
    app.include_router(feedback_router.router)
    return TestClient(app)


def _put(client: TestClient, **overrides):
    payload = {
        "conversation_id": "conv-1",
        "message_id": "msg-1",
        "rating": "negative",
        "reasons": ["task-result"],
        "note": "答非所问",
    }
    payload.update(overrides)
    return client.put("/api/feedback", json=payload)


def test_put_then_list_echoes_the_judgment(client: TestClient) -> None:
    response = _put(client)
    assert response.status_code == 200
    item = response.json()
    assert item["rating"] == "negative"
    assert item["reasons"] == ["task-result"]
    assert item["version"] == 1
    assert item["created_at"] == item["updated_at"]

    body = client.get("/api/feedback", params={"conversation_id": "conv-1"}).json()
    assert body["count"] == 1
    assert body["items"][0]["message_id"] == "msg-1"
    assert body["items"][0]["note"] == "答非所问"


def test_a_second_judgment_replaces_the_first_and_versions_increment(client: TestClient) -> None:
    first = _put(client).json()
    second = _put(client, rating="positive", reasons=[], note="").json()
    assert second["id"] == first["id"]  # identity survives an update
    assert second["version"] == 2
    assert second["created_at"] == first["created_at"]

    body = client.get("/api/feedback").json()
    assert body["count"] == 1
    assert body["items"][0]["rating"] == "positive"
    assert body["items"][0]["version"] == 2


def test_positive_feedback_drops_reason_tags_but_keeps_the_note(client: TestClient) -> None:
    item = _put(client, rating="positive", reasons=["service-stability"], note="很快").json()
    assert item["reasons"] == []
    assert item["note"] == "很快"


def test_unknown_reason_and_blank_rating_are_rejected(client: TestClient) -> None:
    assert _put(client, reasons=["not-a-tag"]).status_code == 422
    assert _put(client, rating="meh").status_code == 422
    assert _put(client, note="x" * 2001).status_code == 422
    # Nothing was written by a rejected request.
    assert client.get("/api/feedback").json()["count"] == 0


def test_trajectory_summary_is_optional_and_shape_checked(client: TestClient) -> None:
    plain = _put(client).json()
    assert plain["trajectory_summary_id"] is None

    linked = _put(
        client,
        trajectory_summary_id="traj_" + "a1b2" * 4,
        trajectory_summary={"turn": 3, "events": 42, "tools": ["read_file", "terminal"],
                            "errors": 1, "duration_ms": 1200},
    ).json()
    assert linked["trajectory_summary_id"] == "traj_" + "a1b2" * 4
    assert linked["trajectory_summary"] == {
        "turn": 3, "events": 42, "tools": ["read_file", "terminal"],
        "errors": 1, "duration_ms": 1200,
    }

    # A free-form id would be a channel for transcript text; it must be shaped.
    assert _put(client, trajectory_summary_id="this is my prompt").status_code == 422
    assert _put(client, trajectory_summary_id="traj_xyz").status_code == 422


def test_trajectory_summary_refuses_unknown_keys_and_content_like_tool_names(client: TestClient) -> None:
    assert _put(client, trajectory_summary={"transcript": "secret text"}).status_code == 422
    cleaned = _put(client, trajectory_summary={
        "tools": ["read_file", "D:/Atlas/secret.txt", "x" * 80, "read_file"],
    }).json()
    # Path-shaped and oversized entries are dropped, duplicates collapse.
    assert cleaned["trajectory_summary"]["tools"] == ["read_file"]


def test_stale_expected_version_conflicts_with_the_authoritative_item(client: TestClient) -> None:
    _put(client)
    conflict = _put(client, expected_version=99, rating="positive")
    assert conflict.status_code == 409
    detail = conflict.json()["detail"]
    assert detail["code"] == "version-conflict"
    assert detail["current"]["version"] == 1
    assert detail["actual_version"] == 1
    # The losing write did not overwrite the stored judgment.
    assert client.get("/api/feedback").json()["items"][0]["rating"] == "negative"

    ok = _put(client, expected_version=1, rating="positive")
    assert ok.status_code == 200
    assert ok.json()["version"] == 2


def test_delete_removes_the_item_and_the_audit_keeps_both_events(client: TestClient) -> None:
    _put(client)
    deleted = client.delete("/api/feedback", params={"conversation_id": "conv-1", "message_id": "msg-1"})
    assert deleted.status_code == 200
    assert deleted.json()["rating"] == "negative"
    assert client.get("/api/feedback").json()["count"] == 0

    audit = client.get("/api/feedback/audit").json()
    assert [row["event"] for row in audit["items"]] == ["delete", "put"]
    assert audit["total_events"] == 2
    assert audit["total_items"] == 0


def test_delete_of_a_missing_item_is_404(client: TestClient) -> None:
    response = client.delete("/api/feedback", params={"conversation_id": "conv-1", "message_id": "nope"})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "target-not-found"


def test_audit_counts_reasons_and_never_copies_the_note_text(client: TestClient) -> None:
    _put(client, message_id="m1", note="密钥 sk-live-123 出现在回答里")
    _put(client, message_id="m2", reasons=["task-result", "resource-cost"], note="")
    _put(client, message_id="m3", rating="positive", note="ok")

    audit = client.get("/api/feedback/audit").json()
    assert audit["positive"] == 1
    assert audit["negative"] == 2
    assert audit["by_reason"]["task-result"] == 2
    assert audit["by_reason"]["resource-cost"] == 1
    assert audit["by_reason"]["other"] == 0
    for row in audit["items"]:
        assert "note" not in row
        assert "sk-live-123" not in json.dumps(row, ensure_ascii=False)
    assert [row["note_present"] for row in audit["items"][::-1]] == [True, False, True]


def test_list_filters_compose_and_the_ledger_persists(ledger, client: TestClient) -> None:
    _put(client, conversation_id="conv-a", message_id="m1", rating="negative")
    _put(client, conversation_id="conv-a", message_id="m2", rating="positive", reasons=[])
    _put(client, conversation_id="conv-b", message_id="m3", rating="negative")

    assert client.get("/api/feedback", params={"conversation_id": "conv-a"}).json()["count"] == 2
    assert client.get("/api/feedback", params={"conversation_id": "conv-a", "rating": "positive"}).json()["count"] == 1
    assert client.get("/api/feedback", params={"message_id": "m3"}).json()["items"][0]["conversation_id"] == "conv-b"

    stored = json.loads(ledger.read_text(encoding="utf-8"))
    assert stored["version"] == 1
    assert len(stored["items"]) == 3
    assert len(stored["audit"]) == 3


def test_a_corrupt_ledger_reads_as_empty_instead_of_taking_the_route_down(ledger, client: TestClient) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("{not json", encoding="utf-8")
    assert client.get("/api/feedback").json() == {"items": [], "count": 0}
    # A write replaces the corrupt file with a valid document.
    assert _put(client).status_code == 200
    assert json.loads(ledger.read_text(encoding="utf-8"))["items"]