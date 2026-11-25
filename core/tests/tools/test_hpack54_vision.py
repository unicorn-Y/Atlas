"""HPACK-54 vision_analyze real-behavior probes (PIL, local HTTP, dead branch)."""

from __future__ import annotations

import base64
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image, ImageDraw

pytestmark = pytest.mark.unit


def _update_config(**sections) -> None:
    from atlas.engine import config as engine_config

    current = dict(engine_config.read_raw_config())
    current.update(sections)
    engine_config.save_config(current)


@pytest.fixture(autouse=True)
def _clean_repeat_budget():
    from atlas.engine.tools import vision_tools_history_budget as budget

    budget._repeat_counts.clear()
    yield
    budget._repeat_counts.clear()


@pytest.fixture(scope="session", autouse=True)
def _registered_vision_tool():
    from atlas.engine.tools.registry import registry
    from atlas.engine.tools.vision_tools import register_vision_tools

    register_vision_tools(registry)
    register_vision_tools(registry)  # idempotent
    yield
    registry.deregister("vision_analyze")


@pytest.fixture()
def png(tmp_path):
    path = tmp_path / "sample.png"
    image = Image.new("RGB", (80, 60), (30, 120, 200))
    ImageDraw.Draw(image).rectangle((10, 10, 40, 30), fill=(250, 200, 10))
    image.save(path, format="PNG")
    return path


def test_vision_analyze_native_result_round_trip(png):
    from atlas.engine.tools.vision_tools import vision_analyze

    result = vision_analyze({"image_url": str(png), "question": "What colour is the box?"})

    assert isinstance(result, dict), result
    assert result["_multimodal"] is True
    blocks = result["content"]
    assert blocks[0]["type"] == "text"
    assert "What colour is the box?" in blocks[0]["text"]
    image_block = next(block for block in blocks if block["type"] == "image_url")
    data_url = image_block["image_url"]["url"]
    assert data_url.startswith("data:image/png;base64,")
    decoded = base64.b64decode(data_url.split(",", 1)[1])
    assert decoded == png.read_bytes()
    assert result["meta"]["width"] == 80
    assert result["meta"]["height"] == 60
    assert result["meta"]["size_bytes"] == png.stat().st_size
    assert result["meta"]["native_vision"] is True
    assert result["text_summary"].startswith("Image attached natively")


def test_vision_analyze_repeat_cap_refuses_second_embed(png):
    from atlas.engine.tools.vision_tools import vision_analyze

    _update_config(vision={"max_calls_per_image": 1})
    first = vision_analyze({"image_url": str(png)})
    assert isinstance(first, dict) and first["_multimodal"] is True

    second = vision_analyze({"image_url": str(png)})
    assert isinstance(second, str)
    payload = json.loads(second)
    assert payload["success"] is False
    assert "already been loaded into context" in payload["error"]


def test_vision_analyze_bad_file_reports_decode_error(tmp_path):
    from atlas.engine.tools.vision_tools import vision_analyze

    broken = tmp_path / "broken.png"
    broken.write_bytes(b"this is definitely not an image payload")

    result = vision_analyze({"image_url": str(broken)})

    assert isinstance(result, str)
    payload = json.loads(result)
    assert payload["success"] is False
    assert "could not be decoded" in payload["error"]


def test_vision_analyze_reads_local_http_image(png):
    from atlas.engine.tools.vision_tools import vision_analyze

    _update_config(security={"allow_private_urls": True})
    payload_bytes = png.read_bytes()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - stdlib handler API
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/image.png"
        result = vision_analyze({"image_url": url})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert isinstance(result, dict), result
    image_block = next(block for block in result["content"] if block["type"] == "image_url")
    decoded = base64.b64decode(image_block["image_url"]["url"].split(",", 1)[1])
    assert decoded == payload_bytes
    assert result["meta"]["size_bytes"] == len(payload_bytes)


