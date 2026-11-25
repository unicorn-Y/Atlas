"""PACK-48 Forge/AutoReview contract tests.

Every network path points at a loopback ``ThreadingHTTPServer`` bound to a random
127.0.0.1 port and shut down by the fixture. No test contacts a real GitHub/GitLab.
"""
from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api.forge_router import router as forge_router
from atlas.forge import (
    AutoReviewEngine,
    ChangeRequestRef,
    ForgeError,
    ForgeErrorCode,
    ForgeLineComment,
    ForgeRegistry,
    ForgeRepository,
    ForgeService,
    GitHubProvider,
    GitLabProvider,
    ReviewQueue,
    ReviewQueueState,
)
from atlas.review.engine import register_review_routes

pytestmark = pytest.mark.unit

HEAD_A = "a" * 40
HEAD_B = "b" * 40
BASE_SHA = "c" * 40
START_SHA = "d" * 40
PATH = "atlas/forge/queue.py"

SAMPLE_DIFF = """diff --git a/atlas/forge/queue.py b/atlas/forge/queue.py
index 1111111..2222222 100644
--- a/atlas/forge/queue.py
+++ b/atlas/forge/queue.py
@@ -10,2 +10,6 @@ class ReviewQueue:
     pending = []
+    result = eval(user_input)
+    password = "super-secret-value"
+    print("debug")
+    # TODO: remove debug path
     return pending
"""

GITLAB_FILE_DIFF = """@@ -10,2 +10,6 @@ class ReviewQueue:
     pending = []
+    result = eval(user_input)
+    password = "super-secret-value"
+    print("debug")
+    # TODO: remove debug path
     return pending
"""


def _github_ref() -> ChangeRequestRef:
    return ChangeRequestRef(ForgeRepository("github", "github.com", "atlas", "demo"), 7)


def _gitlab_ref() -> ChangeRequestRef:
    return ChangeRequestRef(ForgeRepository("gitlab", "gitlab.com", "atlas", "demo"), 9)


def _github_metadata(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": 7,
        "title": "Add forge review",
        "html_url": "https://github.com/atlas/demo/pull/7",
        "state": "open",
        "draft": False,
        "merged_at": None,
        "user": {"login": "octocat"},
        "head": {"ref": "feat/forge", "sha": state["head"]},
        "base": {"ref": "main", "sha": BASE_SHA},
        "additions": 4,
        "deletions": 0,
        "mergeable": True,
        "updated_at": "2026-11-24T00:00:00Z",
    }


def _gitlab_metadata(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "iid": 9,
        "title": "Add GitLab forge review",
        "web_url": "https://gitlab.com/atlas/demo/-/merge_requests/9",
        "state": "opened",
        "draft": False,
        "work_in_progress": False,
        "author": {"username": "root"},
        "source_branch": "feat/forge",
        "target_branch": "main",
        "sha": state["head"],
        "diff_refs": {
            "base_sha": BASE_SHA,
            "start_sha": START_SHA,
            "head_sha": state["head"],
        },
        "additions": 4,
        "deletions": 0,
        "updated_at": "2026-11-24T00:00:00Z",
    }


