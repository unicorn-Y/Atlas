"""DeepSeek Files API contract tests (client, durable index, upload reuse).

All transports are loopback HTTP servers on 127.0.0.1:19010-19019. No real
DeepSeek endpoint or paid request is involved.
"""

from __future__ import annotations

import base64
import concurrent.futures
import email.policy
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from atlas.config import AtlasConfig
from atlas.models import files_api as fa
from atlas.models.file_store import (
    MAX_IMAGE_BYTES,
    FileConnection,
    FilesApiPolicy,
    FilesApiUnavailable,
    FileStore,
    attachment_digest,
    files_api_settings_from_config,
    reset_default_file_stores,
    variant_digest,
)
from atlas.models.upload_index import file_scope

pytestmark = pytest.mark.unit

PNG_1PX = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
PORT_RANGE = range(19010, 19020)
HEADERS = {"x-api-key": "sk-loopback"}


class _SizeOnly:
    """Byte-like sentinel whose length exceeds a limit without allocating it."""

    def __init__(self, size: int) -> None:
        self._size = size

    def __len__(self) -> int:
        return self._size


def _iso(timestamp: float | None = None) -> str:
    moment = datetime.fromtimestamp(timestamp, UTC) if timestamp else datetime.now(UTC)
    return moment.isoformat().replace("+00:00", "Z")


@dataclass
class _Upload:
    path: str
    auth: str
    headers: dict[str, str]
    fields: dict[str, str]
    filename: str
    media_type: str
    data: bytes
    t: float