def test_vision_analyze_rejects_private_url_without_opt_in(tmp_path):
    from atlas.engine.tools.vision_tools import vision_analyze

    _update_config(security={"allow_private_urls": False})
    result = vision_analyze({"image_url": "http://127.0.0.1:9/never-served.png"})

    assert isinstance(result, str)
    payload = json.loads(result)
    assert payload["success"] is False
    assert "network safety policy" in payload["error"]


def test_vision_analyze_aux_mode_unavailable_without_route(png):
    from atlas.engine.tools.vision_tools import vision_analyze

    result = vision_analyze({"image_url": str(png), "mode": "aux"})

    assert isinstance(result, str)
    payload = json.loads(result)
    assert payload["success"] is False
    assert "Auxiliary vision unavailable" in payload["error"]


def test_vision_registration_and_check_fn(png):
    from atlas.engine.tools.registry import registry
    from atlas.engine.tools.vision_tools import (
        vision_analyze_check,
        vision_analyze_tool_schema,
        register_vision_tools,
    )

    register_vision_tools(registry)
    entry = registry.get_entry("vision_analyze")
    assert entry is not None
    assert entry.toolset == "atlas"
    assert callable(entry.check_fn) and entry.check_fn() is True
    assert vision_analyze_check() is True
    definitions = registry.get_definitions({"vision_analyze"})
    assert definitions and definitions[0]["function"]["name"] == "vision_analyze"
    schema = vision_analyze_tool_schema()
    assert schema["parameters"]["required"] == ["image_url"]


def test_vision_analyze_downscales_oversized_image(tmp_path):
    from atlas.engine.tools.vision_tools import vision_analyze
    from atlas.engine.tools.vision_tools_history_budget import resolve_embed_target_bytes

    path = tmp_path / "large.png"
    Image.frombytes("RGB", (900, 900), os.urandom(900 * 900 * 3)).save(path, format="PNG")
    assert path.stat().st_size > resolve_embed_target_bytes()

    result = vision_analyze({"image_url": str(path)})

    assert isinstance(result, dict), result
    image_block = next(block for block in result["content"] if block["type"] == "image_url")
    decoded = base64.b64decode(image_block["image_url"]["url"].split(",", 1)[1])
    assert len(decoded) <= resolve_embed_target_bytes()
    scale = result["meta"]["scale"]
    assert scale["orig_width"] == 900 and scale["orig_height"] == 900
    assert scale["new_width"] < 900 or scale["new_height"] < 900
    assert "downscaled" in result["content"][0]["text"]


def test_vision_analyze_relative_path_uses_agent_cwd(png, tmp_path):
    from atlas.engine.tool_registry import _active_contexts
    from atlas.engine.tools.vision_tools import vision_analyze

    class Agent:
        cwd = str(tmp_path)

    session_id = "hpack54-relative-cwd-probe"
    _active_contexts[session_id] = (Agent(), object(), None)
    try:
        result = vision_analyze({"image_url": png.name}, session_id=session_id)
    finally:
        _active_contexts.pop(session_id, None)

    assert isinstance(result, dict), result
    assert result["meta"]["width"] == 80


def test_read_file_image_dead_branch_now_calls_vision_tool(png, tmp_path):
    """The real ``_read_file_result`` probe: without native main-model vision it must
    reach the registered vision tool instead of the old hard-coded refusal."""
    from atlas.engine.tool_registry import _read_file_result

    class Agent:
        cwd = str(tmp_path)
        session_id = "hpack54-vision-probe"

        def _model_supports_vision(self) -> bool:
            return False

    result = _read_file_result(
        Agent(), {"path": str(png)},
        json.dumps({"is_image": True, "path": str(png)}),
    )

    assert isinstance(result, dict), result
    assert result["_multimodal"] is True
    assert any(block.get("type") == "image_url" for block in result["content"])


def test_too_large_message_is_provider_shaped():
    from atlas.engine.tools.vision_tools import _too_large_message

    message = _too_large_message("data:image/png;base64," + "A" * 1024)
    assert "Image too large for vision API" in message
    assert "limit 20 MB" in message