"""Atlas image request path with DeepSeek Files API file ids and inline fallback."""

from __future__ import annotations

import base64

import pytest

from atlas.config import AtlasConfig
from atlas.models.file_store import reset_default_file_stores
from atlas.models.files_api import FILES_API_BETA
from atlas.models.router import ModelRouter, RouteSpec, _files_api_route_eligible
from tests.test_files_api import PNG_1PX, RecordingServer

pytestmark = pytest.mark.unit


def _data_url(data: bytes = PNG_1PX) -> str:
    return f"data:image/png;base64,{base64.b64encode(data).decode('ascii')}"


def _messages(data: bytes = PNG_1PX) -> list[dict]:
    return [{
        "role": "user",
        "content": [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": _data_url(data)}},
        ],
    }]


def _route(server: RecordingServer, **overrides) -> RouteSpec:
    values = {
        "provider": "deepseek",
        "api_mode": "anthropic_messages",
        "model": "deepseek-v4.1-flash",
        "base_url": server.base_url,
        "key": "sk-loopback",
        "wire_model": "deepseek-v4.1-flash",
        "model_id": "deepseek-v4.1-flash",
    }
    values.update(overrides)
    return RouteSpec(**values)


@pytest.fixture
def server():
    with RecordingServer() as srv:
        yield srv


@pytest.fixture
def files_config(monkeypatch, tmp_path):
    index_path = tmp_path / "files.json"
    config = AtlasConfig({"models": {"files_api": {
        "enabled": True,
        "index_path": str(index_path),
        "expires_after_seconds": 2592000,
        "refresh_margin_seconds": 86400,
    }}})
    monkeypatch.setattr("atlas.config.get_config", lambda: config)
    reset_default_file_stores()
    try:
        yield index_path
    finally:
        reset_default_file_stores()


@pytest.fixture
def disabled_config(monkeypatch):
    config = AtlasConfig({"models": {"files_api": {"enabled": False}}})
    monkeypatch.setattr("atlas.config.get_config", lambda: config)
    reset_default_file_stores()
    try:
        yield
    finally:
        reset_default_file_stores()


def _image_block(body: dict) -> dict:
    content = body["messages"][0]["content"]
    return next(block for block in content if block.get("type") == "image")


def test_route_eligibility_requires_messages_deepseek_and_safe_origin() -> None:
    def route(**values: object) -> RouteSpec:
        base = {
            "provider": "deepseek", "api_mode": "anthropic_messages",
            "model": "deepseek-v4.1-flash", "base_url": "https://api.deepseek.com",
            "key": "sk-loopback", "wire_model": "deepseek-v4.1-flash",
        }
        base.update(values)
        return RouteSpec(**base)  # type: ignore[arg-type]

    assert _files_api_route_eligible(route()) is True
    assert _files_api_route_eligible(route(api_mode="chat_completions")) is False
    assert _files_api_route_eligible(route(provider="anthropic",
                                           wire_model="claude-sonnet-4")) is False
    assert _files_api_route_eligible(route(key=None)) is False
    # An API key must not travel over plain HTTP to a remote host.
    assert _files_api_route_eligible(route(base_url="http://api.example.test")) is False
    assert _files_api_route_eligible(route(base_url="http://127.0.0.1:19010")) is True


async def test_file_id_path_replaces_inline_base64(server, files_config) -> None:
    router = ModelRouter(None)

    result = await router.complete(_route(server), _messages())

    assert result.text == "ok"
    assert server.upload_count() == 1
    upload = server.uploads[0]
    assert upload.fields["expires_after[seconds]"] == "2592000"
    assert upload.filename.startswith("atlas-")
    assert upload.media_type == "image/png"
    body = server.messages[0]["body"]
    block = _image_block(body)
    assert block == {
        "type": "image",
        "source": {"type": "file", "file_id": server.files[0]["id"]},
    }
    assert "base64" not in repr(block)
    headers = server.messages[0]["headers"]
    assert headers["x-api-key"] == "sk-loopback"
    assert headers["anthropic-beta"] == FILES_API_BETA

    # A second identical request reuses the durable index.
    await router.complete(_route(server), _messages())
    assert server.upload_count() == 1
    second_block = _image_block(server.messages[1]["body"])
    assert second_block["source"]["file_id"] == server.files[0]["id"]