class RecordingServer:
    """Loopback Files + Messages provider that records every request body."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.files: list[dict[str, Any]] = []
        self.uploads: list[_Upload] = []
        self.deletes: list[str] = []
        self.lists: list[dict[str, str]] = []
        self.messages: list[dict[str, Any]] = []
        self.chats: list[dict[str, Any]] = []
        self.upload_errors: list[tuple[int, str, str]] = []
        self.list_errors: list[tuple[int, str, str]] = []
        self.invalid_json_uploads = 0
        self.invalid_json_lists = 0
        self.redirect_to: str | None = None
        self.upload_delay = 0.0
        self.size_delta = 0
        self.delete_invalid = False
        self.upload_attempts = 0
        self._seq = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._handler = self._make_handler()

    # lifecycle ---------------------------------------------------------
    def __enter__(self) -> RecordingServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()

    def start(self) -> None:
        for port in PORT_RANGE:
            try:
                server = ThreadingHTTPServer(("127.0.0.1", port), self._handler)
            except OSError:
                continue
            server.daemon_threads = True
            self._server = server
            self._thread = threading.Thread(
                target=server.serve_forever, name=f"files-loopback-{port}", daemon=True,
            )
            self._thread.start()
            return
        raise RuntimeError("no free loopback port in 19010-19019")

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()

    @property
    def port(self) -> int:
        assert self._server is not None
        return self._server.server_address[1]

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    # scripting ---------------------------------------------------------
    def add_file(self, filename: str, *, created_at: float | None = None) -> str:
        with self.lock:
            self._seq += 1
            file_id = f"file_seed_{self._seq}_{uuid.uuid4().hex[:6]}"
            moment = created_at if created_at is not None else time.time()
            self.files.append({
                "id": file_id, "type": "file", "mime_type": "image/png",
                "size_bytes": len(PNG_1PX), "created_at": _iso(moment), "filename": filename,
            })
            return file_id

    def upload_count(self) -> int:
        with self.lock:
            return len(self.uploads)

    # handler -----------------------------------------------------------
    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args: object) -> None:
                pass

            def _json(
                self, status: int, payload: Any, headers: dict[str, str] | None = None,
            ) -> None:
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass
                self.close_connection = True

            def _raw(self, status: int, body: bytes, content_type: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass
                self.close_connection = True

            def _anthropic_stream(self) -> None:
                events = [
                    ("message_start", {"type": "message_start", "message": {
                        "id": "msg_loopback", "type": "message", "role": "assistant",
                        "content": [], "usage": {"input_tokens": 7, "output_tokens": 0},
                    }}),
                    ("content_block_start", {"type": "content_block_start", "index": 0,
                                               "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                               "delta": {"type": "text_delta", "text": "ok"}}),
                    ("message_delta", {
                        "type": "message_delta", "delta": {"stop_reason": "end_turn"},
                        "usage": {"output_tokens": 1},
                    }),
                    ("message_stop", {"type": "message_stop"}),
                ]
                payload = "".join(
                    f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    pass
                self.close_connection = True

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0") or 0)
                return self.rfile.read(length)

            def do_GET(self) -> None:  # noqa: N802
                from urllib.parse import parse_qs, urlsplit

                parsed = urlsplit(self.path)
                if parsed.path.rstrip("/") != "/v1/files":
                    self._json(404, {"error": {"message": "not found"}})
                    return
                query = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
                after = query.get("after_id")
                try:
                    limit = max(1, min(1000, int(query.get("limit", "20"))))
                except ValueError:
                    limit = 20
                with outer.lock:
                    outer.lists.append(dict(query))
                    error = outer.list_errors.pop(0) if outer.list_errors else None
                    invalid_json = outer.invalid_json_lists > 0
                    if invalid_json:
                        outer.invalid_json_lists -= 1
                    files = list(outer.files)
                if error is not None:
                    status, message, kind = error
                    self._json(status, {"error": {"message": message, "type": kind}})
                    return
                if invalid_json:
                    self._raw(200, b"not json", "application/json")
                    return
                start = 0
                if after:
                    positions = [index for index, item in enumerate(files) if item["id"] == after]
                    start = positions[0] + 1 if positions else len(files)
                page = files[start:start + limit]
                self._json(200, {
                    "data": page,
                    "first_id": page[0]["id"] if page else None,
                    "last_id": page[-1]["id"] if page else None,
                    "has_more": start + len(page) < len(files),
                })

            def do_DELETE(self) -> None:  # noqa: N802
                from urllib.parse import urlsplit

                parsed = urlsplit(self.path)
                prefix = "/v1/files/"
                if not parsed.path.startswith(prefix):
                    self._json(404, {"error": {"message": "not found"}})
                    return
                file_id = parsed.path[len(prefix):]
                with outer.lock:
                    outer.deletes.append(file_id)
                    if outer.delete_invalid:
                        self._json(200, {"id": "wrong", "type": "file"})
                        return
                    before = len(outer.files)
                    outer.files = [item for item in outer.files if item["id"] != file_id]
                    if len(outer.files) == before:
                        self._json(404, {"error": {"message": "file not found"}})
                        return
                self._json(200, {"id": file_id, "type": "file_deleted"})

            def do_POST(self) -> None:  # noqa: N802
                from urllib.parse import urlsplit

                path = urlsplit(self.path).path.rstrip("/")
                raw = self._read_body()
                if path == "/v1/files":
                    self._upload(raw)
                    return
                if path == "/v1/messages":
                    try:
                        body = json.loads(raw or b"{}")
                    except json.JSONDecodeError:
                        self._json(400, {"error": {"message": "invalid json"}})
                        return
                    with outer.lock:
                        outer.messages.append({
                            "body": body,
                            "headers": {key.lower(): value for key, value in self.headers.items()},
                        })
                    if body.get("stream"):
                        self._anthropic_stream()
                        return
                    self._json(200, {
                        "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 7, "output_tokens": 1},
                        "stop_reason": "end_turn",
                    })
                    return
                if path == "/v1/chat/completions":
                    try:
                        body = json.loads(raw or b"{}")
                    except json.JSONDecodeError:
                        self._json(400, {"error": {"message": "invalid json"}})
                        return
                    with outer.lock:
                        outer.chats.append({
                            "body": body,
                            "headers": {key.lower(): value for key, value in self.headers.items()},
                        })
                    self._json(200, {
                        "id": "chatcmpl-loopback", "object": "chat.completion",
                        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                                     "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8},
                    })
                    return
                self._json(404, {"error": {"message": "not found"}})

            def _upload(self, raw: bytes) -> None:
                with outer.lock:
                    outer.upload_attempts += 1
                    if outer.redirect_to is not None:
                        target = outer.redirect_to
                        self.send_response(302)
                        self.send_header("Location", target)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    error = outer.upload_errors.pop(0) if outer.upload_errors else None
                    invalid_json = outer.invalid_json_uploads > 0
                    if invalid_json:
                        outer.invalid_json_uploads -= 1
                if error is not None:
                    status, message, kind = error
                    self._json(status, {"error": {"message": message, "type": kind}})
                    return
                if invalid_json:
                    self._raw(200, b"this is not json", "application/json")
                    return
                content_type = self.headers.get("Content-Type", "")
                envelope = (
                    f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
                )
                message = BytesParser(policy=email.policy.default).parsebytes(envelope + raw)
                fields: dict[str, str] = {}
                filename = ""
                media_type = ""
                data = b""
                for part in message.iter_parts():
                    part_filename = part.get_filename()
                    if part_filename:
                        filename = str(part_filename)
                        media_type = part.get_content_type()
                        data = part.get_payload(decode=True) or b""
                        continue
                    name = part.get_param("name", header="content-disposition")
                    if name:
                        payload = part.get_payload(decode=True) or b""
                        fields[str(name)] = payload.decode("utf-8", "replace")
                if outer.upload_delay:
                    time.sleep(outer.upload_delay)
                with outer.lock:
                    outer._seq += 1
                    file_id = f"file_{outer._seq}_{uuid.uuid4().hex[:8]}"
                    size = len(data) + outer.size_delta
                    outer.files.append({
                        "id": file_id, "type": "file", "mime_type": media_type,
                        "size_bytes": size, "created_at": _iso(), "filename": filename,
                    })
                    outer.uploads.append(_Upload(
                        path=self.path,
                        auth=self.headers.get("x-api-key", ""),
                        headers={key.lower(): value for key, value in self.headers.items()},
                        fields=fields,
                        filename=filename,
                        media_type=media_type,
                        data=data,
                        t=time.time(),
                    ))
                    stored = outer.files[-1]
                self._json(200, stored)

        return Handler


@pytest.fixture
def server():
    with RecordingServer() as srv:
        yield srv


def _connection(srv: RecordingServer, key: str = "sk-loopback") -> FileConnection:
    return FileConnection(base_url=srv.base_url, headers={"x-api-key": key})


def _policy(**overrides: Any) -> FilesApiPolicy:
    values = {
        "expires_after_seconds": fa.MAX_FILE_EXPIRY_SECONDS,
        "refresh_margin_seconds": 86_400,
        "quota_cleanup_batch": 100,
    }
    values.update(overrides)
    return FilesApiPolicy(**values)


def _ids(data: bytes = PNG_1PX, model: str = "deepseek-v4.1-flash") -> tuple[str, str]:
    attachment = attachment_digest(data)
    variant = variant_digest(attachment, "image/png", f"deepseek\0{model}\0anthropic_messages")
    return attachment, variant


# -- constants and transport ------------------------------------------------


def test_constants_match_reference_contract() -> None:
    assert fa.MIN_FILE_EXPIRY_SECONDS == 3_600
    assert fa.MAX_FILE_EXPIRY_SECONDS == 2_592_000
    assert fa.MAX_FILE_UPLOAD_BYTES == 128 * 1024 * 1024
    assert fa.MAX_STORED_FILE_COUNT == 10_000
    assert fa.MAX_STORED_FILE_BYTES == 25 * 1024 * 1024 * 1024


def test_upload_uses_multipart_and_expiry_fields(server) -> None:
    client = fa.FilesApiClient(server.base_url, HEADERS)
    uploaded = client.upload(PNG_1PX, "image/png", "atlas-a-b.png", 2592000)

    assert uploaded.id.startswith("file_")
    assert uploaded.bytes == len(PNG_1PX)
    assert uploaded.expires_at == uploaded.created_at + 2592000
    upload = server.uploads[0]
    assert upload.fields == {"expires_after[anchor]": "created_at",
                             "expires_after[seconds]": "2592000"}
    assert upload.filename == "atlas-a-b.png"
    assert upload.media_type == "image/png"
    assert upload.data == PNG_1PX
    assert upload.auth == "sk-loopback"
    assert upload.headers["anthropic-version"] == fa.ANTHROPIC_VERSION
    assert upload.headers["anthropic-beta"] == fa.FILES_API_BETA


@pytest.mark.parametrize("expiry", [0, 3599, 2592001, True])
def test_upload_rejects_invalid_expiry_before_request(server, expiry) -> None:
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.upload(PNG_1PX, "image/png", "atlas-a.png", expiry)
    assert raised.value.code == fa.ERROR_INVALID_REQUEST
    assert server.upload_count() == 0


def test_upload_rejects_over_128mib_without_allocating(server) -> None:
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.upload(_SizeOnly(fa.MAX_FILE_UPLOAD_BYTES + 1), "image/png", "big.png", 3600)
    assert raised.value.code == fa.ERROR_INVALID_REQUEST
    assert server.upload_count() == 0


@pytest.mark.parametrize(("status", "expected"), [
    (401, fa.ERROR_AUTH),
    (403, fa.ERROR_AUTH),
    (429, fa.ERROR_RATE_LIMIT),
    (500, fa.ERROR_SERVER),
    (503, fa.ERROR_SERVER),
    (400, fa.ERROR_FILES_API),
])
def test_error_status_mapping(server, status, expected) -> None:
    server.upload_errors.append((status, f"provider failure {status}", "invalid_request_error"))
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.upload(PNG_1PX, "image/png", "atlas-a.png", 3600)
    assert raised.value.code == expected
    assert raised.value.status == status


@pytest.mark.parametrize(("status", "expected"), [
    (401, fa.ERROR_AUTH),
    (429, fa.ERROR_RATE_LIMIT),
    (502, fa.ERROR_SERVER),
    (400, fa.ERROR_FILES_API),
])
def test_list_error_status_mapping(server, status, expected) -> None:
    server.list_errors.append((status, f"provider failure {status}", "invalid_request_error"))
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.list(limit=1)
    assert raised.value.code == expected
    assert raised.value.status == status


def test_invalid_json_list_is_invalid_response(server) -> None:
    server.invalid_json_lists = 1
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.list(limit=1)
    assert raised.value.code == fa.ERROR_INVALID_RESPONSE


def test_invalid_json_upload_is_invalid_response(server) -> None:
    server.invalid_json_uploads = 1
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.upload(PNG_1PX, "image/png", "atlas-a.png", 3600)
    assert raised.value.code == fa.ERROR_INVALID_RESPONSE


def test_quota_detail_is_classified(server) -> None:
    server.upload_errors.append((400, "storage quota exceeded", "insufficient_quota"))
    client = fa.FilesApiClient(server.base_url, HEADERS)
    with pytest.raises(fa.FilesApiError) as raised:
        client.upload(PNG_1PX, "image/png", "atlas-a.png", 3600)
    assert fa.is_files_quota_error(raised.value)


def test_list_pagination_uses_first_last_and_has_more(server) -> None:
    client = fa.FilesApiClient(server.base_url, HEADERS)
    for index in range(5):
        client.upload(PNG_1PX, "image/png", f"atlas-{index}.png", 3600)
    first = client.list(limit=2)
    assert first.has_more is True
    assert first.first_id == first.data[0].id
    assert first.last_id == first.data[-1].id
    second = client.list(after=first.last_id, limit=2)
    third = client.list(after=second.last_id, limit=2)
    assert [item.id for item in first.data + second.data + third.data] == [
        item["id"] for item in server.files
    ]
    assert third.has_more is False


def test_delete_validates_receipt(server) -> None:
    client = fa.FilesApiClient(server.base_url, HEADERS)
    uploaded = client.upload(PNG_1PX, "image/png", "atlas-a.png", 3600)
    client.delete(uploaded.id)
    assert server.deletes == [uploaded.id]
    assert all(item["id"] != uploaded.id for item in server.files)
    server.delete_invalid = True
    uploaded = client.upload(PNG_1PX, "image/png", "atlas-b.png", 3600)
    with pytest.raises(fa.FilesApiError) as raised:
        client.delete(uploaded.id)
    assert raised.value.code == fa.ERROR_INVALID_RESPONSE


def test_redirect_is_refused_and_never_followed(server) -> None:
    with RecordingServer() as target:
        server.redirect_to = f"{target.base_url}/v1/files"
        client = fa.FilesApiClient(server.base_url, HEADERS)
        with pytest.raises(fa.FilesApiError) as raised:
            client.upload(PNG_1PX, "image/png", "atlas-a.png", 3600)
    assert raised.value.code == fa.ERROR_FILES_API
    assert raised.value.status == 302
    assert raised.value.detail == "redirect refused"
    assert target.upload_count() == 0


def test_root_derivation_does_not_duplicate_v1() -> None:
    assert fa.files_api_root("https://api.example/v1") == "https://api.example/v1"
    assert fa.files_api_root("https://api.example") == "https://api.example/v1"
    assert fa.files_api_root("https://api.example/") == "https://api.example/v1"


# -- durable index / store --------------------------------------------------


def test_second_resolution_reuses_durable_index(server, tmp_path) -> None:
    attachment, variant = _ids()
    first = FileStore(index_path=tmp_path / "files.json")
    reference = first.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
    )
    assert reference.uploaded is True
    second = FileStore(index_path=tmp_path / "files.json")
    reused = second.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
    )
    assert reused.uploaded is False
    assert reused.record.file_id == reference.record.file_id
    assert server.upload_count() == 1


def test_index_is_reused_across_processes(server, tmp_path) -> None:
    attachment, variant = _ids()
    home = tmp_path / "atlas-home"
    home.mkdir()
    script = (
        "import json, sys\n"
        "from atlas.models.file_store import FileStore, FileConnection, FilesApiPolicy\n"
        "data = bytes.fromhex(sys.argv[1])\n"
        "store = FileStore()\n"
        "ref = store.ensure_uploaded(\n"
        "    data, 'image/png', sys.argv[2], sys.argv[3],\n"
        "    FileConnection(sys.argv[4], {'x-api-key': 'sk-loopback'}),\n"
        "    FilesApiPolicy(expires_after_seconds=2592000, refresh_margin_seconds=86400),\n"
        ")\n"
        "print(json.dumps({'uploaded': ref.uploaded, 'file_id': ref.record.file_id,\n"
        "                  'index': str(store.index.path)}))\n"
    )
    env = {
        **os.environ,
        "ATLAS_HOME": str(home),
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "PYTHONIOENCODING": "utf-8",
    }
    results = []
    for _attempt in range(2):
        completed = subprocess.run(
            [sys.executable, "-c", script, PNG_1PX.hex(), attachment, variant, server.base_url],
            cwd=str(Path(__file__).resolve().parents[1]),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr
        results.append(json.loads(completed.stdout.strip().splitlines()[-1]))
    assert results[0]["uploaded"] is True
    assert results[1]["uploaded"] is False
    assert results[0]["file_id"] == results[1]["file_id"]
    assert server.upload_count() == 1
    index_path = Path(results[0]["index"])
    assert index_path == home / "llm-deepseek" / "files-v1.json"
    stored = json.loads(index_path.read_text(encoding="utf-8"))
    assert stored["format_version"] == 1
    assert stored["records"][0]["file_id"] == results[0]["file_id"]


def test_refresh_margin_reuploads_before_expiry(server, tmp_path) -> None:
    attachment, variant = _ids()
    clock = [int(time.time() * 1000)]
    store = FileStore(index_path=tmp_path / "files.json", now=lambda: clock[0])
    policy = _policy(expires_after_seconds=3600, refresh_margin_seconds=600)
    first = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), policy,
    )
    record = first.record
    # Outside the refresh margin: reuse.
    clock[0] = record.expires_at - 600_000 - 1_000
    reused = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), policy,
    )
    assert reused.uploaded is False
    assert server.upload_count() == 1
    # Inside the refresh margin: re-upload before the old id expires.
    clock[0] = record.expires_at - 600_000 + 1_000
    refreshed = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), policy,
    )
    assert refreshed.uploaded is True
    assert refreshed.record.file_id != record.file_id
    assert server.upload_count() == 2


def test_quota_error_cleans_bounded_batch_and_retries(server, tmp_path) -> None:
    now = time.time()
    oldest = server.add_file("atlas-oldest.png", created_at=now - 300)
    middle = server.add_file("atlas-middle.png", created_at=now - 200)
    newest = server.add_file("atlas-newest.png", created_at=now - 100)
    foreign = server.add_file("other-product.png", created_at=now - 400)
    server.upload_errors.append((400, "storage quota exceeded", "insufficient_quota"))
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    reference = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server),
        _policy(quota_cleanup_batch=2),
    )
    assert reference.uploaded is True
    assert server.upload_attempts == 2
    assert server.upload_count() == 1
    assert server.deletes == [oldest, middle]
    remaining = {item["id"] for item in server.files}
    assert {newest, foreign}.issubset(remaining)


def test_quota_error_without_owned_files_does_not_retry(server, tmp_path) -> None:
    server.add_file("other-product.png")
    server.upload_errors.append((400, "file count quota exceeded", "insufficient_quota"))
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    with pytest.raises(fa.FilesApiError) as raised:
        store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
        )
    assert fa.is_files_quota_error(raised.value)
    assert server.upload_attempts == 1
    assert server.upload_count() == 0


def test_image_over_32mib_rejected(server, tmp_path) -> None:
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    with pytest.raises(fa.FilesApiError) as raised:
        store.ensure_uploaded(
            _SizeOnly(MAX_IMAGE_BYTES + 1), "image/png", attachment, variant,
            _connection(server), _policy(),
        )
    assert raised.value.code == fa.ERROR_INVALID_REQUEST
    assert server.upload_count() == 0


def test_upload_response_size_mismatch_is_invalid_response(server, tmp_path) -> None:
    server.size_delta = 1
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    with pytest.raises(fa.FilesApiError) as raised:
        store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
        )
    assert raised.value.code == fa.ERROR_INVALID_RESPONSE
    assert store.index.get(file_scope(server.base_url, HEADERS), variant, 0, 0) is None


def test_concurrent_waiters_share_one_upload(server, tmp_path) -> None:
    server.upload_delay = 0.4
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")

    def resolve() -> Any:
        return store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(resolve) for _ in range(2)]
        references = [future.result(timeout=30) for future in results]
    assert server.upload_count() == 1
    assert references[0].record.file_id == references[1].record.file_id


def test_last_waiter_cancellation_aborts_shared_upload(server, tmp_path) -> None:
    server.upload_delay = 0.8
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    cancel = threading.Event()

    def resolve() -> Any:
        return store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
            cancel=cancel,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(resolve)
        time.sleep(0.2)
        cancel.set()
        with pytest.raises(fa.FilesApiCancelled):
            future.result(timeout=30)
    deadline = time.monotonic() + 10
    while store._inflight and time.monotonic() < deadline:
        time.sleep(0.02)
    assert store._inflight == {}
    record = store.index.get(file_scope(server.base_url, HEADERS), variant, 0, 0)
    assert record is None
    # A later request must start a fresh upload rather than reuse aborted state.
    attempts_before = server.upload_attempts
    reference = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
    )
    assert reference.uploaded is True
    # The cancel may race the provider's accept: the aborted attempt itself is
    # not guaranteed to be counted. What matters is one new provider upload.
    assert server.upload_attempts == attempts_before + 1
    # The provider may already have received the bytes before the socket was
    # closed; what matters is that nothing was indexed and the next request
    # performed a fresh upload.


def test_remaining_waiter_keeps_upload_alive_after_peer_cancel(server, tmp_path) -> None:
    server.upload_delay = 0.5
    attachment, variant = _ids()
    store = FileStore(index_path=tmp_path / "files.json")
    cancel = threading.Event()

    def cancelling() -> Any:
        return store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
            cancel=cancel,
        )

    def patient() -> Any:
        return store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        cancelled = pool.submit(cancelling)
        kept = pool.submit(patient)
        time.sleep(0.15)
        cancel.set()
        with pytest.raises(fa.FilesApiCancelled):
            cancelled.result(timeout=30)
        reference = kept.result(timeout=30)
    assert reference.uploaded is True
    assert server.upload_count() == 1


def test_unavailable_cooldown_falls_back_without_upload(server, tmp_path) -> None:
    server.upload_errors.append((500, "provider down", "server_error"))
    attachment, variant = _ids()
    clock = [int(time.time() * 1000)]
    store = FileStore(index_path=tmp_path / "files.json", now=lambda: clock[0])
    with pytest.raises(fa.FilesApiError):
        store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server),
            _policy(unavailable_cooldown_seconds=60),
        )
    with pytest.raises(FilesApiUnavailable):
        store.ensure_uploaded(
            PNG_1PX, "image/png", attachment, variant, _connection(server),
            _policy(unavailable_cooldown_seconds=60),
        )
    assert server.upload_attempts == 1


def test_corrupt_index_is_self_healing(server, tmp_path) -> None:
    index_path = tmp_path / "files.json"
    index_path.write_text("{not json", encoding="utf-8")
    attachment, variant = _ids()
    store = FileStore(index_path=index_path)
    reference = store.ensure_uploaded(
        PNG_1PX, "image/png", attachment, variant, _connection(server), _policy(),
    )
    assert reference.uploaded is True
    stored = json.loads(index_path.read_text(encoding="utf-8"))
    assert stored["format_version"] == 1
    assert len(stored["records"]) == 1


def test_scope_hash_separates_credentials() -> None:
    first = file_scope("https://api.example", {"x-api-key": "sk-one"})
    second = file_scope("https://api.example", {"x-api-key": "sk-two"})
    assert first != second
    assert len(first) == 64


def test_settings_parsing_and_clamping() -> None:
    disabled = files_api_settings_from_config(AtlasConfig({}))
    assert disabled.enabled is False
    settings = files_api_settings_from_config(AtlasConfig({"models": {"files_api": {
        "enabled": True,
        "expires_after_seconds": 1,
        "refresh_margin_seconds": 9999999,
        "quota_cleanup_batch": 0,
        "timeout_seconds": 0,
        "index_path": "D:/probe/files.json",
    }}}))
    assert settings.enabled is True
    assert settings.policy.expires_after_seconds == fa.MIN_FILE_EXPIRY_SECONDS
    # Margin can never consume the whole lifetime.
    assert settings.policy.refresh_margin_seconds == 0
    assert settings.policy.quota_cleanup_batch == 1
    assert settings.timeout_seconds == 1.0
    assert settings.index_path == "D:/probe/files.json"
    boolean_form = files_api_settings_from_config(AtlasConfig({"models": {"files_api": True}}))
    assert boolean_form.enabled is True
    reset_default_file_stores()
