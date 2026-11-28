"""Contract tests for the read-only durable attachment endpoint.

A temporary ``DATA_ROOT`` is built for every test. The files are written with
the production layout (``engine/attachments/<sha[:2]>/<sha256>``) so the cases
cover bytes, sniffing, traversal/symlink refusal and the size ceiling without
touching the operator's data directory.

Lane discipline: a bare FastAPI app with ONLY this router, no application.py or
server.py involvement.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.api import attachments_router
from atlas.api.attachments_router import CACHE_CONTROL, MAX_ATTACHMENT_BYTES, router

pytestmark = pytest.mark.unit

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 24
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
PDF = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n"
MP4 = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2avc1"
WEBM = b"\x1aE\xdf\xa3\x9fB\x86\x81\x01B\xf7\x81\x01"
TEXT = b"Atlas attachment fixture: plain text is not media.\n"


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "atlas-data"
    (root / "engine" / "attachments").mkdir(parents=True)
    monkeypatch.setattr("atlas.config.DATA_ROOT", root)
    return root


@pytest.fixture
def client(data_root: Path) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, client=("127.0.0.1", 50000)) as test_client:
        yield test_client


def attachments_dir(data_root: Path) -> Path:
    return data_root / "engine" / "attachments"


def store(data_root: Path, payload: bytes, *, name: str | None = None) -> tuple[str, Path]:
    digest = name or hashlib.sha256(payload).hexdigest()
    target = attachments_dir(data_root) / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return digest, target


def test_router_exposes_a_single_read_only_endpoint() -> None:
    methods = {method for route in router.routes for method in getattr(route, "methods", set())}
    assert methods == {"GET"}
    assert [route.path for route in router.routes] == ["/api/attachments/{sha256}"]


def test_png_is_served_with_its_sniffed_type_and_private_cache(
    client: TestClient,
    data_root: Path,
) -> None:
    digest, _target = store(data_root, PNG)

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 200
    assert response.content == PNG
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == CACHE_CONTROL == "private, max-age=86400"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert int(response.headers["content-length"]) == len(PNG)


def test_non_media_bytes_stay_octet_stream(client: TestClient, data_root: Path) -> None:
    digest, _target = store(data_root, TEXT)

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 200
    assert response.content == TEXT
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_range_requests_serve_partial_chunks(client: TestClient, data_root: Path) -> None:
    digest, _target = store(data_root, PNG)

    response = client.get(f"/api/attachments/{digest}", headers={"Range": "bytes=0-3"})

    assert response.status_code == 206
    assert response.content == PNG[:4]
    assert response.headers["content-range"] == f"bytes 0-3/{len(PNG)}"
    assert response.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize(
    ("payload", "content_type"),
    [
        (JPEG, "image/jpeg"),
        (PDF, "application/pdf"),
        (MP4, "video/mp4"),
        (WEBM, "video/webm"),
    ],
)
def test_magic_number_selects_image_video_and_pdf_types(
    client: TestClient,
    data_root: Path,
    payload: bytes,
    content_type: str,
) -> None:
    digest, _target = store(data_root, payload)

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 200
    assert response.headers["content-type"] == content_type


def test_extension_fallback_is_whitelisted() -> None:
    assert attachments_router._content_type(b"plain", "shot.png") == "image/png"
    assert attachments_router._content_type(b"plain", "clip.mp4") == "video/mp4"
    assert attachments_router._content_type(b"plain", "paper.pdf") == "application/pdf"
    # An extension never upgrades scriptable markup or an unknown suffix.
    assert attachments_router._content_type(b"plain", "drawing.svg") == "application/octet-stream"
    assert attachments_router._content_type(b"plain", "payload.html") == "application/octet-stream"
    assert attachments_router._content_type(b"plain", "mystery.bin") == "application/octet-stream"
    # Magic wins over a misleading name.
    assert attachments_router._content_type(PDF, "renamed.png") == "application/pdf"


def test_uppercase_digest_addresses_the_same_content(client: TestClient, data_root: Path) -> None:
    digest, _target = store(data_root, PNG)

    response = client.get(f"/api/attachments/{digest.upper()}")

    assert response.status_code == 200
    assert response.content == PNG


def test_missing_attachment_is_404(client: TestClient) -> None:
    response = client.get(f"/api/attachments/{hashlib.sha256(b'absent').hexdigest()}")
    assert response.status_code == 404


def test_missing_attachment_root_is_404_not_created(client: TestClient, data_root: Path) -> None:
    shutil.rmtree(attachments_dir(data_root))
    digest = hashlib.sha256(PNG).hexdigest()

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 404
    assert not attachments_dir(data_root).exists()


@pytest.mark.parametrize(
    "value",
    [
        "a" * 63,
        "a" * 65,
        "g" * 64,
        "0" * 63 + "z",
        "sha256:" + "a" * 64,
        "%2e%2e",
    ],
)
def test_non_hex_or_wrong_length_digests_are_refused(
    client: TestClient,
    data_root: Path,
    value: str,
) -> None:
    store(data_root, PNG)
    response = client.get(f"/api/attachments/{value}")
    assert response.status_code == 404
    assert response.content != PNG


@pytest.mark.parametrize(
    "encoded_path",
    [
        "..%2F..%2Fengine%2Fattachments%2Fsecret",
        "..%5C..%5Cengine%5Cattachments%5Csecret",
        "%2e%2e%2f%2e%2e%2fsecret",
        "..%2F" + "a" * 64,
    ],
)
def test_path_traversal_attempts_never_escape_the_root(
    client: TestClient,
    tmp_path: Path,
    encoded_path: str,
) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(PNG)

    response = client.get(f"/api/attachments/{encoded_path}")

    assert response.status_code == 404
    assert response.content != PNG


def test_symlinked_attachment_is_refused(
    client: TestClient,
    data_root: Path,
    tmp_path: Path,
) -> None:
    payload = b"\x89PNG\r\n\x1a\nexternal payload"
    digest = hashlib.sha256(payload).hexdigest()
    outside = tmp_path / "outside" / digest
    outside.parent.mkdir(parents=True)
    outside.write_bytes(payload)
    target = attachments_dir(data_root) / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        target.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("this platform cannot create symlinks for the fixture")

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 404
    assert response.content != payload


def test_directory_in_place_of_attachment_is_refused(client: TestClient, data_root: Path) -> None:
    digest = hashlib.sha256(b"directory").hexdigest()
    target = attachments_dir(data_root) / digest[:2] / digest
    target.mkdir(parents=True)

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 404


def test_oversized_attachment_is_413(client: TestClient, data_root: Path) -> None:
    digest = hashlib.sha256(b"oversized").hexdigest()
    target = attachments_dir(data_root) / digest[:2] / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as stream:
        stream.truncate(MAX_ATTACHMENT_BYTES + 1)

    response = client.get(f"/api/attachments/{digest}")

    assert response.status_code == 413
    assert response.content != PNG
