"""Prompt attachment binary transfer over remote attachment leases."""

from __future__ import annotations

import base64
import hashlib
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas import remote_access as ra
from atlas.api.remote_router import router as remote_router
from atlas.remote import attachments as remote_attachments
from atlas.remote import prompt_attachments as remote_prompt_attachments

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(ra, "_PATH", tmp_path / "remote-access.json")
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    remote_prompt_attachments.reset_for_tests(tmp_path / "transfers")
    yield
    ra._reset_state_for_tests()
    remote_attachments.reset_for_tests()
    remote_prompt_attachments.reset_for_tests(tmp_path / "transfers")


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


def _auth(session: dict) -> dict[str, str]:
    return {"X-Atlas-Api-Token": session["token"]}


def _url(attachment_id: str, suffix: str = "") -> str:
    return f"/api/remote/attachments/{attachment_id}/transfers{suffix}"


def test_pull_transfer_serves_chunks_verifies_hash_and_completes(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 3000
    (workspace / "shot.png").write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    client = _client()
    session = ra.create_remote_session(600)
    attachment_id = _lease(client, workspace, session_id=session["session_id"])

    created = client.post(
        _url(attachment_id),
        headers=_auth(session),
        json={
            "filename": "shot.png",
            "path": "shot.png",
            "direction": "pull",
            "chunk_size": 262144,
        },
    )
    assert created.status_code == 200, created.text
    transfer = created.json()["transfer"]
    assert transfer["status"] == "pending"
    assert transfer["sha256"] == digest
    assert transfer["size"] == len(payload)
    assert transfer["mime"] == "image/png"
    assert transfer["chunksTotal"] == 3
    assert transfer["sourceWorkspaceIdentity"]
    assert transfer["sourceWorkspacePath"] == str(workspace)
    assert transfer["sourceRemoteSessionId"] == session["session_id"]

    transfer_id = transfer["transferId"]
    received = bytearray()
    for index in range(transfer["chunksTotal"]):
        response = client.get(
            _url(attachment_id, f"/{transfer_id}/chunks/{index}"),
            headers=_auth(session),
        )
        assert response.status_code == 200, response.text
        assert response.headers["x-chunk-index"] == str(index)
        assert response.headers["x-chunk-count"] == str(transfer["chunksTotal"])
        assert response.headers["x-content-sha256"] == digest
        received.extend(response.content)
    assert bytes(received) == payload

    final = client.get(
        _url(attachment_id, f"/{transfer_id}"),
        headers=_auth(session),
    ).json()["transfer"]
    assert final["status"] == "completed"
    assert final["progress"] == 1.0
    assert final["chunksReceived"] == transfer["chunksTotal"]
    assert final["canCancel"] is False

    listed = client.get(_url(attachment_id), headers=_auth(session)).json()
    assert listed["attachment_id"] == attachment_id
    assert [row["transferId"] for row in listed["transfers"]] == [transfer_id]


def test_pull_transfer_accepts_inline_data_url(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = b"inline prompt bytes"
    client = _client()
    attachment_id = _lease(client, workspace)

    created = client.post(
        _url(attachment_id),
        json={
            "filename": "prompt.txt",
            "direction": "pull",
            "data_url": "data:text/plain;base64," + base64.b64encode(payload).decode(),
        },
    )
    assert created.status_code == 200, created.text
    transfer = created.json()["transfer"]
    assert transfer["size"] == len(payload)
    assert transfer["sha256"] == hashlib.sha256(payload).hexdigest()
    assert transfer["mime"] == "text/plain"

    chunk = client.get(_url(attachment_id, f"/{transfer['transferId']}/chunks/0"))
    assert chunk.status_code == 200 and chunk.content == payload


def test_push_transfer_uploads_chunks_and_lands_within_workspace(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = b"hello atlas " * 25000
    digest = hashlib.sha256(payload).hexdigest()
    chunk_size = 64 * 1024

    client = _client()
    session = ra.create_remote_session(600)
    attachment_id = _lease(client, workspace, session_id=session["session_id"])
    created = client.post(
        _url(attachment_id),
        headers=_auth(session),
        json={
            "filename": "inbox.txt",
            "direction": "push",
            "size": len(payload),
            "sha256": digest,
            "chunk_size": chunk_size,
            "target_path": "received/inbox.txt",
        },
    )
    assert created.status_code == 200, created.text
    transfer = created.json()["transfer"]
    assert transfer["status"] == "pending"
    assert transfer["chunksTotal"] == (len(payload) + chunk_size - 1) // chunk_size

    received = 0
    for index in range(transfer["chunksTotal"]):
        block = payload[received : received + chunk_size]
        response = client.put(
            _url(attachment_id, f"/{transfer['transferId']}/chunks/{index}"),
            headers=_auth(session),
            content=block,
        )
        assert response.status_code == 200, response.text
        received += len(block)
        assert response.json()["transfer"]["receivedSize"] == received

    final = client.get(
        _url(attachment_id, f"/{transfer['transferId']}"),
        headers=_auth(session),
    ).json()["transfer"]
    assert final["status"] == "completed"
    assert final["progress"] == 1.0
    assert final["landingPath"]
    assert (workspace / "received" / "inbox.txt").read_bytes() == payload


def test_push_hash_mismatch_fails_and_retry_resets_progress(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = b"actual bytes"
    client = _client()
    attachment_id = _lease(client, workspace)
    created = client.post(
        _url(attachment_id),
        json={
            "filename": "corrupt.bin",
            "direction": "push",
            "size": len(payload),
            "sha256": "0" * 64,
            "chunk_size": 4 * 1024,
        },
    )
    assert created.status_code == 200, created.text
    transfer_id = created.json()["transfer"]["transferId"]

    failed = client.put(
        _url(attachment_id, f"/{transfer_id}/chunks/0"),
        content=payload,
    )
    assert failed.status_code == 409, failed.text
    assert failed.json()["transfer"]["status"] == "failed"
    assert "SHA-256" in failed.json()["detail"]
    assert failed.json()["transfer"]["canRetry"] is True

    retried = client.post(_url(attachment_id, f"/{transfer_id}/retry"))
    assert retried.status_code == 200, retried.text
    row = retried.json()["transfer"]
    assert row["status"] == "pending"
    assert row["progress"] == 0.0
    assert row["receivedSize"] == 0 and row["chunksReceived"] == 0


def test_transfer_rejects_path_traversal(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    client = _client()
    attachment_id = _lease(client, workspace)

    escaped_path = client.post(
        _url(attachment_id),
        json={"filename": "outside.txt", "path": "../outside.txt", "direction": "pull"},
    )
    assert escaped_path.status_code == 400
    assert "越界" in escaped_path.text

    escaped_name = client.post(
        _url(attachment_id),
        json={"filename": "../evil.txt", "direction": "pull", "content_base64": "aGk="},
    )
    assert escaped_name.status_code == 400
    assert "filename" in escaped_name.text

    escaped_target = client.post(
        _url(attachment_id),
        json={
            "filename": "target.bin",
            "direction": "push",
            "size": 3,
            "sha256": hashlib.sha256(b"abc").hexdigest(),
            "target_path": "../outside.txt",
        },
    )
    assert escaped_target.status_code == 400
    assert "越界" in escaped_target.text


def test_transfer_rejects_declared_size_over_limit(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = _client()
    attachment_id = _lease(client, workspace)
    oversized = client.post(
        _url(attachment_id),
        json={
            "filename": "huge.bin",
            "direction": "push",
            "size": remote_prompt_attachments.MAX_TRANSFER_BYTES + 1,
            "sha256": "0" * 64,
        },
    )
    assert oversized.status_code == 413
    assert "MiB" in oversized.text


def test_transfer_rejects_expired_lease_and_unpaired_token(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = _client()
    attachment_id = _lease(client, workspace)
    lease = remote_attachments.registry.get(attachment_id)
    assert lease is not None
    lease.expires_at = time.time() - 1

    expired = client.post(
        _url(attachment_id),
        json={"filename": "x.txt", "direction": "pull", "content_base64": "aGk="},
    )
    assert expired.status_code == 404
    assert "过期" in expired.text

    # A garbage bearer is not silently treated as the local owner.
    unauthenticated = client.get(
        _url(attachment_id),
        headers={"X-Atlas-Api-Token": "not-a-real-token"},
    )
    assert unauthenticated.status_code == 401


def test_transfer_requires_the_lease_owning_session(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = _client()
    session_a = ra.create_remote_session(600)
    session_b = ra.create_remote_session(600)
    attachment_id = _lease(client, workspace, session_id=session_a["session_id"])

    denied = client.get(_url(attachment_id), headers=_auth(session_b))
    assert denied.status_code == 403
    allowed = client.get(_url(attachment_id), headers=_auth(session_a))
    assert allowed.status_code == 200
    # An owner-shared lease (no bound session) is the pairing-wizard channel;
    # any live remote session may use it, just like ``/select``.
    shared_id = _lease(client, workspace)
    assert client.get(_url(shared_id), headers=_auth(session_b)).status_code == 200
    # The desktop owner has no session record and may still manage the lease.
    assert client.get(_url(attachment_id)).status_code == 200


def test_cancel_and_retry_pull_transfer(tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    payload = b"0123456789" * 100000
    (workspace / "data.bin").write_bytes(payload)
    client = _client()
    attachment_id = _lease(client, workspace)
    created = client.post(
        _url(attachment_id),
        json={
            "filename": "data.bin",
            "path": "data.bin",
            "direction": "pull",
            "chunk_size": 262144,
        },
    )
    assert created.status_code == 200, created.text
    transfer = created.json()["transfer"]
    transfer_id = transfer["transferId"]

    first = client.get(_url(attachment_id, f"/{transfer_id}/chunks/0"))
    assert first.status_code == 200
    progress = client.get(_url(attachment_id, f"/{transfer_id}")).json()["transfer"]
    assert progress["status"] == "transferring"
    assert 0 < progress["progress"] < 1

    cancelled = client.post(_url(attachment_id, f"/{transfer_id}/cancel"))
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["transfer"]["status"] == "cancelled"
    blocked = client.get(_url(attachment_id, f"/{transfer_id}/chunks/1"))
    assert blocked.status_code == 409

    retried = client.post(_url(attachment_id, f"/{transfer_id}/retry"))
    assert retried.status_code == 200, retried.text
    assert retried.json()["transfer"]["status"] == "pending"
    assert retried.json()["transfer"]["progress"] == 0.0

    received = bytearray()
    for index in range(transfer["chunksTotal"]):
        response = client.get(_url(attachment_id, f"/{transfer_id}/chunks/{index}"))
        assert response.status_code == 200
        received.extend(response.content)
    assert bytes(received) == payload
    assert (
        client.get(
            _url(attachment_id, f"/{transfer_id}"),
        ).json()["transfer"]["status"]
        == "completed"
    )
