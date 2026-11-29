"""Feedback ticket store/router contract on an isolated ``DATA_ROOT``.

Every test is a ``unit``: ``pyproject.toml`` sets ``addopts = "-m unit"`` and a
module-level ``pytestmark`` keeps this file from being silently deselected.
The router is not mounted through ``application.py`` here by design -- a bare
FastAPI app proves it has no dependency on the full server lifespan.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import config
from atlas.api.feedback_tickets_router import router as tickets_router
from atlas.feedback import tickets

pytestmark = pytest.mark.unit


@pytest.fixture()
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "atlas-root"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_ROOT", root)
    return root


@pytest.fixture()
def client(data_root) -> TestClient:
    app = FastAPI()
    app.include_router(tickets_router)
    return TestClient(app)


def _create(client: TestClient, **overrides):
    payload = {
        "title": "导出对话失败",
        "body": "点击导出按钮没有任何反应。",
        "category": "bug",
    }
    payload.update(overrides)
    return client.post("/api/feedback/tickets", json=payload)


def test_create_list_get_round_trip(client: TestClient, data_root) -> None:
    created = _create(client)
    assert created.status_code == 201
    ticket = created.json()
    assert ticket["id"].startswith("ft_")
    assert ticket["status"] == "open"
    assert ticket["category"] == "bug"
    assert ticket["attachment_paths"] == []
    assert ticket["diagnostics"] is None
    assert ticket["created_at"] == ticket["updated_at"]

    listed = client.get("/api/feedback/tickets")
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 1
    assert body["limit"] == tickets.DEFAULT_LIST_LIMIT
    assert body["items"][0]["id"] == ticket["id"]

    detail = client.get(f"/api/feedback/tickets/{ticket['id']}")
    assert detail.status_code == 200
    assert detail.json()["body"] == "点击导出按钮没有任何反应。"

    # The database really lives under the temporary DATA_ROOT.
    assert (data_root / "data" / "feedback-tickets.db").is_file()


def test_list_filters_search_and_pagination(client: TestClient) -> None:
    first = _create(client).json()
    second = _create(
        client, title="希望支持批量导出", body="一次只能导出一个会话。", category="feature"
    ).json()
    _create(client, title="启动很慢", body="冷启动需要十秒。", category="performance")
    assert (
        client.put(
            f"/api/feedback/tickets/{second['id']}", json={"status": "in_progress"}
        ).status_code
        == 200
    )

    by_status = client.get("/api/feedback/tickets", params={"status": "open"}).json()
    assert by_status["count"] == 2
    assert first["id"] in {item["id"] for item in by_status["items"]}
    assert second["id"] not in {item["id"] for item in by_status["items"]}

    by_category = client.get("/api/feedback/tickets", params={"category": "performance"})
    assert by_category.json()["count"] == 1
    assert by_category.json()["items"][0]["title"] == "启动很慢"

    by_search = client.get("/api/feedback/tickets", params={"q": "批量导出"}).json()
    assert by_search["count"] == 1
    assert by_search["items"][0]["id"] == second["id"]

    paged = client.get("/api/feedback/tickets", params={"limit": 1, "offset": 1}).json()
    assert paged["count"] == 3  # total before pagination
    assert len(paged["items"]) == 1
    assert paged["limit"] == 1
    assert paged["offset"] == 1


def test_status_lifecycle_and_invalid_transitions(client: TestClient) -> None:
    ticket_id = _create(client).json()["id"]

    for target in ("in_progress", "resolved", "closed"):
        response = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": target})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == target

    # closed is terminal except for an explicit reopen.
    blocked = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": "resolved"})
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert detail["code"] == "invalid-transition"
    assert detail["from"] == "closed"
    assert detail["to"] == "resolved"
    assert detail["allowed"] == ["open"]

    reopened = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": "open"})
    assert reopened.status_code == 200
    assert reopened.json()["status"] == "open"

    # Re-requesting the current status is a no-op, not an invalid transition.
    same = client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": "open"})
    assert same.status_code == 200
    assert same.json()["updated_at"] >= same.json()["created_at"]


def test_update_fields_clear_diagnostics_and_validation(client: TestClient) -> None:
    ticket_id = _create(client).json()["id"]

    updated = client.put(
        f"/api/feedback/tickets/{ticket_id}",
        json={
            "title": "导出对话失败（已补充）",
            "body": "补充：只在 Windows 上出现。",
            "category": "usage",
            "diagnostics": {"app_version": "0.1.1", "checks": ["logs", "config"]},
        },
    )
    assert updated.status_code == 200
    ticket = updated.json()
    assert ticket["title"] == "导出对话失败（已补充）"
    assert ticket["category"] == "usage"
    assert ticket["diagnostics"] == {
        "app_version": "0.1.1",
        "checks": ["logs", "config"],
    }
    assert ticket["updated_at"] > ticket["created_at"]

    cleared = client.put(
        f"/api/feedback/tickets/{ticket_id}",
        json={"diagnostics": None, "body": ""},
    ).json()
    assert cleared["diagnostics"] is None
    assert cleared["body"] == ""

    assert (
        client.put(f"/api/feedback/tickets/{ticket_id}", json={"title": "   "}).status_code == 422
    )
    assert client.put(f"/api/feedback/tickets/{ticket_id}", json={}).status_code == 422
    assert (
        client.put(f"/api/feedback/tickets/{ticket_id}", json={"status": "done"}).status_code == 422
    )
    assert (
        client.put(f"/api/feedback/tickets/{ticket_id}", json={"unknown": "x"}).status_code == 422
    )
    assert _create(client, category="security").status_code == 422


def test_unknown_ticket_is_404_everywhere(client: TestClient) -> None:
    missing = "ft_00000000000000000000000000000000"
    assert client.get(f"/api/feedback/tickets/{missing}").status_code == 404
    assert (
        client.put(f"/api/feedback/tickets/{missing}", json={"status": "in_progress"}).status_code
        == 404
    )
    assert client.delete(f"/api/feedback/tickets/{missing}").status_code == 404
    assert (
        client.post(
            f"/api/feedback/tickets/{missing}/attachments",
            json={"path": "data/x.log"},
        ).status_code
        == 404
    )
    # The id shape is validated before the store is consulted.
    assert client.get("/api/feedback/tickets/not an id").status_code == 422


def test_attachments_are_validated_data_root_paths(client: TestClient, data_root) -> None:
    ticket_id = _create(client).json()["id"]
    logs = data_root / "data" / "logs"
    logs.mkdir(parents=True)
    log_file = logs / "run.log"
    log_file.write_bytes(b"diagnostic log bytes")
    relative_file = logs / "relative.log"
    relative_file.write_bytes(b"relative bytes")
    outside = data_root.parent / "outside.txt"
    outside.write_bytes(b"nope")

    absolute = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(log_file)}
    )
    assert absolute.status_code == 200, absolute.text
    assert absolute.json()["attachment_paths"] == [str(log_file.resolve())]

    relative = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments",
        json={"path": "data/logs/relative.log"},
    )
    assert relative.status_code == 200, relative.text
    assert relative.json()["attachment_paths"] == [
        str(log_file.resolve()),
        str(relative_file.resolve()),
    ]

    duplicate = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(log_file)}
    )
    assert duplicate.status_code == 422
    assert "已记录" in duplicate.json()["detail"]

    missing = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments",
        json={"path": str(logs / "missing.log")},
    )
    assert missing.status_code == 422
    assert "不存在" in missing.json()["detail"]

    escaped = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(outside)}
    )
    assert escaped.status_code == 422
    assert "DATA_ROOT" in escaped.json()["detail"]

    directory = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(logs)}
    )
    assert directory.status_code == 422
    assert "文件" in directory.json()["detail"]

    # Empty path is rejected by request validation before the store runs.
    empty = client.post(f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": ""})
    assert empty.status_code == 422


def test_attachment_size_and_count_limits(client: TestClient, data_root, monkeypatch) -> None:
    ticket_id = _create(client).json()["id"]
    store_dir = data_root / "data" / "attachments"
    store_dir.mkdir(parents=True)
    small = store_dir / "small.bin"
    small.write_bytes(b"abc")
    big = store_dir / "big.bin"
    big.write_bytes(b"a" * 8)

    monkeypatch.setattr(tickets, "MAX_ATTACHMENT_BYTES", 4)
    too_big = client.post(f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(big)})
    assert too_big.status_code == 422
    assert "大小上限" in too_big.json()["detail"]

    monkeypatch.setattr(tickets, "MAX_ATTACHMENT_BYTES", 1024)
    monkeypatch.setattr(tickets, "MAX_ATTACHMENTS", 2)
    assert (
        client.post(
            f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(small)}
        ).status_code
        == 200
    )
    second = store_dir / "second.bin"
    second.write_bytes(b"x")
    assert (
        client.post(
            f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(second)}
        ).status_code
        == 200
    )
    third = store_dir / "third.bin"
    third.write_bytes(b"y")
    over_limit = client.post(
        f"/api/feedback/tickets/{ticket_id}/attachments", json={"path": str(third)}
    )
    assert over_limit.status_code == 422
    assert "最多" in over_limit.json()["detail"]


def test_comments_and_events_form_a_durable_timeline(client: TestClient) -> None:
    ticket_id = _create(client).json()["id"]

    created = client.get(f"/api/feedback/tickets/{ticket_id}/events")
    assert created.status_code == 200
    assert [item["kind"] for item in created.json()["items"]] == ["created"]
    assert created.json()["items"][0]["to_status"] == "open"

    added = client.post(
        f"/api/feedback/tickets/{ticket_id}/comments",
        json={"body": "补充复现步骤。", "author": "user"},
    )
    assert added.status_code == 201, added.text
    comment = added.json()
    assert comment["ticket_id"] == ticket_id
    assert comment["body"] == "补充复现步骤。"

    listed = client.get(f"/api/feedback/tickets/{ticket_id}/comments")
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    assert listed.json()["items"][0]["id"] == comment["id"]

    moved = client.put(
        f"/api/feedback/tickets/{ticket_id}", json={"status": "in_progress"}
    )
    assert moved.status_code == 200
    events = client.get(f"/api/feedback/tickets/{ticket_id}/events").json()["items"]
    assert [item["kind"] for item in events] == ["created", "comment", "status"]
    status_event = events[-1]
    assert status_event["from_status"] == "open"
    assert status_event["to_status"] == "in_progress"
    # A comment refreshes the ticket's activity timestamp without changing status.
    assert moved.json()["updated_at"] >= comment["created_at"]

    assert (
        client.post(
            f"/api/feedback/tickets/{ticket_id}/comments", json={"body": "   "}
        ).status_code
        == 422
    )


def test_comment_events_and_attachments_reject_missing_ticket(client: TestClient) -> None:
    missing = "ft_00000000000000000000000000000000"
    assert client.get(f"/api/feedback/tickets/{missing}/comments").status_code == 404
    assert client.get(f"/api/feedback/tickets/{missing}/events").status_code == 404
    assert (
        client.post(
            f"/api/feedback/tickets/{missing}/comments", json={"body": "hello"}
        ).status_code
        == 404
    )


def test_delete_returns_the_removed_ticket(client: TestClient) -> None:
    ticket_id = _create(client).json()["id"]
    deleted = client.delete(f"/api/feedback/tickets/{ticket_id}")
    assert deleted.status_code == 200
    assert deleted.json()["id"] == ticket_id
    assert deleted.json()["title"] == "导出对话失败"
    assert client.get(f"/api/feedback/tickets/{ticket_id}").status_code == 404
    assert client.get("/api/feedback/tickets").json()["count"] == 0


def test_titles_are_data_never_sql(client: TestClient) -> None:
    hostile = "x'); DROP TABLE feedback_tickets; --"
    created = _create(client, title=hostile)
    assert created.status_code == 201
    assert created.json()["title"] == hostile
    listed = client.get("/api/feedback/tickets").json()
    assert listed["count"] == 1
    assert listed["items"][0]["title"] == hostile


def test_diagnostics_are_bounded_json(client: TestClient) -> None:
    ticket_id = _create(client).json()["id"]
    oversized = {"blob": "x" * (tickets.MAX_DIAGNOSTICS_CHARS + 1)}
    response = client.put(f"/api/feedback/tickets/{ticket_id}", json={"diagnostics": oversized})
    assert response.status_code == 422
    assert "diagnostics" in response.json()["detail"]

    non_object = _create(client, diagnostics=["not", "an", "object"])
    assert non_object.status_code == 422


def test_database_path_override_env(tmp_path, monkeypatch, data_root) -> None:
    custom = tmp_path / "custom-feedback-tickets.db"
    monkeypatch.setenv("ATLAS_FEEDBACK_TICKETS_DB", str(custom))
    app = FastAPI()
    app.include_router(tickets_router)
    client = TestClient(app)
    assert _create(client).status_code == 201
    assert custom.is_file()
    assert not (data_root / "data" / "feedback-tickets.db").exists()