async def test_disabled_config_keeps_inline_base64(server, disabled_config) -> None:
    router = ModelRouter(None)

    await router.complete(_route(server), _messages())

    assert server.upload_count() == 0
    block = _image_block(server.messages[0]["body"])
    assert block["source"]["type"] == "base64"
    assert block["source"]["data"] == base64.b64encode(PNG_1PX).decode("ascii")


async def test_upload_failure_falls_back_to_inline(server, files_config) -> None:
    server.upload_errors.append((500, "provider down", "server_error"))
    router = ModelRouter(None)

    result = await router.complete(_route(server), _messages())

    assert result.text == "ok"
    assert server.upload_attempts == 1
    assert len(server.messages) == 1
    block = _image_block(server.messages[0]["body"])
    assert block["source"]["type"] == "base64"
    assert "anthropic-beta" not in server.messages[0]["headers"]


async def test_openai_route_keeps_existing_message_shape(server, files_config) -> None:
    router = ModelRouter(None)
    route = _route(server, api_mode="chat_completions", base_url=f"{server.base_url}/v1")

    await router.complete(route, _messages())

    assert server.upload_count() == 0
    body = server.chats[0]["body"]
    part = body["messages"][0]["content"][1]
    assert part["type"] == "image_url"
    assert part["image_url"]["url"].startswith("data:image/png;base64,")


async def test_non_deepseek_route_keeps_inline(server, files_config) -> None:
    router = ModelRouter(None)
    route = _route(server, provider="anthropic", model="claude-sonnet-4",
                   wire_model="claude-sonnet-4", model_id="claude-sonnet-4")

    await router.complete(route, _messages())

    assert server.upload_count() == 0
    block = _image_block(server.messages[0]["body"])
    assert block["source"]["type"] == "base64"


def test_streaming_route_carries_file_id(server, files_config) -> None:
    router = ModelRouter(None)

    chunks = list(router.stream(_route(server), _messages()))

    assert chunks
    body = server.messages[0]["body"]
    assert body["stream"] is True
    block = _image_block(body)
    assert block["source"]["type"] == "file"
    assert block["source"]["file_id"] == server.files[0]["id"]
    assert server.messages[0]["headers"]["anthropic-beta"] == FILES_API_BETA
    assert server.upload_count() == 1


async def test_different_models_get_separate_variants(server, files_config) -> None:
    router = ModelRouter(None)

    await router.complete(_route(server), _messages())
    await router.complete(
        _route(server, model="deepseek-v4.2", wire_model="deepseek-v4.2"),
        _messages(),
    )

    assert server.upload_count() == 2
    ids = {file["id"] for file in server.files}
    assert _image_block(server.messages[0]["body"])["source"]["file_id"] in ids
    assert _image_block(server.messages[1]["body"])["source"]["file_id"] in ids
    assert (_image_block(server.messages[0]["body"])["source"]["file_id"]
            != _image_block(server.messages[1]["body"])["source"]["file_id"])


async def test_remote_url_image_is_not_fetched_or_uploaded(server, files_config) -> None:
    router = ModelRouter(None)
    messages = [{
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "https://example.test/a.png"}}],
    }]

    await router.complete(_route(server), messages)

    assert server.upload_count() == 0
    block = _image_block(server.messages[0]["body"])
    assert block["source"] == {"type": "url", "url": "https://example.test/a.png"}


async def test_malformed_base64_keeps_existing_wire_behavior(server, files_config) -> None:
    router = ModelRouter(None)
    messages = [{
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,!!!!"}}],
    }]

    await router.complete(_route(server), messages)

    assert server.upload_count() == 0
    block = _image_block(server.messages[0]["body"])
    assert block["source"] == {"type": "base64", "media_type": "image/png", "data": "!!!!"}
