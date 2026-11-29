"""Shared attachment file selection on top of the chunked binary loop."""

from __future__ import annotations

import hashlib

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import remote_access as ra
from atlas.api.remote_router import router as remote_router
from atlas.remote import attachments as remote_attachments
from atlas.remote import local_host
from atlas.remote import prompt_attachments as remote_prompt_attachments

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    remote_prompt_attachments.reset_for_tests(tmp_path / "transfers")
    local_host.reset_for_tests()
    yield
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    remote_prompt_attachments.reset_for_tests(tmp_path / "transfers")
    local_host.reset_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(remote_router)
    return TestClient(app)


def _lease(client: TestClient, workspace, *, session_id: str | None = None) -> str:
    body = {"workspace": str(workspace), "ttl_seconds": 600}
    if session_id:
        body["session_id"] = session_id
    created = client.post("/api/remote/attachments", json=body)
    assert created.status_code == 200, created.text
    return created.json()["attachment"]["attachmentId"]


def test_list_and_pull_selected_file_through_chunk_loop(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    (workspace / "nested").mkdir(parents=True)
    payload = b"hello-shared-attachment" * 5000
    (workspace / "nested" / "report.bin").write_bytes(payload)
    client = _client()
    attachment_id = _lease(client, workspace)

    listing = client.get(f"/api/remote/attachments/{attachment_id}/files", params={"path": "nested"})
    assert listing.status_code == 200, listing.text
    entry = listing.json()["entries"][0]
    assert entry["name"] == "report.bin" and entry["type"] == "file"
    assert entry["relativePath"] == "nested/report.bin" and entry["selectable"] is True

    selected = client.post(
        f"/api/remote/attachments/{attachment_id}/files/select",
        json={"path": "nested/report.bin", "direction": "pull"},
    )
    assert selected.status_code == 200, selected.text
    transfer = selected.json()["transfer"]
    assert transfer["size"] == len(payload)
    assert transfer["sha256"] == hashlib.sha256(payload).hexdigest()

    received = bytearray()
    for index in range(transfer["chunksTotal"]):
        chunk = client.get(
            f"/api/remote/attachments/{attachment_id}/transfers/{transfer['transferId']}/chunks/{index}",
        )
        assert chunk.status_code == 200
        received.extend(chunk.content)
    assert bytes(received) == payload

    completed = client.post(
        f"/api/remote/attachments/{attachment_id}/transfers/{transfer['transferId']}/complete",
        json={"sha256": transfer["sha256"]},
    )
    assert completed.status_code == 200
    assert completed.json()["transfer"]["status"] == "completed"


def test_push_selected_file_lands_inside_workspace(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = _client()
    attachment_id = _lease(client, workspace)
    payload = b"pushed-from-phone" * 4000
    digest = hashlib.sha256(payload).hexdigest()

    selected = client.post(
        f"/api/remote/attachments/{attachment_id}/files/select",
        json={
            "path": "inbox/upload.bin", "direction": "push",
            "size": len(payload), "sha256": digest,
        },
    )
    assert selected.status_code == 200, selected.text
    transfer = selected.json()["transfer"]
    chunk_size = transfer["chunkSize"]
    for index, offset in enumerate(range(0, len(payload), chunk_size)):
        chunk = payload[offset:offset + chunk_size]
        uploaded = client.put(
            f"/api/remote/attachments/{attachment_id}/transfers/{transfer['transferId']}/chunks/{index}",
            content=chunk,
        )
        assert uploaded.status_code == 200, uploaded.text
    completed = client.post(
        f"/api/remote/attachments/{attachment_id}/transfers/{transfer['transferId']}/complete",
        json={"sha256": digest},
    )
    assert completed.status_code == 200, completed.text
    assert (workspace / "inbox" / "upload.bin").read_bytes() == payload


def test_file_selection_rejects_traversal_and_cross_session(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "ok.txt").write_text("ok", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("secret", encoding="utf-8")
    client = _client()
    session_a = ra.create_remote_session(600)
    session_b = ra.create_remote_session(600)
    attachment_id = _lease(client, workspace, session_id=session_a["session_id"])

    for bad in ("../outside.txt", "/etc/passwd", "a/../../outside.txt"):
        response = client.post(
            f"/api/remote/attachments/{attachment_id}/files/select",
            json={"path": bad},
        )
        assert response.status_code == 400, (bad, response.text)

    denied = client.get(
        f"/api/remote/attachments/{attachment_id}/files",
        headers={"X-Atlas-Api-Token": session_b["token"]},
    )
    assert denied.status_code == 403

    allowed = client.get(
        f"/api/remote/attachments/{attachment_id}/files",
        headers={"X-Atlas-Api-Token": session_a["token"]},
    )
    assert allowed.status_code == 200


def test_mount_lease_on_local_host_generation(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = _client()
    attachment_id = _lease(client, workspace)
    registered = client.post("/api/remote/hosts/register", json={
        "window_id": "window-mount", "label": "挂载窗口",
    }).json()
    host = registered["host"]
    mounted = client.post(f"/api/remote/attachments/{attachment_id}/mount", json={
        "host_id": host["hostId"], "generation": host["generation"],
    })
    assert mounted.status_code == 200, mounted.text
    assert mounted.json()["attachment"]["hostId"] == host["hostId"]
    stale = client.post(f"/api/remote/attachments/{attachment_id}/mount", json={
        "host_id": host["hostId"], "generation": host["generation"] + 1,
    })
    assert stale.status_code == 409