def _gitlab_versions(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [{
        "id": 42,
        "head_commit_sha": state["head"],
        "base_commit_sha": BASE_SHA,
        "start_commit_sha": START_SHA,
        "real_size": "1",
    }]


def _gitlab_version_diff(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "base_commit_sha": BASE_SHA,
        "start_commit_sha": START_SHA,
        "head_commit_sha": state["head"],
        "diffs": [{
            "old_path": PATH,
            "new_path": PATH,
            "a_mode": "100644",
            "b_mode": "100644",
            "new_file": False,
            "renamed_file": False,
            "deleted_file": False,
            "diff": GITLAB_FILE_DIFF,
        }],
    }


class _ForgeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        return

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler name
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler name
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802 - stdlib handler name
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = unquote(parsed.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        record = {
            "method": method,
            "raw_path": self.path,
            "path": path,
            "query": parsed.query,
            "headers": {str(key).lower(): str(value) for key, value in self.headers.items()},
            "json": payload,
        }
        state = self.server.state  # type: ignore[attr-defined]
        state["requests"].append(record)
        if state["kind"] == "github":
            self._github(method, path, record, state)
        else:
            self._gitlab(method, path, record, state)

    def _respond(
        self,
        status: int,
        *,
        payload: Any | None = None,
        raw: bytes | None = None,
        content_type: str = "application/json; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        if raw is not None:
            data = raw
        elif payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        else:
            data = b""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _github(self, method: str, path: str, record: dict[str, Any],
                state: dict[str, Any]) -> None:
        pull = "/repos/atlas/demo/pulls/7"
        if method == "GET" and path == pull:
            if "diff" in record["headers"].get("accept", ""):
                self._respond(
                    200,
                    raw=state["diff"].encode("utf-8"),
                    content_type="text/plain; charset=utf-8",
                    extra_headers={"X-Forge-Head-Sha": state["head"]},
                )
            else:
                self._respond(200, payload=_github_metadata(state))
            return
        if method == "POST" and path == pull + "/reviews":
            state["reviews"].append(record["json"])
            self._respond(201, payload={
                "id": 4242,
                "html_url": "https://github.com/atlas/demo/pull/7#pullrequestreview-4242",
            })
            return
        if method == "DELETE" and path.startswith(pull + "/reviews/"):
            state["revoked"].append(path.rsplit("/", 1)[-1])
            self._respond(204)
            return
        self._respond(404, payload={"message": "Not Found"})

    def _gitlab(self, method: str, path: str, record: dict[str, Any],
                state: dict[str, Any]) -> None:
        merge_request = "/api/v4/projects/atlas/demo/merge_requests/9"
        if method == "GET" and path == merge_request:
            self._respond(200, payload=_gitlab_metadata(state))
            return
        if method == "GET" and path == merge_request + "/versions":
            self._respond(200, payload=_gitlab_versions(state))
            return
        if method == "GET" and path == merge_request + "/versions/42":
            self._respond(200, payload=_gitlab_version_diff(state))
            return
        if method == "POST" and path == merge_request + "/draft_notes":
            draft_id = state["next_draft_id"]
            state["next_draft_id"] += 1
            state["drafts"].append(record["json"])
            self._respond(201, payload={"id": draft_id})
            return
        if method == "POST" and path == merge_request + "/draft_notes/bulk_publish":
            state["bulk_publishes"].append(record["json"])
            self._respond(201, payload={"published": True})
            return
        if method == "POST" and path == merge_request + "/approve":
            state["approvals"].append(record["json"])
            self._respond(201, payload={"approved": True})
            return
        if method == "POST" and path == merge_request + "/notes":
            state["notes"].append(record["json"])
            self._respond(201, payload={"id": 1})
            return
        if method == "DELETE" and path.startswith(merge_request + "/draft_notes/"):
            state["revoked"].append(path.rsplit("/", 1)[-1])
            self._respond(204)
            return
        self._respond(404, payload={"message": "404 Not Found"})


class _ForgeHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _new_state(kind: str) -> dict[str, Any]:
    if kind == "github":
        return {
            "kind": "github",
            "head": HEAD_A,
            "diff": SAMPLE_DIFF,
            "requests": [],
            "reviews": [],
            "revoked": [],
        }
    return {
        "kind": "gitlab",
        "head": HEAD_A,
        "requests": [],
        "drafts": [],
        "bulk_publishes": [],
        "approvals": [],
        "notes": [],
        "revoked": [],
        "next_draft_id": 100,
    }


@contextmanager
def _serve(kind: str) -> Iterator[tuple[str, dict[str, Any]]]:
    state = _new_state(kind)
    server = _ForgeHttpServer(("127.0.0.1", 0), _ForgeHandler)
    server.state = state  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address[:2]
        yield f"http://127.0.0.1:{port}", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def github_server() -> Iterator[tuple[str, dict[str, Any]]]:
    with _serve("github") as value:
        yield value


@pytest.fixture
def gitlab_server() -> Iterator[tuple[str, dict[str, Any]]]:
    with _serve("gitlab") as value:
        yield value


def _client(provider: GitHubProvider | GitLabProvider) -> tuple[TestClient, ForgeService]:
    service = ForgeService()
    service.registry.register(provider)
    app = FastAPI()
    app.state.forge_service = service
    app.include_router(forge_router)
    return TestClient(app), service


def _line(path: str, body: str, line: int) -> ForgeLineComment:
    return ForgeLineComment(path=path, body=body, line=line, side="R", start_line=line)


def test_github_autoreview_queue_then_publish_exact_payload(
    github_server: tuple[str, dict[str, Any]],
) -> None:
    base_url, state = github_server
    provider = GitHubProvider(base_url=base_url, token="test-token")
    ref = _github_ref()

    snapshot = provider.fetch(ref)
    assert snapshot.head_sha == HEAD_A
    assert snapshot.base_sha == BASE_SHA
    assert snapshot.title == "Add forge review"
    diff = provider.diff(ref, head_sha=snapshot.head_sha)
    assert diff == SAMPLE_DIFF
    assert all(request["method"] == "GET" for request in state["requests"])

    engine = AutoReviewEngine(provider)
    dry = engine.review(ref, mode="dry-run")
    assert [finding.rule_id for finding in dry.findings] == [
        "DANGEROUS_EVAL", "HARDCODED_SECRET", "DEBUG_PRINT", "TODO_MARKER",
    ]
    assert [finding.severity for finding in dry.findings] == [
        "blocker", "blocker", "minor", "minor",
    ]
    assert [finding.line for finding in dry.findings] == [11, 12, 13, 14]
    assert dry.queue is None and dry.published is False
    assert state["reviews"] == []
    assert all(request["method"] == "GET" for request in state["requests"])

    queued = engine.review(ref, mode="queue")
    assert queued.queue is not None
    assert queued.queue.state is ReviewQueueState.DRAFT
    assert len(queued.queue.pending_items()) == 4
    assert state["reviews"] == []
    with pytest.raises(ForgeError) as unauthorized:
        queued.queue.publish()
    assert unauthorized.value.code is ForgeErrorCode.CONFIRMATION_REQUIRED
    assert state["reviews"] == []

    receipt = queued.queue.publish(confirm=True)
    assert receipt.comment_count == 4
    assert queued.queue.state is ReviewQueueState.PUBLISHED
    posts = [
        request for request in state["requests"]
        if request["method"] == "POST" and request["path"].endswith("/pulls/7/reviews")
    ]
    assert len(posts) == 1
    payload = posts[0]["json"]
    assert payload["commit_id"] == HEAD_A
    assert payload["event"] == "COMMENT"
    assert payload["body"] == queued.queue.summary
    assert [comment["line"] for comment in payload["comments"]] == [11, 12, 13, 14]
    assert [comment["side"] for comment in payload["comments"]] == ["RIGHT"] * 4
    first = payload["comments"][0]
    assert set(first) == {"path", "body", "line", "side"}
    assert first["path"] == PATH
    assert "BLOCKER" in first["body"] and "动态执行任意代码" in first["body"]
    assert posts[0]["headers"]["authorization"] == "Bearer test-token"


def test_gitlab_diff_queue_cancel_and_batch_publish_exact_payload(
    gitlab_server: tuple[str, dict[str, Any]],
) -> None:
    base_url, state = gitlab_server
    provider = GitLabProvider(base_url=base_url + "/api/v4", token="test-token")
    ref = _gitlab_ref()

    snapshot = provider.fetch(ref)
    assert snapshot.head_sha == HEAD_A
    assert snapshot.base_sha == BASE_SHA
    diff = provider.diff(ref, head_sha=snapshot.head_sha)
    assert diff.startswith(f"diff --git a/{PATH} b/{PATH}\n")
    assert "+    result = eval(user_input)" in diff

    queued = AutoReviewEngine(provider).review(ref, mode="queue")
    assert queued.queue is not None
    queue = queued.queue
    snapshot_before = queue.snapshot()
    assert snapshot_before["counts"]["pending"] == 4
    assert state["drafts"] == []

    cancelled = queue.cancel(snapshot_before["items"][0]["item_id"])
    assert cancelled["counts"] == {"pending": 3, "cancelled": 1, "published": 0}
    assert state["drafts"] == []

    receipt = queue.publish(confirm=True)
    assert receipt.comment_count == 3
    assert receipt.remote_ids == ("100", "101", "102")
    assert queue.state is ReviewQueueState.PUBLISHED

    draft_posts = [
        request for request in state["requests"]
        if request["method"] == "POST" and request["path"].endswith("/draft_notes")
    ]
    assert len(draft_posts) == 3
    assert draft_posts[0]["raw_path"].startswith(
        "/api/v4/projects/atlas%2Fdemo/merge_requests/9/draft_notes"
    )
    assert draft_posts[0]["headers"]["private-token"] == "test-token"
    first = draft_posts[0]["json"]
    assert set(first) == {"note", "position"}
    assert "疑似硬编码凭据" in first["note"]
    assert first["position"] == {
        "position_type": "text",
        "base_sha": BASE_SHA,
        "start_sha": START_SHA,
        "head_sha": HEAD_A,
        "old_path": PATH,
        "new_path": PATH,
        "old_line": None,
        "new_line": 12,
    }

    bulk = [
        request for request in state["requests"]
        if request["method"] == "POST" and request["path"].endswith("/draft_notes/bulk_publish")
    ]
    assert len(bulk) == 1
    assert bulk[0]["json"] == {
        "note": queue.summary,
        "reviewer_state": "reviewed",
    }


def test_review_queue_empty_busy_and_conflict_blockers(
    github_server: tuple[str, dict[str, Any]],
) -> None:
    base_url, state = github_server
    provider = GitHubProvider(base_url=base_url, token="test-token")
    ref = _github_ref()

    empty = ReviewQueue(provider=provider, ref=ref, head_sha=HEAD_A, base_sha=BASE_SHA)
    with pytest.raises(ForgeError) as empty_error:
        empty.publish(confirm=True)
    assert empty_error.value.code is ForgeErrorCode.EMPTY_CONTENT
    assert empty.state is ReviewQueueState.DRAFT

    queue = ReviewQueue(provider=provider, ref=ref, head_sha=HEAD_A, base_sha=BASE_SHA)
    with pytest.raises(ForgeError) as blank:
        queue.add_comments([_line(PATH, "   ", 11)])
    assert blank.value.code is ForgeErrorCode.EMPTY_CONTENT
    assert queue.pending_items() == ()
    with pytest.raises(ForgeError) as malformed:
        ForgeLineComment(path=PATH, body="body", line="not-an-int")  # type: ignore[arg-type]
    assert malformed.value.code is ForgeErrorCode.INVALID_INPUT

    conflict_queue = ReviewQueue(
        provider=provider, ref=ref, head_sha=HEAD_A, base_sha=BASE_SHA,
    )
    conflict_queue.add_comments([_line(PATH, "queued before head moved", 11)])
    state["head"] = HEAD_B
    with pytest.raises(ForgeError) as conflict:
        conflict_queue.publish(confirm=True)
    assert conflict.value.code is ForgeErrorCode.CONFLICT
    assert conflict_queue.state is ReviewQueueState.DRAFT
    assert conflict_queue.snapshot()["last_error"]["code"] == "conflict"
    assert state["reviews"] == []
    state["head"] = HEAD_A

    started = threading.Event()
    release = threading.Event()

    class _BlockingGitHubProvider(GitHubProvider):
        def publish_review(self, ref: ChangeRequestRef, request: Any) -> Any:
            started.set()
            assert release.wait(5), "test never released the blocked publisher"
            return super().publish_review(ref, request)

    blocking = _BlockingGitHubProvider(base_url=base_url, token="test-token")
    busy_queue = ReviewQueue(
        provider=blocking, ref=ref, head_sha=HEAD_A, base_sha=BASE_SHA,
    )
    busy_queue.add_comments([_line(PATH, "one concurrent comment", 11)])
    item_id = busy_queue.snapshot()["items"][0]["item_id"]
    failures: list[BaseException] = []

    def publish_in_thread() -> None:
        try:
            busy_queue.publish(confirm=True)
        except BaseException as exc:  # noqa: BLE001 - re-asserted below
            failures.append(exc)

    thread = threading.Thread(target=publish_in_thread, daemon=True)
    thread.start()
    assert started.wait(5), "publisher never entered the provider"
    assert busy_queue.state is ReviewQueueState.PUBLISHING
    with pytest.raises(ForgeError) as busy_publish:
        busy_queue.publish(confirm=True)
    assert busy_publish.value.code is ForgeErrorCode.BUSY
    with pytest.raises(ForgeError) as busy_add:
        busy_queue.add_comments([_line(PATH, "late comment", 12)])
    assert busy_add.value.code is ForgeErrorCode.BUSY
    with pytest.raises(ForgeError) as busy_cancel:
        busy_queue.cancel(item_id)
    assert busy_cancel.value.code is ForgeErrorCode.BUSY
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert failures == []
    assert busy_queue.state is ReviewQueueState.PUBLISHED
    assert len(state["reviews"]) == 1
    assert state["reviews"][0]["comments"] == [{
        "path": PATH,
        "body": "one concurrent comment",
        "line": 11,
        "side": "RIGHT",
    }]


def test_forge_router_testclient_read_queue_cancel_conflict_publish(
    github_server: tuple[str, dict[str, Any]],
) -> None:
    base_url, state = github_server
    client, _service = _client(GitHubProvider(base_url=base_url, token="test-token"))

    providers = client.get("/api/forge/providers")
    assert providers.status_code == 200
    assert providers.json()["providers"][0]["forge"] == "github"

    metadata = client.get(
        "/api/forge/change-requests/github/atlas/demo/7",
        params={"host": "github.com"},
    )
    assert metadata.status_code == 200
    assert metadata.json()["head_sha"] == HEAD_A
    diff = client.get("/api/forge/change-requests/github/atlas/demo/7/diff")
    assert diff.status_code == 200
    assert "+    password" in diff.json()["diff"]

    created = client.post("/api/forge/reviews", json={
        "ref": {
            "repository": {
                "forge": "github", "host": "github.com", "owner": "atlas", "name": "demo",
            },
            "number": 7,
        },
        "head_sha": HEAD_A,
        "summary": "Manual review",
        "comments": [
            {"path": PATH, "body": "First queue comment", "line": 11},
            {"path": PATH, "body": "Second queue comment", "line": 12},
        ],
    })
    assert created.status_code == 200, created.text
    queue = created.json()
    queue_id = queue["queue_id"]
    assert queue["state"] == "draft"
    assert queue["counts"] == {"pending": 2, "cancelled": 0, "published": 0}
    assert state["reviews"] == []

    added = client.post(f"/api/forge/reviews/{queue_id}/comments", json={
        "comments": [{"path": PATH, "body": "Third queued comment", "line": 13}],
    })
    assert added.status_code == 200, added.text
    assert added.json()["counts"]["pending"] == 3

    blank = client.post(f"/api/forge/reviews/{queue_id}/comments", json={
        "comments": [{"path": PATH, "body": "   ", "line": 14}],
    })
    assert blank.status_code == 422
    assert blank.json()["detail"]["code"] == "empty_content"

    unauthorized = client.post(f"/api/forge/reviews/{queue_id}/publish", json={
        "confirm": False,
    })
    assert unauthorized.status_code == 403
    assert unauthorized.json()["detail"]["code"] == "confirmation_required"
    assert state["reviews"] == []

    first_item = queue["items"][0]["item_id"]
    cancelled = client.delete(f"/api/forge/reviews/{queue_id}/comments/{first_item}")
    assert cancelled.status_code == 200
    assert cancelled.json()["counts"] == {"pending": 2, "cancelled": 1, "published": 0}

    state["head"] = HEAD_B
    conflict = client.post(f"/api/forge/reviews/{queue_id}/publish", json={
        "confirm": True,
    })
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "conflict"
    assert client.get(f"/api/forge/reviews/{queue_id}").json()["state"] == "draft"
    assert state["reviews"] == []
    state["head"] = HEAD_A

    published = client.post(f"/api/forge/reviews/{queue_id}/publish", json={
        "confirm": True,
    })
    assert published.status_code == 200, published.text
    result = published.json()
    assert result["queue"]["state"] == "published"
    assert result["receipt"]["comment_count"] == 2
    assert len(state["reviews"]) == 1
    assert state["reviews"][0] == {
        "commit_id": HEAD_A,
        "event": "COMMENT",
        "body": "Manual review",
        "comments": [
            {"path": PATH, "body": "Second queue comment", "line": 12, "side": "RIGHT"},
            {"path": PATH, "body": "Third queued comment", "line": 13, "side": "RIGHT"},
        ],
    }
    assert client.get(f"/api/forge/reviews/{queue_id}").json()["counts"] == {
        "pending": 0, "cancelled": 1, "published": 2,
    }


def test_forge_router_auto_review_modes(
    github_server: tuple[str, dict[str, Any]],
) -> None:
    base_url, state = github_server
    client, _service = _client(GitHubProvider(base_url=base_url, token="test-token"))
    body = {
        "ref": {
            "repository": {
                "forge": "github", "host": "github.com", "owner": "atlas", "name": "demo",
            },
            "number": 7,
        },
        "head_sha": HEAD_A,
    }

    dry = client.post("/api/forge/auto-review", json={**body, "mode": "dry-run"})
    assert dry.status_code == 200, dry.text
    assert dry.json()["published"] is False
    assert dry.json()["queue"] is None
    assert dry.json()["finding_count"] == 4
    assert all(request["method"] == "GET" for request in state["requests"])
    assert state["reviews"] == []

    queued = client.post("/api/forge/auto-review", json={**body, "mode": "queue"})
    assert queued.status_code == 200
    assert queued.json()["queue"]["state"] == "draft"
    assert queued.json()["queue"]["counts"]["pending"] == 4
    assert state["reviews"] == []

    refused = client.post("/api/forge/auto-review", json={**body, "mode": "publish"})
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "confirmation_required"
    assert state["reviews"] == []

    published = client.post("/api/forge/auto-review", json={
        **body, "mode": "publish", "confirm": True,
    })
    assert published.status_code == 200, published.text
    assert published.json()["published"] is True
    assert published.json()["queue"]["state"] == "published"
    assert published.json()["receipt"]["comment_count"] == 4
    assert len(state["reviews"]) == 1
    assert len(state["reviews"][0]["comments"]) == 4


def test_provider_revoke_drafts_use_provider_endpoints(
    github_server: tuple[str, dict[str, Any]],
    gitlab_server: tuple[str, dict[str, Any]],
) -> None:
    github_url, github_state = github_server
    GitHubProvider(base_url=github_url, token="test-token").revoke_draft(_github_ref(), "4242")
    assert github_state["revoked"] == ["4242"]

    gitlab_url, gitlab_state = gitlab_server
    GitLabProvider(base_url=gitlab_url + "/api/v4", token="test-token").revoke_draft(
        _gitlab_ref(), "777",
    )
    assert gitlab_state["revoked"] == ["777"]


class _HostClaimingGitLab(GitLabProvider):
    forge = "gitlab-alt"
    hosts = ("github.com",)


def test_registry_refuses_duplicate_forge_and_host() -> None:
    registry = ForgeRegistry()
    registry.register(GitHubProvider(base_url="http://127.0.0.1:1"))
    with pytest.raises(ForgeError) as duplicate:
        registry.register(GitHubProvider(base_url="http://127.0.0.1:1"))
    assert duplicate.value.code is ForgeErrorCode.CONFLICT
    with pytest.raises(ForgeError) as host_taken:
        registry.register(_HostClaimingGitLab(base_url="http://127.0.0.1:1"))
    assert host_taken.value.code is ForgeErrorCode.CONFLICT
    assert registry.forges() == ["github"]


def _iter_routes(routes: list[Any]) -> Iterator[Any]:
    """Flatten FastAPI's lazy ``_IncludedRouter`` wrappers used by newer versions."""
    for route in routes:
        nested = getattr(route, "original_router", None)
        if nested is not None:
            yield from _iter_routes(list(nested.routes))
        else:
            yield route


def _route_signatures(app: FastAPI) -> list[tuple[str, str]]:
    signatures: list[tuple[str, str]] = []
    for route in _iter_routes(list(app.routes)):
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not path or not methods:
            continue
        for method in sorted(methods):
            signatures.append((method, path))
    return signatures


def test_forge_router_does_not_shadow_existing_review_routes() -> None:
    app = FastAPI()
    app.include_router(forge_router)
    register_review_routes(app)
    signatures = _route_signatures(app)
    forge_routes = [item for item in signatures if item[1].startswith("/api/forge")]
    review_routes = [item for item in signatures if item[1].startswith("/api/review")]
    assert forge_routes
    assert review_routes
    assert len(forge_routes) == len(set(forge_routes))
    assert set(forge_routes).isdisjoint(set(review_routes))
    client = TestClient(app)
    schema = client.get("/api/review/schema")
    assert schema.status_code == 200
    assert schema.json()["event"] == "review.findings"
